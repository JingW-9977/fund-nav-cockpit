"""海外候选记账(统一估值系统分支二「海外攒数据」)。纯函数,不做网络与文件 IO。

两个独立的记账台实例,各有自己的记录层、参数快照和训练历史,互不相干,也不碰境内实例:

- ``hk``:净值按港股当日收盘计的基金。北京时间 16:15 之后采样。
- ``us``:净值按美股场次计的基金。美东收盘后采样,目标净值日按现行映射(``nav_alignment``)。

与境内实例共用的:记录层、参数快照的发布与登记、配对、过期与修订、训练函数、预测函数。
这里只有海外特有的:因子清单与公司行动、场次与净值日、汇率腿、采样批次、基金归属与准入。
合同见 docs/CANDIDATE_LAB_OVERSEAS.md。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from core import trading_calendar
from core.mutual_identity import is_mutual
from core.valuation import mutual_sessions
from core.candidate_lab import capture, contract, factors, fx_mid, models, nightly, training, universe
from core.candidate_lab.chainlog import format_ts
from core.valuation import evidence_ledger, nav_alignment, overnight_identity, overseas_sessions, product_names, session_schedule

OV_CONTRACT_VERSION = "candidate_lab_overseas_contract_v1"
QUOTE_SOURCE = "tencent_kline+tencent_qt"
FX_SOURCE = "cfets_mid"
_BEIJING = timezone(timedelta(hours=8))
_EASTERN = ZoneInfo("America/New_York")

# ── 时间规则(方案 6.6) ────────────────────────────────────────────────
# 港股截面:北京时间目标净值日当天 16:15 ≤ 时刻 < 17:30(港股 16:00 收市,收市竞价到 16:10 前后)。
HK_WINDOW_START_HHMM = "1615"
HK_WINDOW_END_HHMM = "1730"
# 美股截面:美东收盘(常规 16:00,半日市 13:00)之后 25 分钟起、6 小时内。
US_SETTLE_MINUTES = 25
US_WINDOW_HOURS = 6
# 一次采样至少要有这么大比例的因子拿到合格的收盘事实,否则本次不写、留给窗口内的下一次补跑。
MIN_VALID_COVERAGE = 0.8
# 日线里的收盘价与实时行情的现价应当是同一个数;相对偏差超过它就不用。
CLOSE_MATCH_TOL = 1e-4
# 找「上一场」时最多往回看的自然日数;最长的休市也到不了这么久。
PREV_SESSION_MAX_GAP_DAYS = 15
# 股数变动倍数(或其倒数)至少这么大,才分得清一条日线在拆并那一行是不是已经被复权过。
SPLIT_CHECK_MIN_RATIO = 1.5
# 分红行没有采样旁证时,拿同一供应商的前复权序列来对:由分红前后两行的日线价与对照价,反推出「对照序列认为这次
# 分了多少」(按比例、按减法两种算法各算一遍,取范围);扣掉对照价两位小数的舍入之后,至少要有实际每股现金的这么多。
REFERENCE_GAP_MIN_SHARE = 0.25
# 报价的最小刻度是一分钱,舍入最多差半分。每股现金不到半分钱的,在对照价上看不出差别,这个办法核不了。
PRICE_ROUND_ERR = 0.005
REFERENCE_MIN_CASH = 0.005


@dataclass(frozen=True)
class Lab:
    name: str           # hk | us
    store_name: str     # 记账台目录名(在 data/ 下)


LABS = {"hk": Lab("hk", "candidate_lab_hk"), "us": Lab("us", "candidate_lab_us")}

# ── 因子清单(代码常量,改动走 Review;公司行动的核对见合同 3.2) ─────────────
# 美股指数:价格指数,没有公司行动。值是日线接口用的代码。
US_INDEX = {"usINX": "us.INX", "usNDX": "us.NDX", "usDJI": "us.DJI", "usIXIC": "us.IXIC"}
# 美股 ETF:日线是不复权收盘价,分红与拆并逐条取自同一接口的除权信息,由本模块还原。
US_ETF = {
    "usAAXJ": "usAAXJ.OQ", "usARKK": "usARKK.AM", "usDBO": "usDBO.AM", "usDIA": "usDIA.AM", "usEEM": "usEEM.AM",
    "usEFA": "usEFA.AM", "usEMB": "usEMB.OQ", "usEWG": "usEWG.AM", "usEWJ": "usEWJ.AM", "usEWQ": "usEWQ.AM",
    "usEWT": "usEWT.AM", "usEWU": "usEWU.AM", "usEWY": "usEWY.AM", "usFXI": "usFXI.AM", "usGLD": "usGLD.AM",
    "usHYG": "usHYG.AM", "usIBB": "usIBB.OQ", "usIEO": "usIEO.AM", "usINDA": "usINDA.AM", "usIWM": "usIWM.AM",
    "usIXC": "usIXC.AM", "usIXJ": "usIXJ.AM", "usKWEB": "usKWEB.AM", "usLQD": "usLQD.AM", "usQQQ": "usQQQ.OQ",
    "usREET": "usREET.AM", "usRSPH": "usRSPH.AM", "usRWR": "usRWR.AM", "usSLV": "usSLV.AM", "usSMH": "usSMH.OQ",
    "usSOXX": "usSOXX.OQ", "usSPY": "usSPY.AM", "usTLT": "usTLT.OQ", "usUSL": "usUSL.AM", "usUSO": "usUSO.AM",
    "usVGK": "usVGK.AM", "usVNM": "usVNM.AM", "usVNQ": "usVNQ.AM", "usXBI": "usXBI.AM", "usXLB": "usXLB.AM",
    "usXLC": "usXLC.AM", "usXLE": "usXLE.AM", "usXLF": "usXLF.AM", "usXLI": "usXLI.AM", "usXLK": "usXLK.AM",
    "usXLP": "usXLP.AM", "usXLRE": "usXLRE.AM", "usXLU": "usXLU.AM", "usXLV": "usXLV.AM", "usXLY": "usXLY.AM",
    "usXOP": "usXOP.AM",
}
# 港股指数:价格指数,没有公司行动。日线接口直接用行情码。
HK_INDEX = ("hkHSI", "hkHSTECH", "hkHSCEI", "hkHSF")
_US_CORE = ("usINX", "usNDX", "usDJI", "usIXIC", "usIWM", "usEFA", "usEEM", "usGLD", "hkHSI", "hkHSTECH", "sh000300")
_HK_CORE = ("hkHSI", "hkHSTECH", "hkHSCEI", "sh000300", "sh000905", "sz399006")
# 港股截面的扩展池:境内上市的港股 / 跨境 ETF(人民币计价,15:00 收盘)。
_HK_CN_ETF = (
    "sh513100", "sh513500", "sh513050", "sh513060", "sh513120", "sh513040", "sh513230", "sh513910", "sh513920",
    "sh513530", "sh513630", "sh513750", "sh513200", "sh513310", "sh513730", "sh513800", "sh513880", "sz159315",
    "sz159687", "sz159792", "sz159557", "sz159506", "sz159570", "sz159691", "sz159697", "sz159920", "sh513180",
    "sh513130", "sh513330", "sh518880",
)
POOLS = {
    "us_core": _US_CORE,
    "us_ext": tuple(dict.fromkeys(_US_CORE + tuple(sorted(US_ETF)) + ("hkHSCEI",))),
    "hk_core": _HK_CORE,
    "hk_ext": tuple(dict.fromkeys(_HK_CORE + ("hkHSF",) + _HK_CN_ETF)),
}

CANDIDATES = (
    contract.CandidateSpec("lab_ov_track_unit", "tracking", "lab_ov_track_unit_v1", "anchored", "", False, "",
                           contract.INDEPENDENCE_MARKET, ("market_close", "cfets_mid", "single_anchor")),
    contract.CandidateSpec("lab_ov_track_beta", "tracking", "lab_ov_track_beta_w120_l10_v1", "anchored", "", True, "",
                           contract.INDEPENDENCE_MARKET, ("market_close", "cfets_mid", "single_anchor", "rolling_beta")),
    contract.CandidateSpec("lab_ov_combo_core", "combination", "lab_ov_combo_core_w120_l30_v1", "anchored", "core", True,
                           "", contract.INDEPENDENCE_MARKET, ("market_close", "cfets_mid", "rolling_weights")),
    contract.CandidateSpec("lab_ov_combo_ext", "combination", "lab_ov_combo_ext_w120_l30_v1", "anchored", "ext", True,
                           "", contract.INDEPENDENCE_MARKET, ("market_close", "cfets_mid", "rolling_weights")),
)
CANDIDATE_BY_NAME = {spec.name: spec for spec in CANDIDATES}


def market_of(code) -> str:
    """因子所在市场:us / hk / cn;不认识的代码返回空串。"""
    if code in US_INDEX or code in US_ETF:
        return "us"
    if code in HK_INDEX:
        return "hk"
    return "cn" if factors.is_domestic_code(code) else ""


def kline_symbol(code) -> str:
    """日线接口用的代码;境内代码不走日线,返回空串。"""
    return US_INDEX.get(code) or US_ETF.get(code) or (code if code in HK_INDEX else "")


def lab_markets(lab: Lab) -> tuple[str, ...]:
    """这个截面可以用哪些市场的因子:港股截面时美股当场还没收盘,不能用。"""
    return ("us", "hk", "cn") if lab.name == "us" else ("hk", "cn")


def pool_codes(lab: Lab, spec) -> tuple[str, ...]:
    return POOLS[f"{lab.name}_{spec.pool}"] if spec.pool else ()


def pool_digest(lab: Lab, pool: str) -> str:
    return contract.digest(list(POOLS[f"{lab.name}_{pool}"]))[:16]


def source_fingerprint(lab: Lab, spec) -> str:
    base = f"{QUOTE_SOURCE}+{FX_SOURCE}:{lab.name}"
    if spec.pool:
        return f"{base}:pool:{spec.pool}:{pool_digest(lab, spec.pool)}"
    return f"{base}:single_anchor"


def contract_summary(lab: Lab) -> dict:
    """写进每个采样批次的合同身份。评价协议与境内实例是同一份。"""
    return {
        "contract_version": OV_CONTRACT_VERSION,
        "lab": lab.name,
        "record_schema": contract.RECORD_SCHEMA,
        "protocol": contract.load_protocol()["protocol"],
        "protocol_digest": contract.protocol_digest(),
        "time": {
            "hk_window": [HK_WINDOW_START_HHMM, HK_WINDOW_END_HHMM],
            "us_settle_minutes": US_SETTLE_MINUTES,
            "us_window_hours": US_WINDOW_HOURS,
            "us_nav_day_mode": nav_alignment.NAV_DAY_MODE_US_SAME,
        },
        "fx": {"source": FX_SOURCE, "second_source": "safe", "currencies": list(fx_mid.CURRENCIES), "compose": "multiply_once"},
        "corporate_actions": "raw_close_plus_listed_events",
        "candidates": {
            spec.name: {
                "family": spec.family,
                "formula_version": spec.formula_version,
                "source_fingerprint": source_fingerprint(lab, spec),
            }
            for spec in CANDIDATES
        },
    }


def contract_digest(lab: Lab) -> str:
    return contract.digest(contract_summary(lab))


def candidates_digest(lab: Lab) -> str:
    """候选定义的摘要(公式版本 + 来源指纹 + 汇率与公司行动口径)。参数快照记下它。"""
    summary = contract_summary(lab)
    return contract.digest({key: summary[key] for key in ("candidates", "fx", "corporate_actions", "time")})


def identity(lab: Lab, spec, fund_code: str, target_nav_date: str, *, anchor: str, session_family: str) -> dict:
    """一条预测的身份;轴与现有证据账本一一对应(同 ``contract.identity``)。"""
    normalized = evidence_ledger.candidate_contract(
        spec.name, formula_version=spec.formula_version, family=spec.family, variant=spec.name,
    )
    if not normalized:
        raise ValueError(f"候选身份不合法: {spec.name}")
    return {
        "fund_code": str(fund_code),
        "candidate": spec.name,
        "candidate_family": normalized["candidate_family"],
        "candidate_variant": normalized["candidate_variant"],
        "formula_version": spec.formula_version,
        "alignment_mode": evidence_ledger.alignment_mode_for(fund_code, session_family),
        "basket_fingerprint": "",
        "source_fingerprint": source_fingerprint(lab, spec),
        "target_nav_date": str(target_nav_date),
        "capture_phase": contract.CAPTURE_PHASE,
        "display_policy_version": "",
        "candidate_identity": f"anchor:{anchor}" if anchor else "",
        "session_family": session_family,
        "is_backfill": False,
    }


# ── 基金归属与准入 ───────────────────────────────────────────────────
def profile(code: str, name: str, entry) -> dict:
    """一只基金归哪个截面、用哪只锚。市场归属与隔夜身份都用现行判定,不另造分类。"""
    if not universe.mutual_ready(code, entry):
        return {"code": code, "name": name, "lab": "", "anchor": "", "session_family": "unknown"}
    strategy = entry.get("strategy") if isinstance(entry, dict) else None
    strategy = strategy if isinstance(strategy, dict) else {}
    # v1.15.3(11-10 审查 P2):截面归属与隔夜身份按权威产品名判,不跟某个账户改过的展示名走。
    name = product_names.identity_name(code, name)
    market = evidence_ledger.target_market_contract_for(code, strategy=strategy, fund_labels=(name,) if name else ())
    family = market["session_family"]
    raw_anchor = strategy.get("anchor")
    ident = overnight_identity.classify(name, raw_anchor, code)
    if family == "us":
        lab = "us"
    elif family == "hk":
        lab = "hk"
    elif family == "qdii":
        lab = "us" if ident == overnight_identity.OVERNIGHT else "hk"
    else:
        lab = ""
    usable = bool(lab) and isinstance(raw_anchor, str) and market_of(raw_anchor) in lab_markets(LABS[lab])
    return {
        "code": code,
        "name": name,
        "algo_id": str(strategy.get("algo_id") or ""),
        "lab": lab,
        "anchor": raw_anchor if usable else "",
        "anchor_source": str(strategy.get("anchor_source") or ""),
        "session_family": family,
        "session_family_source": market["session_family_source"],
        "bucket": market["bucket"],
        "overnight_identity": ident,
        "nav_day_mode": nav_alignment.us_nav_day_mode(code),
        "currency": "foreign" if not is_mutual(code) and any(token in name for token in universe._FOREIGN_TOKENS) else "CNY",
        **universe.registration(code, entry),
        **({"fx_hedged": strategy.get("fx_hedged")} if is_mutual(code) else {}),
    }


def applicable(prof: dict, lab: Lab) -> list:
    """这只基金在这个截面要记哪些候选:归属对得上、锚可用才记。"""
    if prof.get("lab") != lab.name or not prof.get("anchor"):
        return []
    return list(CANDIDATES)


def admission(prof: dict, nav_rows, target: date) -> tuple[dict, list[str]]:
    """最小准入事实 → ``(事实, 不合格原因)``。原因为空才算事实层面合格;其余只记诊断。"""
    rows = nav_rows if isinstance(nav_rows, dict) else {}
    recent = universe.trading_days_before(target, universe.DAILY_LOOKBACK_DAYS)
    seen = sum(1 for day in recent if day in rows)
    family = prof["session_family"]
    facts = {
        "session_family": family,
        "session_family_source": prof["session_family_source"],
        "overnight_identity": prof["overnight_identity"],
        "currency": prof["currency"],
        "nav_date_rule": evidence_ledger.alignment_mode_for(prof["code"], family),
        "anchor_market": market_of(prof["anchor"]),
        "daily_disclosure": "observed" if seen >= universe.DAILY_MIN_DAYS else "unknown",
        "daily_seen": seen,
        "build_up": "possible" if len(rows) < universe.BUILD_UP_MIN_HISTORY else "no",
        "history_rows": len(rows),
    }
    reasons = []
    if family == "qdii" and prof["lab"] == "hk":
        reasons.append("session_unverified")           # 名称判成海外、但没有美股隔夜证据:场次未知,只记诊断
    if prof["overnight_identity"] == overnight_identity.UNVERIFIED:
        reasons.append("overnight_identity_unverified")
    if is_mutual(prof["code"]):
        facts["mutual_registration"] = prof["mutual_registration"]
        facts["fx_hedged"] = prof.get("fx_hedged")
        if not isinstance(facts["fx_hedged"], bool):
            reasons.append("fx_hedge_unknown")
        gate = mutual_sessions.learning_gate(target.isoformat(), prof["lab"])
        if gate:
            reasons.append(gate)
    elif prof["lab"] == "us" and prof["nav_day_mode"] != nav_alignment.NAV_DAY_MODE_US_SAME:
        reasons.append("nav_day_mode_unsupported")
    if facts["currency"] != "CNY":
        reasons.append("currency_not_cny")
    if facts["daily_disclosure"] != "observed":
        reasons.append("daily_disclosure_unknown")
    if facts["build_up"] != "no":
        reasons.append("possible_build_up")
    return facts, reasons


def required_codes(lab: Lab, profiles: dict) -> list[str]:
    """本轮要取收盘事实的代码:这个截面的扩展池 + 各基金的锚。"""
    codes = set(POOLS[f"{lab.name}_ext"]) | set(POOLS[f"{lab.name}_core"])
    codes.update(prof["anchor"] for prof in profiles.values() if prof["anchor"])
    return sorted(code for code in codes if market_of(code) in lab_markets(lab))


# ── 目标净值日与场次 ─────────────────────────────────────────────────
def _iso(compact: str) -> str:
    return f"{compact[:4]}-{compact[4:6]}-{compact[6:]}"


def day_status(lab: Lab, target_iso: str) -> dict:
    """这个净值日能不能出预测 → ``{"sessions": [场次日], "reason": ""}``;不能时 ``reason`` 非空。

    只收「恰好一场」的净值日。有没有多场,用的就是线上现行的判定:美股 ``overseas_sessions.session_candidates``
    (同日映射),港股 ``overseas_sessions.hk_multi_session_gate``(现行港股学习闸,不换成精确场次审计)。
    闸放行之后,净值日与上一个 A 股交易日之间只隔周末,港股最多一场;当天港股是否开市读交易所休市表
    (``session_schedule``,该表本来就只供审计与影子使用)。零场、多场、日历判不清的净值日不出预测。
    """
    compact = target_iso.replace("-", "")
    if lab.name == "us":
        candidates = overseas_sessions.session_candidates(compact, nav_alignment.NAV_DAY_MODE_US_SAME)
        if candidates is None:
            return {"sessions": [], "reason": "session_calendar_unknown"}
        if any(c["status"] == overseas_sessions.CANDIDATE_UNCOVERED for c in candidates):
            return {"sessions": [], "reason": "session_calendar_unknown"}
        opened = [_iso(c["date"]) for c in candidates if c["status"] == overseas_sessions.CANDIDATE_OPEN]
    else:
        gate = overseas_sessions.hk_multi_session_gate(compact)
        if gate:
            return {"sessions": [], "reason": str(gate)}
        hk_open = session_schedule.is_hk_session_day(compact)
        if hk_open is None:
            return {"sessions": [], "reason": "session_calendar_unknown"}
        opened = [target_iso] if hk_open else []
    if not opened:
        return {"sessions": [], "reason": "no_session"}
    if len(opened) > 1:
        return {"sessions": opened, "reason": "multi_session_target"}
    return {"sessions": opened, "reason": ""}


def us_close(session_iso: str) -> datetime:
    """这一场美股的收盘时刻(美东):半日市读交易所公布表,其余 16:00。"""
    hhmm = session_schedule.session_close_hhmm("us", session_iso.replace("-", "")) or "1600"
    day = date.fromisoformat(session_iso)
    return datetime(day.year, day.month, day.day, int(hhmm[:2]), int(hhmm[2:]), tzinfo=_EASTERN)


def capture_target(lab: Lab, now: datetime) -> tuple[str, str, str]:
    """此刻该采哪个净值日 → ``(目标净值日, 场次日, 不采的原因)``;能采时原因为空。"""
    if lab.name == "hk":
        local = now.astimezone(_BEIJING)
        if not HK_WINDOW_START_HHMM <= local.strftime("%H%M") < HK_WINDOW_END_HHMM:
            return "", "", "outside_window"
        target = local.date().isoformat()
        session = target
        try:
            if not trading_calendar.is_trading_day(local.date()):
                return target, session, "not_trading_day"
        except NotImplementedError:
            return target, session, "session_calendar_unknown"
    else:
        eastern = now.astimezone(_EASTERN)
        session = eastern.date().isoformat()
        opened = session_schedule.is_us_session_day(session.replace("-", "")) if eastern.weekday() < 5 else False
        if opened is None:
            return "", session, "session_calendar_unknown"
        if not opened:
            return "", session, "no_session"
        close = us_close(session)
        if not close + timedelta(minutes=US_SETTLE_MINUTES) <= eastern < close + timedelta(hours=US_WINDOW_HOURS):
            return "", session, "outside_window"
        compact = nav_alignment.us_session_nav_date(session.replace("-", ""), nav_alignment.NAV_DAY_MODE_US_SAME)
        if not (isinstance(compact, str) and len(compact) == 8 and compact.isdigit()):
            return "", session, "session_calendar_unknown"
        target = _iso(compact)
    status = day_status(lab, target)
    if status["reason"]:
        return target, session, status["reason"]
    if status["sessions"] != [session]:
        return target, session, "session_mismatch"
    return target, session, ""


def gap_reason(lab: Lab, target_iso: str) -> str:
    """没有批次的净值日为什么没有:不是恰好一场 → 对应原因;否则就是没采到。"""
    return day_status(lab, target_iso)["reason"] or "no_capture_batch"


# ── 日线里的收盘事实与公司行动 ───────────────────────────────────────
_CASH_RE = re.compile(r"^每股分配([0-9]+(?:\.[0-9]+)?)美元$")
_SPLIT_RE = re.compile(r"^每(\d+)股拆分成(\d+)股$")
_MERGE_RE = re.compile(r"^每(\d+)股合并成(\d+)股$")


def parse_event(info) -> tuple[float, float, bool]:
    """一行日线附带的除权信息 → ``(每股现金, 股数变动倍数, 是否全部识别)``。

    空信息是「这一天没有公司行动」。有内容但不是认识的写法,就当没核清:这个因子当天不用。
    """
    if not info:
        return 0.0, 1.0, True
    if not isinstance(info, dict):
        return 0.0, 1.0, False
    cash, factor, known = 0.0, 1.0, True
    dividend = str(info.get("FHcontent") or "").strip()
    shares = str(info.get("hgcgContent") or "").strip()
    if dividend:
        match = _CASH_RE.match(dividend)
        if match:
            cash = float(match.group(1))
        else:
            known = False
    if shares:
        split, merge = _SPLIT_RE.match(shares), _MERGE_RE.match(shares)
        if split and int(split.group(1)) > 0:
            factor = int(split.group(2)) / int(split.group(1))
        elif merge and int(merge.group(1)) > 0:
            factor = int(merge.group(2)) / int(merge.group(1))
        else:
            known = False
    if not dividend and not shares:
        known = False                                   # 有除权记录却没有内容:同样当没核清
    return cash, factor, known and factor > 0


def parse_kline(payload, symbol: str) -> dict:
    """腾讯日线响应 → ``{"rows": [(日期, 收盘, 除权信息)], "qt": {...} | None}``。结构不对抛 ValueError。

    只认不复权的 ``day`` 序列;响应里是前复权序列(``qfqday``)就拒绝——分红与拆并由本模块按除权
    信息自己还原,不能再叠一遍供应商的复权。
    """
    data = payload.get("data") if isinstance(payload, dict) else None
    node = data.get(symbol) if isinstance(data, dict) else None
    if not isinstance(node, dict):
        raise ValueError(f"日线缺 {symbol}")
    if "qfqday" in node or "hfqday" in node:
        raise ValueError(f"日线 {symbol} 是复权序列")
    rows = []
    for row in node.get("day") or []:
        if not isinstance(row, list) or len(row) < 3:
            continue
        try:
            day = date.fromisoformat(str(row[0])).isoformat()
        except ValueError:
            continue
        close = models.finite(row[2])
        if close is None or close <= 0:
            continue
        # 空的就是这一天没有公司行动;有内容但不是认识的结构,原样留下,由 parse_event 判成没核清。
        info = (row[6] or None) if len(row) > 6 else None
        if rows and rows[-1][0] >= day:
            raise ValueError(f"日线 {symbol} 日期不递增")
        rows.append((day, close, info))
    if not rows:
        raise ValueError(f"日线 {symbol} 为空")
    quote = None
    live = node.get("qt")
    fields = live.get(symbol) if isinstance(live, dict) else None
    if isinstance(fields, list) and len(fields) > 30:
        stamp = re.sub(r"\D", "", str(fields[30] or ""))
        quote = {"price": models.finite(fields[3]), "prev_close": models.finite(fields[4]),
                 "date": stamp[:8] if len(stamp) >= 8 else "", "time": stamp[8:12] if len(stamp) >= 12 else ""}
    return {"rows": rows, "qt": quote}


def prev_session(market: str, day_iso: str) -> str:
    """这个市场在 ``day_iso`` 之前最近的一场(ISO 日期);日历判不清返回空串。

    收益的基期必须是上一场:日线里缺了一行,不能拿更早的一行顶上——那样算出来的是两场的累计。
    境内用 A 股交易日历,美股、港股读交易所休市表。
    """
    day = date.fromisoformat(day_iso)
    if market == "cn":
        try:
            return universe.trading_days_before(day, 1)[0]
        except (NotImplementedError, RuntimeError):
            return ""
    probe = session_schedule.is_us_session_day if market == "us" else session_schedule.is_hk_session_day
    for _ in range(PREV_SESSION_MAX_GAP_DAYS):
        day -= timedelta(days=1)
        opened = probe(day.strftime("%Y%m%d"))
        if opened is None:
            return ""
        if opened:
            return day.isoformat()
    return ""


def split_problem(prev_close: float, close: float, factor: float) -> str:
    """拆并那一行的口径核验:日线如果是不复权的,当天的价格应当跟着股数变动跳一下。能用返回空串。

    一拆二那天,不复权的收盘大约是上一场的一半,还原之后(收盘 × 2 ÷ 上一场收盘)才接近平;如果不还原
    反而更接近平,说明这条日线已经被复权过,再还原就重复了。倍数太接近 1 的分不清,当没核清。
    """
    if factor == 1.0:
        return ""
    if max(factor, 1.0 / factor) < SPLIT_CHECK_MIN_RATIO:
        return "split_unverifiable"
    restored, plain = abs(close * factor / prev_close - 1.0), abs(close / prev_close - 1.0)
    return "adjusted_series_suspected" if plain <= restored else ""


def _contradicts(recorded, day: str, close: float) -> bool:
    """这一行的收盘与采样时记下的(当时核对过现价的)收盘对不上。没记过的日子不算。"""
    seen = models.finite((recorded or {}).get(day))
    return seen is not None and seen > 0 and abs(close / seen - 1) > CLOSE_MATCH_TOL


def recorded_closes(batches) -> dict:
    """这些批次里核对过现价的外盘收盘 → ``{因子: {场次日: 收盘}}``。

    之后再取到的日线,同一场的收盘应当与它一致;供应商哪天把日线换成复权价,除权日之前的行会先对不上。
    """
    out = {}
    for body in batches:
        for code, fact in (body.get("quotes") or {}).items():
            if not isinstance(fact, dict) or fact.get("market") == "cn" or fact.get("problem"):
                continue
            close, session = models.finite(fact.get("close")), fact.get("session")
            if close is not None and close > 0 and isinstance(session, str) and session:
                out.setdefault(code, {})[session] = close
    return out


def _event_factors(rows) -> list:
    """每一行的股数变动倍数;除权信息认不得的那一行是 None(口径断在这里)。"""
    out = []
    for _day, _close, info in rows:
        _cash, factor, known = parse_event(info)
        out.append(factor if known else None)
    return out


def unusable_days(rows, market: str) -> set:
    """这条日线里「明确不能用」的日子:除权信息认不得、上一行不是这个市场的上一场、拆并倍数太接近 1 分不清。

    这三样只看日期和除权信息,不看价格:哪怕这条日线今晚整条都不能用(没核上是不复权序列、分红的口径没有着落),
    这些日子照样成立,训练历史里已有的值要拿掉。
    """
    out = set()
    for (prev_day, prev_close, _info), (day, close, info) in zip(rows, rows[1:]):
        _cash, factor, known = parse_event(info)
        if (not known or prev_session(market, day) != prev_day
                or split_problem(prev_close, close, factor) == "split_unverifiable"):
            out.add(day)
    return out


def unconfirmed_dividend_rows(rows, recorded) -> list[int]:
    """分红行里,之前没有任何一行能用采样时记下的收盘证实「没为这次分红复权过」的那些 → 行号。

    前复权会把除权日之前的每一行都调低。所以只要这次分红之前有一行与当时记下的(核对过现价的)收盘一致,
    而且这次分红足够大——那一行如果被调过,变化一定超出「一致」的容差与两头的舍入——就证明日线没有为它
    复权过。那一行会被调多少,看供应商怎么做:按比例做,每一行都按「每股现金 ÷ 分红前一场收盘」这个比例调低;
    按减法做,减掉每股现金(中间隔着拆并的,先折到那一行的股数口径)。两种都要超出容差才算证实,取小的那个。
    记下的收盘与现在这一行都是按分报的价,各有半分钱的舍入,可能一个往下、一个往上,所以要超出的是
    「容差 + 一分钱 ÷ 记下的收盘」。
    分红太小(落在容差以内)时,一致说明不了问题,不算证实。隔着认不得的除权信息的,口径断了,之前的旁证不能用。
    没有证实的(首次回填的历史、新加入的因子、之前连续漏采、分红很小),要另拿前复权对照序列来核
    (``reference_problem``)。
    """
    out, evidence, factors = [], [], _event_factors(rows)      # evidence:[(行号, 记下的收盘)]
    for index, (day, close, info) in enumerate(rows):
        if factors[index] is None:
            evidence = []
        elif index:
            cash, _factor, _known = parse_event(info)
            # 按比例复权时每一行调低的比例。分母取原价的上界、比例取小的:上一行如果已经被调过并按分报价,
            # 原价最多是它加上这次分红再加半分钱
            share = cash / (rows[index - 1][1] + cash + PRICE_ROUND_ERR)
            if cash > 0 and not any(
                min(share, cash * _between(factors, at, index) / seen) > CLOSE_MATCH_TOL + 2 * PRICE_ROUND_ERR / seen
                for at, seen in evidence
            ):
                out.append(index)
        seen = models.finite((recorded or {}).get(day))
        if factors[index] is not None and seen is not None and seen > 0 and abs(close / seen - 1) <= CLOSE_MATCH_TOL:
            evidence.append((index, seen))
    return out


def _between(factors, start: int, end: int) -> float:
    """``start`` 之后、``end`` 之前各行的股数变动倍数连乘:``end`` 那天的一股,相当于 ``start`` 那天的几分之一股的倒数。"""
    product = 1.0
    for factor in factors[start + 1:end]:
        product *= factor
    return product


def reference_closes(payload, symbol: str) -> dict:
    """同一供应商的前复权日线 → ``{日期: 前复权收盘}``(只作对照,不用来算收益)。结构不对抛 ValueError。"""
    data = payload.get("data") if isinstance(payload, dict) else None
    node = data.get(symbol) if isinstance(data, dict) else None
    rows = node.get("qfqday") if isinstance(node, dict) else None
    if not isinstance(rows, list) or not rows:
        raise ValueError(f"没有 {symbol} 的前复权序列")
    out = {}
    for row in rows:
        if not isinstance(row, list) or len(row) < 3:
            continue
        try:
            day = date.fromisoformat(str(row[0])).isoformat()
        except ValueError:
            continue
        close = models.finite(row[2])
        if close is not None and close > 0:
            out[day] = close
    return out


def reference_problem(rows, indexes, reference, trailing=()) -> str:
    """没有采样旁证的分红行,用前复权对照序列核口径。能用返回空串。

    对照价里,分红之前那一行比分红当天那一行多扣了「这一次分红」;两行共同的部分是「之后各次分红」的调整。
    把后者从上一行的对照价里还原掉,剩下的就是「上一行的不复权价减去这次分红」,拿日线上一行的价去减,
    得到「对照序列认为这次分了多少」(每股,分红之前那一行的股数口径)。日线是不复权的,它就是这次的每股现金;
    日线已经为这次分红复权过,它接近零。

    之后各次分红的调整怎么还原,取决于供应商是按比例做的还是按减法做的。实测是按比例,但这里不靠这个假设:
    两种算法各还原一遍。用到的四个价(前后两行的日线价与对照价)都是按分报的价,真值在它上下半分钱之内
    ——日线如果是复权之后再按分报出来的,也是这样:四个价都按这个区间取最不利的一端,得到反推值的一个
    保守范围(之后的分红越多、分红当天涨跌越大、价格越低,范围越宽):

    - 范围的下端仍有实际每股现金的四分之一以上 → 没复权过,能用;
    - 范围的上端仍然不到四分之一 → 这条日线已经为这次分红复权过(``adjusted_series_suspected``);
    - 其余(两种算法下结论不一、卡在舍入的缝里)、对照序列没取到、缺这两行里的哪一行、每股现金不到半分钱、
      价格小到半分钱的舍入就能让它变成零、或者当天之后有认不得的除权信息(对照价折不回当时的股数口径)
      → 没法核(``dividend_basis_unverified``)。

    几个分红行逐个都看完:有一个明确核出已复权,结论就是已复权,不让排在前面的「没法核」盖住。
    ``trailing`` 是 ``rows`` 之后、因为价格没核上而没用的那几行:价格不用,其中的拆并要用来折算对照价。
    """
    factors, verdict = _event_factors(rows) + _event_factors(trailing), ""
    for index in indexes:
        prev_day, prev_close, _info = rows[index - 1]
        day, close, info = rows[index]
        cash, factor, _known = parse_event(info)
        ref_prev, ref_day = (models.finite((reference or {}).get(key)) for key in (prev_day, day))
        later = factors[index + 1:]
        if (ref_prev is None or ref_day is None or min(ref_prev, ref_day, prev_close, close) <= PRICE_ROUND_ERR
                or cash < REFERENCE_MIN_CASH or any(item is None for item in later)):
            verdict = "dividend_basis_unverified"
            continue
        scale = 1.0
        for item in later:
            scale *= item                           # 对照价按最新的股数计:乘回当天之后的拆并,就是当天的股数口径
        # 四个价都是报价,真值各在上下半分钱之内(日线价如果是复权后再按分报出来的,也一样)。
        # 「上一行的不复权价减去这次分红」随上一行对照价、当天日线价增,随当天对照价减:上界取
        # (上一行对照 + 半分钱, 当天对照 − 半分钱, 当天日线 + 半分钱),下界反过来;两种算法都如此。
        # 上一行日线价再各让半分钱:下端用它减半分钱,上端用它加半分钱。
        bounds = []
        for prev_ref, day_ref, day_close in (
                (ref_prev + PRICE_ROUND_ERR, ref_day - PRICE_ROUND_ERR, close + PRICE_ROUND_ERR),
                (ref_prev - PRICE_ROUND_ERR, ref_day + PRICE_ROUND_ERR, close - PRICE_ROUND_ERR)):
            by_ratio = prev_ref * factor * day_close / day_ref                      # 之后的分红按比例做
            by_amount = factor * (scale * (prev_ref - day_ref) + day_close)         # 之后的分红按减法做
            bounds.append((by_ratio, by_amount))
        low = prev_close - PRICE_ROUND_ERR - max(bounds[0])
        high = prev_close + PRICE_ROUND_ERR - min(bounds[1])
        if high < REFERENCE_GAP_MIN_SHARE * cash:
            return "adjusted_series_suspected"
        if low < REFERENCE_GAP_MIN_SHARE * cash:
            verdict = "dividend_basis_unverified"
    return verdict


def basis_check(rows, recorded, reference, trailing=()) -> tuple[int, str]:
    """读整段历史时,公司行动的口径核到哪里 → ``(到第几行为止不能写新值, 整条的结论)``。

    前复权会改写除权日之前的**每一行**(连普通交易日相邻两行的比值都会变),所以一次除权的口径没有着落,
    它之前的日子就都不能写新值。按**完整的**公司行动序列看(``trailing`` 是 ``rows`` 之后、因为价格没核上
    而没用的那几行:价格不用,公司行动照样算):

    - 有现金分红的行:之前有采样旁证证实(``unconfirmed_dividend_rows``),或者对照序列核得上
      (``reference_problem``),才算有着落。落在 ``trailing`` 里的,那一行的价格不可信,对照核不了,只能靠旁证。
    - 除权信息认不得的行:里面可能有分红,核不了,一律算没着落。
    - 有一次分红明确核出已复权:整条的结论是 ``adjusted_series_suspected``,整条不写新值。

    没着落的行里最靠后的那一个决定「到第几行为止」;都有着落时是 0。结论为空、或是
    ``dividend_basis_unverified``(有没着落的)、或是 ``adjusted_series_suspected``。
    """
    timeline, last = list(rows) + list(trailing), len(rows) - 1
    hold, verdict = 0, ""
    for index, factor in enumerate(_event_factors(timeline)):
        if factor is None and index:
            hold, verdict = max(hold, min(index, last)), "dividend_basis_unverified"
    for index in unconfirmed_dividend_rows(timeline, recorded):
        if index > last:
            hold, verdict = last, "dividend_basis_unverified"
            continue
        problem = reference_problem(rows, [index], reference, trailing)
        if problem == "adjusted_series_suspected":
            return last, problem
        if problem:
            hold, verdict = max(hold, index), problem
    return hold, verdict


def needs_reference(rows, recorded, session_iso: str = "") -> bool:
    """要不要取前复权对照序列:有分红行没有采样旁证。给了 ``session_iso`` 只看那一场(采样);不给看整段(读历史)。"""
    pending = unconfirmed_dividend_rows(rows, recorded)
    if not session_iso:
        return bool(pending)
    return any(rows[index][0] == session_iso for index in pending)


def leg_session(lab: Lab, market: str, target_iso: str, session_iso: str) -> tuple[str, str]:
    """一个因子在这个净值日取哪一场 → ``(场次日, 不能用的原因)``。采样与回填共用这一处。

    美股因子取计入这个净值日的那一场;港股与境内因子取净值日当天。美股截面里的港股因子另核一遍:
    目标日港股不是恰好一场(休市、长假后累计、日历判不清),这个因子当天不用。
    """
    if market == "us":
        return session_iso, ""
    if market == "hk" and lab.name != "hk":
        reason = day_status(LABS["hk"], target_iso)["reason"]
        if reason:
            return target_iso, f"hk_{reason}"
    return target_iso, ""


def fact_stub(code: str, session_iso: str) -> dict:
    """外盘因子收盘事实的开头几项。

    ``kind`` 记这条腿会不会有公司行动(``etf`` 会,价格指数 ``index`` 不会),``symbol`` 是取日线用的代码。
    每晚核迟到的公司行动时,要核哪些腿、去哪里取,都按冻结下来的这两项,不看那时的因子清单。
    """
    return {"market": market_of(code), "symbol": kline_symbol(code), "kind": "etf" if code in US_ETF else "index",
            "session": session_iso}


def needs_action_check(code: str, fact) -> bool:
    """这条腿要不要核迟到的公司行动:按批次里冻结的事实判,不看现在的因子清单。

    清单之后改了(某只 ETF 被移出),已经冻结的预测照样要核;取不到就是没法核对,不能让它从要核的范围里消失。
    没有 ``kind`` 的记录按现在的清单判。
    """
    if isinstance(fact, dict) and fact.get("kind"):
        return fact["kind"] == "etf"
    return code in US_ETF


def session_fact(code: str, parsed: dict, session_iso: str, close_hhmm: str, recorded=None, reference=None) -> dict:
    """一个外盘因子在某一场的收盘事实(记进批次,带 ``problem``)。

    收益 = (当场收盘 × 股数变动倍数 + 每股现金) / 上一场收盘 − 1。需要:日线最后一行就是这一场、
    上一行正是这个市场的上一场、除权信息全部认得、拆并那一行的口径核得上、实时行情的时间已过收盘
    且现价与日线收盘一致、与之前采样记下的收盘对得上(``recorded``:``{场次日: 收盘}``)。

    上一场的收盘与记下的对不上,这一场的收益基期不可信(``recorded_close_changed``)。

    这一场有分红时,还原之前先要确认这条日线没有为这次分红复权过(结果记在 ``basis`` 里):
    取到的行里之前有一场与记下的收盘一致(``recorded``)——前复权会改写除权日之前的全部收盘,有一行没变就说明
    没复权过;没有这样的旁证,就拿前复权对照序列来核(``reference``:``{日期: 前复权收盘}``,见
    ``reference_problem``)。两样都没有着落,这个因子当天不用。
    """
    fact = fact_stub(code, session_iso)
    rows = parsed.get("rows") or []
    index = next((i for i, row in enumerate(rows) if row[0] == session_iso), None)
    if index is None or index != len(rows) - 1:
        return {**fact, "problem": "session_row_missing" if index is None else "session_row_not_last"}
    if index == 0:
        return {**fact, "problem": "no_prev_row"}
    day, close, info = rows[index]
    prev_day, prev_close, _prev_info = rows[index - 1]
    cash, factor, known = parse_event(info)
    fact.update(close=close, prev_date=prev_day, prev_close=prev_close, cash=cash, split=factor, event=info)
    live = parsed.get("qt")
    if isinstance(live, dict):
        fact.update(qt_date=live["date"], qt_time=live["time"], qt_price=live["price"])
    if not known:
        return {**fact, "problem": "unknown_corporate_action"}
    if not isinstance(live, dict) or live["date"] != session_iso.replace("-", "") or not live["time"]:
        return {**fact, "problem": "stale_quote"}
    if live["time"] < close_hhmm:
        return {**fact, "problem": "before_close"}
    if live["price"] is None or abs(live["price"] / close - 1) > CLOSE_MATCH_TOL:
        return {**fact, "problem": "close_mismatch"}
    expected = prev_session(fact["market"], session_iso)
    if not expected:
        return {**fact, "problem": "prev_session_unknown"}
    if prev_day != expected:
        return {**fact, "problem": "prev_row_not_prev_session"}
    split = split_problem(prev_close, close, factor)
    if split:
        return {**fact, "problem": split}
    restated = {row_day for row_day, row_close, _row_info in rows[:index] if _contradicts(recorded, row_day, row_close)}
    if prev_day in restated:
        return {**fact, "problem": "recorded_close_changed"}
    if cash > 0:
        if index in unconfirmed_dividend_rows(rows, recorded):
            basis = reference_problem(rows, [index], reference)
            if basis:
                return {**fact, "problem": basis}
            fact["basis"] = "reference"
        else:
            fact["basis"] = "recorded"
    if local_rate(fact) is None:
        return {**fact, "problem": "no_rate"}
    return {**fact, "problem": ""}


def local_rate(fact: dict):
    """外盘因子的本币收益(%),含分红与拆并的还原;四位小数。"""
    close, prev = models.finite(fact.get("close")), models.finite(fact.get("prev_close"))
    cash, factor = models.finite(fact.get("cash")), models.finite(fact.get("split"))
    if close is None or prev is None or cash is None or factor is None or close <= 0 or prev <= 0 or factor <= 0 or cash < 0:
        return None
    return round(((close * factor + cash) / prev - 1.0) * 100.0, contract.RATE_DIGITS)


def history_rows(parsed: dict) -> tuple[list, str]:
    """读整段历史之前,先核这条日线是不是不复权序列 → ``(核过、能用的行, 不能用的原因)``;能用时原因为空。

    - 最后一行的收盘等于实时行情的现价:整段都能用。
    - 最后一行对不上,但上一行等于实时行情给的昨收:最后一行没核上(多半是还在交易的一场,每晚任务
      运行时美股在盘中),**这一行不用**,只用它之前的行。
    - 两处都对不上(供应商把字段换成后复权价时就是这样),或者实时行情不是最后一行那一天:整条不用。

    前复权的序列最新一行不变,上面看不出来,所以另核每个拆并行(``split_problem``):有一行看起来已经
    复权过,整条不用。分红行单看分不出来(差的只是一次分红的收益率,小于日常波动),那部分由
    ``history_rates`` 拿采样时记下的收盘去对。
    """
    rows, live = parsed.get("rows") or [], parsed.get("qt")
    if not rows or not isinstance(live, dict):
        return [], "no_live_quote"
    day, close, _info = rows[-1]
    if live.get("date") != day.replace("-", ""):
        return [], "stale_quote"
    price = models.finite(live.get("price"))
    if price is None or abs(price / close - 1) > CLOSE_MATCH_TOL:
        prev_live = models.finite(live.get("prev_close"))
        if len(rows) < 2 or prev_live is None or abs(prev_live / rows[-2][1] - 1) > CLOSE_MATCH_TOL:
            return [], "close_mismatch"
        rows = rows[:-1]
    for (_prev_day, prev_close, _prev_info), (_day, row_close, info) in zip(rows, rows[1:]):
        _cash, factor, known = parse_event(info)
        if known and split_problem(prev_close, row_close, factor) == "adjusted_series_suspected":
            return [], "adjusted_series_suspected"
    return rows, ""


def raw_series_problem(parsed: dict) -> str:
    """``history_rows`` 的原因部分:这条日线整条不能用时非空。"""
    return history_rows(parsed)[1]


def history_rates(rows, market: str, recorded=None, reference=None, trailing=()) -> dict:
    """一条日线历史 → ``{场次日: 本币收益(%) | None}``(回填与每晚重算历史用),公式与采样相同。

    None 是「这一行在,但明确不能用」:除权信息认不得、拆并那一行的口径核不上、上一行不是这个市场的
    上一场(中间缺了行,算出来会是多场累计)。调用方据此把训练历史里已有的值拿掉。这一条先判。

    下面两种日子不出现在结果里(分不清,已有的值不动):
    - 与采样时记下的收盘(``recorded``:``{场次日: 当时核对过现价的收盘}``)对不上的行,用到它的两天;
    - 公司行动的口径没有着落(见 ``basis_check``:分红没有旁证、对照也没核上;除权信息认不得;没用的末行
      ``trailing`` 里有分红):**到最后一个这样的行为止,全都不出数**,只算它之后的。
      调用方在这之前先用 ``basis_check`` 判整条日线——对照显示已经复权过的整条不写新值。
    """
    out = {}
    restated = {day for day, close, _info in rows if _contradicts(recorded, day, close)}
    hold, _verdict = basis_check(rows, recorded, reference, trailing)
    definite = unusable_days(rows, market)
    for index, ((prev_day, prev_close, _info), (day, close, info)) in enumerate(zip(rows, rows[1:]), start=1):
        cash, factor, _known = parse_event(info)
        if day in definite or split_problem(prev_close, close, factor):
            out[day] = None                 # 明确不能用:先判这一条,对账的结果不能把它盖住
            continue
        if index <= hold or prev_day in restated or day in restated:
            continue                        # 分不清:不出数,已有的值不动
        out[day] = local_rate({"close": close, "prev_close": prev_close, "cash": cash, "split": factor})
    return out


def currency_of(market: str) -> str:
    return {"us": "USD", "hk": "HKD"}.get(market, "")


def to_cny(local, fx_change):
    """本币收益折人民币:(1 + 本币收益) × (1 + 汇率变动) − 1。汇率腿只乘这一次。"""
    a, b = models.finite(local), models.finite(fx_change)
    if a is None or b is None:
        return None
    return round(((1.0 + a / 100.0) * (1.0 + b / 100.0) - 1.0) * 100.0, contract.RATE_DIGITS)


def leg_rates(quotes: dict, fx_leg, *, hedged=False) -> dict:
    """批次里的收盘事实 + 汇率腿 → ``{因子: 目标净值日上的人民币口径涨跌(%)}``;不可用的不出现。"""
    out = {}
    for code, fact in quotes.items():
        if not isinstance(fact, dict) or fact.get("problem"):
            continue
        market = fact.get("market")
        if market == "cn":
            rate = capture.quote_rate(fact)
        else:
            rate = (local_rate(fact) if hedged else
                    to_cny(local_rate(fact), fx_mid.change_pct(fx_leg, currency_of(market))))
        if rate is not None:
            out[code] = rate
    return out


# ── 预测与批次 ───────────────────────────────────────────────────────
def _params_problem(spec, anchor: str, params, target_iso: str) -> str:
    """这份参数能不能用于这个目标净值日;能用返回空串。

    训练截止是逐只基金核的:参数的训练窗口最后一天必须早于目标净值日。同一个截面里各基金披露的快慢不同,
    不能拿整份快照里最新的那个净值日替所有基金判。
    """
    if params is None:
        return "no_params"
    if params.get("formula_version") != spec.formula_version:
        return "params_version_mismatch"
    if params.get("anchor") != anchor:
        return "params_anchor_mismatch"
    last = params.get("last")
    if not isinstance(last, str) or not last or last >= target_iso:
        return "params_cutoff_not_before_target"
    return ""


def _predict(spec, rates: dict, anchor: str, params, target_iso: str):
    """单个候选 → ``(涨跌幅 | None, 跳过原因, 用到的腿)``。"""
    if spec.family == "tracking":
        beta = 1.0
        if spec.needs_params:
            problem = _params_problem(spec, anchor, params, target_iso)
            if problem:
                return None, problem, []
            beta = params.get("beta")
        rate = models.predict_tracking(beta, rates.get(anchor))
        return rate, "" if rate is not None else "anchor_unavailable", [anchor]
    problem = _params_problem(spec, anchor, params, target_iso)
    if problem:
        return None, problem, []
    weights = params.get("weights")
    rate, missing = models.predict_weighted(weights, rates, leg_weight=contract.COMBO_LEG_WEIGHT)
    if missing:
        return None, "missing_leg:" + ",".join(missing), []
    if rate is None:
        return None, "bad_params", []
    legs = sorted(code for code, weight in weights.items() if weight >= contract.COMBO_LEG_WEIGHT)
    return rate, "", legs


def predict_fund(*, anchor: str, candidates, rates: dict, snap: dict, fund_params, target_iso: str):
    """一只基金当轮的全部预测 → ``(锚的人民币口径涨跌, preds, skipped, legs)``。采样与按记录重算共用。"""
    params = fund_params if isinstance(fund_params, dict) else {}
    preds, skipped, legs = {}, {}, {}
    for name in candidates:
        spec = CANDIDATE_BY_NAME[name]
        if spec.needs_params and not snap["usable"]:
            skipped[name] = snap["reason"]
            continue
        rate, why, used = _predict(spec, rates, anchor, params.get(name), target_iso)
        if rate is None:
            skipped[name] = why
        else:
            preds[name] = rate
            legs[name] = used
    return rates.get(anchor), preds, skipped, legs


def _matching_params(params, facts):
    """防止同一份额的对冲约定变动后沿用旧参数。"""
    if "fx_hedged" not in facts or not isinstance(params, dict):
        return params
    return {name: row for name, row in params.items()
            if isinstance(row, dict) and row.get("fx_hedged") is facts["fx_hedged"]}


def recompute(batch: dict, fund: dict, snapshot_funds) -> dict:
    """按记录重算一只基金的预测:批次里的收盘事实与汇率腿 + 所用代次的参数。"""
    facts = fund.get("facts") or {}
    rates = leg_rates(batch["quotes"], batch["fx"], hedged=facts.get("fx_hedged") is True)
    candidates = [spec.name for spec in CANDIDATES if spec.name in fund["preds"] or spec.name in fund["skipped"]]
    funds = snapshot_funds if isinstance(snapshot_funds, dict) else {}
    anchor_rate, preds, skipped, legs = predict_fund(
        anchor=fund["anchor"], candidates=candidates, rates=rates, snap=batch["params"],
        fund_params=_matching_params(funds.get(fund["code"]), facts), target_iso=batch["target_date"],
    )
    return {"anchor_rate": anchor_rate, "preds": preds, "skipped": skipped, "legs": legs}


def outcome_known(code: str, target_iso: str, known_official: dict, nav_history: dict) -> bool:
    """采样时这只基金目标净值日的结果是不是已经见过。见过的只记诊断,之后也不会再变回合格。

    两处任一处有就算:估值缓存里已有这一天的官方净值(``known_official``,调用方另把记录层里
    观察到过的净值日并进来);本实例自己的净值历史(每晚观察、回填、新基金补历史写进来的)
    已经到了这一天或更晚。
    """
    if target_iso in known_official.get(code, ()):
        return True
    rows = nav_history.get(code)
    return isinstance(rows, dict) and any(day >= target_iso for day in rows)


def valid_count(quotes: dict, codes) -> int:
    return sum(1 for code in codes if isinstance(quotes.get(code), dict) and not quotes[code].get("problem"))


def build_batch(*, lab: Lab, target: date, session: str, now: datetime, profiles: dict, nav_history: dict,
                quotes: dict, fx_leg: dict, snapshot, snapshot_note: str, registered_snapshots: dict,
                known_official: dict, fetch_meta: dict) -> list:
    """组装一次海外采样要追加的全部记录:``[("batch", …), ("fund_prediction", …), …]``。

    ``quotes`` 的每一项已经带 ``market`` 与 ``problem``(外盘是 ``session_fact`` 的结果,境内是实时行情);
    ``profiles`` 只含在这个截面有适用候选的基金。
    """
    target_iso = target.isoformat()
    snap = capture.snapshot_status(snapshot, snapshot_note, target, now, registered_snapshots,
                                   candidates_digest=candidates_digest(lab), check_cutoff=False)
    snap_funds = snapshot["funds"] if snap["usable"] else {}
    rates = leg_rates(quotes, fx_leg)
    local_rates = leg_rates(quotes, fx_leg, hedged=True)
    fund_rows, eligible = [], 0
    for code in sorted(profiles):
        prof = profiles[code]
        facts, reasons = admission(prof, nav_history.get(code), target)
        if outcome_known(code, target_iso, known_official, nav_history):
            reasons.append("official_already_known")
        anchor = prof["anchor"]
        anchor_rate, preds, skipped, legs = predict_fund(
            anchor=anchor, candidates=[spec.name for spec in applicable(prof, lab)],
            rates=local_rates if facts.get("fx_hedged") is True else rates, snap=snap,
            fund_params=_matching_params(snap_funds.get(code), facts), target_iso=target_iso,
        )
        status = "eligible" if not reasons else "diagnostic"
        eligible += status == "eligible" and bool(preds)
        fund_rows.append(("fund_prediction", {
            "schema": contract.RECORD_SCHEMA,
            "code": code,
            "date": target_iso,
            "anchor": anchor,
            "anchor_input": "close",
            "anchor_rate": anchor_rate,
            "status": status,
            "reasons": reasons,
            "facts": facts,
            "generation": snap["generation"] if snap["usable"] else 0,
            "preds": preds,
            "skipped": skipped,
            "legs": legs,
        }))
    batch = ("batch", {
        "schema": contract.RECORD_SCHEMA,
        "lab": lab.name,
        "target_date": target_iso,
        "session": f"{lab.name}:{session}",
        "sessions": [session],
        "capture_phase": contract.CAPTURE_PHASE,
        "captured_at": format_ts(now),
        "contract": contract_summary(lab),
        "contract_digest": contract_digest(lab),
        "quote_source": QUOTE_SOURCE,
        "single_source": True,
        "fx": fx_leg,
        "fetch": fetch_meta,
        "quotes": {code: quotes[code] for code in sorted(quotes)},
        "params": snap,
        "funds": len(fund_rows),
        "eligible_funds": eligible,
    })
    return [batch, *fund_rows]


# ── 每晚:因子历史、迟到的公司行动、训练 ───────────────────────────────
def ingest_factor_history(recent_batches: dict, history: dict, evicted=None) -> dict:
    """把最近批次里**境内因子**在目标净值日上的涨跌并进因子历史(已有的日期不覆盖)。

    外盘因子不从批次进训练历史:采样时记下的除权信息可能迟到或之后有变,那一场的收益要以每晚重新取的
    日线为准(``backfill_factor_history``,最近一段每晚重算、覆盖已有的值)。批次里冻结的收盘事实
    只用于当时的预测和按记录重算,不改。
    """
    updated = {code: dict(rows) for code, rows in history.items()}
    for day, body in recent_batches.items():
        quotes = body["quotes"]
        for code, rate in leg_rates(quotes, body.get("fx")).items():
            # 上一个交易日没有合格收盘的境内因子(多半是停牌后复牌),当天的涨跌是几天的累计:不并入,留给日线去补
            if quotes[code].get("market") == "cn" and not nightly.spans_more_than_a_day(
                    recent_batches, day, code, evicted):
                updated.setdefault(code, {}).setdefault(day, rate)      # 已经标成不能用(值为空)的日子也不覆盖
    return updated


def late_events(batch: dict, parsed_by_code: dict) -> tuple[dict, set]:
    """采样之后公司行动有没有变 → ``({因子: 现在的除权信息}, 没法核对的因子)``。

    ``parsed_by_code`` 是每晚重新取的日线(``parse_kline`` 的结果;没取到的传 None)。批次里记下的那一场,
    如果现在的除权信息与当时记下的不同,当时算出的收益就不可信;重新取的日线里已经找不到那一场
    (配对拖得太久、滚出了取数范围),或者根本没取到,就是没法核对。
    """
    changed, unverified = {}, set()
    for code, parsed in parsed_by_code.items():
        fact = batch["quotes"].get(code)
        if not isinstance(fact, dict) or fact.get("market") == "cn":
            continue
        row = next((r for r in parsed["rows"] if r[0] == fact.get("session")), None) if isinstance(parsed, dict) else None
        if row is None:
            unverified.add(code)
        elif (row[2] or None) != (fact.get("event") or None):
            changed[code] = row[2]
    return changed, unverified


def exclusions_for(prediction_body: dict, changed, unverified=()) -> dict:
    """一条预测里哪些候选用到了公司行动有变、或没法核对的因子 → ``{候选: 原因}``。有变的优先于没法核对的。"""
    out = {}
    for name, legs in (prediction_body.get("legs") or {}).items():
        hit = sorted(set(legs) & set(changed))
        if hit:
            out[name] = "late_corporate_action:" + ",".join(hit)
            continue
        unknown = sorted(set(legs) & set(unverified))
        if unknown:
            out[name] = "corporate_action_unverified:" + ",".join(unknown)
    return out


def factor_inputs(prof: dict, factors_by_code: dict) -> dict:
    """训练与离线重放共用。对冲份额的外盘因子只取本币，境内因子始终取人民币。"""
    if prof.get("fx_hedged") is not True:
        return factors_by_code
    return {key.removeprefix("local:"): values for key, values in factors_by_code.items()
            if key.startswith("local:") or market_of(key) == "cn"}


def train(lab: Lab, profiles: dict, nav_history: dict, factor_history: dict, previous) -> dict:
    """重学这个截面全部基金的参数 → 参数快照的正文。规则与境内实例相同(``training``)。"""
    prev_funds = previous["funds"] if isinstance(previous, dict) else {}
    prev_rejected = previous.get("rejected") if isinstance(previous, dict) else None
    prev_rejected = prev_rejected if isinstance(prev_rejected, dict) else {}
    funds, rejected, cutoff = {}, {}, ""
    for code in sorted(profiles):
        prof = profiles[code]
        nav = universe.training_nav(prof, nav_history.get(code) or {})
        series = factor_inputs(prof, factor_history)
        if nav:
            cutoff = max(cutoff, max(nav))
        prior = training.tracking_prior(prof["name"])
        anchor = prof["anchor"]
        out = {}
        for spec in applicable(prof, lab):
            if not spec.needs_params:
                continue
            if spec.family == "tracking":
                params = training.fit_tracking(nav, series.get(anchor), prior=prior)
                if params is not None:
                    params["anchor"] = anchor
            else:
                before = (prev_funds.get(code) or {}).get(spec.name) or (prev_rejected.get(code) or {}).get(spec.name) or {}
                same = (before.get("formula_version") == spec.formula_version and before.get("anchor") == anchor
                        and before.get("fx_hedged") is prof.get("fx_hedged"))
                params = training.fit_combination(
                    nav, series, pool_codes(lab, spec), anchor=anchor, prior=prior,
                    previous=before if same else None,
                )
            if params is not None and "fx_hedged" in prof:
                params["fx_hedged"] = prof["fx_hedged"]
            if params is not None and "rejected" in params:
                params["formula_version"] = spec.formula_version
                rejected.setdefault(code, {})[spec.name] = params
            elif params is not None:
                params["formula_version"] = spec.formula_version
                out[spec.name] = params
        if out:
            funds[code] = out
    return {
        "train_cutoff": cutoff,
        "funds": funds,
        "rejected": rejected,
        "inputs": {
            "nav_history_digest": contract.digest(nav_history),
            "factor_history_digest": contract.digest(factor_history),
            "profiles": len(profiles),
            "trained_funds": len(funds),
        },
    }


def backfill_factor_history(lab: Lab, local_by_code: dict, cn_by_code: dict, mid: dict, days,
                            *, include_local=False) -> dict:
    """回填与每晚重算:各因子的日线历史 + 中间价历史 → ``{因子: {净值日: 人民币口径涨跌 | None}}``。

    只填「恰好一场」的净值日(``day_status``),口径与采样完全一致:每个外盘因子取哪一场、当天能不能用,
    走的是采样用的同一个判定(``leg_session``);取那一场的本币收益,按「净值日中间价 / 上一个净值日
    中间价」折人民币;境内因子直接取当日涨跌。
    值是 None 表示「这一天明确不能用」(外盘因子:``history_rates`` 判的,或者这个因子当天按规则不用;
    境内因子:日线里上一行不是上一个交易日),调用方把已有的值拿掉;日线里没有这一场、或者中间价缺的,
    结果里不出现,已有的值不动。
    ``local_by_code``:外盘因子 → ``history_rates`` 的结果;``cn_by_code``:境内因子 → ``{日期: 涨跌 | None}``;
    ``mid``:``fx_mid.parse_cfets`` 的结果;``days``:要回填的净值日(升序、都是 A 股交易日)。
    """
    out = {}
    ordered = sorted(days)
    for prev_day, day in zip(ordered, ordered[1:]):
        status = day_status(lab, day)
        if status["reason"]:
            continue
        session = status["sessions"][0]
        leg = fx_mid.leg(mid, None, prev_day, day)
        for code, rows in local_by_code.items():
            market = market_of(code)
            leg_day, why = leg_session(lab, market, day, session)
            if include_local and (why or leg_day in rows):
                out.setdefault("local:" + code, {})[day] = None if why else models.finite(rows[leg_day])
            if why or (leg_day in rows and rows[leg_day] is None):
                out.setdefault(code, {})[day] = None
                continue
            rate = to_cny(rows.get(leg_day), fx_mid.change_pct(leg, currency_of(market)))
            if rate is not None:
                out.setdefault(code, {})[day] = rate
        for code, rows in cn_by_code.items():
            rate = models.finite(rows.get(day))
            if rate is not None:
                out.setdefault(code, {})[day] = round(rate, contract.RATE_DIGITS)
            elif day in rows:
                out.setdefault(code, {})[day] = None        # 日线里有这一天,但上一行不是上一个交易日:拿掉
    return out
