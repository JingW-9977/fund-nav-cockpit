import hashlib
import json
import logging
import os
import secrets
from bisect import bisect_right
from datetime import timedelta
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from pathlib import Path
from threading import Lock

from core import funds_schema, hk_mutual, mutual_history
from core.mutual_trades import valid_terms
from core.config import private_opener
from core.funds_schema import FundViews
from core.money import holding_total_cost, strict_decimal, usable_decimal
from core.user_store import require_store
from core.safe_num import safe_finite
from core.timeutil import parse_ymd, today_bjt, ymd_sort_key
from web.fund_sanitizer import (
    FIELD_FAILED_PENDING, FIELD_FAILED_PENDING_BUYS, FIELD_PENDING_BUYS, FIELD_PENDING_SELLS,
    history_rows, legacy_pending_sell_row, rows_of,
)

_SNAP_LOCK = Lock()
logger = logging.getLogger(__name__)

# 进程内"今日已快照"标记，纯 IO 优化（避免每次 /api/monitor 都读写 history 文件）。
# 多 Worker 下每个 worker 会各自首次写一次 history；由于 record_daily_snapshot 进入锁后
# 会检查 history[-1].date == today 并覆盖而非追加，数据不会重复，只是多几次文件 IO。
# 这与 run_server.py 默认单 Worker 的约束一致；多 Worker 部署请自行评估 IO 影响。
# v1.9.0 多用户:标记按用户 scope 分槽 {scope: "YYYY-MM-DD"};history 文件 = 各用户
# store.history_file(v1.10.18 T57:store 必传,全局 SNAPSHOT_FILE 已删)。
_LAST_SNAP_DATE = {}


def _funds_lock_of(store):
    """该用户 funds.json 的可重入锁(R22-P1#4;T57 起 store 必传)。"""
    return require_store(store).lock


def _scope_of(store) -> str:
    return require_store(store).username


def _history_file(store) -> Path:
    return require_store(store).history_file


def _load_funds_for(store) -> FundViews:
    """funds.json 的**只读净化视图**(v1.9.23 R5):非 dict / 缺 code 跳过,缺 name 兜底成 code。

    本模块三条读取链都会被脏行打挂:`_funds_fingerprint` 用 `f.get(...)`(非 dict 直接
    AttributeError)、`record_daily_snapshot` 的 mg_overrides 用 `i["code"]`、
    收益日历/回填用 `f["code"]`。而 `record_daily_snapshot` 挂在 `get_monitor_result`
    尾部(锁外、无 try),一炸就把 `/api/dashboard` 整个请求带下去。

    ★ 必须与 `monitor_service._load_fund_list` **同一份判据**:`record_daily_snapshot`
    锁内拿 `monitor_data["fund_list"]`(已净化)与本函数结果比 `_funds_fingerprint`,
    两边净化口径不一致会让今日快照永远写不进去(指纹恒不等 → 静默早退)。
    ★ 本模块只写 `.fc_portfolio_history.json`,从不写 funds.json,故净化视图不存在
      「把坏行写没」的风险(见 `web/fund_sanitizer.py` 红线 1)。
    ★ v1.12.23 T11 第③组:改读加载边界的 `FundTable.views`(与 `sanitize_fund_list` 结果逐位相同、同一条
      脏行告警),不再自己跑行级判据。
    """
    table = require_store(store).load_funds_table()
    return funds_schema.read_views(table, consumer="snapshot", scope=_scope_of(store))


def _load_history(store, *, strict: bool = False) -> list:
    path = _history_file(store)
    if not path.exists():
        return []
    try:
        history = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        if strict:
            raise RuntimeError(f"组合历史文件无法读取，已拒绝覆盖: {path}") from exc
        logger.warning("组合历史文件无法读取，读请求降级为空且不会写盘: %s", path)
        return []
    if not isinstance(history, list):
        if strict:
            raise RuntimeError(
                f"组合历史文件结构损坏({type(history).__name__})，已拒绝覆盖: {path}"
            )
        logger.warning("组合历史文件结构损坏(%s)，读请求降级为空且不会写盘: %s",
                       type(history).__name__, path)
        return []
    return history


def _save_history(history: list, store):
    # 唯一临时文件名（pid + 随机 token）防止并发或异常残留互踩；写入后 fsync 落盘再
    # 原子 replace，与 core.config._atomic_write_json 一致
    path = _history_file(store)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.parent / f"{path.stem}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8", opener=private_opener) as f:
            json.dump(history, f, ensure_ascii=False)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _to_float(v) -> float:
    """转 float,不可转 → 0.0。**故意不查有限性** —— inf 原样返回。

    v1.9.26:只补 `OverflowError`(超大 JSON 整数)。isfinite 那一步不加 —— 本函数
    大量用于 `_to_float(f.get("shares")) > 0` 的持仓判定,加了会把 `inf` 份额从
    「算持仓」变成「不算持仓」,静默改掉既有语义。需要**有限**值的地方用
    `core.safe_num.safe_finite`。
    """
    if v is None:
        return 0.0
    try:
        return float(v)
    except (TypeError, ValueError, OverflowError):
        return 0.0


def invalidate_today_snapshot(scope=None):
    """清今日快照标记。fund_service CRUD 必须在写完后调一次,否则下次 monitor 触发的
    record_daily_snapshot 会因为标记==today 早退,今日点继续保留旧持仓估值,
    走势图末端假数据直到次日。
    无锁直接赋值是安全的(record_daily_snapshot 内部会再做一次 with _SNAP_LOCK + double-check)。
    v1.9.0:scope=None 清全部用户(legacy 调用方,过度失效安全侧);scope=用户名只清该槽。"""
    if scope is None:
        _LAST_SNAP_DATE.clear()
    else:
        _LAST_SNAP_DATE.pop(scope, None)


