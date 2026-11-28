"""指数后缀顺序变化后的解析保护。"""

import pytest

from core.engine import anchor_resolver as resolver
from tests.test_anchor_resolver_official_alias import _Fetcher


@pytest.mark.parametrize("suffix", ["(价格)指数", "指数(价格)", "（价格）指数", "收益率指数"])
def test_official_alias_resolves_nested_suffix_order(suffix):
    """同一官方指数的价格/指数后缀次序不应制造漏解析。"""
    result = resolver.resolve_anchor(
        "007077", fetcher=_Fetcher("中证医药卫生" + suffix, "sh000933", "中证医药"),
    )
    assert result is not None
    assert result["anchor"] == "sh000933"
    assert result["anchor_source"] == "f10"


@pytest.mark.parametrize("suffix", ["(价格)指数", "指数(价格)", "（价格）指数", "收益率指数"])
def test_suffix_normalization_keeps_distinct_index_qualifier(suffix):
    """剥价格后缀仍不能把医药100的限定词丢掉。"""
    assert resolver.resolve_anchor(
        "001551", fetcher=_Fetcher("中证医药100" + suffix, "sh000933", "中证医药"),
    ) is None
