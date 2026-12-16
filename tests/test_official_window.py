"""A 批(方案 §3.1)官净多日窗口:整理 / 读取 / 已知日期 / 公开剥离 + get_actual_nav 接线。"""
from types import MappingProxyType

import pytest

from core.engine import monitor as monitor_mod
from core.engine.monitor import LiveMonitorEngine
from core.valuation import official_window as ow
from core.valuation import evaluation


def _rec(fsrq, jzzzl, dwjz="1.2345", ljjz="1.5"):
    return {"FSRQ": fsrq, "DWJZ": dwjz, "LJJZ": ljjz, "JZZZL": jzzzl}


class TestBuildOfficialWindow:
    def test_cross_disclosure_gap_blocks_single_day_learning(self):
        act = {ow.OFFICIAL_WINDOW_KEY: {
            "20260904": 0.2,
            "20260909": 1.5,
        }}
        assert ow.learning_block_for_date(
            act, "20260909", us_nav_day_mode="us_same_day",
        ) == "official_nav_gap"

    def test_regular_adjacent_disclosures_remain_pairable(self):
        act = {ow.OFFICIAL_WINDOW_KEY: {
            "20260918": 0.2,
            "20260921": 0.3,
        }}
        assert ow.learning_block_for_date(
            act, "20260921", us_nav_day_mode="us_same_day",
        ) is None

    def test_us_holiday_does_not_create_false_disclosure_gap(self):
        act = {ow.OFFICIAL_WINDOW_KEY: {
            "20260904": 0.2,
            "20260908": 0.3,
        }}
        assert ow.learning_block_for_date(
            act, "20260908", us_nav_day_mode="us_same_day",
        ) is None

    def test_next_day_scans_sessions_before_previous_disclosure_date(self):
        # 9/24、9/25 两场因中国休市都映射到 9/28；前一披露日 9/25 不能成为
        # session 扫描起点，否则会漏掉两场并把跨场官方涨幅当成单日标签。
        act = {ow.OFFICIAL_WINDOW_KEY: {
            "20260925": 0.2,
            "20260928": 1.5,
        }}
        assert ow.learning_block_for_date(
            act, "20260928", us_nav_day_mode="us_next_day",
        ) == "official_nav_gap"

    def test_without_us_mode_does_not_apply_us_calendar_to_hk_or_proxy(self):
        act = {ow.OFFICIAL_WINDOW_KEY: {"20260904": 0.2, "20260909": 1.5}}
        assert ow.learning_block_for_date(act, "20260909") is None

    def test_explicit_window_missing_target_blocks_as_unknown(self):
        act = {ow.OFFICIAL_WINDOW_KEY: {"20260904": 0.2, "20260908": 0.3}}
        assert ow.learning_block_for_date(
            act, "20260909", us_nav_day_mode="us_same_day",
        ) == "official_nav_gap_unknown"

    def test_target_outside_window_is_always_unknown(self):
        """窗口里没有目标日就说不清跨了几场:一律 unknown。(v1.16.0 之前「已结算盘中估值」给的标签可豁免,
        该来源已随 GSZ 清理删除。)"""
        act = {ow.OFFICIAL_WINDOW_KEY: {"20260508": 0.2, "20260511": 0.3}}
        assert ow.learning_block_for_date(
            act, "20260512", us_nav_day_mode="us_same_day",
        ) == "official_nav_gap_unknown"

    def test_empty_dirty_window_does_not_raise_during_orphan_scan(self):
        act = {"date": "2026-09-09", ow.OFFICIAL_WINDOW_KEY: {}}
        assert ow.orphaned_pending_days(act, {"20260908": {}}) == ()

    def test_only_window_proven_orphan_is_pruned_with_diagnostic(self):
        act = {ow.OFFICIAL_WINDOW_KEY: {
            "20260904": 0.2,
            "20260909": 1.5,
        }}
        entry = {"pending_estimates": {
            "20260904": {"source": "拟合"},
            "20260908": {"source": "拟合(海外)"},
            "20260910": {"source": "拟合(海外)"},
        }}
        assert evaluation.prune_orphaned_pending(entry, act) == ("20260908",)
        assert set(entry["pending_estimates"]) == {"20260904", "20260910"}
        assert entry["pending_orphan_diag"] == [{
            "date": "20260908",
            "reason": "official_nav_skipped",
            "source": "拟合(海外)",
        }]

    def test_pending_older_than_official_window_is_not_proven_orphan(self):
        act = {ow.OFFICIAL_WINDOW_KEY: {
            "20260904": 0.2,
            "20260909": 1.5,
        }}
        entry = {"pending_estimates": {
            "20260820": {"source": "拟合(海外)"},
            "20260908": {"source": "拟合(海外)"},
        }}
        assert evaluation.prune_orphaned_pending(entry, act) == ("20260908",)
        assert set(entry["pending_estimates"]) == {"20260820"}

    def test_multi_day_response_in_upstream_desc_order(self):
        window, diag = ow.build_official_window([
            _rec("2026-09-11", "0.52"), _rec("2026-09-10", "-1.10"), _rec("2026-09-09", "0.00"),
        ])
        assert window == {"20260909": 0.0, "20260910": -1.10, "20260911": 0.52}
        assert list(window) == ["20260909", "20260910", "20260911"]      # 升序
        assert diag == {"rows": 3, "dates": 3, "kept": 3, "unparsable": 0, "unusable": []}

    def test_unordered_response_and_compact_dates(self):
        window, _ = ow.build_official_window([
            _rec("20260910", "1"), _rec("2026-09-12", "2"), _rec("2026-09-11", "3"),
        ])
        assert list(window) == ["20260910", "20260911", "20260912"]

    def test_identical_duplicate_rows_dedupe(self):
        window, diag = ow.build_official_window([
            _rec("2026-09-11", "0.52"), _rec("2026-09-11", "0.52"),
        ])
        assert window == {"20260911": 0.52}
        assert diag["unusable"] == []

    def test_same_day_conflict_marks_known_but_unpairable(self):
        window, diag = ow.build_official_window([
            _rec("2026-09-11", "0.52"), _rec("2026-09-11", "0.53"), _rec("2026-09-10", "1"),
        ])
        assert window == {"20260910": 1.0, "20260911": None}
        assert diag["unusable"] == ["20260911"]

    @pytest.mark.parametrize("bad", [None, "", "   ", True, False, "abc", "inf", "nan", float("inf"), {"x": 1}])
    def test_unusable_rate_keeps_date_known_only(self, bad):
        window, diag = ow.build_official_window([_rec("2026-09-11", bad), _rec("2026-09-10", "0.1")])
        assert window["20260911"] is None
        assert window["20260910"] == 0.1
        assert diag["unusable"] == ["20260911"]

    def test_same_day_finite_plus_unusable_is_unusable(self):
        window, _ = ow.build_official_window([_rec("2026-09-11", "0.5"), _rec("2026-09-11", None)])
        assert window == {"20260911": None}

    @pytest.mark.parametrize("bad_date", [None, "", "2026-13-40", "20261345", 20260911, "2026/09/11", {"d": 1}])
    def test_fake_dates_are_skipped_entirely(self, bad_date):
        window, diag = ow.build_official_window([_rec(bad_date, "0.5"), _rec("2026-09-10", "0.1")])
        assert window == {"20260910": 0.1}
        assert diag["unparsable"] == 1

    def test_non_dict_rows_and_non_list_input(self):
        window, diag = ow.build_official_window([42, "x", _rec("2026-09-10", "0.1")])
        assert window == {"20260910": 0.1}
        assert diag["unparsable"] == 2
        assert ow.build_official_window(None) == ({}, {"rows": 0, "dates": 0, "kept": 0, "unparsable": 0, "unusable": []})

    def test_bounded_to_latest_max_dates(self):
        recs = [_rec(f"2026-08-{d:02d}", str(d)) for d in range(1, 26)]   # 25 天
        window, diag = ow.build_official_window(recs)
        assert len(window) == ow.OFFICIAL_WINDOW_MAX_DATES == 20
        assert min(window) == "20260806" and max(window) == "20260825"
        assert diag["dates"] == 25 and diag["kept"] == 20

    def test_unusable_diag_only_lists_kept_dates(self):
        recs = [_rec(f"2026-08-{d:02d}", str(d)) for d in range(2, 26)]   # 24 天
        recs += [_rec("2026-08-01", "1"), _rec("2026-08-01", "2")]        # 最旧一天冲突,会被上限裁掉
        window, diag = ow.build_official_window(recs)
        assert "20260801" not in window
        assert diag["unusable"] == []


