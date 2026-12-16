"""v1.12.59:累计净值差 ≠ 分红的同类假设(v1.12.58 自审发现)。

份额折算过的基金，其累计净值可沿用折算前的口径（约为 a × 单位净值 + b，
a ≠ 1)。v1.12.58 已把持有收益改按官方分红记录；本文件覆盖另外两处同样把累计净值当分红口径的地方:
- `official_sanity.nav_event`(B2)改看最新官方记录的分红 / 折算标记，不再几乎每天误判净值事件、跳过 A2;
- `snapshot_service._fetch_all_nav_and_ljjz` 对折算基金改用复权总回报指数，隔日回补的市值比例不再失真。
"""
from decimal import Decimal

import pytest

from core import data as core_data
from core import dividend_events
from core.engine import monitor as monitor_mod
from core.engine.monitor import LiveMonitorEngine
from core.valuation import official_sanity as osan
from web.services import snapshot_service as snap


def _rec(day, dwjz, ljjz, rate, fhfcz="", fhfcbz=""):
    return {"FSRQ": day, "DWJZ": dwjz, "LJJZ": ljjz, "JZZZL": rate, "FHFCZ": fhfcz, "FHFCBZ": fhfcbz}


class TestRecordHasEvent:
    @pytest.mark.parametrize("record, expected", [
        (_rec("2026-10-28", "2.0097", "1.6148", "-1.20"), False),
        (_rec("2026-10-28", "1.2000", "2.0000", "0.00", "0.3", "0"), True),          # 现金分红
        (_rec("2026-10-28", "1.0000", "2.0000", "0.00", "1.4178", "106"), True),     # 份额折算
        (_rec("2026-10-28", "1.0000", "2.0000", "0.00", "0.3", "7"), None),          # 未知标记
        (_rec("", "1.0000", "2.0000", "0.00"), None),                                # 日期缺
    ])
    def test_marker(self, record, expected):
        assert dividend_events.record_has_event(record) is expected


def _converted_act(rate, *, nav="2.0097", base_nav="2.0341", marker=None):
    """160422 形状:累计净值 ≈ 0.7053 × 单位净值 + 0.1973,涨跌时累计净值差 ≠ 单位净值差。"""
    nav_d, base_d = Decimal(nav), Decimal(base_nav)
    act = {"rate": rate, "nav": nav_d, "base_nav": base_d,
           "ljjz": Decimal("0.7053") * nav_d + Decimal("0.1973"),
           "prev_ljjz": Decimal("0.7053") * base_d + Decimal("0.1973"),
           "date": "2026-10-28", "base_date": "2026-10-27"}
    if marker is not None:
        act[osan.NAV_EVENT_KEY] = marker
    return act


class TestNavEventMarker:
    def test_legacy_rule_misfires_on_converted_fund(self):
        # 旧判据:累计净值差 −0.0172 与单位净值差 −0.0244 不等 → 误判净值事件，A2 被跳过
        assert osan.nav_event(_converted_act(-1.20)) is True
        assert osan.check_label(_converted_act(9.0), "20261028", 9.0) is None

    def test_official_marker_restores_a2(self):
        act = _converted_act(-1.20, marker=False)
        assert osan.nav_event(act) is False
        assert osan.check_label(act, "20261028", -1.20) is None         # 2.0097 / 2.0341 − 1 = −1.20%
        bad = _converted_act(9.0, marker=False)
        assert osan.check_label(bad, "20261028", 9.0) == osan.RULE_NAV_INCONSISTENT

    def test_marker_true_still_skips_a2(self):
        act = _converted_act(0.0, nav="1.2000", base_nav="1.5000", marker=True)
        assert osan.nav_event(act) is True
        assert osan.check_label(act, "20261028", 0.0) is None

    def test_non_bool_marker_falls_back(self):
        act = _converted_act(-1.20)
        act[osan.NAV_EVENT_KEY] = "false"
        assert osan.nav_event(act) is True


class TestMonitorWritesMarker:
    def _engine(self, monkeypatch, records):
        monkeypatch.setattr(monitor_mod.FETCHER, "get_nav_raw", lambda code, page_size=3: list(records))
        return LiveMonitorEngine()

    def test_plain_day(self, monkeypatch):
        eng = self._engine(monkeypatch, [_rec("2026-10-28", "2.0097", "1.6148", "-1.20"),
                                         _rec("2026-10-27", "2.0341", "1.6320", "0.50")])
        assert eng.get_actual_nav("160422")[osan.NAV_EVENT_KEY] is False

    def test_dividend_day(self, monkeypatch):
        eng = self._engine(monkeypatch, [_rec("2026-10-28", "1.2000", "2.0000", "0.00", "0.3", "0"),
                                         _rec("2026-10-27", "1.5000", "2.0000", "0.10")])
        assert eng.get_actual_nav("000001")[osan.NAV_EVENT_KEY] is True

    def test_bad_marker_leaves_legacy(self, monkeypatch):
        eng = self._engine(monkeypatch, [_rec("2026-10-28", "1.2000", "2.0000", "0.00", "x", "0"),
                                         _rec("2026-10-27", "1.5000", "2.0000", "0.10")])
        assert osan.NAV_EVENT_KEY not in eng.get_actual_nav("000002")