def _funds_fingerprint(fund_list, evidence=None) -> frozenset:
    """快照写入前对比 monitor_data 与当前 funds.json 是否一致(竞态:monitor 拉完数据但还没
    record 时,用户 CRUD 完成 → invalidate_today_snapshot 清标记 → 旧 monitor 进锁写旧值
    并把标记设回 today,后续新 monitor 早退)。
    列:(code, shares令牌, cost令牌, created, name, market_group, history 签名)。
    - shares/cost 走 money_state_token(R26:无损去尾零消字面差、保精度与 Dirty 身份,
      与 monitor_service._fund_list_key 同口径)。
    - created 必须纳入:update_fund_entry 允许只改 created 不改 shares/cost,而 created
      通过 fund_ops._collect_buy_dates 在无 buy history 时回退为 (created, shares) 单笔权重,
      影响加权 LJJZ → 分红修正 pnl_rate → 今日快照值。三元组放过这种改动会让旧值固化。
    用 frozenset 而非 tuple:不依赖 funds.json 顺序,纯按内容比对。"""
    # R21-P1#4:created 是用户可编辑字段,dict/list 值直接进 frozenset 就是
    # unhashable TypeError —— 本函数挂在真实 monitor 尾部、无异常隔离,一条脏
    # created 让 /api/dashboard 整个 500。非 str 投影成 repr(稳定可哈希,且
    # 「脏值变了」仍会被指纹看见);code 同理防非 str。
    def _h(v):
        return v if isinstance(v, str) else repr(v)

    # R22-P1#4:**多重集**而非 frozenset —— 重复行会被 set 折叠,[row,row] 与 [row]
    # 指纹相等,「删掉一个重复行」的窗口里陈旧 monitor 结果照样通过比对写入完成快照。
    # sorted tuple 保内容序无关 + 保重数。
    # R23-P1#3:补齐会影响今日快照的字段 —— name(resolve_market_group 按名派生)、
    # market_group(by_market 分桶的手动覆盖,实测改成"海外"后旧 monitor 仍写
    # {"A股":150} 并重置完成)、history(分红修正 pnl_rate 的加权基线)。
    # anchor 不进指纹:它是实例级外部缓存、不在 funds.json,且只影响**估值**;
    # 今日点的 market_val = shares × 官方 nav、by_market/成本均与锚无关。
    from web.fund_sanitizer import container_entries, display_name_or_code

    def _hist_sig(f):
        # container_entries 原样透出条目 + 容器合法性 —— repr 二元组保真捕捉任何
        # 变化(含容器从 list 变垃圾、非 dict 条目增删),且走真源入口不另造判据
        entries, ok = container_entries(f, "history")
        if hk_mutual.is_mutual(f.get("code")):
            return repr((entries, ok, list(_iter_pending_sells(f)), list(_iter_pending_buys(f)), f.get("cost_review")))
        return repr((entries, ok)) if (entries or not ok) else ""

    # v1.16.0:by_market 分桶还取决于正式资料里的官方市场证据(resolve_market_group 带基金代码裁决)。
    # 资料更新改了某只基金的归属时,持仓文件一个字没变 —— 把解析后的分组放进指纹,
    # 「今日已完成」的标记才会失效、今日点按新分组重算(官方收益事实照旧继承,不重算)。
    # ``evidence``:record_daily_snapshot 算分桶时用的那一份官方证据。写今日点的那一轮把它传进来,
    # 指纹里的分组与分桶就出自同一份资料;不传 = 按此刻的资料现查(用来与盘上现状核对)。
    from web.fund_ops import resolve_market_group
    # R26-P1#2:金额列换 money_state_token(保原精度 + Dirty 身份)—— 此前
    # str(D(…, PLACES_*)) 量化,shares 0 → 0.001 指纹相同,清仓零点被令牌锁死。
    from core.money import money_state_token
    return tuple(sorted(
        (
            _h(f.get("code") or ""),
            money_state_token(f.get("shares")),
            money_state_token(f.get("cost")),
            money_state_token(f.get("total_cost")),
            # v1.12.59:已收现金分红计入今日点 pnl_rate,只改它也必须让旧 monitor 结果失配
            # 字段存在性也进指纹:两字段都缺 = 未填写，显式 null = 资料异常，口径不同(Review R2 P2)
            "cash_dividend" in f, money_state_token(f.get("cash_dividend")),
            "cash_dividend_date" in f, _h(f.get("cash_dividend_date")),
            _h(f.get("created") or ""),
            _h(display_name_or_code(f)),
            _h(f.get("market_group") or ""),
            resolve_market_group(display_name_or_code(f), f.get("market_group"), f.get("code"), evidence=evidence),
            _hist_sig(f),
        )
        for f in fund_list or []
    ))


def _expected_held_count(monitor_data, store) -> int:
    """今天**应该**有多少只持仓进今日快照(v1.9.23 codex R19-P1#4)。

    两个来源取大:
    - monitor 的净化 fund_list 里 shares > 0 的行 —— 覆盖「估值瞬时失败」
      (`_estimate_fund` 对单只返 None,该行直接不进 results);
    - funds.json **原始**行里 shares > 0 的行 —— 覆盖「被 sanitizer 丢弃」
      (非 dict / 缺 code 的行压根不在净化视图里,光比视图看不出缺口)。
      原始行读不出来(损坏 / 异常)就不加严,视图侧那道闸仍在。
    """
    view = monitor_data.get("fund_list") or []
    expected = sum(1 for f in view if isinstance(f, dict) and _to_float(f.get("shares")) > 0)
    try:
        from core import config as _config
        raw, status = require_store(store).load_funds_raw_with_status()
        if status == _config.FUNDS_STATUS_OK:
            raw_held = sum(
                1 for f in (raw or []) if isinstance(f, dict) and _to_float(f.get("shares")) > 0
            )
            expected = max(expected, raw_held)
    except Exception:
        logger.warning("快照完整性校验读原始行失败,仅按净化视图判定", exc_info=True)
    return expected


# R20-P1#4:过往日 partial 点的修复尝试标记(scope → 尝试日)。每天最多试一次,
# 失败(净值抓不到等)次日自动再试;进程内即可 —— 修复本身幂等,重启后重试无害。
_PARTIAL_REPAIR_ATTEMPT: dict = {}


def _inherit_persisted_earnings_fact(previous: dict, replacement: dict) -> dict:
    """替换同一历史日时原样继承旧版写入的固化收益字段与启用日标记(新版不再写入)。"""
    merged = dict(replacement)
    # 脏标记也保留原件，避免快照重写后把损坏证据洗掉并重新启用固化。
    if _EARNINGS_PERSIST_MARKER in previous:
        merged[_EARNINGS_PERSIST_MARKER] = previous[_EARNINGS_PERSIST_MARKER]
    previous_day = _canonical_history_day(previous.get("date"))
    replacement_day = _canonical_history_day(merged.get("date"))
    if (previous_day is not None and previous_day == replacement_day
            and previous.get("actual_pnl_basis") == _EARNINGS_PERSIST_BASIS
            and safe_finite(previous.get("actual_daily_pnl")) is not None):
        merged["actual_daily_pnl"] = previous["actual_daily_pnl"]
        merged["actual_pnl_basis"] = _EARNINGS_PERSIST_BASIS
    return merged


def _snapshot_funds(store):
    # 已清仓的互认份额仍可能持有于要补的日期；纯自选不参与。
    return [f for f in _load_funds_for(store) if _to_float(f.get("shares")) > 0
            or (hk_mutual.is_mutual(f.get("code"))
                and (history_rows(f) or any(_iter_pending_sells(f))))]


def _repair_nav_only(held, stale):
    """先核对互认单价，再决定哪些日期值得抓取普通基金完整历史。"""
    from core.data import FETCHER

    eligible = set(stale)
    unit_prices = {}
    for fund in held:
        code = fund["code"]
        if not hk_mutual.is_mutual(code):
            continue
        created = parse_ymd(fund.get("created"))
        needed = {d for d in eligible if not created or d >= created.isoformat()}
        if not needed:
            continue
        if (not created or holding_total_cost(fund)[0] is None
                or usable_decimal(fund.get("shares"), lo=Decimal(0)) is None):
            eligible.difference_update(needed)
            continue
        from core.portfolio_returns import build_share_timeline
        timeline = build_share_timeline(fund)
        needed = {d for d in needed if timeline.shares_at(parse_ymd(d)) > 0}
        if not needed:
            continue
        prices = hk_mutual.snapshot_prices(FETCHER.mutual_session, code.strip(), max(needed))
        days = sorted(prices)
        if len(days) >= 3:
            # 在账户锁外准备补算所需的分红证据，区间内缺证仍只能补回市值。
            mutual_history.records(FETCHER.mutual_session, code, start=min(needed),
                                   expected_date=days[-1], expected_nav=prices[days[-1]])
        # 和普通份额一样在历史区间内找不晚于目标日的官净。不向尚未覆盖的未来外推。
        covered = {}
        for day in needed:
            index = bisect_right(days, day) - 1
            if index >= 0 and day <= days[-1]:
                covered[day] = prices[days[index]]
            else:
                eligible.discard(day)
        if covered:
            unit_prices[code] = covered
    return eligible, unit_prices


