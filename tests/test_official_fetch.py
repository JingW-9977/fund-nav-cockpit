"""v1.13.9 阶段 C 第一批 C1:子步抽取行为逐字不变。

- `official_fetch.parse_official_records` 除缺失的分红证据外，与 v1.13.8 `get_actual_nav` 内联整理逻辑逐键逐值一致
  (下方 `_legacy_parse` 是 main `b46ad613` 的原样副本,只为对照;不要随实现改它);
- `get_actual_nav` 的缓存 / 去重日志 / 磁盘回退顺序不变;
- `nav_confirm_log.plan_events` 不改传入账本,且 plan + apply 与 v1.13.8 `observe_batch` 写盘结果逐字节一致
  (`_EXPECTED_FILES` 由 main `b46ad613` 的 `nav_confirm_log.py` 对同一组场景生成后固化)。
"""
import copy
import hashlib
import logging
from decimal import Decimal

import pytest

from core import config
from core import dividend_events
from core import nav_confirm_log as ncl
from core.engine import monitor as monitor_mod
from core.engine import official_fetch
from core.engine.monitor import LiveMonitorEngine
from core.money import D
from core.valuation import official_sanity, official_window


# ── parse_official_records ────────────────────────────────────────────────────
def _legacy_parse(records):
    """main b46ad613 `get_actual_nav` 网络分支整理逻辑的原样副本(对照组)。"""
    if len(records) >= 2:
        result = {
            "rate": official_window._rate(records[0].get("JZZZL")),
            "nav": D(records[0]["DWJZ"]),
            "ljjz": D(records[0].get("LJJZ") or records[0]["DWJZ"]),
            "date": records[0].get("FSRQ") or "",
            "base_nav": D(records[1]["DWJZ"]),
            "base_date": records[1].get("FSRQ") or "",
        }
        if len(records) >= 3:
            result["prev_rate"] = official_window._rate(records[1].get("JZZZL"))
        event = dividend_events.record_has_event(records[0])
        if event is not None:
            result[official_sanity.NAV_EVENT_KEY] = event
        prev_ljjz_raw = records[1].get("LJJZ")
        if prev_ljjz_raw not in (None, "", "--"):
            try:
                result["prev_ljjz"] = D(prev_ljjz_raw)
            except Exception:  # noqa: BLE001
                pass
        window, win_diag = official_window.build_official_window(records)
        result[official_window.OFFICIAL_WINDOW_KEY] = window
        return result, win_diag
    return None, {}


def _rec(day, nav, rate="0.50", ljjz=None, **extra):
    row = {"FSRQ": day, "DWJZ": nav, "LJJZ": ljjz if ljjz is not None else nav, "JZZZL": rate}
    row.update(extra)
    return row


_RECORD_CASES = {
    "two_rows": [_rec("2026-10-12", "1.1000"), _rec("2026-10-09", "1.0945", "0.10")],
    "three_rows_prev_rate": [_rec("2026-10-12", "1.1000"), _rec("2026-10-09", "1.0945", "0.10"),
                             _rec("2026-10-08", "1.0934", "-0.20")],
    "rate_dash": [_rec("2026-10-12", "1.1000", "--"), _rec("2026-10-09", "1.0945", "")],
    "rate_non_finite": [_rec("2026-10-12", "1.1000", "1e400"), _rec("2026-10-09", "1.0945", "abc"),
                        _rec("2026-10-08", "1.0934", "1e400")],
    "rate_bool": [_rec("2026-10-12", "1.1000", True), _rec("2026-10-09", "1.0945")],
    "cash_dividend": [_rec("2026-10-12", "1.0500", "0.10", FHFCZ="0.05", FHFCBZ=""),
                      _rec("2026-10-09", "1.0945", "0.10")],
    "share_conversion": [_rec("2026-10-12", "1.0000", "0.00", FHFCZ="1.0945", FHFCBZ="106"),
                         _rec("2026-10-09", "1.0945", "0.10")],
    "bad_dividend_marker": [_rec("2026-10-12", "1.1000", FHFCBZ="xx"), _rec("2026-10-09", "1.0945")],
    "prev_ljjz_dash": [_rec("2026-10-12", "1.1000"), _rec("2026-10-09", "1.0945", ljjz="--")],
    "ljjz_missing_uses_dwjz": [{"FSRQ": "2026-10-12", "DWJZ": "1.1000", "JZZZL": "0.5"},
                               {"FSRQ": "2026-10-09", "DWJZ": "1.0945", "JZZZL": "0.1"}],
    "fsrq_none": [_rec(None, "1.1000"), _rec(None, "1.0945")],
    "window_same_day_conflict": [_rec("2026-10-12", "1.1000", "0.50"), _rec("2026-10-12", "1.1000", "0.60"),
                                 _rec("2026-10-09", "1.0945", "0.10")],
    "window_pseudo_date": [_rec("2026-10-12", "1.1000"), _rec("2026x10x09", "1.0945"),
                           _rec("2026-10-08", "1.0934", "0.20")],
}


