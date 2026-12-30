'海外(美股隔夜)基金按「净值日 → 场次」分场记录与复利累计(纯函数,零 IO,不依赖 web)。'
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from core.money import D
from core.safe_num import safe_finite
from core.timeutil import parse_ymd
from core.trading_calendar import is_trading_day
from core.valuation import fx_quality, nav_alignment, regions, session_schedule
from core.valuation.constants import _ANCHOR_CURRENCY

logger = logging.getLogger(__name__)

SESSIONS_KEY = "sessions"
SESSIONS_VERSION_KEY = "sessions_version"
SESSIONS_SCHEMA_VERSION = 1
# 槽级元数据:写入场次记录时使用的净值日模式与场次族,读取侧据此校验映射未漂移。
SLOT_NAV_DAY_MODE_KEY = "nav_day_mode"
SLOT_SESSION_FAMILY_KEY = "session_family"
SESSION_FAMILY_US = "us"

# v1.10.23 假期 FX 保底分层的 FX 层编码(与 monitor.LiveMonitorEngine.FX_MODE_* 同值)。
FX_MODE_FRESH = "fresh"
FX_MODE_CLOSE_RECOVERY = "close_recovery"
FX_MODE_NEUTRAL_REFERENCE = "neutral_reference"
# v1.12.9 前 L2 槽 / 场次记录写入的学习闸标签;现只作保底出身标记,配对时按可学习读。
L2_LEGACY_LEARNING_BLOCK = "fx_close_recovery"
_FX_MODES = frozenset({FX_MODE_FRESH, FX_MODE_CLOSE_RECOVERY, FX_MODE_NEUTRAL_REFERENCE})
# 读侧开关关闭时,带保底出身的槽被**整体拒收**的原因码 —— 写入
# `TargetAccumulation.completeness_reason`(R6 起拒收发生在进入场次循环之前的整体早返回,
# 故**不再**是逐场 issue 原因;`acc.issues` 不承担这个信号、此时恒空)。
REASON_FALLBACK_DISABLED = "fx_fallback_disabled"
REASON_FX_SESSION_MISMATCH = "fx_session_mismatch"

PHASE_INFLIGHT = "inflight"
PHASE_CLOSED = "closed"
_PHASES = frozenset({PHASE_INFLIGHT, PHASE_CLOSED})

COMPLETE = "complete"
PARTIAL = "partial"
UNKNOWN = "unknown"

BASE_OFFICIAL = "official"
BASE_ESTIMATED_CHAIN = "estimated_chain"
BASE_UNAVAILABLE = "unavailable"

VALUE_SINGLE = "single"
VALUE_COMPOUND = "compound"
VALUE_LEGACY = "legacy"

# 只有「单场增量」来源才允许复利。fit = anchor 当日 change_pct(+ 同场 FX pp),逐场独立;
# 持仓穿透篮子会计日语义不同 —— 不是这一场的增量,不复利(旧记录里的 gsz / hybrid 同样不在名单内)。
COMPOUNDABLE_METHODS = frozenset({"fit"})

_DISPLAY_FIELDS = ("display_rate", "display_source", "display_policy_version", "fit_amp_beta")
_D_ZERO = Decimal("0")
_D_ONE = Decimal("1")
_D_HUNDRED = Decimal("100")
_RATE_PLACES = Decimal("0.0001")
_NAV_PLACES = Decimal("0.0001")
# 目标净值日向前回溯多少个日历日枚举应有场次:法定连休最长 ~8 天 + 周末 + 顺延,20 天足够。
_EXPECTED_LOOKBACK_DAYS = 20
# 基准链最多跨多少个 A 股交易日(防脏 cache 无界循环;正常官净滞后 1~3 日)。
_CHAIN_MAX_STEPS = 40
_FAR_FUTURE_SESSION = "99999999"


# ---------------------------------------------------------------------------
# 场次记录(写入侧契约)
# ---------------------------------------------------------------------------

def _ymd8(value) -> str:
    return value if isinstance(value, str) and len(value) == 8 and value.isdigit() else ""


def _valid_record(session_date, rec) -> bool:
    if not isinstance(rec, dict):
        return False
    if not _ymd8(session_date) or rec.get("session_date") != session_date:
        return False
    if not _ymd8(rec.get("target_nav_date")):
        return False
    if safe_finite(rec.get("raw_rate")) is None:
        return False
    if not isinstance(rec.get("raw_source"), str):
        return False
    if rec.get("phase") not in _PHASES:
        return False
    if not isinstance(rec.get("updated_at"), str):
        return False
    return True


def session_records(slot) -> dict:
    """槽内已校验的场次记录 `{session_date: record}`;损坏 / 版本不兼容 / 缺失 → 空 dict。

    不抛异常、不改槽:损坏结构记 warning 后返回空集合;是否旧槽须独立检查结构标记,
    绝不绕过版本重新拿顶层 `rate` 冒充完整累计。
    """
    if not isinstance(slot, dict):
        return {}
    raw = slot.get(SESSIONS_KEY)
    if raw is None:
        return {}
    version = slot.get(SESSIONS_VERSION_KEY)
    if not isinstance(raw, dict) or version != SESSIONS_SCHEMA_VERSION:
        logger.warning("pending 槽 sessions 结构不兼容(version=%r, type=%s),按无场次记录降级",
                       version, type(raw).__name__)
        return {}
    out = {}
    for session_date, rec in raw.items():
        if _valid_record(session_date, rec):
            out[session_date] = rec
        else:
            logger.warning("pending 槽 sessions[%r] 记录损坏,已忽略", session_date)
    return out


def upsert_session_record(slot, record) -> bool:
    """按 session_date 幂等写入一条场次记录;返回是否写入。

    - 同一场再次写入 = 替换该场 raw(最新行情优先),**并摘除该场旧 display 字段** ——
      display 必须与产生它的 raw 成对,禁止「新 raw 搭旧 display」;
    - 时间水位单调:新记录 `updated_at` 早于既有记录 → 视作迟到的旧结果,不回退(返回 False);
    - 其它场次原样保留(历史已收盘场冻结,当前场只更新自己);
    - 记录缺必填字段 / 非有限 raw → 不写(返回 False),槽其余内容不动;
    - 既有 sessions 结构不兼容 → 以本条记录重建(warning),不在损坏结构上追加。
    """
    if not isinstance(slot, dict) or not isinstance(record, dict):
        return False
    session_date = record.get("session_date")
    if not _valid_record(session_date, record):
        return False
    records = dict(session_records(slot))
    existing = records.get(session_date)
    if isinstance(existing, dict) and str(record.get("updated_at")) < str(existing.get("updated_at")):
        logger.debug("pending 槽 sessions[%s] 迟到写入(%s < %s)已忽略",
                     session_date, record.get("updated_at"), existing.get("updated_at"))
        return False
    clean = {k: v for k, v in record.items() if k not in _DISPLAY_FIELDS}
    records[session_date] = clean
    slot[SESSIONS_KEY] = records
    slot[SESSIONS_VERSION_KEY] = SESSIONS_SCHEMA_VERSION
    return True