def _maybe_repair_stale_partials(store, scope: str, today: str) -> None:
    """把**过往日**的 partial 快照点用官方净值反推法重算覆盖(R20-P1#4)。

    R19 的「不设完成标记」只治得了**当天后来恢复**的情形;当天结束前始终没补齐的话,
    次日常规链不会再碰昨日点,残缺市值/市场桶就永久冒充完整历史。这里在每天第一次
    快照触发时扫一遍:有隔日 partial 点 → 用 `_build_daily_snapshots`
    (今日持仓 + 历史 NAV/LJJZ 反推,天然完整口径)重算那些日期并替换
    (收益日历由 earnings_service 按官方净值日另行计算，不读这些点)。

    失败面:抓不到净值 / 任意异常 → 只记日志不打挂 dashboard(本函数挂在 monitor
    读取链上),partial 点保持原样 + 保持标记,明天再试。"""
    if _PARTIAL_REPAIR_ATTEMPT.get(scope) == today:
        return
    _PARTIAL_REPAIR_ATTEMPT[scope] = today
    try:
        history = _load_history(store, strict=True)
        stale = sorted({day for h in history
                        if isinstance(h, dict) and h.get("partial")
                        and (day := _canonical_history_day(h.get("date"))) is not None
                        and day < today})
        if not stale:
            return
        held = _snapshot_funds(store)
        if not held:
            return
        # 持仓已移除或建仓日晚于残缺点时，重建覆盖数可能永远达不到原要求。
        # 只在存在互认份额时加这个预检，普通组合继续沿用原有修复流程。
        if any(hk_mutual.is_mutual(f["code"]) for f in held):
            starts = sorted((parse_ymd(f.get("created")) or parse_ymd(stale[0])).isoformat() for f in held)
            possible = {day for h in history if isinstance(h, dict) and h.get("partial")
                        and (day := _canonical_history_day(h.get("date")))
                        and type(count := h.get("expected_fund_count")) is int
                        and 0 < count <= bisect_right(starts, day)}
            stale = [day for day in stale if day in possible]
            if not stale:
                return
        eligible, unit_prices = _repair_nav_only(held, stale)
        if not eligible:
            return
        ordinary = [f for f in held if not hk_mutual.is_mutual(f["code"])]
        all_nav, all_ljjz, all_dwjz = _fetch_all_nav_and_ljjz(ordinary)
        all_nav.update(unit_prices)
        if not all_nav:
            logger.warning("partial 快照修复:净值抓取失败,%s 保持残缺待明日重试", stale)
            return
        rebuilt = {s["date"]: s
                   for s in _build_daily_snapshots(held, all_nav, all_ljjz, all_dwjz, min(eligible))
                   if s["date"] in eligible}
        with _SNAP_LOCK, _funds_lock_of(store):
            # ★ R22-P1#4:应用前在锁内复核持仓 —— 网络抓取窗口里 CRUD 可能已改
            # funds,旧 held 反推出的点会以过时持仓覆盖 partial。指纹不一致就放弃
            # 本次应用(标记已置,明日按新持仓重建)。锁序同 record:SNAP → funds。
            held_now = _snapshot_funds(store)
            if _funds_fingerprint(held_now) != _funds_fingerprint(held):
                logger.warning("partial 快照修复:重建期间持仓已变化,放弃本次应用(明日再试)")
                return
            history = _load_history(store, strict=True)
            changed = False
            repaired = []
            for i, h in enumerate(history):
                d = _canonical_history_day(h.get("date")) if isinstance(h, dict) else None
                if not (d is not None and h.get("partial") and d < today):
                    continue
                nb = rebuilt.get(d)
                if nb is None:
                    continue
                # ★ R21-P1#6:重建点必须**验收覆盖数**才有资格清掉 partial ——
                # `_build_daily_snapshots` 对缺 NAV 的基金静默跳过,只抓到一只净值
                # 时会产出 fund_count=1 的"看似完整"子集点,直接替换等于把残缺洗成
                # 完整。expected_fund_count 是当日应有持仓数(写 partial 时记下),
                # 重建覆盖数达标才替换;缺 expected(手改/异版)保守不替换。
                expected = h.get("expected_fund_count")
                if type(expected) is not int or expected <= 0 \
                        or nb.get("fund_count", 0) < expected:
                    logger.warning(
                        "partial 快照修复:%s 重建覆盖 %s 只 < 应有 %s,保持残缺待明日",
                        d, nb.get("fund_count"), expected)
                    continue
                history[i] = _inherit_persisted_earnings_fact(h, nb)
                changed = True
                repaired.append(d)
            if changed:
                _save_history(history, store)
                logger.info("partial 快照修复:已重算覆盖 %s", repaired)
    except Exception:
        logger.warning("partial 快照修复失败,保持残缺待明日重试", exc_info=True)


def _confirmed_zero_holdings(store) -> bool:
    """「**确认**空仓」的三态判定(R24-P1#3 → R25-P1#3)。

    True 只当:funds.json 原始读取状态 OK、每一行都是 dict、每行 shares 缺失或
    严格通过持仓契约且恰为 0。任何「无法确认」都是 False ——
    decode_error / list_invalid / 读取异常 / 非 dict 行 / shares 脏值·NaN·负数·越界。
    R24 版复用净化视图 + 宽松 float:shares="坏值"(洗成 0)、-5、NaN、非 dict 行、
    decode_error 五种盘态全被当"空仓"把旧今日点改写成零(codex 实测)——
    「查不到持仓」与「确认没有持仓」是两回事,零点是破坏性覆盖,必须 fail-closed。"""
    from core import config as _cfg
    from core.money import stored_decimal
    try:
        raw, status = require_store(store).load_funds_raw_with_status()
    except Exception:
        return False
    if status != _cfg.FUNDS_STATUS_OK:
        return False
    for f in raw or []:
        if not isinstance(f, dict):
            return False
        v = f.get("shares")
        if v is None:
            continue
        # R26-P1#2:存量校验不量化(stored_decimal)且必须**恰等于 0** ——
        # contract_decimal 会把 0.001 量化成 0.00,正持仓被折叠成"空仓"归零。
        d, _why = stored_decimal(v, "holding_shares")
        if d is None or d != 0:
            return False
    return True


# 规范零点契约:今日点必须与之逐字段完全一致才算"已归零"(date 另比)
_ZERO_POINT_CONTRACT = {"market_val": 0.0, "total_cost": 0.0, "fund_count": 0,
                        "pnl_rate": None, "actual_daily_pnl": None, "by_market": {}}


