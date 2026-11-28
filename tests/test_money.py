"""v1.6.16(deep-audit)回归:D() 对非有限值(NaN / ±Infinity)的兜底。

旧行为:D(float('nan')) → Decimal('NaN');D('NaN') / D('inf') → 对应特殊 Decimal;
且 NaN 能绕过 quantize 的 DecimalOverflow 保护。经 JSON 往返复活后,下游 `D(x) > 0`
比较抛 decimal.InvalidOperation —— 备份恢复路径(json.loads 认 NaN 字面量)可触发
列表接口 HTTP 500。本测试钉住:任何非有限输入都按文档兜底为 Decimal('0')。
"""
import json
from decimal import Decimal

import pytest

from core.money import (
    PLACES_PNL,
    PLACES_SHARES,
    DecimalOverflowError,
    D,
    decimal_default,
    optional_finite_float,
)


class TestDNonFinite:
    @pytest.mark.parametrize("v", [
        float("nan"), float("inf"), float("-inf"),
        "NaN", "nan", "inf", "-inf", "Infinity", "-Infinity",
        Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity"),
    ])
    def test_non_finite_bottoms_to_zero(self, v):
        assert D(v) == Decimal("0")
        # 带 places 时也必须兜底为 0(且不抛 DecimalOverflowError)
        assert D(v, PLACES_PNL) == Decimal("0.00")

    def test_nan_does_not_survive_json_roundtrip(self):
        # 复现备份恢复污染:模拟 _decimalize_fund_record 对 json.loads 出来的 NaN 调 D()
        raw = json.loads('{"shares": NaN, "cost": 1.0}')  # json.loads 默认认 NaN 字面量
        shares = D(raw["shares"], PLACES_SHARES)
        assert shares == Decimal("0.00")
        # 下游比较不再抛 InvalidOperation(旧 bug 在此 500)
        assert (shares > 0) is False

    def test_finite_overflow_still_raises(self):
        # 真·超大有限值(非 NaN/Inf)仍应触发 DecimalOverflowError,不被 finite 检查吞掉
        with pytest.raises(DecimalOverflowError):
            D(1e308, PLACES_PNL)

    def test_normal_values_unaffected(self):
        assert D("1.5") == Decimal("1.5")
        assert D(1.5, PLACES_PNL) == Decimal("1.50")
        assert D(None) == Decimal("0")
        assert D(True) == Decimal("0")  # bool 仍按 0


class TestDecimalDefaultBackstop:
    def test_non_finite_decimal_written_as_zero(self):
        # 写盘钩子 backstop:非有限 Decimal 不落盘成 "NaN"/"Infinity",写 "0"
        assert decimal_default(Decimal("NaN")) == "0"
        assert decimal_default(Decimal("Infinity")) == "0"

    def test_finite_decimal_formatted_fixed_point(self):
        assert decimal_default(Decimal("12345.67")) == "12345.67"

    def test_json_dump_does_not_emit_nan_literal(self):
        # 即便 dict 里混进 Decimal('NaN'),json.dump 经 default 钩子也写出 "0" 而非裸 NaN
        out = json.dumps({"x": Decimal("NaN")}, default=decimal_default)
        assert "NaN" not in out
        assert json.loads(out) == {"x": "0"}

    def test_unknown_type_still_raises(self):
        with pytest.raises(TypeError):
            decimal_default(object())


class TestOptionalFiniteFloat:
    """展示域契约:「合法 0 保留、缺失/非法变 None」。

    与金额域 D() 刻意相反 —— D() 缺失兜 0(金额要能求和),本函数缺失给 None
    (前端「0 是有效值,只有 null 才隐藏」,见 FundsMobileList.tsx)。旧写法
    `float(x) if isinstance(x,(int,float)) else 0.0` 把缺数据渲染成「今日 0.00%」。
    """

    @pytest.mark.parametrize("v, expected", [
        (0, 0.0),
        (0.0, 0.0),
        (-0.0, 0.0),
        ("0", 0.0),
        (Decimal("0"), 0.0),
        (Decimal("0.0000"), 0.0),
    ])
    def test_legal_zero_preserved(self, v, expected):
        got = optional_finite_float(v)
        assert got is not None, "合法 0 不是缺失,必须保留"
        assert got == expected
        assert isinstance(got, float)

    @pytest.mark.parametrize("v", [
        None, "", "   ", "abc", "--", [], {}, object(),
        float("nan"), float("inf"), float("-inf"),
        "NaN", "inf", "-Infinity",
        Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity"),
        10 ** 400,          # 超大 int:float() 抛 OverflowError
        Decimal("1e400"),   # 超大 Decimal:float() 溢出成 inf
    ])
    def test_missing_or_illegal_becomes_none(self, v):
        assert optional_finite_float(v) is None

    @pytest.mark.parametrize("v", [True, False])
    def test_bool_is_not_a_number(self, v):
        # bool 是 int 子类,isinstance(True, int) 为 True —— 不显式排除会凭空造出 +1.00%
        assert optional_finite_float(v) is None

    def test_normal_values_pass_through(self):
        assert optional_finite_float(1.5) == 1.5
        assert optional_finite_float(-2) == -2.0
        assert optional_finite_float("  -0.42  ") == -0.42
        assert optional_finite_float(Decimal("1.2345")) == pytest.approx(1.2345)


class TestStrictDecimal:
    """★ v1.9.23 codex R10-P1#3:与 `D()` 契约相反的严格解析器 —— 解析不出返回 None,
    绝不兜 0。凡是「值坏了必须拒绝而不是当 0」的地方(入账事件 nav/base_nav/rate、
    份额逆推守门)用它;`D()` 仍是「宽松转换」的口径,两者不混用。"""

    @pytest.mark.parametrize("bad", [
        None, "", "   ", "坏值", "12x", True, False, {}, [], object(),
        float("nan"), float("inf"), "NaN", "Infinity", "-inf", Decimal("NaN"),
    ])
    def test_unparseable_and_non_finite_return_none(self, bad):
        from core.money import strict_decimal
        assert strict_decimal(bad) is None, repr(bad)

    @pytest.mark.parametrize("ok,expect", [
        ("1.5", Decimal("1.5")),
        (" 1.5 ", Decimal("1.5")),          # 空白容忍(与 D() 同)
        (10, Decimal("10")),
        (10.5, Decimal("10.5")),            # float 走 str() 中转,无二进制漂移
        (Decimal("0.0001"), Decimal("0.0001")),
        ("0", Decimal("0")),                # 0 / 负数是**合法值**,取舍归调用方
        ("-3.2", Decimal("-3.2")),
    ])
    def test_valid_values_parse_exactly(self, ok, expect):
        from core.money import strict_decimal
        assert strict_decimal(ok) == expect

    def test_contract_difference_from_d(self):
        """钉死两者的分工:同一个坏值,D() 兜 0、strict 返 None —— 谁被谁替换都算回归。"""
        from core.money import D, strict_decimal
        assert D("坏值") == Decimal("0")
        assert strict_decimal("坏值") is None
