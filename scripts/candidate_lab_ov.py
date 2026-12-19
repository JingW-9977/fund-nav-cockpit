#!/usr/bin/env python3
"""海外候选记账台的带外入口(统一估值系统分支二「海外攒数据」)。

两个互相独立的实例,用 ``--lab`` 选:``hk``(净值按港股当日收盘计)与 ``us``(净值按美股场次计)。
五个命令,缺省都是试运行(不写任何文件),加 ``--execute`` 才写:

    capture    收盘采样。hk:北京时间 16:15 ≤ 时刻 < 17:30;us:美东收盘 25 分钟之后、6 小时以内。
               只采「恰好对应一场」的净值日,同一目标日只记一批。
    nightly    每晚任务:观察官方净值 → 配对 → 登记修订、过期与缺口 → 重学参数 → 发布参数快照。
    backfill   历史回填(一次性):因子日线、汇率中间价与基金历史净值,回填后学出第一份参数。
    verify     完整核对记录层、参数快照与训练历史;加 --replay 另按记录重算全部预测。
    status     只读汇总。

总开关:环境变量 ``FC_CANDIDATE_LAB_OV=record`` 时 capture / nightly 的 ``--execute`` 才会写;
其它取值一律只试运行并以 0 退出。backfill 需要显式 ``--execute``,不看总开关。退出码同境内入口。

公共部分(取数的保护、任务锁、写前核对、参数快照的发布与登记、历史净值)直接用
``scripts/candidate_lab.py`` 里的同一批函数。只写 ``data/candidate_lab_hk/``、``data/candidate_lab_us/``
与各自的 ``*_head.json``。合同见 docs/CANDIDATE_LAB_OVERSEAS.md。
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import candidate_lab as base  # noqa: E402  (同目录的境内入口:公共函数的唯一实现)

from core.valuation import market_facts  # noqa: E402
from core.candidate_lab import capture, contract, fx_mid, nightly, pairing, universe  # noqa: E402
from core.candidate_lab import overseas as ov  # noqa: E402
from core.candidate_lab import local_backfill, second_source  # noqa: E402
from core.candidate_lab.chainlog import ChainError, format_ts  # noqa: E402
from core.candidate_lab.store import JobBusy, LabStore, StoreError  # noqa: E402
from core.valuation import evidence_ledger, session_schedule  # noqa: E402

SWITCH_ENV = "FC_CANDIDATE_LAB_OV"
SWITCH_RECORD = "record"
KLINE_URLS = {
    # 美股:这个接口的 hfq 参数给出不复权收盘价,并在每一行带上当日的除权信息。
    "us": "https://web.ifzq.gtimg.cn/appstock/app/usfqkline/get?param={symbol},day,,,{count},hfq",
    "hk": "https://web.ifzq.gtimg.cn/appstock/app/hkfqkline/get?param={symbol},day,,,{count},qfq",
}
# 同一个接口的前复权序列:只在分红行没有采样旁证时取来对照,不用它算收益。
REFERENCE_URLS = {
    "us": "https://web.ifzq.gtimg.cn/appstock/app/usfqkline/get?param={symbol},day,,,{count},qfq",
}
CAPTURE_KLINE_COUNT = 5
REPAIR_NAV_DAYS = 30                # 外盘因子每晚重算的净值日个数;境内因子补缺口也取这么长的日线
REPAIR_LOOKBACK_DAYS = 10           # 境内因子:最近这么多个净值日里有缺的才补
BACKFILL_DAYS = 300                 # 回填覆盖的净值日个数(训练窗口 120,留出余量)
LOCAL_BACKFILL_LIMIT = 4            # 每晚仅为补本币历史新增的长日线请求上限(另有必要的除权对照)
KLINE_SLACK_ROWS = 4                # 日线行数的余量:基期那一行、可能还在交易的一行,再多两行
US_NIGHTLY_DUE_HOUR = 12            # 北京时间这个钟点之后,前一个美东场次的采样窗口必然已经结束


def _switch_on() -> bool:
    return os.environ.get(SWITCH_ENV, "").strip() == SWITCH_RECORD


def _store(args, lab) -> LabStore:
    return LabStore(args.data_dir, lab.store_name)


def _load_profiles(lab, data_dir: Path, cache: dict) -> dict:
    profiles = {}
    for code, name in sorted(universe.fund_names(data_dir).items()):
        prof = ov.profile(code, name, cache.get(code))
        if ov.applicable(prof, lab):
            profiles[code] = prof
    return profiles


# ── 取数 ──────────────────────────────────────────────────────────────
def fetch_kline(session, code: str, count: int, *, market=None, symbol=None) -> dict:
    """一个外盘因子的日线 → ``ov.parse_kline`` 的结果。取不到或结构不对抛 InputError。

    ``market`` / ``symbol`` 缺省按现在的因子清单查;核已经冻结的预测时传批次里记下的那两项。
    """
    symbol, market = symbol or ov.kline_symbol(code), market or ov.market_of(code)
    if market not in KLINE_URLS or not symbol:
        raise base.InputError(f"{code} 不知道去哪里取日线")
    payload = base._json(base._get(session, KLINE_URLS[market].format(symbol=symbol, count=count)), "日线接口")
    try:
        return ov.parse_kline(payload, symbol)
    except ValueError as exc:
        raise base.InputError(str(exc)) from exc


def fetch_reference(session, code: str, count: int, *, market=None, symbol=None) -> dict:
    """一个外盘因子的前复权对照序列 → ``{日期: 前复权收盘}``。取不到或结构不对抛 InputError。"""
    symbol, market = symbol or ov.kline_symbol(code), market or ov.market_of(code)
    if market not in REFERENCE_URLS or not symbol:
        raise base.InputError(f"{code} 没有可取的前复权对照序列")
    payload = base._json(base._get(session, REFERENCE_URLS[market].format(symbol=symbol, count=count)), "日线接口")
    try:
        return ov.reference_closes(payload, symbol)
    except ValueError as exc:
        raise base.InputError(str(exc)) from exc


def _reference_or_none(session, code: str, count: int):
    """取对照序列;取不到返回 None(调用方按「没法核」处理)。"""
    time.sleep(base.REQUEST_INTERVAL_SECONDS)
    try:
        return fetch_reference(session, code, count)
    except (requests.RequestException, base.InputError):
        return None


def fetch_mid(session, start: date, end: date, *, with_safe: bool = True) -> tuple[dict, dict | None]:
    """[start, end] 的汇率中间价 → ``(主来源, 第二来源 | None)``。主来源取不到抛 InputError。

    采样时两个来源都取、逐值核对;回填与补历史只取主来源(``with_safe=False``)。
    """
    cfets, safe, cursor, first = {}, {}, start, True
    safe_ok = with_safe
    while cursor <= end:
        stop = min(cursor + timedelta(days=fx_mid.CFETS_MAX_SPAN_DAYS - 1), end)
        if not first:
            time.sleep(base.REQUEST_INTERVAL_SECONDS)
        first = False
        try:
            body = base._get(session, fx_mid.CFETS_URL, form=fx_mid.cfets_form(cursor, stop),
                             referer=fx_mid.CFETS_REFERER)
        except requests.RequestException as exc:
            raise base.InputError(f"中间价接口取不到: {type(exc).__name__}") from exc
        try:
            cfets.update(fx_mid.parse_cfets(base._json(body, "中间价接口")))
        except ValueError as exc:
            raise base.InputError(f"中间价接口: {exc}") from exc
        if safe_ok:
            try:
                time.sleep(base.REQUEST_INTERVAL_SECONDS)
                page = base._get(session, fx_mid.SAFE_URL, form=fx_mid.safe_form(cursor, stop), referer=fx_mid.SAFE_URL)
                safe.update(fx_mid.parse_safe(page.decode("utf-8", "replace")))
            except (requests.RequestException, base.InputError, ValueError):
                safe_ok = False                      # 第二来源取不到:单来源运行并在记录里标注
        cursor = stop + timedelta(days=1)
    return cfets, (safe if safe_ok else None)


class RecordedCloses:
    """对账用的收盘(批次里核对过现价的外盘收盘),从记录层按需读。

    读多早,由「这次实际取到的日线最早到哪一天」决定,不靠估:取到的每一行,只要本系统采到过那一场,
    就一定拿得到旁证。批次的目标净值日不早于它记下的场次日,所以按目标净值日 ≥ 那一天取批次不会漏。
    已经读过更早的范围就不重复读。只读,边读边核校验链。
    """

    def __init__(self, ledger):
        self.ledger, self.since, self.closes = ledger, None, {}

    def covering(self, since: str) -> dict:
        if self.since is None or since < self.since:
            self.closes = ov.recorded_closes(
                row["body"] for row in self.ledger.iter_records(kinds=("batch",)) if row["body"]["target_date"] >= since)
            self.since = since
        return self.closes


def _closes_for(recorded, series) -> dict:
    """``series``(若干条取到的日线)覆盖到的范围内的对账收盘;没有记录层(``recorded`` 为 None)时为空。"""
    earliest = min((parsed["rows"][0][0] for parsed in series if parsed and parsed.get("rows")), default="")
    return recorded.covering(earliest) if recorded is not None and earliest else {}


def fetch_facts(session, lab, codes, target: date, session_day: str, recorded=None) -> tuple[dict, dict]:
    """本轮全部因子的收盘事实 → ``(quotes, 取数概况)``。每一项都带 ``market`` 与 ``problem``。

    ``recorded``:``RecordedCloses``,用来核这次取到的日线有没有被改写过。日线全部取回来之后,
    按实际取到的最早一行去载入之前批次记下的收盘,再逐个因子判。
    """
    started = base._utc_now()
    target_iso, compact = target.isoformat(), target.strftime("%Y%m%d")
    quotes, requests_made, failed = {}, 0, 0
    cn_codes = [code for code in codes if ov.market_of(code) == "cn"]
    if cn_codes:
        live, meta = base.fetch_quotes(session, cn_codes)
        requests_made, failed = meta["requests"], meta["failed_requests"]
        for code in cn_codes:
            quote = live.get(code)
            quotes[code] = ({**quote, "market": "cn", "problem": capture.close_quote_problem(quote, compact)}
                            if quote is not None else {"market": "cn", "problem": "no_quote"})
    fetched = {}
    for code in codes:
        market = ov.market_of(code)
        if market == "cn":
            continue
        day, why = ov.leg_session(lab, market, target_iso, session_day)     # 与回填用的是同一个判定
        fact = ov.fact_stub(code, day)
        if why:
            quotes[code] = {**fact, "problem": why}
            continue
        time.sleep(base.REQUEST_INTERVAL_SECONDS)
        requests_made += 1
        try:
            fetched[code] = (day, fetch_kline(session, code, CAPTURE_KLINE_COUNT))
        except (requests.RequestException, base.InputError):
            failed += 1
            quotes[code] = {**fact, "problem": "fetch_failed"}
    closes = _closes_for(recorded, [parsed for _day, parsed in fetched.values()])
    references = 0
    for code, (day, parsed) in fetched.items():
        reference = None
        if ov.needs_reference(parsed["rows"], closes.get(code), day):     # 这一场有分红、之前没有采样旁证
            requests_made += 1
            references += 1
            reference = _reference_or_none(session, code, CAPTURE_KLINE_COUNT)
            failed += reference is None
        close_hhmm = session_schedule.session_close_hhmm(ov.market_of(code), day.replace("-", ""))
        quotes[code] = ov.session_fact(code, parsed, day, close_hhmm, closes.get(code), reference)
    meta = {"started_at": format_ts(started), "finished_at": format_ts(base._utc_now()), "requests": requests_made,
            "failed_requests": failed, "reference_requests": references, "codes": len(codes)}
    return quotes, meta


# ── capture ──────────────────────────────────────────────────────────
def cmd_capture(args, *, clock=base._utc_now, session=None) -> int:
    lab = ov.LABS[args.lab]
    now = clock()
    target_iso, session_day, why = ov.capture_target(lab, now)
    summary = {"command": "capture", "lab": lab.name, "target_date": target_iso, "session": session_day,
               "execute": bool(args.execute), "switch": "record" if _switch_on() else "off"}
    if why:
        base._emit({**summary, "result": why})          # 不在窗口、不是恰好一场、日历判不清:都不算失败
        return base.EXIT_OK
    target = date.fromisoformat(target_iso)
    store = _store(args, lab)
    write = bool(args.execute) and _switch_on()
    with base._job(store, write):
        ledger = store.ledger()
        if write:
            base._ensure_ledger(ledger)
        registered, observed = {}, set()
        for row in ledger.iter_records(kinds=("batch", "snapshot", "nav_obs")):
            if row["kind"] == "snapshot":
                registered[row["body"]["generation"]] = row["body"]["digest"]
            elif row["kind"] == "nav_obs":
                # 记录层里已经观察到过这一天或更晚的官方净值(哪怕训练历史还没来得及落盘)
                observed.update(code for code, day, *_rest in row["body"]["rows"] if day >= target_iso)
            elif row["body"]["target_date"] == target_iso:
                base._emit({**summary, "result": "already_captured", "batch_seq": row["seq"]})
                return base.EXIT_OK
        cache = base._load_cache(Path(args.data_dir))
        profiles = _load_profiles(lab, Path(args.data_dir), cache)
        if not profiles:
            base._emit({**summary, "result": "no_funds"})
            return base.EXIT_OK
        http = session or base._session()
        codes = ov.required_codes(lab, profiles)
        quotes, fetch_meta = fetch_facts(http, lab, codes, target, session_day, RecordedCloses(ledger))
        valid = ov.valid_count(quotes, codes)
        fetch_meta["valid_close_facts"] = valid
        if valid < ov.MIN_VALID_COVERAGE * len(codes):
            raise base.InputError(f"合格的收盘事实只有 {valid} / {len(codes)}")
        prev_day = universe.trading_days_before(target, 1)[0]
        if all(prof.get("fx_hedged") is True for prof in profiles.values()):
            cfets, safe = {}, None
        else:
            cfets, safe = fetch_mid(http, date.fromisoformat(prev_day), target)
        fx_leg = fx_mid.leg(cfets, safe, prev_day, target_iso)
        snapshot, note = store.load_snapshot()
        known = {code: set(days) for code, days in evidence_ledger.known_official_dates(cache).items()}
        for code in observed:
            known.setdefault(code, set()).add(target_iso)
        frozen = clock()          # 预测冻结时间:行情与汇率取完之后
        if ov.capture_target(lab, frozen) != (target_iso, session_day, ""):
            raise base.InputError("取完行情已出采样窗口")
        entries = ov.build_batch(
            lab=lab, target=target, session=session_day, now=frozen, profiles=profiles,
            nav_history=store.load_nav_history(), quotes=quotes, fx_leg=fx_leg, snapshot=snapshot,
            snapshot_note=note, registered_snapshots=registered, known_official=known, fetch_meta=fetch_meta,
        )
        batch = entries[0][1]
        predictions = sum(len(body["preds"]) for kind, body in entries if kind == "fund_prediction")
        summary.update(
            funds=batch["funds"], eligible_funds=batch["eligible_funds"], facts=len(quotes), valid_close_facts=valid,
            fx_check=fx_leg["check"], params=batch["params"].get("generation", 0),
            params_usable=batch["params"]["usable"], predictions=predictions,
        )
        if not predictions:
            raise base.InputError("没有任何一只基金出得了预测")
        if not write:
            base._emit({**summary, "result": "dry_run"})
            return base.EXIT_OK
        rows = ledger.append(entries, now=frozen)
        base._emit({**summary, "result": "captured", "batch_seq": rows[0]["seq"], "head_seq": rows[-1]["seq"],
                    "head_hash": rows[-1]["hash"]})
        return base.EXIT_OK


# ── nightly ──────────────────────────────────────────────────────────
def _last_due(lab, local: datetime) -> date:
    """采样窗口已经过去的最后一个目标净值日。"""
    today = local.date()
    if lab.name == "hk":
        return today if local.strftime("%H%M") >= ov.HK_WINDOW_END_HHMM else today - timedelta(days=1)
    return today - timedelta(days=1 if local.hour >= US_NIGHTLY_DUE_HOUR else 2)


def _recent_single_days(lab, last_due: date, count: int) -> list[str]:
    """``last_due`` 及之前最近 ``count`` 个 A 股交易日里「恰好一场」的净值日(升序)。"""
    days = [day for day in universe.trading_days_before(last_due + timedelta(days=1), count)]
    return sorted(day for day in days if not ov.day_status(lab, day)["reason"])


def _identity(code: str, fact=None) -> tuple:
    """取日线用的身份 ``(市场, 日线代码)``。给了批次里冻结的事实就用冻结的那两项,缺的才按现在的清单补。"""
    fact = fact if isinstance(fact, dict) else {}
    return fact.get("market") or ov.market_of(code), fact.get("symbol") or ov.kline_symbol(code)


def _fetch_foreign(session, identities: dict, count: int) -> dict:
    """按身份取外盘日线 → ``{(市场, 日线代码): ov.parse_kline 的结果 | None}``;取不到的记 None。

    ``identities``:``{(市场, 日线代码): 因子代码}``。同一个因子在现在的清单里与在某个冻结批次里的日线代码
    不一样时,是两个身份、各取各的:训练历史用现在的,核冻结的预测用冻结的。
    """
    out = {}
    for market, symbol in sorted(identities, key=lambda item: (str(item[0]), str(item[1]))):
        if out:
            time.sleep(base.REQUEST_INTERVAL_SECONDS)
        try:
            out[(market, symbol)] = fetch_kline(session, identities[(market, symbol)], count, market=market, symbol=symbol)
        except (requests.RequestException, base.InputError):
            out[(market, symbol)] = None
    return out


def _span(last_due: date, nav_days: int) -> list[str]:
    """``last_due`` 及之前最近 ``nav_days`` 个净值日,前面再带一天作汇率与收益的基期(升序)。"""
    return universe.trading_days_before(last_due + timedelta(days=1), nav_days + 1)[::-1]


def _kline_count(span, today: date) -> int:
    """覆盖这段净值日要取多少行日线:从基期那天到今天的工作日个数,加余量。

    各个市场的场次只会比工作日少(还有各自的休市),所以这个数只多不少;A 股长假期间外盘照常开市的
    那些场次也在里面。
    """
    start = date.fromisoformat(span[0])
    weekdays = sum(1 for offset in range((today - start).days + 1) if (start + timedelta(days=offset)).weekday() < 5)
    return weekdays + KLINE_SLACK_ROWS


def _history_inputs(session, codes, count: int, *, parsed=None, recorded=None) -> dict:
    """这些因子的日线历史 → ``{"local": 外盘因子的本币收益, "cn": 境内因子的涨跌, "failed": {整条没用上的代码: 原因},
    "partial": {有公司行动的口径没着落、到那一天为止都没出数的代码: 原因}, "references": 对照序列的请求数}``。

    ``parsed`` 里已经有的外盘日线(今晚取过的)直接用,不重复请求;``recorded`` 是 ``RecordedCloses``:
    日线都到手之后,按实际取到的最早一行载入采样时记下的收盘去对。有分红行没有采样旁证的因子,
    另取同一供应商的前复权序列来核口径。

    「不让写新值」与「拿掉明确不能用的日子」是两回事:一条日线今晚整条不能用(没核上是不复权序列、
    对照显示已经复权过),它里面明确不能用的日子(``ov.unusable_days``,只看日期与除权信息)照样报出来,
    让调用方把已有的值拿掉;境内因子一天能用的都没有时,日线说明不能用的日子同样要传下去。
    """
    parsed = parsed or {}
    out = {"local": {}, "cn": {}, "failed": {}, "partial": {}, "references": 0}
    first, usable = True, {}
    for code in codes:
        market = ov.market_of(code)
        if code in parsed:
            series = parsed[code]
        else:
            if not first:
                time.sleep(base.REQUEST_INTERVAL_SECONDS)
            first = False
            try:
                if market == "cn":
                    rates = base.fetch_kline_rates(session, code, count)
                    if rates:
                        out["cn"][code] = rates          # 里面的 None(上一行不是上一个交易日)也要传下去
                    if not any(rate is not None for rate in rates.values()):
                        out["failed"][code] = "no_rows"
                    continue
                series = fetch_kline(session, code, count)
            except (requests.RequestException, base.InputError):
                out["failed"][code] = "fetch_failed"
                continue
        if series is None:
            out["failed"][code] = "fetch_failed"
            continue
        rows, problem = ov.history_rows(series)
        if problem:
            out["failed"][code] = problem                # 不能确认是不复权序列:不写新值,只拿掉明确不能用的日子
            out["local"][code] = dict.fromkeys(ov.unusable_days(series.get("rows") or [], market))
        else:
            # 价格没核上而没用的最后一行:价格不用,但它那天的公司行动照样算(里面有分红的话,之前的日子要等它有着落)
            usable[code] = (rows, (series.get("rows") or [])[len(rows):])
    closes = _closes_for(recorded, [{"rows": rows} for rows, _trailing in usable.values()])
    for code, (rows, trailing) in usable.items():
        market, evidence, reference = ov.market_of(code), closes.get(code), None
        if ov.unconfirmed_dividend_rows(rows, evidence):         # 有分红行没有采样旁证:取对照序列来核
            out["references"] += 1
            reference = _reference_or_none(session, code, count)
        _hold, problem = ov.basis_check(rows, evidence, reference, trailing)
        if problem == "adjusted_series_suspected":       # 对照显示这条日线已经复权过:整条不写新值
            out["failed"][code] = problem
            out["local"][code] = dict.fromkeys(ov.unusable_days(rows, market))
            continue
        if problem:                                      # 有公司行动的口径没着落:到那一行为止都不出数,只写它之后的
            out["partial"][code] = problem
        out["local"][code] = ov.history_rates(rows, market, evidence, reference, trailing)
    return out


def _fill_factor_history(session, lab, history: dict, codes, last_due: date, nav_days: int, today: date, *,
                         parsed=None, recorded=None, mid=None, include_local=False, local_only=False) -> dict:
    """按与采样相同的口径,用日线和中间价算这些因子最近 ``nav_days`` 个净值日的历史。

    → ``{"failed": {代码: 原因}, "partial": {代码: 原因}, "written": 写入或改动的格数, "removed": 拿掉的格数,
    "reference_requests": …}``。
    外盘因子以这次取到的日线为准:算得出的覆盖已有的值(迟到的除权信息在这里纠正),明确不能用的把已有的
    值拿掉。境内因子只补缺,已有的值不覆盖;日线里上一行不是上一个交易日的日子标成空(不删:每晚还会从批次
    并入境内因子,删掉会被并回来;标成空的日子并入时不覆盖,训练时不用)。
    ``mid`` 是调用方已经取好的中间价;传空字典表示中间价没取到——这时外盘因子算不出新值,但「拿掉明确
    不能用的日子」照做,不让取不到中间价挡住这一步。不传就自己取,取不到抛 InputError。
    """
    span = _span(last_due, nav_days)
    if mid is None:
        mid = {}
        if any(ov.market_of(code) != "cn" for code in codes):
            mid, _safe = fetch_mid(session, date.fromisoformat(span[0]), last_due, with_safe=False)
    inputs = _history_inputs(session, codes, _kline_count(span, today), parsed=parsed, recorded=recorded)
    written = removed = 0
    for code, rows in ov.backfill_factor_history(lab, inputs["local"], inputs["cn"], mid, span,
                                                  include_local=include_local).items():
        if local_only and not code.startswith("local:"):
            continue
        target = history.setdefault(code, {})
        foreign = ov.market_of(code) != "cn"
        for day, rate in rows.items():
            if rate is None:
                removed += target.get(day) is not None
                if foreign:
                    target.pop(day, None)
                else:
                    target[day] = None               # 境内因子:标成空,批次并入时不会把它盖回去
            elif foreign:
                written += target.get(day) != rate
                target[day] = rate
            elif target.get(day) is None:
                target[day] = rate
                written += 1
        if not target:
            history.pop(code)
    return {"failed": inputs["failed"], "partial": inputs["partial"], "written": written, "removed": removed,
            "reference_requests": inputs["references"]}


def _extend_local_history(store, history, foreign, today, fill):
    """只隔离额外长请求的额度异常。额度不明时不再取，不影响近期重算、观察与配对。"""
    waiting = {code: days for code in foreign
               if len(days := local_backfill.usable_days(history, code)) < contract.TRAIN_MIN_ROWS}
    try:
        previous = store.load_local_backfill()
    except StoreError:
        return {"local_backfill_error": "quota_unreadable", "local_backfill": [], "local_deferred": sorted(waiting)}

    selected, state = local_backfill.reserve(previous, waiting, today, LOCAL_BACKFILL_LIMIT)
    if selected or (previous and previous["stopped"] != state["stopped"]):
        try:
            store.save_local_backfill(state)  # 实例任务锁内先记额度，进程退出后也不能多取
        except (OSError, StoreError, ValueError):
            return {"local_backfill_error": "quota_reserve_failed", "local_backfill": [],
                    "local_deferred": sorted(waiting)}

    fill(selected, BACKFILL_DAYS, local_only=True)
    report = {"local_backfill": selected, "local_used": state["used"]}
    if state["day"] == today.isoformat() and local_backfill.settle(state, history, waiting, selected):
        try:
            store.save_local_backfill(state)
        except (OSError, StoreError, ValueError):
            # 预占已写入，保留实际取过的名单和历史，不把未确认落盘的重试进度报成事实。
            return {**report, "local_backfill_error": "quota_settle_failed",
                    "local_deferred": sorted(set(waiting) - set(selected))}
    stopped = set(state["stopped"]) & set(waiting)
    return {**report, "local_deferred": sorted(set(waiting) - set(selected) - stopped),
            "local_stopped": sorted(stopped), "local_retry_after": {
                code: row["after"] for code, row in state["retry"].items()
                if code in waiting and row["after"] > today.isoformat()}}


def _repair_factor_history(session, lab, history: dict, codes, last_due: date, today: date, parsed: dict,
                           recorded, *, store, include_local=False) -> dict:
    """每晚更新因子历史(就地改 ``history``)→ 汇总里的 ``factor_history``:

    ``{"codes": 处理的因子个数, "failed_codes": {整条没用上的代码: 原因}, "partial_codes": {个别分红日没核上的代码: 原因},
    "written": …, "removed": …, "reference_requests": …}``,中间价取不到时另有 ``fx_error``。

    - 外盘因子:用今晚取的日线(``parsed``)把最近 ``REPAIR_NAV_DAYS`` 个净值日重算一遍。它们不从采样批次
      进训练历史。
    - 历史太短的因子(新出现的锚):回填一整段。
    - 境内因子:最近若干个净值日缺的日子(采样缺口)用日线补。

    中间价只取一遍;取不到不抛出、记进 ``fx_error``,其余照做——外盘因子今晚算不出新值,
    但日线已经说明不能用的日子照样拿掉。
    """
    recent = _recent_single_days(lab, last_due, REPAIR_LOOKBACK_DAYS)
    short = [code for code in codes if len(history.get(code) or {}) < contract.TRAIN_MIN_ROWS]
    foreign = [code for code in codes if code not in short and ov.market_of(code) != "cn"]
    # 先照常重算近期历史，再看本币列仍缺哪些旧日。
    gaps = [code for code in codes if code not in short and ov.market_of(code) == "cn"
            and any(day not in (history.get(code) or {}) for day in recent)]
    report = {"codes": len(short) + len(foreign) + len(gaps), "failed_codes": {}, "partial_codes": {}, "written": 0,
              "removed": 0, "reference_requests": 0}
    mid = {}
    short_foreign = any(ov.market_of(code) != "cn" for code in short)
    if foreign or short_foreign:
        start = _span(last_due, BACKFILL_DAYS if short_foreign else REPAIR_NAV_DAYS)[0]
        try:
            mid, _safe = fetch_mid(session, date.fromisoformat(start), last_due, with_safe=False)
        except (requests.RequestException, base.InputError) as exc:
            report["fx_error"] = str(exc)

    def fill(group, nav_days, reuse=None, *, local_only=False):
        if not group:
            return
        done = _fill_factor_history(session, lab, history, group, last_due, nav_days, today, parsed=reuse,
                                    recorded=recorded, mid={} if local_only else mid, include_local=include_local,
                                    local_only=local_only)
        report["failed_codes"].update(done["failed"])
        report["partial_codes"].update(done["partial"])
        report["reference_requests"] += done["reference_requests"]
        report["written"] += done["written"]
        report["removed"] += done["removed"]

    fill(short, BACKFILL_DAYS)
    fill(foreign, REPAIR_NAV_DAYS, parsed)
    fill(gaps, REPAIR_NAV_DAYS)
    if include_local:
        report.update(_extend_local_history(store, history, foreign, today, fill))
    return report


def _nav_legs(lab, market: str, nav_days) -> dict:
    """这些净值日各取这个市场的哪一场、它的上一场是哪一场 → ``{净值日: (场次, 上一场)}``;判不清的净值日不在里面。"""
    out = {}
    for day in nav_days:
        status = ov.day_status(lab, day)
        if status["reason"]:
            continue
        leg_day, why = ov.leg_session(lab, market, day, status["sessions"][0])
        prev_day = ov.prev_session(market, leg_day) if not why else ""
        if not why and prev_day:
            out[day] = (leg_day, prev_day)
    return out


def _cross_check(session, lab, state: dict, codes, parsed: dict, last_due: date, today: date, *,
                 history: dict, local: datetime) -> dict:
    """这个实例全部因子的第二来源交叉核对(v1.15.2;开关与境内记账台同一个)→ 本次汇总,结果记进 ``state``。

    外盘因子比的是两家的原始收盘价(``second_source`` 文首有说明)。美股因子每晚核 ``OVERSEAS_CHECK_BUDGET`` 个、
    各比最近 ``BAR_COUNT`` 场;港股指数每晚都核:v1.16.0 起先取东方财富的历史日线(一段),取不到才退回新浪实时行情
    (每晚只有最新两场)。两种来源取到的收盘都记进状态攒成一段(``remember_closes``)再比。还没定稿的场次不比:美股当天那一场此刻还在交易;港股收市之后(``HK_FINAL_HHMM``)当天那一场就定稿。
    一个净值日要「这一场与上一场」两个收盘都核过才算核过;一个都凑不出的不记成核过(``insufficient``),下次再核。
    境内因子(跨境 ETF、境内指数;训练历史 ``history`` 里它们就是当日涨跌)走境内记账台的同一段:两家各用自己的
    收盘价算涨跌幅再比,每晚最多 ``CHECK_BUDGET`` 个。
    取不到的下次再核,不影响当晚其它工作。对不上的净值日记进状态,训练时遮掉,落盘的因子历史不改。
    """
    summary = {"sources": [second_source.US_SOURCE_NAME, second_source.HK_BARS_SOURCE_NAME,
                           second_source.HK_SOURCE_NAME, second_source.SOURCE_NAME],
               "requests": 0,
               "checked_codes": 0, "checked_days": 0, "mismatched": {}, "unavailable": [], "insufficient": [],
               "uncovered": sorted(code for code in codes if ov.market_of(code) != "cn"
                                    and not second_source.overseas_kind(code))}
    state["source"] = "+".join(summary["sources"])
    nav_days = _span(last_due, REPAIR_NAV_DAYS)
    stamp = today.isoformat()
    hk_closed_today = local.date() == today and local.strftime("%H%M") >= second_source.HK_FINAL_HHMM

    def final(code, day):
        """这一场的收盘是否已经定稿:更早的都是;当天的只有港股收市之后才是(美股那一场此刻还在交易)。"""
        return day < stamp or (day == stamp and ov.market_of(code) == "hk" and hk_closed_today)

    def local_closes(code):
        series = parsed.get(code)
        rows = series.get("rows") if isinstance(series, dict) else None
        return {day: close for day, close, _info in rows or [] if final(code, day)}

    def settle(code, second):
        local = local_closes(code)
        recent = set(sorted(local)[-second_source.BAR_COUNT:])
        sessions = second_source.compare_closes({day: local[day] for day in recent},
                                                {day: close for day, close in second.items() if final(code, day)})
        if not sessions["checked"]:
            summary["unavailable"].append(code)
            return
        result = second_source.nav_day_result(sessions, _nav_legs(lab, ov.market_of(code), nav_days))
        if not result["checked"]:
            # 比上了几场,却凑不出一个完整的净值日:不记成核过(之前对不上的日子也不因此放回训练),下次再核
            summary["insufficient"].append(code)
            return
        second_source.record(state, code, result, stamp)
        summary["checked_codes"] += 1
        summary["checked_days"] += len(result["checked"])
        if result["mismatched"]:
            summary["mismatched"][code] = sorted(result["mismatched"])

    for code in second_source.due_overseas(codes, state):
        if summary["requests"]:
            time.sleep(base.REQUEST_INTERVAL_SECONDS)
        summary["requests"] += 1
        try:
            body = base._get(session, second_source.US_URL,
                             params=second_source.us_params(second_source.us_symbol(code)),
                             referer=second_source.REFERER)
            second = second_source.parse_us_bars(body.decode("utf-8", "replace"))
        except (requests.RequestException, base.InputError):
            second = {}
        settle(code, second)
    # 港股指数:先取东方财富的历史日线(一段,生产可达);取不到或没登记的,退回新浪实时行情(只有最新两场)。
    hk_codes = []
    for code in sorted(code for code in codes if second_source.overseas_kind(code) == "hk"):
        query, bars = second_source.hk_bars_params(code), {}
        if query is not None:
            if summary["requests"]:
                time.sleep(base.REQUEST_INTERVAL_SECONDS)
            summary["requests"] += 1
            try:
                bars = second_source.parse_hk_bars(
                    base._get(session, second_source.HK_BARS_URL, params=query, referer=second_source.HK_BARS_REFERER),
                    code)
            except (requests.RequestException, base.InputError):
                bars = {}
        if bars:
            settle(code, second_source.remember_closes(
                state, code, {day: close for day, close in bars.items() if final(code, day)}))
        else:
            hk_codes.append(code)
    if hk_codes:
        if summary["requests"]:
            time.sleep(base.REQUEST_INTERVAL_SECONDS)
        summary["requests"] += 1
        try:
            body = base._get(session, second_source.HK_URL + second_source.hk_symbols(hk_codes),
                             referer=second_source.REFERER)
            quotes = second_source.parse_hk_quotes(body.decode("gbk", "replace"))
        except (requests.RequestException, base.InputError):
            quotes = {}
        for code in hk_codes:
            quote = quotes.get(code)
            if quote is None:
                summary["unavailable"].append(code)
                continue
            fresh = {quote["day"]: quote["close"]} if final(code, quote["day"]) else {}
            prev_day = ov.prev_session("hk", quote["day"])
            if prev_day:
                fresh[prev_day] = quote["prev_close"]
            settle(code, second_source.remember_closes(state, code, fresh))
    cn_codes = [code for code in codes if ov.market_of(code) == "cn"]
    if cn_codes:
        if summary["requests"]:
            time.sleep(base.REQUEST_INTERVAL_SECONDS)
        domestic = base._cross_check(session, state, history, cn_codes, local)
        for key in ("requests", "checked_codes", "checked_days"):
            summary[key] += domestic[key]
        summary["mismatched"].update(domestic["mismatched"])
        summary["unavailable"].extend(domestic["unavailable"])
        summary["insufficient"].extend(domestic["insufficient"])
    summary["excluded_days"] = sum(len(days) for days in state["excluded"].values())
    return summary


def _due_predictions(state, paired: dict) -> dict:
    """今晚要配对的预测:还在等、而官方标签已经到了的。"""
    return {key: row for key, row in state.pending.items() if key[1] in (paired.get(key[0]) or {})}


def _action_legs(batch: dict, prediction_body: dict) -> set:
    """这条预测用到的腿里要核公司行动的那些(按批次里冻结的事实判,见 ``ov.needs_action_check``)。"""
    quotes = batch.get("quotes") or {}
    return {leg for used in (prediction_body.get("legs") or {}).values() for leg in used
            if ov.needs_action_check(leg, quotes.get(leg))}


def _due_identities(state, paired: dict) -> dict:
    """今晚要配对的预测里要核公司行动的腿 → ``{(市场, 日线代码): 因子代码}``,身份取批次里冻结的。"""
    out = {}
    for (_code, day), row in _due_predictions(state, paired).items():
        batch = state.recent_batches.get(day)
        for leg in _action_legs(batch, row["body"]) if batch else ():
            out.setdefault(_identity(leg, batch["quotes"].get(leg)), leg)
    return out


def _late_event_exclusions(state, paired: dict, fetched: dict) -> dict:
    """今晚要配对的预测里,哪些候选用到了「采样之后公司行动有变」的美股 ETF → ``{(代码, 目标日): {候选: 原因}}``。

    ``fetched`` 是今晚重新取的外盘日线,按 ``(市场, 日线代码)`` 存。每条腿拿它在那个批次里冻结的身份去找:
    现在的清单把日线代码改了、或者把这只 ETF 移走了,核的仍是当时那个标的。没取(试运行、人工加了
    --no-network)或没取到的没法核对,用到它的候选按「没核对」排除。
    """
    out = {}
    for (code, day), row in sorted(_due_predictions(state, paired).items()):
        batch = state.recent_batches.get(day)
        if batch is None:
            continue
        legs = _action_legs(batch, row["body"])
        changed, unverified = ov.late_events(
            batch, {leg: fetched.get(_identity(leg, batch["quotes"].get(leg))) for leg in legs})
        reasons = ov.exclusions_for(row["body"], changed, unverified)
        if reasons:
            out[(code, day)] = reasons
    return out


def _publish(store, ledger, lab, body: dict, clock, **extra) -> dict:
    snapshot = store.publish_snapshot(body, clock(), contract_digest=ov.contract_digest(lab),
                                      candidates_digest=ov.candidates_digest(lab),
                                      contract_version=ov.OV_CONTRACT_VERSION)
    rows = ledger.append([base._snapshot_record(snapshot, **extra)], now=clock())
    return {"generation": snapshot["generation"], "head_seq": rows[-1]["seq"], "head_hash": rows[-1]["hash"]}


def cmd_nightly(args, *, clock=base._utc_now, session=None) -> int:
    lab = ov.LABS[args.lab]
    now = clock()
    local = base._beijing(now)
    today = local.date()
    store = _store(args, lab)
    write = bool(args.execute) and _switch_on()
    summary = {"command": "nightly", "lab": lab.name, "date": today.isoformat(), "execute": bool(args.execute),
               "switch": "record" if _switch_on() else "off"}
    ledger = store.ledger()
    with base._job(store, write):
        if write:
            base._ensure_ledger(ledger)
        summary["ledger"] = ledger.verify()
        cache = base._load_cache(Path(args.data_dir))
        profiles = _load_profiles(lab, Path(args.data_dir), cache)
        paired = pairing.paired_labels(cache)
        latest = pairing.latest_official(cache)
        watch = frozenset((code, day) for code, days in latest.items() for day in days)
        state, nav_history = base._resume_nav(store, ledger, today, watch)
        if write:
            previous, note = base._training_gate(store, ledger, state.snapshots, clock)
        else:
            previous, note = store.load_snapshot()
        watched = set(profiles) | nightly.frozen_codes(state)
        new_rows, nav_history = pairing.observe(latest, nav_history, watched, state.observed)
        network = write and not args.no_network          # 试运行与开关关闭时不联网
        http = session or base._session()
        codes = ov.required_codes(lab, profiles) if profiles else []
        last_due = _last_due(lab, local)
        # 外盘因子的日线每晚取一遍,两处用:核迟到的公司行动、重算最近一段训练历史。
        # 要取的 = 现在参评基金用到的因子 ∪ 今晚要配对的预测当时用到的美股 ETF:已经冻结的预测核不核得了,
        # 不能取决于之后持仓名单的变化。
        # 按身份(市场, 日线代码)取:训练历史用现在清单里的身份;核冻结的预测用批次里记下的身份——
        # 那只 ETF 之后被移出清单、或者日线代码改了,核的仍是当时那个标的。两边身份相同的只取一遍。
        current = {code: _identity(code) for code in codes if ov.market_of(code) != "cn"}
        identities = {**_due_identities(state, paired), **{identity: code for code, identity in current.items()}}
        rows_needed = _kline_count(_span(last_due, REPAIR_NAV_DAYS), today)
        fetched = _fetch_foreign(http, identities, rows_needed) if network else {}
        parsed = {code: fetched.get(identity) for code, identity in current.items()} if network else {}
        exclusions = _late_event_exclusions(state, paired, fetched)
        stamp = clock()
        entries = nightly.plan(
            state, paired=paired, latest=latest, baselines=pairing.baselines(cache), new_rows=new_rows,
            now_ts=format_ts(stamp), today=today, today_closed=True, etf_prev_nav={}, last_due=last_due,
            gap_reason=lambda day: ov.gap_reason(lab, day), exclusions=exclusions,
        )
        base._include_resumed_labels(entries, nav_history)
        counts = {}
        for kind, _body in entries:
            counts[kind] = counts.get(kind, 0) + 1
        summary.update(records=counts, pending_before=len(state.pending), nav_rows=len(new_rows),
                       kline_requests=len(fetched), excluded_predictions=len(exclusions))
        factor_history = ov.ingest_factor_history(state.recent_batches, store.load_factor_history(), state.evicted)
        if network and profiles:
            # 日线或中间价今晚取不到的,都记在这份汇总里(failed_codes / fx_error),不挡配对、登记与观察。
            summary["factor_history"] = _repair_factor_history(
                http, lab, factor_history, codes, last_due, today, parsed, RecordedCloses(ledger), store=store,
                include_local=any(p.get("fx_hedged") is True for p in profiles.values()))
        else:
            summary["factor_history"] = {"codes": 0, "failed_codes": {}, "partial_codes": {}, "written": 0, "removed": 0,
                                         "reference_requests": 0, "skipped": True}
        summary["topped_up_funds"] = (
            base._top_up_new_funds(http, nav_history, profiles, state.pending, data_dir=args.data_dir, latest=latest)
            if network and profiles else [])
        # 第二来源交叉核对(开关打开才做,与境内记账台同一个开关):对不上的净值日记进状态;训练用的历史把这些
        # 日子遮掉,落盘的历史不改。不开时不联网、不读写状态,训练输入与之前相同。
        cross_state = None
        if base._second_source_on():
            cross_state = store.load_second_source()
            if network and profiles:
                summary["second_source"] = _cross_check(http, lab, cross_state, codes, parsed, last_due, today,
                                                        history=factor_history, local=local)
            else:
                summary["second_source"] = {"skipped": True, "excluded_days": sum(
                    len(days) for days in cross_state["excluded"].values())}
        training_factors = second_source.masked(factor_history, cross_state) if cross_state else factor_history
        training_nav, training_previous, summary["build_up"] = base.train_inputs(Path(args.data_dir), nav_history, previous)
        body = ov.train(lab, profiles, training_nav, training_factors, training_previous)
        summary.update(trained_funds=len(body["funds"]), train_cutoff=body["train_cutoff"],
                       previous_snapshot=note, rejected_params=sum(len(v) for v in body["rejected"].values()))
        unchanged = base._same_training_result(previous, note, body)
        if not write:
            base._emit({**summary, "result": "dry_run", "snapshot": "unchanged" if unchanged else "would_publish"})
            return base.EXIT_OK
        base._save_observations(store, ledger, state, entries, nav_history, stamp)
        store.save_factor_history(factor_history, now)
        if cross_state is not None and "skipped" not in summary["second_source"]:
            store.save_second_source(cross_state, now)
        if (body["funds"] or body["rejected"]) and not unchanged:
            summary["snapshot"] = _publish(store, ledger, lab, body, clock)["generation"]
        else:
            summary["snapshot"] = "unchanged" if unchanged else "nothing_trained"
        head = ledger.read_head()
        base._emit({**summary, "result": "done", "head_seq": head["seq"] if head else 0,
                    "head_hash": head["hash"] if head else ""})
    return base.EXIT_OK


# ── backfill ─────────────────────────────────────────────────────────
def cmd_backfill(args, *, clock=base._utc_now, session=None) -> int:
    lab = ov.LABS[args.lab]
    now = clock()
    local = base._beijing(now)
    store = _store(args, lab)
    cache = base._load_cache(Path(args.data_dir))
    profiles = _load_profiles(lab, Path(args.data_dir), cache)
    if not profiles:
        raise base.InputError("没有参评基金")
    codes = ov.required_codes(lab, profiles)
    last_due = _last_due(lab, local)
    days = universe.trading_days_before(last_due + timedelta(days=1), BACKFILL_DAYS)[::-1]
    fx_days = (last_due - date.fromisoformat(_span(last_due, BACKFILL_DAYS)[0])).days + 1
    spans = -(-fx_days // fx_mid.CFETS_MAX_SPAN_DAYS)
    # 日线每个因子一个请求;美股 ETF 的分红行没有采样旁证时,另取一条前复权对照序列
    max_requests = len(codes) + sum(code in ov.US_ETF for code in codes) + len(profiles) * args.pages + spans
    summary = {"command": "backfill", "lab": lab.name, "execute": bool(args.execute), "funds": len(profiles),
               "factor_codes": len(codes), "nav_days": len(days), "through": last_due.isoformat(),
               "max_requests": max_requests}
    if not args.execute:
        base._emit({**summary, "result": "dry_run"})
        return base.EXIT_OK
    http = session or base._session()
    with store.job_lock():
        ledger = store.ledger()
        base._ensure_ledger(ledger)
        state, nav_history = base._resume_nav(store, ledger, local.date())
        previous, note = base._training_gate(store, ledger, state.snapshots, clock)
        factor_history = store.load_factor_history()
        cross_state = store.load_second_source() if base._second_source_on() else None
        floor = base._pending_floor(state.pending)
        include_local = any(p.get("fx_hedged") is True for p in profiles.values())
        quota = store.load_local_backfill() if include_local else None
        latest = pairing.latest_official(cache)
        filled = _fill_factor_history(http, lab, factor_history, codes, last_due, BACKFILL_DAYS, local.date(),
                                      recorded=RecordedCloses(ledger),
                                      include_local=include_local)
        failed_codes = sorted(filled["failed"])
        failed_funds = []
        for code in sorted(profiles):
            merged = base._nav_pages(http, code, args.pages, data_dir=args.data_dir)
            if merged is None:
                failed_funds.append(code)
                continue
            base._merge_history(nav_history.setdefault(code, {}), merged, floor.get(code), code=code, latest=latest)
        summary.update(failed_factor_codes=failed_codes, failed_factor_reasons=filled["failed"],
                       partial_factor_reasons=filled["partial"], factor_rows_written=filled["written"],
                       reference_requests=filled["reference_requests"], failed_funds=failed_funds)
        if len(failed_funds) > 0.2 * len(profiles) or len(failed_codes) > 0.2 * len(codes):
            raise base.InputError(f"回填失败过多: 因子 {len(failed_codes)}、基金 {len(failed_funds)};回填的历史没有写入")
        done = clock()
        store.save_factor_history(factor_history, done)
        if quota:
            local_backfill.forget(quota, codes)
            store.save_local_backfill(quota)
        store.save_nav_history(nav_history, done, observed_through=state.nav_seq)
        training_nav, training_previous, summary["build_up"] = base.train_inputs(Path(args.data_dir), nav_history, previous)
        training_factors = second_source.masked(factor_history, cross_state) if cross_state else factor_history
        body = ov.train(lab, profiles, training_nav, training_factors, training_previous)
        summary.update(trained_funds=len(body["funds"]), train_cutoff=body["train_cutoff"],
                       previous_snapshot=note, rejected_params=sum(len(v) for v in body["rejected"].values()))
        if base._same_training_result(previous, note, body):
            summary["snapshot"] = "unchanged"
        elif body["funds"] or body["rejected"]:
            published = _publish(store, ledger, lab, body, clock, source="backfill")
            summary.update(snapshot=published["generation"], head_seq=published["head_seq"],
                           head_hash=published["head_hash"])
        base._emit({**summary, "result": "done"})
    return base.EXIT_OK


# ── verify / status ──────────────────────────────────────────────────
def cmd_verify(args) -> int:
    lab = ov.LABS[args.lab]
    store = _store(args, lab)
    ledger = store.ledger()
    summary = {
        "command": "verify", "lab": lab.name, "ledger": ledger.verify(),
        "snapshots": base._check_snapshots(store, base._registered_snapshots(ledger)),
        "histories": {"funds": len(store.load_nav_history()), "factors": len(store.load_factor_history())},
        "orphans": [path.name for path in ledger.orphans()],
        "contract_digest": ov.contract_digest(lab), "protocol_digest": contract.protocol_digest(),
    }
    if args.replay:
        summary["replay"] = base._replay(store, ledger, recompute=ov.recompute)
        if summary["replay"]["mismatch_count"]:
            base._emit({**summary, "result": "replay_mismatch"})
            return base.EXIT_STORE
    base._emit({**summary, "result": "ok"})
    return base.EXIT_OK


def cmd_status(args) -> int:
    lab = ov.LABS[args.lab]
    store = _store(args, lab)
    counts, last_batch = {}, ""
    for row in store.ledger().iter_records():
        counts[row["kind"]] = counts.get(row["kind"], 0) + 1
        if row["kind"] == "batch":
            last_batch = row["body"]["target_date"]
    snapshot, note = store.load_snapshot()
    base._emit({"command": "status", "lab": lab.name, "records": counts, "last_batch": last_batch,
                "snapshot": snapshot["generation"] if snapshot else 0, "snapshot_note": note,
                "switch": "record" if _switch_on() else "off"})
    return base.EXIT_OK


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="海外候选记账台(海外攒数据)")
    parser.add_argument("--data-dir", default=str(base.ROOT / "data"))
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("capture", "nightly", "backfill", "verify", "status"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--lab", required=True, choices=sorted(ov.LABS))
        if name in ("capture", "nightly", "backfill"):
            cmd.add_argument("--execute", action="store_true", help="真正写入;缺省只试运行")
        if name == "nightly":
            cmd.add_argument("--no-network", action="store_true", help="不核公司行动、不补因子历史与新基金净值")
        if name == "backfill":
            cmd.add_argument("--pages", type=int, default=base.BACKFILL_NAV_PAGES, choices=range(1, 13))
        if name == "verify":
            cmd.add_argument("--replay", action="store_true", help="另按记录重算全部预测")
    args = parser.parse_args(argv)
    handler = {"capture": cmd_capture, "nightly": cmd_nightly, "backfill": cmd_backfill,
               "verify": cmd_verify, "status": cmd_status}[args.command]
    try:
        with market_facts.use_data_dir(args.data_dir):     # 官方市场证据跟着 --data-dir 走
            return handler(args)
    except JobBusy as exc:
        print(f"candidate_lab_ov: {exc}", file=sys.stderr)
        return base.EXIT_BUSY
    except (ChainError, StoreError) as exc:
        print(f"candidate_lab_ov: 记录层或参数文件不一致,拒绝写入: {exc}", file=sys.stderr)
        return base.EXIT_STORE
    except (base.InputError, NotImplementedError, requests.RequestException) as exc:
        print(f"candidate_lab_ov: 输入不可用,本次任务的数据没有写入: {exc}", file=sys.stderr)
        return base.EXIT_INPUT


if __name__ == "__main__":
    sys.exit(main())