def _is_canonical_zero_point(p) -> bool:
    """今日点是不是**规范**零点(R25-P2#2 → R26-P2#1)。

    R25 版只宽松查四个字段:缺字段默认零、fund_count=0.9 被 int() 截成 0、
    pnl_rate=123 / actual_daily_pnl=456 / by_market={"A股":99} 残留字段全被放过并
    置完成令牌(codex 实测)。改为与 _ZERO_POINT_CONTRACT **逐字段核对**:字段集
    (除 date 外)必须恰等于契约、每个值类型与取值都恰等;任何偏差 → 非规范,
    调用方覆盖成规范零点。"""
    if not isinstance(p, dict):
        return False
    if set(p.keys()) - {"date"} != set(_ZERO_POINT_CONTRACT):
        return False
    for k, want in _ZERO_POINT_CONTRACT.items():
        v = p.get(k)
        if want is None:
            if v is not None:
                return False
        elif k == "fund_count":
            if isinstance(v, bool) or not isinstance(v, int) or v != 0:
                return False
        elif k == "by_market":
            if v != {}:
                return False
        else:
            # 直接数值比较，不经 float():合法 JSON 大整数转 float 会 OverflowError，
            # 规范验收必须把任何异常值判「非规范」而不是打崩空仓快照链。
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v != 0:
                return False
    return True


def _record_zero_holdings_snapshot(monitor_data, store, scope: str, today: str) -> None:
    """全部清仓/删光后的今日点收口(R24-P1#3 → R25-P1#3)。

    只有 `_confirmed_zero_holdings`(原始行三态判定,任何无法确认都不动手)确认
    空仓才写零点;monitor 瞬时空转(仍有持仓)、盘上损坏态一律保持旧点且不置
    令牌。锁序与 record 主路径一致:_SNAP_LOCK → funds 锁,锁内**重新**确认后把
    今日旧点改写成规范零值点(没有今日旧点则追加),按 (date, 指纹) 置完成令牌。
    actual_daily_pnl 留 None;收益日历由 earnings_service 按真实流水与官方净值另行计算。"""
    if not _confirmed_zero_holdings(store):
        return
    with _SNAP_LOCK:
        with _funds_lock_of(store):
            if not _confirmed_zero_holdings(store):
                return              # 锁内复核:期间状态变了(有持仓/读不出),交还主路径
            fp = _funds_fingerprint(_load_funds_for(store))
            history = _load_history(store, strict=True)
            last = history[-1] if history else None
            if last is not None and isinstance(last, dict) and last.get("date") == today \
                    and _is_canonical_zero_point(last):
                _LAST_SNAP_DATE[scope] = (today, fp)
                return              # 今日已是规范零点,幂等
            zero_snap = {"date": today, "market_val": 0.0, "total_cost": 0.0,
                         "fund_count": 0, "pnl_rate": None,
                         "actual_daily_pnl": None, "by_market": {}}
            if last is not None and isinstance(last, dict) and last.get("date") == today:
                history[-1] = _inherit_persisted_earnings_fact(last, zero_snap)
                logger.info("零持仓收口:今日点由 market_val=%s 改写为规范零值点(%s)",
                            last.get("market_val"), scope)
            else:
                history.append(zero_snap)
            _save_history(history, store)
            _LAST_SNAP_DATE[scope] = (today, fp)


