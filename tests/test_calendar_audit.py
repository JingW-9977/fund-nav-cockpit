'scripts/calendar_audit.py:年度只读核验工具(深交所月表 / holiday-cn / 港股闸对照)。'
import calendar
import copy
import json
from datetime import date
from pathlib import Path
from unittest import mock

import pytest

from core import trading_calendar
from core.valuation import overseas_sessions
from scripts import calendar_audit as audit

FIXTURES = Path(__file__).resolve().parent / "fixtures"
SZSE = FIXTURES / "szse_monthlist"
HOLIDAY_CN_2026 = FIXTURES / "holiday_cn" / "2026.json"


def _load_szse(name):
    return json.loads((SZSE / f"{name}.json").read_text(encoding="utf-8"))


def _synthetic_month(year, month, *, open_fn=None):
    """按真实格式生成整月行:jybz 字符串、zrxh int(周日=1)。默认取我们自己的判定。"""
    rows = []
    for dom in range(1, calendar.monthrange(year, month)[1] + 1):
        day = date(year, month, dom)
        if open_fn is not None:
            is_open = open_fn(day)
        else:
            try:
                is_open = trading_calendar.is_trading_day(day)
            except NotImplementedError:
                is_open = day.weekday() < 5
        rows.append({"zrxh": day.isoweekday() % 7 + 1, "jybz": "1" if is_open else "0",
                     "jyrq": day.isoformat()})
    return {"data": rows, "nowdate": "2026-10-17"}


def _fetcher(overrides=None, *, open_fn=None):
    calls = []

    def fetch(y, m):
        calls.append((y, m))
        if overrides and m in overrides:
            return copy.deepcopy(overrides[m])
        return _synthetic_month(y, m, open_fn=open_fn)

    fetch.calls = calls
    return fetch


class _Sink:
    def __init__(self):
        self.lines = []

    def __call__(self, text=""):
        self.lines.append(str(text))

    @property
    def text(self):
        return "\n".join(self.lines)


# ---- 深交所月表解析 ----

class TestParseSzseMonth:
    def test_synthetic_feb_fixture(self):
        parsed = audit.parse_szse_month(_load_szse("2024-2"), 2024, 2)
        assert len(parsed) == 29
        assert sum(parsed.values()) == 15
        assert parsed[date(2024, 2, 9)] is False      # 交易所独有休市日
        assert parsed[date(2024, 2, 8)] is True and parsed[date(2024, 2, 19)] is True

    def test_synthetic_dec_fixture_matches_calendar(self):
        parsed = audit.parse_szse_month(_load_szse("2026-12"), 2026, 12)
        assert sum(parsed.values()) == 23
        assert all(parsed[day] == trading_calendar.is_trading_day(day) for day in parsed)

    def test_empty_month_is_unpublished(self):
        assert audit.parse_szse_month(_load_szse("2027-1"), 2027, 1) is None

    def test_weekday_numbering_sunday_is_one(self):
        assert audit.szse_weekday_no(date(2024, 2, 4)) == 1   # 周日
        assert audit.szse_weekday_no(date(2024, 2, 5)) == 2   # 周一
        assert audit.szse_weekday_no(date(2024, 2, 3)) == 7   # 周六

    def test_int_jybz_is_tolerated(self):
        payload = _load_szse("2024-2")
        for row in payload["data"]:
            row["jybz"] = int(row["jybz"])
        assert sum(audit.parse_szse_month(payload, 2024, 2).values()) == 15

    @pytest.mark.parametrize("mutate", [
        lambda p: p["data"][0].update(jybz="x"),
        lambda p: p["data"][0].update(jybz=2),
        lambda p: p["data"][0].update(jybz=True),
        lambda p: p["data"][0].update(zrxh=3),                     # 与星期不符
        lambda p: p["data"][0].update(zrxh="5"),                   # 类型不符
        lambda p: p["data"][0].update(jyrq="2024-03-01"),          # 不在当月
        lambda p: p["data"][0].update(jyrq="2024/02/01"),
        lambda p: p["data"].pop(),                                 # 整月不齐
        lambda p: p["data"].append(dict(p["data"][0])),            # 重复
        lambda p: p.pop("data"),
        lambda p: p["data"].__setitem__(0, "row"),
    ])
    def test_format_errors_raise(self, mutate):
        payload = _load_szse("2024-2")
        mutate(payload)
        with pytest.raises(audit.AuditError):
            audit.parse_szse_month(payload, 2024, 2)


