#!/usr/bin/env python3
'v1.8.14 离线 replay:β 斜率回归(official ≈ α + β·est_raw)回测(纯读,零网络零写盘)。'
import argparse
import json
import sys
from pathlib import Path


try:
    _ROOT = Path(__file__).resolve().parent.parent
except NameError:
    _ROOT = Path.cwd()
sys.path.insert(0, str(_ROOT))

from core.quant_cache_store import read_cache_at  # noqa: E402
from core.safe_num import safe_finite  # noqa: E402
from core.valuation.constants import (  # noqa: E402
    _ERROR_OFFSET_CLAMP,
    _ERROR_OFFSET_MIN_SAMPLES,
    _ERROR_OFFSET_RECENT_N,
)

_BETA_LO, _BETA_HI = 0.0, 3.0
_VAR_EPS = 1e-6                  # 窗口 est 方差过小 → 斜率不可辨识,退化
_SHRINK_N0 = 8                   # 收缩强度:k = n/(n+N0),n=窗口样本数


def _xy_rows(history):
    """error_history → 按 (date, 原始下标) 升序的 [(date, x=est_raw, y=official)];

    x/y 任一缺失时用 diff(= x − y)反推另一个;都缺 → 跳过(返回 skipped 计数)。
    排序键 = date 字符串序 + 原始下标(稳定)。
    """
    if not isinstance(history, list):
        return [], 0
    rows, skipped = [], 0
    for idx, e in enumerate(history):
        if not isinstance(e, dict):
            skipped += 1
            continue

        def _f(v):
            # T43:有限 float 或 None(含 JSON 超大整数的 OverflowError)
            return safe_finite(v)

        x, y, d = _f(e.get("est_raw")), _f(e.get("official")), _f(e.get("diff"))
        if x is None and y is not None and d is not None:
            x = y + d
        if y is None and x is not None and d is not None:
            y = x - d
        if x is None or y is None:
            skipped += 1
            continue
        rows.append((str(e.get("date") or ""), idx, x, y))
    rows.sort(key=lambda t: (t[0], t[1]))
    return [(d, x, y) for d, _, x, y in rows], skipped


def _ols(pairs):
    """OLS official≈α+β·est。返回 (alpha, beta) 或 None(方差退化)。"""
    n = len(pairs)
    mx = sum(x for x, _ in pairs) / n
    my = sum(y for _, y in pairs) / n
    var = sum((x - mx) ** 2 for x, _ in pairs)
    if var < _VAR_EPS:
        return None
    beta = sum((x - mx) * (y - my) for x, y in pairs) / var
    return my - beta * mx, beta


def _legacy_offset(diffs):
    """现行 fallback offset:近 _ERROR_OFFSET_RECENT_N 条均值 clamp ±_ERROR_OFFSET_CLAMP;
    样本 < _ERROR_OFFSET_MIN_SAMPLES → 0。diffs 按时间升序传入,取尾部近窗。"""
    window = diffs[-_ERROR_OFFSET_RECENT_N:]
    if len(window) < _ERROR_OFFSET_MIN_SAMPLES:
        return 0.0
    mean = sum(window) / len(window)
    return max(-_ERROR_OFFSET_CLAMP, min(_ERROR_OFFSET_CLAMP, mean))