def record_daily_snapshot(monitor_data: dict, store):
    scope = _scope_of(store)
    today = str(today_bjt())
    # 先于「今日已完成」早退:昨日残缺点的修复与今日标记无关(R20-P1#4)
    _maybe_repair_stale_partials(store, scope, today)
    # ★ R23-P1#3:完成标记升级为 (date, funds 指纹) **版本令牌** —— 仅按日期早退
    # 挡不住**跨进程**写入:web 进程 04:02 置标记后,06:30 独立 DCA cron 进程改了
    # funds,web 进程内标记无人能清,当天快照永锁旧市值(实测磁盘 200 仍写 100)。
    # 每 tick 的指纹校验读 load_funds(2s 内存缓存),成本可忽略;funds 变了就
    # 作废令牌重算今日点。非 tuple 旧形态(测试注入等)一律视为指纹未知,不早退。
    mk = _LAST_SNAP_DATE.get(scope)
    if isinstance(mk, tuple) and mk[0] == today:
        if _funds_fingerprint(_load_funds_for(store)) == mk[1]:
            return
        _LAST_SNAP_DATE.pop(scope, None)
    results = monitor_data.get("results", [])
    # 监控结果里的 shares / market_val / cost 是 Decimal（后端 Decimal 改造后）；
    # 金额在汇总和量化后才投影为 JSON 数字。
    holdings = [r for r in results if _to_float(r.get("shares")) > 0]
    if not holdings:
        # ★ R24-P1#3:此前直接 return —— 「今天先有持仓、后全清仓 / 删光」时旧的
        # 今日点(market_val=100)永远留在历史里冒充当前资产(以后再也没有持仓能
        # 覆盖它)。区分两种空:funds 确实空仓 → 今日点改写成明确的零值点;funds
        # 仍有持仓只是 monitor 瞬时空转(估值全失败等)→ 保持旧行为不动。
        try:
            _record_zero_holdings_snapshot(monitor_data, store, scope, today)
        except RuntimeError:
            logger.warning("组合历史损坏，零持仓快照拒绝写入且不置完成标记", exc_info=True)
        return
    # 无价行只保留份额，不计入市值、成本、市场桶或已计价只数。其余行仍严格校验金额。
    priced = [r for r in holdings if r.get("nav_reference_status") != "missing"]
    # R19-P1#4：估值结果可能少行。即使只数齐全，用了参考价的当天也要留作 partial，
    # 不设完成标记，后续拿到有效净值时就能重算覆盖。
    expected_held = max(len(holdings), _expected_held_count(monitor_data, store))
    complete = len(priced) == expected_held and not any(r.get("nav_reference_status") for r in priced)
    amounts = [(usable_decimal(r.get("market_val")), usable_decimal(r.get("cost"))) for r in priced]
    if any(mv is None or cost is None or safe_finite(mv) is None or safe_finite(cost) is None
           for mv, cost in amounts):
        logger.warning("今日快照数值非有限或缺失(%s)，本轮不写入历史", scope)
        return
    total_market = sum((mv for mv, _ in amounts), Decimal(0))
    total_cost = sum((cost for _, cost in amounts), Decimal(0))
    if priced and total_market <= 0:
        return
    # v1.8.3:按市场(A股/美股/海外其他)分桶今日市值 —— 供汇总页市场卡走势线(by_market 每日序列)。
    #   monitor result 自带 name(line "code"/"name")。v1.8.12 #11:手动覆盖优先
    #   (funds.json 用户字段 market_group,resolve_market_group 兜底按名派生;load_funds
    #   有 2s 内存缓存,快照本就每日最多写一次,读盘成本可忽略)。
    from core.valuation import market_facts
    from web.fund_ops import resolve_market_group
    mg_overrides = {i["code"]: i.get("market_group") for i in _load_funds_for(store)}
    # v1.16.0:官方市场证据只取这一次。下面的分桶、以及随今日点一起存下的指纹(完成标记)都用它 ——
    # 各取各的话,分桶时资料一时读不出来(按名称分)、算指纹时又读到了,就会把旧分桶和新指纹一起标成完成。
    # 写入前锁内再按此刻的资料现算一份指纹核对:资料在这期间变了(或刚才没读出来)→ 本轮不写、不置标记。
    market_evidence = market_facts.table()
    by_market: dict = {}
    for r, (mv, _) in zip(priced, amounts):
        mg = resolve_market_group(r.get("name"), mg_overrides.get(r.get("code")), r.get("code"),
                                  evidence=market_evidence)
        by_market[mg] = by_market.get(mg, Decimal(0)) + mv
    # 取含分红的 cost-weighted pnl_rate（与持仓分析顶部 total_rate 同口径）
    from web.fund_ops import build_positions_payload
    positions = build_positions_payload(monitor_data, store=store)
    pnl_rate = positions.get("total_rate")
    pnl_cost = strict_decimal(positions.get("holding_pnl_cost"))
    # 全项目持有收益铁律：actual_daily_pnl 只记录官方净值已确认的完整组合结果。
    # estimated/preview 即使有值也只属于「今日预估」，绝不写进收益日历。任一真实持仓尚无
    # 今日 official（休市已知 0 除外）、任一今日清仓虚拟行尚无 official，整组留 None。
    # v1.12.12 起收益日历不再读这个字段(由 earnings_service 按官方净值日计算)，API 投影也会剥离。
    pos_list_all = positions.get("positions") or []
    # v1.6.57 codex round-1 P2-2:positions 含 cleared_today 虚拟行(后端给"今日清仓+今日有 sell"
    # 的 fund 加)，核对已计价持仓数前先分离虚拟行。
    # 今日清仓虚拟行的 sell drift 仍属于当日实际收益，但也必须等 official 后才记账。
    pos_list = [r for r in pos_list_all if not r.get("cleared_today")]
    virtual_list = [r for r in pos_list_all if r.get("cleared_today")]
    today_daily = None
    real_total = None
    if complete and pos_list and len(pos_list) == len(priced):
        contribs = []
        for r in pos_list:
            if r.get("official_daily_pnl") is not None:
                contribs.append(strict_decimal(r.get("official_daily_pnl")))
            elif r.get("market_closed_today"):
                contribs.append(Decimal(0))  # 休市是已知 0，不是估值
            else:
                contribs.append(None)  # → 下方 all 闸拦截
        if all(c is not None for c in contribs):  # 每只都贡献了 → 完整,才写
            real_total = sum(contribs)
    # 虚拟行只累加 official；任何一行未确认都使组合今日实际收益保持未记账。
    virtual_total = Decimal(0)
    virtual_complete = True
    for r in virtual_list:
        off = strict_decimal(r.get("official_daily_pnl"))
        if off is not None:
            virtual_total += off
        else:
            virtual_complete = False
    if real_total is not None and virtual_complete:
        today_daily = real_total + virtual_total
    monitor_fingerprint = _funds_fingerprint(monitor_data.get("fund_list"), market_evidence)
    # 仅在完整点内保存持仓指纹的摘要，重启后仍能辨认同一天的同一份持仓。
    funds_digest = hashlib.sha256(json.dumps(monitor_fingerprint).encode("ascii")).hexdigest()
    with _SNAP_LOCK:
        mk = _LAST_SNAP_DATE.get(scope)
        if isinstance(mk, tuple) and mk[0] == today:
            return    # double-check:同进程竞争者已写完今日点(令牌是否失效由下轮头部校验)
        # 入锁后重新读 funds.json,与 monitor 拉数据时的 fund_list 比指纹。
        # 不一致说明监控算完到这里之间用户改了持仓(并已调 invalidate_today_snapshot),
        # 这份 monitor_data 已陈旧,跳过写入并保持标记为空,让下次 monitor
        # 拿新 funds 重新算并写正确的今日点。
        # ★ R22-P1#4:比对 + history 写入 + 完成标记必须在 **funds 锁**内成为一个
        # 原子段 —— 此前重读指纹后、写入前的窗口里 CRUD 可落盘新持仓,旧市值照写
        # 且重新置完成标记(实测磁盘 shares 已 200 仍写入旧 market=100)。
        # 锁序约定:_SNAP_LOCK → funds 锁,全库无反向嵌套(CRUD 持 funds 锁只调
        # invalidate_today_snapshot,后者无锁直接赋值);两把锁均可重入。
        with _funds_lock_of(store):
            if monitor_fingerprint != _funds_fingerprint(_load_funds_for(store)):
                return
            try:
                history = _load_history(store, strict=True)
            except RuntimeError:
                logger.warning("组合历史损坏，今日快照拒绝写入且不置完成标记", exc_info=True)
                return
            # v1.10.21 T42:快照文件是 append 型事实记录,json.dump 默认 allow_nan=True 会把
            # inf / nan 原样写成 Infinity / NaN(_to_float 对 1e310 份额静默给 inf),此后读侧
            # allow_nan=False 永久 500。市值 / 成本 / 分桶任一非有限 → 本轮不写今日点(告警,
            # 当天后续轮次重算);pnl_rate / actual_daily_pnl 非有限 → None(缺值留空,不按 0)。
            finite_market = _round_finite(total_market, 2)
            finite_cost = _round_finite(total_cost, 2)
            finite_by_market = {k: _round_finite(v, 2) for k, v in by_market.items()}
            if finite_market is None or finite_cost is None or any(v is None for v in finite_by_market.values()):
                logger.warning(
                    "今日快照数值非有限(%s):market=%r cost=%r by_market=%r —— 本轮不写入历史",
                    scope, total_market, total_cost, by_market,
                )
                return
            snap = {
                "date": today,
                # 全部持仓都缺价时保留可修复的日期，不能在资产曲线上画成清仓归零。
                "market_val": finite_market if priced else None,
                "total_cost": finite_cost,
                "fund_count": len(priced),
                "pnl_rate": _round_finite(pnl_rate, 4),
                # 收益率只覆盖有可靠持有收益的持仓，分母可能小于全账户总成本。
                "holding_pnl_cost": _round_finite(pnl_cost, 2),
                "actual_daily_pnl": _round_finite(today_daily, 2),
                "by_market": finite_by_market,
            }
            previous = history[-1] if history and history[-1].get("date") == today else None
            if complete:
                snap["_funds_digest"] = funds_digest
            else:
                # 缺价或参考价不能冲掉同一持仓已写好的完整点。旧版无摘要、持仓已变
                # 或应有只数变化时照常写 partial。不设完成标记，后续正常取价仍可更新。
                if (previous and not previous.get("partial") and previous.get("fund_count") == expected_held
                        and previous.get("_funds_digest") == funds_digest):
                    return
                snap["partial"] = True
                snap["expected_fund_count"] = expected_held
                logger.warning(
                    "今日快照不完整(%s):已计价 %d 只,持仓 %d 只，存在缺口或参考价，当天继续重算",
                    scope, len(priced), expected_held,
                )
            if previous is not None:
                history[-1] = _inherit_persisted_earnings_fact(previous, snap)
            else:
                history.append(snap)
            _save_history(history, store)
            if complete:
                # R23-P1#3:令牌 = (日期, 写入时的 funds 指纹)。monitor_fingerprint
                # 刚在本锁内与磁盘核对过,即"这份今日点对应的 funds 版本"。
                _LAST_SNAP_DATE[scope] = (today, monitor_fingerprint)


# v1.8.12:市场桶三合二(A股/海外)后,历史快照里已落盘的旧桶名读时归并 —— prod
# .fc_portfolio_history.json 已积累「美股/海外其他」序列(更早还有过「港日/其他」),
# 不回写历史文件(快照文件是 append 型事实记录),serve 时折叠让前端市场卡走势线
# 无断档。新快照 record / partial 修复起即直接写「海外」。
_LEGACY_MARKET_REMAP = {"美股": "海外", "海外其他": "海外", "港日": "海外", "其他": "海外"}


