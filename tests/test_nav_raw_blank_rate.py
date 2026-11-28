'v1.12.47 回归:lsjz 日增长率为空、单位净值有效的行不再被 `get_nav_raw` 整行剔除。'
import importlib.util
import json
from decimal import Decimal
from pathlib import Path

import pytest

from core import nav_confirm_log as ncl
from core.data import FETCHER, _lsjz_latest_row_ok
from core.engine.monitor import LiveMonitorEngine
from core.valuation import official_window as ow
from web.services.daily_pnl_service import _official_per_share_delta, compute_booked_daily_pnl

_SPEC = importlib.util.spec_from_file_location(
    "fixed_income_shadow", Path(__file__).resolve().parents[1] / "scripts" / "fixed_income_shadow.py",
)
shadow = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(shadow)

UPSTREAM_1022 = {
    "990101": [
        {"FSRQ": "2026-10-21", "DWJZ": "1.0290", "LJJZ": "1.0290", "JZZZL": "-2.00"},
        {"FSRQ": "2026-10-20", "DWJZ": "1.0500", "LJJZ": "1.0500", "JZZZL": ""},
        {"FSRQ": "2026-10-16", "DWJZ": "1.1000", "LJJZ": "1.1000", "JZZZL": "10.00"},
        {"FSRQ": "2026-10-15", "DWJZ": "1.0000", "LJJZ": "1.0000", "JZZZL": "-3.00"},
    ],
    "990102": [
        {"FSRQ": "2026-10-20", "DWJZ": "2.0800", "LJJZ": "2.0800", "JZZZL": ""},
        {"FSRQ": "2026-10-16", "DWJZ": "2.0000", "LJJZ": "2.0000", "JZZZL": "-2.44"},
        {"FSRQ": "2026-10-15", "DWJZ": "2.0500", "LJJZ": "2.0500", "JZZZL": "-3.50"},
    ],
}


LEDGER_1022 = {
    "990101": {
        "last_seen_date": "2026-10-21", "last_seen_nav": "1.0290", "last_seen_rate": -2.00,
        "events": [
            {"nav_date": "2026-10-16", "booked_date": "2026-10-16", "nav": "1.1000", "base_nav": "1.0000", "rate": 10.00},
            {"nav_date": "2026-10-19", "booked_date": "2026-10-20", "nav": "1.1000", "base_nav": "1.1000", "rate": 0.0},
            {"nav_date": "2026-10-19", "booked_date": "2026-10-21", "revision_of": "2026-10-19",
             "replaces": {"nav": "1.1000", "base_nav": "1.1000", "rate": 0.0}},
            {"nav_date": "2026-10-21", "booked_date": "2026-10-21", "nav": "1.0290", "base_nav": "1.1000", "rate": -2.00},
        ],
    },
    "990102": {
        "last_seen_date": "2026-10-19", "last_seen_nav": "2.0000",
        "events": [
            {"nav_date": "2026-10-16", "booked_date": "2026-10-19", "nav": "2.0000", "base_nav": "2.0500", "rate": -2.44},
            {"nav_date": "2026-10-19", "booked_date": "2026-10-21", "nav": "2.0000", "base_nav": "2.0000", "rate": 0.0},
        ],
    },
}
HOLDINGS = [{"code": "990101", "shares": "120.00"}, {"code": "990102", "shares": "250.00"}]
CENT = Decimal("0.01")


class _FakeResp:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200
        self.content = json.dumps(payload).encode("utf-8")
        self.headers = {"Content-Length": str(len(self.content))}

    def json(self):
        return self._payload


@pytest.fixture
def upstream(monkeypatch):
    """按 fundCode 返回给定 lsjz 行;只替换 HTTP,`get_nav_raw` 与 `get_actual_nav` 走真实代码。"""
    rows = {code: list(recs) for code, recs in UPSTREAM_1022.items()}

    def fake_get(url, params=None, **_kw):
        code = (params or {}).get("fundCode")
        return _FakeResp({"TotalCount": len(rows.get(code, [])), "Data": {"LSJZList": rows.get(code, [])}})

    monkeypatch.setattr(FETCHER.session, "get", fake_get)
    return rows


@pytest.fixture
def log_file(tmp_path, monkeypatch):
    f = tmp_path / "nav_confirm_log.json"
    monkeypatch.setattr(ncl, "_LOG_FILE", f)
    ncl._reset_mem_cache()
    yield f
    ncl._reset_mem_cache()


def _booked(today):
    """→ (入账日, {code: 入账金额 Decimal 原值})。"""
    res = compute_booked_daily_pnl(HOLDINGS, ncl.load_log(), today)
    return res["booked_date"], {code: v["amount"] for code, v in res["per_code"].items()}


def _cents(booked):
    day, amounts = booked
    return day, {code: amount.quantize(CENT) for code, amount in amounts.items()}


