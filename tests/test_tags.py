"""基金标签自动推断测试。"""
from core.tags import classify_fund, is_index_fund_name, merged_tags


class TestClassifyFund:
    def test_money_market(self):
        assert "货币" in classify_fund("华夏现金宝货币")

    def test_convertible(self):
        tags = classify_fund("兴全可转换债券A")
        assert "转债" in tags
        # 独占类型,不再追加债基
        assert "债基" not in tags

    def test_pure_bond(self):
        assert "债基" in classify_fund("易方达纯债债券A")

    def test_qdii(self):
        assert "QDII" in classify_fund("国泰纳斯达克100ETF联接")

    def test_index(self):
        tags = classify_fund("华夏沪深300ETF联接")
        assert "指数" in tags

    def test_industry(self):
        assert "行业" in classify_fund("招商医药健康产业股票A")

    def test_active_managed(self):
        assert "主动" in classify_fund("兴全合宜混合A")

    def test_pure_active_no_keyword(self):
        # 没特征词的基金 → 没有任何标签
        tags = classify_fund("某基金")
        assert tags == []

    def test_empty_name(self):
        assert classify_fund("") == []
        assert classify_fund(None) == []

    def test_strategy_bond_overrides_name(self):
        # 名字里没债字,但策略说是 BOND → 给债基标签
        tags = classify_fund("某稳健精选", strategy={"algo_id": "BOND"})
        assert "债基" in tags

    def test_index_provider_name_counts_as_index(self):
        # v1.12.17 #13:只写指数公司名(标普 / 道琼斯 / 富时 / MSCI / 纳斯达克100)的也是指数基金
        assert "指数" in classify_fund("易方达标普医疗保健人民币C")
        assert "指数" in classify_fund("华宝标普油气上游股票人民币C")
        # 只写市场名的主动基金不算
        assert "指数" not in classify_fund("华宝纳斯达克精选股票发起式(QDII)A")


class TestIsIndexFundName:
    def test_same_rule_as_index_tag(self):
        for name in ("华夏沪深300ETF联接", "国泰纳斯达克100指数", "易方达标普生物科技人民币C",
                     "建信富时100指数(QDII)C人民币", "华安德国(DAX)联接(QDII)A", "某MSCI中国A股基金"):
            assert is_index_fund_name(name) is True
            assert "指数" in classify_fund(name)
        for name in ("嘉实全球产业升级股票发起式(QDII)A", "华宝纳斯达克精选股票发起式(QDII)A",
                     "兴全合宜混合A", "易方达原油C类人民币"):
            assert is_index_fund_name(name) is False
            assert "指数" not in classify_fund(name)

    def test_non_string_is_not_index(self):
        assert is_index_fund_name(None) is False
        assert is_index_fund_name("") is False
        assert is_index_fund_name(123) is False


class TestMergedTags:
    def test_user_tags_appended(self):
        item = {"name": "华夏沪深300ETF联接", "user_tags": ["观察", "核心"]}
        tags = merged_tags(item)
        assert "指数" in tags
        assert "观察" in tags
        assert "核心" in tags

    def test_user_tags_dedup_with_system(self):
        item = {"name": "易方达纯债", "user_tags": ["债基", "观察"]}
        tags = merged_tags(item)
        # 系统已经给了"债基",不应重复
        assert tags.count("债基") == 1
        assert "观察" in tags

    def test_system_first_user_after(self):
        item = {"name": "国泰纳斯达克100", "user_tags": ["核心"]}
        tags = merged_tags(item)
        # 系统标签在前
        assert tags.index("QDII") < tags.index("核心")

    def test_invalid_user_tags_ignored(self):
        item = {"name": "易方达纯债", "user_tags": "not a list"}
        tags = merged_tags(item)
        assert "债基" in tags
        assert tags == ["债基"]