def _fold_legacy_by_market(point: dict) -> dict:
    bm = point.get("by_market")
    if not isinstance(bm, dict) or not any(k in _LEGACY_MARKET_REMAP for k in bm):
        return point
    folded: dict = {}
    for k, v in bm.items():
        nk = _LEGACY_MARKET_REMAP.get(k, k)
        # v1.9.26:by_market 值来自历史快照 JSON;折算结果要落盘 + 进响应,必须有限。
        fv = safe_finite(v)
        if fv is None:
            continue
        folded[nk] = folded.get(nk, 0.0) + fv
    return {**point, "by_market": folded}


_POINT_NUMERIC_FIELDS = ("market_val", "total_cost", "holding_pnl_cost", "pnl_rate", "actual_daily_pnl")


def _round_finite(value, ndigits):
    """有限 → round;None / 非有限 → None(v1.10.21 T42 写侧兜底,缺值留空不按 0)。"""
    amount = strict_decimal(value)
    if amount is None or safe_finite(amount) is None:
        return None
    with localcontext() as ctx:
        ctx.prec = max(40, amount.adjusted() + ndigits + 2)
        return safe_finite(amount.quantize(Decimal(1).scaleb(-ndigits), rounding=ROUND_HALF_EVEN))


def _sanitize_history_point(point: dict) -> dict:
    """v1.10.21 T42 读侧:旧代码可能已把 Infinity / NaN 写进历史(json.loads 认这两个字面量),
    数值字段非有限 → None、by_market 非有限桶丢弃,响应可按 allow_nan=False 渲染;正常点逐字不变。"""
    if not isinstance(point, dict):
        return point
    out = point
    if "_funds_digest" in point:
        out = dict(point)
        out.pop("_funds_digest")
    for key in _POINT_NUMERIC_FIELDS:
        v = point.get(key)
        if v is not None and safe_finite(v) is None:
            if out is point:
                out = dict(point)
            out[key] = None
    bm = point.get("by_market")
    if isinstance(bm, dict) and any(safe_finite(v) is None for v in bm.values()):
        if out is point:
            out = dict(point)
        out["by_market"] = {k: v for k, v in bm.items() if safe_finite(v) is not None}
    return out


def get_portfolio_history(days: int = 365, *, store) -> list:
    history = [
        point for point in _load_history(store)
        if isinstance(point, dict) and _canonical_history_day(point.get("date")) is not None
    ]
    if days and days > 0:
        cutoff = str(today_bjt() - timedelta(days=days))
        history = [point for point in history if point["date"] >= cutoff]
    return [_sanitize_history_point(_fold_legacy_by_market(point)) for point in history]


def _ljjz_at_or_before(ljjz_dates, ljjz_values, target_date):
    """二分找 <= target_date 的最近 LJJZ；找不到返回 None。"""
    idx = bisect_right(ljjz_dates, target_date) - 1
    if idx < 0:
        return None
    return ljjz_values[idx]


def _iter_pending_sells(f):
    """逐出基金「已扣份额但 history 未落账」的卖出条目:pending_sells 列表 + legacy 单值
    pending_sell + failed_pending(结算重试超限被归档的)。

    身份契约:必须 yield 各队列中原始 dict 引用,不得 copy；fund_service 用 id(entry)
    区分 failed_pending 与普通 pending_sells。若改为复制,须同步改掉该消费方的身份匹配。

    ★ codex P2:v1.6.37 起卖出**立即从 item.shares 扣份额**,但 history 的 sell 行要等
    _settle_pending_sells 在结算时才追加。结算前这段窗口,当前份额已是卖后值、history 却没记这笔
    卖出 → 反推会把"卖后份额"套到卖出前的历史区间,低估那段历史收益。故反推时把这些 sell 也当
    sell 事件(date=sell_date, shares=sell_shares)纳入。
    ★ codex round-3:failed_pending(_settle_pending_sells 重试 MAX 次归档,见 monitor.py)份额同样
    已扣、永不进 history → 一并纳入,否则那笔卖出在反推里凭空消失、低估历史持仓。

    ★ v1.9.23 codex R8-P2:此前手写 `f.get(fld)` + 两层 isinstance —— 与 `rows_of` /
    `legacy_pending_sell_row` 行为等价,但**动态字段名**让 AST 扫描器抓不到,双真源就这么
    留着。等价不等于安全:真源哪天补一条容器合法性边界,这里不会跟着走。"""
    for fld in (FIELD_PENDING_SELLS, FIELD_FAILED_PENDING):
        yield from rows_of(f, fld)
    legacy = legacy_pending_sell_row(f)
    if legacy is not None:
        yield legacy


def _iter_pending_buys(f):
    """v1.8.5:逐出基金「已下单待官净结算、history 未落账」的买入条目:pending_buys + failed_pending_buys。

    身份契约同 _iter_pending_sells:必须 yield 原始 dict 引用；fund_service 用 id(entry)
    区分 failed_pending_buys 与普通 pending_buys。

    **仅供展示**(交易记录抽屉「⏳ 待结算买入」),不入持仓时间线 / PnL / today_realized ——
    与 sell 不同,买入入队**不动 shares/cost**(还没份额可加),不存在「份额已变但 history 未记」
    的反推缺口,所以不像 _iter_pending_sells 那样进份额时间线(core.portfolio_returns)。
    ★ v1.9.23 codex R8-P2:同 _iter_pending_sells,动态字段名的手写判据换成真源
    (原来那句「isinstance(dict) 防御挡跨版本写入的非 dict 脏条目」由 rows_of 保证)。"""
    for fld in (FIELD_PENDING_BUYS, FIELD_FAILED_PENDING_BUYS):
        yield from rows_of(f, fld)


# 分区快照修复按完整历史硬上限抓官净(get_nav_full 每页 20 条)。
_NAV_FULL_MAX_PAGES = 250
_CONVERSION_MARKER = Decimal("106")   # lsjz FHFCBZ:份额折算

# v1.11.0～v1.12.11 曾把收益日历固化值写进历史文件；v1.12.12 起固化账本改存
# `.fc_earnings_ledger.json`(见 earnings_service)，这里只在替换同日快照时原样继承旧字段。
_EARNINGS_PERSIST_MARKER = "_earnings_persist_from"
_EARNINGS_PERSIST_BASIS = "official_ljjz_v1"


def _canonical_history_day(value) -> str | None:
    """只接受历史文件契约中的 YYYY-MM-DD，脏日期不得参与排序比较。"""
    if not isinstance(value, str):
        return None
    parsed = parse_ymd(value)
    canonical = parsed.isoformat() if parsed is not None else None
    return canonical if canonical == value else None