def stamp_session_display(slot, session_date, *, display_rate, display_source,
                          display_policy_version, fit_amp_beta=None, raw_rate=None) -> bool:
    """给某场记录盖展示章(display 与 raw 成对);raw 不匹配或记录缺失 → 不盖,返回 False。

    `raw_rate` 传入本轮产出展示值所依据的 raw:与记录里的 raw 不一致说明展示值来自别的
    行情快照(如隔夜 carry 回放),绝不盖到这一场上。
    """
    records = session_records(slot)
    rec = records.get(session_date)
    if rec is None:
        return False
    disp = safe_finite(display_rate)
    if disp is None or not isinstance(display_source, str) or not display_source:
        return False
    if raw_rate is not None:
        expected = safe_finite(raw_rate)
        stored = safe_finite(rec.get("raw_rate"))
        if expected is None or stored is None or abs(round(expected, 4) - round(stored, 4)) > 1e-9:
            return False
    rec["display_rate"] = round(disp, 4)
    rec["display_source"] = display_source
    rec["display_policy_version"] = display_policy_version
    beta = safe_finite(fit_amp_beta)
    if beta is not None:
        rec["fit_amp_beta"] = round(beta, 4)
    else:
        rec.pop("fit_amp_beta", None)
    return True


def record_fx_mode(rec) -> str:
    """场次 FX 层；缺键的旧记录按 fresh，显式损坏的元数据按参考态。"""
    if not isinstance(rec, dict):
        return FX_MODE_FRESH
    if _malformed_fx_metadata(rec):
        return FX_MODE_NEUTRAL_REFERENCE
    return rec.get("fx_mode", FX_MODE_FRESH)


def record_fx_known(rec) -> bool:
    """该场 FX 是否已知；缺键的旧记录按 True，显式损坏按未知。"""
    if not isinstance(rec, dict):
        return True
    if _malformed_fx_metadata(rec):
        return False
    return rec.get("fx_known", True)


def _malformed_fx_metadata(rec: dict) -> bool:
    """只检查已出现的 FX 字段；缺键保留旧数据兼容语义。"""
    return (("fx_mode" in rec and (not isinstance(rec["fx_mode"], str)
                                   or rec["fx_mode"] not in _FX_MODES))
            or ("fx_known" in rec and not isinstance(rec["fx_known"], bool)))


def session_fx_conflicts(rec, entry) -> bool:
    """只拒绝有明确反证的美股拟合记录。旧版缺源时间时，用同场同涨跌的原配对核实。"""
    if not isinstance(rec, dict) or rec.get("raw_method") != "fit":
        return False
    anchor, day = rec.get("anchor"), rec.get("session_date")
    if not is_real_us_anchor(anchor) or record_fx_mode(rec) != FX_MODE_FRESH:
        return False
    if rec.get(REASON_FX_SESSION_MISMATCH) is True:
        return True
    if rec.get("fx_ts") is not None:
        return not fx_quality.fx_quote_matches_session({"ts": rec["fx_ts"]}, anchor, day)
    pairs = entry.get("session_fx_quotes") if isinstance(entry, dict) else None
    bound = pairs.get(anchor) if isinstance(pairs, dict) else None
    if not isinstance(bound, dict) or bound.get("session_date") != day:
        return False
    quote = bound.get("quote")
    pct = fx_quality.fx_change(quote)
    if pct is None or fx_quality.fx_quote_matches_session(quote, anchor, day):
        return False
    if rec.get("fx_pair"):
        return pct == safe_finite(rec.get("fx_pp"))
    # 旧版候选接管后清空了页面的汇率分量，也误清了场次分量。只在原始值确实
    # 加过这笔非零涨跌、且策略未对冲时拒绝，不能单凭相同场次推断使用过。
    strategy = entry.get("strategy")
    index = safe_finite(bound.get("anchor_change_pct"))
    return (isinstance(strategy, dict) and strategy.get("fx_hedged") is not True
            and index is not None and pct != 0 and round(index + pct, 4) == safe_finite(rec.get("raw_rate")))


def preserve_fx_conflict(entry, anchor, bound):
    """旧配对即将被替换，先在原待配场次记下已核实的冲突，随同一缓存版本落盘。"""
    if not is_real_us_anchor(anchor) or not isinstance(bound, dict):
        return
    day = bound.get("session_date")
    if not _ymd8(day) or fx_quality.fx_quote_matches_session(bound.get("quote"), anchor, day):
        return
    pending = entry.get("pending_estimates")
    if not isinstance(pending, dict):
        return
    for slot in pending.values():
        rec = session_records(slot).get(day)
        if rec and rec.get("anchor") == anchor and session_fx_conflicts(rec, entry):
            rec[REASON_FX_SESSION_MISMATCH] = True


def record_is_frozen_reference(rec) -> bool:
    """v1.12.8:该场是否已以「已收盘 + 最终报价 + FX 未知(L3)」入槽 —— 冻结判据(纯函数)。

    多场目标即使补到同场报价也保持参考状态，整段汇率交给槽级 fx_recovery 补算。
    记录层重记 L3 时沿用首次 fx_level_before。
    FX 元数据显式损坏按未知 → 冻结(与 `record_fx_known` 同为 fail-closed);缺键的旧记录
    按已知 → 不冻结。`final_quote` 只认 True。
    """
    return (
        isinstance(rec, dict)
        and rec.get("phase") == PHASE_CLOSED
        and rec.get("final_quote") is True
        and not record_fx_known(rec)
    )


def record_index_rate(rec):
    """v1.10.23:该场**纯指数**变动(raw − 实际计入的 FX pp),用于参考累计整段复利。

    旧记录缺 `index_rate` 时回落 `raw_rate − fx_pp`(fx_pp 缺则按 0),再回落 raw_rate。
    返回 float 或 None(raw 不可用)。
    """
    if not isinstance(rec, dict):
        return None
    value = safe_finite(rec.get("index_rate"))
    if value is not None:
        return value
    raw = safe_finite(rec.get("raw_rate"))
    if raw is None:
        return None
    return round(raw - (safe_finite(rec.get("fx_pp")) or 0.0), 4)


