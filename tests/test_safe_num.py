"""v1.9.26:`core.safe_num.safe_finite` 的契约层。

这些用例锁的是**职责边界**,不是"能用就行" —— 评审拍板 safe_finite 只回答「能不能
安全变成有限 float」,字符串 / bool 的放行与否留给调用点原有守门。任何一条断言被改
动,都意味着有调用点的行为跟着漂移,必须连同调用点一起复核。
"""
import math
import statistics

import pytest

from core.safe_num import finite_mean, safe_finite, strict_finite

BIG_INT = 10**309  # 超出 float 范围的 JSON 整数字面量
HUGE = 1e308       # 有限,但两个一加就溢出


class TestOverflowIsTheReasonThisExists:
    """本模块存在的唯一理由:OverflowError 不属于 (TypeError, ValueError)。"""

    def test_huge_json_int_returns_none_instead_of_raising(self):
        # 裸 float() / math.isfinite() 对它都抛 OverflowError,这正是全库旧写法漏掉的那类
        for raw in (float, math.isfinite):
            try:
                raw(BIG_INT)
                raised = False
            except OverflowError:
                raised = True
            assert raised, f"{raw.__name__}(10**309) 应抛 OverflowError,Python 行为变了要重审本模块"
        assert safe_finite(BIG_INT) is None

    def test_negative_huge_int(self):
        assert safe_finite(-BIG_INT) is None

    def test_huge_int_as_dict_value(self):
        # 真实形态:cache JSON 里某字段是 310 位整数
        assert safe_finite({"diff": BIG_INT}.get("diff")) is None


class TestFiniteContract:
    """只有有限值出得来;inf / nan 一律 None。"""

    def test_plain_numbers(self):
        assert safe_finite(0.5) == 0.5
        assert safe_finite(0) == 0.0
        assert safe_finite(-1.25) == -1.25
        assert safe_finite(1e308) == 1e308  # 有限,放行(溢出发生在后续运算,不归本模块)

    def test_inf_and_nan_rejected(self):
        assert safe_finite(float("inf")) is None
        assert safe_finite(float("-inf")) is None
        assert safe_finite(float("nan")) is None

    def test_text_overflow_becomes_inf_then_rejected(self):
        # 文本解析路径(行情切片)溢出只得 inf 不抛,仍应被判不可用
        assert float("9" * 400) == float("inf")
        assert safe_finite("9" * 400) is None
        assert safe_finite("1e400") is None


class TestBoundaryStaysWithCaller:
    """★ 职责边界:str / bool 由调用点守门,本函数与内建 float() 保持一致。

    改这三条 = 改所有调用点的行为,必须连同调用点复核(见 core/safe_num 模块 docstring)。
    """

    def test_numeric_string_passes_like_builtin_float(self):
        assert safe_finite("0.5") == 0.5
        assert safe_finite("  1.5  ") == 1.5

    def test_bool_passes_like_builtin_float(self):
        assert safe_finite(True) == 1.0
        assert safe_finite(False) == 0.0

    def test_non_numeric_returns_none(self):
        assert safe_finite(None) is None
        assert safe_finite("") is None
        assert safe_finite("abc") is None
        assert safe_finite({}) is None
        assert safe_finite([]) is None
        assert safe_finite({"a": 1}) is None
        assert safe_finite([1, 2]) is None
        assert safe_finite(object()) is None


class TestDecimalAndOtherNumerics:
    """Decimal 走 __float__,超范围转 inf(不抛)→ 判不可用。"""

    def test_decimal(self):
        from decimal import Decimal

        assert safe_finite(Decimal("0.5")) == 0.5
        assert safe_finite(Decimal("1e400")) is None  # __float__ 返 inf
        assert safe_finite(Decimal("NaN")) is None


class TestFiniteMeanIsTheAggregationHalf:
    """v1.9.26 codex round-1 P1:单值有限 ≠ 和有限,聚合出口要单独守。"""

    def test_the_two_failure_modes_this_exists_for(self):
        # 形态 1:内建 sum 静默溢出成 inf(不抛)
        assert sum([HUGE, HUGE]) == float("inf")
        # 形态 2:statistics.fmean 直接抛(fsum 中间步溢出)
        try:
            statistics.fmean([HUGE, HUGE])
            raised = False
        except OverflowError:
            raised = True
        assert raised, "fmean 对两条 1e308 应抛 OverflowError,Python 行为变了要重审"
        # 形态 3:int 无上限,除法才转 float
        try:
            (BIG_INT + BIG_INT) / 2
            int_raised = False
        except OverflowError:
            int_raised = True
        assert int_raised
        # 三种都必须被 finite_mean 吃掉
        assert finite_mean([HUGE, HUGE]) is None
        assert finite_mean([BIG_INT, BIG_INT]) is None

    def test_normal_mean(self):
        assert finite_mean([0.2, 0.4]) == pytest.approx(0.3)
        assert finite_mean([1.0]) == 1.0
        assert finite_mean([-1.0, 1.0]) == 0.0

    def test_empty_and_bad_input(self):
        assert finite_mean([]) is None
        assert finite_mean(None) is None
        assert finite_mean(["a", "b"]) is None

    def test_single_huge_value_still_passes(self):
        """单条 1e308 本身有限 —— 它能过,溢出只发生在聚合。"""
        assert finite_mean([HUGE]) == HUGE
        assert safe_finite(HUGE) == HUGE

    def test_mixed_signs_cancel_out_stays_finite(self):
        assert finite_mean([HUGE, -HUGE]) == 0.0


class TestStrictFinite:
    """v1.10.13(独立 Review 提示 2):`strict_finite` = safe_finite + 显式排 bool / 非数类型。

    存在理由是**同批口径一致性**:排 bool 的判据原先在每个调用点各写一遍,写漏一处就出现
    「`true` 变成 +1.00%」的凭空造数(现场 = 盘后失真守门读 `est_rate_raw` 漏排 bool,
    而同批官方 echo 排了)。
    """

    def test_bool_rejected_where_safe_finite_would_pass(self):
        assert safe_finite(True) == 1.0, "safe_finite 的既有语义不变(bool 由调用点决定)"
        assert strict_finite(True) is None
        assert strict_finite(False) is None

    def test_str_rejected_where_safe_finite_would_pass(self):
        assert safe_finite("0.5") == 0.5
        assert strict_finite("0.5") is None
        assert strict_finite("") is None

    def test_containers_and_none_rejected(self):
        for value in ({"a": 1}, ["x"], (), None, object()):
            assert strict_finite(value) is None, value

    def test_plain_numbers_pass_through(self):
        assert strict_finite(0.5) == 0.5
        assert strict_finite(0) == 0.0
        assert strict_finite(-2.303) == -2.303

    def test_non_finite_and_overflow_still_rejected(self):
        assert strict_finite(float("nan")) is None
        assert strict_finite(float("inf")) is None
        assert strict_finite(-float("inf")) is None
        assert strict_finite(BIG_INT) is None

    def test_decimal_rejected_use_optional_finite_float_instead(self):
        """与 core.money.optional_finite_float 的分工:Decimal / 字符串归那边。"""
        from decimal import Decimal
        assert strict_finite(Decimal("0.5")) is None