@pytest.mark.parametrize("name", sorted(set(_RECORD_CASES) - {"window_same_day_conflict", "fsrq_none", "window_pseudo_date"}))
def test_parse_matches_legacy_inline_logic(name):
    records = _RECORD_CASES[name]
    expected = _legacy_parse(copy.deepcopy(records))
    # 旧对照组保持原样，仅明确剔除旧逻辑从缺失字段推断的两种证据。
    if "FHFCZ" not in records[0]:
        expected[0].pop(official_sanity.NAV_EVENT_KEY, None)
    if "LJJZ" not in records[0]:
        expected[0].pop("prev_ljjz", None)
    actual = official_fetch.parse_official_records(copy.deepcopy(records))
    assert actual == expected
    # 键顺序也一致(下游 json 落盘与 same_persisted 依赖它)
    assert list(actual[0]) == list(expected[0])


@pytest.mark.parametrize("records", [[], [_rec("2026-10-12", "1.1000")]])
def test_parse_short_records_returns_none(records):
    assert official_fetch.parse_official_records(records) == (None, {})


def test_parse_bad_money_still_raises_like_legacy():
    records = [{"FSRQ": "2026-10-12", "JZZZL": "0.5"}, _rec("2026-10-09", "1.0945")]
    with pytest.raises(KeyError):
        _legacy_parse(records)
    with pytest.raises(KeyError):
        official_fetch.parse_official_records(records)


@pytest.mark.parametrize("records", [
    # 最新行单位净值空 / 横杠 / 0 / 负 / 非数字 / 非有限
    [_rec("2026-10-12", ""), _rec("2026-10-09", "1.0945")],
    [_rec("2026-10-12", "--"), _rec("2026-10-09", "1.0945")],
    [_rec("2026-10-12", "0"), _rec("2026-10-09", "1.0945")],
    [_rec("2026-10-12", "-1.1"), _rec("2026-10-09", "1.0945")],
    [_rec("2026-10-12", "abc"), _rec("2026-10-09", "1.0945")],
    [_rec("2026-10-12", "NaN"), _rec("2026-10-09", "1.0945")],
    [_rec("2026-10-12", True), _rec("2026-10-09", "1.0945")],
    # 前一行单位净值非法(base_nav 用于结算与分红判断)
    [_rec("2026-10-12", "1.1000"), _rec("2026-10-09", "")],
    [_rec("2026-10-12", "1.1000"), _rec("2026-10-09", "0.0000")],
    # 累计净值有值但非法:不拿单位净值冒充
    [_rec("2026-10-12", "1.1000", ljjz="--"), _rec("2026-10-09", "1.0945")],
    [_rec("2026-10-12", "1.1000", ljjz="0"), _rec("2026-10-09", "1.0945")],
    # Review R1:前一行有值但非法的累计净值同样整份拒绝(原先 D() 变成 0)
    [_rec("2026-10-12", "1.1000"), _rec("2026-10-09", "1.0945", ljjz="坏值")],
])
def test_parse_rejects_non_positive_or_missing_nav(records):
    """v1.15.3:空 / 非正 / 非数字净值整份拒绝(抛 ValueError),不再经 D() 变成 0。"""
    with pytest.raises(ValueError):
        official_fetch.parse_official_records(copy.deepcopy(records))


