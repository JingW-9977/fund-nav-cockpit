"""区域 / 海外判定(v1.0 重构 M1.4,从 core/engine/monitor.py 迁出,行为零变化)。

candidates.py / ensemble.py / engine 共享:把基金/指数归到 A/HK/US/QDII、判定海外暴露、
下一个中国工作日。纯函数,不依赖持仓、不做 IO。
"""
from __future__ import annotations

from datetime import datetime, timedelta

from core import trading_calendar
from core.tags import is_index_fund_name
from core.valuation import session_schedule
from core.valuation.constants import _ANCHOR_CURRENCY

# 海外名称关键字(detect_overseas / classify_region 共用)。
# v1.9.6 P3(外部 review):补 日经/东证指数/越南/印度/韩国 —— 纯「日经」名(不含「日本」)
# 此前落 A 桶(v1.7.x 已知缺口)。五词均为白天市场(亚洲时段),只进本表、不进
# _OVERNIGHT_NAME_KEYS(隔夜 echo 判定不变);也不进 _HK_KEYS/_US_KEYS 子集,归 QDII。
# codex R3-#5:裸「东证」撞境内券商资管品牌(实跑「东证融汇成长优选混合A」被判 QDII+日股锚),
# 收紧为「东证指数」(TOPIX 基金名惯例「XX东证指数ETF」;monitor 锚关键词表同批收紧)。
_OVERSEAS_NAME_KEYS = ("QDII", "纳", "标普", "日本", "港", "恒生", "东南亚", "亚太", "法国", "欧洲", "德国", "原油", "石油", "全球", "日经", "东证指数", "越南", "印度", "韩国")
# 区域细分:HK/US 必须是 _OVERSEAS_NAME_KEYS 的严格子集,剩余海外归 QDII,否则 A。
# 改 _OVERSEAS_NAME_KEYS 时同步检查这两个子集,避免覆盖漂移。
_HK_KEYS = ("港", "恒生", "香港", "H股")
_US_KEYS = ("纳", "标普", "道琼", "S&P", "美国", "美股")


def is_domestic_sp_dividend_product(name, anchor=None):
    """华宝标普中国A股红利机会是境内产品；传锚时只认已核目标 ETF。"""
    if not isinstance(name, str) or "华宝标普中国A股红利机会" not in name:
        return False
    return anchor is None or anchor == "sh562060"


_DOMESTIC_OIL_LINKS = {
    "019828": ("鹏华国证石油天然气ETF联接C", "sz159697"),
    "020105": ("易方达石油化工ETF联接C", "sh516570"),
}


def is_domestic_oil_link_product(name, anchor=None, code=None):
    """两只已核境内油气联接；代码、完整产品名和目标锚必须同真。"""
    return (isinstance(name, str) and isinstance(code, str)
            and _DOMESTIC_OIL_LINKS.get(code) == (name, anchor))


def _is_domestic_oil_link_name(name):
    """仅供无 code/anchor 的名称分组使用同一已核产品表。"""
    return isinstance(name, str) and any(
        name == product_name for product_name, _ in _DOMESTIC_OIL_LINKS.values()
    )


# v1.6.61:「隔夜市场」名称关键字 —— 标的市场在 CN 夜间交易(美股/欧洲/全球/原油),其当日
# NAV 反映隔夜外盘 session,白天只有凌晨盘前 stale 估值。与「白天市场」(A 股本土 + 港股 /
# 日本 / 亚太等亚洲市场,CN 白天交易、当天出净值)区分:daily_pnl echo 判定据此 —— 隔夜市场
# 滞后即 echo / 走下一待确认日估值;白天市场像 A 股一样,有今日实时盘中估值就显示今日。
# 正向白名单(而非「海外 - 亚洲」),避免 A 股名(无下列关键字)被误判:A 股 → False。
# ★ v1.6.61(codex P2):删裸 `油气` —— A 股「中证油气产业」名含 `油气` 但 classify_region
#   判它为 A,留着会让它被误判隔夜 → 藏今日实时估值(正回归本版要修的行为)。海外油气基金
#   名是 `原油`/`石油`(已收录)或带 `标普`/`全球`(已覆盖),裸 `油气` 既多余又有害。
_OVERNIGHT_NAME_KEYS = (
    "纳", "标普", "道琼", "S&P", "美国", "美股", "纳斯达克",
    "全球", "欧洲", "德国", "法国", "原油", "石油",
)


