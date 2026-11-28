"""v1.9.37 基金复权收益、自然区间与中证全收益数据源回归。"""

import json
from datetime import date
from decimal import Decimal

import pytest

from core.benchmark_catalog import (
    csi_price_code_from_qt,
    known_csi_total_return_index,
    select_csi_total_return_index,
)
from core.data import DataFetcher


class _FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.content = json.dumps(payload, ensure_ascii=False).encode()
        self.headers = {"Content-Length": str(len(self.content))}

    def json(self):
        return self._payload


class TestTotalReturnSeries:
    def test_cash_dividend_is_reinvested_not_drawn_as_loss(self):
        rows = [
            {"FSRQ": "2025-10-17", "DWJZ": "2.0234", "JZZZL": "-2.73", "FHFCZ": "", "FHFCBZ": ""},
            {"FSRQ": "2025-10-20", "DWJZ": "1.9532", "JZZZL": "0.83", "FHFCZ": "0.087", "FHFCBZ": "0"},
            {"FSRQ": "2025-10-21", "DWJZ": "1.9842", "JZZZL": "1.59", "FHFCZ": "", "FHFCBZ": ""},
        ]
        series = DataFetcher._build_total_return_series(rows)
        expected = (Decimal("1.9532") + Decimal("0.087")) / Decimal("2.0234")
        assert Decimal(str(series[1]["wealth"])) == expected
        assert series[1]["daily_return_pct"] == pytest.approx(0.830286, abs=1e-6)
        # 旧单位净值相除会伪造约 -3.47%，现金复权后应为正收益。
        assert series[1]["daily_return_pct"] > 0

    def test_share_conversion_uses_conversion_ratio(self):
        rows = [
            {"FSRQ": "2020-08-25", "DWJZ": "1.5018", "JZZZL": "3.89"},
            {
                "FSRQ": "2020-08-26", "DWJZ": "1.0000", "JZZZL": "-0.24",
                "FHFCZ": "1.498173314", "FHFCBZ": "106",
            },
        ]
        series = DataFetcher._build_total_return_series(rows)
        expected_pct = (Decimal("1.0000") * Decimal("1.498173314") / Decimal("1.5018") - 1) * 100
        assert series[-1]["daily_return_pct"] == pytest.approx(float(expected_pct), abs=1e-6)
        assert series[-1]["daily_return_pct"] == pytest.approx(-0.241489, abs=1e-6)

    def test_bad_conversion_event_fails_closed(self):
        rows = [
            {"FSRQ": "2020-08-25", "DWJZ": "1.5"},
            {"FSRQ": "2020-08-26", "DWJZ": "1.0", "FHFCZ": "bad", "FHFCBZ": "106", "JZZZL": "bad"},
        ]
        assert DataFetcher._build_total_return_series(rows) == []

    @pytest.mark.parametrize("fold_code", ["1", "105", "107", "999"])
    def test_unknown_nonzero_fold_code_fails_closed(self, fold_code):
        rows = [
            {"FSRQ": "2020-08-25", "DWJZ": "1.5"},
            {
                "FSRQ": "2020-08-26", "DWJZ": "1.0", "FHFCZ": "1.5",
                "FHFCBZ": fold_code, "JZZZL": "0",
            },
        ]
        assert DataFetcher._build_total_return_series(rows) == []

    def test_unknown_fold_code_on_first_record_also_fails_closed(self):
        rows = [
            {"FSRQ": "2020-08-25", "DWJZ": "1.0", "FHFCZ": "1.5", "FHFCBZ": "107"},
            {"FSRQ": "2020-08-26", "DWJZ": "1.1"},
        ]
        assert DataFetcher._build_total_return_series(rows) == []

    def test_zero_string_event_markers_do_not_turn_bad_normal_row_into_event(self):
        rows = [
            {"FSRQ": "2025-01-01", "DWJZ": "1.0"},
            {"FSRQ": "bad", "DWJZ": "--", "FHFCZ": "0.0000", "FHFCBZ": "0.00"},
            {"FSRQ": "2025-01-02", "DWJZ": "1.1"},
        ]
        series = DataFetcher._build_total_return_series(rows)
        assert [point["date"] for point in series] == ["2025-01-01", "2025-01-02"]
        assert series[-1]["daily_return_pct"] == pytest.approx(10.0)

    def test_non_canonical_iso_dates_are_not_emitted(self):
        rows = [
            {"FSRQ": "2025-01-01", "DWJZ": "1.0"},
            {"FSRQ": "20250102", "DWJZ": "1.1"},
            {"FSRQ": "2025-W01-3", "DWJZ": "1.2"},
            {"FSRQ": "2025-01-03", "DWJZ": "1.3"},
        ]
        series = DataFetcher._build_total_return_series(rows)
        assert [point["date"] for point in series] == ["2025-01-01", "2025-01-03"]

    def test_decimal_beyond_float_range_is_rejected(self):
        rows = [{"FSRQ": "2025-01-01", "DWJZ": "1e999"}]
        assert DataFetcher._build_total_return_series(rows) == []

    def test_decimal_operation_overflow_fails_closed(self):
        rows = [
            {"FSRQ": "2025-01-01", "DWJZ": "1.0"},
            {
                "FSRQ": "2025-01-02", "DWJZ": "1.0", "JZZZL": "bad",
                "FHFCZ": "1e9999999", "FHFCBZ": "106",
            },
        ]
        assert DataFetcher._build_total_return_series(rows) == []

    def test_out_of_float_range_event_nav_fails_closed(self):
        rows = [
            {"FSRQ": "2025-01-01", "DWJZ": "1.0"},
            {"FSRQ": "2025-01-02", "DWJZ": "1e999", "FHFCZ": "0.1", "FHFCBZ": "0"},
        ]
        assert DataFetcher._build_total_return_series(rows) == []

    def test_natural_period_uses_target_day_or_preceding_point(self, monkeypatch):
        fetcher = DataFetcher()
        rows = [
            {"FSRQ": "2025-02-27", "DWJZ": "1.0"},
            {"FSRQ": "2025-03-03", "DWJZ": "1.1"},
            {"FSRQ": "2025-08-31", "DWJZ": "1.2"},
        ]
        monkeypatch.setattr(fetcher, "get_nav_full", lambda *args, **kwargs: rows)
        data = fetcher.get_nav_chart_data("000001", days=180)
        # 8/31 回退 6 个自然月 = 2/28；2/28 无净值，取其之前最近的 2/27。
        assert data["target_date"] == "2025-02-28"
        assert data["nav_list"][0]["date"] == "2025-02-27"
        assert data["nav_list"][0]["return_pct"] == 0.0
        assert data["nav_list"][-1]["return_pct"] == pytest.approx(20.0)

    def test_insufficient_history_is_marked(self, monkeypatch):
        fetcher = DataFetcher()
        rows = [
            {"FSRQ": "2025-07-01", "DWJZ": "1.0"},
            {"FSRQ": "2025-08-31", "DWJZ": "1.1"},
        ]
        monkeypatch.setattr(fetcher, "get_nav_full", lambda *args, **kwargs: rows)
        data = fetcher.get_nav_chart_data("000001", days=180)
        assert data["period_complete"] is False
        assert data["nav_list"][0]["date"] == "2025-07-01"

    def test_inception_window_uses_extended_history_page_budget(self, monkeypatch):
        fetcher = DataFetcher()
        captured = {}

        def fake_get_nav_full(*args, **kwargs):
            captured.update(kwargs)
            return [
                {"FSRQ": "1998-01-01", "DWJZ": "1.0"},
                {"FSRQ": "2026-08-12", "DWJZ": "2.0"},
            ]

        monkeypatch.setattr(fetcher, "get_nav_full", fake_get_nav_full)
        data = fetcher.get_nav_chart_data("000001", days=0)
        assert captured == {"max_pages": 500, "require_complete": True}
        assert data["nav_list"][0]["date"] == "1998-01-01"

    @pytest.mark.parametrize(
        ("latest", "months", "expected"),
        [
            (date(2024, 8, 31), 6, date(2024, 2, 29)),
            (date(2025, 8, 31), 6, date(2025, 2, 28)),
            (date(2026, 2, 28), 12, date(2025, 2, 28)),
        ],
    )
    def test_subtract_calendar_months_clamps_month_end(self, latest, months, expected):
        assert DataFetcher._subtract_calendar_months(latest, months) == expected


