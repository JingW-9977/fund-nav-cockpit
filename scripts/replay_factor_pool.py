#!/usr/bin/env python3

import argparse
import http.client
import json
import math
import sys
import time
import urllib.request
from bisect import bisect_left, bisect_right
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.safe_num import safe_finite  # noqa: E402


WINDOW_DEFAULT = 10
MIN_SAMPLES_DEFAULT = 5
BETA_CLAMP = (0.5, 5.0)
SHRINK_LAMBDA_DEFAULT = 0.5
MIX_CAP_DEFAULT = 0.6
_EPS = 1e-6

# 数据源守门(codex P1:取数失败必须显式非零退出,不许静默降级成"有效结果")
MIN_FACTOR_POINTS = 120     # 因子日线最少 session 数(qt 残页只回 1~2 行即触发)
MIN_FX_POINTS = 120         # FX 日线最少点数(新浪整体返回空/残即触发)
MIN_NAV_POINTS = 40         # 官净最少条数
MAX_FX_MISSING_RATIO = 0.2  # 因子 session 缺同日 FX 的比例上限(cny_returns 缺日按 0 兜)
NAV_GAP_TAIL = 320          # 官净断档检查只看最近 N 条(回放窗所在段,避免误伤远古停牌)
MAX_NAV_GAP_DAYS = 20       # 最近段相邻官净日历间隔上限(get_nav_full 残页会造成中段断档)
STALE_DAYS = 8              # 各序列最新日期距今日历天数上限(周末 + 假日余量)
MIN_COMMON_POINTS = 120     # 对齐后共同回放样本量下限(codex round-2:官净只残取最新两页时
                            # 连续 + 新鲜 + 无断档三闸全过、但共同日仅 ~39,须在配对产出后拦;
                            # 年轻基金确需放宽时用 --min-common 显式降,不静默)

# 因子池:key → (展示名, 数据源, 代码, CNY 换算用 FX 对;None = 无需换算)
FACTORS = {
    "soxx": ("SOXX费半", "qt", "usSOXX.OQ", "USDCNH"),
    "qqq": ("QQQ纳指100", "qt", "usQQQ.OQ", "USDCNH"),
    "hstech": ("恒生科技", "qt", "hkHSTECH", "HKDCNH"),
}
DEFAULT_FUNDS = ("017730", "270023", "018229")


class DataSourceError(RuntimeError):
    """数据源取数/校验失败:main 捕获后 stderr 报错并以退出码 2 结束,绝不静默出"结果"。"""


# ── 取数层(网络;单测覆盖 URL 白名单与解析/校验纯函数,不覆盖真实请求)──────
_ALLOWED_HOSTS = {"web.ifzq.gtimg.cn", "vip.stock.finance.sina.com.cn"}


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Keep each shadow factor/FX fetch to one real HTTP attempt."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def _http_text(url):
    """白名单 HTTPS GET；不重试、不跟随重定向，失败由上层 fail-closed。"""
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in _ALLOWED_HOSTS:
        raise DataSourceError(f"非白名单 URL,拒绝请求: {url}")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    # B310 抑制理由:上方已强制 https scheme + 固定主机白名单,无 scheme/host 注入面。
    try:
        with _NO_REDIRECT_OPENER.open(req, timeout=15) as resp:  # nosec B310
            return resp.read().decode("utf-8", "replace")
    # Connect/open failures are OSError (including URLError/TimeoutError); a response can
    # still fail while reading its body with IncompleteRead/RemoteDisconnected.
    except (OSError, http.client.HTTPException) as exc:
        raise DataSourceError(f"公开数据请求失败:{parsed.hostname}") from exc


def _http_json(url):
    try:
        payload = json.loads(_http_text(url))
    except (json.JSONDecodeError, TypeError) as exc:
        raise DataSourceError("公开数据响应不是有效 JSON") from exc
    if not isinstance(payload, dict):
        raise DataSourceError("公开数据 JSON 顶层类型错误")
    return payload


def fetch_qt_kline(code, count=320):
    """qt 日线 → [(date, close)],升序。指数/美股 ETF 需带市场后缀(usSOXX.OQ 型)。"""
    data = _http_json(
        "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param="
        f"{code},day,,,{count},qfq")
    node = (data.get("data") or {}).get(code) or {}
    rows = node.get("qfqday") or node.get("day") or []
    out = []
    for r in rows:
        if len(r) < 3:
            continue
        # T43:收盘价非有限 / 超大整数 → 丢该行,点数 / 断档守门在下游按 DataSourceError 处理
        close = safe_finite(r[2])
        if close is None:
            continue
        out.append((r[0], close))
    return out


