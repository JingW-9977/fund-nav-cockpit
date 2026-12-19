'v1.8.16 净值适用日模式:per-fund 显式配置 + 「美股 session → 净值日」单一映射 choke point。'
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone

from core.mutual_identity import is_mutual
from core.valuation import regions, session_schedule

# 美股 session(美东日历日 s)计入哪天的官净:
#   us_next_day:官净 next_china_workday(s) ← session s(v0.5.67「账面日 +1」兼容模式);
#   us_same_day:官净 s(s 非 A 股交易日则顺延)← session s(2026-07-06 对表实证的口径)。
#   mutual_same_day:香港互认份额。口径同 us_same_day,但净值日只落在「沪深与香港都开市」的
#     日子(regions.is_mutual_dealing_day);香港放假、内地开市那天的场次顺延累进下一个净值日。
NAV_DAY_MODE_US_NEXT = "us_next_day"
NAV_DAY_MODE_US_SAME = "us_same_day"
NAV_DAY_MODE_MUTUAL_SAME = "mutual_same_day"
NAV_DAY_MODES = frozenset({NAV_DAY_MODE_US_NEXT, NAV_DAY_MODE_US_SAME, NAV_DAY_MODE_MUTUAL_SAME})
NAV_DAY_MODE_CONTRACT_VERSION = "us_nav_day_mode_contract_v1"

# mode 与生效时间放在同一配置真源。preflight 从这里自动取最新 watermark，并把整表稳定
# fingerprint 写入首迁 attestation；改 mode 时若遗漏 changed_at，契约测试与 review 会直接命中。
_DEFAULT_US_NAV_DAY_CONFIG = {
    # 2026-09-28 全量审查：旧全局 +1 假设除已逐只配置者外仍让 hk 真外盘主估值错一天。
    # 默认改为已被方向可辨对表支持的同日口径；代理锚影子没有错位实证，不据此清理；
    # 真有 next-day 证据的基金仍可在逐基金表中显式覆盖。
    "mode": NAV_DAY_MODE_US_SAME,
    "changed_at": "2026-09-28T00:00:00Z",
}

# per-fund 显式配置表。只放**对表实证过**的基金；未入表走上方默认同日配置。
# 改表流程:scripts/nav_day_mode_probe.py 出证据 → 人工核对 → 同时改 mode/changed_at → review。
_FUND_US_NAV_DAY_CONFIG = {


    "018966": {
        "single_us_market": True,  # 纳指 100 联接，同日净值已对表。
        "mode": NAV_DAY_MODE_US_SAME, "changed_at": "2026-09-06T00:00:00Z",
    },
    # 2026-07-06 kline 对表(平移+1 MAE 全面碾压基准,见模块 docstring);判定器 45 日窗复核
    # (nav_day_mode_probe,same vs next):016452 0.48/1.77、160213 0.51/1.80、539001 0.46/1.84、
    # 050025 0.083/1.03。
    "016452": {  # 南方纳斯达克100发起(QDII)
        "single_us_market": True,
        "mode": NAV_DAY_MODE_US_SAME, "changed_at": "2026-07-06T00:00:00Z",
    },
    "160213": {  # 国泰纳斯达克100指数
        "single_us_market": True,
        "mode": NAV_DAY_MODE_US_SAME, "changed_at": "2026-07-06T00:00:00Z",
    },
    "539001": {  # 建信纳斯达克100(QDII)A
        "single_us_market": True,
        "mode": NAV_DAY_MODE_US_SAME, "changed_at": "2026-07-06T00:00:00Z",
    },
    "050025": {  # 博时标普500ETF联接A
        "single_us_market": True,
        "mode": NAV_DAY_MODE_US_SAME, "changed_at": "2026-07-06T00:00:00Z",
    },
    # 多腿(M3 白名单)2026-07-06 判定器篮子对表(US 腿两种映射整篮 MAE,same vs next):
    "014002": {  # US 腿 ≈47%:2.39 vs 3.99(0.60,压线过阈,读数期留意)
        "mode": NAV_DAY_MODE_US_SAME, "changed_at": "2026-07-06T00:00:00Z",
    },
    "017730": {  # US 腿 ≈32%:1.64 vs 2.86(0.57)
        "mode": NAV_DAY_MODE_US_SAME, "changed_at": "2026-07-06T00:00:00Z",
    },
    "270023": {  # US 腿 ≈37%:1.36 vs 2.30(0.59)
        "mode": NAV_DAY_MODE_US_SAME, "changed_at": "2026-07-06T00:00:00Z",
    },


    "018229": {  # 易方达全球优质企业混合(QDII)A
        "mode": NAV_DAY_MODE_US_SAME, "changed_at": "2026-07-22T15:02:00Z",
    },
}