# ---- --cn ----

class TestRunCn:
    def test_full_year_matches_with_rate_limit(self):
        fetch = _fetcher({2: _load_szse("2024-2")})
        sleep = mock.Mock()
        out = _Sink()
        assert audit.run_cn(2024, fetch=fetch, sleep=sleep, out=out) == audit.EXIT_OK
        assert fetch.calls == [(2024, m) for m in range(1, 13)]     # ≤12 次
        assert sleep.call_count == 11
        assert all(call.args[0] >= 0.8 for call in sleep.call_args_list)
        assert "全年逐日一致" in out.text

    def test_reports_missing_exchange_only_closure(self, monkeypatch):
        """补表前(交易所独有休市日表为空)2024-02-09 应被报为 szse_closed_ours_open,退出 1。"""
        monkeypatch.setattr(trading_calendar, "_EXCHANGE_ONLY_CLOSURES", frozenset())
        fetch = _fetcher({2: _load_szse("2024-2")})
        out = _Sink()
        assert audit.run_cn(2024, fetch=fetch, sleep=lambda _s: None, out=out) == audit.EXIT_DIFF
        assert "✗ szse_closed_ours_open 2024-02-09" in out.text
        assert "_EXCHANGE_ONLY_CLOSURES" in out.text

    def test_szse_open_ours_closed(self):
        holiday = date(2024, 10, 1)
        fetch = _fetcher(open_fn=lambda d: d == holiday or trading_calendar.is_trading_day(d))
        out = _Sink()
        assert audit.run_cn(2024, fetch=fetch, sleep=lambda _s: None, out=out) == audit.EXIT_DIFF
        assert "✗ szse_open_ours_closed 2024-10-01" in out.text

    def test_unpublished_month_stops_and_exits_3(self):
        fetch = _fetcher({1: _load_szse("2027-1")})
        sleep = mock.Mock()
        out = _Sink()
        assert audit.run_cn(2027, fetch=fetch, sleep=sleep, out=out) == audit.EXIT_INCOMPLETE
        assert fetch.calls == [(2027, 1)]
        sleep.assert_not_called()
        assert "szse_unpublished" in out.text

    def test_unpublished_later_month(self):
        fetch = _fetcher({12: {"data": [], "nowdate": "2026-10-17"}})
        out = _Sink()
        assert audit.run_cn(2026, fetch=fetch, sleep=lambda _s: None, out=out) == audit.EXIT_INCOMPLETE
        assert len(fetch.calls) == 12
        assert "2026-12" in out.text

    def test_diff_beats_unpublished(self, monkeypatch):
        monkeypatch.setattr(trading_calendar, "_EXCHANGE_ONLY_CLOSURES", frozenset())
        fetch = _fetcher({2: _load_szse("2024-2"), 3: {"data": []}})
        assert audit.run_cn(2024, fetch=fetch, sleep=lambda _s: None, out=_Sink()) == audit.EXIT_DIFF

    @pytest.mark.usefixtures("cn_calendar_coverage_2026")
    def test_ours_uncovered_exits_3(self):
        out = _Sink()
        assert audit.run_cn(2027, fetch=_fetcher(), sleep=lambda _s: None, out=out) == audit.EXIT_INCOMPLETE
        assert "ours_uncovered" in out.text

    def test_format_error_exits_2(self):
        bad = _load_szse("2024-2")
        bad["data"][4]["zrxh"] = 1          # 2024-02-05 是周一(应为 2)
        fetch = _fetcher({2: bad})
        out = _Sink()
        assert audit.run_cn(2024, fetch=fetch, sleep=lambda _s: None, out=out) == audit.EXIT_ERROR
        assert fetch.calls == [(2024, 1), (2024, 2)]
        assert "zrxh" in out.text

    def test_fetch_error_exits_2(self):
        def fetch(_y, _m):
            raise audit.AuditError("SZSE 2024-1 请求失败:timed out")
        out = _Sink()
        assert audit.run_cn(2024, fetch=fetch, sleep=lambda _s: None, out=out) == audit.EXIT_ERROR
        assert "请求失败" in out.text