class TestRowFilter:
    @pytest.mark.parametrize("rec", [
        {"FSRQ": "2026-10-20", "DWJZ": "1.0500", "JZZZL": ""},
        {"FSRQ": "2026-10-20", "DWJZ": "1.0500", "JZZZL": "--"},
        {"FSRQ": "2026-10-20", "DWJZ": "1.0500", "JZZZL": None},
        {"FSRQ": "2026-10-20", "DWJZ": "1.0500"},
        {"FSRQ": "2026-10-21", "DWJZ": "", "JZZZL": "-2.00"},      # 涨幅有效照旧保留(与旧行为一致)
    ])
    def test_kept(self, rec):
        assert _lsjz_latest_row_ok(rec)

    @pytest.mark.parametrize("rec", [
        {"FSRQ": "2026-10-20", "DWJZ": "", "JZZZL": ""},
        {"FSRQ": "2026-10-20", "DWJZ": "--", "JZZZL": ""},
        {"FSRQ": "2026-10-20", "DWJZ": "0", "JZZZL": ""},
        {"FSRQ": "2026-10-20", "DWJZ": "-1.0", "JZZZL": "--"},
        {"FSRQ": "2026-10-20", "DWJZ": "1e400", "JZZZL": ""},
        {"FSRQ": "2026-10-20", "DWJZ": "abc", "JZZZL": None},
        {"FSRQ": "2026-10-20", "DWJZ": 1.0500, "JZZZL": ""},     # 上游 DWJZ 恒为字符串,非字符串不放行
        {"FSRQ": "2026-10-20", "DWJZ": True, "JZZZL": ""},
        "not-a-row",
        None,
    ])
    def test_dropped(self, rec):
        assert not _lsjz_latest_row_ok(rec)

    def test_get_nav_raw_keeps_blank_rate_row_in_order(self, upstream):
        dates = [rec["FSRQ"] for rec in FETCHER.get_nav_raw("990101", page_size=3)]
        assert dates == ["2026-10-21", "2026-10-20", "2026-10-16", "2026-10-15"]

    def test_get_nav_raw_still_drops_rows_without_rate_or_nav(self, upstream):
        upstream["990101"].insert(1, {"FSRQ": "2026-10-19", "DWJZ": "", "JZZZL": ""})
        dates = [rec["FSRQ"] for rec in FETCHER.get_nav_raw("990101", page_size=3)]
        assert dates == ["2026-10-21", "2026-10-20", "2026-10-16", "2026-10-15"]


@pytest.fixture
def after_rate_wait(upstream, monkeypatch):
    """990102 全天未补涨幅，推进到暂缓期满后验证原有的入账金额与后续修订。"""
    from core.engine import monitor

    engine = LiveMonitorEngine()
    monkeypatch.setattr(monitor, "monotonic", lambda: 0)
    assert engine.get_actual_nav("990102") is None
    monkeypatch.setattr(monitor, "monotonic", lambda: 1800)
    return engine


class TestActualNavAcrossHolidayGap:
    def test_latest_blank_rate_row_becomes_actual(self, after_rate_wait):
        act = after_rate_wait.get_actual_nav("990102")
        assert act["date"] == "2026-10-20" and act["nav"] == Decimal("2.0800")
        assert act["base_date"] == "2026-10-16" and act["base_nav"] == Decimal("2.0000")
        assert act["rate"] is None and act["prev_rate"] == -2.44
        window = act[ow.OFFICIAL_WINDOW_KEY]
        assert "20261020" in window and window["20261020"] is None      # 已知、不可配对
        assert "20261020" not in ow.pairable_rates(act)
        assert _official_per_share_delta(act) == Decimal("0.0800")      # 涨幅缺失:金额走净值差

    def test_previous_nav_is_the_blank_rate_row(self, upstream):
        act = LiveMonitorEngine().get_actual_nav("990101")
        assert act["date"] == "2026-10-21" and act["rate"] == -2.00
        assert act["base_date"] == "2026-10-20" and act["base_nav"] == Decimal("1.0500")
        assert act["prev_rate"] is None
        # 前值对了,净值差与涨幅自洽,不再被当成分红修正
        assert _official_per_share_delta(act) == Decimal("-0.0210")

    def test_bond_mean_unchanged_by_kept_rows(self, upstream):
        """债基均值与固收影子只取有效涨幅:多返回的空涨幅行不改变结果(与 v1.12.46 逐位相同)。"""
        expected = round((-2.00 + 10.00 - 3.00) / 3, 4)
        assert LiveMonitorEngine._compute_bond_averages(["990101"], {}) == {"990101": expected}
        assert shadow.bond_mean_estimate(FETCHER.get_nav_raw("990101", page_size=5), "2026-10-22") == expected


