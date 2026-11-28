"""定投隔夜身份的真实执行路径测试。"""
from contextlib import nullcontext
from copy import deepcopy
from datetime import date
from types import SimpleNamespace

import pytest

from scripts import dca_reconcile as dca
from web.decimal_utils import D


class Store:
    """只在内存模拟持锁重读与保存。"""

    username = "test"

    def __init__(self, row):
        self.rows = [deepcopy(row)]
        self.lock = nullcontext()
        self.saved = 0

    def load_funds(self):
        return deepcopy(self.rows)

    def save_funds(self, rows):
        self.rows = deepcopy(rows)
        self.saved += 1


@pytest.fixture(autouse=True)
def override_status(monkeypatch, tmp_path):
    """所有执行测试隔离缓存、锁与全局覆盖表路径。"""
    monkeypatch.setattr(dca.config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(dca.config, "CACHE_FILE", tmp_path / "quant_engine_cache.json")
    monkeypatch.setattr(dca.anchor_overrides, "overrides_status", lambda: "missing")
    monkeypatch.setattr(dca.anchor_overrides, "_overrides_lock", lambda: nullcontext())


NAMES = {
    "005052": "摩根标普港股通低波红利指数A",
    "005125": "华宝标普中国A股红利机会指数A",
    "019828": "鹏华国证石油天然气ETF联接C",
    "020105": "易方达石油化工ETF联接C",
}


def item(code):
    """构造有游标的无持仓定投行。"""
    return {
        "code": code, "name": NAMES[code], "shares": D("0"), "cost": D("0"),
        "total_cost": D("0"), "history": [], "pending_buys": [],
        "created": "2026-07-01", "dca_last": "2026-07-27",
        "dca": {"amount": "100", "freq": "daily"},
    }


@pytest.mark.parametrize(
    ("code", "anchor", "pending"),
    [
        ("005052", "sh513630", False),
        ("005125", "sh562060", False),
        ("019828", "sz159697", False),
        ("020105", "sh516570", False),
        ("005052", "usINX", True),
        ("005125", "usINX", True),
    ],
)
def test_execute_dates_and_pending(monkeypatch, code, anchor, pending):
    """新 A 锚按官净入 history；旧美股锚继续预判入在途。"""
    store = Store(item(code))
    monkeypatch.setattr(dca, "today_bjt", lambda: date(2026, 7, 29))
    monkeypatch.setattr(
        dca.quant_cache_store, "read_cache_at",
        lambda *args, **kwargs: {code: {"strategy": {"anchor": anchor}}},
    )
    monkeypatch.setattr(dca.anchor_overrides, "load_overrides", lambda: {})
    nav_calls = []

    def fetch_nav(request_code, last, today):
        nav_calls.append((request_code, last, today))
        return [
            {"date": "2026-07-27", "dwjz": D("2")},
            {"date": "2026-07-28", "dwjz": D("2")},
            {"date": "2026-07-29", "dwjz": D("2")},
        ]

    monkeypatch.setattr(dca, "_fetch_nav_records", fetch_nav)
    assert dca._process_user(
        store, SimpleNamespace(execute=True, code=None, user=None)) == 0
    row = store.rows[0]
    assert store.saved == 1
    assert row["dca_last"] == "2026-07-29"
    if pending:
        assert nav_calls == []
        assert [r["buy_date"] for r in row["pending_buys"]] == [
            "2026-07-28", "2026-07-29"]
        assert row["history"] == []
        assert D(row["shares"]) == 0
    else:
        assert nav_calls == [(code, "2026-07-27", "2026-07-29")]
        assert row["pending_buys"] == []
        assert [r["date"] for r in row["history"]] == [
            "2026-07-28", "2026-07-29"]
        assert all(r["src"] == "dca" for r in row["history"])
        assert D(row["shares"]) > 0


def test_override_precedence_and_corrupt_fallback(monkeypatch):
    """显式覆盖优先于旧 cache；损坏则不擅自赋予日间身份。"""
    row = item("005125")
    monkeypatch.setattr(
        dca.quant_cache_store, "read_cache_at",
        lambda *args, **kwargs: {"005125": {"strategy": {"anchor": "usINX"}}},
    )
    monkeypatch.setattr(
        dca.anchor_overrides, "load_overrides",
        lambda: {"005125": {"anchor": "sh562060"}},
    )
    assert dca._effective_anchors([row]) == {"005125": "sh562060"}
    assert not dca._is_overnight_fund(row, "sh562060")
    monkeypatch.setattr(
        dca.anchor_overrides, "load_overrides",
        lambda: {"005125": {"anchor": "usINX"}},
    )
    assert dca._is_overnight_fund(row, dca._effective_anchors([row])["005125"])
    monkeypatch.setattr(
        dca.quant_cache_store, "read_cache_at",
        lambda *args, **kwargs: (_ for _ in ()).throw(FileNotFoundError("缺失")),
    )
    monkeypatch.setattr(dca.anchor_overrides, "load_overrides", lambda: {})
    row = item("005052")
    assert dca._effective_anchors([row]) == {"005052": None}
    assert dca._is_overnight_fund(row)


def test_explicit_us_nav_config_wins_over_domestic_anchor():
    """逐只美股净值日配置优先于境内代理锚。"""
    row = {"code": "050025", "name": "博时标普500ETF联接A"}
    assert dca._is_overnight_fund(row, "sh562060")


def test_invalid_anchor_is_not_market_evidence():
    """005125 的精确产品身份为日间；坏码不应伪装成真实隔夜锚。"""
    row = item("005125")
    assert not dca._is_overnight_fund(row)
    assert not dca._is_overnight_fund(row, "sh562060")


def test_invalid_cached_anchor_is_ignored(monkeypatch):
    """坏缓存锚回到精确产品判据；绝不把伪 us 字符串认成隔夜。"""
    row = item("005125")
    monkeypatch.setattr(
        dca.quant_cache_store, "read_cache_at",
        lambda *args, **kwargs: {"005125": {"strategy": {"anchor": "usINX-broken"}}},
    )
    monkeypatch.setattr(dca.anchor_overrides, "load_overrides", lambda: {})
    assert dca._effective_anchors([row]) == {"005125": None}
    assert not dca._is_overnight_fund(row, dca._effective_anchors([row])["005125"])


def test_corrupt_anchor_source_stops_accounting(monkeypatch):
    """整份缓存或覆盖真源损坏时拒绝写入，避免隐藏真实 US 身份。"""
    row = item("005125")
    monkeypatch.setattr(
        dca.quant_cache_store, "read_cache_at",
        lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("损坏")),
    )
    with pytest.raises(RuntimeError, match="缓存不可读或损坏"):
        dca._effective_anchors([row])
    monkeypatch.setattr(
        dca.quant_cache_store, "read_cache_at",
        lambda *args, **kwargs: {"005125": {"strategy": {"anchor": "sh562060"}}},
    )
    monkeypatch.setattr(dca.anchor_overrides, "overrides_status", lambda: "corrupt")
    with pytest.raises(RuntimeError, match="手动锚"):
        dca._effective_anchors([row])