def test_parse_ljjz_empty_string_still_uses_dwjz():
    records = [_rec("2026-10-12", "1.1000", ljjz=""), _rec("2026-10-09", "1.0945")]
    actual, _ = official_fetch.parse_official_records(records)
    assert actual["ljjz"] == Decimal("1.1000") and actual["nav"] == Decimal("1.1000")


def test_official_fetch_has_no_web_or_io_imports():
    import ast
    import inspect
    tree = ast.parse(inspect.getsource(official_fetch))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add(node.module or "")
    assert not any(n == "web" or n.startswith("web.") for n in names)
    assert not names & {"requests", "core.data", "core.config", "os", "pathlib"}


@pytest.mark.parametrize("change, expected", [
    ({}, True), ({"rate": float("inf")}, True), ({"rate": float("nan")}, True),
    ({"rate": 0.0}, False), ({"rate": -3.13}, False), ({"date": ""}, False),
    ({"base_nav": "--"}, False), ({"nav": Decimal("NaN")}, False), ({"nav": 0}, False),
])
def test_is_rate_pending(change, expected):
    actual = {"date": "2026-11-24", "nav": D("1"), "base_nav": D("1.02"), "rate": None, **change}
    assert official_fetch.is_rate_pending(actual) is expected


# ── get_actual_nav 接线 ───────────────────────────────────────────────────────
@pytest.fixture
def fake_nav(monkeypatch):
    state = {"records": _RECORD_CASES["three_rows_prev_rate"], "calls": 0, "raise": None}

    def fake(code, page_size=3):
        state["calls"] += 1
        if state["raise"] is not None:
            raise state["raise"]
        return copy.deepcopy(state["records"])

    monkeypatch.setattr(monitor_mod.FETCHER, "get_nav_raw", fake)
    return state


def test_get_actual_nav_returns_parsed_result_and_caches(fake_nav):
    engine = LiveMonitorEngine()
    got = engine.get_actual_nav("000001")
    expected, _ = _legacy_parse(copy.deepcopy(fake_nav["records"]))
    assert expected.pop(official_sanity.NAV_EVENT_KEY) is False
    assert got == expected
    assert official_sanity.nav_event(got) is False  # 两日累计净值仍可核实普通日
    assert engine._nav_cache.get("000001") is got
    # 5 min 短 TTL 内第二次直接命中进程缓存,不再出网
    assert engine.get_actual_nav("000001") is got
    assert fake_nav["calls"] == 1


def test_pending_retry_uses_current_disk_and_restart_starts_new_window(fake_nav, monkeypatch):
    from core.valuation import official_guard

    engine = LiveMonitorEngine()
    now = 0
    monkeypatch.setattr(monitor_mod, "monotonic", lambda: now)
    fake_nav["records"] = [_rec("2026-10-12", "1.10", ""), _rec("2026-10-09", "1.09")]
    cache = {"000001": {"actual": {"date": "2026-10-09", "nav": D("1.09")}}}
    assert engine._fetch_nav_worker("000001", cache)[1:] == (cache["000001"]["actual"], official_guard.SOURCE_DISK_FALLBACK)
    now = 299
    assert engine.get_actual_nav("000001") is None
    # 另一个进程已经写下完整值，等待中的引擎每轮回读调用方给的磁盘视图。
    cache["000001"]["actual"] = {"date": "2026-10-12", "nav": D("1.10"), "rate": 0.92}
    assert engine._fetch_nav_worker("000001", cache)[1:] == (cache["000001"]["actual"], official_guard.SOURCE_DISK_FALLBACK)
    assert fake_nav["calls"] == 1
    now = 300
    assert engine.get_actual_nav("000001") is None and fake_nav["calls"] == 2
    now = 1200
    restarted = LiveMonitorEngine()
    assert restarted.get_actual_nav("000001") is None
    now = 1800
    assert engine.get_actual_nav("000001")["rate"] is None
    assert restarted.get_actual_nav("000001") is None
    now = 2999
    assert restarted.get_actual_nav("000001") is None
    now = 3000
    assert restarted.get_actual_nav("000001")["date"] == "2026-10-12"
    # 上一日已经放行，新净值日仍有独立的半小时。
    restarted._nav_cache_ts["000001"] = 0
    fake_nav["records"][0]["FSRQ"] = "2026-10-13"
    assert restarted.get_actual_nav("000001") is None