def slot_has_fallback_provenance(slot) -> bool:
    """v1.10.23 Review R5 P1:该槽是否**带假期 FX 保底分层的出身**(纯函数,不看开关)。

    判据取三者并集 —— 任一成立即为真:
    1. 槽级**存在** `fx_mode` 键且值 != `fresh`(中选估值走了 L2/L3;槽级从不写 fresh);
    2. 槽级 `learning_block` 以 `"fx_"` 开头(`fx_close_recovery` / `fx_neutral_reference`);
    3. **任一原始场次记录**带显式保底标记:**存在** `fx_mode` 键且值 != `fresh`、
       或 `fx_known is False`、任一 FX 元数据显式损坏、
       或记录级 `learning_block` 以 `"fx_"` 开头。
    ★ R7 P2:第 1/3 条判「键在且非 fresh」而**不是**「值 ∈ 两个已知枚举」——
    `fx_mode="bogus"` / None / "" 的脏记录必须算保底出身(fail-closed);
    只有**缺键**才 grandfather。

    判定只看**出身**,不看派生结果:R5 P1 的两个绕过点正是「从最终 `acc.issues` 反推」
    造成的 —— 无 sessions 的槽 issues 恒空;L2/L3 记录先命中 mismatch 就 continue。

    ★ R6 P1③:第 3 条**直接扫原始 `slot["sessions"]` 的每个 dict 值**,不经
    `session_records()` —— 后者会用 `_valid_record` 过滤掉缺 `updated_at` 等必填字段的
    记录,于是「一条损坏的 L3 记录」会让本函数返回 False、关闭开关后值照样透出;
    它还会对损坏槽打 warning,而本函数是**纯判定**、会被 `derive_base_chain` 的前序日
    循环反复调用,不该有日志副作用。这里只认显式标记,不做任何有效性校验 ——
    「记录坏不坏」与「它是不是保底产物」是两件事,出身优先。

    真正**没有任何新字段**的旧槽三条都不命中 → False,继续 grandfather。
    """
    if not isinstance(slot, dict):
        return False
    # ★ R7 P2:判据是「**键在** 且 值 != fresh」,不是「值 ∈ 两个已知枚举」——
    # 后者会让 `fx_mode="bogus"` / None / "" 且 `fx_known=True` 的脏记录漏成 fresh,
    # 关闭开关后照常完整展示(实测 est_rate=1.23 / est_nav=1.0123)。fail-closed:
    # 写过这个键就说明经手过保底分层的写侧,值坏了只能更可疑,不能更可信。
    # 仅**缺键**的旧记录继续 grandfather(那才是真正没碰过保底层的历史数据)。
    # 槽级同理,且槽级从不写 `fresh`(只在 L2/L3 中选时才写),任何显式非 fresh 值都算保底出身。
    if "fx_mode" in slot and slot.get("fx_mode") != FX_MODE_FRESH:
        return True
    block = slot.get("learning_block")
    if isinstance(block, str) and block.startswith("fx_"):
        return True
    raw = slot.get(SESSIONS_KEY)
    if isinstance(raw, dict):
        for rec in raw.values():
            if not isinstance(rec, dict):
                continue
            if "fx_mode" in rec and rec.get("fx_mode") != FX_MODE_FRESH:
                return True
            if rec.get("fx_known") is False or _malformed_fx_metadata(rec):
                return True
            rec_block = rec.get("learning_block")
            if isinstance(rec_block, str) and rec_block.startswith("fx_"):
                return True
    return False


def slot_fx_learning_block(slot) -> str | None:
    """v1.12.9:该槽因假期 FX 保底分层应阻断学习的原因;None = 可进学习(纯函数,不看开关)。

    与 `slot_has_fallback_provenance` 分工:出身 ≠ 阻断。L2 收盘回补(`close_recovery`)的
    FX 是同美东日、距收盘 ≤7500 s(v1.12.9 前 3900 s)的真实报价,比「次日 09:30 改记 fresh」更贴近收盘,
    照常进学习;只有 FX 因子 1.0 的 L3 参考值与显式损坏的元数据阻断。

    判定顺序:
    1. 槽级 `learning_block` 显式非空且不是旧 L2 标签(`L2_LEGACY_LEARNING_BLOCK`)→ 原样采用
       (`fx_neutral_reference` 及多场闸等非 FX 标签);
    2. 槽级 `fx_mode` 键在但非法,或任一原始场次记录 `_malformed_fx_metadata` → `fx_fallback_provenance`
       (fail-closed,与 R7 P2 同口径;直接扫原始 `slot["sessions"]`,不经 `session_records`);
    3. 槽级 `fx_mode == neutral_reference`,或任一记录 `fx_mode == neutral_reference` /
       `fx_known is False` / 记录级 `learning_block` 为 `fx_` 前缀且非旧 L2 标签 → `fx_neutral_reference`;
    4. 其余(fresh / close_recovery / 缺键旧记录 / 旧 L2 标签)→ None。
    """
    if not isinstance(slot, dict):
        return None
    block = slot.get("learning_block")
    if isinstance(block, str) and block and block != L2_LEGACY_LEARNING_BLOCK:
        return block
    malformed = False
    reference = False
    if "fx_mode" in slot:
        mode = slot.get("fx_mode")
        if not isinstance(mode, str) or mode not in _FX_MODES:
            malformed = True
        elif mode == FX_MODE_NEUTRAL_REFERENCE:
            reference = True
    raw = slot.get(SESSIONS_KEY)
    if isinstance(raw, dict):
        for rec in raw.values():
            if not isinstance(rec, dict):
                continue
            if _malformed_fx_metadata(rec):
                malformed = True
                continue
            if rec.get("fx_mode") == FX_MODE_NEUTRAL_REFERENCE or rec.get("fx_known") is False:
                reference = True
            rec_block = rec.get("learning_block")
            if (isinstance(rec_block, str) and rec_block.startswith("fx_")
                    and rec_block != L2_LEGACY_LEARNING_BLOCK):
                reference = True
    if malformed:
        return "fx_fallback_provenance"
    if reference:
        return "fx_neutral_reference"
    return None


def is_real_us_anchor(anchor) -> bool:
    """真外盘 us 锚判据;B 批起真源在 `regions.is_real_us_anchor`,这里保留同名委托。"""
    return regions.is_real_us_anchor(anchor)


def entry_is_session_aware(entry) -> bool:
    """cache entry 是否属于「按美股场次记录」的基金:真外盘 us 锚。"""
    strategy = entry.get("strategy") if isinstance(entry, dict) else None
    anchor = strategy.get("anchor") if isinstance(strategy, dict) else None
    return is_real_us_anchor(anchor)


# ---------------------------------------------------------------------------
# 应有场次
# ---------------------------------------------------------------------------

CANDIDATE_OPEN = "open"
CANDIDATE_HOLIDAY = "holiday"
CANDIDATE_UNCOVERED = "uncovered"


def _same_day_mode(mode) -> bool:
    return mode in (nav_alignment.NAV_DAY_MODE_US_SAME, nav_alignment.NAV_DAY_MODE_MUTUAL_SAME)


def _strict_china_workday(ymd, *, same=False, mode=None):
    """严格按中国日历顺延;覆盖未知时返回空串,不使用仅跳周末的降级映射。

    ``mode`` 为互认份额模式时改按互认交易日(沪深与香港都开市)顺延,香港休市表未覆盖同样返回空串。
    """
    day = parse_ymd(ymd)
    if day is None:
        return ""
    if not same:
        day += timedelta(days=1)
    mutual = mode == nav_alignment.NAV_DAY_MODE_MUTUAL_SAME
    try:
        for _ in range(_EXPECTED_LOOKBACK_DAYS + 1):
            dealing = regions.is_mutual_dealing_day(day) if mutual else is_trading_day(day)
            if dealing is None:
                return ""
            if dealing:
                return day.strftime("%Y%m%d")
            day += timedelta(days=1)
    except NotImplementedError:
        return ""
    return ""


