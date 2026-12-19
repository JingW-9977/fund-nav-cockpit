"""互认历史走势：真实时间轴、分派证据补齐和重启续取。只用离线虚构数据。"""
from datetime import date, timedelta
from decimal import Decimal as D
import time
from unittest.mock import Mock

import pytest

from core import config, hk_mutual as hk, mutual_chart_reports as reports, mutual_history as history
from core.data import FETCHER
from tests.test_hk_mutual_official import CNY, ENTRY, PRICES, feed as feed, price_rows, reply, sina
from web.services import fund_service


def _progress():
    return {"months": 0, "reports": 0, "remaining": 0}


@pytest.mark.parametrize(("period", "start"), [
    (30, "2025-05-30"), (90, "2025-03-28"), (180, "2024-12-30"),
    (365, "2024-06-28"), (1095, "2022-06-30"), (0, "2021-02-01"),
])
def test_six_periods_use_calendar_months_and_prior_published_date(monkeypatch, period, start):
    first, last = date(2021, 2, 1), date(2025, 6, 30)
    dates = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    prices = {d.isoformat(): "1.00" for d in dates if d.weekday() < 5}
    prices[last.isoformat()] = "1.05"
    rows = hk.official_rows(prices, [], {day: (D(p), D(p)) for day, p in prices.items()}, inception=True)
    for row in rows:
        row["_mutual_code"] = CNY
    monkeypatch.setattr(hk, "history", lambda *a, **kw: (prices, False))
    monkeypatch.setattr(history, "records", lambda *a, **kw: rows)
    chart = FETCHER.get_nav_chart_data(CNY, days=period)
    assert chart["date_range"] == start + " ~ 2025-06-30"
    assert chart["period_complete"]
    assert [p["date"] for p in chart["nav_list"]] == [d for d in prices if d >= start]
    assert [p["date"] for p in chart["raw_nav_list"]] == [p["date"] for p in chart["nav_list"]]
    assert chart["nav_list"][-1]["return_pct"] == 5


def test_short_history_never_presents_other_periods_as_selected(feed):
    for days in (30, 90, 180, 365, 1095):
        data = fund_service.get_nav_chart_payload(CNY, days=days)
        assert not data["period_complete"]
        assert data["count"] == len(PRICES)
        assert data["summary"] is data["benchmark"] is None
    assert fund_service.get_nav_chart_payload(CNY, days=0)["summary"]["fund_return_pct"] == 1.344538


def test_dividend_report_matches_exact_share_year_and_gross_amount():
    name = ENTRY["FULLNAME"]
    table = (
        f"<title>示例M人民币(对冲)分派({CNY})_公开信息</title><br />分派历史<br />"
        f"{name}截至2024年和2023年12月31日止年度进行了如下分派：<br />"
        "M 人民币(对冲)分派<br />"
        "- 离岸人民币 0.00125/基金份额，计 300 基金份额，于除息日 2024 年 5 月 2 日 1 2<br />"
        "- 离岸人民币 0.002/基金份额，计 300 基金份额，于除息日 2023 年 5 月 2 日 1 2<br />"
        "M人民币(非对冲)分派<br />"
        "- 离岸人民币 0.008/基金份额，计 200 基金份额，于除息日 2024 年 5 月 2 日 2 1<br />"
    )
    assert reports._parse(table, CNY, name, 2024) == {"2024-05-02": "0.00125"}
    assert not reports._parse(table, "968997", name, 2024)
    assert not reports._parse(table, CNY, "其他组合", 2024)
    assert not reports._parse(table.replace("除息日", "登记日"), CNY, name, 2024)


def test_tiny_step_requires_evidence_and_never_changes_account_rows(feed, monkeypatch):
    # 正台阶只有一个末位，发生在登记日，主表没有分红。不能按舍入抹掉或由台阶反推金额。
    prices = {d: "1.1000" for d in PRICES}
    feed["MethodJZ"] = reply(price_rows(prices))
    feed["dividends"] = reply([])
    feed["secondary"] = sina({d: (p, "1.1001" if d >= "2025-01-03" else p) for d, p in prices.items()})
    session = FETCHER.mutual_session
    before = history.records(session, CNY)
    assert any(r.get("PENDING") == "dividend" for r in before)
    monkeypatch.setattr(reports, "payments", lambda *a: {})
    missing = FETCHER.get_nav_chart_data(CNY, 0)
    assert missing["unverified_count"] == 2
    assert not missing["period_complete"]
    monkeypatch.setattr(reports, "payments", lambda *a: {"2025-01-06": "0.00013"})
    chart = FETCHER.get_nav_chart_data(CNY, 0)
    assert chart["period_complete"]
    assert chart["nav_list"][1]["daily_return_pct"] == 0
    assert chart["nav_list"][2]["daily_return_pct"] == D("0.011818")
    assert chart["nav_list"][-1]["return_pct"] == 0.011818
    assert history.records(None, CNY, cache_only=True) == before
    assert history.verified_dividends(None, CNY, min(prices), max(prices)) is None


