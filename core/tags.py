"""基金标签自动推断。

按 fund.name + cache.strategy.algo_id 推断结构性标签:
  指数 / 主动 / QDII / 债基 / 转债 / 货币

设计:
- 纯字符串规则 + 可选 strategy 输入,不打外部接口,可在 build_funds_payload 内联调用
- 标签集是开放的,但优先级有序:特殊类型(QDII / 转债 / 债基 / 货币)在前,
  泛类型(指数 / 主动)在后,分类性(行业)最后
- 用户后续要"观察"标签时可以扩展 fund.user_tags 字段(这里只产 system_tags),
  二者由 build_funds_payload 合并去重展示
"""
from __future__ import annotations

import re

# 指数(被动)判据:名称带指数 / ETF / 联接等被动字样,或只写了指数公司名(标普 / 道琼斯 / 富时 /
# MSCI / 纳斯达克100 —— QDII 常见「易方达标普医疗保健」这类不带「指数」二字的指数基金;
# 「纳斯达克精选」等只写市场名的是主动基金,不算)。v1.12.17 #13:系统「指数」标签与主动 QDII
# 风险判定(is_index_fund_name → regions.is_active_qdii)共用这一条,避免两处漂移。
_INDEX_PATTERN = r"指数|ETF|被动|联接|增强(?!型)?|沪深300|中证|创业板|标普|S&P|道琼斯|富时|MSCI|纳斯达克100|纳指100"

# 关键词 → 标签。匹配顺序按列表先后,先匹配的优先(用于互斥类型)。
# 每条:(标签, 触发词正则, 是否独占)。"独占"= 命中后不再追加其它结构标签。
_RULES = [
    ("货币", r"货币|现金宝|余额", True),
    ("转债", r"转债|可转换|可转债", True),
    ("债基", r"债券|纯债|短债|中长债|信用债|利率债|国债", True),
    ("QDII", r"QDII|纳斯达克|标普|S&P|道琼斯|恒生|日经|德国|法国|印度|越南|海外|全球|亚太|新兴市场", False),
    ("指数", _INDEX_PATTERN, False),
    ("行业", r"医药|消费|白酒|食品|科技|半导体|芯片|新能源|光伏|军工|金融|银行|证券|保险|地产|房地产|汽车|互联网|通信|传媒|有色|黄金|油气|资源|环保|材料", False),
]


def classify_fund(name: str | None, *, strategy: dict | None = None) -> list[str]:
    """从基金名字 + 策略元数据推断标签列表。

    返回有序去重列表。strategy.algo_id == "BOND" 兜底加"债基"标签
    (用于"债"字眼缺失但策略已被识别为债的基金)。
    """
    out: list[str] = []
    seen: set[str] = set()

    def _add(label: str) -> None:
        if label and label not in seen:
            out.append(label)
            seen.add(label)

    if not name:
        name = ""
    text = name.strip()

    # algo_id 兜底优先(策略层判断比名字更权威)
    if strategy and strategy.get("algo_id") == "BOND":
        _add("债基")

    exclusive_hit = False
    for label, pattern, exclusive in _RULES:
        if re.search(pattern, text, flags=re.IGNORECASE):
            _add(label)
            if exclusive:
                exclusive_hit = True
                break

    # 没命中独占类型 → 看是否是主动型(无指数/QDII 等被动特征)
    if not exclusive_hit and "指数" not in seen and "QDII" not in seen:
        # 主动管理的典型表征:"混合"/"成长"/"价值"/"精选"/"龙头",或没有指数关键词的权益基金
        if re.search(r"混合|成长|价值|精选|龙头|优选|策略|稳健", text):
            _add("主动")

    return out


def is_index_fund_name(name) -> bool:
    """名称是否为指数(被动)基金,与系统「指数」标签同一判据。非字符串 / 空名 → False。"""
    return isinstance(name, str) and re.search(_INDEX_PATTERN, name, flags=re.IGNORECASE) is not None


def merged_tags(item: dict, strategy: dict | None = None) -> list[str]:
    """system_tags(自动)+ user_tags(funds.json 手动)合并,去重保序。"""
    sys_tags = classify_fund(item.get("name"), strategy=strategy)
    user_tags_raw = item.get("user_tags") or []
    if not isinstance(user_tags_raw, list):
        user_tags_raw = []
    out: list[str] = []
    seen: set[str] = set()
    for t in [*sys_tags, *(str(x).strip() for x in user_tags_raw if x)]:
        if t and t not in seen:
            out.append(t)
            seen.add(t)
    return out