class TestSnapshotBackfillRatio:
    def _records(self):
        # 份额折算前后:09-01 按 1:2 折算(单位净值 2.0 → 1.0),累计净值按折算前口径继续涨
        return [
            _rec("2026-08-31", "2.0000", "2.0000", "0.00"),
            _rec("2026-09-01", "1.0000", "2.0000", "0.00", "2", "106"),
            _rec("2026-10-28", "0.9000", "1.9000", "-10.00"),
        ]

    def test_converted_fund_uses_total_return_index(self, monkeypatch):
        monkeypatch.setattr(core_data.FETCHER, "get_nav_full", lambda code, **kw: list(self._records()))
        _nav, all_ljjz, _dwjz = snap._fetch_all_nav_and_ljjz([{"code": "160422"}])
        dates, values = all_ljjz["160422"]
        assert dates == ["2026-08-31", "2026-09-01", "2026-10-28"]
        # 复权指数:折算日不变(1.0 × 2 / 2.0 = 1),之后 −10%
        assert values == [Decimal("1"), Decimal("1"), Decimal("0.9")]

    def test_backfill_market_value_follows_real_return(self, monkeypatch):
        monkeypatch.setattr(core_data.FETCHER, "get_nav_full",
                            lambda code, **kw: list(self._records()))
        held = [{"code": "160422", "name": "华安创业板50ETF联接A", "shares": "1000", "cost": "1.0",
                 "created": "2026-08-31", "total_cost": "1000"}]
        all_nav, all_ljjz, all_dwjz = snap._fetch_all_nav_and_ljjz(held)
        points = {p["date"]: p for p in snap._build_daily_snapshots(held, all_nav, all_ljjz, all_dwjz, "2026-08-31")}
        # 今天 1000 份 × 0.9 = 900;折算前那天真实市值 1000(今天的 1000 份 = 当时 500 份 × 2.0)
        assert points["2026-10-28"]["market_val"] == pytest.approx(900.0)
        assert points["2026-08-31"]["market_val"] == pytest.approx(1000.0)

    def test_conversion_on_first_record_still_detected(self, monkeypatch):
        # Review R1 P2:折算落在首条时复权序列不给它标事件，要按原始记录判
        records = [_rec("2026-09-01", "1.0000", "3.0000", "0.00", "2", "106"),
                   _rec("2026-10-28", "0.9000", "2.8000", "-10.00")]
        monkeypatch.setattr(core_data.FETCHER, "get_nav_full", lambda code, **kw: list(records))
        _nav, all_ljjz, _dwjz = snap._fetch_all_nav_and_ljjz([{"code": "160422"}])
        assert all_ljjz["160422"][1] == [Decimal("1"), Decimal("0.9")]

    def test_conversion_with_broken_series_is_unusable(self, monkeypatch):
        # 有折算，另一条事件标记未知 → 复权构建器整段返回空(折算比例坏值会退到 JZZZL,不算失败)
        records = [_rec("2026-08-31", "2.0000", "2.0000", "0.00"),
                   _rec("2026-09-01", "1.0000", "2.0000", "0.00", "2", "106"),
                   _rec("2026-10-28", "0.9000", "1.9000", "-10.00", "0.1", "7")]
        monkeypatch.setattr(core_data.FETCHER, "get_nav_full", lambda code, **kw: list(records))
        held = [{"code": "160422", "name": "华安创业板50ETF联接A", "shares": "1000", "cost": "1.0",
                 "created": "2026-08-31", "total_cost": "1000"}]
        all_nav, all_ljjz, all_dwjz = snap._fetch_all_nav_and_ljjz(held)
        assert "160422" not in all_ljjz and "160422" not in all_dwjz
        assert snap._build_daily_snapshots(held, all_nav, all_ljjz, all_dwjz, "2026-08-31") == []

    def test_plain_fund_keeps_ljjz(self, monkeypatch):
        records = [_rec("2026-10-27", "1.0000", "1.5000", "0.00"), _rec("2026-10-28", "1.1000", "1.6000", "10.00")]
        monkeypatch.setattr(core_data.FETCHER, "get_nav_full", lambda code, **kw: list(records))
        _nav, all_ljjz, _dwjz = snap._fetch_all_nav_and_ljjz([{"code": "000001"}])
        assert all_ljjz["000001"] == (["2026-10-27", "2026-10-28"], [1.5, 1.6])