class TestCsiBenchmarkCatalog:
    def test_known_mirror_resolves_to_csi1000_total_return(self):
        assert csi_price_code_from_qt("sz399852") == "000852"
        assert known_csi_total_return_index("sz399852") == {
            "code": "H00852", "name": "中证1000全收益",
        }

    @pytest.mark.parametrize("bad", [None, 852, "", "usINX", "sh000852?x=1", "sh000852\n"])
    def test_invalid_qt_fails_closed(self, bad):
        assert csi_price_code_from_qt(bad) is None
        assert known_csi_total_return_index(bad) is None

    def test_bse_index_not_mapped_to_csi_catalog(self):
        # v1.13.6 放行 bj 境内锚只改 `config.is_domestic_qt`;北证50 不是中证指数,本目录判据不随之
        # 放宽,bj 码须 fail closed(业绩图隐藏基准,不去中证官网查 899050)。
        assert csi_price_code_from_qt("bj899050") is None
        assert known_csi_total_return_index("bj899050") is None

    def test_selector_prefers_cny_total_return_and_rejects_foreign_or_net(self):
        rows = [
            {"indexCode": "921460", "indexNameCn": "中证1000(全)USD"},
            {"indexCode": "N00852", "indexNameCn": "中证1000净收益"},
            {"indexCode": "H00852", "indexNameCn": "中证1000全收益"},
        ]
        assert select_csi_total_return_index("000852", rows) == {
            "code": "H00852", "name": "中证1000全收益",
        }

    @pytest.mark.parametrize(
        "name",
        [
            "中证1000(全)USD",
            "中证1000全收益HKD",
            "中证1000全收益美元",
            "中证1000全收益（港元）",
            "中证1000净收益",
        ],
    )
    def test_foreign_currency_and_net_return_names_fail_closed(self, name):
        rows = [{"indexCode": "921460", "indexNameCn": name}]
        assert select_csi_total_return_index("000852", rows) is None

    def test_multiple_nonstandard_candidates_fail_closed(self):
        rows = [
            {"indexCode": "H11111", "indexNameCn": "样本A全收益"},
            {"indexCode": "H22222", "indexNameCn": "样本B全收益"},
        ]
        assert select_csi_total_return_index("000852", rows) is None

    def test_confirmed_empty_derivative_list_is_short_cached(self, monkeypatch):
        fetcher = DataFetcher()
        calls = 0

        def fake_get(*args, **kwargs):
            nonlocal calls
            calls += 1
            return _FakeResponse({"code": "200", "success": True, "data": []})

        monkeypatch.setattr(fetcher.session, "get", fake_get)
        assert fetcher.resolve_csi_total_return_index("sz399006") is None
        assert fetcher.resolve_csi_total_return_index("sz399006") is None
        assert calls == 1

    def test_malformed_derivative_response_is_not_cached(self, monkeypatch):
        fetcher = DataFetcher()
        responses = iter([
            _FakeResponse({"code": "500", "success": False, "data": []}),
            _FakeResponse({
                "code": "200",
                "success": True,
                "data": [{"indexCode": "H00999", "indexNameCn": "样本全收益"}],
            }),
        ])
        monkeypatch.setattr(fetcher.session, "get", lambda *args, **kwargs: next(responses))
        assert fetcher.resolve_csi_total_return_index("sh000999") is None
        assert fetcher.resolve_csi_total_return_index("sh000999") == {
            "code": "H00999", "name": "样本全收益",
        }


