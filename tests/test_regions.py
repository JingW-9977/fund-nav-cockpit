'classify_market_group 市场分组视图分桶单测。'
from __future__ import annotations

import pytest

from core.valuation.regions import classify_market_group, classify_region, is_active_qdii, is_qdii_region

VALID_GROUPS = {"A股", "海外"}

SAMPLES = [
    ("示例宽基指数A", "A股"), ("示例成长混合C", "A股"),
    ("示例沪深300联接", "A股"), ("示例纳斯达克指数", "海外"),
    ("示例香港银行指数", "海外"), ("示例日本精选(QDII)", "海外"),
    ("示例全球股票(QDII)", "海外"), ("示例亚太精选(QDII)", "海外"),
]


@pytest.mark.parametrize("name,expected", SAMPLES)
def test_classify_market_group_synthetic_samples(name, expected):
    """合成样本逐只落桶正确。"""
    assert classify_market_group(name) == expected


@pytest.mark.parametrize("name,_expected", SAMPLES)
def test_market_group_always_valid(name, _expected):
    """任意合成样本返回值恒在两桶枚举内。"""
    assert classify_market_group(name) in VALID_GROUPS


@pytest.mark.parametrize("blank", ["", None])
def test_blank_name_falls_back_to_a(blank):
    """空名 / None → A股(与 classify_region 空名兜底一致,守门不抛)。"""
    assert classify_market_group(blank) == "A股"


def test_all_cross_border_merge_into_overseas():
    """美股 / 港股 / 日本 / 亚太 / 全球全部落「海外」—— v1.8.12 两桶合并口径。"""
    assert classify_region("示例纳斯达克100指数(QDII)A人民币") == "US"
    assert classify_market_group("示例纳斯达克100指数(QDII)A人民币") == "海外"
    assert classify_region("示例香港银行指数A") == "HK"
    assert classify_market_group("示例香港银行指数A") == "海外"
    assert classify_region("示例日本精选股票(QDII)A") == "QDII"
    assert classify_market_group("示例日本精选股票(QDII)A") == "海外"
    assert classify_market_group("某基金亚太精选(QDII)A") == "海外"
    assert classify_market_group("某基金东南亚机会(QDII)C") == "海外"
    assert classify_market_group("示例全球优质企业混合(QDII)A") == "海外"


def test_consistency_with_classify_region():
    """与 classify_region 折叠口径一致:A→A股,其余(US/HK/QDII)→海外。"""
    for name, _ in SAMPLES:
        region = classify_region(name)
        mg = classify_market_group(name)
        assert mg == ("A股" if region == "A" else "海外")


def test_a_share_alike_not_misrouted_by_asia_keys():
    """A 股名(名不含任何 _OVERSEAS_NAME_KEYS)→ region=A → A股,不被「亚洲」误拨海外。"""
    # 不含任何海外关键字 → region=A → 直接 A股
    assert classify_region("某中证亚洲债券指数A") == "A"
    assert classify_market_group("某中证亚洲债券指数A") == "A股"


@pytest.mark.parametrize("name, region, active", [
    ("示例纳斯达克精选股票发起式(QDII)A", "US", True),        # 美股归属不变,主动基金照样判风险
    ("示例标普医疗保健人民币C", "US", False),               # 只写指数公司名的指数基金
    ("示例标普500发起(QDII-FOF)A", "US", False),
    ("示例纳斯达克100指数发起(QDII)A", "US", False),
    ("示例全球精选股票(QDII)人民币A", "QDII", True),
    ("示例原油C类人民币", "QDII", True),                    # 名称无被动字样,仍按主动判
    ("示例德国(DAX)联接(QDII)A", "QDII", False),
    ("示例富时100指数(QDII)C人民币", "QDII", False),
    ("示例港股通高股息C", "HK", False),                   # 港股桶含港股通境内基金,不算跨境
    ("示例合宜混合A", "A", False),
])
def test_active_qdii_separates_cross_border_from_active_management(name, region, active):
    assert classify_region(name) == region
    assert is_qdii_region(region) is (region in ("US", "QDII"))
    assert is_active_qdii(region, name) is active


def test_active_qdii_requires_cross_border_region():
    assert is_active_qdii(None, "示例全球精选股票(QDII)人民币A") is False
    assert is_active_qdii("HK", "某港股精选混合") is False
    # 名称缺失时无法证明是指数基金:跨境行保守按主动判(与改动前 QDII 区域口径一致)
    assert is_active_qdii("QDII", None) is True
