"""scripts/backfill_holding_top10.py 单测 —— M6-pre 离线回填的纯计算层。

只测纯函数(compose_rmb / basket_day):FX 乘性合成、缺 FX 腿剔除、coverage 阈值门。
网络取数(kline/官方序列)不在单测范围(脚本为诊断用途,与 replay_* 同定位)。
"""
import importlib.util
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "backfill_holding_top10",
    Path(__file__).resolve().parents[1] / "scripts" / "backfill_holding_top10.py",
)
bf = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(bf)


class TestComposeRmb:
    def test_cny_passthrough(self):
        assert bf.compose_rmb(1.5, "CNY", 0.0) == 1.5
        assert bf.compose_rmb(1.5, "", None) == 1.5   # 空币种按 CNY,不需要 FX

    def test_usd_multiplicative(self):
        # (1+1%)×(1+0.2%)−1 = 1.202%
        assert bf.compose_rmb(1.0, "USD", 0.2) == pytest.approx(1.202, abs=1e-9)

    def test_missing_fx_returns_none(self):
        assert bf.compose_rmb(1.0, "USD", None) is None


class TestBasketDay:
    ROWS = [
        {"code": "A", "position_pct": 8.0, "market": "US", "currency": "USD"},
        {"code": "B", "position_pct": 8.0, "market": "CN", "currency": "CNY"},
    ]

    def test_full_coverage_rate(self):
        series = {"A": {"20260703": 1.0}, "B": {"20260703": 2.0}}
        fx = {"USD": {"20260703": 0.0}}
        rate, cov = bf.basket_day(self.ROWS, "20260703", series, fx)
        assert cov == 1.0
        assert rate == pytest.approx((8 * 1.0 + 8 * 2.0) / 100.0)

    def test_coverage_gate_blocks_half_covered(self):
        # A 腿当日无行情 → coverage 0.5 < 0.6 → 不入样(返 None)
        series = {"A": {}, "B": {"20260703": 2.0}}
        rate, cov = bf.basket_day(self.ROWS, "20260703", series, {"USD": {}})
        assert rate is None and cov == 0.5

    def test_missing_fx_drops_leg(self):
        # A 腿有行情但当日缺 USD FX → missing_fx 剔除 → 同样触发 coverage 门
        series = {"A": {"20260703": 1.0}, "B": {"20260703": 2.0}}
        rate, cov = bf.basket_day(self.ROWS, "20260703", series, {"USD": {}})
        assert rate is None and cov == 0.5

    def test_no_disclosed_weight(self):
        rate, cov = bf.basket_day([{"code": "A", "position_pct": 0}], "20260703", {}, {})
        assert rate is None and cov == 0.0

    def test_unquoted_disclosure_row_stays_in_denominator(self):


        rows = self.ROWS + [{"code": "BOND1", "position_pct": 8.0}]
        series = {"A": {"20260703": 1.0}, "B": {"20260703": 2.0}}
        fx = {"USD": {"20260703": 0.0}}
        rate, cov = bf.basket_day(rows, "20260703", series, fx)
        assert cov == pytest.approx(16.0 / 24.0)
        assert rate == pytest.approx((8 * 1.0 + 8 * 2.0) / 100.0)
