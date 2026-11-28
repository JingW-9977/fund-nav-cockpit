'QDII 外盘候选锚 curated 表(人工维护,只读 A/B / 前向影子实验用)。'

# {fund_code: [candidate_qt, ...]}。candidate 为 _ANCHOR_CURRENCY 真外盘 qt(FX-aware)或域内 qt;
# 此处只放纳指/标普外盘指数 —— 与各自切锚前的 CN ETF 代理锚(sh513100/sh513500)做对照。
# v1.9.1 起下列条目 == 主锚(镜像,_is_mirror 屏蔽),留档。
_QDII_SHADOW_CANDIDATES = {
    "018966": ["usNDX"],    # 纳指100联接；2026-09-06 同日官净对表通过，显式换锚前积累影子
    "539001": ["usIXIC"],   # 建信纳斯达克100(QDII)A(v1.9.1 前锚 sh513100,已切 usIXIC=镜像)
    # 2026-09-07：60 日同 FX 历史重建支持 NDX，先补影子证据，不修改主锚。
    "016452": ["usIXIC", "usNDX"],
    "160213": ["usIXIC", "usNDX"],
    "050025": ["usINX"],    # 博时标普500ETF联接A(v1.9.1 前锚 sh513500,已切 usINX=镜像)
    # v1.9.29:只走影子，不换主锚。三只均已有 us_same_day 净值适用日实证。
    "017730": ["usNDX"],    # 当前主锚 sh513100(CN 场内纳指100 ETF)
    "018229": ["usNDX"],    # 当前主锚 usINX(全球宽基近似)
    "270023": ["usNDX"],    # 当前主锚 usINX(全球宽基近似)
}


def curated_qdii_candidates(code):
    """某基金的 curated 外盘候选 qt 列表(无则空 list)。纯读常量,零 IO。"""
    return list(_QDII_SHADOW_CANDIDATES.get(code, []))


def all_curated_qdii_candidates():
    """全表 `{code: [qt, ...]}` 浅拷贝(防调用方改动常量)。"""
    return {k: list(v) for k, v in _QDII_SHADOW_CANDIDATES.items()}