def test_failed_refetch_stays_throttled_and_keeps_original_deadline(fake_nav, monkeypatch):
    engine = LiveMonitorEngine()
    rows = [_rec("2026-10-12", "1.10", ""), _rec("2026-10-09", "1.09")]
    fake_nav["records"] = rows
    now = 0
    monkeypatch.setattr(monitor_mod, "monotonic", lambda: now)
    assert engine.get_actual_nav("000001") is None
    for now, response, calls in [(300, [], 2), (301, [], 2), (600, [], 3), (1610, [], 4),
                                 (1799, rows, 4), (1800, [], 5), (1801, rows, 5)]:
        fake_nav["records"] = response
        assert engine.get_actual_nav("000001") is None
        assert fake_nav["calls"] == calls
    now = 2100
    assert engine.get_actual_nav("000001")["rate"] is None


def test_complete_disk_rate_survives_timeout_and_cached_partial(fake_nav, monkeypatch):
    from core.valuation import official_guard

    engine = LiveMonitorEngine()
    fake_nav["records"] = [_rec("2026-10-12", "1.10", ""), _rec("2026-10-09", "1.09")]
    complete_rows = copy.deepcopy(fake_nav["records"])
    complete_rows[0]["JZZZL"] = "0.92"
    complete_rows[1]["JZZZL"] = ""
    disk, _ = official_fetch.parse_official_records(complete_rows)
    fake_nav["records"][1]["JZZZL"] = "1.01"
    cache = {"000001": {"actual": disk}}
    now = 0
    monkeypatch.setattr(monitor_mod, "monotonic", lambda: now)
    assert engine.get_actual_nav("000001") is None
    now = 1800
    _, merged, source = engine._fetch_nav_worker("000001", cache)
    assert (merged["rate"], source) == (0.92, official_guard.SOURCE_DISK_FALLBACK)
    assert official_window.pairable_rates(merged) == {"20261009": 1.01}
    # 其它基金有独立期限。本进程已经采纳空涨幅后，别的进程再补齐，缓存命中也应保留盘上完整值。
    assert engine.get_actual_nav("000002") is None
    now = 3600
    partial = engine.get_actual_nav("000002")
    assert partial["rate"] is None
    other_cache = {"000002": {"actual": disk}}
    # 磁盘缺旧日的标签，缓存响应刚补齐：命中也保留它，当前日的不可配对标志仍取原始窗口。
    disk[official_window.OFFICIAL_WINDOW_KEY]["20261009"] = None
    _, warm, source = engine._fetch_nav_worker("000002", other_cache)
    assert (warm["rate"], source) == (0.92, official_guard.SOURCE_DISK_FALLBACK)
    assert official_window.pairable_rates(warm) == {"20261009": 1.01}
    # 两份已有涨幅不一致时不用旧缓存覆盖磁盘，过五分钟以本次网络历史窗口定夺。
    disk[official_window.OFFICIAL_WINDOW_KEY]["20261009"] = 2.0
    assert engine._fetch_nav_worker("000002", other_cache)[1] is disk
    monkeypatch.setattr(engine, "_nav_cache_ttl", lambda day: 86400)
    engine._nav_cache_ts["000002"] -= 301
    rows = fake_nav["records"]
    fake_nav["records"] = []
    calls = fake_nav["calls"]
    for advance, expected_calls in [(0, 1), (1, 1), (299, 2), (1, 2)]:
        now += advance
        assert engine._fetch_nav_worker("000002", other_cache)[1:] == (disk, official_guard.SOURCE_DISK_FALLBACK)
        assert fake_nav["calls"] == calls + expected_calls
    now += 299
    fake_nav["records"] = rows
    rows[1]["JZZZL"] = "1.23"
    _, refreshed, _ = engine._fetch_nav_worker("000002", other_cache)
    assert official_window.pairable_rates(refreshed) == {"20261009": 1.23}
    # 上游同日修订单位净值：旧的完整涨幅属于另一笔，放行本次实际响应。
    fake_nav["records"][0]["DWJZ"] = "1.12"
    engine._nav_cache_ts["000001"] = 0
    new = engine._fetch_nav_worker("000001", cache)
    assert (new[1]["nav"], new[1]["rate"], new[2]) == (D("1.12"), None, official_guard.SOURCE_NETWORK)


