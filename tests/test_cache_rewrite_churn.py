'v1.12.23 D17:值没变的缓存分片不再每轮整片重写。'
import json
import time
from decimal import Decimal

import pytest

from core import cache_schema, config, quant_cache_store as qstore
from core.engine import monitor as monitor_mod
from core.engine.monitor import LiveMonitorEngine
from core.money import same_persisted

NOW = 1_800_000_000.0


class TestSamePersisted:
    def test_decimal_and_fixed_point_string_are_same(self):
        assert same_persisted({"nav": Decimal("2.1152")}, {"nav": "2.1152"})

    def test_real_change_and_trailing_zero_are_different(self):
        assert not same_persisted({"nav": Decimal("2.1152")}, {"nav": "2.1299"})
        assert not same_persisted(Decimal("1.0"), "1.00")

    def test_key_order_tuple_list_and_float_round_trip(self):
        value = 0.1 + 0.2
        assert same_persisted({"a": value, "b": (1, 2)}, {"b": [1, 2], "a": json.loads(json.dumps(value))})

    def test_unserializable_is_different(self):
        assert not same_persisted({"nav": object()}, {"nav": "1"})


class TestTsRefreshDue:
    def test_actual_refresh_interval_is_an_eighth_of_ttl(self):
        assert cache_schema.ACTUAL.ttl_seconds / cache_schema.TS_REFRESH_DIVISOR == 1800

    @pytest.mark.parametrize("age, due", [(0, False), (1799, False), (1800, True), (4 * 3600, True)])
    def test_age_threshold(self, age, due):
        assert cache_schema.ts_refresh_due(NOW - age, NOW, cache_schema.ACTUAL) is due

    @pytest.mark.parametrize("ts", [None, True, "1800000000", float("nan"), float("inf"), 10 ** 400, NOW + 60],
                             ids=["missing", "bool", "str", "nan", "inf", "overflow", "future"])
    def test_unusable_or_future_ts_is_due(self, ts):
        assert cache_schema.ts_refresh_due(ts, NOW, cache_schema.ACTUAL)

    def test_field_without_ttl_is_always_due(self):
        assert cache_schema.ts_refresh_due(NOW, NOW, cache_schema.STRATEGY)


class TestPutTtlValue:
    def test_first_write_sets_value_and_ts(self):
        entry = {}
        act = {"nav": Decimal("1.1000")}
        assert cache_schema.put_ttl_value(entry, cache_schema.ACTUAL, act, NOW)
        assert entry == {"actual": act, "actual_ts": NOW}

    def test_same_persisted_value_with_fresh_ts_keeps_ts(self):
        entry = {"actual": {"nav": "1.1000"}, "actual_ts": NOW - 60}
        act = {"nav": Decimal("1.1000")}
        assert not cache_schema.put_ttl_value(entry, cache_schema.ACTUAL, act, NOW)
        assert entry["actual"] is act and entry["actual_ts"] == NOW - 60

    def test_same_value_with_due_ts_refreshes(self):
        entry = {"actual": {"nav": "1.1000"}, "actual_ts": NOW - 1800}
        assert cache_schema.put_ttl_value(entry, cache_schema.ACTUAL, {"nav": Decimal("1.1000")}, NOW)
        assert entry["actual_ts"] == NOW

    def test_changed_value_refreshes(self):
        entry = {"actual": {"nav": "1.1000"}, "actual_ts": NOW - 60}
        assert cache_schema.put_ttl_value(entry, cache_schema.ACTUAL, {"nav": Decimal("1.1001")}, NOW)
        assert entry["actual_ts"] == NOW


# ── 存储层：按落盘口径判断「相对基线未变」──────────────────────────────

def _actual(nav="2.1152"):
    return {"nav": Decimal(nav), "base_nav": Decimal("2.1004"), "date": "2026-10-12", "rate": 0.69}


@pytest.fixture
def shard_cache(tmp_path, monkeypatch):
    cache_file = tmp_path / "quant_engine_cache.json"
    monkeypatch.setattr(config, "CACHE_FILE", cache_file)
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    qstore._memo.clear()
    config.save_cache({"000001": {"actual": _actual(), "actual_ts": time.time(),
                                  "strategy": {"algo_id": "INDEX", "anchor": "sh000300"}}})
    return cache_file


def _disk_state(code="000001"):
    view = config.load_cache_view((code,))
    return view.versions.get(code), view.file_identities.get(code)