def _canonical_mode_change(value) -> str:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise RuntimeError("US NAV-day mode changed_at 非法") from exc
    if parsed.tzinfo is None:
        raise RuntimeError("US NAV-day mode changed_at 缺时区")
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z",
    )


def _us_nav_day_mode_contract_payload() -> dict:
    def canonical_entry(raw) -> dict:
        if not isinstance(raw, dict) or raw.get("mode") not in NAV_DAY_MODES:
            raise RuntimeError("US NAV-day mode 配置非法")
        return {
            "mode": raw["mode"],
            "changed_at": _canonical_mode_change(raw.get("changed_at")),
        }

    return {
        "version": NAV_DAY_MODE_CONTRACT_VERSION,
        "default": canonical_entry(_DEFAULT_US_NAV_DAY_CONFIG),
        "funds": {
            str(code): canonical_entry(config)
            for code, config in sorted(_FUND_US_NAV_DAY_CONFIG.items())
        },
    }


def us_nav_day_mode(fund_code) -> str:
    """某基金的美股净值适用日模式；未显式配置返回默认 us_same_day。

    香港互认份额没有逐只配置时走 mutual_same_day：它们此前没有任何估值状态，
    不涉及存量迁移，所以不进逐基金表和契约指纹。
    """
    if fund_code not in _FUND_US_NAV_DAY_CONFIG and is_mutual(fund_code):
        return NAV_DAY_MODE_MUTUAL_SAME
    config = _FUND_US_NAV_DAY_CONFIG.get(fund_code, _DEFAULT_US_NAV_DAY_CONFIG)
    if not isinstance(config, dict) or config.get("mode") not in NAV_DAY_MODES:
        raise RuntimeError("US NAV-day mode 配置非法")
    return config["mode"]


def single_us_market_mode(fund_code) -> str | None:
    """收益日历只对明确跟踪单一美股市场的产品承接休市。多市场的美股腿仅供估值。"""
    config = _FUND_US_NAV_DAY_CONFIG.get(fund_code)
    if isinstance(config, dict) and config.get("single_us_market") is True:
        return us_nav_day_mode(fund_code)
    return None


def has_explicit_us_nav_day_config(fund_code) -> bool:
    """该基金是否有**显式**(经对表实证、人工核过才进表)的美股净值适用日配置。

    B 批 §4.3:这是仓库里独立于展示名称的「官净反映美股隔夜 session」结构证据 —— 代理锚 /
    篮子基金(017730 / 270023 / 014002)改掉名称关键字后,隔夜身份仍据此成立。只读查询,
    不含默认模式(未配置一律 False)。
    """
    return isinstance(fund_code, str) and fund_code in _FUND_US_NAV_DAY_CONFIG


def latest_us_nav_day_mode_change_at() -> str:
    """返回默认/逐基金配置中的最新生效时间，供 v1 migration watermark 使用。"""
    payload = _us_nav_day_mode_contract_payload()
    changes = [
        payload["default"]["changed_at"],
        *(entry["changed_at"] for entry in payload["funds"].values()),
    ]
    return max(changes)


