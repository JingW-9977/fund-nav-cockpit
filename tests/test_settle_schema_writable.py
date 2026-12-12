"""v1.12.19 T11 第①组:monitor 结算链改走加载边界 FundTable + history 落账过磁盘 schema 自检。

锁住四件事:
1. `FundTable.writable` 是 ok / repaired 行的**原件引用**,成员与 `addressable_rows` 相同;
   `views` 里 repaired 行是浅拷贝,写入链若误用它,在拷贝上结算会在写盘时丢失。
2. `_try_settle_pending` 锁内经 `load_funds_table()` 取 writable:缺 name 的行照常结算并落盘;
   损坏文件(非 ok)不结算、不写盘。
3. history 条目先过 `funds_schema.checked`;自检失败(SchemaWriteError)走既有 retry / 归档,
   买入侧自检在 shares/cost 提交**之前**,失败时持仓一个字都不动(不会下轮重复结算)。
4. 正常结算的 history 条目确实经过自检(接线没漏)。
"""
import pytest

from core import fund_sanitizer, funds_schema
from core.engine import monitor as monitor_mod
from core.engine.monitor import PENDING_BUY_MAX_RETRY, PENDING_SELL_MAX_RETRY, LiveMonitorEngine
from core.money import D
from tests.store_helpers import FakeStore


def _act(nav_date="2024-01-15", base_date="2024-01-14", base_nav="2.0000", nav="2.1000"):
    return {"date": nav_date, "base_date": base_date, "base_nav": D(base_nav), "nav": D(nav), "rate": 5.0}


def _sell_row(code="S1", name="卖出基金", is_clear=True):
    return {"code": code, "name": name, "shares": D("0"), "cost": D("1.5000"), "total_cost": D("0"),
            "pending_sells": [{"sell_date": "2024-01-14", "sell_shares": "30", "old_cost": "1.4000",
                               "fee_rate": "0", "is_clear": is_clear}]}


def _buy_row(code="B1", name="买入基金"):
    return {"code": code, "name": name, "shares": D("100"), "cost": D("1.0000"), "total_cost": D("100"),
            "pending_buys": [{"buy_amount": "1000.00", "fee_rate": "0", "buy_date": "2024-01-14"}]}


# ── 1. FundTable.writable ──────────────────────────────────────────────────────

def test_writable_keeps_original_objects_including_repaired_rows():
    ok_row = {"code": "000001", "name": "正常"}
    repaired_row = {"code": "000002", "name": "   "}          # 缺可用 name → repaired
    quarantined = [{"name": "无代码"}, "不是 dict", {"code": ["列表代码"], "name": "x"}]
    rows = [ok_row, quarantined[0], repaired_row, quarantined[1], quarantined[2]]
    table = funds_schema.validate_rows(rows)
    assert table.verdicts.count(funds_schema.VERDICT_REPAIRED) == 1
    assert [id(r) for r in table.writable] == [id(ok_row), id(repaired_row)]
    assert [id(r) for r in table.writable] == [id(r) for r in fund_sanitizer.addressable_rows(rows)]
    # views 的 repaired 行是浅拷贝:写入链用它会把改动写进拷贝
    repaired_view = [v for v in table.views if v.get("code") == "000002"][0]
    assert repaired_view is not repaired_row


@pytest.mark.parametrize("status", ["list_invalid", "decode_error"])
def test_writable_is_empty_for_non_ok_documents(status):
    table = funds_schema.validate_rows([{"code": "000001", "name": "x"}], status=status)
    assert table.writable == []


def test_store_table_follows_the_same_loader_as_load_funds_with_status():
    rows = [{"code": "000001", "name": "x"}]
    store = FakeStore(rows)
    table = store.load_funds_table()
    assert table.rows is rows and table.writable == rows


# ── 2. _try_settle_pending 接线 ───────────────────────────────────────────────

def test_repaired_name_row_settles_and_persists():
    """缺 name 的行照常结算,结果落在写盘的原件上(用 views 的浅拷贝就会丢)。"""
    disk = [_sell_row(code="S9", name="   ")]
    store = FakeStore(disk)
    mem = [_sell_row(code="S9", name="S9")]
    msgs = LiveMonitorEngine()._try_settle_pending(mem, {"S9": {"actual": _act()}}, store=store)
    assert len(msgs) == 1
    store.save_funds.assert_called_once()
    saved = store.save_funds.call_args.args[0]
    assert saved is disk
    assert "pending_sells" not in disk[0]
    assert [h["type"] for h in disk[0]["history"]] == ["sell"]
    assert disk[0]["cost"] == D("0")                             # is_clear 抹成本也落在原件上


@pytest.mark.parametrize("status", ["list_invalid", "decode_error"])
def test_broken_document_never_settles_or_saves(status):
    disk = [_sell_row()]
    store = FakeStore(disk, status=status)
    mem = [_sell_row()]
    assert LiveMonitorEngine()._try_settle_pending(mem, {"S1": {"actual": _act()}}, store=store) == []
    store.save_funds.assert_not_called()
    assert disk[0]["pending_sells"] and "history" not in disk[0]


