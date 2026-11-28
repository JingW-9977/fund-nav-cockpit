"""scripts/candidate_lab.py 的取数函数:请求怎么发、异常怎么算、预算怎么守。用假会话,不碰真实网络。"""
import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import requests

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
_BEIJING = timezone(timedelta(hours=8))


def _load(name):
    spec = importlib.util.spec_from_file_location(f"{name}_fetch_tests", _SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cl = _load("candidate_lab")


class FakeResponse:
    """只支持流式读取的假响应:记下实际读走了多少字节、有没有关闭。"""

    def __init__(self, body=b"", status=200):
        self.body = body if isinstance(body, bytes) else body.encode("utf-8")
        self.status_code = status
        self.served = 0
        self.closed = False

    def iter_content(self, chunk_size):
        for start in range(0, len(self.body), chunk_size):
            chunk = self.body[start:start + chunk_size]
            self.served += len(chunk)
            yield chunk

    def close(self):
        self.closed = True


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _qt_line(code, price, prev, stamp="20261118150003"):
    parts = [""] * 88
    parts[0] = f'v_{code}="1'
    parts[3], parts[4], parts[6], parts[30], parts[32], parts[61] = str(price), str(prev), "10", stamp, "0.5", "ZS"
    return "~".join(parts) + '";'


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(cl.time, "sleep", lambda seconds: None)


def test_fetch_quotes_batches_requests_and_counts_failed_batches():
    codes = [f"sh{600000 + i}" for i in range(60)]
    first = "\n".join(_qt_line(code, 10.05, 10.0) for code in sorted(codes)[:50]) + "\n" + _qt_line("sh999999", 1, 1)
    session = FakeSession([FakeResponse(first), FakeResponse(b"oops", status=502)])
    quotes, meta = cl.fetch_quotes(session, codes)
    assert len(quotes) == 50 and "sh999999" not in quotes               # 没请求的代码不收
    assert meta["requests"] == 2 and meta["failed_requests"] == 1
    assert meta["codes"] == 60 and meta["received"] == 50
    assert meta["started_at"] <= meta["finished_at"]
    for url, kwargs in session.calls:
        assert url.startswith("https://qt.gtimg.cn/q=")
        assert kwargs["allow_redirects"] is False and kwargs["timeout"] == cl._TIMEOUT and kwargs["stream"] is True
    session = FakeSession([requests.ConnectionError("down"), FakeResponse("")])
    quotes, meta = cl.fetch_quotes(session, codes)
    assert quotes == {} and meta["failed_requests"] == 1 and meta["received"] == 0


def test_get_rejects_non_200_redirects_and_stops_reading_oversized_bodies():
    redirect = FakeResponse(b"", status=302)
    with pytest.raises(cl.InputError, match="HTTP 302"):
        cl._get(FakeSession([redirect]), "https://example.invalid/")
    assert redirect.closed
    huge = FakeResponse(b"x" * (cl._MAX_BYTES * 4))
    with pytest.raises(cl.InputError, match="过大"):
        cl._get(FakeSession([huge]), "https://example.invalid/")
    assert huge.closed and huge.served <= cl._MAX_BYTES + cl._CHUNK       # 超过上限就断开,不把整个响应读进内存
    exact = FakeResponse(b"y" * cl._MAX_BYTES)
    assert len(cl._get(FakeSession([exact]), "https://example.invalid/")) == cl._MAX_BYTES and exact.closed


def test_fetch_lsjz_page_sends_the_expected_request_and_validates_shape():
    body = json.dumps({"Data": {"LSJZList": [{"FSRQ": "2026-11-17", "DWJZ": "1.2345", "JZZZL": "0.12"}]}})
    session = FakeSession([FakeResponse(body)])
    assert cl.fetch_lsjz_page(session, "510300", 2) == [{"FSRQ": "2026-11-17", "DWJZ": "1.2345", "JZZZL": "0.12"}]
    url, kwargs = session.calls[0]
    assert url == "https://api.fund.eastmoney.com/f10/lsjz"
    assert kwargs["params"] == {"fundCode": "510300", "pageIndex": 2, "pageSize": 20}
    assert kwargs["headers"]["Referer"] == "https://fund.eastmoney.com/" and kwargs["allow_redirects"] is False
    for bad in ("not json", json.dumps({"Data": None}), json.dumps([])):
        with pytest.raises(cl.InputError):
            cl.fetch_lsjz_page(FakeSession([FakeResponse(bad)]), "510300", 1)
    assert cl.fetch_lsjz_page(FakeSession([FakeResponse(json.dumps({"Data": {"LSJZList": None}}))]), "510300", 1) == []


def test_fetch_kline_rates_turns_closes_into_daily_changes():
    payload = {"data": {"sh000300": {"qfqday": [
        ["2026-11-13", "1", "4000.00", "1", "1", "1"], ["2026-11-16", "1", "4040.00", "1", "1", "1"],
        ["2026-11-17", "1", "3999.60", "1", "1", "1"],
    ]}}}
    session = FakeSession([FakeResponse(json.dumps(payload))])
    rates = cl.fetch_kline_rates(session, "sh000300", 30)
    assert set(rates) == {"2026-11-16", "2026-11-17"}
    assert rates["2026-11-16"] == pytest.approx(1.0) and rates["2026-11-17"] == pytest.approx(-1.0)
    assert session.calls[0][0] == "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=sh000300,day,,,30,qfq"
    with pytest.raises(cl.InputError):
        cl.fetch_kline_rates(FakeSession([FakeResponse("<html>")]), "sh000300", 30)
    assert cl.fetch_kline_rates(FakeSession([FakeResponse(json.dumps({"data": {}}))]), "sh000300", 30) == {}


def test_nav_rates_follow_the_official_window_rules():
    rows = [{"FSRQ": "2026-11-17", "JZZZL": "0.12"}, {"FSRQ": "2026-11-16", "JZZZL": ""},
            {"FSRQ": "bad", "JZZZL": "1"}, {"FSRQ": "2026-11-13", "JZZZL": "-1.5"}, "x", {"FSRQ": "2026-11-12"},
            {"FSRQ": "2026-11-17", "JZZZL": "0.12"}]
    assert cl.nav_rates(rows) == {"2026-11-17": 0.12, "2026-11-13": -1.5}
    # 同一净值日两个不同的涨跌幅:整天不要
    assert cl.nav_rates(rows + [{"FSRQ": "2026-11-13", "JZZZL": "-1.4"}]) == {"2026-11-17": 0.12}
    assert cl.nav_rates([]) == {}


@pytest.mark.parametrize("bad", ["", None, "NaN", True])
def test_a_day_with_one_unusable_row_is_dropped_like_the_official_window_does(bad):
    """同一天一条涨跌幅不可用(空、缺失、非有限、布尔)、另一条可用:官方窗口把这一天整天标为不可用,回填也一样。"""
    from core.valuation import official_window

    rows = [{"FSRQ": "2026-11-18", "JZZZL": bad}, {"FSRQ": "2026-11-18", "JZZZL": "0.20"},
            {"FSRQ": "2026-11-17", "JZZZL": "0.10"}]
    assert official_window.build_official_window(rows)[0]["20261118"] is None
    assert cl.nav_rates(rows) == {"2026-11-17": 0.1}
    assert cl.nav_rates([{"FSRQ": "2026-11-18", "JZZZL": True}]) == {}          # 布尔值不是涨跌幅


def test_nav_pages_merge_pages_and_isolate_conflicts(monkeypatch):
    pages = {
        1: [{"FSRQ": "2026-11-18", "JZZZL": "0.20"}] + [{"FSRQ": f"2026-10-{d:02d}", "JZZZL": "0.01"} for d in range(1, 20)],
        2: [{"FSRQ": "2026-11-18", "JZZZL": "0.10"}, {"FSRQ": "2026-09-30", "JZZZL": "0.30"}],
    }
    monkeypatch.setattr(cl, "fetch_lsjz_page", lambda session, code, page: pages[page])
    merged = cl._nav_pages(None, "100001", 5)
    assert "2026-11-18" not in merged and merged["2026-09-30"] == 0.3 and len(merged) == 20

    def broken(session, code, page):
        raise cl.InputError("HTTP 500")

    monkeypatch.setattr(cl, "fetch_lsjz_page", broken)
    assert cl._nav_pages(None, "100001", 5) is None


def test_etf_prev_nav_asks_once_per_etf_for_the_previous_trading_day():
    page = json.dumps({"Data": {"LSJZList": [
        {"FSRQ": "2026-11-17", "DWJZ": "4.0000"}, {"FSRQ": "2026-11-16", "DWJZ": "3.9500"},
        {"FSRQ": "2026-11-13", "DWJZ": "3.9000"},
    ]}})
    session = FakeSession([FakeResponse(page), requests.Timeout("slow")])
    needed = [("sh510300", "2026-11-17"), ("sh510300", "2026-11-18"), ("sz159915", "2026-11-18")]
    out = cl._etf_prev_nav(session, needed, enabled=True)
    assert out == {("sh510300", "2026-11-17"): 3.95, ("sh510300", "2026-11-18"): 4.0, ("sz159915", "2026-11-18"): None}
    assert len(session.calls) == 2 and session.calls[0][1]["params"]["fundCode"] == "510300"
    idle = FakeSession([])
    assert cl._etf_prev_nav(idle, needed, enabled=False) == {key: None for key in needed}
    assert idle.calls == []


def test_etf_prev_nav_stops_at_the_request_budget(monkeypatch):
    monkeypatch.setattr(cl, "BASE_CHECK_MAX_REQUESTS", 1)
    session = FakeSession([FakeResponse(json.dumps({"Data": {"LSJZList": [{"FSRQ": "2026-11-17", "DWJZ": "4.0"}]}}))])
    out = cl._etf_prev_nav(session, [("sh510300", "2026-11-18"), ("sz159915", "2026-11-18")], enabled=True)
    assert out == {("sh510300", "2026-11-18"): 4.0, ("sz159915", "2026-11-18"): None}
    assert len(session.calls) == 1


def test_bars_are_final_only_after_the_capture_window_on_trading_days():
    def at(*parts):
        return datetime(*parts, tzinfo=_BEIJING)
    assert cl._bars_final_through(at(2026, 11, 18, 15, 29)) == "2026-11-17"
    assert cl._bars_final_through(at(2026, 11, 18, 15, 30)) == "2026-11-18"
    assert cl._bars_final_through(at(2026, 11, 18, 23, 50)) == "2026-11-18"
    assert cl._bars_final_through(at(2026, 11, 21, 23, 50)) == "2026-11-20"      # 周六


def test_top_up_prefers_funds_without_any_history_and_respects_the_nightly_cap(monkeypatch):
    monkeypatch.setattr(cl, "NEW_FUND_TOPUP_MAX", 2)
    asked = []

    def fake_page(session, fund_code, page):
        asked.append((fund_code, page))
        if fund_code == "100003":
            raise cl.InputError("HTTP 500")
        return [{"FSRQ": "2026-11-17", "JZZZL": "0.10"}, {"FSRQ": "2026-11-16", "JZZZL": "0.20"}]

    monkeypatch.setattr(cl, "fetch_lsjz_page", fake_page)
    history = {"100001": {f"2026-01-{day:02d}": 0.1 for day in range(1, 31)}, "100004": {"2026-11-17": 9.9}}
    full = {f"d{index:03d}": 0.1 for index in range(60)}
    profiles = dict.fromkeys(["100001", "100002", "100003", "100004", "100005"])
    history["100005"] = full
    done = cl._top_up_new_funds(None, history, profiles, {})
    assert done == ["100002"]                                             # 100003 取数失败,不算补上
    assert [code for code, _ in asked] == ["100002", "100003"]            # 先补完全没有历史的,且只补两只
    assert history["100002"] == {"2026-11-17": 0.1, "2026-11-16": 0.2}
    assert "100003" not in history and history["100004"] == {"2026-11-17": 9.9} and history["100005"] == full


def test_top_up_never_writes_dates_that_still_have_a_pending_prediction(monkeypatch):
    """还有预测在等的净值日,必须由每晚的净值观察第一次写入,补历史不能抢先。"""
    monkeypatch.setattr(cl, "fetch_lsjz_page", lambda session, fund_code, page: [
        {"FSRQ": "2026-11-18", "JZZZL": "0.30"}, {"FSRQ": "2026-11-17", "JZZZL": "0.20"},
        {"FSRQ": "2026-11-16", "JZZZL": "0.10"}])
    history = {}
    pending = {("100002", "2026-11-18"): {}, ("100002", "2026-11-17"): {}, ("100009", "2026-11-10"): {}}
    assert cl._top_up_new_funds(None, history, dict.fromkeys(["100002"]), pending) == ["100002"]
    assert history["100002"] == {"2026-11-16": 0.1}
    assert cl._pending_floor(pending) == {"100002": "2026-11-17", "100009": "2026-11-10"}
