"""v1.7.3 自动锚适配契约纯函数测试:derive_adapt_status 6 态 + infer_anchor_source 存量反推。"""
from core.valuation.anchor_adapt import (
    SOURCE_DEFAULT,
    SOURCE_F10,
    SOURCE_F10_BENCHMARK,
    SOURCE_KEYWORD,
    SOURCE_MANUAL,
    SOURCE_NONE,
    STATUS_APPROXIMATE,
    STATUS_EXACT,
    STATUS_LOW_CONFIDENCE,
    STATUS_NOT_APPLICABLE,
    STATUS_UNRESOLVED,
    STATUS_VERIFYING,
    derive_adapt_status,
    infer_anchor_source,
)


class TestDeriveAdaptStatus:
    def test_bond_none_not_applicable(self):
        # 债基:不看样本/误差,直接 not_applicable(优先级最高)
        assert derive_adapt_status(SOURCE_NONE, "low", 0) == STATUS_NOT_APPLICABLE
        assert derive_adapt_status(SOURCE_NONE, "high", 999) == STATUS_NOT_APPLICABLE

    def test_default_unresolved(self):
        # 沪深300兜底:压过样本/误差(没识别出来,样本再多也是临时锚)
        assert derive_adapt_status(SOURCE_DEFAULT, "high", 999) == STATUS_UNRESOLVED
        assert derive_adapt_status(SOURCE_DEFAULT, "low", 0) == STATUS_UNRESOLVED

    def test_low_confidence_overrides_identification(self):
        # 效果层:confidence==low 压过 approximate/exact(但不压 none/default)
        assert derive_adapt_status(SOURCE_F10, "low", 999) == STATUS_LOW_CONFIDENCE
        assert derive_adapt_status(SOURCE_KEYWORD, "low", 999) == STATUS_LOW_CONFIDENCE
        assert derive_adapt_status(SOURCE_MANUAL, "low", 999) == STATUS_LOW_CONFIDENCE

    def test_verifying_new_position(self):
        # 识别了但样本<5:验证中(f10 新建仓也先 verifying 而非 exact)
        assert derive_adapt_status(SOURCE_F10, "high", 4) == STATUS_VERIFYING
        assert derive_adapt_status(SOURCE_KEYWORD, "medium", 0) == STATUS_VERIFYING
        assert derive_adapt_status(SOURCE_MANUAL, "high", 4) == STATUS_VERIFYING

    def test_approximate_keyword(self):
        # 关键字近似(含转债端到端):样本够 + 非 low
        assert derive_adapt_status(SOURCE_KEYWORD, "high", 5) == STATUS_APPROXIMATE
        assert derive_adapt_status(SOURCE_KEYWORD, "medium", 30) == STATUS_APPROXIMATE

    def test_approximate_f10_benchmark(self):
        # f10_benchmark(业绩比较基准提宽基)→ approximate(非 exact);样本不足仍先 verifying
        assert derive_adapt_status(SOURCE_F10_BENCHMARK, "high", 30) == STATUS_APPROXIMATE
        assert derive_adapt_status(SOURCE_F10_BENCHMARK, "high", 2) == STATUS_VERIFYING

    def test_exact_manual_f10(self):
        # 精确锚:样本够 + 非 low
        assert derive_adapt_status(SOURCE_F10, "high", 5) == STATUS_EXACT
        assert derive_adapt_status(SOURCE_MANUAL, "medium", 10) == STATUS_EXACT

    def test_sample_floor_boundary(self):
        # 边界:n=4 verifying / n=5 升级到识别层态
        assert derive_adapt_status(SOURCE_F10, "high", 4) == STATUS_VERIFYING
        assert derive_adapt_status(SOURCE_F10, "high", 5) == STATUS_EXACT

    def test_none_error_history_n(self):
        # error_history_n=None 容错(当 0 → verifying)
        assert derive_adapt_status(SOURCE_F10, "high", None) == STATUS_VERIFYING


class TestInferAnchorSource:
    def test_explicit_source_wins(self):
        # 已带 anchor_source(新 strategy)直接返回,不反推
        assert infer_anchor_source({"anchor_source": "f10", "anchor": "sh000300"}) == SOURCE_F10

    def test_bond(self):
        assert infer_anchor_source({"algo_id": "BOND", "anchor": "NONE", "desc": "固收类"}) == SOURCE_NONE

    def test_legacy_convertible_bond_keyword(self):
        # legacy 转债:sh000300 + BASIC + desc 含「转债」→ keyword(→ approximate)
        s = {"algo_id": "BASIC", "anchor": "sh000300", "desc": "转债(近似)"}
        assert infer_anchor_source(s) == SOURCE_KEYWORD

    def test_pure_default(self):
        # 纯兜底:sh000300 + BASIC + 沪深300拟合 → default
        s = {"algo_id": "BASIC", "anchor": "sh000300", "desc": "沪深300拟合"}
        assert infer_anchor_source(s) == SOURCE_DEFAULT

    def test_index_anchor_keyword(self):
        # 其它 INDEX 锚(存量无法区分 f10/manual)→ 保守 keyword
        s = {"algo_id": "INDEX", "anchor": "sz399986", "desc": "中证银行指数跟踪"}
        assert infer_anchor_source(s) == SOURCE_KEYWORD

    def test_non_dict(self):
        assert infer_anchor_source(None) == SOURCE_DEFAULT