def session_candidates(target_nav_date, mode):
    """映射到该净值日的美东工作日候选(升序),每个标 open / holiday / uncovered。

    枚举 [T-20 天, T] 的工作日,取 `_strict_china_workday` 按 mode 映射到 T 者;`holiday` = NYSE 已
    公布全日休市,`uncovered` = 该年份休市表未覆盖(可能是假日也可能是真场,凭日历分不清)。
    目标非法或中国日历无法证实映射 → None;美股记录只能证实开市,不能证实中国假期归属。
    """
    target = _ymd8(target_nav_date)
    t = parse_ymd(target)
    if t is None:
        return None
    found = []
    # next_day 的当天不可能计入本目标,不探测它的下一年日历,避免无关覆盖缺口误拦年末。
    first_delta = 0 if _same_day_mode(mode) else 1
    for delta in range(first_delta, _EXPECTED_LOOKBACK_DAYS + 1):
        day = t - timedelta(days=delta)
        if day.weekday() >= 5:
            continue
        ymd = day.strftime("%Y%m%d")
        mapped = _strict_china_workday(ymd, same=_same_day_mode(mode), mode=mode)
        if not mapped:
            return None
        if mapped != target:
            if _ymd8(mapped) and mapped < target:
                break  # 更早的工作日只会映射到更早的净值日
            continue
        open_ = session_schedule.is_us_session_day(ymd)
        status = CANDIDATE_UNCOVERED if open_ is None else (CANDIDATE_OPEN if open_ else CANDIDATE_HOLIDAY)
        found.append({"date": ymd, "status": status})
    found.sort(key=lambda c: c["date"])
    return found


def multi_session_gate(target_nav_date, mode):
    """学习链闸判据:可能场次 ≥2 → `multi_session_target`;其中含未覆盖年份候选 →
    `session_calendar_unknown`;中国映射日历未知也返回 unknown,已证实 ≤1 场才照常学习。"""
    if not _ymd8(target_nav_date) or parse_ymd(target_nav_date) is None:
        return None
    cands = session_candidates(target_nav_date, mode)
    if cands is None:
        return "session_calendar_unknown"
    possible = [c for c in cands if c["status"] != CANDIDATE_HOLIDAY]
    if len(possible) < 2:
        return None
    if any(c["status"] == CANDIDATE_UNCOVERED for c in possible):
        return "session_calendar_unknown"
    return "multi_session_target"


def all_sessions_confirmed_closed(target_nav_date, mode) -> bool:
    """映射到该净值日的场次非空，且全部是交易所公布的全日休市。映射未知、日历没覆盖、有任一场开市 → False。"""
    cands = session_candidates(target_nav_date, mode)
    return bool(cands) and all(c["status"] == CANDIDATE_HOLIDAY for c in cands)


def hk_multi_session_gate(target_nav_date):
    """港股真外盘锚(`regions.is_real_hk_anchor`)学习闸:目标净值日与上一个 A 股交易日之间
    夹着 A 股休市的工作日 → 港股可能另有场次累进该净值日 → `multi_session_target`;中国日历
    无法证实 → `session_calendar_unknown`;相邻 A 股交易日之间只隔周末 → None,照常学习。

    港股真外盘锚的待配槽按「港股报价日 → 同日或下一个 A 股交易日」落键,槽里只装最新一场的
    单日涨幅;A 股连休后首个净值日的官净却含休市期间全部港股场次(2026-09-28 漏 09-25 场,
    10-08 含 10-02～10-08 五场)。仓库已有港股全日休市表(`session_schedule._HK_FULL_CLOSE`),
    但只供审计(`hk_session_audit`)/ 影子,本闸有意不读、口径不变:夹着的工作日港股恰好也
    休市时同样保守拦截,只少学一条,不会放行多场样本。
    """
    target = parse_ymd(target_nav_date)
    if target is None:
        return None
    day = target - timedelta(days=1)
    try:
        for _ in range(_EXPECTED_LOOKBACK_DAYS):
            if is_trading_day(day):
                return None
            if day.weekday() < 5:
                return "multi_session_target"
            day -= timedelta(days=1)
    except NotImplementedError:
        return "session_calendar_unknown"
    return "session_calendar_unknown"


HK_AUDIT_SINGLE = "single"
HK_AUDIT_MULTI = "multi_session_target"
HK_AUDIT_ZERO = "zero_session_target"
HK_AUDIT_CN_UNKNOWN = "session_calendar_unknown"
HK_AUDIT_HK_UNKNOWN = "hk_calendar_unknown"


def hk_session_audit(target_nav_date):
    '港股精确场次审计(纯函数,**不接入运行时**):对照现行 `hk_multi_session_gate`。'
    target = parse_ymd(target_nav_date)
    if target is None:
        return None
    target_ymd = target.strftime("%Y%m%d")
    result = {
        "target": target_ymd,
        "verdict": HK_AUDIT_CN_UNKNOWN,
        "prev_cn_trading_day": None,
        "hk_sessions": [],
        "current_gate": hk_multi_session_gate(target_ymd),
    }
    prev = None
    day = target - timedelta(days=1)
    try:
        for _ in range(_EXPECTED_LOOKBACK_DAYS):
            if is_trading_day(day):
                prev = day
                break
            day -= timedelta(days=1)
    except NotImplementedError:
        return result
    if prev is None:
        return result
    result["prev_cn_trading_day"] = prev.strftime("%Y%m%d")
    sessions = []
    day = prev + timedelta(days=1)
    while day <= target:
        ymd = day.strftime("%Y%m%d")
        is_open = session_schedule.is_hk_session_day(ymd)
        if is_open is None:
            result["verdict"] = HK_AUDIT_HK_UNKNOWN
            return result
        if is_open:
            sessions.append(ymd)
        day += timedelta(days=1)
    result["hk_sessions"] = sessions
    if not sessions:
        result["verdict"] = HK_AUDIT_ZERO
    elif len(sessions) == 1:
        result["verdict"] = HK_AUDIT_SINGLE
    else:
        result["verdict"] = HK_AUDIT_MULTI
    return result


# ---------------------------------------------------------------------------
# 累计派生
# ---------------------------------------------------------------------------