class TestWindowFromActual:
    def test_reads_window_key_and_drops_dirty_entries(self):
        act = {"date": "2026-09-11", "rate": 0.5, ow.OFFICIAL_WINDOW_KEY: {
            "20260911": 0.5, "20260910": None, "20260909": "inf", "2026-09-08": 1.0,
            "20261345": 1.0, 20260907: 1.0, "20260906": True,
        }}
        assert ow.window_from_actual(act) == {"20260906": None, "20260909": None, "20260910": None, "20260911": 0.5}
        assert ow.pairable_rates(act) == {"20260911": 0.5}

    def test_window_key_wins_over_legacy_fields(self):
        """窗口里被判冲突的日期不能被同源 rate 字段加回来。"""
        act = {"date": "2026-09-11", "rate": 0.5, "base_date": "2026-09-10", "prev_rate": 1.0,
               ow.OFFICIAL_WINDOW_KEY: {"20260911": None}}
        assert ow.pairable_rates(act) == {}
        assert ow.known_dates(act) == frozenset({"20260911", "20260910"})

    def test_legacy_actual_synthesises_adjacent_day_window(self):
        act = {"date": "2026-09-11", "rate": 0.5, "base_date": "2026-09-10", "prev_rate": -0.2}
        assert ow.window_from_actual(act) == {"20260910": -0.2, "20260911": 0.5}
        assert ow.pairable_rates(act) == {"20260910": -0.2, "20260911": 0.5}

    def test_legacy_without_prev_rate_marks_base_date_known_only(self):
        act = {"date": "2026-09-11", "rate": 0.5, "base_date": "2026-09-10"}
        assert ow.window_from_actual(act) == {"20260910": None, "20260911": 0.5}
        assert ow.pairable_rates(act) == {"20260911": 0.5}
        assert ow.known_dates(act) == frozenset({"20260910", "20260911"})

    def test_legacy_zero_rate_is_pairable(self):
        act = {"date": "2026-09-11", "rate": 0.0}
        assert ow.pairable_rates(act) == {"20260911": 0.0}

    @pytest.mark.parametrize("act", [None, [], "x", 3])
    def test_non_mapping_actual(self, act):
        assert ow.window_from_actual(act) == {}
        assert ow.pairable_rates(act) == {}
        assert ow.known_dates(act) == frozenset()

    def test_legacy_dirty_fields(self):
        act = {"date": "", "rate": "nan", "base_date": "2026-13-01", "prev_rate": 1}
        assert ow.window_from_actual(act) == {}
        assert ow.known_dates(act) == frozenset()

    def test_readonly_mapping_supported(self):
        act = MappingProxyType({"date": "2026-09-11", "rate": 0.5})
        assert ow.known_dates(act) == frozenset({"20260911"})