class TestCsiHistorySource:
    def test_filters_weekend_wrong_code_and_bad_close(self, monkeypatch):
        payload = {
            "code": "200",
            "success": True,
            "data": [
                {"tradeDate": "20260201", "indexCode": "H00852", "indexNameCnAll": "中证1000全收益指数", "close": 100},  # 周日
                {"tradeDate": "20260202", "indexCode": "WRONG", "close": 101},
                {"tradeDate": "20260203", "indexCode": "H00852", "indexNameCnAll": "中证1000全收益指数", "close": 102.5},
                {"tradeDate": "20260204", "indexCode": "H00852", "close": "NaN"},
            ],
        }
        fetcher = DataFetcher()
        monkeypatch.setattr(fetcher.session, "get", lambda *args, **kwargs: _FakeResponse(payload))
        out = fetcher.get_csi_index_history("H00852", "2026-02-01", "2026-02-05")
        assert out == {
            "name": "中证1000全收益指数",
            "points": [{"date": "2026-02-03", "close": 102.5}],
        }

    def test_huge_finite_decimal_close_is_rejected_before_float_conversion(self, monkeypatch):
        payload = {
            "code": "200",
            "success": True,
            "data": [{"tradeDate": "20260203", "indexCode": "H00852", "close": "1e999"}],
        }
        fetcher = DataFetcher()
        monkeypatch.setattr(fetcher.session, "get", lambda *args, **kwargs: _FakeResponse(payload))
        assert fetcher.get_csi_index_history("H00852", "2026-02-01", "2026-02-05") == {
            "name": "", "points": [],
        }

    def test_positive_close_that_underflows_float_is_rejected(self, monkeypatch):
        payload = {
            "code": "200",
            "success": True,
            "data": [{"tradeDate": "20260203", "indexCode": "H00852", "close": "1e-999999"}],
        }
        fetcher = DataFetcher()
        monkeypatch.setattr(fetcher.session, "get", lambda *args, **kwargs: _FakeResponse(payload))
        assert fetcher.get_csi_index_history("H00852", "2026-02-01", "2026-02-05") == {
            "name": "", "points": [],
        }

    @pytest.mark.parametrize(
        "response",
        [
            _FakeResponse({
                "code": "500", "success": False,
                "data": [{"tradeDate": "20260203", "indexCode": "H00852", "close": 102.5}],
            }),
            _FakeResponse({
                "code": "200", "success": True,
                "data": [{"tradeDate": "20260203", "indexCode": "H00852", "close": 102.5}],
            }, status_code=503),
        ],
    )
    def test_failed_history_response_never_exposes_embedded_rows(self, monkeypatch, response):
        fetcher = DataFetcher()
        monkeypatch.setattr(fetcher.session, "get", lambda *args, **kwargs: response)
        assert fetcher.get_csi_index_history("H00852", "2026-02-01", "2026-02-05") == {
            "name": "", "points": [],
        }

    @pytest.mark.parametrize(
        ("code", "start", "end"),
        [
            ("H00852?x=1", "2026-01-01", "2026-02-01"),
            ("H00852", "bad", "2026-02-01"),
            ("H00852", "20260101", "2026-02-01"),
            ("H00852", "2026-W01-1", "2026-02-01"),
            ("H00852", "2026-02-02", "2026-02-01"),
        ],
    )
    def test_invalid_inputs_do_not_touch_network(self, monkeypatch, code, start, end):
        fetcher = DataFetcher()
        called = False

        def fail_if_called(*args, **kwargs):
            nonlocal called
            called = True
            raise AssertionError("network should not be called")

        monkeypatch.setattr(fetcher.session, "get", fail_if_called)
        assert fetcher.get_csi_index_history(code, start, end) == {"name": "", "points": []}
        assert called is False