def test_type_only_difference_is_not_rewritten(shard_cache):
    before = _disk_state()
    view = config.load_cache_view(("000001",))
    assert view["000001"]["actual"]["nav"] == "2.1152"            # 读盘是定点字符串
    view["000001"]["actual"] = _actual()                         # monitor 写回同值 Decimal
    assert config.save_cache(view) == set()
    assert _disk_state() == before


def test_real_change_is_still_written(shard_cache):
    version, _identity = _disk_state()
    view = config.load_cache_view(("000001",))
    view["000001"]["actual"] = _actual("2.1299")
    assert config.save_cache(view) == set()
    assert _disk_state()[0] == version + 1


def test_legacy_single_file_layout_skips_type_only_difference(tmp_path, monkeypatch):
    """旧单文件布局本就每次整份写回;这里只钉住类型差异不算 entry 变化(版本号不递增)。"""
    cache_file = tmp_path / "quant_engine_cache.json"
    monkeypatch.setattr(config, "CACHE_FILE", cache_file)
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    config.save_json_file(cache_file, {"_version": config.CACHE_VERSION, "000001": {"actual": _actual()}})
    view = config.load_cache_view(("000001",))
    view["000001"]["actual"] = _actual()
    assert config.save_cache(view) == set()
    assert config.load_cache_view(("000001",)).versions.get("000001", 0) == 0
    view = config.load_cache_view(("000001",))
    view["000001"]["actual"] = _actual("2.1299")
    assert config.save_cache(view) == set()
    assert config.load_cache_view(("000001",)).versions.get("000001", 0) == 1


# ── monitor 取官净：同值且未到刷新间隔不刷 actual_ts ──────────────────────

_NAV_RECORDS = [{"FSRQ": "2026-10-12", "DWJZ": "2.1152", "LJJZ": "2.1152", "JZZZL": "0.69"},
                {"FSRQ": "2026-10-09", "DWJZ": "2.1004", "LJJZ": "2.1004", "JZZZL": "1.52"},
                {"FSRQ": "2026-10-08", "DWJZ": "2.0690", "LJJZ": "2.0690", "JZZZL": "-0.07"}]


@pytest.fixture
def nav_engine(monkeypatch):
    monkeypatch.setenv("FC_MODEL_SHADOW", "0")
    monkeypatch.setenv("FC_SHADOW_ANCHORS", "0")
    monkeypatch.setattr(monitor_mod.FETCHER, "get_nav_raw", lambda code, page_size=3: list(_NAV_RECORDS))
    monkeypatch.setattr(monitor_mod.FETCHER, "get_prices", lambda codes: {})
    monkeypatch.setattr(monitor_mod.nav_confirm_log, "observe_batch", lambda acts: None)
    return LiveMonitorEngine()


def _cache_with_disk_actual(engine, actual_ts):
    """缓存里是上一轮落盘后读回的同一份官净(定点字符串)。"""
    act = LiveMonitorEngine().get_actual_nav("000001")
    disk_actual = json.loads(json.dumps(act, default=str))
    return {"000001": {"actual": disk_actual, "actual_ts": actual_ts,
                       "strategy": {"algo_id": "INDEX", "anchor": "sh000300"}}}


_FUNDS = [{"code": "000001", "name": "测试基金"}]


def test_monitor_same_official_nav_keeps_fresh_actual_ts(nav_engine):
    ts = time.time() - 60
    cache = _cache_with_disk_actual(nav_engine, ts)
    nav_engine._fetch_all_data(_FUNDS, cache)
    assert cache["000001"]["actual_ts"] == ts
    assert isinstance(cache["000001"]["actual"]["nav"], Decimal)    # 值仍换成本轮官净


def test_monitor_refreshes_actual_ts_when_due(nav_engine):
    ts = time.time() - 1800
    cache = _cache_with_disk_actual(nav_engine, ts)
    nav_engine._fetch_all_data(_FUNDS, cache)
    assert cache["000001"]["actual_ts"] > ts + 1799


def test_monitor_refreshes_actual_ts_when_nav_changes(nav_engine, monkeypatch):
    ts = time.time() - 60
    cache = _cache_with_disk_actual(nav_engine, ts)
    newer = [{"FSRQ": "2026-10-13", "DWJZ": "2.1299", "LJJZ": "2.1299", "JZZZL": "0.69"}, *_NAV_RECORDS[:2]]
    monkeypatch.setattr(monitor_mod.FETCHER, "get_nav_raw", lambda code, page_size=3: newer)
    nav_engine._fetch_all_data(_FUNDS, cache)
    assert cache["000001"]["actual_ts"] > ts
    assert cache["000001"]["actual"]["date"] == "2026-10-13"