def test_report_must_match_main_when_secondary_omitted_event(feed, monkeypatch):
    feed["secondary"] = sina({d: (p, p) for d, p in PRICES.items()})
    monkeypatch.setattr(reports, "payments", lambda *a: {"2025-01-06": "0.012"})
    assert not FETCHER.get_nav_chart_data(CNY, 0)["period_complete"]
    monkeypatch.setattr(reports, "payments", lambda *a: {"2025-01-06": "0.010"})
    assert FETCHER.get_nav_chart_data(CNY, 0)["period_complete"]
    assert history.records(None, CNY, cache_only=True)[2]["PENDING"] == "dividend"


def test_three_decimal_rounding_requires_both_neighbours_and_exact_cumulative_amount():
    days = list(PRICES)[:3]
    prices = dict(zip(days, ["1.0000", "1.0024", "1.0030"]))
    raw = dict(zip(days, [(D(1), D(1)), (D("1.002"), D("1.0024")), (D("1.003"), D("1.003"))]))
    assert history._chart_precision(days, prices, raw)[days[1]][0] == D("1.0024")
    assert raw[days[1]][0] == D("1.002")
    raw[days[1]] = D("1.002"), D("1.0025")
    assert history._chart_precision(days, prices, raw) == raw
    assert history._skipped_day("2025-01-02", "2025-01-06", raw)


def test_multiple_events_registration_and_non_nav_ex_date():
    dates = ["2024-12-30", "2024-12-31", "2025-01-02", "2025-01-03", "2025-01-06", "2025-01-07"]
    prices = dict.fromkeys(dates, "1")
    events = [[dates[1], "2025-01-04", "", "0.018"], [dates[4], dates[5], "", "0.012"]]
    window = {day: (D(1), D(v)) for day, v in zip(dates, ("1", "1.018", "1.018", "1.018", "1.03", "1.03"))}
    rows = history._chart_rows(None, ENTRY, prices, events, window, {}, True, 0, _progress())
    assert [r.get("FHFCZ") for r in rows] == ["0.012", "0.018", "", "", "", None]
    for r in rows:
        r["_mutual_code"] = CNY
    assert history.total_return_series(rows, CNY)[-1]["wealth"] == D("1.018") * D("1.012")


def test_restart_resumes_missing_months_and_retries_failed_batch(feed, monkeypatch):
    prices = {f"2024-{m:02d}-02": "1" for m in range(1, 13)}
    feed["MethodJZ"] = reply(price_rows(prices))
    feed["dividends"] = reply([])
    seen = []

    def fetch(session, code, lo, hi, on_request):
        if lo != hi or on_request:  # 主源对照最近一天的独立检查
            return {hi: (D(1), D(1))}
        seen.append(lo)
        if lo == "2024-11-02" and seen.count(lo) == 1:
            return None
        return {lo: (D(1), D(1))}

    monkeypatch.setattr(hk, "_secondary_window", fetch)
    monkeypatch.setattr(history, "is_mutual_dealing_day", lambda d: False)
    first = FETCHER.get_nav_chart_data(CNY, 0)
    assert first["pending_batches"] == first["pending_months"] == 2
    monkeypatch.setattr(history, "_retry", {})
    monkeypatch.setattr(hk, "_catalog_memory", None)
    second = FETCHER.get_nav_chart_data(CNY, 0)
    assert second["pending_batches"] == second["pending_months"] == 0 and not second["period_complete"]
    assert seen.count("2024-11-02") == 1
    monkeypatch.setattr(hk, "_RETRY_SECONDS", 0)
    assert FETCHER.get_nav_chart_data(CNY, 0)["period_complete"]
    assert seen.count("2024-11-02") == 2
    assert seen.count("2024-10-02") == 1


