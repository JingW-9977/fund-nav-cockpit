#!/usr/bin/env python3

import argparse
import fcntl
import hashlib
import importlib.util
import json
import os
import logging
import math
import sys
import time
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

# 复用 Phase A 回放的取数/守门/前向纯函数(单文件脚本非包,按测试同款 importlib 装载)
_SPEC = importlib.util.spec_from_file_location(
    "replay_factor_pool", Path(__file__).resolve().parent / "replay_factor_pool.py",
)
rfp = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(rfp)

logger = logging.getLogger("factor_pool_shadow")

MODEL_NAME = "factor_pool"
FORMULA_VERSION = "factor_pool_mix_beta1_cny_v1"
V2_MODEL_NAME = "factor_pool_v2"
V2_FORMULA_VERSION = "factor_pool_mix_beta_multi_cny_v2"
DEFAULT_STORE = _ROOT / "data" / "factor_pool_shadow.json"
_ROW_CAP = 400          # 每基金账本行数上限(FIFO 裁旧)
_SCHEMA_VERSION = "1"


V1_WINDOW = 10
V1_MIN_SAMPLES = 5
V1_MIX_CAP = 0.6

# v2 预注册参数(首条 forward v2 证据前锁定):三条相关因子用更长训练窗；零截距即无 alpha。
# ridge 以 mean(X'X)+lambda*I 口径计算，随后做确定性的非负/逐腿/L1 投影。
V2_WINDOW = 60
V2_MIN_SAMPLES = 40
V2_RIDGE_LAMBDA = 0.1
V2_BETA_MIN = 0.0
V2_BETA_MAX = 2.0
V2_BETA_L1_CAP = 2.5
V2_INTERCEPT = 0.0

REQUEST_INTERVAL_SECONDS = 0.3
NAV_HISTORY_PAGES = 7
DEFAULT_REQUEST_BUDGET = 26

# v1 因子集合也在本脚本冻结；新增腿只能进新公式，不能原地改变既有 v1。
V1_FACTORS = {
    "soxx": ("SOXX费半", "qt", "usSOXX.OQ", "USDCNH"),
    "qqq": ("QQQ纳指100", "qt", "usQQQ.OQ", "USDCNH"),
    "hstech": ("恒生科技", "qt", "hkHSTECH", "HKDCNH"),
}
# 首版 v2 不新增网络腿：以同一组行业/区域输入验证真正的联合 beta，避免请求预算先膨胀。
V2_FACTORS = dict(V1_FACTORS)
V2_WATERMARK = "forward_watermark_v2"
MODEL_WATERMARKS = {
    MODEL_NAME: "forward_watermark",
    V2_MODEL_NAME: V2_WATERMARK,
}


