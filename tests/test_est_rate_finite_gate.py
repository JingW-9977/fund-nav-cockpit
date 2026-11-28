"""T42(v1.10.17,拍板):候选 → ValuationResult 的 est_rate 有限性守门。

v1.10.13 坐实:上游涨跌幅只做 float() —— JSON 浮点字面量 1e400 解析即 inf 不抛,est_rate 自身可非有限,
一路走到 `est_rate_low = round(est_rate − band_val, 4)`(超大整数在此 OverflowError),inf 则带进
ValuationResult 与 payload(DecimalJSONResponse allow_nan=False → 500)。守门层:`_model_inputs` 把非有限的
fit(含 FX 叠加后)按「不可用」剔除走回退阶梯;阶梯出口再守一次;0 值与休市归零语义不动。
(v1.16.0:盘中估值 GSZ 这条原料已移除,模型候选只剩 fit。)
"""
import math
from unittest.mock import patch

import pytest

from core.engine.monitor import LiveMonitorEngine, ValuationResult
from core.safe_num import finite_mean

CODE = "600000"


def _cache():
    return {CODE: {
        # 境内锚:fit 不需要 FX 合格汇率,便于让 fit 真正成为候选
        "strategy": {"algo_id": "INDEX", "anchor": "sh000300", "desc": "沪深300跟踪"},
        "actual": {"rate": 0.25, "nav": 1.5, "base_nav": 1.5, "date": "2026-05-08"},
        "deviation": {"fit_mae": 0.2},
    }}


def _run(fit):
    eng = LiveMonitorEngine()
    with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=fit):
        return eng.estimate_one(
            CODE, "纳指基金", _cache(), prices={}, bond_avg={}, max_price_date="20260508", is_overseas_keys=set(), has_position=True,
        )


def _assert_finite_result(vr):
    assert isinstance(vr, ValuationResult)
    assert math.isfinite(float(vr.est_rate))
    assert math.isfinite(float(vr.est_rate_raw))
    for v in (vr.est_rate_low, vr.est_rate_high):
        assert v is None or math.isfinite(float(v))


def test_finite_fit_is_used():
    vr = _run(0.4)
    _assert_finite_result(vr)
    assert vr.est_source.startswith("拟合")
    assert abs(float(vr.est_rate) - 0.4) < 1e-9


@pytest.mark.parametrize("bad_fit", [float("inf"), float("-inf"), float("nan"), 10 ** 309])
def test_nonfinite_fit_is_dropped_and_falls_to_official(bad_fit):
    vr = _run(bad_fit)
    _assert_finite_result(vr)
    assert vr.est_source == "官方"
    assert abs(float(vr.est_rate) - 0.25) < 1e-9        # act.rate 原样,不是凭空 0
    assert vr.candidates == []


def test_official_echo_without_rate_is_marked_unusable():
    """v1.15.3:模型全不可用、回显的官方涨幅缺失 → 占位 0.0 + official_rate_unusable(payload 透 None)。"""
    eng = LiveMonitorEngine()
    cache = _cache()
    cache[CODE]["actual"]["rate"] = None
    with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=None):
        vr = eng.estimate_one(
            CODE, "纳指基金", cache, prices={}, bond_avg={}, max_price_date="20260508", is_overseas_keys=set(), has_position=True,
        )
    assert vr.est_source == "官方"
    assert vr.official_rate_unusable is True
    # 有官方涨幅时照旧回显,不打标记
    assert _run(None).official_rate_unusable is False


def test_legit_zero_fit_preserved():
    # 守门只剔非有限:合法平盘 0.0 仍是拟合候选(不能被当成缺失)
    vr = _run(0.0)
    _assert_finite_result(vr)
    assert vr.est_source.startswith("拟合")
    assert float(vr.est_rate) == 0.0


def test_ladder_exit_guard_catches_nonfinite_mean(caplog):
    # 阶梯出口守门:均值表里塞进 inf(可手改 cache)→ 不能成为 est_rate,退回官方 rate + 标签并告警
    eng = LiveMonitorEngine()
    strat = {"algo_id": "BOND", "anchor": "NONE", "desc": "债"}
    with caplog.at_level("WARNING"):
        rate, src, fx, pair, _fx_mode = eng._resolve_estimated_rate(
            "000001", strat, {}, prices={}, bond_avg={"000001": float("inf")}, is_overseas=False, nav_date="20260511",
            act={"rate": 0.25},
        )
    assert (rate, src, fx, pair) == (0.25, "官方", 0.0, None)
    assert any("非有限" in r.getMessage() for r in caplog.records)
    # 官方 rate 也非有限(D 批范围)→ 0.0 兜底,仍不带 inf 出去
    rate, src, _fx, _pair, _fx_mode = eng._resolve_estimated_rate(
        "000001", strat, {}, prices={}, bond_avg={"000001": float("nan")}, is_overseas=False, nav_date="20260511",
        act={"rate": float("inf")},
    )
    assert (rate, src) == (0.0, "官方")


def test_bond_average_uses_finite_mean(monkeypatch):
    # 三处残留裸均值之一:债券均值 —— 单值有限但和溢出 → None(不缓存假均值),正常值照算
    from core.engine import monitor as monitor_mod

    class _F:
        def __init__(self, rows):
            self.rows = rows

        def get_nav_raw(self, code, page_size=5):
            return self.rows

    monkeypatch.setattr(monitor_mod, "FETCHER", _F([{"JZZZL": "1e308"}, {"JZZZL": "1e308"}]))
    assert LiveMonitorEngine._compute_bond_averages(["000001"], {}) == {"000001": None} or \
        LiveMonitorEngine._compute_bond_averages(["000001"], {}).get("000001") is None
    monkeypatch.setattr(monitor_mod, "FETCHER", _F([{"JZZZL": "0.1"}, {"JZZZL": "0.3"}, {"JZZZL": "--"}]))
    assert LiveMonitorEngine._compute_bond_averages(["000001"], {})["000001"] == 0.2


def test_finite_mean_helper_semantics():
    assert finite_mean([1e308, 1e308]) is None
    assert finite_mean([0.1, 0.3]) == pytest.approx(0.2)
    assert finite_mean([]) is None