def us_nav_day_mode_contract_fingerprint() -> str:
    """稳定绑定 mode 与 changed_at；用于 preflight attestation 防配置漂移。"""
    encoded = json.dumps(
        _us_nav_day_mode_contract_payload(),
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return f"{NAV_DAY_MODE_CONTRACT_VERSION}:{hashlib.sha256(encoded).hexdigest()}"


def now_us_eastern() -> datetime:
    """当前美东 aware datetime。payload 级只取一次,传给下面两个 helper 保证同快照。

    v1.13.0 阶段 A(Review P2):由 `core.timeutil.now_bjt()` 换算而来 —— 同一瞬间,且处于 `clock_override`
    上下文时随注入时钟一起钉死,估值投影与持仓投影不会各用一只钟判美股场次。"""
    from zoneinfo import ZoneInfo

    from core.timeutil import now_bjt

    return now_bjt().astimezone(ZoneInfo("America/New_York"))


def _us_regular_close_hhmm(day) -> str:
    """该美东日历日的常规收盘时刻(HHMM)。半日盘走交易所公布表,未覆盖日期保守回 1600。"""
    return session_schedule.session_close_hhmm("us", day.strftime("%Y%m%d")) or "1600"


def last_closed_us_session(now_et=None) -> str:
    '最近一场**已收盘**的美股常规 session 的美东日历日(YYYYMMDD)。'
    if now_et is None:
        now_et = now_us_eastern()
    d = now_et.date()
    if d.weekday() < 5 and now_et.strftime("%H%M") >= _us_regular_close_hhmm(d):
        return d.strftime("%Y%m%d")
    d -= timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d.strftime("%Y%m%d")


def us_session_in_progress(now_et=None):
    """**在途**(尚未收盘)的美股常规 session 的美东日历日(YYYYMMDD);不在途返回 None。

    v1.10.14 估值列在途展示用(方案 A′):北京 21:30(夏令时;冬令时 22:30)起美股开盘,
    这一场要到次日凌晨才收,`last_closed_us_session` 按设计不会选中它 —— 本 helper 把它
    单独标出来。与估值列、北京零点后的当日预览以及隔夜快照的写入判断共用收盘时钟。

    判定 = 工作日 ∧ 09:30 <= 美东时刻 < 当日收盘(收盘时刻同样走 session_schedule,半日盘
    13:00 即算收盘)。与 last_closed_us_session 严格互斥:同一只钟下,要么某日在途、要么
    该日已收盘。

    同样**不判美股假日**(纯钟点无法分辨假日与交易日):假日当天本 helper 仍会返回该日历日,
    由消费方的「该净值日必须有 pending 槽 + 行级休市标为空 + 真外盘 us 锚」三重闸兜底,
    宁缺勿错。now_et 可注入(测试用)。
    """
    if now_et is None:
        now_et = now_us_eastern()
    d = now_et.date()
    if d.weekday() >= 5:
        return None
    hhmm = now_et.strftime("%H%M")
    if "0930" <= hhmm < _us_regular_close_hhmm(d):
        return d.strftime("%Y%m%d")
    return None


def us_session_nav_date(session_date: str, mode: str) -> str:
    """美股 session(美东日历日 YYYYMMDD)→ 该 session 计入的官净日期(A 股交易日)。

    us_same_day:session 日本身是 A 股交易日则就是当天,否则顺延下一 A 股交易日
    (中国连假期间的多场 session 全部累进节后首个交易日,与官净复利口径一致)。
    us_next_day:严格下一 A 股交易日(v0.5.67 现状语义,逐位兼容)。
    未知 mode 按 us_next_day 处理(热路径保守默认,绝不抛异常);非法日期原样返回
    (与 regions.next_china_workday_yyyymmdd 的守门语义一致,交上层处理)。
    """
    if mode == NAV_DAY_MODE_MUTUAL_SAME:
        return regions.same_or_next_mutual_dealing_day_yyyymmdd(session_date)
    if mode == NAV_DAY_MODE_US_SAME:
        return regions.same_or_next_china_workday_yyyymmdd(session_date)
    return regions.next_china_workday_yyyymmdd(session_date)