class _FakeResponse:
    def __init__(self, body):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TestFetchSzseMonth:
    def test_request_shape(self, monkeypatch):
        seen = {}

        def fake_open(req, timeout):
            seen["url"] = req.full_url
            seen["headers"] = dict(req.header_items())
            seen["timeout"] = timeout
            return _FakeResponse((SZSE / "2024-2.json").read_bytes())

        monkeypatch.setattr(audit._NO_REDIRECT_OPENER, "open", fake_open)
        payload = audit.fetch_szse_month(2024, 2)
        assert len(payload["data"]) == 29
        assert seen["url"] == "https://www.szse.cn/api/report/exchange/onepersistenthour/monthList?month=2024-2"
        assert seen["timeout"] == 15
        assert "User-agent" in seen["headers"] and "Referer" in seen["headers"]

    def test_network_error(self, monkeypatch):
        def fake_open(req, timeout):
            raise OSError("connection reset")

        monkeypatch.setattr(audit._NO_REDIRECT_OPENER, "open", fake_open)
        with pytest.raises(audit.AuditError):
            audit.fetch_szse_month(2024, 2)

    def test_non_json_body(self, monkeypatch):
        monkeypatch.setattr(audit._NO_REDIRECT_OPENER, "open",
                            lambda req, timeout: _FakeResponse(b"<html>blocked</html>"))
        with pytest.raises(audit.AuditError):
            audit.fetch_szse_month(2024, 2)


# ---- --holiday-cn ----

def _write_holiday_cn(tmp_path, payload, name="x.json"):
    path = tmp_path / name
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