def _stable_fingerprint(prefix, value):
    encoded = json.dumps(
        value, ensure_ascii=True, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    return f"{prefix}:{hashlib.sha256(encoded).hexdigest()}"


V2_FORMULA_PARAMS = {
    "window": V2_WINDOW,
    "min_samples": V2_MIN_SAMPLES,
    "ridge_lambda": V2_RIDGE_LAMBDA,
    "beta_min": V2_BETA_MIN,
    "beta_max": V2_BETA_MAX,
    "beta_l1_cap": V2_BETA_L1_CAP,
    "intercept": V2_INTERCEPT,
}
V2_BASKET_FINGERPRINT = _stable_fingerprint(
    "factor-basket-v1", sorted(V2_FACTORS),
)
V2_SOURCE_FINGERPRINT = _stable_fingerprint(
    "factor-source-v1",
    {
        key: {"source": source, "code": code, "fx_pair": fx_pair}
        for key, (_label, source, code, fx_pair) in V2_FACTORS.items()
    },
)


def forward_mix_estimates(pair_map, window, min_samples, cap):
    """逐净值日的严格前向 mix_beta1 估值。

    与 rfp.forward_replay 的 mix_beta1 分支完全同式,但返回估值本身(replay 只返误差):
    [(date, est, official, weights)],第 i 日的 trailing MAE / 权重只用 j<i 样本。
    暖机期(i < min_samples)与无可用 MAE 的日子跳过(与 replay 评估窗一致)。
    """
    keys = list(pair_map)
    if not keys:
        return []
    n = len(pair_map[keys[0]])
    out = []
    for i in range(min_samples, n):
        d, official, _ = pair_map[keys[0]][i]
        maes = {}
        for k in keys:
            m = rfp.trailing_mae(pair_map[k], i, window)
            if m is not None and len(pair_map[k][max(0, i - window):i]) >= min_samples:
                maes[k] = m
        if not maes:
            continue
        w = rfp.capped_weights(maes, cap)
        est = sum(w[k] * pair_map[k][i][2] for k in w)
        out.append((d, est, official, {k: round(v, 3) for k, v in w.items()}))
    return out


def _solve_linear_system(matrix, vector):
    """Partial-pivot Gaussian elimination for the tiny ridge system; None on dirty input."""
    n = len(vector)
    if n == 0 or len(matrix) != n or any(len(row) != n for row in matrix):
        return None
    augmented = []
    for row, value in zip(matrix, vector):
        try:
            values = [float(cell) for cell in row] + [float(value)]
        except (TypeError, ValueError, OverflowError):   # v1.10.21 T42:超大 JSON 整数 float() 抛 OverflowError
            return None
        if not all(math.isfinite(cell) for cell in values):
            return None
        augmented.append(values)
    for column in range(n):
        pivot = max(range(column, n), key=lambda idx: abs(augmented[idx][column]))
        if abs(augmented[pivot][column]) <= 1e-12:
            return None
        augmented[column], augmented[pivot] = augmented[pivot], augmented[column]
        pivot_value = augmented[column][column]
        for cell in range(column, n + 1):
            augmented[column][cell] /= pivot_value
        for row in range(n):
            if row == column:
                continue
            scale = augmented[row][column]
            for cell in range(column, n + 1):
                augmented[row][cell] -= scale * augmented[column][cell]
    solution = [augmented[row][n] for row in range(n)]
    return solution if all(math.isfinite(value) for value in solution) else None


def rolling_multifactor_betas(
    pair_map,
    i,
    *,
    window=V2_WINDOW,
    min_samples=V2_MIN_SAMPLES,
    ridge_lambda=V2_RIDGE_LAMBDA,
    beta_min=V2_BETA_MIN,
    beta_max=V2_BETA_MAX,
    beta_l1_cap=V2_BETA_L1_CAP,
):
    """Strict-forward zero-intercept multivariate ridge beta with deterministic projection.

    All training rows are ``j < i``.  ``pair_map`` must already be on one common target-date
    grid (``rfp.build_common_pairs``); disagreement is rejected instead of silently mixing days.
    """
    keys = list(pair_map)
    if not keys or min_samples <= 0 or window < min_samples or ridge_lambda <= 0:
        return None
    if beta_min < 0 or beta_max < beta_min or beta_l1_cap <= 0:
        return None
    start = max(0, i - window)
    if i - start < min_samples:
        return None
    reference = pair_map[keys[0]]
    if i >= len(reference):
        return None
    gram = [[0.0 for _ in keys] for _ in keys]
    cross = [0.0 for _ in keys]
    count = 0
    for row_index in range(start, i):
        date_s, official, _ = reference[row_index]
        features = []
        try:
            for key in keys:
                other_date, other_official, factor_return = pair_map[key][row_index]
                if other_date != date_s or abs(float(other_official) - float(official)) > 1e-9:
                    return None
                features.append(float(factor_return))
            y = float(official)
        except (IndexError, TypeError, ValueError, OverflowError):   # T42:同上
            return None
        if not math.isfinite(y) or not all(math.isfinite(value) for value in features):
            return None
        count += 1
        for left, x_left in enumerate(features):
            cross[left] += x_left * y
            for right, x_right in enumerate(features):
                gram[left][right] += x_left * x_right
    if count < min_samples:
        return None
    for left in range(len(keys)):
        cross[left] /= count
        for right in range(len(keys)):
            gram[left][right] /= count
        gram[left][left] += ridge_lambda
    solved = _solve_linear_system(gram, cross)
    if solved is None:
        return None
    projected = [max(beta_min, min(value, beta_max)) for value in solved]
    total = sum(projected)
    if total > beta_l1_cap:
        scale = beta_l1_cap / total
        projected = [value * scale for value in projected]
    return dict(zip(keys, projected))


def forward_multifactor_estimates(pair_map):
    """v2 estimates using only prior target dates to fit each day's joint beta vector."""
    keys = list(pair_map)
    if not keys:
        return []
    reference = pair_map[keys[0]]
    if any(len(pair_map[key]) != len(reference) for key in keys):
        return []
    out = []
    for i in range(V2_MIN_SAMPLES, len(reference)):
        betas = rolling_multifactor_betas(pair_map, i)
        if betas is None:
            continue
        date_s, official, _ = reference[i]
        try:
            current = {}
            for key in keys:
                other_date, other_official, factor_return = pair_map[key][i]
                if other_date != date_s or abs(float(other_official) - float(official)) > 1e-9:
                    current = {}
                    break
                current[key] = float(factor_return)
            official = float(official)
        except (IndexError, TypeError, ValueError, OverflowError):   # T42:同上
            continue
        if (
            set(current) != set(keys)
            or not math.isfinite(official)
            or not all(math.isfinite(value) for value in current.values())
        ):
            continue
        estimate = sum(betas[key] * current[key] for key in keys)
        if not math.isfinite(estimate):
            continue
        out.append((date_s, estimate, official, betas))
    return out


def _to_row(
    d,
    est,
    official,
    coefficients,
    recorded_at,
    backfill,
    *,
    model_name=MODEL_NAME,
):
    if model_name not in MODEL_WATERMARKS:
        raise ValueError(f"unregistered factor model: {model_name}")
    is_v2 = model_name == V2_MODEL_NAME
    row = {
        "date": d,
        "est": round(est, 4),
        "official": official,
        "diff": round(est - official, 4),
        "formula_version": V2_FORMULA_VERSION if is_v2 else FORMULA_VERSION,
        "mode": "same",
        "recorded_at": recorded_at or date.today().isoformat(),
    }
    if is_v2:
        row.update({
            "betas": {key: round(value, 6) for key, value in coefficients.items()},
            "factor_keys": list(V2_FACTORS),
            "formula_params": dict(V2_FORMULA_PARAMS),
            "basket_fingerprint": V2_BASKET_FINGERPRINT,
            "source_fingerprint": V2_SOURCE_FINGERPRINT,
            "candidate_identity": f"factor_pool:{V2_FORMULA_VERSION}",
        })
    else:
        # Preserve the established v1 row shape and numeric output exactly.
        row["weights"] = coefficients
    if backfill:
        row["backfill"] = True
    return row


def plan_fund(
    entry,
    estimates,
    *,
    known_max_date=None,
    backfill=False,
    recorded_at=None,
    model_name=MODEL_NAME,
):
    """按水位规划单基金待追加行(codex round-1 P1:防首跑把历史记成真前向)。

    水位 forward_watermark = 「立水位时刻已公开可见的最新官净日」:
    - 首跑(无水位、非 backfill):**不记任何样本**,水位锚到
      max(最新可配对估值日, known_max_date=首跑时已知的最新官净日)——
      codex round-2 P1:因子源允许滞后(STALE_DAYS 日历日),官净领先可配对日时,
      只按估值日立水位会让因子补齐后把「首跑前已可见」的官净日记成真前向;
    - 稳态:只收「date > 水位」的新净值日;水位只随**可配对估值日**推进,刻意不吃
      known_max_date —— 首跑之后出现的官净都是 out-of-sample,因子滞后期间先推水位
      会把这些合法样本永久跳掉(晚记不失真:估值输入是历史收盘,何时算都一样);
    - --backfill:显式全量补(row 打 backfill=true 分层);水位同样锚到 known_max_date,
      滞后配对日之后由再次 --backfill 以打标行收割,不混入真前向。
    返回 (rows, new_watermark, note);date 与账本已有行去重。
    """
    if model_name not in MODEL_WATERMARKS:
        raise ValueError(f"unregistered factor model: {model_name}")
    watermark_key = MODEL_WATERMARKS[model_name]
    table = entry.get(model_name)
    existing = {r.get("date") for r in table if isinstance(r, dict)} \
        if isinstance(table, list) else set()
    watermark = entry.get(watermark_key)
    est_dates = [d for d, _, _, _ in estimates]
    max_date = max(est_dates) if est_dates else None
    if backfill:
        rows = [_to_row(d, est, off, w, recorded_at, True, model_name=model_name)
                for d, est, off, w in estimates if d not in existing]
        new_wm = max(filter(None, [watermark, max_date, known_max_date]), default=None)
        return rows, new_wm, f"backfill {len(rows)} 行(水位 → {new_wm})"
    if watermark is None:
        new_wm = max(filter(None, [max_date, known_max_date]), default=None)
        return [], new_wm, (
            f"首跑立水位 {new_wm}(可配对至 {max_date} / 已知官净至 {known_max_date}),"
            "不记样本(真前向从下个净值日起算)")
    rows = [_to_row(d, est, off, w, recorded_at, False, model_name=model_name)
            for d, est, off, w in estimates if d > watermark and d not in existing]
    new_wm = max(filter(None, [watermark, max_date]), default=watermark)
    return rows, new_wm, f"新增 {len(rows)} 行(水位 {watermark} → {new_wm})"


def merge_store(store, code, new_rows, *, cap=_ROW_CAP, model_name=MODEL_NAME):
    """把新行并入账本(按 date 排序去重,FIFO 裁到 cap)。返回实际新增条数。"""
    entry = store.setdefault(code, {})
    table = entry.get(model_name)
    if not isinstance(table, list):
        table = []
    seen = {r.get("date") for r in table if isinstance(r, dict)}
    added = [r for r in new_rows if r["date"] not in seen]
    table = sorted(table + added, key=lambda r: r.get("date") or "")
    entry[model_name] = table[-cap:]
    return len(added)


@contextmanager
def _store_lock(store_path: Path):
    """flock 文件锁(锁旁路 .lock 文件,不锁数据文件本身,避免截断竞态)。"""
    lock_path = store_path.with_suffix(store_path.suffix + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


class StoreError(RuntimeError):
    """账本文件异常(损坏/类型错/不可读)—— 必须显式失败,绝不静默当空表覆盖。"""


def _load_store(store_path: Path) -> dict:
    """读账本。仅「文件不存在」视为空表;损坏/类型错/读失败一律 StoreError
    (codex round-1 P1:原实现吞异常返 {},execute 会整文件覆盖丢长期样本)。"""
    try:
        raw = json.loads(store_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as e:
        raise StoreError(f"账本 {store_path} 不可读/损坏,拒绝覆盖:{e}") from e
    if not isinstance(raw, dict):
        raise StoreError(f"账本 {store_path} 顶层不是 dict(实为 {type(raw).__name__}),拒绝覆盖")
    return raw


def _dump_store(store_path: Path, store: dict) -> None:
    store["_version"] = _SCHEMA_VERSION
    tmp = store_path.with_suffix(store_path.suffix + ".tmp")
    # 先 fsync 再 rename:掉电后不留空/半截账本(否则下次 _load_store 报损坏、采样持续停摆)。
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps(store, ensure_ascii=False, indent=1))
        fh.flush()
        os.fsync(fh.fileno())
    tmp.replace(store_path)


def apply_to_store(
    store_path,
    per_code_estimates,
    *,
    execute,
    backfill=False,
    recorded_at=None,
    cap=_ROW_CAP,
    model_name=MODEL_NAME,
):
    """落账阶段(与取数阶段分离,锁内零网络)。

    per_code_estimates:{code: (estimates, known_max_date)} —— known_max_date 为取数
    时刻已知的最新官净日(codex round-2 P1:首跑水位必须锚到它,不能只看可配对估值日)。
    dry-run:**无锁只读**规划并打印 —— 不 mkdir、不建 .lock、不写任何文件
    (codex round-1 P2:原实现无条件进锁,dry-run 留 0 字节 .lock 违反契约);
    execute:短锁内重读账本(拿并发下最新状态)→ plan_fund → merge → 推水位 → 原子写。
    返回 {code: 本轮规划新增行数}。账本异常抛 StoreError,原文件不动。
    """
    if model_name not in MODEL_WATERMARKS:
        raise StoreError(f"未注册的因子模型 {model_name},拒绝写账本")
    watermark_key = MODEL_WATERMARKS[model_name]

    def _plan_and_log(store):
        plans = {}
        for code, (estimates, known_max) in per_code_estimates.items():
            entry = store.get(code) or {}
            if not isinstance(entry, dict):
                raise StoreError(f"账本基金条目 {code} 不是 dict,拒绝覆盖")
            rows, new_wm, note = plan_fund(
                entry,
                estimates,
                known_max_date=known_max,
                backfill=backfill,
                recorded_at=recorded_at,
                model_name=model_name,
            )
            for r in rows:
                coefficients = r.get("betas") if model_name == V2_MODEL_NAME else r.get("weights")
                logger.info(
                    "  + %s/%s %s est=%+.4f official=%+.4f diff=%+.4f coef=%s%s",
                    code,
                    model_name,
                    r["date"],
                    r["est"],
                    r["official"],
                    r["diff"],
                    coefficients,
                    "(backfill)" if r.get("backfill") else "",
                )
            logger.info("  = %s/%s %s", code, model_name, note)
            plans[code] = (rows, new_wm)
        return plans

    if not execute:
        plans = _plan_and_log(_load_store(store_path))
        logger.info("DRY-RUN 结束(不写盘);--execute 才落账")
        return {c: len(r) for c, (r, _) in plans.items()}

    with _store_lock(store_path):
        store = _load_store(store_path)
        plans = _plan_and_log(store)
        total = 0
        for code, (rows, new_wm) in plans.items():
            if rows:
                total += merge_store(store, code, rows, cap=cap, model_name=model_name)
            if new_wm is not None:
                store.setdefault(code, {})[watermark_key] = new_wm
        _dump_store(store_path, store)
        logger.info("✓ 已写账本:%s 新增 %d 行 → %s", model_name, total, store_path)
        return {c: len(r) for c, (r, _) in plans.items()}


def request_budget(fund_codes):
    """Return the maximum real HTTP request count for the shared input universe."""
    factors = list(V1_FACTORS.values()) + list(V2_FACTORS.values())
    factor_requests = len({(source, code, fx_pair) for _, source, code, fx_pair in factors})
    fx_requests = len({fx_pair for *_, fx_pair in factors if fx_pair})
    nav_requests = len(dict.fromkeys(fund_codes)) * NAV_HISTORY_PAGES
    return {
        "factor": factor_requests,
        "fx": fx_requests,
        "nav_pages": nav_requests,
        "total": factor_requests + fx_requests + nav_requests,
    }


def fetch_nav_history(code, *, fetcher):
    """Fetch only the locked 140-row horizon; partial pages fail closed."""
    return fetcher.get_nav_full(
        code,
        max_pages=NAV_HISTORY_PAGES,
        require_complete=True,
    )


def main() -> int:
    ap = argparse.ArgumentParser(
        description="因子池影子账本采样(Phase B);默认 dry-run。")
    ap.add_argument("--funds", default=",".join(rfp.DEFAULT_FUNDS))
    ap.add_argument("--execute", action="store_true",
                    help="真写账本(默认 dry-run 只打印不写)")
    ap.add_argument("--backfill", action="store_true",
                    help="显式补锁定140行输入窗内历史(row 标 backfill=true;不计forward)")
    ap.add_argument("--store", type=Path, default=DEFAULT_STORE)
    ap.add_argument("--min-common", type=int, default=rfp.MIN_COMMON_POINTS)
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    fresh_floor = (date.today() - timedelta(days=rfp.STALE_DAYS)).isoformat()
    mode = "EXECUTE(写账本)" if args.execute else "DRY-RUN(不写盘)"
    logger.info("因子池影子采样 | 模式=%s | store=%s | backfill=%s",
                mode, args.store, args.backfill)

    try:
        fund_codes = list(dict.fromkeys(
            code.strip() for code in args.funds.split(",") if code.strip()
        ))
        if not fund_codes:
            raise rfp.DataSourceError("基金列表为空,拒绝空跑或写入空账本")
        budget = request_budget(fund_codes)
        if budget["total"] > DEFAULT_REQUEST_BUDGET:
            raise rfp.DataSourceError(
                f"请求预算 {budget['total']} 超预注册上限 {DEFAULT_REQUEST_BUDGET};"
                "新增基金/行情腿前须另行评审预算与限流")
        logger.info(
            "HTTP 请求上限=%s(因子=%s/FX=%s/官净分页=%s),基金级间隔=%.1fs;v1/v2 共享输入",
            budget["total"],
            budget["factor"],
            budget["fx"],
            budget["nav_pages"],
            REQUEST_INTERVAL_SECONDS,
        )

        factor_cny_by_source = {}
        fx_cache = {}
        registered_specs = list(V1_FACTORS.values()) + list(V2_FACTORS.values())
        for label, source, qcode, fx_pair in registered_specs:
            source_key = (source, qcode, fx_pair)
            if source_key in factor_cny_by_source:
                continue
            closes = rfp.fetch_qt_kline(qcode) if source == "qt" else []
            time.sleep(REQUEST_INTERVAL_SECONDS)
            rfp.validate_points(f"因子 {label}", closes, rfp.MIN_FACTOR_POINTS)
            rfp.validate_fresh(f"因子 {label}", [d for d, _ in closes], fresh_floor)
            fx_rets = None
            if fx_pair:
                if fx_pair not in fx_cache:
                    fx_kline = rfp.fetch_sina_fx_kline(fx_pair)
                    time.sleep(REQUEST_INTERVAL_SECONDS)
                    rfp.validate_points(f"FX {fx_pair}", fx_kline, rfp.MIN_FX_POINTS)
                    rfp.validate_fresh(f"FX {fx_pair}", [d for d, _ in fx_kline], fresh_floor)
                    fx_cache[fx_pair] = rfp.to_returns(fx_kline)
                fx_rets = fx_cache[fx_pair]
            idx_rets = rfp.to_returns(closes)
            missing, total = rfp.fx_missing_stats(idx_rets, fx_rets)
            if total and missing / total > rfp.MAX_FX_MISSING_RATIO:
                raise rfp.DataSourceError(
                    f"因子 {label} 缺同日 FX 比例 {missing}/{total} 超上限")
            factor_cny_by_source[source_key] = rfp.cny_returns(idx_rets, fx_rets)

        def _factor_map(specs):
            return {
                key: factor_cny_by_source[(source, qcode, fx_pair)]
                for key, (_label, source, qcode, fx_pair) in specs.items()
            }

        factor_cny_v1 = _factor_map(V1_FACTORS)
        factor_cny_v2 = _factor_map(V2_FACTORS)

        # 取数阶段(网络):与落账阶段严格分离,锁内零网络。
        per_code_v1 = {}
        per_code_v2 = {}
        with rfp.bounded_shadow_nav_fetcher() as nav_fetcher:
            for code in fund_codes:
                nav = rfp.nav_records_to_series(
                    fetch_nav_history(code, fetcher=nav_fetcher),
                )
                time.sleep(REQUEST_INTERVAL_SECONDS)
                rfp.validate_points(f"官净 {code}", nav, rfp.MIN_NAV_POINTS)
                rfp.validate_fresh(f"官净 {code}", [d for d, _ in nav], fresh_floor)
                rfp.validate_max_gap(f"官净 {code}", [d for d, _ in nav],
                                     rfp.MAX_NAV_GAP_DAYS)
                pair_map_v1 = rfp.build_common_pairs(nav, factor_cny_v1, "same")
                pair_map_v2 = rfp.build_common_pairs(nav, factor_cny_v2, "same")
                for formula, pair_map in (
                    (FORMULA_VERSION, pair_map_v1),
                    (V2_FORMULA_VERSION, pair_map_v2),
                ):
                    any_pairs = next(iter(pair_map.values()), [])
                    if len(any_pairs) < args.min_common:
                        raise rfp.DataSourceError(
                            f"官净 {code}/{formula} 共同回放样本不足:"
                            f"{len(any_pairs)} < {args.min_common}")
                # known_max = 本轮取数时已知的最新官净日(nav 已过守门非空)——
                # 首跑水位锚点,防因子滞后期把已可见官净日记成真前向(codex round-2 P1)。
                per_code_v1[code] = (
                    forward_mix_estimates(
                        pair_map_v1, V1_WINDOW, V1_MIN_SAMPLES, V1_MIX_CAP,
                    ),
                    nav[-1][0],
                )
                per_code_v2[code] = (
                    forward_multifactor_estimates(pair_map_v2), nav[-1][0],
                )

        apply_to_store(
            args.store,
            per_code_v1,
            execute=args.execute,
            backfill=args.backfill,
        )
        apply_to_store(
            args.store,
            per_code_v2,
            execute=args.execute,
            backfill=args.backfill,
            model_name=V2_MODEL_NAME,
        )
    except rfp.DataSourceError as e:
        print(f"✗ 数据源守门失败:{e}", file=sys.stderr)
        return 2
    except StoreError as e:
        print(f"✗ 账本守门失败:{e}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