def _fetch_all_nav_and_ljjz(
    held_funds, *, max_pages: int = _NAV_FULL_MAX_PAGES,
) -> tuple[dict, dict, dict]:
    """返回 ({code: {date: dwjz}}, {code: ([dates], [ljjz])}, {code: ([dates], [dwjz])})。
    DWJZ 历史额外用排序数组形式存一份，方便和 LJJZ 一起二分查找做分红判断。

    基金间并发拉取:get_nav_full 内部已有页级并发(GLOBAL_FETCH_POOL=8),
    再叠 4 个基金并发 → 峰值 ~32 个 HTTP 请求,eastmoney 一般可承受;
    顺序版本 43 只 × ~0.5-1s 要 30+ 秒,开窗体感卡顿明显。``max_pages``
    默认保持完整历史 250 页；收益日历调用方按自身日期窗口收窄。
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    from core.data import FETCHER
    all_nav: dict = {}
    all_ljjz: dict = {}
    all_dwjz: dict = {}
    if not held_funds:
        return all_nav, all_ljjz, all_dwjz

    def _fetch_one(f):
        return f["code"], FETCHER.get_nav_full(
            f["code"], max_pages=max_pages, require_complete=True,
        )

    with ThreadPoolExecutor(max_workers=min(4, len(held_funds)), thread_name_prefix="snap-fetch") as pool:
        futures = [pool.submit(_fetch_one, f) for f in held_funds]
        for future in as_completed(futures):
            code, records = future.result()
            if not records:
                continue
            nav_series = FETCHER._build_nav_series(records)
            if nav_series:
                all_nav[code] = {item["date"]: item["nav"] for item in nav_series}
                all_dwjz[code] = (
                    [item["date"] for item in nav_series],
                    [item["nav"] for item in nav_series],
                )
            # v1.12.59:做过份额折算的基金(按原始记录 FHFCBZ=106 判，不看派生序列 —— 折算落在首条时复权序列
            # 不给它标事件),累计净值按折算前份额口径延续(≈ a × 单位净值 + b),单位净值也在折算日跳变，两种
            # 比例都会失真：改用按官方分红 / 折算记录复权的总回报指数；复权失败按不可用处理(去掉单位净值序列，
            # 回补时跳过该基金，对应日期保持残缺)。
            if _has_share_conversion(records):
                total_return = FETCHER._build_total_return_series(records)
                if total_return:
                    all_ljjz[code] = (
                        [item["date"] for item in total_return],
                        [item["wealth"] for item in total_return],
                    )
                else:
                    all_dwjz.pop(code, None)
                continue
            ljjz_series = FETCHER._build_ljjz_series(records)
            if ljjz_series:
                all_ljjz[code] = (
                    [item["date"] for item in ljjz_series],
                    [item["ljjz"] for item in ljjz_series],
                )
    return all_nav, all_ljjz, all_dwjz


def _has_share_conversion(records) -> bool:
    """原始 lsjz 记录里是否出现过份额折算(FHFCBZ=106,与 core.dividend_events 同一判据)。"""
    for rec in records:
        marker = rec.get("FHFCBZ") if isinstance(rec, dict) else None
        if marker in (None, "", "--") or isinstance(marker, bool):
            continue
        try:
            if Decimal(str(marker)) == _CONVERSION_MARKER:
                return True
        except (ArithmeticError, ValueError):
            continue
    return False


def _mutual_ledger_at(fund, day, timeline, cash_days):
    """按当日收盘后余额回算。只恢复有明确凭据的成本、份额和实收现金，不猜到账。"""
    from core.portfolio_returns import PRECISION_UNAVAILABLE
    from web.fund_ops import CASH_DIVIDEND_INVALID, recorded_cash_dividend

    point = parse_ymd(day)
    if (point is None or timeline.precision == PRECISION_UNAVAILABLE or timeline.residual_shares is not None
            or fund.get("cost_review")):
        return None
    shares = timeline.shares_at(point)
    cost, _ = holding_total_cost(fund)
    if shares <= 0 or cost is None:
        return None
    for buy in _iter_pending_buys(fund):
        if not valid_terms(buy):
            continue  # 和日历一致，旧互认记录没有可结算的份额
        on = parse_ymd(buy.get("buy_date"))
        if on is None or on <= point:
            return None  # 到期的在途申购尚无份额，不能补成完整快照
    recorded = recorded_cash_dividend(fund)
    cash_valid = recorded is not CASH_DIVIDEND_INVALID
    amount = recorded.amount if cash_valid and recorded else Decimal(0)
    as_of = recorded.as_of if cash_valid and recorded else None
    trades = [(entry, entry.get("date"), entry.get("type")) for entry in history_rows(fund)]
    trades.extend((entry, entry.get("sell_date"), "sell") for entry in _iter_pending_sells(fund))
    for entry, raw_day, kind in trades:
        on = parse_ymd(raw_day)
        if not on or kind not in ("buy", "sell"):
            return None
        if on <= point:
            continue
        # 卖出在入队时已扣份额和成本，结算后同一事实只在 history 中出现。
        delta = usable_decimal(entry.get("amount" if kind == "buy" else "allocated_cost"), lo=Decimal(0))
        if delta is None:
            return None
        cost += delta if kind == "sell" else -delta
        if kind == "sell" and "allocated_dividend" in entry:
            paid = usable_decimal(entry.get("allocated_dividend"), lo=Decimal(0))
            paid_through = parse_ymd(entry.get("allocated_dividend_date"))
            if paid is None or not paid_through or (as_of and paid_through.isoformat() != as_of):
                cash_valid = False
            else:
                as_of = paid_through.isoformat()
                amount += paid
    if cost <= 0:
        return None
    created = parse_ymd(fund.get("created"))
    since = as_of or (created.isoformat() if created else None)
    if not cash_valid or not since or day < since:
        return shares, cost, None
    if day != since:
        if (day not in cash_days or since not in cash_days
                or any(v != 0 for d, v in cash_days.items() if since < d <= day)):
            return shares, cost, None
    return shares, cost, amount


def _build_daily_snapshots(held_funds, all_nav, all_ljjz, all_dwjz, earliest) -> list:
    """组合走势重建（含分红修正）：

    pnl_rate(d) = (mv_active(d) - cost_active(d)) / cost_active(d) × 100
        active = created ≤ d 的基金子集
        mv_f(d)   = shares_today × NAV_today × LJJZ(d)/LJJZ_today
                    （LJJZ 缺时回退 NAV 比率；非分红基金 LJJZ ≈ NAV，结果等价；做过份额折算的
                    基金由 `_fetch_all_nav_and_ljjz` 换成复权总回报指数，v1.12.59）
        cost_f    = 持仓总成本真源（旧布局由加载器投影）

    分红修正必要性：朴素 `shares_today × DWJZ(d)` 把今日 shares 套到分红/拆分前
    的高 DWJZ 上会虚高。已踩坑：160213 国泰纳斯达克 100 在 2024-10-17 NAV=8.449，
    今日=4.113，但 LJJZ 是 8.949→10.413 真实 +16%；朴素法给 mv=¥12K 真值约 ¥5K，
    单只虚增 ¥7K，把组合曲线在 2024-10 拉到伪 +54%。
    用 `mv_today × LJJZ(d)/LJJZ_today` 把"今日真实市值"按 LJJZ 倒推，自动消除
    拆分/分红跳变。

    末端 d=today 时 LJJZ 比率为 1。仅在持仓集合与分红口径相同、均按成本法时，
    重建收益率才与持仓分析 total_rate 相同。每个重建点记录实际参与计算的成本。

    v1.12.59 已收现金分红：填写了的基金在截至日及之后计入填写值(pnl 分子 + cash_dividend,市值不含),
    截至日之前收到多少无从还原，该基金当日跳过(点保持残缺、不被修复);字段坏则整段跳过。截至日后按官方
    记录加回的分红与分红修正基金一样不在回补里体现(既有近似)。

    互认份额按真实流水恢复每日份额和成本，只有既有核对起点及逐日无新分红的证据完整时，
    才把官净市值、对应成本与实收分红计入历史持有收益。

    早期 NAV(d) << cost_today 时曲线为负（"今日成本视角下那时还没回本"）；
    加仓日 cost_d 扩张但市值未跟涨 → 下台阶，反映"新成本稀释"的真实事件。"""

    if not held_funds:
        return []

    # R19-P1#3 同类:created 是用户可编辑字段,按日历键排序(int/混格式不炸不错序)
    sorted_funds = sorted(held_funds, key=lambda f: ymd_sort_key(f.get("created")))
    shares_map = {f["code"]: usable_decimal(f.get("shares"), positive=True) for f in sorted_funds}
    cost_map = {f["code"]: holding_total_cost(f)[0] for f in sorted_funds}
    # R19-P1#3 同类:created 先归一成 dash 形态再参与下面 `> d` 的比较 —— legacy
    # "20260101" 与 dash 净值日字典序比较恒判「未建仓」(该基金从整条回填曲线消失),
    # int 直接 TypeError。缺失/非法沿用原语义回落 earliest(从头计入)。
    def _created_dash(f):
        cd = parse_ymd(f.get("created"))
        return cd.strftime("%Y-%m-%d") if cd is not None else earliest

    created_map = {f["code"]: _created_dash(f) for f in sorted_funds}
    # v1.8.3:反推每日按市场市值(by_market),与 record_daily_snapshot 同口径。
    # v1.8.12 #11:同 record 路径走 resolve(手动覆盖优先),held_funds 即 funds.json 项自带 override。
    from web.fund_ops import CASH_DIVIDEND_INVALID, recorded_cash_dividend, resolve_market_group
    market_map = {f["code"]: resolve_market_group(f.get("name"), f.get("market_group"), f.get("code"))
                  for f in sorted_funds}
    recorded_map = {f["code"]: recorded_cash_dividend(f) for f in sorted_funds}
    from core.portfolio_returns import build_share_timeline
    timelines, mutual_cash = {}, {}
    for fund in sorted_funds:
        code = fund["code"]
        if not hk_mutual.is_mutual(code):
            continue
        timelines[code] = build_share_timeline(fund)
        facts = mutual_history.records(None, code, start=created_map[code], cache_only=True)
        prices = all_nav.get(code, {})
        # 回算期间官净发生修订时，不把旧净值与新分红合用。
        if any(d in prices and strict_decimal(prices[d]) != Decimal(r["DWJZ"])
               for r in facts for d in [r["FSRQ"]]):
            facts = []
        mutual_cash[code] = {
            r["FSRQ"]: Decimal(r["FHFCZ"] or "0") if "FHFCZ" in r and not r.get("PENDING") else None
            for r in facts
        }

    # 各基金"今日"基准：序列最后一条；与监控接口的实时 NAV 可能差 1 天，
    # 由 record_daily_snapshot 的实时估值覆盖回填占位。
    nav_today = {}
    ljjz_today = {}
    for code in shares_map:
        if code in all_dwjz and all_dwjz[code][1]:
            nav_today[code] = usable_decimal(all_dwjz[code][1][-1], positive=True)
        if code in all_ljjz and all_ljjz[code][1]:
            ljjz_today[code] = usable_decimal(all_ljjz[code][1][-1], positive=True)

    def lookup(series_map, code, d):
        if code not in series_map:
            return None
        dates, values = series_map[code]
        v = _ljjz_at_or_before(dates, values, d)
        return usable_decimal(v, positive=True)

    def mv_at(code, d):
        nav_t = nav_today.get(code)
        if not nav_t or nav_t <= 0:
            return None
        ljjz_t = ljjz_today.get(code)
        ljjz_d = lookup(all_ljjz, code, d)
        if ljjz_t and ljjz_t > 0 and ljjz_d:
            ratio = ljjz_d / ljjz_t
        else:
            nav_d = lookup(all_dwjz, code, d)
            if nav_d is None:
                return None
            ratio = nav_d / nav_t
        shares = shares_map[code]
        if shares is None or safe_finite(shares) is None or cost_map[code] is None:
            logger.warning("回算快照 %s 金额非有限或缺失，跳过该基金", code)
            return None
        return shares * nav_t * ratio

    all_dates = sorted({d for navs in all_nav.values() for d in navs if d >= earliest})
    if not all_dates:
        return []

    snapshots = []
    for d in all_dates:
        mv_d = cost_d = div_d = Decimal(0)
        pnl_market = pnl_cost = Decimal(0)
        active_count = 0
        mv_by_market: dict = {}
        for f in sorted_funds:
            code = f["code"]
            if created_map[code] > d:
                continue
            point_cost = cost_map[code]
            if code in timelines:
                price = usable_decimal(all_nav.get(code, {}).get(d), positive=True)
                balance = _mutual_ledger_at(f, d, timelines[code], mutual_cash[code])
                if price is None or balance is None:
                    continue
                shares, point_cost, paid = balance
                mv = shares * price
                if paid is not None:
                    pnl_market += mv
                    pnl_cost += point_cost
                    div_d += paid
            else:
                recorded = recorded_map[code]
                if recorded is CASH_DIVIDEND_INVALID or (recorded is not None and d < recorded.as_of):
                    continue
                mv = mv_at(code, d)
                if mv is None:
                    continue
                pnl_market += mv
                pnl_cost += cost_map[code]
                if recorded is not None:
                    div_d += recorded.amount
            mv_d += mv
            cost_d += point_cost
            active_count += 1
            mg = market_map[code]
            mv_by_market[mg] = mv_by_market.get(mg, Decimal(0)) + mv
        if active_count == 0 or cost_d <= 0:
            continue
        # v1.10.21 T42(自审 D 项):本函数是 `_maybe_repair_stale_partials`(record 每轮都调)的
        # 产点口,不经 record_daily_snapshot 的写侧守门直接 `history[i] = nb` 落盘;
        # `_to_float("1e310")` 静默给 inf(串形态不抛 OverflowError)。任一汇总量非有限 → 该日不产点。
        pnl_rate_d = (pnl_market + div_d - pnl_cost) / pnl_cost * 100 if pnl_cost > 0 else None
        if (not all(safe_finite(v) is not None for v in (mv_d, cost_d, pnl_cost, *mv_by_market.values()))
                or (pnl_rate_d is not None and safe_finite(pnl_rate_d) is None)):
            logger.warning("回算快照 %s 数值非有限(mv=%r cost=%r),该日不产点", d, mv_d, cost_d)
            continue
        point_cost = _round_finite(cost_d, 2)
        snapshots.append({
            "date": d,
            "market_val": _round_finite(mv_d, 2),
            "total_cost": point_cost,
            "holding_pnl_cost": _round_finite(pnl_cost, 2),
            "fund_count": active_count,
            "pnl_rate": _round_finite(pnl_rate_d, 4),
            "by_market": {k: _round_finite(v, 2) for k, v in mv_by_market.items()},
        })

    # v1.12.12:收益日历改由 earnings_service 按官方净值日计算，不再读快照点上的
    # actual_daily_pnl，回算点也就不再标注它。
    return snapshots