@dataclass
class TargetAccumulation:
    target_nav_date: str
    mode: str
    cutoff_session: str
    include_inflight: bool
    session_aware: bool = False
    used: list = field(default_factory=list)          # 进入累计的场次记录(升序)
    recorded: list = field(default_factory=list)      # 进入累计的 session_date
    expected: list | None = None                      # 截止场次内应有 session;None=未知
    expected_total: list | None = None                # 不分截止的应有 session(明细用)
    missing: list = field(default_factory=list)
    issues: list = field(default_factory=list)        # [(session_date, reason)]
    completeness: str = UNKNOWN
    completeness_reason: str = ""
    includes_inflight: bool = False
    inflight_session: str | None = None
    as_of: str | None = None
    quote_as_of: str | None = None
    growth: Decimal | None = None
    rate: Decimal | None = None
    value_kind: str = VALUE_LEGACY
    compound_block: str | None = None
    formula_versions: list = field(default_factory=list)
    legacy_slot: bool = False                         # 有槽且没有任何新场次结构标记
    # —— v1.10.23 假期 FX 保底分层(设计稿 §6)——
    fx_unknown_sessions: list = field(default_factory=list)   # fx_known=False 的场(升序)
    reference: bool = False                           # 任一场 fx_known=False → 参考累计
    fx_recovered: bool = False                        # 节后整段 FX 补算已生效
    fx_growth: Decimal | None = None                  # level_after / level_before
    index_growth: Decimal | None = None               # Π(1 + index_rate_i/100)
    # R5 P1:读侧开关关闭 **且** 该槽带保底出身(`slot_has_fallback_provenance`)。
    # 消费方据此封口所有数值出口(主值 / partial_rate / 估算净值 / 金额 / 头条计数),
    # 不再从 `issues` 反推 —— issues 会被更早的 continue 短路,也覆盖不到 legacy 槽。
    fallback_rejected: bool = False

    @property
    def multi_session(self) -> bool:
        """目标是否应按多场累计处理(应有 ≥2 场,或已记录 ≥2 场);非场次感知基金恒 False。"""
        if not self.session_aware:
            return False
        if self.expected_total is not None and len(self.expected_total) >= 2:
            return True
        return len(self.used) >= 2

    @property
    def session_count(self) -> int:
        return len(self.used)

    @property
    def inflight_count(self) -> int:
        return 1 if self.includes_inflight else 0

    @property
    def available(self) -> bool:
        """累计值是否可作主数值:完整、可复利、且至少一场。"""
        return (
            self.rate is not None
            and self.completeness == COMPLETE
            and self.compound_block is None
            and self.session_count > 0
        )


def derive_target_accumulation(slot, *, target, mode, cutoff_session, include_inflight,
                               inflight_session=None, session_aware=True,
                               fallback_enabled=True, entry=None):
    '对某净值日槽在给定截止场次内做累计派生(纯计算,不改槽)。'
    target = _ymd8(target)
    acc = TargetAccumulation(
        target_nav_date=target, mode=mode, cutoff_session=str(cutoff_session or ""),
        include_inflight=bool(include_inflight), session_aware=bool(session_aware),
        inflight_session=inflight_session if include_inflight else None,
    )
    if not target:
        acc.completeness_reason = "invalid_target"
        return acc
    # R6 P1:provenance 判定必须排在**所有**后续早返回之前 —— 此前它落在
    # `calendar_uncovered:CN`(日历未覆盖)与 `not session_aware`(策略已迁到代理锚)
    # 两个 return 之后,于是:① 2028 年带槽级保底标记的槽关闭时仍经 partial_rate 透出;
    # ② 历史 L2/L3 槽在基金改锚成代理锚后,关闭时仍被当普通代理估值显示。
    # 出身与「这个净值日的日历 / 当前策略是什么」无关,判定不该依赖它们。
    if not fallback_enabled and slot_has_fallback_provenance(slot):
        acc.fallback_rejected = True
        acc.legacy_slot = False
        acc.completeness = PARTIAL
        acc.completeness_reason = REASON_FALLBACK_DISABLED
        return acc
    records = session_records(slot)
    if any(session_fx_conflicts(rec, entry) for day, rec in records.items()
           if day <= (acc.cutoff_session or _FAR_FUTURE_SESSION)):
        acc.completeness_reason = REASON_FX_SESSION_MISMATCH
        return acc
    cands = session_candidates(target, mode)
    if cands is None:
        acc.completeness_reason = "calendar_uncovered:CN"
        return acc
    # 「可能场次」= 候选剔除已公布休市;未覆盖年份的候选保留(记录能证实它是真场)。
    expected_total = [c["date"] for c in cands if c["status"] != CANDIDATE_HOLIDAY]
    uncovered_dates = {c["date"] for c in cands if c["status"] == CANDIDATE_UNCOVERED}
    acc.expected_total = expected_total
    if not session_aware:
        # 代理锚等:不做完整性声明、不复利;可能场次仍给出(基准链判 flat 日用)。
        acc.completeness_reason = "not_session_aware"
        acc.legacy_slot = isinstance(slot, dict)
        return acc

    cutoff = acc.cutoff_session or _FAR_FUTURE_SESSION
    acc.expected = [s for s in expected_total if s <= cutoff]

    acc.legacy_slot = isinstance(slot, dict) and not any(
        key in slot for key in (SESSIONS_KEY, SESSIONS_VERSION_KEY,
                                SLOT_NAV_DAY_MODE_KEY, SLOT_SESSION_FAMILY_KEY)
    )
    if isinstance(slot, dict) and not acc.legacy_slot:
        raw = slot.get(SESSIONS_KEY)
        if (not isinstance(raw, dict) or slot.get(SESSIONS_VERSION_KEY) != SESSIONS_SCHEMA_VERSION
                or len(raw) != len(records)):
            acc.completeness_reason = "invalid_session_records"
            return acc
    for session_date in sorted(records):
        rec = records[session_date]
        if session_date > cutoff:
            continue
        if rec.get("target_nav_date") != target or nav_alignment.us_session_nav_date(session_date, mode) != target:
            acc.issues.append((session_date, "mapping_mismatch"))
            continue
        rec_mode = rec.get("nav_day_mode")
        if rec_mode not in (None, mode):
            acc.issues.append((session_date, "mode_mismatch"))
            continue
        if rec.get("phase") == PHASE_INFLIGHT:
            if include_inflight and session_date == inflight_session:
                acc.includes_inflight = True
            else:
                acc.issues.append((session_date, "final_quote_missing"))
                continue
        acc.used.append(rec)
        acc.recorded.append(session_date)

    if acc.used:
        stamps = [r.get("updated_at") for r in acc.used if isinstance(r.get("updated_at"), str)]
        acc.as_of = max(stamps) if stamps else None
        acc.quote_as_of = acc.used[-1].get("quote_as_of") if isinstance(acc.used[-1].get("quote_as_of"), str) else None
        versions = []
        for r in acc.used:
            v = r.get("formula_version")
            if isinstance(v, str) and v and v not in versions:
                versions.append(v)
        acc.formula_versions = versions

    # —— 完整性 ——
    if acc.legacy_slot:
        # 升级前写入 / 非 fit 路径整槽替换后的槽:有值但没有场次证据。单场目标由调用方沿用
        # 既有槽读取(升级窗口兼容);多场目标只能标「完整性待确认」,不伪造早几场为 0。
        acc.completeness = UNKNOWN
        acc.completeness_reason = "legacy_slot"
    else:
        acc.missing = [s for s in acc.expected if s not in acc.recorded]
        unexpected = [s for s in acc.recorded if s not in expected_total]
        missing_uncovered = [s for s in acc.missing if s in uncovered_dates]
        if missing_uncovered:
            # 缺的那天日历分不清是假日还是漏记 → 只能 unknown;已记录的候选即证实为真场
            acc.completeness = UNKNOWN
            acc.completeness_reason = "calendar_uncovered:" + ",".join(
                sorted({s[:4] for s in missing_uncovered}))
        elif acc.missing:
            acc.completeness = PARTIAL
            acc.completeness_reason = "missing_sessions"
        elif unexpected:
            acc.completeness = PARTIAL
            acc.completeness_reason = "unexpected_session"
        else:
            acc.completeness = COMPLETE
            acc.completeness_reason = "ok"
        if acc.issues and acc.completeness == COMPLETE:
            # 有记录被拒(缺最终行情 / 映射漂移)但恰好不在应有集合里也不能宣称完整
            acc.completeness = PARTIAL
            acc.completeness_reason = acc.issues[0][1]

    # —— 复利 ——
    if not acc.used:
        return acc
    # 来源资格先于「单场直接返回」:多场目标(应有 ≥2 场)哪怕目前只记录了一场,也必须是
    # 单场增量来源,否则后续无法与其它场复利、现在也不能当完整累计入账(Review P1-5)。
    incompatible = [
        r.get("session_date") for r in acc.used
        if not r.get("compoundable") or r.get("raw_method") not in COMPOUNDABLE_METHODS
    ]
    if incompatible and acc.multi_session:
        acc.compound_block = "source_incompatible:" + ",".join(incompatible)
        return acc
    # —— v1.10.23 参考累计(设计稿 §6)——
    # 任一场 fx_known=False(L3 参考场)→ 整段标 reference:逐场 FX 已不可知,
    # 不能再把「已知场的逐日 FX」与「整段 FX 补算」重复叠加,故**所有场**改用 index_rate
    # 复利得 index_growth;槽里有完整 fx_recovery 时再乘一次整段 FX 因子(不分配到任何一场)。
    # R3 P1:开关关闭时 L2/L3 场根本进不了 acc.used(上面已按缺最终行情拒收),
    # 这里的 fx_unknown_sessions 自然为空、reference 恒 False、_finish_reference 不可达、
    # fx_recovery 也不被消费 —— 展示回到 v1.10.22 的留空口径。显式与条件同写一处,
    # 防后续有人放宽上面的拒收却忘了这里。
    acc.fx_unknown_sessions = ([r.get("session_date") for r in acc.used
                                if not record_fx_known(r)] if fallback_enabled else [])
    acc.reference = bool(fallback_enabled and acc.fx_unknown_sessions)
    if acc.reference and len(acc.used) == 1:
        # 单场参考:index_rate == raw_rate(L3 的 fx_pp 恒 0),仍要经整段 FX 补算通道,
        # 这样节后首笔新鲜 FX 到来时单场参考也能自动校准。
        return _finish_reference(acc, slot, _used_anchor(acc))
    if len(acc.used) == 1:
        acc.value_kind = VALUE_SINGLE
        rate_f = safe_finite(acc.used[0].get("raw_rate"))
        acc.rate = D(rate_f)
        acc.growth = _D_ONE + acc.rate / _D_HUNDRED
        return acc
    # 来自不同公式版本 / 不同锚(策略变更)的场次不能静默拼接复利
    if len(acc.formula_versions) > 1:
        acc.compound_block = "formula_mismatch:" + ",".join(acc.formula_versions)
        return acc
    anchors = []
    for r in acc.used:
        a = r.get("anchor")
        if isinstance(a, str) and a and a not in anchors:
            anchors.append(a)
    if len(anchors) > 1:
        acc.compound_block = "anchor_mismatch:" + ",".join(anchors)
        return acc
    if acc.reference:
        return _finish_reference(acc, slot, _used_anchor(acc))
    growth = _D_ONE
    try:
        for r in acc.used:
            growth *= (_D_ONE + D(safe_finite(r.get("raw_rate"))) / _D_HUNDRED)
    except (InvalidOperation, ArithmeticError):
        acc.compound_block = "arithmetic_error"
        return acc
    acc.growth = growth
    acc.rate = ((growth - _D_ONE) * _D_HUNDRED).quantize(_RATE_PLACES)
    acc.value_kind = VALUE_COMPOUND
    return acc