_SINA_FX_SYMBOLS = {"USDCNH": "fx_susdcnh", "HKDCNH": "fx_shkdcnh"}


def parse_sina_fx(payload):
    """新浪 forex 日线 JSONP → [(date, close)]。行格式 date,open,low,high,close,;
    脏行(字段不足 / 非数字)跳过。"""
    start, end = payload.find('("'), payload.rfind('")')
    if start < 0 or end <= start:
        return []
    out = []
    for row in payload[start + 2:end].split("|"):
        parts = row.split(",")
        if len(parts) < 5:
            continue
        try:
            out.append((parts[0], float(parts[4])))
        except (TypeError, ValueError):
            continue
    return out


def fetch_sina_fx_kline(pair):
    """新浪 FX 日线(2014 至今全史)→ [(date, close)]。东财 push2his 在本机代理网络下
    限流不稳(2026-07-22 实测:两次成功后整域拒答),故 FX 历史源用新浪。"""
    symbol = _SINA_FX_SYMBOLS[pair]
    url = ("https://vip.stock.finance.sina.com.cn/forex/api/jsonp.php/var_t/"
           f"NewForexService.getDayKLine?symbol={symbol}")
    return parse_sina_fx(_http_text(url))


def fetch_fund_nav(code):
    """官方净值史(lsjz 全量翻页)→ 原始 records。惰性 import,单测不触发 FETCHER 构造。"""
    from core.data import FETCHER
    return FETCHER.get_nav_full(code)


@contextmanager
def bounded_shadow_nav_fetcher():
    'Yield an isolated NAV fetcher with zero retries and redirects disabled.。'
    import requests

    from core.data import DataFetcher

    class _NoRedirectSession(requests.Session):
        def get(self, url, **kwargs):
            kwargs["allow_redirects"] = False
            return super().get(url, **kwargs)

    session = _NoRedirectSession()
    fetcher = DataFetcher()
    fetcher.session = session
    # v1.10.16(T37):运行时 get_nav_full 判残缺会顺序重抓坏页;影子预算按真实 HTTP 次数硬计,
    # 这里关掉重抓,坏页仍 fail-closed 等下一轮。
    fetcher.nav_refetch_pages = False
    try:
        yield fetcher
    finally:
        session.close()


# ── 纯函数层(单测覆盖)───────────────────────────────────────────────
def nav_records_to_series(records):
    """lsjz records → [(date, rate_pct)] 升序;跳过空涨幅,同日重复保留最后一次出现。"""
    by_date = {}
    for rec in records or []:
        if not isinstance(rec, dict):
            continue
        d, rate = rec.get("FSRQ"), rec.get("JZZZL")
        if not d or rate in (None, "", "--"):
            continue
        parsed = safe_finite(rate)
        if parsed is None:
            continue
        by_date[d] = parsed
    return sorted(by_date.items())


def to_returns(closes):
    """[(date, close)] → {date: pct_change}(相邻交易日;首日无前收不出值)。"""
    seq = sorted({d: c for d, c in closes if c > 0}.items())
    out = {}
    for i in range(1, len(seq)):
        (_, prev), (d, cur) = seq[i - 1], seq[i]
        out[d] = (cur / prev - 1) * 100
    return out


def cny_returns(idx_rets, fx_rets):
    """指数涨幅按同日 FX 乘性合成 CNY 口径;FX 当日缺数按 0 处理(CNH 假日错位,记 0 不弃样本)。"""
    if fx_rets is None:
        return dict(idx_rets)
    out = {}
    for d, r in idx_rets.items():
        f = fx_rets.get(d, 0.0)
        out[d] = ((1 + r / 100) * (1 + f / 100) - 1) * 100
    return out


