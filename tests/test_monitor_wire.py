"""估值在两个进程间回传后保留原始写回基线、别名、分片身份和冲突行为。"""
import copy
import pickle
from decimal import Decimal

from core import config
from web.services.build_process import _dumps


def transfer(view):
    data = {"_cache_view": view, "_cycle_inputs": {"cache": view}}
    decoded = pickle.loads(_dumps(data, monitor_reply=True))
    assert decoded["_cache_view"] is decoded["_cycle_inputs"]["cache"]
    return decoded["_cache_view"]


def test_baseline_is_lazy_exact_and_independent():
    view = config.CacheSnapshot({"000001": {"money": Decimal("1.100"), "items": [1, 2]}})
    view["000001"]["items"].append(3)
    result = transfer(view)
    assert "baseline" not in vars(result)
    # 接收副本再次走管道时使用自身的默认归约，保持尚未展开的基线。
    result = transfer(result)
    assert "baseline" not in vars(result)
    clone = copy.deepcopy(result)
    assert "baseline" not in vars(result) and "baseline" not in vars(clone)
    assert clone.baseline["000001"]["money"].as_tuple() == Decimal("1.100").as_tuple()
    assert clone.baseline == view.baseline
    clone.baseline["000001"]["items"].clear()
    assert result.baseline["000001"]["items"] == [1, 2]
    assert result["000001"]["items"] == [1, 2, 3]


def test_received_snapshot_saves_changes_and_rejects_replaced_shard(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "quant_engine_cache.json")
    config.save_cache({"a": {"value": 1}, "b": {"value": 1}})
    original = config.load_cache_view(("a", "b"))
    original["a"]["value"] = 2
    received = transfer(original)
    assert config.view_is_current(received)
    other = config.load_cache_view(("b",))
    other["b"]["value"] = 3
    assert config.save_cache(other) == set()
    assert not config.view_is_current(received)
    received["b"]["value"] = 4
    assert config.save_cache(received) == {"b"}
    current = config.load_cache_view(("a", "b"))
    assert (current["a"]["value"], current["b"]["value"]) == (2, 3)
    assert received.baseline["a"]["value"] == 2 and received.baseline["b"]["value"] == 1


def test_received_view_keeps_private_backfill_out_of_shared_shards(tmp_path, monkeypatch):
    from core.dividend_events import DividendEvents
    from core.user_store import UserStore
    from web import fund_ops

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "quant_engine_cache.json")
    code, day = "000001", "2026-01-05"
    store = UserStore("alice")
    with store.lock:
        store.save_funds([{"code": code, "name": "测试", "shares": "1", "cost": "1",
                           "total_cost": "1", "created": day}])
        store.save_user_cache({code: {"intraday_pnl_snapshot": {"date": "20260105"}}})
    config.save_cache({code: {"shared": "保留"}})
    original = config.load_cache_view((code,))
    incoming = transfer(original)
    parsed = DividendEvents(day, "2026-10-28", True, (("2026-03-02", "cash", Decimal("0.1")),))
    with config.cache_read_scope((code,)), config.CACHE_LOCK:
        work = fund_ops._overlaid_cache(store, _view=incoming)
        fund_ops._prefetch_buy_ljjz_locked(
            store.load_funds(), {(code, day): {"dwjz": "1.0", "ljjz": "1.2"}}, store,
            _view=work, fetched_events={code: ("deep", parsed)},
        )
    assert config.load_cache_view((code,))[code] == original.baseline[code] == {"shared": "保留"}
    private = store.load_user_cache()[code]
    assert private["buy_ljjz_map"][day]["ljjz"] == "1.2"
    assert private["div_events"] == parsed.to_cache()
    assert private["intraday_pnl_snapshot"] == {"date": "20260105"}
    assert "baseline" not in vars(incoming)