def _used_anchor(acc):
    """进入累计的场次所共用的锚;任一缺失 / 未知 / 不一致 → None(不补算)。

    R5 P2:原实现返回**首个非空** anchor,于是混合场次 `[None, usIXIC]` 与
    `[usIXIC, None]` 都能整段补算 —— 缺 anchor 的那一场根本证明不了自己是同一币种,
    只是恰好排在后面(或前面)就被忽略。`anchor_mismatch` 闸只在**多场**分支跑,
    且比对的是「非空锚的集合」,同样漏掉 None。
    改为全量一致性:每条记录都必须有 anchor、都在 `_ANCHOR_CURRENCY` 内、且完全相同。
    """
    anchors = set()
    for r in acc.used:
        a = r.get("anchor")
        if not isinstance(a, str) or a not in _ANCHOR_CURRENCY:
            return None
        anchors.add(a)
    if len(anchors) != 1:
        return None
    return anchors.pop()


def _fx_recovery_growth(slot, anchor=None, *, single_day=None):
    'v1.10.23 §5.5:槽级 `fx_recovery` → 整段 FX 因子 `level_after / level_before`。'
    rec = slot.get("fx_recovery") if isinstance(slot, dict) else None
    if not isinstance(rec, dict):
        return None
    pair = rec.get("pair")
    if not isinstance(pair, str) or not pair:
        return None
    if _ANCHOR_CURRENCY.get(anchor) != pair:
        return None
    before = safe_finite(rec.get("level_before"))
    after = safe_finite(rec.get("level_after"))
    ts_before = safe_finite(rec.get("ts_before"))
    ts_after = safe_finite(rec.get("ts_after"))
    if before is None or after is None or before <= 0 or after <= 0:
        return None
    if ts_before is None or ts_after is None or not ts_after > ts_before:
        return None
    if (single_day and is_real_us_anchor(anchor)
            and not fx_quality.fx_quote_matches_session({"ts": ts_after}, anchor, single_day)):
        return None
    try:
        return D(after) / D(before)
    except (InvalidOperation, ArithmeticError):
        return None