def test_get_actual_nav_short_records_falls_back_to_disk(fake_nav):
    fake_nav["records"] = [_rec("2026-10-12", "1.1000")]
    disk = {"date": "2026-10-09", "nav": D("1.0945"), "base_nav": D("1.09"), "rate": 0.1}
    engine = LiveMonitorEngine()
    assert engine.get_actual_nav("000001", cache={"000001": {"actual": disk}}) is disk
    assert engine.get_actual_nav("000002") is None
    assert engine._nav_cache.get("000001") is None


def test_get_actual_nav_parse_error_logs_and_falls_back(fake_nav, caplog):
    fake_nav["records"] = [{"FSRQ": "2026-10-12", "JZZZL": "0.5"}, _rec("2026-10-09", "1.0945")]
    disk = {"date": "2026-10-09", "nav": D("1.0945"), "base_nav": D("1.09"), "rate": 0.1}
    engine = LiveMonitorEngine()
    with caplog.at_level(logging.WARNING, logger=monitor_mod.logger.name):
        assert engine.get_actual_nav("000001", cache={"000001": {"actual": disk}}) is disk
    assert any("净值接口异常" in r.getMessage() for r in caplog.records)


def test_get_actual_nav_blank_nav_keeps_disk_value(fake_nav):
    """v1.15.3:最新行净值为空时整份拒绝,回退盘上可信旧值,不写进程缓存(旧实现会把 0 当官净)。"""
    fake_nav["records"] = [_rec("2026-10-13", "", "0.80"), _rec("2026-10-12", "1.1000")]
    disk = {"date": "2026-10-12", "nav": D("1.1000"), "base_nav": D("1.0945"), "rate": 0.5}
    engine = LiveMonitorEngine()
    assert engine.get_actual_nav("000001", cache={"000001": {"actual": disk}}) is disk
    assert engine._nav_cache.get("000001") is None


@pytest.mark.parametrize("field,other", [("JZZZL", "0.60"), ("DWJZ", "1.2"), ("LJJZ", "1.2"), ("FHFCZ", "0.1")])
def test_duplicate_latest_either_order_rejects_conflicts_and_preserves_slot(field, other):
    first, _, previous = _RECORD_CASES["window_same_day_conflict"]
    duplicate = {**first, field: other}
    for rows in ([first, duplicate, previous], [duplicate, previous, first]):
        result, diag = official_fetch.parse_official_records(rows)
        assert result is None and diag["unusable"] == ["20261012"]
    old = _legacy_parse([first, duplicate, previous])[0]
    entry = {"pending_estimates": {"20261012": {"rate": 1.0, "source": "拟合"}}}
    assert not LiveMonitorEngine._record_error_history(entry, "20261012", old["rate"], "拟合", act=old)
    assert "20261012" in entry["pending_estimates"]
    clean, _ = official_fetch.parse_official_records([first, first, previous])
    assert clean["base_date"] == previous["FSRQ"] and clean["base_nav"] == D(previous["DWJZ"])
    assert LiveMonitorEngine._record_error_history(entry, "20261012", clean["rate"], "拟合", act=clean)
    assert official_fetch.parse_official_records([first, first])[0] is None