def test_override_status_and_snapshot_share_lock(monkeypatch):
    """坏真源不能在状态检查后、快照读取前被回空而隐藏真实US身份。"""
    from contextlib import contextmanager
    held = [False]
    observed = []

    @contextmanager
    def lock():
        held[0] = True
        try:
            yield
        finally:
            held[0] = False

    def status():
        observed.append(("status", held[0]))
        return "ok"

    def load():
        observed.append(("load", held[0]))
        if not held[0]:
            raise RuntimeError("检查后真源漂移")
        return {"005125": {"anchor": "usINX"}}

    monkeypatch.setattr(dca.anchor_overrides, "_overrides_lock", lock)
    monkeypatch.setattr(dca.anchor_overrides, "overrides_status", status)
    monkeypatch.setattr(dca.anchor_overrides, "load_overrides", load)
    monkeypatch.setattr(dca.quant_cache_store, "read_cache_at", lambda *a, **k: {})
    result = dca._effective_anchors([item("005125")])
    assert result == {"005125": "usINX"}
    assert observed == [("status", True), ("load", True)]
    assert not held[0]


def test_cache_runtime_failure_is_diagnosed_separately(monkeypatch):
    """运行时读取失败可能是并发变化，不能径称原件损坏。"""
    monkeypatch.setattr(
        dca.quant_cache_store, "read_cache_at",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("读取期间变化")),
    )
    with pytest.raises(RuntimeError, match="缓存读取失败"):
        dca._effective_anchors([item("005052")])