def overseas_qt_codes():
    """每次访问重新计算,避免类定义时冻结后 INDICES_GLOBAL/ETF 运行时 reload 不生效。

    必须从 IDX_TO_QT 取 qt_code,不能直接用 INDICES_GLOBAL.values():INDICES_GLOBAL 用
    dotted 形式(`us.IXIC`,k-line API 必需),IDX_TO_QT 用 no-dot 形式(`usIXIC`,实时
    prices API 必需);calc_fit_rate 比对的 idx_code 来自 IDX_TO_QT,返 dotted 会让
    NASDAQ/NASDAQ100/SP500/DJI 漏判 overseas。eSZ50/eDIV 实为 A 股指数
    (上证50/红利)排除。
    """
    # Keep region/name classification importable by offline read-only tools without importing
    # core.config (which intentionally loads .env and prepares the runtime data directory).
    # This function is the sole consumer of these runtime maps and already promises to resolve
    # them afresh on every call, so a local import preserves its monkeypatch/reload semantics.
    from core.config import IDX_TO_QT, INDICES_ETF, INDICES_GLOBAL

    overseas_keys = {**INDICES_GLOBAL, **INDICES_ETF}
    return {IDX_TO_QT.get(k, v) for k, v in overseas_keys.items()
            if k not in ("eSZ50", "eDIV")}


def is_real_us_anchor(anchor) -> bool:
    """真外盘 us 锚(usIXIC/usNDX/usINX/usDJI):只有它的报价日是美东 session 日,能产生真实场次。

    CN 上市 ETF 代理锚(sh513100 等)的报价日是 A 股交易日,不是美股场次 —— 不得复制成
    美股场次复利(方案 §7),这类基金保持既有单槽选择规则。
    B 批起真源在本模块(regions 不 import overseas_sessions,后者经 nav_alignment 依赖本模块);
    `overseas_sessions.is_real_us_anchor` 保留为同名委托。
    """
    return isinstance(anchor, str) and anchor.startswith("us") and anchor in _ANCHOR_CURRENCY


def is_real_hk_anchor(anchor) -> bool:
    """真外盘 hk 锚(hkHSI/hkHSTECH/hkHSCEI/hkHSF):报价日是港股交易日,A 股连休期间照常出场次。

    CN 上市港股 ETF 代理锚(sh513180 等)只在 A 股交易日报价,节后首日涨幅自然含休市期间的
    港股累计,不属于本判据。港股是白天市场,`overnight_identity` 仍判 DAYTIME;本判据只供
    港股多场学习闸与展示提示使用。
    """
    return isinstance(anchor, str) and anchor.startswith("hk") and anchor in _ANCHOR_CURRENCY


def is_overnight_target(name, anchor=None, code=None) -> bool:
    """「隔夜收益目标」判据(B 批,方案 §4.1):结构证据优先,名称白名单兜底。

    - 真外盘 us 锚 → True:美股隔夜身份由锚证实,不因展示名称删掉「纳/标普」关键字而失效;
    - 否则回落 `is_overnight_market(name)`:欧洲/全球/原油等只有名称证据的品种、以及
      CN-ETF 代理锚基金(sh513100 等)继续靠名称白名单;
    - hk* 真外盘锚不判隔夜(港股是白天市场);亚洲名称(日经/港)也不进白名单,语义不变。
    与「能记录真实美股场次」(`is_real_us_anchor` / `overseas_sessions.entry_is_session_aware`)
    是两个判据,不合并成一个布尔值:代理锚可以是隔夜目标,但没有真实场次 / 复利 / 在途资格。
    本函数是两档纯判据；缺 code 时不套油气三元例外，005125沿用既有名称/锚判据。场次记录入口已透传 code。
    多场学习闸与 daily_pnl 展示层走 `core/valuation/overnight_identity.classify(name, anchor, code)`
    三档(§4.3:再加显式美股净值适用日配置与「不可证实」态)。
    """
    return (is_real_us_anchor(anchor)
            or (not (is_domestic_sp_dividend_product(name, anchor)
                     or is_domestic_oil_link_product(name, anchor, code))
                and is_overnight_market(name)))


