"""正式分类:画像各维度 + 固定的 10 步判定(v1.15.2,统一估值系统分支三;方案第 4 节,合同第 6 节)。

纯函数,不读文件、不联网。输入是一只基金的「事实」(正式基金类型、申赎状态、季报股债占比、是否每日披露、
市场归属、有没有对口行情……),输出各维度的取值和判定结果。事实从哪来、怎么存,在
``scripts/valuation_profile.py`` 与 ``core/valuation/profile_store.py``。

**判定结果**

=================  ==============================================================
``none``           不估(清盘中、已终止)
``pending``        待核。待核期间沿用现行算法,冠军管理不给它晋升任何候选
``constant``       净值恒定型(只限摊余成本法的货币基金)
``tracking``       跟踪型
``combination``    组合型
``fixed_income``   固收型
=================  ==============================================================

**怎么判**:按方案 4.2 的顺序逐条判,命中即停;同一步里对上不止一种结果的进「待核」,不靠程序遍历顺序决定。
每个维度都允许「未知」,名称只作辅助(正式类型说它是指数型,名称里的「增强」「联接」才用来细分)。
判定只看事实,不看历史误差。
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date, timedelta

from core.mutual_identity import is_mutual

UNKNOWN = "unknown"
DECISION_NONE = "none"
DECISION_PENDING = "pending"
DECISION_CONSTANT = "constant"
DECISION_TRACKING = "tracking"
DECISION_COMBINATION = "combination"
DECISION_FIXED_INCOME = "fixed_income"
DECISIONS = (DECISION_NONE, DECISION_PENDING, DECISION_CONSTANT, DECISION_TRACKING, DECISION_COMBINATION,
             DECISION_FIXED_INCOME)
# 冠军管理里能晋升记账台候选的三类;判定结果就是允许晋升的候选类别。
CANDIDATE_FAMILIES = (DECISION_TRACKING, DECISION_COMBINATION, DECISION_FIXED_INCOME)
RULES_VERSION = "profile_rules_v2"

# 「以股票为主」「以债券为主」的界线(方案 4.2 留给分支三冻结):用最近一期季报的资产配置占净值比。
STOCK_MAJOR_MIN_PCT = 50.0          # 股票占比 ≥ 50% → 以股票为主
BOND_MAJOR_MIN_PCT = 50.0           # 债券占比 ≥ 50% 且股票占比 < 40% → 以债券为主(债券占比可因杠杆超过 100%)
BOND_MAJOR_STOCK_MAX_PCT = 40.0
ALLOCATION_MAX_AGE_DAYS = 200       # 季报最多用到披露后两个季度多一点;更旧的当作没有
# 建仓期的保守判定:募集结束不满这么多天。建仓期不单独换算法,只做标记。
BUILD_UP_DAYS = 90
# 净值多久没更新就不能当作「正常」:看最新净值日距今的自然日数。
STALE_NAV_DAYS = 30

STYLE_PASSIVE = "passive"           # 被动跟踪(含联接、被动的基金中基金)
STYLE_ENHANCED = "enhanced"         # 指数增强
STYLE_ACTIVE = "active"             # 主动
STYLE_HEDGE = "hedge"               # 量化对冲 / 绝对收益
ASSET_STOCK, ASSET_BOND, ASSET_MIXED, ASSET_MONEY = "stock", "bond", "mixed", "money"
ASSET_COMMODITY, ASSET_FOF, ASSET_REAL_ESTATE = "commodity", "fof", "real_estate"
MAJOR_STOCK, MAJOR_BOND = "stock_major", "bond_major"
STATUS_NORMAL, STATUS_CLOSING = "normal", "closing"
VALUATION_MARKET, VALUATION_AMORTIZED = "market", "amortized"
DISCLOSURE_DAILY, DISCLOSURE_NOT_DAILY = "daily", "not_daily"
# 披露时滞(方案 4.1 只识别这三档):净值日当天、隔一个交易日、隔两个交易日公布。只是记录——它决定什么时候
# 能拿到净值,不改变估值的目标净值日,也不参与判定。
LAG_LABELS = {0: "same_day", 1: "t1", 2: "t2"}
CURRENCY_CNY = "CNY"
# 外币份额:正式简称**末尾**的份额币种字样(「…美元现汇」「…美元A」「…(港币)」)→ 计价币种。只看末尾:
# 名称中间的「美元债」「港币货币」说的是投资标的,不是份额的计价币种。
_CURRENCY_CODES = {"美元": "USD", "港币": "HKD", "港元": "HKD", "欧元": "EUR", "英镑": "GBP",
                   "日元": "JPY", "澳元": "AUD"}
_CURRENCY_SUFFIX = re.compile(r"(美元|港币|港元|欧元|英镑|日元|澳元)(现汇|现钞|份额)?[A-Za-z]?[)）]?$")
_FX_HEDGE_TOKENS = ("汇率对冲", "人民币对冲", "美元对冲", "对冲汇率")

_CLOSING_TOKENS = ("清盘", "终止", "清算")
_PASSIVE_NAME_TOKENS = ("联接", "ETF", "指数", "LOF")
_COMMODITY_NAME_TOKENS = ("黄金", "白银", "商品", "原油", "有色金属期货", "豆粕", "能源化工")


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def _day(value):
    text = _text(value)[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def share_currency(short_name: str) -> str:
    """份额的计价币种:正式简称里带外币字样(如「美元现汇」「美元现钞」)的是外币份额,其余是人民币份额;
    没有简称返回 ``unknown``。"""
    if not short_name:
        return UNKNOWN
    found = _CURRENCY_SUFFIX.search(short_name.strip())
    return _CURRENCY_CODES[found.group(1)] if found else CURRENCY_CNY


def fx_hedged(short_name: str, full_name: str, region: str) -> bool:
    """是不是汇率对冲份额:只对海外市场的基金判,看正式简称 / 全称里的「汇率对冲」「人民币对冲」等字样。

    「量化对冲」「绝对收益」是投资方式,不是汇率对冲,不在这里判。
    """
    if region in ("", "cn", UNKNOWN):
        return False
    return any(token in text for token in _FX_HEDGE_TOKENS for text in (short_name, full_name))


def share_key(facts) -> str:
    """同一组合的各份额共用的钥匙:基金管理人编号 + 法定全称(各份额同属一只基金,全称相同)。

    来自正式产品资料,不靠名称去尾缀;两项缺一返回空串(= 关系未确认,不与任何份额归成一组)。
    """
    if not isinstance(facts, dict):
        return ""
    company, full_name = _text(facts.get("company_id")), _text(facts.get("full_name"))
    return f"{company}|{full_name}" if company and full_name else ""


HOLDINGS_TOP = 10                   # 指纹与留档只看前十大(季报披露的就是前十大)


def holdings_fingerprint(report_date: str, stocks, funds, bonds) -> str:
    """一期披露持仓的指纹:报告期 + 前十大股票 / 基金 / 债券的代码与占净值比。

    哪一项变了(换了一期报告、换了持仓、占比变了)指纹就变。它只标识「披露持仓是不是换了一版」:
    方案 8.1「持仓指纹变了才重置」里要重置的是依赖披露持仓的参数;记账台现有候选都按收益回归、不用披露持仓,
    所以现在指纹变化只记录、列进每周报告,没有参数随它重置。
    """
    def rows(items):
        out = []
        for item in (items or [])[:HOLDINGS_TOP]:
            code, pct = (item[0], item[1]) if isinstance(item, (list, tuple)) and len(item) == 2 else (None, None)
            number = _number(pct)
            if isinstance(code, str) and code and number is not None:
                out.append([code, round(number, 2)])
        return sorted(out)

    payload = {"date": _text(report_date)[:10], "stocks": rows(stocks), "funds": rows(funds), "bonds": rows(bonds)}
    encoded = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


def build_up_floor(facts) -> str:
    """建仓期结束后的第一天(``YYYY-MM-DD``);募集结束日不可用返回空串。

    建仓期 = 募集结束后 ``BUILD_UP_DAYS`` 个自然日。这一天之前的净值与配对样本属于建仓期:
    记账台训练不用、冠军管理不计入晋升资格(方案 4.1)。
    """
    issue_end = _day(facts.get("issue_end")) if isinstance(facts, dict) else None
    return (issue_end + timedelta(days=BUILD_UP_DAYS)).isoformat() if issue_end is not None else ""


def allocation_major(allocation, as_of: date) -> str:
    """最近一期季报的股债占比 → ``stock_major`` / ``bond_major`` / ``unknown``。"""
    if not isinstance(allocation, dict):
        return UNKNOWN
    reported = _day(allocation.get("date"))
    if reported is None or (as_of - reported).days > ALLOCATION_MAX_AGE_DAYS or reported > as_of:
        return UNKNOWN
    stock, bond = _number(allocation.get("stock")), _number(allocation.get("bond"))
    if (stock is not None and stock < 0) or (bond is not None and bond < 0):
        return UNKNOWN
    # 缺失不等于 0:接口用「--」表示这一项没有数。以股票为主只要股票占比够;以债券为主两项都得有数——
    # 债券占比可以因为杠杆超过 100%,不能拿它反推股票占比低。
    if stock is not None and stock >= STOCK_MAJOR_MIN_PCT:
        return MAJOR_STOCK
    if stock is None or bond is None:
        return UNKNOWN
    if bond >= BOND_MAJOR_MIN_PCT and stock < BOND_MAJOR_STOCK_MAX_PCT:
        return MAJOR_BOND
    return UNKNOWN


def _index_styles(name: str) -> set:
    """正式类型是指数型时,名称用来细分:带「增强」是指数增强,否则是被动跟踪。"""
    return {STYLE_ENHANCED} if "增强" in name else {STYLE_PASSIVE}


def _type_dimensions(ftype: str, name: str, major: str) -> dict:
    """正式基金类型 → 资产类别、投资方式(可能不止一种)、股债谁为主、估值方法。"""
    head, _, tail = ftype.partition("-")
    out = {"asset_class": UNKNOWN, "styles": set(), "major": UNKNOWN, "valuation_method": VALUATION_MARKET}
    if head == "指数型":
        out["styles"] = _index_styles(name)
        if "固收" in tail or "债" in tail:
            out.update(asset_class=ASSET_BOND, major=MAJOR_BOND)
        elif "股票" in tail:
            out.update(asset_class=ASSET_STOCK, major=MAJOR_STOCK)
        elif any(token in name for token in _COMMODITY_NAME_TOKENS):
            # 「指数型-其他」里的黄金、白银、商品期货联接:正式类型说它是指数型,名称只用来认出资产类别。
            out["asset_class"] = ASSET_COMMODITY
        else:
            out["asset_class"] = UNKNOWN
    elif head == "股票型":
        out.update(asset_class=ASSET_STOCK, styles={STYLE_ACTIVE}, major=MAJOR_STOCK)
    elif head == "混合型":
        out["asset_class"] = ASSET_MIXED
        if "绝对收益" in tail:
            out["styles"] = {STYLE_HEDGE}
        else:
            out["styles"] = {STYLE_ACTIVE}
            out["major"] = MAJOR_STOCK if "偏股" in tail else MAJOR_BOND if "偏债" in tail else major
    elif head == "债券型":
        out.update(asset_class=ASSET_BOND, styles={STYLE_ACTIVE}, major=MAJOR_BOND)
    elif head == "货币型":
        out.update(asset_class=ASSET_MONEY, styles={STYLE_ACTIVE}, major=MAJOR_BOND)
        if "浮动" not in tail:
            out["valuation_method"] = VALUATION_AMORTIZED
    elif head == "FOF":
        out["asset_class"] = ASSET_FOF
        if any(token in name for token in ("ETF联接", "指数")) and "增强" not in name:
            out["styles"] = {STYLE_PASSIVE}
        else:
            out["styles"] = {STYLE_ACTIVE}
            # 主动的基金中基金按底层基金的资产占比判:正式类型的细分(稳健 / 进取)就是按它划的;均衡的看不出谁为主。
            out["major"] = (MAJOR_BOND if "稳健" in tail else
                            MAJOR_STOCK if any(token in tail for token in ("进取", "积极", "股票")) else UNKNOWN)
    elif head == "QDII":
        if any(token in tail for token in ("股票", "偏股")):
            out.update(asset_class=ASSET_STOCK, styles={STYLE_ACTIVE}, major=MAJOR_STOCK)
        elif "债" in tail:
            out.update(asset_class=ASSET_BOND, styles={STYLE_ACTIVE}, major=MAJOR_BOND)
        elif "混合" in tail:
            out.update(asset_class=ASSET_MIXED, styles={STYLE_ACTIVE}, major=major)
        elif "商品" in tail:
            out["asset_class"] = ASSET_COMMODITY
            out["styles"] = {STYLE_PASSIVE} if any(token in name for token in _PASSIVE_NAME_TOKENS) else set()
        elif "REIT" in tail.upper():
            out["asset_class"] = ASSET_REAL_ESTATE
        elif "FOF" in tail.upper():
            out["asset_class"] = ASSET_FOF
    elif head.startswith("商品"):
        out["asset_class"] = ASSET_COMMODITY
        out["styles"] = {STYLE_PASSIVE} if any(token in name for token in _PASSIVE_NAME_TOKENS) else set()
    elif "REIT" in head.upper():
        out["asset_class"] = ASSET_REAL_ESTATE
    # 名称与正式类型说法不一致的:两种投资方式都记下,后面按「对上不止一种」进待核。
    if out["styles"] and STYLE_HEDGE not in out["styles"] and any(token in name for token in ("对冲", "绝对收益")):
        out["styles"] = set(out["styles"]) | {STYLE_HEDGE}
    return out


def _tracks_sp500(facts: dict) -> bool:
    """只认正式全称和同管理人的正式简称，排除增强、对冲及主动配置等相似名称。"""
    full = _text(facts.get("full_name"))
    short = _text(facts.get("short_name"))
    match = re.fullmatch(r"([\u4e00-\u9fff]{2,8})标普500发起式证券投资基金[(（]QDII-FOF[)）]", full)
    if not match or not re.fullmatch(match[1] + r"标普500发起[(（]QDII-FOF[)）][AC]", short):
        return False
    index = _text(facts.get("index_name"))
    return not index or index in {"标普500", "标普500指数", "S&P 500", "S&P 500 Index"}


def dimensions(facts: dict, as_of: date) -> dict:
    """事实 → 画像各维度。取不到的一律是 ``unknown``。"""
    name, ftype = _text(facts.get("name")), _text(facts.get("ftype"))
    major = allocation_major(facts.get("allocation"), as_of)
    typed = _type_dimensions(ftype, name, major) if ftype else {
        "asset_class": UNKNOWN, "styles": set(), "major": UNKNOWN, "valuation_method": UNKNOWN}
    if ftype == "QDII-FOF" and _tracks_sp500(facts):
        typed["styles"] = {STYLE_PASSIVE}
    purchase, redeem = _text(facts.get("sgzt")), _text(facts.get("shzt"))
    latest = _day(facts.get("latest_nav_date"))
    if any(token in purchase or token in redeem for token in _CLOSING_TOKENS):
        status = STATUS_CLOSING
    elif not ftype or latest is None or (as_of - latest).days > STALE_NAV_DAYS:
        status = UNKNOWN
    else:
        status = STATUS_NORMAL
    daily = facts.get("daily_disclosure")
    issue_end = _day(facts.get("issue_end"))
    family = _text(facts.get("session_family"))
    # 计价币种与对冲只认正式简称(Review 第二轮 P2-5):本机的展示名可以是用户起的,证明不了份额币种;
    # 没有正式简称就是未知,第 2 步待核。
    short_name = _text(facts.get("short_name"))
    lag = facts.get("disclosure_lag")
    return {
        "currency": share_currency(short_name),
        "fx_hedged": fx_hedged(short_name, _text(facts.get("full_name")), family),
        "disclosure_lag": LAG_LABELS.get(lag, UNKNOWN) if not isinstance(lag, bool) else UNKNOWN,
        "share_key": share_key(facts),
        "holdings_fingerprint": _text((facts.get("holdings") or {}).get("fingerprint"))
        if isinstance(facts.get("holdings"), dict) else "",
        "asset_class": typed["asset_class"],
        "invest_styles": sorted(typed["styles"]),
        "major": typed["major"],
        "valuation_method": typed["valuation_method"],
        "status": status,
        "disclosure": DISCLOSURE_DAILY if daily is True else DISCLOSURE_NOT_DAILY if daily is False else UNKNOWN,
        "region": family or UNKNOWN,
        "build_up": bool(issue_end is not None and 0 <= (as_of - issue_end).days < BUILD_UP_DAYS),
        "has_anchor": bool(facts.get("has_anchor")),
    }


def classify(facts: dict, as_of: date) -> dict:
    """一只基金的画像与判定 → ``{"decision", "step", "reasons", "dims", "rules"}``。"""
    dims = dimensions(facts, as_of)

    def done(decision, step, *reasons):
        return {"decision": decision, "step": step, "reasons": list(reasons), "dims": dims, "rules": RULES_VERSION}

    # 1. 清盘中或已终止 → 不估
    if dims["status"] == STATUS_CLOSING:
        return done(DECISION_NONE, 1, "closing")
    # 2. 任一必需维度未知 → 待核
    unknown = [key for key in ("status", "asset_class", "disclosure", "region", "currency")
               if dims[key] == UNKNOWN]
    if not dims["invest_styles"]:
        unknown.append("invest_style")
    if unknown:
        return done(DECISION_PENDING, 2, *(f"unknown:{key}" for key in unknown))
    if len(dims["invest_styles"]) > 1:
        return done(DECISION_PENDING, 2, "ambiguous_invest_style")
    # 计价与对冲(方案 4.1):记账台的候选算的都是「人民币份额、不对冲」的净值涨跌。外币份额的净值不含汇率那一段,
    # 汇率对冲份额把汇率那一段对冲掉了——现有候选都不对口,待核(沿用现行算法),不晋升任何候选。
    if dims["currency"] != CURRENCY_CNY:
        return done(DECISION_PENDING, 2, "foreign_currency_share")
    if dims["fx_hedged"]:
        return done(DECISION_PENDING, 2, "fx_hedged_share")
    style = dims["invest_styles"][0]
    # 3. 披露频率不是每日 → 待核
    if dims["disclosure"] != DISCLOSURE_DAILY:
        return done(DECISION_PENDING, 3, "not_daily_disclosure")
    # 4. 摊余成本法的货币基金 → 净值恒定型
    if dims["asset_class"] == ASSET_MONEY and dims["valuation_method"] == VALUATION_AMORTIZED:
        return done(DECISION_CONSTANT, 4)
    # 5 / 6 / 7. 被动或联接 → 跟踪型;指数增强 → 组合型;量化对冲 → 待核
    if style == STYLE_PASSIVE:
        decision, step = DECISION_TRACKING, 5
    elif style == STYLE_ENHANCED:
        decision, step = DECISION_COMBINATION, 6
    elif style == STYLE_HEDGE:
        return done(DECISION_PENDING, 7, "quant_hedge")
    # 8 / 9. 主动:以债券为主 → 固收型;以股票为主 → 组合型
    elif dims["major"] == MAJOR_BOND:
        decision, step = DECISION_FIXED_INCOME, 8
    elif dims["major"] == MAJOR_STOCK:
        decision, step = DECISION_COMBINATION, 9
    else:
        # 10. 其余 → 待核
        return done(DECISION_PENDING, 10, "allocation_unclear")
    # 行情放在定出算法之后核:跟踪型、组合型要有对口的锚;固收型用固定的债券因子,不需要锚。
    # 无对应报价的境内被动债指，只有记账台确实提供固收候选才可按固收参评。
    if (decision == DECISION_TRACKING and dims["asset_class"] == ASSET_BOND
            and dims["region"] == "cn" and facts.get("has_anchor") is False
            and facts.get("fixed_income_available") is True):
        return done(DECISION_FIXED_INCOME, 8, "bond_index_without_anchor")
    if decision in (DECISION_TRACKING, DECISION_COMBINATION) and not dims["has_anchor"]:
        return done(DECISION_PENDING, step, "no_matching_quote")
    return done(decision, step)


def is_overseas_tracking(result: dict) -> bool:
    """只认当前版本的正式分类，不从记账台或基金名推断地区。"""
    return (result.get("rules") == RULES_VERSION and result.get("decision") == DECISION_TRACKING
            and result["dims"].get("region") in ("hk", "us", "qdii"))


def tracking_extension(code: str, lab: str, candidate: str, family: str, allowed: str) -> bool:
    """海外跟踪型可增评扩展组合。互认份额只按人工登记的候选类别晋升和展示。"""
    return (lab in ("hk", "us") and candidate == "lab_ov_combo_ext" and not is_mutual(code)
            and family == DECISION_COMBINATION and allowed == DECISION_TRACKING)


def allowed_family(result) -> str:
    """判定结果 → 冠军管理里允许晋升的候选类别;不估、待核、净值恒定型都返回空串(不晋升任何候选)。"""
    decision = result.get("decision") if isinstance(result, dict) else None
    return decision if decision in CANDIDATE_FAMILIES else ""