class TestHolidayCn:
    def test_2026_fixture_matches_upstream(self):
        out = _Sink()
        assert audit.run_holiday_cn(HOLIDAY_CN_2026, out=out) == audit.EXIT_OK
        assert "上游 chinese_calendar" in out.text

    def test_missing_holiday_is_reported(self, tmp_path):
        payload = json.loads(HOLIDAY_CN_2026.read_text(encoding="utf-8"))
        payload["days"] = [d for d in payload["days"] if d["date"] != "2026-10-07"]
        out = _Sink()
        assert audit.run_holiday_cn(_write_holiday_cn(tmp_path, payload), out=out) == audit.EXIT_DIFF
        assert "2026-10-07" in out.text

    def test_empty_year_is_incomplete(self, tmp_path):
        payload = {"year": 2027, "papers": [], "days": []}
        assert audit.run_holiday_cn(_write_holiday_cn(tmp_path, payload), out=_Sink()) == audit.EXIT_INCOMPLETE

    @pytest.mark.usefixtures("cn_calendar_coverage_2026")
    def test_uncovered_year_is_incomplete(self, tmp_path):
        payload = {"year": 2027, "papers": ["https://www.gov.cn/x.htm"],
                   "days": [{"name": "元旦", "date": "2027-01-01", "isOffDay": True}]}
        out = _Sink()
        assert audit.run_holiday_cn(_write_holiday_cn(tmp_path, payload), out=out) == audit.EXIT_INCOMPLETE
        assert "未覆盖" in out.text

    @pytest.mark.parametrize("payload", [
        [],
        {"year": "2026", "papers": [], "days": []},
        {"year": 2026, "papers": "x", "days": []},
        {"year": 2026, "papers": [], "days": {}},
        {"year": 2026, "papers": [], "days": [{"date": "2027-01-01", "isOffDay": True}]},
        {"year": 2026, "papers": [], "days": [{"date": "2026-01-01", "isOffDay": "true"}]},
        {"year": 2026, "papers": [], "days": [{"date": "20260101", "isOffDay": True}]},
        {"year": 2026, "papers": [], "days": [{"date": "2026-01-01", "isOffDay": True},
                                               {"date": "2026-01-01", "isOffDay": True}]},
    ])
    def test_malformed_file_exits_2(self, tmp_path, payload):
        out = _Sink()
        assert audit.run_holiday_cn(_write_holiday_cn(tmp_path, payload), out=out) == audit.EXIT_ERROR
        assert "✗ ERROR" in out.text

    def test_unreadable_file_exits_2(self, tmp_path):
        assert audit.run_holiday_cn(tmp_path / "missing.json", out=_Sink()) == audit.EXIT_ERROR

    def test_emit_overlay_draft_becomes_valid_entry_once_published_is_filled(self):
        out = _Sink()
        audit.run_holiday_cn(HOLIDAY_CN_2026, emit_overlay=True, out=out)
        draft = audit.overlay_entry_draft(audit.load_holiday_cn(HOLIDAY_CN_2026))
        assert draft in out.text
        namespace = {}
        exec("entries = {\n" + draft + "\n}", namespace)  # 只执行本测试刚生成的字面量草稿
        entry = namespace["entries"][2026]
        assert trading_calendar._overlay_entry_problems(2026, entry) != []   # 占位 published 校验不过
        entry["published"] = "2025-11-04"
        assert trading_calendar._overlay_entry_problems(2026, entry) == []
        assert entry["days"] == audit.load_holiday_cn(HOLIDAY_CN_2026).days


# ---- --hk-gate ----

class TestHkGate:
    def test_2026_reports_known_diffs(self):
        out = _Sink()
        assert audit.run_hk_gate(2026, out=out) == audit.EXIT_OK
        for ymd in ("20260403", "20260407", "20260525", "20260622", "20260701", "20261019", "20261225"):
            assert ymd in out.text
        assert "结论不同 7 天" in out.text

    def test_looser_gate_is_flagged(self, monkeypatch):
        monkeypatch.setattr(overseas_sessions, "hk_multi_session_gate", lambda _target: None)
        out = _Sink()
        assert audit.run_hk_gate(2026, out=out) == audit.EXIT_DIFF
        assert "20261008" in out.text

    @pytest.mark.usefixtures("cn_calendar_coverage_2026")
    def test_uncovered_year_is_incomplete(self):
        assert audit.run_hk_gate(2027, out=_Sink()) == audit.EXIT_INCOMPLETE


# ---- CLI ----

class TestMain:
    def test_requires_exactly_one_mode(self):
        with pytest.raises(SystemExit):
            audit.main([])
        with pytest.raises(SystemExit):
            audit.main(["--cn", "2024", "--hk-gate", "2026"])

    def test_emit_overlay_needs_holiday_cn(self):
        with pytest.raises(SystemExit):
            audit.main(["--hk-gate", "2026", "--emit-overlay"])

    def test_dispatch(self, monkeypatch):
        monkeypatch.setattr(audit, "run_cn", lambda year: ("cn", year))
        monkeypatch.setattr(audit, "run_holiday_cn", lambda path, emit_overlay: ("hcn", path, emit_overlay))
        monkeypatch.setattr(audit, "run_hk_gate", lambda year: ("hk", year))
        assert audit.main(["--cn", "2027"]) == ("cn", 2027)
        assert audit.main(["--holiday-cn", "f.json", "--emit-overlay"]) == ("hcn", "f.json", True)
        assert audit.main(["--hk-gate", "2026"]) == ("hk", 2026)