def is_overnight_market(name):
    'v1.6.61:基金标的市场是否在 CN 夜间交易(美股/欧洲/全球/原油)。'
    return bool(name) and any(k in name for k in _OVERNIGHT_NAME_KEYS)


def classify_region(name):
    """返回 A / HK / US / QDII。仅按基金名称判断(与 detect_overseas 同口径但更细)。"""
    # 纯名称分组没有 code/anchor；两只完整已核产品名才可收回 A 桶。
    if not name or is_domestic_sp_dividend_product(name) or _is_domestic_oil_link_name(name):
        return "A"
    if any(k in name for k in _HK_KEYS):
        return "HK"
    if any(k in name for k in _US_KEYS):
        return "US"
    if any(k in name for k in _OVERSEAS_NAME_KEYS):
        return "QDII"
    return "A"


# v1.12.17 #13:跨境(QDII)属性 = US 或 QDII 区域。US 只是纳指 / 标普等美股基金的市场归属(收盘
# 时刻、净值适用日仍按美股),产品同样是 QDII;港股桶含港股通境内基金,不算跨境属性。
QDII_REGIONS = ("US", "QDII")


def is_qdii_region(region) -> bool:
    return region in QDII_REGIONS


# 香港互认份额(region=MRF)不是 QDII,但同样投资境外、白天只能拿一个外盘指数近似估值;
# 主动管理的互认份额和主动 QDII 一样,指数与基金经理的持仓之间有成段偏差。
MUTUAL_REGION = "MRF"


def is_active_qdii(region, name) -> bool:
    """主动管理型跨境基金:跨境属性(含香港互认份额)且名称不是指数 / ETF / 联接等被动产品
    (`core.tags` 同一判据)。

    「QDII Alpha 风险」只对它判定;指数基金估值偏差大时由模型可信度提示,不标主动管理风险。"""
    return (is_qdii_region(region) or region == MUTUAL_REGION) and not is_index_fund_name(name)


def index_approximation_risk(region, name, source, anchor=None):
    """主动跨境风险只针对指数估法，不把互认的均值与固收候选说成跟踪指数。"""
    if region == MUTUAL_REGION:
        from core.valuation import champion_model
        from core.valuation.mutual_sessions import MEAN
        if anchor == MEAN or source in ("均值", "官方", champion_model.LABEL_BY_FAMILY["fixed_income"]):
            return False
    return is_active_qdii(region, name)


MARKET_GROUPS = ("A股", "海外")


def classify_market_group(name):
    '市场分组视图:把基金归到「A股 | 海外」两个系统级桶。'
    return "A股" if classify_region(name) == "A" else "海外"


def is_fof_like(name):
    """FOF 类基金判定(v1.9.13 #2):名称含「FOF」(基金命名规范恒带该字样)。

    这类基金披露滞后、底层资产不可见,估值只能拿代理指数近似 —— band 用 robust 统计
    (抗单日尾部误差)、当日幅度超近窗官方区间时降置信,均以本判定为门。
    """
    return "FOF" in (name or "").upper()


def detect_overseas(item, strat, is_overseas_keys=None):
    """判定一只基金是否海外:anchor 优先、名称兜底(v1.9.3 #6),BOND 恒 False。

    us*/hk* 真外盘锚(∈ _ANCHOR_CURRENCY)是精确信号 → 直接判海外;其余(含 CN-listed ETF
    代理锚 sh513*/sz159*)回落名称关键字 _OVERSEAS_NAME_KEYS。基金名称可编辑且关键词覆盖
    不全(「易方达美国500」「工银H股指数」无 _OVERSEAS_NAME_KEYS 词),旧纯名称口径漏判时
    QDII pending key 净值日偏移(fit_effective_pair 要求
    is_overseas 与 is_overseas_anchor 同真)、隔夜 carry 全走错分支;休市归零 v1.6.21 已改
    anchor 精确门,本次把其余链路统一到同一信号。

    v1.6.18:AI 校准已删,不再按 style 海外指数权重判定;is_overseas_keys 入参沿
    estimate_one/_estimate_fund 链路与既有测试保留(默认 None),当前不再消费。
    """
    if strat.get("algo_id") == "BOND":
        return False
    if strat.get("anchor") in _ANCHOR_CURRENCY:
        return True
    if (is_domestic_sp_dividend_product(item["name"], strat.get("anchor"))
            or is_domestic_oil_link_product(
                item["name"], strat.get("anchor"), item.get("code"),
            )):
        return False
    return any(k in item["name"] for k in _OVERSEAS_NAME_KEYS)


