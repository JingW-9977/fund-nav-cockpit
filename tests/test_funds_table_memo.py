"""v1.12.26:FundTable 校验产物按 funds.json 完整文件身份复用(`config.validated_funds_table`)。

全表校验可能在同一次页面构建中重复触发。
测试覆盖相同文件身份下复用校验结果，同时让写入与结算路径读取独立的行对象。
文件变化、损坏或使用测试替身时重新校验。
"""
import json
from decimal import Decimal

import pytest

from core import config, funds_schema
from core.user_store import UserStore
from tests.store_helpers import FakeStore


def _row(code, name="基金", **extra):
    return {"code": code, "name": name, "shares": "100", "cost": "1.5000", "total_cost": "150.00",
            "created": "2026-01-05", **extra}


# ok 行 / 缺 name 兜底(repaired)/ 两类隔离行 / 重复 code(warning)
ROWS = [
    _row("005827"),
    {"code": "110011", "shares": "200", "cost": "1.0000", "total_cost": "200.00", "created": "2026-01-05"},
    "not-a-row",
    {"code": ["000001"], "name": "坏码"},
    _row("005827", name="重复"),
]


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "_FUNDS_TABLE_MEMO", config.OrderedDict())
    return tmp_path


@pytest.fixture
def validations(monkeypatch):
    """数完整校验次数:validate_rows 与加载边界都经 validate_rows_with_reasons。"""
    calls = []
    real = funds_schema.validate_rows_with_reasons

    def spy(rows, *, status="ok"):
        calls.append(status)
        return real(rows, status=status)

    monkeypatch.setattr(funds_schema, "validate_rows_with_reasons", spy)
    return calls


def _store(rows=ROWS, name="alice"):
    store = UserStore(name)
    store.ensure_dirs()
    with store.lock:
        store.save_funds(list(rows))
    return store


def _same_table(a, b):
    assert a.status == b.status
    assert a.verdicts == b.verdicts
    assert a.issues == b.issues
    assert a.views == b.views
    assert [type(v) for v in a.valid] == [type(v) for v in b.valid]
    assert len(a.valid) == len(b.valid)


def test_second_load_reuses_validation_with_fresh_row_objects(validations):
    store = _store()
    first = store.load_funds_table()
    second = store.load_funds_table()
    assert len(validations) == 1
    _same_table(first, second)
    # 行是本次新读的对象:ok 行视图就是新行本身，repaired 行是新行的浅拷贝兜底
    assert second.rows[0] is not first.rows[0]
    assert second.views[0] is second.rows[0]
    assert second.views[1] is not second.rows[1]
    assert second.views[1]["name"] == "110011"
    assert "name" not in second.rows[1]
    assert [r for r, v in zip(second.rows, second.verdicts) if v != funds_schema.VERDICT_QUARANTINED] \
        == second.writable
    assert second.writable[0] is second.rows[0]


def test_memo_table_matches_full_validation(validations):
    store = _store()
    store.load_funds_table()
    reused = store.load_funds_table()
    rows, status = store.load_funds_with_status()
    fresh = funds_schema.validate_rows(rows, status=status)
    _same_table(reused, fresh)
    assert reused.summary() == fresh.summary()


def test_mutating_returned_rows_does_not_leak_into_next_load(validations):
    store = _store()
    first = store.load_funds_table()
    first.views[0]["shares"] = "999"
    first.views[0].setdefault("history", []).append({"type": "buy"})
    second = store.load_funds_table()
    assert len(validations) == 1
    assert str(second.views[0]["shares"]) == "100"
    assert not second.views[0].get("history")


def test_rewrite_invalidates_and_revalidates(validations):
    store = _store()
    store.load_funds_table()
    with store.lock:
        store.save_funds([_row("005827"), _row("161725", name="新加")])
    table = store.load_funds_table()
    assert len(validations) == 2
    assert [v["code"] for v in table.views] == ["005827", "161725"]
    assert table.verdicts == [funds_schema.VERDICT_OK, funds_schema.VERDICT_OK]
    store.load_funds_table()
    assert len(validations) == 2


def test_change_during_load_is_not_memoized(validations):
    store = _store()

    def loader():
        rows, status = store.load_funds_with_status()
        with store.lock:
            store.save_funds([_row("005827")])          # 读完后文件被改写:身份前后不一致
        return rows, status

    table = config.validated_funds_table(store.funds_file, loader)
    assert len(table.rows) == len(ROWS)
    assert not config._FUNDS_TABLE_MEMO
    store.load_funds_table()
    store.load_funds_table()
    assert len(validations) == 2                        # 第一次(不登记)+ 改写后首次;第三次复用