def test_report_failure_preserves_verified_payments_and_age(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    now = time.time()
    monkeypatch.setattr(reports.time, "time", lambda: now)
    saved = {"2024-05-02": "0.00125"}
    revised = {"2024-05-02": "0.00126"}
    lookup = Mock(side_effect=[("1234567", saved), OSError("offline"), ("1234568", revised)])
    monkeypatch.setattr(reports, "_fetch", lookup)

    def retrieve():
        return reports.payments(None, ENTRY, 2024, time.monotonic() + 10, _progress())

    assert retrieve() == saved
    path = tmp_path / "hk_mutual" / f"{CNY}.chart-report.2024.json"
    original = hk._snapshot(path)
    now += reports._TTL + 1
    assert retrieve() == saved
    after = hk._snapshot(path)
    assert after["ts"] == original["ts"]
    assert after["payments"] == saved and after["report"] == original["report"]
    now += 30
    assert retrieve() == saved
    assert lookup.call_count == 2
    now += hk._RETRY_SECONDS
    assert retrieve() == revised
    assert hk._snapshot(path)["ts"] == now


@pytest.mark.parametrize("empty_report", [None, "1234567"])
def test_empty_report_refresh_has_own_retry_clock(tmp_path, monkeypatch, empty_report):
    """目录无匹配或正文无可识别明细，都要记住空结果，但不能给旧分红续期。"""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    start = now = time.time()
    monkeypatch.setattr(reports.time, "time", lambda: now)
    saved = {"2024-05-02": "0.00125"}
    revised = {"2024-05-02": "0.00126"}
    lookup = Mock(side_effect=[("1234567", saved), (empty_report, {}), (empty_report, {}),
                               ("1234568", revised)])
    monkeypatch.setattr(reports, "_fetch", lookup)
    path = tmp_path / "hk_mutual" / f"{CNY}.chart-report.2024.json"

    def retrieve(expected, requests):
        progress = _progress()
        before = lookup.call_count
        assert reports.payments(None, ENTRY, 2024, time.monotonic() + 10, progress) == expected
        assert lookup.call_count == requests
        assert progress["reports"] == requests - before and not progress["remaining"]

    retrieve(saved, 1)
    original = hk._snapshot(path)
    now += reports._TTL + 1
    retrieve(saved, 2)
    now += hk._RETRY_SECONDS + 1
    retrieve(saved, 2)
    # 再次查空后跨过旧记录的有效期，不能显示旧分红或重新占用本批额度。
    now = start + 2 * reports._TTL - 30
    retrieve(saved, 3)
    now += 86400 - 1
    retrieve({}, 3)
    after = hk._snapshot(path)
    assert (after["ts"], after["report"], after["payments"]) == (original["ts"], "1234567", saved)
    now += 1
    retrieve(revised, 4)
    assert hk._snapshot(path)["ts"] == now
    assert hk._snapshot(path)["payments"] == revised
    assert "empty_ts" not in hk._snapshot(path)


@pytest.mark.parametrize("kind", ["empty", "partial", "missing_total"])
def test_archived_gaps_are_cached_but_new_dates_recheck(tmp_path, monkeypatch, kind):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    now = time.time()
    monkeypatch.setattr(history.time, "time", lambda: now)
    days = ["2024-05-02", "2024-05-03"]
    observed = {} if kind == "empty" else {days[0]: (D("1"), D("1"))}
    if kind == "missing_total":
        observed[days[1]] = (D("1.1"), None)
    complete = {d: (D("1"), D("1")) for d in days + ["2024-05-06"]}
    get = Mock(side_effect=[observed, observed, complete])
    monkeypatch.setattr(hk, "_secondary_window", get)

    def retrieve(dates):
        return history._month_window(None, ENTRY, dates, time.monotonic() + 10, False, _progress())[0]

    assert retrieve(days) == observed
    monkeypatch.setattr(history, "_retry", {})
    now += 3600
    assert retrieve(days) == observed
    assert get.call_count == 1
    now += 86400
    assert retrieve(days) == observed
    assert get.call_count == 2
    now += hk._RETRY_SECONDS + 1
    assert retrieve([*days, "2024-05-06"]) == complete
    assert get.call_count == 3


def test_late_report_response_cannot_replace_newer_verified_data(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    now = time.time()
    monkeypatch.setattr(reports.time, "time", lambda: now)
    latest = {"2024-05-02": "0.00128"}

    def retrieve():
        return reports.payments(None, ENTRY, 2024, time.monotonic() + 10, _progress())

    def late(*args):
        nonlocal now
        now += hk._RETRY_SECONDS + 1
        monkeypatch.setattr(reports, "_fetch", lambda *a: ("1234568", latest))
        assert retrieve() == latest
        return "1234567", {"2024-05-02": "0.00124"}

    monkeypatch.setattr(reports, "_fetch", late)
    assert retrieve() == latest
    assert retrieve() == latest
    now += 2 * reports._TTL + 1
    monkeypatch.setattr(reports, "_fetch", Mock(side_effect=OSError("offline")))
    assert not retrieve()
    assert hk._snapshot(tmp_path / "hk_mutual" / f"{CNY}.chart-report.2024.json")["payments"] == latest


def test_recent_empty_month_rechecks_without_hiding_network_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(hk, "today_bjt", lambda: date(2024, 5, 3))
    now = time.time()
    monkeypatch.setattr(history.time, "time", lambda: now)
    days = ["2024-05-02"]
    valid = {days[0]: (D("1"), D("1"))}
    get = Mock(side_effect=[None, {}, valid])
    monkeypatch.setattr(hk, "_secondary_window", get)

    def retrieve():
        monkeypatch.setattr(history, "_retry", {})
        return history._month_window(None, ENTRY, days, time.monotonic() + 10, False, _progress())[0]

    assert retrieve() == {}
    now += hk._RETRY_SECONDS + 1
    assert retrieve() == {} and get.call_count == 2
    now += hk._RETRY_SECONDS + 1
    assert retrieve() == {} and get.call_count == 2
    now += hk._HISTORY_TTL
    assert retrieve() == valid and get.call_count == 3


def test_report_cache_reused_only_for_matching_share(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    lookup = Mock(return_value=("1234567", {"2024-05-02": "0.00125"}))
    monkeypatch.setattr(reports, "_fetch", lookup)
    for row in (ENTRY, ENTRY, {**ENTRY, "HKFCODE": "9999999991"}):
        result = reports.payments(None, row, 2024, time.monotonic() + 10, _progress())
        assert result == {"2024-05-02": "0.00125"}
    assert lookup.call_count == 2