class TestPublicActual:
    def test_strips_window_only(self):
        act = {"date": "2026-09-11", "rate": 0.5, "nav": "1.2", ow.OFFICIAL_WINDOW_KEY: {"20260911": 0.5}}
        pub = ow.public_actual(act)
        assert ow.OFFICIAL_WINDOW_KEY not in pub
        assert pub == {"date": "2026-09-11", "rate": 0.5, "nav": "1.2"}
        assert ow.OFFICIAL_WINDOW_KEY in act        # 原 dict 不动

    def test_legacy_actual_returned_as_is(self):
        act = {"date": "2026-09-11", "rate": 0.5}
        assert ow.public_actual(act) is act
        assert ow.public_actual(None) is None


class TestGetActualNavWiring:
    def _engine(self):
        return LiveMonitorEngine()

    def test_window_attached_and_cached(self, monkeypatch):
        calls = []

        def fake(code, page_size=3):
            calls.append(code)
            return [_rec("2026-09-11", "0.52"), _rec("2026-09-10", "-1.10"), _rec("2026-09-09", "0.00")]

        monkeypatch.setattr(monitor_mod.FETCHER, "get_nav_raw", fake)
        eng = self._engine()
        act = eng.get_actual_nav("000001")
        assert act["rate"] == 0.52 and act["date"] == "2026-09-11"
        assert act["base_date"] == "2026-09-10" and act["prev_rate"] == -1.10
        assert act[ow.OFFICIAL_WINDOW_KEY] == {"20260909": 0.0, "20260910": -1.10, "20260911": 0.52}
        # NAV 内存缓存命中:同一 result(含窗口),不再出网
        again = eng.get_actual_nav("000001")
        assert again is act and calls == ["000001"]

    def test_two_row_response_has_window_without_prev_rate(self, monkeypatch):
        monkeypatch.setattr(monitor_mod.FETCHER, "get_nav_raw",
                            lambda code, page_size=3: [_rec("2026-09-11", "0.52"), _rec("2026-09-10", "-1.10")])
        act = self._engine().get_actual_nav("000001")
        assert "prev_rate" not in act
        assert ow.pairable_rates(act) == {"20260910": -1.10, "20260911": 0.52}

    def test_conflict_day_logged_and_marked(self, monkeypatch, caplog):
        monkeypatch.setattr(monitor_mod.FETCHER, "get_nav_raw", lambda code, page_size=3: [
            _rec("2026-09-11", "0.52"), _rec("2026-09-10", "1"), _rec("2026-09-10", "2"),
        ])
        with caplog.at_level("WARNING"):
            act = self._engine().get_actual_nav("000001")
        assert act[ow.OFFICIAL_WINDOW_KEY] == {"20260910": None, "20260911": 0.52}
        assert act["rate"] == 0.52 and act["base_date"] == "2026-09-10"
        assert act.get("prev_rate") is None  # 不能拿前一日任意一行去修订入账
        assert any("不可配对" in r.getMessage() and "20260910" in r.getMessage() for r in caplog.records)

    def test_fetch_failure_falls_back_to_cached_actual_with_window(self, monkeypatch):
        def boom(code, page_size=3):
            raise RuntimeError("upstream down")

        monkeypatch.setattr(monitor_mod.FETCHER, "get_nav_raw", boom)
        stored = {"date": "2026-09-11", "nav": "1.0050", "rate": 0.5,
                  ow.OFFICIAL_WINDOW_KEY: {"20260911": 0.5, "20260910": 1.0}}
        act = self._engine().get_actual_nav("000001", cache={"000001": {"actual": stored}})
        assert act is stored
        assert ow.pairable_rates(act) == {"20260910": 1.0, "20260911": 0.5}

    @pytest.mark.parametrize("fields", [
        {"date": "2026-09-11"},
        {"date": "2026-09-31", "nav": "1.0050"},
        {"date": "2999-09-11", "nav": "1.0050"},
    ])
    def test_fetch_failure_rejects_invalid_disk_actual(self, monkeypatch, fields):
        def boom(code, page_size=3):
            raise RuntimeError("upstream down")

        monkeypatch.setattr(monitor_mod.FETCHER, "get_nav_raw", boom)
        stored = {**fields, "rate": 0.5, ow.OFFICIAL_WINDOW_KEY: {"20260910": 1.0}}
        assert self._engine().get_actual_nav("000001", cache={"000001": {"actual": stored}}) is None
        assert stored[ow.OFFICIAL_WINDOW_KEY] == {"20260910": 1.0}

    def test_window_rates_are_json_safe(self, monkeypatch):
        monkeypatch.setattr(monitor_mod.FETCHER, "get_nav_raw", lambda code, page_size=3: [
            _rec("2026-09-11", "1e400"), _rec("2026-09-10", "0.1"),
        ])
        eng = self._engine()
        monkeypatch.setattr(monitor_mod, "monotonic", lambda: 0)
        assert eng.get_actual_nav("000001") is None
        monkeypatch.setattr(monitor_mod, "monotonic", lambda: 1800)
        act = eng.get_actual_nav("000001")
        # v1.10.17 D 批 ①(拍板 ②(b)):最新行 rate 非有限 → 标签级降级成 None(不再是 inf,也不整份失败),
        # nav / date 仍在;窗口侧同样 None
        assert act["rate"] is None
        assert act["date"] == "2026-09-11" and act["nav"] is not None
        assert act[ow.OFFICIAL_WINDOW_KEY] == {"20260910": 0.1, "20260911": None}

    def test_conflict_warning_throttled_until_set_changes(self, monkeypatch, caplog):
        """final_consistency P3:同一 code 同一冲突集合只报一次;集合变化 / 修复后再出现才再报。"""
        conflict = [_rec("2026-09-11", "0.52"), _rec("2026-09-10", "1"), _rec("2026-09-10", "2")]
        clean = [_rec("2026-09-11", "0.52"), _rec("2026-09-10", "1")]
        payload = {"rows": conflict}
        monkeypatch.setattr(monitor_mod.FETCHER, "get_nav_raw", lambda code, page_size=3: payload["rows"])
        eng = self._engine()

        def fetch():
            eng._nav_cache_ts["000001"] = 0          # 让 TTL 过期,强制真抓
            with caplog.at_level("WARNING"):
                eng.get_actual_nav("000001")

        def warnings():
            return [r for r in caplog.records if "不可配对" in r.getMessage()]

        for _ in range(3):
            fetch()
        assert len(warnings()) == 1
        payload["rows"] = clean
        fetch()
        assert len(warnings()) == 1                   # 修复:不报
        payload["rows"] = conflict
        fetch()
        assert len(warnings()) == 2                   # 再出现:再报一次
        payload["rows"] = conflict + [_rec("2026-09-09", "3"), _rec("2026-09-09", "4")]
        fetch()
        assert len(warnings()) == 3                   # 集合变化:报
        fetch()
        assert len(warnings()) == 3
