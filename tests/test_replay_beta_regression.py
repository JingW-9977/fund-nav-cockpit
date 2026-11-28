"""scripts/replay_beta_regression.py 单测 —— β 斜率回归离线回测(纯函数层)。

不触盘不触网:只测 replay_fund 的核心性质:
- 完美线性关系(official = β·est + α)→ beta 线 MAE ≈ 0,显著优于 legacy(加法 offset 修不动斜率)
- est 方差退化 / β 出界 → 逐日回退 legacy(beta 线与 legacy 完全一致,fallback_days 计数)
- 只有 diff 的老行跳过;est_raw+diff 可反推 official(与全字段行为一致)
- 样本不足 → None
"""
import importlib.util
from pathlib import Path

# scripts/ 不是包,按路径加载模块
_SPEC = importlib.util.spec_from_file_location(
    "replay_beta_regression",
    Path(__file__).resolve().parents[1] / "scripts" / "replay_beta_regression.py",
)
rb = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(rb)


def _mk(dates_est_official):
    return [
        {"date": d, "est_raw": x, "official": y, "diff": round(x - y, 6), "source": "拟合(海外)"}
        for d, x, y in dates_est_official
    ]


def _series(beta, alpha, n=24):
    """est 在 ±2 间摆动,official = β·est + α(零噪声)。"""
    ests = [((i % 5) - 2) * 1.0 + 0.1 * (i % 3) for i in range(n)]
    return [(f"2026-06-{i + 1:02d}", e, beta * e + alpha) for i, e in enumerate(ests)]


class TestReplayBetaFund:
    def test_perfect_linear_beta_wins(self):
        hist = _mk(_series(beta=1.3, alpha=-0.2))
        r = rb.replay_fund(hist, window=20, min_fit=8)
        assert r is not None and r["n_active"] >= 10
        assert r["beta_mae"] < 0.02                       # OLS 精确还原关系
        assert r["legacy_mae"] > 0.15                     # 加法 offset 修不动斜率错配
        assert r["mae_gain"] > 0.1
        assert abs(r["median_beta"] - 1.3) < 0.05
        assert r["fallback_days"] == 0

    def test_degenerate_variance_falls_back_to_legacy(self):
        # est 恒定 → var≈0,β 不可辨识 → 全部 active 日回退 legacy
        rows = [(f"2026-06-{i + 1:02d}", 0.5, 0.9) for i in range(20)]
        r = rb.replay_fund(_mk(rows), window=20, min_fit=8)
        assert r is not None
        assert r["fallback_days"] == r["n_active"]
        assert r["median_beta"] is None
        assert r["beta_mae"] == r["legacy_mae"]
        assert abs(r["mae_gain"]) < 1e-12

    def test_diff_only_rows_skipped_and_reconstruction_works(self):
        # 前 4 行只有 diff(老 schema)→ 跳过;其余 est_raw+diff 反推 official,与全字段等价
        full = _mk(_series(beta=1.2, alpha=0.0))
        legacy_rows = [{"date": f"2026-05-{i + 1:02d}", "diff": 0.3} for i in range(4)]
        no_official = [
            {"date": e["date"], "est_raw": e["est_raw"], "diff": e["diff"], "source": e["source"]}
            for e in full
        ]
        r_full = rb.replay_fund(full, window=20, min_fit=8)
        r_recon = rb.replay_fund(legacy_rows + no_official, window=20, min_fit=8)
        assert r_recon is not None
        assert r_recon["skipped_rows"] == 4
        assert abs(r_full["beta_mae"] - r_recon["beta_mae"]) < 1e-9
        assert abs(r_full["legacy_mae"] - r_recon["legacy_mae"]) < 1e-9

    def test_insufficient_samples_returns_none(self):
        hist = _mk(_series(beta=1.1, alpha=0.0, n=8))
        assert rb.replay_fund(hist, window=20, min_fit=8) is None

    def test_out_of_range_beta_falls_back(self):
        # official 与 est 反号(β≈−1,出 [0,3])→ 守门回退 legacy,不硬外推
        rows = [(f"2026-06-{i + 1:02d}", e, -e) for i, e in
                enumerate([((i % 5) - 2) * 1.0 + 0.1 * (i % 3) for i in range(20)])]
        r = rb.replay_fund(_mk(rows), window=20, min_fit=8)
        assert r is not None
        assert r["fallback_days"] == r["n_active"]
        assert r["beta_mae"] == r["legacy_mae"]