# ── 3. history 自检失败走 retry / 归档,不留半截状态 ───────────────────────────

def _reject_history(monkeypatch):
    real = funds_schema.checked

    def fake(model, payload, *, what=""):
        if model is funds_schema.HistoryRow:
            raise funds_schema.SchemaWriteError(f"{what} 不符合磁盘 schema: date")
        return real(model, payload, what=what)

    monkeypatch.setattr(monitor_mod.funds_schema, "checked", fake)


def test_sell_history_rejection_retries_without_committing(monkeypatch):
    _reject_history(monkeypatch)
    item = _sell_row()
    msgs, dirty = LiveMonitorEngine()._settle_pending_sells([item], {"S1": {"actual": _act()}})
    assert msgs == [] and dirty is True
    assert "history" not in item
    assert item["cost"] == D("1.5000")                         # 未提交 → is_clear 不抹成本
    entry = item["pending_sells"][0]
    assert entry["retry_count"] == 1
    assert entry["last_error"].startswith("SchemaWriteError")


def test_sell_history_rejection_archives_after_max_retry(monkeypatch):
    _reject_history(monkeypatch)
    item = _sell_row()
    item["pending_sells"][0]["retry_count"] = PENDING_SELL_MAX_RETRY - 1
    LiveMonitorEngine()._settle_pending_sells([item], {"S1": {"actual": _act()}})
    assert "pending_sells" not in item
    assert len(item["failed_pending"]) == 1
    assert "history" not in item and item["cost"] == D("1.5000")


def test_buy_history_rejection_leaves_holding_untouched(monkeypatch):
    """自检前移到 shares/cost 提交之前:失败时持仓不动,下轮不会重复加份额。"""
    _reject_history(monkeypatch)
    item = _buy_row()
    msgs, dirty = LiveMonitorEngine()._settle_pending_buys([item], {"B1": {"actual": _act()}})
    assert msgs == [] and dirty is True
    assert (item["shares"], item["cost"], item["total_cost"]) == (D("100"), D("1.0000"), D("100"))
    assert "history" not in item
    entry = item["pending_buys"][0]
    assert entry["retry_count"] == 1
    assert entry["last_error"].startswith("SchemaWriteError")


def test_buy_history_rejection_archives_after_max_retry(monkeypatch):
    _reject_history(monkeypatch)
    item = _buy_row()
    item["pending_buys"][0]["retry_count"] = PENDING_BUY_MAX_RETRY - 1
    LiveMonitorEngine()._settle_pending_buys([item], {"B1": {"actual": _act()}})
    assert "pending_buys" not in item
    assert len(item["failed_pending_buys"]) == 1
    assert (item["shares"], item["cost"], item["total_cost"]) == (D("100"), D("1.0000"), D("100"))


# ── 4. 正常结算的 history 条目经过自检 ─────────────────────────────────────────

def test_settled_history_entries_pass_through_schema_check(monkeypatch):
    seen = []
    real = funds_schema.checked

    def spy(model, payload, *, what=""):
        result = real(model, payload, what=what)
        seen.append((model, what, result is payload))
        return result

    monkeypatch.setattr(monitor_mod.funds_schema, "checked", spy)
    engine = LiveMonitorEngine()
    sell, buy = _sell_row(), _buy_row()
    engine._settle_pending_sells([sell], {"S1": {"actual": _act()}})
    engine._settle_pending_buys([buy], {"B1": {"actual": _act()}})
    assert seen == [
        (funds_schema.HistoryRow, "卖出结算 history", True),
        (funds_schema.HistoryRow, "买入结算 history", True),
    ]
    assert sell["history"][0]["type"] == "sell" and buy["history"][0]["type"] == "buy"
    assert buy["shares"] == D("600.00")


def test_concurrent_correction_during_preload_defers_only_changed_fund(tmp_path, monkeypatch):
    from core import config
    import time

    monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "quant.json")
    config.save_cache({c: {"actual": _act(), "actual_ts": time.time()} for c in ("S1", "B1", "B2")})
    cache = config.load_cache_view(("S1", "B1", "B2"))
    rows = [_sell_row(), _buy_row(), _buy_row(code="B2")]
    store = FakeStore(rows)
    engine = LiveMonitorEngine()

    def revise(*args):
        config.save_cache({c: {"actual": _act(base_nav="2.5000"), "actual_ts": time.time()} for c in ("S1", "B1")})
        return {}

    monkeypatch.setattr(engine, "_prefetch_settle_navs", revise)
    assert len(engine._try_settle_pending(rows, cache, store)) == 1
    assert rows[0]["pending_sells"] and rows[1]["pending_buys"]
    assert rows[2]["shares"] == D("600")
    monkeypatch.setattr(engine, "_prefetch_settle_navs", lambda *args: {})
    assert len(engine._try_settle_pending(rows, config.load_cache_view(("S1", "B1", "B2")), store)) == 2
    assert rows[1]["shares"] == D("500")