def same_or_next_china_workday_yyyymmdd(date_str):
    """date_str (yyyymmdd) 本身是 A 股交易日则原样返回,否则下一个 A 股交易日。

    v1.8.16 净值适用日 us_same_day 模式的日历原语(nav_alignment.us_session_nav_date 消费):
    美东 session 日历日 = A 股交易日时官净就落当天,连假(周末/国庆)才顺延。降级语义与
    next_china_workday_yyyymmdd 逐位一致:中国交易日历(上游 + 覆盖层)未覆盖该年份 → 只认周末;
    非法输入原样返回。
    """
    try:
        d = datetime.strptime(date_str, "%Y%m%d").date()
    except (TypeError, ValueError):
        return date_str  # 异常输入回退原值,守门交给上层
    try:
        if trading_calendar.is_trading_day(d):
            return date_str
    except NotImplementedError:
        if d.weekday() < 5:  # 降级:日历未覆盖该年份,只跳周末
            return date_str
    return next_china_workday_yyyymmdd(date_str)


def is_mutual_dealing_day(day):
    """香港互认基金在内地的交易日：沪深交易日，且香港当天照常营业。

    这类基金只在两地都开市的日子对内地投资者公布净值（实测：内地开市、香港放假的
    复活节、佛诞、七一、重阳、圣诞等日子没有净值）。返回 True / False；任一日历没有
    覆盖该年份时返回 None，调用方不得当作交易日或非交易日使用。
    """
    try:
        if not trading_calendar.is_trading_day(day):
            return False
    except NotImplementedError:
        return None
    return session_schedule.is_hk_session_day(day.strftime("%Y%m%d"))


def same_or_next_mutual_dealing_day_yyyymmdd(date_str):
    """date_str (yyyymmdd) 本身是互认交易日则原样返回，否则顺延到下一个互认交易日。

    降级语义与 same_or_next_china_workday_yyyymmdd 一致：香港休市表没有覆盖的年份只按
    沪深日历，中国日历也没覆盖时只跳周末；非法输入原样返回。热路径绝不抛异常。
    """
    try:
        day = datetime.strptime(date_str, "%Y%m%d").date()
    except (TypeError, ValueError):
        return date_str
    for _ in range(60):
        dealing = is_mutual_dealing_day(day)
        if dealing is None:
            # 香港表未覆盖：退回沪深日历（same_or_next 自带周末降级）。
            return same_or_next_china_workday_yyyymmdd(day.strftime("%Y%m%d"))
        if dealing:
            break
        day += timedelta(days=1)
    return day.strftime("%Y%m%d")


def next_china_workday_yyyymmdd(date_str):
    """date_str (yyyymmdd) → 下一个 A 股交易日 (yyyymmdd)。

    QDII pending key 修偏移 / holding_basket 账面日 / daily_pnl next_confirm 共用 ——
    外盘 idx p_date 反映"美股 T 收盘",基金公司发对应 NAV 的账面日期是中国交易日 T+1。
    v1.8.11 起感知法定节假日(core.trading_calendar 交易所口径,含交易所独有休市日):国庆/春节
    连休时 pending key 不再落在假日 → 该槽配得上官净,QDII 样本不再静默丢失(旧版纯 weekday
    启发式,连休后孤儿槽只能靠容量上限兜底剔除)。中国交易日历(上游 chinese_calendar + 覆盖层)
    不覆盖目标年份时降级 weekend-only(与 calendar_service fallback 同语义);热路径绝不抛异常。
    """
    try:
        d = datetime.strptime(date_str, "%Y%m%d").date()
    except (TypeError, ValueError):
        return date_str  # 异常输入回退原值,守门交给上层
    nxt = d + timedelta(days=1)
    # 60 天上限纯防御(法定连休最长 ~8 天):数据异常也保证热路径有界退出。
    for _ in range(60):
        try:
            if trading_calendar.is_trading_day(nxt):
                break
        except NotImplementedError:
            if nxt.weekday() < 5:  # 降级:日历未覆盖该年份,只跳周末
                break
        nxt += timedelta(days=1)
    return nxt.strftime("%Y%m%d")
