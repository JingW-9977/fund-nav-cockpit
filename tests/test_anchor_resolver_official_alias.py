"""官方指数全称、简称、代码三元别名的回归测试。"""

import pytest

from core.engine import anchor_resolver as resolver


class _Fetcher:
    """按指定搜索结果模拟腾讯指数提示，不触网。"""

    def __init__(self, tracking, qt_code, matched_name):
        self.tracking = tracking
        self.qt_code = qt_code
        self.matched_name = matched_name

    def fetch_fund_tracking_index(self, code):
        return self.tracking

    def search_index_candidates_qt(self, name):
        if name == self.matched_name:
            return [(self.qt_code, self.matched_name)]
        return []


@pytest.mark.parametrize(
    ("code", "tracking", "qt_code", "short_name"),
    [
        ("001064", "中证环保产业指数", "sh000827", "中证环保"),
        ("010419", "中证环保产业指数", "sh000827", "中证环保"),
        ("010770", "中证农业主题指数", "sh000949", "中证农业"),
        ("012810", "国证钢铁行业指数", "sz399440", "国证钢铁"),
        ("016815", "国证钢铁行业指数", "sz399440", "国证钢铁"),
        ("007077", "中证医药卫生指数", "sh000933", "中证医药"),
        ("005999", "中证金融地产指数", "sh000934", "中证金融"),
        ("020651", "国证粮食产业指数", "sz399365", "国证粮食"),
        ("021087", "国证粮食产业指数", "sz399365", "国证粮食"),
        ("027762", "国证粮食产业指数", "sz399365", "国证粮食"),
    ],
)
def test_official_short_name_resolves_only_matching_code(code, tracking, qt_code, short_name):
    """官方全称与简称的低前缀比只放行同一指数代码。"""
    assert not resolver._index_name_matches(tracking, short_name)
    resolved = resolver.resolve_anchor(
        code, fetcher=_Fetcher(tracking, qt_code, short_name)
    )
    assert resolved is not None
    assert resolved["anchor"] == qt_code
    assert resolved["anchor_source"] == "f10"
    assert resolved["tracking"] == tracking


def test_official_alias_rejects_other_code_and_name():
    """简称或代码任一不符都不能绕过通用名称闸。"""
    assert resolver.resolve_anchor(
        "001064", fetcher=_Fetcher("中证环保产业指数", "sh000828", "中证环保")
    ) is None
    assert resolver.resolve_anchor(
        "001064", fetcher=_Fetcher("中证环保产业指数", "sh000827", "中证环保A")
    ) is None
    assert not resolver._official_index_alias_matches(
        "沪深300非银行金融指数", "sh000300", "沪深300"
    )
    assert resolver.resolve_anchor(
        "001551", fetcher=_Fetcher("中证医药100指数", "sh000933", "中证医药")
    ) is None
    assert resolver.resolve_anchor(
        "005562", fetcher=_Fetcher("中证红利低波动指数", "sh000922", "中证红利")
    ) is None
    assert resolver.resolve_anchor(
        "013596", fetcher=_Fetcher("中证煤炭等权指数", "sz399998", "中证煤炭")
    ) is None
    assert resolver.resolve_anchor(
        "019142", fetcher=_Fetcher("中证电信主题指数", "sz399936", "中证电信")
    ) is None


@pytest.mark.parametrize(
    ("code", "benchmark"),
    [
        ("003096", "中证医药卫生指数收益率*90%+中证综合债指数收益率*10%"),
        ("006228", "中证医药卫生指数收益率*70%+中证港股通医药卫生综合指数(人民币)收益率*20%+中债-综合全价(总值)指数收益率*10%"),
    ],
)
def test_medical_alias_from_real_f10_benchmark(code, benchmark):
    """冻结 F10 完整业绩基准；主动基金无跟踪标的，主腿才可借官方简称。"""
    class BenchmarkFetcher(_Fetcher):
        def fetch_fund_tracking_index(self, code):
            return None

        def fetch_fund_benchmark(self, code):
            return benchmark

    resolved = resolver.resolve_anchor(
        code, fetcher=BenchmarkFetcher(None, "sh000933", "中证医药"))
    assert resolved is not None
    assert resolved["anchor"] == "sh000933"
    assert resolved["anchor_source"] == "f10_benchmark"
    assert resolved["tracking"] == "中证医药卫生指数"

    mismatched = resolver.resolve_anchor(
        code, fetcher=BenchmarkFetcher(None, "sh000934", "中证医药"))
    assert mismatched is None