def align(nav_series, factor_rets, mode):
    """净值日 ↔ 因子 session 窗口复利配对 → [(nav_date, nav_rate, factor_ret)]。

    与主系统「session → nav_date → 碰撞复利」契约一致(codex P1):相邻净值日之间的
    **全部**因子 session 复利合成 —— 长假多场不丢、next 不重复用同场,窗口两两不相交:
      same:净值日 d_i 吸收 (d_{i-1}, d_i] 的 session(行情当日入净值);
      next:净值日 d_i 吸收 [d_{i-1}, d_i) 的 session(行情次日入净值)。
    弃样本:首个净值日(无前界)、窗口内无 session(共同日期原则)、窗口前界早于因子
    覆盖起点(否则首个入覆盖样本会把因子全史复利进一天,幅度爆炸)。
    """
    if mode not in ("same", "next"):
        raise ValueError(f"unknown mode: {mode}")
    fdates = sorted(factor_rets)
    out = []
    if not fdates:
        return out
    for j in range(1, len(nav_series)):
        (prev_d, _), (d, rate) = nav_series[j - 1], nav_series[j]
        if prev_d < fdates[0]:
            continue
        if mode == "same":
            lo, hi = bisect_right(fdates, prev_d), bisect_right(fdates, d)
        else:
            lo, hi = bisect_left(fdates, prev_d), bisect_left(fdates, d)
        window = fdates[lo:hi]
        if not window:
            continue
        acc = 1.0
        for s in window:
            acc *= 1 + factor_rets[s] / 100
        out.append((d, rate, (acc - 1) * 100))
    return out


def fx_missing_stats(idx_rets, fx_rets):
    """因子 session 中缺同日 FX 的 (缺数, 总数)。cny_returns 对缺日按 0 兜,比例由守门约束。"""
    total = len(idx_rets)
    if fx_rets is None or not total:
        return 0, total
    missing = sum(1 for d in idx_rets if d not in fx_rets)
    return missing, total


def validate_points(label, seq, min_points):
    """最小点数守门:qt 残页(1~2 行)/ 新浪返回空 / lsjz 残取都在这里拦下。"""
    n = len(seq)
    if n < min_points:
        raise DataSourceError(f"{label} 点数不足:{n} < {min_points}(源残缺或被限流)")


def validate_fresh(label, dates, min_last_date):
    """新鲜度守门:序列最新日期不得早于 min_last_date(YYYY-MM-DD)。"""
    last = max(dates) if dates else None
    if last is None or last < min_last_date:
        raise DataSourceError(f"{label} 数据过旧:最新 {last} < 要求 {min_last_date}")


def validate_max_gap(label, dates, max_gap_days, tail=NAV_GAP_TAIL):
    """断档守门:最近 tail 条内相邻日期日历间隔超限即报错(get_nav_full 残页的中段断档)。"""
    ds = sorted(dates)[-tail:]
    for a, b in zip(ds, ds[1:]):
        gap = (date.fromisoformat(b) - date.fromisoformat(a)).days
        if gap > max_gap_days:
            raise DataSourceError(
                f"{label} 断档:{a} → {b} 间隔 {gap} 天 > {max_gap_days}(残页或长停牌,须人工确认)")


def rolling_beta(pairs, i, window, min_samples, lam):

    hist = pairs[max(0, i - window):i]
    if len(hist) < min_samples:
        return None, None
    denom = sum(x * x for _, _, x in hist)
    if denom <= 0:
        return None, None
    beta = sum(x * y for _, y, x in hist) / denom
    if not math.isfinite(beta) or beta <= 0:
        return None, None
    raw = max(BETA_CLAMP[0], min(beta, BETA_CLAMP[1]))
    return raw, 1 + lam * (raw - 1)


def trailing_mae(pairs, i, window):
    """pairs[j](j < i)最近 window 条的 |official − factor| 均值;无样本 → None。"""
    hist = pairs[max(0, i - window):i]
    if not hist:
        return None
    return sum(abs(y - x) for _, y, x in hist) / len(hist)


def capped_weights(maes, cap):
    """非负权重 ∝ 1/(MAE+eps),单因子上限 cap,和为 1。cap·K < 1 不可行 → 等权。"""
    keys = list(maes)
    if not keys:
        return {}
    if cap * len(keys) < 1 - 1e-9:
        return {k: 1 / len(keys) for k in keys}
    w = {k: 1 / (maes[k] + _EPS) for k in keys}
    for _ in range(len(keys) + 1):
        total = sum(w.values())
        w = {k: v / total for k, v in w.items()}
        over = {k for k, v in w.items() if v > cap + 1e-12}
        if not over:
            return w
        free = [k for k in keys if k not in over]
        spare = 1 - cap * len(over)
        free_total = sum(w[k] for k in free)
        w = {k: (cap if k in over else w[k] / free_total * spare) for k in keys}
    return w