def test_get_actual_nav_unusable_window_logged_once(fake_nav, caplog):
    fake_nav["records"] = _RECORD_CASES["window_same_day_conflict"]
    engine = LiveMonitorEngine()
    with caplog.at_level(logging.WARNING, logger=monitor_mod.logger.name):
        engine.get_actual_nav("000001")
        engine._nav_cache.discard("000001")
        engine.get_actual_nav("000001")
    hits = [r for r in caplog.records if "官净窗口存在不可配对日期" in r.getMessage()]
    assert len(hits) == 1


# ── plan_events ≡ v1.13.8 observe_batch ───────────────────────────────────────
def _act(date, nav, base_nav, rate, base_date=None, prev_rate=None):
    act = {"date": date, "nav": None if nav is None else Decimal(nav),
           "base_nav": None if base_nav is None else Decimal(base_nav), "rate": rate}
    if base_date is not None:
        act["base_date"] = base_date
    if prev_rate is not None:
        act["prev_rate"] = prev_rate
    return act


def _ev(nav_date, booked, nav, base_nav, rate, **extra):
    return {"nav_date": nav_date, "booked_date": booked, "nav": nav, "base_nav": base_nav, "rate": rate, **extra}


TODAY = "2026-10-12"
SCENARIOS = {
    # 首见:只记基线不产事件
    "first_seen": (None, {"000001": _act("2026-10-12", "1.1000", "1.0000", 10.0, "2026-10-09")}),
    # 前进:base_date == last
    "forward": ({"funds": {"000002": {"last_seen_date": "2026-10-09", "last_seen_nav": "1.0000",
                                       "last_seen_rate": 0.5, "events": []}}},
                {"000002": _act("2026-10-12", "1.1000", "1.0000", 10.0, "2026-10-09", 0.5)}),
    # 同日修订:同一净值日净值变了
    "same_day_revision": ({"funds": {"000003": {
        "last_seen_date": "2026-10-12", "last_seen_nav": "1.1000", "last_seen_rate": 10.0,
        "events": [_ev("2026-10-12", "2026-10-12", "1.1000", "1.0000", 10.0)]}}},
        {"000003": _act("2026-10-12", "1.2000", "1.0000", 20.0, "2026-10-09")}),
    # 桥接:last < base_date < date
    "bridge": ({"funds": {"000004": {"last_seen_date": "2026-10-08", "last_seen_nav": "1.0000",
                                      "last_seen_rate": 0.0, "events": []}}},
               {"000004": _act("2026-10-12", "1.1000", "1.0500", 4.76, "2026-10-09", 5.0)}),
    # 冲销:base_date < last(上次入账的 10-11 已不在上游列表里)→ 先冲销 10-11 再从 base_nav 记主事件
    "reversal": ({"funds": {"000005": {
        "last_seen_date": "2026-10-11", "last_seen_nav": "1.1000", "last_seen_rate": 4.76,
        "events": [_ev("2026-10-09", "2026-10-09", "1.0500", "1.0000", 5.0),
                   _ev("2026-10-11", "2026-10-11", "1.1000", "1.0500", 4.76)]}}},
        {"000005": _act("2026-10-12", "1.1500", "1.0500", 9.52, "2026-10-09")}),
    # 未来日期:不写
    "future_date": ({"funds": {"000006": {"last_seen_date": "2026-10-09", "last_seen_nav": "1.0000",
                                           "last_seen_rate": 0.5, "events": []}}},
                    {"000006": _act("2026-10-20", "1.1000", "1.0000", 10.0, "2026-10-09")}),
    # 要素缺失:不动基线
    "missing_fields": ({"funds": {"000007": {"last_seen_date": "2026-10-09", "last_seen_nav": "1.0000",
                                              "last_seen_rate": 0.5, "events": []}}},
                       {"000007": _act("2026-10-12", None, "1.0000", 10.0, "2026-10-09")}),
}


def _combined():
    funds, acts = {}, {}
    for pre, batch in SCENARIOS.values():
        if pre is not None:
            funds.update(copy.deepcopy(pre["funds"]))
        acts.update(copy.deepcopy(batch))
    return {"funds": funds}, acts