def replay_fund(history, *, window, min_fit):
    """单基金逐日重放。active 日 = 前缀样本 ≥ min_fit(β 可拟合,legacy 同日可比)。"""
    rows, skipped = _xy_rows(history)
    n = len(rows)
    if n <= min_fit:
        return None
    out_rows, betas = [], []
    fallback_days = 0
    for t in range(n):
        prefix = rows[:t]
        if len(prefix) < min_fit:
            continue
        _d, x_t, y_t = rows[t]
        diff_t = x_t - y_t
        legacy_res = diff_t - _legacy_offset([x - y for _, x, y in prefix])
        fit = _ols([(x, y) for _, x, y in prefix[-window:]])
        if fit is None or not (_BETA_LO <= fit[1] <= _BETA_HI):
            fallback_days += 1
            beta_res = beta_s_res = legacy_res
        else:
            alpha, beta = fit
            betas.append(beta)
            k = min(len(prefix), window) / (min(len(prefix), window) + _SHRINK_N0)
            alpha_s, beta_s = alpha * k, 1.0 + (beta - 1.0) * k
            beta_res = (alpha + beta * x_t) - y_t
            beta_s_res = (alpha_s + beta_s * x_t) - y_t
        out_rows.append({"raw": diff_t, "legacy": legacy_res, "beta": beta_res, "beta_s": beta_s_res})
    if not out_rows:
        return None

    def _mae(key):
        return sum(abs(r[key]) for r in out_rows) / len(out_rows)

    def _bias(key):
        return sum(r[key] for r in out_rows) / len(out_rows)

    betas.sort()
    return {
        "n_active": len(out_rows), "skipped_rows": skipped, "fallback_days": fallback_days,
        "median_beta": betas[len(betas) // 2] if betas else None,
        "raw_mae": _mae("raw"), "legacy_mae": _mae("legacy"), "legacy_bias": _bias("legacy"),
        "beta_mae": _mae("beta"), "beta_bias": _bias("beta"),
        "beta_s_mae": _mae("beta_s"), "beta_s_bias": _bias("beta_s"),
        "mae_gain": _mae("legacy") - _mae("beta"),
        "mae_gain_s": _mae("legacy") - _mae("beta_s"),
    }


def replay_cache(cache, *, window, min_fit, min_days):
    out = []
    for code, entry in cache.items():
        if str(code).startswith("_") or not isinstance(entry, dict):
            continue
        r = replay_fund(entry.get("error_history") or [], window=window, min_fit=min_fit)
        if r is None or r["n_active"] < min_days:
            continue
        r["code"] = code
        out.append(r)
    out.sort(key=lambda r: r["mae_gain"], reverse=True)
    return out


def main():
    parser = argparse.ArgumentParser(description="β 斜率回归离线回测(纯读)")
    parser.add_argument("--cache", default="data/quant_engine_cache.json", help="cache 路径(可指离线快照)")
    parser.add_argument("--window", type=int, default=20, help="OLS 拟合窗口(默认 20)")
    parser.add_argument("--min-fit", type=int, default=8, help="β 可拟合的最少前缀样本(默认 8)")
    parser.add_argument("--min-days", type=int, default=5, help="至少 N 个 active 日才入榜(默认 5)")
    parser.add_argument("--json", action="store_true", help="机器可读 JSON 输出")
    args = parser.parse_args()

    try:
        cache = read_cache_at(Path(args.cache))
    except (OSError, ValueError, RuntimeError) as exc:
        parser.error(f"cache 不可读或损坏: {exc}")
    rows = replay_cache(cache, window=args.window, min_fit=args.min_fit, min_days=args.min_days)
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=1))
        return
    print(f"== β 回归回测(official≈α+β·est,walk-forward;窗口 {args.window} / 起拟 {args.min_fit};单位 pp)==")
    print(f"legacy = 现行 offset(近{_ERROR_OFFSET_RECENT_N}均值 clamp ±{_ERROR_OFFSET_CLAMP});"
          f"beta_s = 向恒等收缩 k=n/(n+{_SHRINK_N0});退化日(var≈0 / β出[{_BETA_LO},{_BETA_HI}])回退 legacy")
    print("-" * 122)
    print(f"{'code':<8}{'活跃':>4}{'退化':>4}{'β中位':>7}{'raw MAE':>9}{'legacy':>8}{'beta':>8}"
          f"{'beta_s':>8}{'Δβ':>8}{'Δβ_s':>8}{'legacy bias':>12}{'beta bias':>10}")
    print("-" * 122)
    for r in rows:
        mb = f"{r['median_beta']:.2f}" if r["median_beta"] is not None else "--"
        print(f"{r['code']:<8}{r['n_active']:>4}{r['fallback_days']:>4}{mb:>7}"
              f"{r['raw_mae']:>9.3f}{r['legacy_mae']:>8.3f}{r['beta_mae']:>8.3f}{r['beta_s_mae']:>8.3f}"
              f"{r['mae_gain']:>+8.3f}{r['mae_gain_s']:>+8.3f}{r['legacy_bias']:>12.3f}{r['beta_bias']:>10.3f}")
    print("-" * 122)
    for key, label in (("mae_gain", "beta"), ("mae_gain_s", "beta_s")):
        better = sum(1 for r in rows if r[key] > 1e-9)
        worse = sum(1 for r in rows if r[key] < -1e-9)
        print(f"{label}:共 {len(rows)} 只 | 改善 {better} | 持平 {len(rows) - better - worse} | 变差 {worse}")


if __name__ == "__main__":
    main()