def forward_replay(pair_map, window, min_samples, lam, cap):
    """多因子严格前向回放。pair_map:factor_key → [(date, official, factor_ret)](各因子已按
    同一净值日集对齐,长度一致、date 一一对应 —— build_common_pairs 保证)。

    返回各策略 forward 误差表 {strategy: [(date, err)]} 与逐日选择明细。评估窗从第
    min_samples 个净值日起(暖机期各策略都不打分,保证同窗可比)。
    """
    keys = list(pair_map)
    if not keys:
        return {}, []
    n = len(pair_map[keys[0]])
    errors = {s: [] for s in (
        "dyn_beta1", "dyn_beta_raw", "dyn_beta_shrunk", "mix_beta1", "zero")}
    for k in keys:
        errors[f"fixed_{k}"] = []
    detail = []
    for i in range(min_samples, n):
        date, official, _ = pair_map[keys[0]][i]
        maes = {}
        for k in keys:
            m = trailing_mae(pair_map[k], i, window)
            if m is not None and len(pair_map[k][max(0, i - window):i]) >= min_samples:
                maes[k] = m
        for k in keys:
            errors[f"fixed_{k}"].append((date, abs(official - pair_map[k][i][2])))
        errors["zero"].append((date, abs(official)))
        if not maes:
            continue
        chosen = min(maes, key=lambda k: (maes[k], keys.index(k)))
        x = pair_map[chosen][i][2]
        raw, shrunk = rolling_beta(pair_map[chosen], i, window, min_samples, lam)
        errors["dyn_beta1"].append((date, abs(official - x)))
        errors["dyn_beta_raw"].append((date, abs(official - (raw if raw else 1) * x)))
        errors["dyn_beta_shrunk"].append(
            (date, abs(official - (shrunk if shrunk else 1) * x)))
        w = capped_weights(maes, cap)
        mix = sum(w[k] * pair_map[k][i][2] for k in w)
        errors["mix_beta1"].append((date, abs(official - mix)))
        detail.append({"date": date, "chosen": chosen, "beta_raw": raw,
                       "weights": {k: round(v, 3) for k, v in w.items()}})
    return errors, detail


def build_common_pairs(nav_series, factor_cny, mode):
    """各因子按 mode 对齐后取共同净值日交集,回放同窗可比。→ factor_key → pairs。"""
    aligned = {k: align(nav_series, rets, mode) for k, rets in factor_cny.items()}
    common = None
    for pairs in aligned.values():
        ds = {d for d, _, _ in pairs}
        common = ds if common is None else common & ds
    common = common or set()
    return {k: [p for p in pairs if p[0] in common] for k, pairs in aligned.items()}


def pearson_r(pairs):
    n = len(pairs)
    if n < 3:
        return None
    ys = [y for _, y, _ in pairs]
    xs = [x for _, _, x in pairs]
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    if sxx <= 0 or syy <= 0:
        return None
    return sxy / (sxx * syy) ** 0.5


def _mae(err_list):
    return sum(e for _, e in err_list) / len(err_list) if err_list else None


# ── 编排层 ───────────────────────────────────────────────────────────
def replay_fund(code, nav, factor_cny, window, min_samples, lam, cap,
                min_common=MIN_COMMON_POINTS):
    """nav 由调用方取数并过守门后传入(纯函数,便于单测与数据失败路径分离)。

    对齐产出后再守一道共同样本量门(codex round-2):官净史"连续+新鲜但残取"能骗过
    点数/新鲜度/断档三闸,但共同回放日会塌缩,在这里拦下并 DataSourceError。
    """
    result = {"code": code, "nav_n": len(nav), "alignments": {}}
    if not nav:
        return result
    for mode in ("same", "next"):
        pair_map = build_common_pairs(nav, factor_cny, mode)
        any_pairs = next(iter(pair_map.values()), [])
        if len(any_pairs) < min_common:
            raise DataSourceError(
                f"官净 {code} 与因子共同回放样本不足:{mode} 对齐 {len(any_pairs)} < "
                f"{min_common}(官净史疑似残取或未覆盖因子回放窗;确属年轻基金请显式 --min-common)")
        errors, detail = forward_replay(pair_map, window, min_samples, lam, cap)
        result["alignments"][mode] = {
            "common_n": len(any_pairs),
            "factors": {k: {"r": pearson_r(pair_map[k]),
                            "mae_beta1": _mae([(d, abs(y - x)) for d, y, x in pair_map[k]])}
                        for k in pair_map},
            "forward": {s: {"n": len(errs), "mae": _mae(errs)}
                        for s, errs in errors.items()},
            "hindsight_best_fixed": min(
                ((k, _mae(errors[f"fixed_{k}"])) for k in pair_map
                 if errors.get(f"fixed_{k}")),
                key=lambda t: t[1], default=(None, None)),
            "last_detail": detail[-3:],
        }
    return result


