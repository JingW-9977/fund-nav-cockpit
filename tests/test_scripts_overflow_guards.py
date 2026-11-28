"""T43(v1.10.17):scripts/ 离线工具读 cache / 上游 JSON 的 8 处 float() 补 OverflowError 防守。

JSON 整数字面量没有位数上限,`float(10**309)` 抛 OverflowError —— `except (TypeError, ValueError)`
捕不到,离线工具直接崩;`"1e400"` 则得到 inf 不抛,静默进统计。八处统一改走
`core.safe_num.safe_finite`:超大整数与 inf / nan 一律按「该条不可用」跳过。
(scripts/replay_offset_clamp.py 已于 2026-10 随过期的 offset 回放口径删除,其用例一并移除。)
"""
import importlib.util
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, _SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


HUGE = 10 ** 309          # JSON 整数字面量:float() 抛 OverflowError
INF_TEXT = "1e400"        # 文本 / JSON 浮点字面量:float() 得 inf 不抛


class TestBackfillHoldingTop10:
    def test_basket_day_skips_overflow_and_inf_position(self):
        bf = _load("backfill_holding_top10")
        rows = [
            {"code": "A", "position_pct": HUGE, "currency": "CNY"},
            {"code": "B", "position_pct": INF_TEXT, "currency": "CNY"},
            {"code": "C", "position_pct": 40, "currency": "CNY"},
        ]
        series = {"C": {"20260901": 1.5}}
        rate, coverage = bf.basket_day(rows, "20260901", series, {})
        # 只有 C 参与:披露 40、覆盖 40 → coverage 1.0,rate = 40 × 1.5 / 100
        assert coverage == 1.0
        assert rate == 40 * 1.5 / 100.0

    def test_official_series_skips_overflow_and_inf_rate(self, monkeypatch):
        bf = _load("backfill_holding_top10")

        class _Fetcher:
            def get_nav_full(self, code, max_pages=6):
                return [
                    {"FSRQ": "2026-09-01", "JZZZL": HUGE},
                    {"FSRQ": "2026-09-02", "JZZZL": INF_TEXT},
                    {"FSRQ": "2026-09-03", "JZZZL": "0.8"},
                ]

        monkeypatch.setattr(bf, "FETCHER", _Fetcher())
        assert bf._official_series("000001") == {"20260903": 0.8}


class TestEvaluateHoldingCandidates:
    def test_cluster_comparisons_skips_overflow_days(self):
        ev = _load("evaluate_holding_candidates")
        rows = [{
            "code": "000001",
            "paired_days": [
                {"date": "2026-09-01", "baseline_abs_error": HUGE, "candidate_abs_error": 0.1},
                {"date": "2026-09-02", "baseline_abs_error": 0.5, "candidate_abs_error": INF_TEXT},
                {"date": "2026-09-03", "baseline_abs_error": 0.5, "candidate_abs_error": 0.2},
            ],
        }]
        out = ev.cluster_comparisons(rows)
        assert out["date_n"] == 1 and out["dates"] == ["2026-09-03"]


class TestReplayBetaRegression:
    def test_xy_rows_skips_overflow_entries(self):
        rbr = _load("replay_beta_regression")
        history = [
            {"date": "2026-09-01", "est_raw": HUGE, "official": 1.0},
            {"date": "2026-09-02", "est_raw": 1.2, "official": INF_TEXT, "diff": 0.2},
            {"date": "2026-09-03", "est_raw": 1.1, "official": 1.0},
        ]
        rows, skipped = rbr._xy_rows(history)
        # 第 1 条 est_raw 不可用、无 diff 可反推 → 跳;第 2 条 official 不可用但可由 diff 反推;第 3 条正常
        assert skipped == 1
        assert rows == [("2026-09-02", 1.2, 1.0), ("2026-09-03", 1.1, 1.0)]


class TestReplayFactorPool:
    def test_fetch_qt_kline_drops_overflow_rows(self, monkeypatch):
        rfp = _load("replay_factor_pool")
        payload = {"data": {"sh000300": {"day": [
            ["2026-09-01", "1", HUGE],
            ["2026-09-02", "1", INF_TEXT],
            ["2026-09-03", "1", "4010.5"],
            ["2026-09-04"],
        ]}}}
        monkeypatch.setattr(rfp, "_http_json", lambda url: payload)
        assert rfp.fetch_qt_kline("sh000300", count=4) == [("2026-09-03", 4010.5)]

    def test_nav_records_to_series_skips_overflow(self):
        rfp = _load("replay_factor_pool")
        records = [
            {"FSRQ": "2026-09-01", "JZZZL": HUGE},
            {"FSRQ": "2026-09-02", "JZZZL": INF_TEXT},
            {"FSRQ": "2026-09-03", "JZZZL": "0.3"},
        ]
        assert rfp.nav_records_to_series(records) == [("2026-09-03", 0.3)]
