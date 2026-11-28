'境内 curated 影子候选锚表(人工维护,只读旁路,v1.13.6)。'

# {fund_code: [candidate_qt, ...]}。候选均为 A 股场内 domestic qt(无 FX);顺序即进报价池 / 截断顺序。
_DOMESTIC_SHADOW_CANDIDATES = {
    # 宝盈人工智能 A:主锚 sz399006(manual)。通信 / 芯片 / 科创芯片 ETF。
    "005962": ["sh515880", "sh512760", "sh588200"],
    # 南方高端装备 C:主锚 sh000688(manual)。
    "005207": ["sh515880", "sh588200", "sh512760"],
    # 平安先进制造 C:主锚 sh000300(default)。换到 sh562500 后镜像闸自动滤掉本条。
    "019458": ["sh562500"],
}


def curated_domestic_candidates(code):
    """某基金的 curated 境内候选 qt 列表(无则空 list)。纯读常量,零 IO。"""
    return list(_DOMESTIC_SHADOW_CANDIDATES.get(code, []))


def all_curated_domestic_candidates():
    """全表 `{code: [qt, ...]}` 浅拷贝(防调用方改动常量)。"""
    return {k: list(v) for k, v in _DOMESTIC_SHADOW_CANDIDATES.items()}