def _finish_reference(acc, slot, anchor=None):
    'v1.10.23 §6 参考累计收尾:所有场用 `index_rate` 复利,再乘一次整段 FX 因子。'
    index_growth = _D_ONE
    try:
        for r in acc.used:
            idx = record_index_rate(r)
            if idx is None:
                acc.compound_block = "index_rate_missing"
                return acc
            index_growth *= (_D_ONE + D(idx) / _D_HUNDRED)
    except (InvalidOperation, ArithmeticError):
        acc.compound_block = "arithmetic_error"
        return acc
    acc.index_growth = index_growth
    growth = index_growth
    # 多场目标即使只收了一场，也按整段恢复。真正的单场不能用次日价差变相换日。
    single_day = None if acc.multi_session else acc.used[0]["session_date"]
    fx_growth = _fx_recovery_growth(slot, anchor, single_day=single_day)
    if fx_growth is not None:
        acc.fx_growth = fx_growth
        acc.fx_recovered = True
        try:
            growth = index_growth * fx_growth
        except (InvalidOperation, ArithmeticError):
            acc.compound_block = "arithmetic_error"
            return acc
    acc.growth = growth
    acc.rate = ((growth - _D_ONE) * _D_HUNDRED).quantize(_RATE_PLACES)
    acc.value_kind = VALUE_SINGLE if len(acc.used) == 1 else VALUE_COMPOUND
    return acc


# ---------------------------------------------------------------------------
# 基准链
# ---------------------------------------------------------------------------

@dataclass
class BaseChain:
    base_kind: str
    base_nav: Decimal | None
    base_nav_date: str | None            # YYYYMMDD:起点净值对应日期(官净日或链末日)
    official_nav_date: str | None
    chain: list = field(default_factory=list)   # [{"nav_date", "growth", "kind"}]
    reason: str = ""

    @property
    def available(self) -> bool:
        return self.base_nav is not None and self.base_kind != BASE_UNAVAILABLE


def _legacy_slot_growth(slot):
    """无场次记录的旧槽:沿用既有「display 对优先、否则 raw」口径换算 growth。"""
    if not isinstance(slot, dict):
        return None
    disp = safe_finite(slot.get("display_rate"))
    if disp is not None and slot.get("display_source"):
        return _D_ONE + D(disp) / _D_HUNDRED
    raw = safe_finite(slot.get("rate"))
    if raw is None:
        return None
    return _D_ONE + D(raw) / _D_HUNDRED


def derive_base_chain(entry, *, target, mode, act_ymd, act_nav, session_aware=True,
                      fallback_enabled=True):
    """目标净值日的起点净值:最近官净直接适用 → official;中间还有未确认净值日 → 逐日串接。

    任一前序日:应有场次未知 / 记录不完整 / 来源不可复利 / 槽缺失 → `unavailable`(金额与
    估算净值留空,不套最新官净冒充)。前序日按映射**没有**任何应有场次(美股假日、A 股开市)
    → 模型无该日变化,记 growth=1(`flat`);前序全是 flat 日时起点仍是最近官净,按 official
    返回(chain 保留 flat 明细),与既有「按最新官净为基」行为一致。非真外盘 us 锚(代理锚)
    的前序日按应有场次判 flat,否则沿用旧槽「display 对优先、否则 raw」的单场值串接。

    `fallback_enabled`(R3 P1):同 `derive_target_accumulation` —— 起点链里的前序日
    同样要受读侧开关约束,否则关掉开关后主目标留空、起点链却还在拿 L2/L3 场串接,
    两处口径分叉。调用方读 `shadow.fx_fallback_enabled()` 后传入(本模块零 env 依赖)。
    """
    target = _ymd8(target)
    act = _ymd8(act_ymd)
    nav = D(act_nav)
    if not target or not act or nav <= _D_ZERO:
        return BaseChain(BASE_UNAVAILABLE, None, None, act or None, reason="missing_official")
    start = _strict_china_workday(act, mode=mode)
    if not start:
        return BaseChain(BASE_UNAVAILABLE, None, None, act, reason="chain_calendar_unknown")
    if start == target:
        return BaseChain(BASE_OFFICIAL, nav, act, act, reason="ok")
    if start > target:
        return BaseChain(BASE_UNAVAILABLE, None, None, act, reason="target_not_after_official")
    pending = entry.get("pending_estimates") if isinstance(entry, dict) else None
    pending = pending if isinstance(pending, dict) else {}
    growth = _D_ONE
    chain = []
    day = start
    for _ in range(_CHAIN_MAX_STEPS):
        if day >= target:
            break
        slot = pending.get(day)
        # R5 P1:前序日同样按**出身**判 —— 带保底出身的槽在关闭时一律不串接
        # (哪怕它是无 sessions 的 legacy 槽:下面 `legacy` 分支会拿顶层 rate/display
        # 串进 growth,那正是绕过开关的第二个出口)。
        if not fallback_enabled and slot_has_fallback_provenance(slot):
            return BaseChain(BASE_UNAVAILABLE, None, None, act, chain,
                             reason=f"chain_{REASON_FALLBACK_DISABLED}:{day}")
        acc = derive_target_accumulation(
            slot, target=day, mode=mode, cutoff_session=_FAR_FUTURE_SESSION,
            include_inflight=False, session_aware=session_aware,
            fallback_enabled=fallback_enabled, entry=entry,
        )
        if acc.completeness_reason == REASON_FX_SESSION_MISMATCH:
            return BaseChain(BASE_UNAVAILABLE, None, None, act, chain,
                             reason=f"chain_{REASON_FX_SESSION_MISMATCH}:{day}")
        if acc.expected_total is None:
            return BaseChain(BASE_UNAVAILABLE, None, None, act, chain,
                             reason=f"chain_calendar_unknown:{day}")
        if not acc.expected_total:
            chain.append({"nav_date": day, "growth": _D_ONE, "kind": "flat"})
            day = _strict_china_workday(day, mode=mode)
            if not day:
                return BaseChain(BASE_UNAVAILABLE, None, None, act, chain, reason="chain_calendar_unknown")
            continue
        if session_aware:
            if not acc.multi_session:
                # 单场前序:必须与该日**页面展示**同一口径 —— display 对(β 校准)优先、否则
                # raw(Review P1-3:前序展示 1.05 而链用 1.10 会让下一笔起点与页面自相矛盾)。
                # 有记录的单场前序还必须完整(缺最终行情 / 漂移 → 不可用)。
                if not acc.legacy_slot and not acc.available:
                    why = acc.compound_block or acc.completeness_reason or "missing"
                    return BaseChain(BASE_UNAVAILABLE, None, None, act, chain,
                                     reason=f"chain_incomplete:{day}:{why}")
                g = _legacy_slot_growth(slot)
                if g is None:
                    return BaseChain(BASE_UNAVAILABLE, None, None, act, chain,
                                     reason=f"chain_missing:{day}")
                chain.append({"nav_date": day, "growth": g,
                              "kind": VALUE_LEGACY if acc.legacy_slot else VALUE_SINGLE})
                growth *= g
            elif acc.available and acc.growth is not None:
                chain.append({"nav_date": day, "growth": acc.growth, "kind": acc.value_kind})
                growth *= acc.growth
            else:
                why = acc.compound_block or acc.completeness_reason or "missing"
                return BaseChain(BASE_UNAVAILABLE, None, None, act, chain,
                                 reason=f"chain_incomplete:{day}:{why}")
        else:
            g = _legacy_slot_growth(slot)
            if g is None:
                return BaseChain(BASE_UNAVAILABLE, None, None, act, chain,
                                 reason=f"chain_missing:{day}")
            chain.append({"nav_date": day, "growth": g, "kind": VALUE_LEGACY})
            growth *= g
        day = _strict_china_workday(day, mode=mode)
        if not day:
            return BaseChain(BASE_UNAVAILABLE, None, None, act, chain, reason="chain_calendar_unknown")
    else:
        return BaseChain(BASE_UNAVAILABLE, None, None, act, chain, reason="chain_too_long")
    if day != target:
        return BaseChain(BASE_UNAVAILABLE, None, None, act, chain, reason="chain_gap")
    if all(c["kind"] == "flat" for c in chain):
        return BaseChain(BASE_OFFICIAL, nav, act, act, chain, reason="flat_chain")
    last = chain[-1]["nav_date"] if chain else act
    return BaseChain(BASE_ESTIMATED_CHAIN, nav * growth, last, act, chain, reason="ok")