def _run_observe(module, tmp_path, monkeypatch, pre, acts, name):
    path = tmp_path / f"{name}.json"
    monkeypatch.setattr(module, "_LOG_FILE", path)
    module._reset_mem_cache()
    if pre is not None:
        config.save_json_file(path, copy.deepcopy(pre))
    appended = module.observe_batch(copy.deepcopy(acts), TODAY)
    module._reset_mem_cache()
    return appended, (path.read_bytes() if path.exists() else None)


# main b46ad613 nav_confirm_log.observe_batch 对上面场景的(新增事件数, 写盘 sha256);`future_date` / `missing_fields`
# 是「不写」场景,sha256 即前态文件本身。生成方法见任务书 §9(用 `git show b46ad613:core/nav_confirm_log.py` 跑同一组场景)。
_EXPECTED_FILES = {
    "bridge": (2, "0906b82011211e5d1c6e64d1d9aac225478cdb236afaba404f868bbab50bb490"),
    "combined": (6, "904cb1bb20e8d213cf435717f29bc1d2afd1ca5918dd2249ec43f6eaeda67801"),
    "first_seen": (0, "88b48268176f1949dca5fee4b1039bdd29a82d7fc441157900689ef64bb76137"),
    "forward": (1, "16551d87f9983632cd2df115fbc1abc8bab5726e1f1ade45a8df60c4eee3788e"),
    "future_date": (0, "d8f4784ddca5f1e718f1ca9702e320223124085fe9d8c078d2a70f57d22e21e5"),
    "missing_fields": (0, "97f7403917c1460a011abfa4bae0bb9d48c859de8088270be5ea0dc588aa1930"),
    "reversal": (2, "bf25761d8eb3d08e7c02ad988d26ec7463657ad4adac9846cc6cd5405fe295f2"),
    "same_day_revision": (1, "35eb14ffe463c5bc082937baba2ae89fcf115c862562f60bc40ab98276020e7b"),
}


@pytest.mark.parametrize("name", sorted(list(SCENARIOS) + ["combined"]))
def test_observe_batch_bytes_match_v1138(name, tmp_path, monkeypatch):
    pre, acts = _combined() if name == "combined" else SCENARIOS[name]
    appended, data = _run_observe(ncl, tmp_path, monkeypatch, pre, acts, name)
    expected_appended, expected_sha = _EXPECTED_FILES[name]
    assert appended == expected_appended
    assert (hashlib.sha256(data).hexdigest() if data is not None else None) == expected_sha


@pytest.mark.parametrize("name", sorted(list(SCENARIOS) + ["combined"]))
def test_plan_then_apply_equals_observe_batch(name, tmp_path, monkeypatch):
    pre, acts = _combined() if name == "combined" else SCENARIOS[name]
    appended, data = _run_observe(ncl, tmp_path, monkeypatch, pre, acts, name)
    # 同一前态(按 observe_batch 一样从 JSON 读回,金额是字符串):plan(纯函数)→ 手动 apply → 剪枝 → 落盘,
    # 结果与 observe_batch 逐字节相同。
    pre_file = tmp_path / f"{name}-pre.json"
    out = tmp_path / f"{name}-applied.json"
    disk_pre = {}
    if pre is not None:
        config.save_json_file(pre_file, copy.deepcopy(pre))
        config.save_json_file(out, copy.deepcopy(pre))
        disk_pre = config.load_json_file(pre_file, {})
    funds = disk_pre.setdefault("funds", {})
    frozen = copy.deepcopy(funds)
    plan = ncl.plan_events(funds, copy.deepcopy(acts), TODAY)
    assert funds == frozen, "plan_events 不得就地修改传入账本"
    assert plan.appended == appended
    assert sum(len(v) for v in plan.events_by_code.values()) == appended
    for code, ent in plan.baseline.items():
        funds[code] = ent
    dirty = bool(plan.baseline)
    if ncl._prune(funds, TODAY):
        dirty = True
    if dirty:
        config.save_json_file(out, disk_pre)
    assert (out.read_bytes() if out.exists() else None) == data