def main():
    ap = argparse.ArgumentParser(description="因子池严格前向回放(Phase A)")
    ap.add_argument("--funds", default=",".join(DEFAULT_FUNDS))
    ap.add_argument("--window", type=int, default=WINDOW_DEFAULT)
    ap.add_argument("--min-samples", type=int, default=MIN_SAMPLES_DEFAULT)
    ap.add_argument("--shrink-lambda", type=float, default=SHRINK_LAMBDA_DEFAULT)
    ap.add_argument("--cap", type=float, default=MIX_CAP_DEFAULT)
    ap.add_argument("--min-common", type=int, default=MIN_COMMON_POINTS,
                    help="对齐后共同回放样本量下限(年轻基金显式放宽用,默认 %(default)s)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    fresh_floor = (date.today() - timedelta(days=STALE_DAYS)).isoformat()
    try:
        factor_cny = {}
        fx_cache = {}
        for key, (label, source, qcode, fx_pair) in FACTORS.items():
            closes = fetch_qt_kline(qcode) if source == "qt" else []
            time.sleep(0.3)
            validate_points(f"因子 {label}", closes, MIN_FACTOR_POINTS)
            validate_fresh(f"因子 {label}", [d for d, _ in closes], fresh_floor)
            fx_rets = None
            if fx_pair:
                if fx_pair not in fx_cache:
                    fx_kline = fetch_sina_fx_kline(fx_pair)
                    time.sleep(0.3)
                    validate_points(f"FX {fx_pair}", fx_kline, MIN_FX_POINTS)
                    validate_fresh(f"FX {fx_pair}", [d for d, _ in fx_kline], fresh_floor)
                    fx_cache[fx_pair] = to_returns(fx_kline)
                fx_rets = fx_cache[fx_pair]
            idx_rets = to_returns(closes)
            missing, total = fx_missing_stats(idx_rets, fx_rets)
            if total and missing / total > MAX_FX_MISSING_RATIO:
                raise DataSourceError(
                    f"因子 {label} 缺同日 FX 比例 {missing}/{total} 超上限 {MAX_FX_MISSING_RATIO:.0%}")
            factor_cny[key] = cny_returns(idx_rets, fx_rets)

        out = []
        for code in [c.strip() for c in args.funds.split(",") if c.strip()]:
            nav = nav_records_to_series(fetch_fund_nav(code))
            validate_points(f"官净 {code}", nav, MIN_NAV_POINTS)
            validate_fresh(f"官净 {code}", [d for d, _ in nav], fresh_floor)
            validate_max_gap(f"官净 {code}", [d for d, _ in nav], MAX_NAV_GAP_DAYS)
            out.append(replay_fund(code, nav, factor_cny, args.window,
                                   args.min_samples, args.shrink_lambda, args.cap,
                                   min_common=args.min_common))
            time.sleep(0.3)
    except DataSourceError as e:
        print(f"✗ 数据源守门失败:{e}", file=sys.stderr)
        sys.exit(2)

    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return
    for res in out:
        print(f"\n== {res['code']}(官净 {res['nav_n']} 条)==")
        for mode, block in res.get("alignments", {}).items():
            print(f"-- 对齐 {mode}(共同日 {block['common_n']})--")
            for k, f in block["factors"].items():
                r = f["r"]
                print(f"   {FACTORS[k][0]:<10} r={r:.3f}" if r is not None
                      else f"   {FACTORS[k][0]:<10} r=--",
                      f"MAE(β=1)={f['mae_beta1']:.3f}" if f["mae_beta1"] is not None else "")
            for s, v in block["forward"].items():
                if v["mae"] is not None:
                    print(f"   forward {s:<16} n={v['n']:<4} MAE={v['mae']:.3f}")
            hk, hm = block["hindsight_best_fixed"]
            if hk:
                print(f"   [参照] 后验最佳固定={FACTORS[hk][0]} MAE={hm:.3f}(含未来信息)")


if __name__ == "__main__":
    main()