def estimated_nav(base_nav, growth):
    """起点净值 × 累计因子 → 估算净值(Decimal,4 位);任一缺失 → None。"""
    if base_nav is None or growth is None:
        return None
    try:
        return (D(base_nav) * growth).quantize(_NAV_PLACES)
    except (InvalidOperation, ArithmeticError):
        return None


# ---------------------------------------------------------------------------
# 展示选择(方案 §5)
# ---------------------------------------------------------------------------

PURPOSE_VALUATION = "valuation"   # 估值列及其估算净值
PURPOSE_PNL = "pnl"               # 当日收益 / 头条预估


@dataclass
class DisplayTarget:
    target: str
    cutoff_session: str
    include_inflight: bool
    # closed | inflight_same_nav | inflight_after_midnight | inflight_new_target | hold_previous
    # | proxy_after_midnight(§7,代理锚零点后翻页:目标已滚到在途场映射的净值日,但不含在途值)
    state: str
    inflight_session: str | None = None


STATE_PROXY_AFTER_MIDNIGHT = "proxy_after_midnight"


def select_display_target(*, mode, act_ymd, closed_session, inflight_session, today_bjt_ymd,
                          purpose, session_aware=True):

    closed_target = nav_alignment.us_session_nav_date(closed_session, mode)
    if not _ymd8(closed_target):
        return None
    if not inflight_session:
        return DisplayTarget(closed_target, closed_session, False, "closed")
    inflight_target = nav_alignment.us_session_nav_date(inflight_session, mode)
    if not _ymd8(inflight_target):
        return DisplayTarget(closed_target, closed_session, False, "closed")
    after_midnight = _ymd8(today_bjt_ymd) and today_bjt_ymd > inflight_session
    if not session_aware:
        if after_midnight and inflight_target > closed_target:
            return DisplayTarget(inflight_target, inflight_session, False, STATE_PROXY_AFTER_MIDNIGHT)
        return DisplayTarget(closed_target, closed_session, False, "closed")
    if after_midnight:
        return DisplayTarget(inflight_target, inflight_session, True, "inflight_after_midnight",
                             inflight_session)
    if inflight_target == closed_target:
        if purpose == PURPOSE_VALUATION:
            return DisplayTarget(inflight_target, inflight_session, True, "inflight_same_nav",
                                 inflight_session)
        return DisplayTarget(closed_target, closed_session, False, "closed")
    prev_confirmed = bool(_ymd8(act_ymd)) and act_ymd >= closed_target
    if purpose == PURPOSE_VALUATION and prev_confirmed:
        return DisplayTarget(inflight_target, inflight_session, True, "inflight_new_target",
                             inflight_session)
    return DisplayTarget(closed_target, closed_session, False, "hold_previous")


# ---------------------------------------------------------------------------
# 序列化(API 明细)
# ---------------------------------------------------------------------------

def _dash(ymd):
    return f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:8]}" if _ymd8(ymd) else None


def accumulation_detail(acc, base=None, *, estimated_nav_value=None, amount_available=None,
                        partial_rate=None):
    """把派生结果压成 JSON 安全的明细 dict(供 API / 前端展示,金额缺失不格式化成 0)。

    `partial_rate`:累计不完整 / 待确认时「已记录部分」的涨幅 —— 只进明细,不占主估值位
    (Review P2-6)。"""
    if acc is None:
        return None
    detail = {
        "target_nav_date": _dash(acc.target_nav_date),
        "cutoff_session": _dash(acc.cutoff_session),
        "includes_inflight": bool(acc.includes_inflight),
        "inflight_session": _dash(acc.inflight_session) if acc.inflight_session else None,
        "session_count": acc.session_count,
        "inflight_count": acc.inflight_count,
        "sessions": [_dash(s) for s in acc.recorded],
        "session_range": [_dash(acc.recorded[0]), _dash(acc.recorded[-1])] if acc.recorded else None,
        "expected_count": len(acc.expected) if acc.expected is not None else None,
        "missing_sessions": [_dash(s) for s in acc.missing],
        "completeness": acc.completeness,
        "completeness_reason": acc.completeness_reason,
        "issues": [[_dash(s), why] for s, why in acc.issues],
        "as_of": acc.as_of,
        "quote_as_of": acc.quote_as_of,
        "value_kind": acc.value_kind,
        "compound_block": acc.compound_block,
        "formula_versions": list(acc.formula_versions),
        "legacy_slot": bool(acc.legacy_slot),
        "session_aware": bool(acc.session_aware),
        # —— v1.10.23 假期 FX 保底分层(设计稿 §6)——
        "fx_unknown_sessions": [_dash(s) for s in acc.fx_unknown_sessions],
        "reference": bool(acc.reference),
        "fx_recovered": bool(acc.fx_recovered),
        "fallback_rejected": bool(acc.fallback_rejected),
        "fx_growth": str(acc.fx_growth) if acc.fx_growth is not None else None,
        "fx_modes": {_dash(r.get("session_date")): record_fx_mode(r) for r in acc.used
                     if _ymd8(r.get("session_date"))},
    }
    if base is not None:
        detail.update({
            "base_kind": base.base_kind,
            "base_nav": str(base.base_nav) if base.base_nav is not None else None,
            "base_nav_date": _dash(base.base_nav_date) if base.base_nav_date else None,
            "official_nav_date": _dash(base.official_nav_date) if base.official_nav_date else None,
            "base_reason": base.reason,
            "chain": [
                {"nav_date": _dash(c["nav_date"]), "growth": str(c["growth"]), "kind": c["kind"]}
                for c in base.chain
            ],
        })
    detail["estimated_nav"] = str(estimated_nav_value) if estimated_nav_value is not None else None
    detail["amount_available"] = bool(amount_available) if amount_available is not None else None
    detail["partial_rate"] = float(partial_rate) if partial_rate is not None else None
    return detail
