#!/usr/bin/env python3
"""候选记账台的带外入口(统一估值系统分支一「境内攒数据」)。

五个命令,缺省都是试运行(不写任何文件),加 ``--execute`` 才写:

    capture    收盘采样。只在 A 股交易日北京时间 15:02 ≤ 时刻 < 15:30 之间写入;同一目标日只记一批。
    nightly    每晚任务:观察官方净值 → 配对 → 登记修订与缺口 → 重学参数 → 发布参数快照。
    backfill   历史回填(一次性):因子日线与基金历史净值,回填后学出第一份参数。
    verify     完整核对记录层(校验链、链头、另存的链头)、全部登记过的参数快照与训练历史;
               加 --replay 另按记录重算全部预测。
    status     只读汇总。

总开关:环境变量 ``FC_CANDIDATE_LAB=record`` 时 capture / nightly 的 ``--execute`` 才会写;
其它取值一律只试运行并以 0 退出。backfill 需要显式 ``--execute``,不看总开关。

退出码:0 正常(含「不在窗口」「开关关闭」「当天已采过」);2 输入或行情不可用(本次没写);
3 记录层或参数文件不一致(拒绝写入,需要人工处理);4 另一个任务正在运行。

主服务不 import 本脚本(v1.15.2 起按需只读借用 ``core.candidate_lab`` 的候选定义、预测函数与参数快照);这里只读估值缓存与基金名称,不读份额、成本和交易,
只写 ``data/candidate_lab/`` 与 ``data/candidate_lab_head.json``。合同见 docs/CANDIDATE_LAB.md。
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.valuation import market_facts  # noqa: E402
from core import trading_calendar  # noqa: E402
from core.candidate_lab import build_up, capture, contract, models, pairing, second_source, universe  # noqa: E402
from core.candidate_lab.chainlog import ChainError, format_ts  # noqa: E402
from core.candidate_lab.store import JobBusy, LabStore, StoreError  # noqa: E402
from core.quant_cache_store import read_cache_at  # noqa: E402
from core.valuation import convertible_mix, evidence_ledger, official_window  # noqa: E402

EXIT_OK, EXIT_INPUT, EXIT_STORE, EXIT_BUSY = 0, 2, 3, 4
SWITCH_ENV = "FC_CANDIDATE_LAB"
SWITCH_RECORD = "record"
# 第二来源交叉核对的开关(分支三):值为 check 时每晚任务才去取第二来源并遮掉对不上的日子;缺省不取、不遮。
SECOND_SOURCE_ENV = "FC_CANDIDATE_LAB_SECOND_SOURCE"
SECOND_SOURCE_CHECK = "check"
_BEIJING = timezone(timedelta(hours=8))
_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
_TIMEOUT = (4, 8)
_MAX_BYTES = 4 * 1024 * 1024
_CHUNK = 64 * 1024
REQUEST_INTERVAL_SECONDS = 0.25
BACKFILL_NAV_PAGES = 8
BACKFILL_KLINE_COUNT = 220
BASE_CHECK_MAX_REQUESTS = 200
KLINE_REPAIR_COUNT = 30
KLINE_REPAIR_LOOKBACK = 10
NEW_FUND_TOPUP_MAX = 20


class InputError(RuntimeError):
    """输入或上游行情不可用:本次不写,下次再试。"""


# ── 取数(全部是公开行情 / 净值接口;请求里只有指数、ETF、基金代码) ──────────
def _get(session, url, *, params=None, referer=None, form=None) -> bytes:
    """取一个响应的正文。不跟随重定向;边读边数字节,超过上限立刻断开,不把大响应读进内存。

    ``form`` 非空时用 POST 提交这份表单(汇率中间价的两个查询接口只收表单),其余一律 GET。
    """
    headers = dict(_HEADERS)
    if referer:
        headers["Referer"] = referer
    if form is None:
        response = session.get(url, params=params, headers=headers, timeout=_TIMEOUT, allow_redirects=False,
                               stream=True)
    else:
        response = session.post(url, data=form, headers=headers, timeout=_TIMEOUT, allow_redirects=False,
                                stream=True)
    try:
        if response.status_code != 200:
            raise InputError(f"HTTP {response.status_code}")
        chunks, total = [], 0
        for chunk in response.iter_content(chunk_size=_CHUNK):
            total += len(chunk)
            if total > _MAX_BYTES:
                raise InputError("响应过大")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        response.close()


def _json(body: bytes, what: str):
    try:
        return json.loads(body.decode("utf-8"))
    except ValueError as exc:
        raise InputError(f"{what}返回的不是 JSON") from exc


def fetch_quotes(session, codes) -> tuple[dict, dict]:
    started = datetime.now(timezone.utc)
    quotes, failed, urls = {}, 0, capture.qt_urls(codes)
    for url in urls:
        try:
            # 行情接口按 GBK 编码返回;用到的字段都是 ASCII,名称不读。
            quotes.update(capture.parse_qt_text(_get(session, url).decode("gbk", "replace")))
        except (requests.RequestException, InputError):
            failed += 1
    wanted = set(codes)
    quotes = {code: quote for code, quote in quotes.items() if code in wanted}
    meta = {
        "started_at": format_ts(started),
        "finished_at": format_ts(datetime.now(timezone.utc)),
        "requests": len(urls),
        "failed_requests": failed,
        "codes": len(wanted),
        "received": len(quotes),
    }
    return quotes, meta


def fetch_lsjz_page(session, fund_code: str, page: int) -> list:
    body = _get(
        session, "https://api.fund.eastmoney.com/f10/lsjz",
        params={"fundCode": fund_code, "pageIndex": page, "pageSize": 20},
        referer="https://fund.eastmoney.com/",
    )
    try:
        rows = _json(body, "净值接口")["Data"]["LSJZList"]
    except (KeyError, TypeError) as exc:
        raise InputError("净值接口返回结构不对") from exc
    return rows if isinstance(rows, list) else []


def _prev_trading_day(day) -> str:
    try:
        return universe.trading_days_before(date.fromisoformat(str(day)), 1)[0]
    except (ValueError, NotImplementedError, RuntimeError):
        return ""


def fetch_kline_rates(session, qt_code: str, count: int) -> dict:
    """一个境内代码的日线涨跌 → ``{日期: 涨跌幅 | None}``(相邻两行的收盘相除)。

    None 表示「日线里有这一天,但上一行不是上一个 A 股交易日」:中间缺了行(多半是停牌),相邻两行相除
    得到的是几天的累计,不能当成当天的涨跌。调用方不写这一天,已经写过的拿掉。
    """
    url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={qt_code},day,,,{count},qfq"
    payload = _json(_get(session, url), "日线接口")
    closes = convertible_mix.kline_closes(payload, qt_code)
    days = sorted({day for day, close in closes if close > 0})
    before = dict(zip(days[1:], days))
    return {day: rate if _prev_trading_day(day) == before.get(day) else None
            for day, rate in convertible_mix.close_returns(closes).items()}


def merge_kline_rates(rows: dict, rates: dict, final: str = "") -> None:
    """把日线涨跌并进一个因子的历史:已有的值不覆盖;日线说明不能用的日子(None)在历史里也标成空。

    标成空而不是删掉:每晚还会把最近批次里的报价并进历史(已有的日期不覆盖),删掉的话那边会把这一天
    又并回来。空值训练时不用;之后日线里这一天变得能用了(补上了缺的那一行),空值可以被填上。
    ``final`` 非空时只处理不晚于它的日期(当天的日线还没定稿)。
    """
    for day, rate in rates.items():
        if final and day > final:
            continue
        if rate is None or rows.get(day) is None:
            rows[day] = rate


def nav_rates(rows) -> dict:
    """历史净值的原始行 → ``{净值日: 涨跌幅}``。

    准入规则直接复用官方多日窗口(``official_window.build_official_window``):同一净值日有涨跌幅冲突、
    或有一条不可用(空、布尔、非有限)的,这一天整天不要,不任选一条。
    """
    window, _diag = official_window.build_official_window(rows, max_dates=len(rows) + 1)
    out = {}
    for compact, rate in window.items():
        day = pairing.iso_day(compact)
        if day and rate is not None:
            out[day] = rate
    return out


def _nav_pages(session, fund_code: str, pages: int, *, data_dir=None):
    """取一只基金最近若干页历史净值 → ``{净值日: 涨跌幅}``;任何一页取不到返回 None。

    各页的行先合在一起再过准入规则,跨页的同日冲突同样整天不要。
    """
    from core.mutual_identity import is_mutual
    if is_mutual(fund_code):
        from core import config, mutual_history
        # 互认只用核过币种、份额和分红的历史，不能把旧单价日差补进训练集。
        # 指向临时目录的演练不可借用应用实例的历史和缓存。
        if data_dir is None or Path(data_dir).resolve() != Path(config.DATA_DIR).resolve():
            return None
        records = mutual_history.records(session, fund_code, start=_beijing(_utc_now()).date() - timedelta(days=pages * 35))
        return nav_rates([r for r in records[:pages * 20] if r.get("_mutual_code") == fund_code
                          and not r.get("PENDING") and "FHFCZ" in r]) or None
    collected = []
    for page in range(1, pages + 1):
        time.sleep(REQUEST_INTERVAL_SECONDS)
        try:
            rows = fetch_lsjz_page(session, fund_code, page)
        except (requests.RequestException, InputError):
            return None
        collected.extend(rows)
        if len(rows) < 20:
            break
    return nav_rates(collected) or None


# ── 公共 ──────────────────────────────────────────────────────────────
def _load_cache(data_dir: Path) -> dict:
    for candidate in (data_dir / "quant_cache", data_dir / "quant_engine_cache.json"):
        if candidate.exists():
            try:
                return read_cache_at(candidate)
            except (OSError, ValueError, RuntimeError) as exc:
                raise InputError(f"估值缓存读不出: {exc}") from exc
    raise InputError("找不到估值缓存")


def _load_profiles(data_dir: Path, cache: dict) -> dict:
    """参评基金:各账户里出现过、且至少适用一个候选的基金。只决定新采样与新参数,不决定配对范围。"""
    profiles = {}
    for code, name in sorted(universe.fund_names(data_dir).items()):
        prof = universe.profile(code, name, cache.get(code))
        if universe.applicable(prof):
            profiles[code] = prof
    return profiles


def _switch_on() -> bool:
    return os.environ.get(SWITCH_ENV, "").strip() == SWITCH_RECORD


def _emit(summary: dict) -> None:
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))


def _beijing(now: datetime) -> datetime:
    return now.astimezone(_BEIJING)


def _bars_final_through(local: datetime) -> str:
    """日线已经定稿的最后一天:交易日收盘截面窗口结束之后含当天,否则只到前一天。"""
    today = local.date()
    if trading_calendar.is_trading_day(today) and local.strftime("%H%M") >= contract.CAPTURE_WINDOW_END_HHMM:
        return today.isoformat()
    return (today - timedelta(days=1)).isoformat()


def _session():
    session = requests.Session()
    session.trust_env = False
    return session


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_ledger(ledger) -> None:
    """任何写入之前:先收拾上次没收尾的写入,再把整条记录完整核对一遍。不一致抛 ChainError。"""
    state = ledger.ensure_consistent()
    if state["recovered"]:
        print(
            f"candidate_lab: 上次写入没收尾,没提交的内容已另存 {state['orphans']},"
            f"账本停在第 {state['seq']} 条 {state['hash']}",
            file=sys.stderr,
        )
    ledger.verify()


@contextlib.contextmanager
def _job(store, write: bool):
    """真正写入时全程持有任务锁;试运行不建任何文件。"""
    if write:
        with store.job_lock():
            yield
    else:
        yield


def _registered_snapshots(ledger) -> dict:
    """记录层里登记过的参数快照:代次 → 摘要。"""
    return {row["body"]["generation"]: row["body"]["digest"] for row in ledger.iter_records(kinds=("snapshot",))}


def _snapshot_record(snapshot: dict, **extra) -> tuple:
    return ("snapshot", {
        "schema": contract.RECORD_SCHEMA, "generation": snapshot["generation"], "digest": snapshot["digest"],
        "train_cutoff": snapshot["train_cutoff"], "created_at": snapshot["created_at"],
        "trained_funds": len(snapshot["funds"]), "contract_digest": snapshot["contract_digest"], **extra,
    })


def _training_gate(store, ledger, registered: dict, clock):
    """训练之前的统一关口:参数快照的代次文件、当前指针、记录层里的登记三者必须对得上。

    返回 ``(可作训练前值的快照 | None, 说明)``。**先核对、后动手**:整个现场核对无误之前不写账本、不挪文件;
    任何一项对不上都抛 StoreError,现场原样留着,不追加任何记录、不训练、不发布新一代。能收拾的只有两种
    「上次发布没收尾」的情况:

    - 代次文件已落盘、指针还没切过去(发布的提交点是指针的切换):这份参数没有发布过,另存出去;
    - 指针已切过去、还没登记:它必须正好是最后登记那一代的下一代,补登记。没登记的快照采样时不会用;
      不补的话,参数没变就不会再发新快照,它会一直用不上。

    核对的是「收拾之后应有的样子」:把要另存的代次当作不在磁盘上、把要补登记的那一代记进一份临时的登记表,
    按与巡检相同的规则(``_check_snapshots``)核一遍——全部登记过的代次读得出且摘要一致、磁盘上没有没登记的
    代次、当前指针就是最后登记的那一代。通过了才真正另存、补登记,并把补登记的那一代写回 ``registered``。
    """
    pointer = store.current_pointer()
    current = pointer["generation"] if pointer is not None else 0
    unpublished = [
        generation for generation in store.generations_on_disk()
        if generation > current and generation not in registered
    ]
    expected, late = dict(registered), None
    if pointer is not None and current not in registered:
        if current != max(registered, default=0) + 1:
            raise StoreError(f"第 {current} 代参数快照没有登记,且不是紧接着最后登记的那一代")
        snapshot = store.read_generation(current)
        if snapshot["digest"] != pointer["digest"]:
            raise StoreError(f"第 {current} 代参数快照与当前指针的摘要不一致")
        late = _snapshot_record(snapshot, source="late_registration")
        expected[current] = snapshot["digest"]
    _check_snapshots(store, expected, set_aside=unpublished)
    snapshot, note = store.load_snapshot()
    if note not in ("current", "missing"):
        raise StoreError(f"当前参数快照不可用({note}),拒绝在它上面继续训练")
    # 到这里现场已经核对无误,下面才是这道关口仅有的两处改动。
    for generation in unpublished:
        name = store.set_aside_generation(generation)
        print(f"candidate_lab: 第 {generation} 代参数文件没有发布完,已另存为 {name}", file=sys.stderr)
    if late is not None:
        ledger.append([late], now=clock())
        registered[current] = expected[current]
        print(f"candidate_lab: 第 {current} 代参数快照上次发布后没来得及登记,已补登记", file=sys.stderr)
    return snapshot, note


def _same_training_result(previous, note: str, body: dict) -> bool:
    """这次训练的结果(参数、拒发、训练截止日)是否与当前快照完全相同。相同就不发新一代。"""
    return (
        previous is not None and note == "current"
        and previous["funds"] == body["funds"] and previous["train_cutoff"] == body["train_cutoff"]
        and (previous.get("rejected") or {}) == body["rejected"]
    )


def _check_snapshots(store, registered: dict, *, set_aside=()) -> dict:
    """参数快照的闭环核对:登记、代次文件、当前指针三者一致。不一致抛 StoreError。只读,不改任何东西。

    ``set_aside`` 是训练关口核对通过后要另存出去的代次(没发布完的文件),核对时当作不在磁盘上;巡检不传。
    """
    on_disk = [generation for generation in store.generations_on_disk() if generation not in set_aside]
    pointer = store.current_pointer()
    for generation, digest in sorted(registered.items()):
        if store.read_generation(generation)["digest"] != digest:
            raise StoreError(f"第 {generation} 代参数快照与记录层里登记的摘要不一致")
    unregistered = [generation for generation in on_disk if generation not in registered]
    if unregistered:
        raise StoreError(f"有没登记过的参数快照: 第 {unregistered} 代")
    if not registered:
        if pointer is not None:
            raise StoreError("有当前参数指针,但记录层里没有登记过任何参数快照")
        return {"generations": 0, "current": 0}
    latest = max(registered)
    if pointer is None or pointer["generation"] != latest or pointer["digest"] != registered[latest]:
        raise StoreError("当前参数指针与最后登记的参数快照不一致")
    return {"generations": len(registered), "current": latest}


# ── capture ──────────────────────────────────────────────────────────
def cmd_capture(args, *, clock=_utc_now, session=None) -> int:
    now = clock()
    local = _beijing(now)
    target = local.date()
    summary = {"command": "capture", "target_date": target.isoformat(), "execute": bool(args.execute)}
    if not trading_calendar.is_trading_day(target):
        _emit({**summary, "result": "not_trading_day"})
        return EXIT_OK
    if not capture.in_capture_window(now):
        _emit({**summary, "result": "outside_window", "beijing_time": local.strftime("%H:%M:%S")})
        return EXIT_OK
    store = LabStore(args.data_dir)
    write = bool(args.execute) and _switch_on()
    summary["switch"] = "record" if _switch_on() else "off"
    with _job(store, write):
        ledger = store.ledger()
        if write:
            _ensure_ledger(ledger)
        registered = {}
        previous_batch = None
        prior_day = universe.trading_days_before(target, 1)[0]
        for row in ledger.iter_records(kinds=("batch", "snapshot")):
            if row["kind"] == "snapshot":
                registered[row["body"]["generation"]] = row["body"]["digest"]
            elif row["body"]["target_date"] == prior_day:
                previous_batch = row["body"]
            elif row["body"]["target_date"] == target.isoformat():
                _emit({**summary, "result": "already_captured", "batch_seq": row["seq"]})
                return EXIT_OK
        cache = _load_cache(Path(args.data_dir))
        profiles = _load_profiles(Path(args.data_dir), cache)
        if not profiles:
            _emit({**summary, "result": "no_funds"})          # 当前没有参评基金:没有可采的,不算失败
            return EXIT_OK
        codes = capture.required_codes(profiles)
        quotes, fetch_meta = fetch_quotes(session or _session(), codes)
        valid = capture.valid_quote_count(quotes, codes, target)
        fetch_meta["valid_close_quotes"] = valid
        if valid < contract.QUOTE_MIN_VALID_COVERAGE * len(codes):
            # 行情没取到、或还没走到收盘:这次不写,留给窗口内的下一次补跑;三次都不行由每晚任务登记缺口。
            raise InputError(f"合格的收盘报价只有 {valid} / {len(codes)}(收到 {fetch_meta['received']} 条)")
        snapshot, note = store.load_snapshot()
        known = evidence_ledger.known_official_dates(cache)
        frozen = clock()          # 预测冻结时间:行情取完之后
        if not capture.in_capture_window(frozen):
            raise InputError("取完行情已出采样窗口")
        entries = capture.build_batch(
            target=target, now=frozen, profiles=profiles, nav_history=store.load_nav_history(),
            quotes=quotes, snapshot=snapshot, snapshot_note=note, registered_snapshots=registered,
            known_official=known, fetch_meta=fetch_meta, previous_batch=previous_batch,
        )
        batch = entries[0][1]
        predictions = sum(len(body["preds"]) for kind, body in entries if kind == "fund_prediction")
        summary.update(
            funds=batch["funds"], eligible_funds=batch["eligible_funds"], quotes=len(quotes),
            valid_close_quotes=valid, params=batch["params"].get("generation", 0),
            params_usable=batch["params"]["usable"], predictions=predictions,
        )
        if not predictions:
            raise InputError("没有任何一只基金出得了预测")
        if not write:
            _emit({**summary, "result": "dry_run"})
            return EXIT_OK
        rows = ledger.append(entries, now=frozen)
        _emit({**summary, "result": "captured", "batch_seq": rows[0]["seq"], "head_seq": rows[-1]["seq"],
               "head_hash": rows[-1]["hash"]})
        return EXIT_OK


# ── nightly ──────────────────────────────────────────────────────────
def _etf_prev_nav(session, needed, *, enabled: bool) -> dict:
    """基期核对要用的 ETF 前一交易日官方单位净值。取不到的留空,配对时记「核对不了」。"""
    out, requests_made, pages = {}, 0, {}
    for anchor, day in needed:
        prev = universe.trading_days_before(date.fromisoformat(day), 1)[0]
        fund_code = anchor[2:]
        if not enabled:
            out[(anchor, day)] = None
            continue
        if fund_code not in pages:
            if requests_made >= BASE_CHECK_MAX_REQUESTS:
                out[(anchor, day)] = None
                continue
            if requests_made:
                time.sleep(REQUEST_INTERVAL_SECONDS)
            requests_made += 1
            try:
                pages[fund_code] = fetch_lsjz_page(session, fund_code, 1)
            except (requests.RequestException, InputError):
                pages[fund_code] = []
        value = None
        for row in pages[fund_code]:
            if isinstance(row, dict) and pairing.iso_day(row.get("FSRQ")) == prev:
                value = models.finite(row.get("DWJZ"))
                break
        out[(anchor, day)] = value
    return out


def _repair_factor_history(session, history: dict, codes, local: datetime) -> tuple[dict, int]:
    """最近几个交易日里因子历史缺的日子,用日线补上(采样缺口那天没有收盘截面)。"""
    final = _bars_final_through(local)
    recent = [day for day in universe.trading_days_before(local.date() + timedelta(days=1), KLINE_REPAIR_LOOKBACK)
              if day <= final]
    fetched = 0
    for code in codes:
        rows = history.setdefault(code, {})
        # 历史太短的(新出现的锚)按回填的长度取,否则只补最近几天。
        short = len(rows) < contract.TRAIN_MIN_ROWS
        if not short and all(day in rows for day in recent):
            continue
        if fetched:
            time.sleep(REQUEST_INTERVAL_SECONDS)
        fetched += 1
        try:
            rates = fetch_kline_rates(session, code, BACKFILL_KLINE_COUNT if short else KLINE_REPAIR_COUNT)
        except (requests.RequestException, InputError):
            continue
        merge_kline_rates(rows, rates, final)
    return history, fetched


def build_up_floors(data_dir: Path) -> tuple[dict, str]:
    """正式分类里各基金建仓期结束后的第一天 → ``(floors, 分类文件的情况)``。

    分类文件不存在、读不懂:不遮任何日子(与没有这个功能时相同),情况照实写进当晚的汇总。
    """
    from core.valuation import profile_store
    path = Path(data_dir) / "valuation_profile.json"
    if not path.exists():
        return {}, "missing"
    try:
        return profile_store.build_up_floors(path), "ok"
    except profile_store.ProfileFormatError:
        return {}, "unreadable"


def train_inputs(data_dir: Path, nav_history: dict, previous) -> tuple[dict, object, dict]:
    """训练用的净值历史与上一份参数(建仓期内的净值不进训练,见 ``core/candidate_lab/build_up.py``)
    → ``(净值历史, 上一份参数, 汇总)``。"""
    floors, status = build_up_floors(data_dir)
    return (build_up.masked_nav(nav_history, floors), build_up.clean_previous(previous, floors),
            {"profile": status, **build_up.summary(nav_history, floors)})


def _second_source_on() -> bool:
    return os.environ.get(SECOND_SOURCE_ENV, "").strip() == SECOND_SOURCE_CHECK


def fetch_second_source(session, code: str) -> dict:
    """第二来源(新浪)最近的日线 → ``{日期: 收盘价}``;取不到或结构不对返回空。"""
    body = _get(session, second_source.URL, params=second_source.params(code), referer=second_source.REFERER)
    return second_source.parse_bars(_json(body, "第二来源日线接口"))


def _cross_check(session, state: dict, history: dict, codes, local: datetime) -> dict:
    """拿第二来源把最近的因子涨跌幅核一遍,结果记进 ``state``(哪些日子对不上、各因子核到哪天)→ 本次汇总。

    每晚只核 ``second_source.CHECK_BUDGET`` 个因子,从最久没核的开始;取不到的下次再核。当天的日线还没定稿,不比。
    """
    final = _bars_final_through(local)
    summary = {"source": second_source.SOURCE_NAME, "requests": 0, "checked_codes": 0, "checked_days": 0,
               "mismatched": {}, "unavailable": [], "insufficient": [],
               "uncovered": len(second_source.uncovered(codes))}
    for code in second_source.due_codes(codes, state):
        if summary["requests"]:
            time.sleep(REQUEST_INTERVAL_SECONDS)
        summary["requests"] += 1
        try:
            closes = fetch_second_source(session, code)
        except (requests.RequestException, InputError):
            closes = {}
        closes = {day: close for day, close in closes.items() if day <= final}
        if len(closes) < 2:
            summary["unavailable"].append(code)
            continue
        result = second_source.compare(history.get(code) or {}, closes, _prev_trading_day)
        if not result["checked"]:
            # 取到了,却一天都没比上(本机这段历史缺数、或日线中间断了行):不记成核过,下次再核
            summary["insufficient"].append(code)
            continue
        second_source.record(state, code, result, local.date().isoformat())
        summary["checked_codes"] += 1
        summary["checked_days"] += len(result["checked"])
        if result["mismatched"]:
            summary["mismatched"][code] = sorted(result["mismatched"])
    summary["excluded_days"] = sum(len(days) for days in state["excluded"].values())
    return summary


def _pending_floor(pending) -> dict:
    """每只基金最早一条还在等官方净值的预测日期。补历史不得写入这一天及之后的净值:

    那些日期必须由每晚的「净值观察」第一次写入,才有首次见到的时间可以配对。
    """
    floor = {}
    for code, day in pending:
        if code not in floor or day < floor[code]:
            floor[code] = day
    return floor


def _merge_history(rows: dict, incoming: dict, floor, *, code="", latest=None) -> None:
    from core.mutual_identity import is_mutual

    # 互认历史来自已核验的含息记录。只在实时窗口之外采用后来核实的更正；
    # 窗口内仍以当轮观察为准，不能拿历史回填恢复撤日、待核或当前已拒绝的标签。
    window = (latest or {}).get(code) if is_mutual(code) else None
    first = min(window) if window else None
    for day, rate in incoming.items():
        if floor is not None and day >= floor:
            continue
        if first and day < first:
            rows[day] = rate
        elif not first or (day in window and window[day][0] == rate):
            rows.setdefault(day, rate)


def _top_up_new_funds(session, nav_history: dict, profiles: dict, pending, *, data_dir=None, latest=None) -> list[str]:
    """回填之后才出现的基金补历史净值(每晚最多 NEW_FUND_TOPUP_MAX 只,从没有任何历史的开始)。

    不补的话,新加进来的老基金要等 60 个交易日才有参数、才过准入。普通基金已有的日期不覆盖;
    还有预测在等的日期不写(见 ``_pending_floor``)。
    """
    floor = _pending_floor(pending)
    short = [code for code in sorted(profiles) if len(nav_history.get(code) or {}) < contract.TRAIN_MIN_ROWS]
    short.sort(key=lambda code: len(nav_history.get(code) or {}))
    done = []
    for code in short[:NEW_FUND_TOPUP_MAX]:
        merged = _nav_pages(session, code, BACKFILL_NAV_PAGES, data_dir=data_dir)
        if merged is None:
            continue
        _merge_history(nav_history.setdefault(code, {}), merged, floor.get(code), code=code, latest=latest)
        done.append(code)
    return done


def _resume_nav(store, ledger, today, watch=frozenset()):
    """只回放上次原子保存历史之后已提交的互认观察。事实窗口已滚动也能续接。"""
    from core.candidate_lab import nightly

    history, cursor = store.load_nav_checkpoint()
    state = nightly.scan(ledger, today=today, watch=watch, observed_through=cursor)
    if cursor is not None and cursor > state.nav_seq:
        raise StoreError("训练历史的净值观察序号领先账本")
    state.legacy_nav = cursor is None
    for (code, day), (value, source) in state.unapplied.items():
        if value is None:
            rows = history.get(code, {})
            rows.pop(day, None)
            if not rows:
                history.pop(code, None)
        elif source == pairing.LABEL_PAIRED:
            history.setdefault(code, {}).setdefault(day, value)
        else:
            history.setdefault(code, {})[day] = value
    return state, history


def _include_resumed_labels(entries, history):
    """停跑期间已出窗的配对在 plan 阶段才补入，训练与重启重放都只补空缺。"""
    for kind, body in entries:
        if kind == "nav_obs":
            for code, day, value, source, _old in body["rows"]:
                if source == pairing.LABEL_PAIRED and value is not None:
                    history.setdefault(code, {}).setdefault(day, value)


def _save_observations(store, ledger, state, entries, history, stamp):
    """观察先追加到账本，随后把已应用的序号与训练历史一起原子保存。"""
    cursor = state.nav_seq
    if entries:
        if state.legacy_nav:
            # 首次升级也要能在下一步追加后崩溃时续接。只给旧副本补进度，不提前保存本轮结果。
            store.save_nav_history(store.load_nav_history(), stamp, observed_through=cursor)
        for row in ledger.append(entries, now=stamp):
            if row["kind"] == "nav_obs":
                cursor = row["seq"]
    store.save_nav_history(history, stamp, observed_through=cursor)


def cmd_nightly(args, *, clock=_utc_now, session=None) -> int:
    from core.candidate_lab import nightly

    now = clock()
    local = _beijing(now)
    today = local.date()
    store = LabStore(args.data_dir)
    write = bool(args.execute) and _switch_on()
    summary = {"command": "nightly", "date": today.isoformat(), "execute": bool(args.execute),
               "switch": "record" if _switch_on() else "off"}
    ledger = store.ledger()
    with _job(store, write):
        if write:
            _ensure_ledger(ledger)
        summary["ledger"] = ledger.verify()
        cache = _load_cache(Path(args.data_dir))
        # 当前名单可以是空的:已经冻结的样本照常配对、盯修订,只是没有基金可学参数。
        profiles = _load_profiles(Path(args.data_dir), cache)
        # 配对与修订看账本里已经冻结的基金;当前参评名单只决定新观察哪些基金、给哪些基金学参数。
        paired = pairing.paired_labels(cache)
        latest = pairing.latest_official(cache)
        watch = frozenset((code, day) for code, days in latest.items() for day in days)
        state, nav_history = _resume_nav(store, ledger, today, watch)
        if write:
            previous, note = _training_gate(store, ledger, state.snapshots, clock)
        else:
            previous, note = store.load_snapshot()
        watched = set(profiles) | nightly.frozen_codes(state)
        new_rows, nav_history = pairing.observe(latest, nav_history, watched, state.observed)
        network = write and not args.no_network          # 试运行与开关关闭时不联网
        http = session or _session()
        etf_prev = _etf_prev_nav(http, nightly.iopv_checks_needed(state, paired), enabled=network)
        today_closed = trading_calendar.is_trading_day(today) and local.strftime("%H%M") >= contract.CAPTURE_WINDOW_END_HHMM
        stamp = clock()          # 本次净值观察与配对记录的时间:就是这批记录写进账本的时间
        entries = nightly.plan(
            state, paired=paired, latest=latest, baselines=pairing.baselines(cache), new_rows=new_rows,
            now_ts=format_ts(stamp), today=today, today_closed=today_closed, etf_prev_nav=etf_prev,
        )
        _include_resumed_labels(entries, nav_history)
        counts = {}
        for kind, _body in entries:
            counts[kind] = counts.get(kind, 0) + 1
        summary.update(records=counts, pending_before=len(state.pending), nav_rows=len(new_rows))

        factor_history = nightly.ingest_factor_history(state, store.load_factor_history())
        repaired = 0
        if network and profiles:
            factor_history, repaired = _repair_factor_history(
                http, factor_history, capture.required_codes(profiles), local,
            )
        summary["kline_requests"] = repaired
        # 第二来源交叉核对(开关打开才做):对不上的日子记进状态;训练用的历史把这些日子遮掉,落盘的历史不改。
        cross_state = None
        if _second_source_on():
            cross_state = store.load_second_source()
            if network and profiles:
                summary["second_source"] = _cross_check(
                    http, cross_state, factor_history, capture.required_codes(profiles), local)
            else:
                summary["second_source"] = {"skipped": True, "excluded_days": sum(
                    len(days) for days in cross_state["excluded"].values())}
        summary["topped_up_funds"] = (
            _top_up_new_funds(http, nav_history, profiles, state.pending, data_dir=args.data_dir, latest=latest)
            if network and profiles else [])
        training_factors = second_source.masked(factor_history, cross_state) if cross_state else factor_history
        training_nav, training_previous, summary["build_up"] = train_inputs(Path(args.data_dir), nav_history, previous)
        body = nightly.train(profiles, training_nav, training_factors, training_previous)
        summary.update(trained_funds=len(body["funds"]), train_cutoff=body["train_cutoff"],
                       previous_snapshot=note, rejected_params=sum(len(v) for v in body["rejected"].values()))
        unchanged = _same_training_result(previous, note, body)
        if not write:
            _emit({**summary, "result": "dry_run", "snapshot": "unchanged" if unchanged else "would_publish"})
            return EXIT_OK
        _save_observations(store, ledger, state, entries, nav_history, stamp)
        store.save_factor_history(factor_history, now)
        if cross_state is not None and "skipped" not in summary["second_source"]:
            store.save_second_source(cross_state, now)
        if (body["funds"] or body["rejected"]) and not unchanged:
            snapshot = store.publish_snapshot(body, clock())
            ledger.append([_snapshot_record(snapshot)], now=clock())
            summary["snapshot"] = snapshot["generation"]
        else:
            summary["snapshot"] = "unchanged" if unchanged else "nothing_trained"
        head = ledger.read_head()
        _emit({**summary, "result": "done", "head_seq": head["seq"] if head else 0,
               "head_hash": head["hash"] if head else ""})
    return EXIT_OK


# ── backfill ─────────────────────────────────────────────────────────
def cmd_backfill(args, *, clock=_utc_now, session=None) -> int:
    from core.candidate_lab import nightly

    now = clock()
    final = _bars_final_through(_beijing(now))
    store = LabStore(args.data_dir)
    cache = _load_cache(Path(args.data_dir))
    profiles = _load_profiles(Path(args.data_dir), cache)
    if not profiles:
        raise InputError("没有参评基金")
    codes = capture.required_codes(profiles)
    summary = {"command": "backfill", "execute": bool(args.execute), "funds": len(profiles),
               "factor_codes": len(codes), "max_requests": len(codes) + len(profiles) * args.pages}
    if not args.execute:
        _emit({**summary, "result": "dry_run"})
        return EXIT_OK
    http = session or _session()
    with store.job_lock():
        ledger = store.ledger()
        _ensure_ledger(ledger)
        state, nav_history = _resume_nav(store, ledger, _beijing(now).date())
        previous, note = _training_gate(store, ledger, state.snapshots, clock)
        factor_history = store.load_factor_history()
        cross_state = store.load_second_source() if _second_source_on() else None
        floor = _pending_floor(state.pending)
        latest = pairing.latest_official(cache)
        failed_codes, failed_funds, first = [], [], True
        for code in codes:
            if not first:
                time.sleep(REQUEST_INTERVAL_SECONDS)
            first = False
            try:
                rates = fetch_kline_rates(http, code, BACKFILL_KLINE_COUNT)
            except (requests.RequestException, InputError):
                rates = {}
            # 先并入(不能用的日子在这里标成空),再判这次算不算取到:一天能用的都没有也不能丢掉这些标记
            rows = factor_history.setdefault(code, {})
            merge_kline_rates(rows, rates, final)
            if not rows:
                factor_history.pop(code)
            if not any(rate is not None for day, rate in rates.items() if day <= final):
                failed_codes.append(code)
        for code in sorted(profiles):
            merged = _nav_pages(http, code, args.pages, data_dir=args.data_dir)
            if merged is None:
                failed_funds.append(code)
                continue
            _merge_history(nav_history.setdefault(code, {}), merged, floor.get(code), code=code, latest=latest)
        summary.update(failed_factor_codes=failed_codes, failed_funds=failed_funds)
        if len(failed_funds) > 0.2 * len(profiles) or len(failed_codes) > 0.2 * len(codes):
            raise InputError(f"回填失败过多: 因子 {len(failed_codes)}、基金 {len(failed_funds)};回填的历史没有写入")
        done = clock()
        store.save_factor_history(factor_history, done)
        store.save_nav_history(nav_history, done, observed_through=state.nav_seq)
        training_nav, training_previous, summary["build_up"] = train_inputs(Path(args.data_dir), nav_history, previous)
        # 回填复用已核对的隔离记录，与每晚重训一致，不改写原始历史。
        training_factors = second_source.masked(factor_history, cross_state) if cross_state else factor_history
        body = nightly.train(profiles, training_nav, training_factors, training_previous)
        summary.update(trained_funds=len(body["funds"]), train_cutoff=body["train_cutoff"],
                       previous_snapshot=note, rejected_params=sum(len(v) for v in body["rejected"].values()))
        if _same_training_result(previous, note, body):
            summary["snapshot"] = "unchanged"                  # 重跑回填、历史没变:不发新一代
        elif body["funds"] or body["rejected"]:
            snapshot = store.publish_snapshot(body, done)
            rows = ledger.append([_snapshot_record(snapshot, source="backfill")], now=clock())
            summary.update(snapshot=snapshot["generation"], head_seq=rows[-1]["seq"], head_hash=rows[-1]["hash"])
        _emit({**summary, "result": "done"})
    return EXIT_OK


# ── verify / status ──────────────────────────────────────────────────
def _replay(store, ledger, recompute=None) -> dict:
    """按记录重算全部预测:批次里的行情 + 所用代次的参数快照,必须得到记下来的同一组数。

    ``recompute`` 缺省是境内实例的重算函数(调用时才取,不在定义时绑死);海外实例传自己的。
    """
    recompute = capture.recompute if recompute is None else recompute
    batch, generations, checked, mismatched = None, {}, 0, []
    for row in ledger.iter_records(kinds=("batch", "fund_prediction")):
        if row["kind"] == "batch":
            batch = row["body"]
            continue
        fund = row["body"]
        if batch is None or batch["target_date"] != fund["date"]:
            raise ChainError(f"第 {row['seq']} 条预测找不到所属批次")
        funds = {}
        if batch["params"]["usable"]:
            generation = batch["params"]["generation"]
            if generation not in generations:
                snapshot = store.read_generation(generation)
                if snapshot["digest"] != batch["params"]["digest"]:
                    raise StoreError(f"第 {generation} 代参数快照的摘要与批次里记的不一致")
                generations[generation] = snapshot["funds"]
            funds = generations[generation]
        again = recompute(batch, fund, funds)
        checked += 1
        if any(again[key] != fund[key] for key in again):
            mismatched.append(row["seq"])
    return {"checked": checked, "mismatched": mismatched[:20], "mismatch_count": len(mismatched)}


def cmd_verify(args) -> int:
    store = LabStore(args.data_dir)
    ledger = store.ledger()
    report = ledger.verify()
    summary = {
        "command": "verify", "ledger": report,
        "snapshots": _check_snapshots(store, _registered_snapshots(ledger)),
        "histories": {"funds": len(store.load_nav_history()), "factors": len(store.load_factor_history())},
        "orphans": [path.name for path in ledger.orphans()],
        "contract_digest": contract.contract_digest(), "protocol_digest": contract.protocol_digest(),
    }
    if args.replay:
        summary["replay"] = _replay(store, ledger)
        if summary["replay"]["mismatch_count"]:
            _emit({**summary, "result": "replay_mismatch"})
            return EXIT_STORE
    _emit({**summary, "result": "ok"})
    return EXIT_OK


def cmd_status(args) -> int:
    store = LabStore(args.data_dir)
    counts, last_batch = {}, ""
    for row in store.ledger().iter_records():
        counts[row["kind"]] = counts.get(row["kind"], 0) + 1
        if row["kind"] == "batch":
            last_batch = row["body"]["target_date"]
    snapshot, note = store.load_snapshot()
    _emit({"command": "status", "records": counts, "last_batch": last_batch,
           "snapshot": snapshot["generation"] if snapshot else 0, "snapshot_note": note,
           "switch": "record" if _switch_on() else "off"})
    return EXIT_OK


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="候选记账台(境内攒数据)")
    parser.add_argument("--data-dir", default=str(ROOT / "data"))
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("capture", "nightly", "backfill"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--execute", action="store_true", help="真正写入;缺省只试运行")
        if name == "nightly":
            cmd.add_argument("--no-network", action="store_true", help="不做基期核对与日线补缺")
        if name == "backfill":
            cmd.add_argument("--pages", type=int, default=BACKFILL_NAV_PAGES, choices=range(1, 13))
    sub.add_parser("verify").add_argument("--replay", action="store_true", help="另按记录重算全部预测")
    sub.add_parser("status")
    args = parser.parse_args(argv)
    handler = {"capture": cmd_capture, "nightly": cmd_nightly, "backfill": cmd_backfill,
               "verify": cmd_verify, "status": cmd_status}[args.command]
    try:
        with market_facts.use_data_dir(args.data_dir):     # 官方市场证据跟着 --data-dir 走
            return handler(args)
    except JobBusy as exc:
        print(f"candidate_lab: {exc}", file=sys.stderr)
        return EXIT_BUSY
    except (ChainError, StoreError) as exc:
        print(f"candidate_lab: 记录层或参数文件不一致,拒绝写入: {exc}", file=sys.stderr)
        return EXIT_STORE
    except (InputError, NotImplementedError) as exc:
        print(f"candidate_lab: 输入不可用,本次任务的数据没有写入: {exc}", file=sys.stderr)
        return EXIT_INPUT


if __name__ == "__main__":
    sys.exit(main())