def test_plan_events_reports_new_events_per_code():
    pre, acts = SCENARIOS["bridge"]
    plan = ncl.plan_events(copy.deepcopy(pre["funds"]), acts, TODAY)
    events = plan.events_by_code["000004"]
    assert [e["nav_date"] for e in events] == ["2026-10-09", "2026-10-12"]
    assert events[0]["gap_from"] == "2026-10-08"
    assert plan.baseline["000004"]["last_seen_date"] == "2026-10-12"


def test_plan_events_first_seen_only_baseline():
    _pre, acts = SCENARIOS["first_seen"]
    plan = ncl.plan_events({}, acts, TODAY)
    assert plan.events_by_code == {}
    assert plan.appended == 0
    assert plan.baseline["000001"]["events"] == []


@pytest.mark.parametrize("today", ["", "2026-13-40", None])
def test_plan_events_invalid_today_is_empty(today):
    _pre, acts = SCENARIOS["first_seen"]
    plan = ncl.plan_events({}, acts, today)
    assert plan.baseline == {} and plan.events_by_code == {} and plan.appended == 0


@pytest.mark.parametrize("payout,expected", [("0.10", True), ("", False)])
def test_corrected_prior_day_has_independent_internal_evidence(payout, expected):
    rows = [_rec("2026-10-12", "0.91"), _rec("2026-10-09", "0.9", "0", FHFCZ=payout, FHFCBZ=""),
            _rec("2026-10-08", "1")]
    act, _ = official_fetch.parse_official_records(rows)
    assert act[official_window.PREV_EVENT_KEY] is expected
    assert official_window.PREV_EVENT_KEY not in official_window.public_actual(act)
    funds = {"A": {"last_seen_date": "2026-10-09", "last_seen_nav": "1.01", "last_seen_basis": "nav",
                   "events": [_ev("2026-10-09", "2026-10-09", "1.01", "1", 1, rate_basis="nav")]}}
    revision = ncl.plan_events(funds, {"A": act}, TODAY).events_by_code["A"][0]
    assert ncl._per_share_delta(revision) == (Decimal("0") if expected else Decimal("-0.1"))


@pytest.mark.parametrize("fields", [{}, {"FHFCZ": None, "FHFCBZ": None}, {"FHFCBZ": "0"}])
def test_missing_distribution_fields_use_real_cumulative_nav(fields):
    from web.services.daily_pnl_service import _official_per_share_delta

    rows = [_rec("2026-10-12", "0.90", "0", ljjz="1", **fields),
            _rec("2026-10-09", "1", "0", ljjz="1", **fields)]
    act, _ = official_fetch.parse_official_records(rows)
    assert official_sanity.NAV_EVENT_KEY not in act and official_window.PREV_EVENT_KEY not in act
    assert official_sanity.nav_event(act) is True
    assert _official_per_share_delta(act) * 1000 == 0
    prior = {"A": {"last_seen_date": "2026-10-09", "last_seen_nav": "1", "events": []}}
    plan = ncl.plan_events(prior, {"A": act}, TODAY)
    assert ncl._per_share_delta(plan.events_by_code["A"][0]) == 0
    rows[0].update(FHFCZ="0.10", FHFCBZ="")
    confirmed, _ = official_fetch.parse_official_records(rows)
    assert ncl.plan_events(plan.baseline, {"A": confirmed}, TODAY).appended == 0


def test_no_synthetic_cumulative_evidence_when_latest_ljjz_missing():
    records = [_rec("2026-10-12", "0.90", "0"), _rec("2026-10-09", "1", "0", ljjz="1")]
    records[0].pop("LJJZ")
    act, _ = official_fetch.parse_official_records(records)
    assert official_sanity.nav_event(act) is None
    assert act["ljjz"] == act["nav"]


@pytest.mark.parametrize("case", ["fsrq_none", "window_pseudo_date"])
def test_bad_dates_do_not_supply_a_window(case):
    assert official_fetch.parse_official_records(_RECORD_CASES[case])[0] is None
