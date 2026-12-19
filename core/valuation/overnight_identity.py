"""隔夜身份三档判据(B 批 §4.3,`docs/LOGIC.md`)。

`regions.is_overnight_target(name, anchor)` 只有两档证据(真外盘 us 锚 / 名称白名单),
CN-ETF 代理锚基金一旦改掉展示名关键字就只能当白天市场照常学习 —— 而它可能是美股隔夜
目标(国庆多场官净 vs 单场估值不可比)。本模块在不另造全市场分类表的前提下,只用仓库
已有的两个真源把身份分成三档:

  OVERNIGHT   真外盘 us 锚;或基金代码有显式美股净值适用日配置
              (`nav_alignment._FUND_US_NAV_DAY_CONFIG`,经对表实证);或名称白名单命中。
  UNVERIFIED  锚 ∈ 海外锚集合(`regions.overseas_qt_codes()`,含 CN 上市海外 ETF 代理锚与
              真外盘锚)但名称**没有任何**海外关键字(`classify_region == "A"`)—— 海外锚 +
              纯境内名互相矛盾,身份证实不了。学习链保守阻止并透出原因;展示层维持名称
              口径(不扩大产品范围,方案 §4.3 末句)。
  DAYTIME     其余:A 股锚 / hk 真外盘锚 / 亚洲名称(日经、港股)等白天市场,或无海外证据。

「隔夜收益目标」(本模块)与「能记录真实美股场次」(`overseas_sessions.entry_is_session_aware`,
只认真 us 锚)仍是两个判据,不合并:代理锚可以是隔夜目标,但没有场次 / 复利 / 在途资格。
纯函数、零 IO;放在 regions 与 nav_alignment 之上(nav_alignment 依赖 regions,不能反向 import)。
"""
from __future__ import annotations

from core.mutual_identity import is_mutual
from core.valuation import nav_alignment, regions

OVERNIGHT = "overnight"
UNVERIFIED = "unverified"
DAYTIME = "daytime"
# 学习闸透出的内部原因(与 multi_session_target / session_calendar_unknown 同一通道)。
REASON_UNVERIFIED = "overnight_identity_unverified"


def classify(name, anchor=None, code=None) -> str:
    """返回 OVERNIGHT / UNVERIFIED / DAYTIME。任一入参缺失或脏值都只会让证据变少,不会抛。"""
    if regions.is_real_us_anchor(anchor):
        return OVERNIGHT
    if is_mutual(code):
        from core.config import is_domestic_qt
        from core.valuation.mutual_sessions import MEAN
        # 参照市场由管理页面明示，名称不能让某账户改动全局学习资格。
        if regions.is_real_hk_anchor(anchor) or is_domestic_qt(anchor) or anchor == MEAN:
            return DAYTIME
    if nav_alignment.has_explicit_us_nav_day_config(code):
        return OVERNIGHT
    # 005125 名称中的「标普」也是指数编制商；目标 562060 是境内 A 股 ETF。
    # 真 us 锚与显式美股配置已在上方先判，旧错锚迁移前仍保守保护。
    if regions.is_domestic_sp_dividend_product(name, anchor):
        return DAYTIME
    # 两只经产品与目标 ETF 核证的本土油气联接，复用 regions 唯一身份表。
    # 不构成隔夜市场。限定 code、完整可信产品名和目标锚；旧 us 锚、
    # 其它海外 CN 代理仍先按原有隔夜证据保护。
    if regions.is_domestic_oil_link_product(name, anchor, code):
        return DAYTIME
    # 005052 名称中的「标普」是港股通指数编制商，不是美股市场证据。
    # 同指数 513630 为沪市港股 ETF 代理锚；精确 code/产品名/锚三重限定，
    # 防止泛化为「凡标普港股都白天」而误放行其它隔夜目标。
    if (code == "005052" and anchor == "sh513630" and isinstance(name, str)
            and "摩根标普港股通低波红利" in name):
        return DAYTIME
    if regions.is_overnight_market(name):
        return OVERNIGHT
    # sz159690 实为本土有色矿业 ETF；旧目录曾把裸「天然气」映射到它，
    # 存量 cache 可能尚未迁移。保留旧 UNVERIFIED 闸，避免错锚样本入表；
    # 明确美股配置 / 真 us 锚 / 隔夜名称证据已在上面优先处理。
    if (anchor == "sz159690" and isinstance(name, str) and "天然气" in name
            and regions.classify_region(name) == "A"):
        return UNVERIFIED
    if (
        isinstance(anchor, str) and anchor
        and anchor in regions.overseas_qt_codes()
        and regions.classify_region(name) == "A"
    ):
        return UNVERIFIED
    return DAYTIME


def is_overnight_target(name, anchor=None, code=None) -> bool:
    """展示 / 选择口径的布尔判据:只有证实为隔夜才 True;UNVERIFIED 按现状回落白天市场。"""
    return classify(name, anchor, code) == OVERNIGHT