def test_broken_or_missing_file_is_never_memoized(validations, env):
    store = UserStore("bob")
    store.ensure_dirs()
    assert store.load_funds_table().views == []         # 文件不存在：身份 None
    store.funds_file.write_text("{not json", encoding="utf-8")
    broken = store.load_funds_table()
    store.load_funds_table()
    assert broken.status == config.FUNDS_STATUS_DECODE_ERROR
    assert len(validations) == 3
    assert not config._FUNDS_TABLE_MEMO


def test_store_double_bypasses_memo(validations):
    real = _store(name="tester")                        # FakeStore 默认 username tester:盘上文件身份稳定
    assert real.funds_file.exists()
    double = FakeStore(funds=[_row("519736")])
    for _ in range(2):
        table = double.load_funds_table()
        assert [v["code"] for v in table.views] == ["519736"]
    assert len(validations) == 2


def test_row_count_mismatch_with_same_identity_revalidates(validations):
    store = _store()
    store.load_funds_table()
    key = str(store.funds_file.resolve())
    identity, reasons, verdicts, issues = config._FUNDS_TABLE_MEMO[key]
    config._FUNDS_TABLE_MEMO[key] = (identity, reasons[:-1], verdicts, issues)
    table = store.load_funds_table()
    assert len(validations) == 2
    assert len(table.rows) == len(ROWS)


def test_table_from_validation_rejects_mismatched_reasons():
    with pytest.raises(ValueError):
        funds_schema.table_from_validation([_row("005827")], [], [], [])


def test_memo_holds_no_models_and_hit_models_are_lazy_and_unshared(monkeypatch):
    """Review R1 P3:模型可变、`Any` 字段引用行里的容器 —— 缓存只放不可变产物，命中表的 valid 首次访问时
    按本表 views 现校验，不与其他调用共享模型。"""
    store = _store([_row("005827", dca={"amount": "100", "freq": "daily"}), _row("161725")])
    first = store.load_funds_table()
    entry = config._FUNDS_TABLE_MEMO[str(store.funds_file.resolve())]
    assert not any(isinstance(x, funds_schema.FundRow) for part in entry[1:] for x in part)

    calls = []
    real = funds_schema.FundRow.model_validate.__func__

    def counting(cls, *args, **kwargs):
        calls.append(1)
        return real(cls, *args, **kwargs)

    monkeypatch.setattr(funds_schema.FundRow, "model_validate", classmethod(counting))
    second = store.load_funds_table()
    assert calls == []                                   # 读取链不读 valid → 零校验
    # 改第一次的行 / 模型，不影响第二次的模型
    first.rows[0]["dca"]["amount"] = "999"
    first.valid[0].shares = "0"
    models = second.valid
    assert len(calls) == 2 and second.valid is models    # 只现校验一次
    assert models[0] is not first.valid[0]
    assert models[0].dca["amount"] == Decimal("100")
    assert models[0].shares == Decimal("100")
    rows, status = store.load_funds_with_status()
    fresh = funds_schema.validate_rows(rows, status=status)
    assert [m.model_dump() for m in models] == [m.model_dump() for m in fresh.valid]


def test_full_validation_table_keeps_eager_valid():
    rows = [_row("005827"), {"code": "110011", "shares": "1", "cost": "1", "total_cost": "1", "created": "2026-01-05"}]
    table = funds_schema.validate_rows(rows)
    assert len(table.valid) == len(table.views) == 2
    assert funds_schema.validate_rows([], status=config.FUNDS_STATUS_DECODE_ERROR).valid == []


def test_memo_is_bounded(validations):
    stores = [_store(name=f"user{i}") for i in range(config._FUNDS_TABLE_MEMO_LIMIT + 2)]
    for store in stores:
        store.load_funds_table()
    assert len(config._FUNDS_TABLE_MEMO) == config._FUNDS_TABLE_MEMO_LIMIT
    stores[0].load_funds_table()                         # 最早的已被淘汰：重新校验
    assert len(validations) == len(stores) + 1


def test_config_loader_entry_shares_the_memo(validations):
    store = _store()
    via_store = store.load_funds_table()
    via_config = config.load_funds_table_at(store.funds_file, store.lock)
    assert len(validations) == 1
    _same_table(via_store, via_config)
    assert json.loads(store.funds_file.read_text(encoding="utf-8"))["funds"][0]["code"] == "005827"