class TestBookedAfterHolidayGap:
    def test_synthetic_gap_books_the_missing_amounts_once(self, after_rate_wait, log_file):
        log_file.write_text(json.dumps({"funds": LEDGER_1022}), encoding="utf-8")
        # 修复前账本的 10-21 入账:990101 被当成分红只记 base × rate,990102 只有 10-19 占位 0 元
        before = _booked("2026-10-21")
        assert _cents(before) == ("2026-10-21", {"990101": Decimal("-2.64"), "990102": Decimal("0.00")})

        acts = {code: after_rate_wait.get_actual_nav(code) for code in UPSTREAM_1022}
        assert ncl.observe_batch(acts, today_iso="2026-10-22") == 4
        new_events = {code: ncl.load_log()["funds"][code]["events"][len(LEDGER_1022[code]["events"]):]
                      for code in LEDGER_1022}
        # 990101:同日再观测前值变成上游新插入的 10-20 行 → 按桥接补记 (10-16, 10-20](前值沿用 10-21 当初那笔的
        # 10-16 净值,涨幅为空走净值差;缺口内有买卖则聚合端不入账),10-21 那笔改用新前值、涨幅照旧;
        # 990102:前进到 10-20,先冲销撤回的 10-19 占位再入账
        assert [(e["nav_date"], e.get("revision_of"), e.get("base_nav"), e.get("rate"), e.get("gap_from"))
                for e in new_events["990101"]] == [
            ("2026-10-20", None, "1.1000", None, "2026-10-16"), ("2026-10-21", "2026-10-21", "1.0500", -2.00, None)]
        assert [(e["nav_date"], e.get("revision_of"), e.get("nav")) for e in new_events["990102"]] == [
            ("2026-10-19", "2026-10-19", None), ("2026-10-20", None, "2.0800")]
        after = _booked("2026-10-22")
        assert _cents(after) == ("2026-10-22", {"990101": Decimal("-5.88"), "990102": Decimal("20.00")})
        # 两天合计 = 10-16→10-21 的完整净值差(逐位相等,不靠舍入)
        assert before[1]["990101"] + after[1]["990101"] == Decimal("120.00") * (Decimal("1.0290") - Decimal("1.1000"))

        ncl._reset_mem_cache()                                           # 相当于进程重启后再观测
        assert ncl.observe_batch(acts, today_iso="2026-10-22") == 0

    def test_next_disclosure_does_not_reverse_the_catch_up(self, upstream, log_file):
        """Review P1:补记后 990101 下一次披露(前值是 10-21 那行,涨幅 −2.00 相对 10-20)只记自己那一步,
        不再拿 −2.00 配 10-16 的旧前值、当成分红把补记的 −5.88 冲回。"""
        log_file.write_text(json.dumps({"funds": LEDGER_1022}), encoding="utf-8")
        ncl.observe_batch({"990101": LiveMonitorEngine().get_actual_nav("990101")}, today_iso="2026-10-22")
        upstream["990101"].insert(0, {"FSRQ": "2026-10-22", "DWJZ": "1.0187", "LJJZ": "1.0187", "JZZZL": "-1.00"})
        act = LiveMonitorEngine().get_actual_nav("990101")
        assert act["base_date"] == "2026-10-21" and act["prev_rate"] == -2.00
        ncl._reset_mem_cache()
        assert ncl.observe_batch({"990101": act}, today_iso="2026-10-23") == 1
        assert all(e.get("revision_of") is None for e in ncl.load_log()["funds"]["990101"]["events"]
                   if e["booked_date"] == "2026-10-23")
        shares = Decimal("120.00")
        day23 = _booked("2026-10-23")[1]["990101"]
        assert day23 == shares * (Decimal("1.0187") - Decimal("1.0290"))
        total = sum(_booked(day)[1]["990101"] for day in ("2026-10-21", "2026-10-22", "2026-10-23"))
        assert total == shares * (Decimal("1.0187") - Decimal("1.1000")), "三天合计 = 10-16→10-22 的真实净值路径"

    def test_next_disclosure_books_only_its_own_step(self, upstream, log_file, after_rate_wait):
        log_file.write_text(json.dumps({"funds": LEDGER_1022}), encoding="utf-8")
        ncl.observe_batch({"990102": after_rate_wait.get_actual_nav("990102")}, today_iso="2026-10-22")
        upstream["990102"].insert(0, {"FSRQ": "2026-10-21", "DWJZ": "2.0384", "LJJZ": "2.0384", "JZZZL": "-2.00"})
        act = LiveMonitorEngine().get_actual_nav("990102")
        assert act["base_date"] == "2026-10-20" and act["base_nav"] == Decimal("2.0800")
        assert ncl.observe_batch({"990102": act}, today_iso="2026-10-22") == 1
        expected = Decimal("250.00") * (Decimal("2.0384") - Decimal("2.0000"))
        assert _booked("2026-10-22")[1]["990102"] == expected
