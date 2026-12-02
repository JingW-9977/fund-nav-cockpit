"""持仓列表投影(`GET /api/funds`)与单只投影只读相关基金的缓存分片。

不限定时，持仓列表每次请求要把全站缓存分片整读两遍(锁外一遍、锁内一遍),单只投影(详情、写链返回)
也整读一遍：既慢，又在进程里留下大块临时内存。这里钉住：持仓列表只读本账户基金的分片，锁内复用锁外
视图只读一遍；分片或用户私有缓存在锁外读取后被别处改写时锁内照样重读，范围外的分片变了不影响、写回也不碰它;
没经过叠加的视图不能被锁内复用；单只投影只读这一只；结果与不限定时一致。
"""
import pytest

from core import config, funds_schema, quant_cache_store
from core.user_store import UserStore
from tests.store_helpers import FakeStore
from web import fund_ops

HELD, OTHER = "990001", "990002"


def _row(code):
    return {"code": code, "name": "虚构基金", "shares": "100", "cost": "1.0000", "total_cost": "100.00",
            "created": "2026-01-05"}


@pytest.fixture
def loads(tmp_path, monkeypatch):
    """分片布局的临时缓存(两只虚构基金),并记下每次分片读取的代码范围(None = 整读全站)。"""
    monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "quant_engine_cache.json")
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    quant_cache_store._memo.clear()
    config.save_cache({
        HELD: {"actual": {"date": "2026-01-06", "nav": 1.25, "rate": 0.5}},
        OTHER: {"actual": {"date": "2026-01-06", "nav": 2.0, "rate": -0.3}},
    })
    seen = []
    real_load = quant_cache_store.load

    def spy(cache_file, schema, codes=None, **kwargs):
        seen.append(None if codes is None else tuple(codes))
        return real_load(cache_file, schema, codes, **kwargs)

    monkeypatch.setattr(quant_cache_store, "load", spy)
    yield seen
    quant_cache_store._memo.clear()


def _views(store):
    return funds_schema.validate_rows(store.load_funds()).views


def test_funds_payload_reads_only_held_shards_once(loads):
    store = FakeStore([_row(HELD)])
    payload = fund_ops.build_funds_payload(_views(store), store=store)
    assert loads == [(HELD,)]
    [row] = payload["funds"]
    assert row["code"] == HELD
    assert str(row["nav"]) == "1.25"
    assert config.current_cache_read_scope() is None


def test_funds_payload_matches_unscoped_projection(loads):
    store = FakeStore([_row(HELD)])
    scoped = fund_ops.build_funds_payload(_views(store), store=store)
    del loads[:]
    full = fund_ops._build_funds_payload(_views(store), store=store)
    # 不限定作用域时(本次修复之前的走法)锁外、锁内各整读一遍全站分片;投影结果与限定后相同。
    assert loads == [None, None]
    assert scoped == full


def test_funds_payload_rereads_in_lock_when_shard_changed(loads, monkeypatch):
    store = FakeStore([_row(HELD)])

    def concurrent_write(_need):
        # 锁外抓取窗口里别处改写了这只基金的分片:锁内不能沿用锁外读到的旧视图。
        fresh = config.load_cache_view([HELD])
        fresh[HELD]["actual"]["nav"] = 1.5
        assert not config.save_cache(fresh)
        return {}

    monkeypatch.setattr(fund_ops, "_fetch_ljjz_network", concurrent_write)
    payload = fund_ops.build_funds_payload(_views(store), store=store)
    assert loads == [(HELD,), (HELD,), (HELD,)]
    assert str(payload["funds"][0]["nav"]) == "1.5"


def test_funds_payload_empty_account_reads_no_shard(loads):
    store = FakeStore([])
    assert fund_ops.build_funds_payload(_views(store), store=store) == {"funds": []}
    assert loads == [()]


def test_normalize_fund_without_cache_reads_only_its_shard(loads):
    store = FakeStore([_row(HELD)])
    row = fund_ops.normalize_fund(_row(HELD), store=store)
    assert loads == [(HELD,)]
    assert str(row["nav"]) == "1.25"
    assert config.current_cache_read_scope() is None


BUY_DATE = "2026-01-05"


def _bought(code):
    return {**_row(code), "history": [{"type": "buy", "date": BUY_DATE, "shares": "100", "nav": "1.0000"}]}


def test_funds_payload_rereads_in_lock_when_user_cache_changed(loads, tmp_path, monkeypatch):
    # 真 UserStore:用户私有缓存在锁外抓取窗口里被改写，锁内不能沿用锁外记下的旧用户视图。
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    store = UserStore("tester")
    store.ensure_dirs()
    with store.lock:
        store.save_funds([_row(HELD)])
        store.save_user_cache({})
    written = {HELD: {"buy_ljjz_map": {"2026-01-02": {"ljjz": "1.1000", "dwjz": "1.1000"}}}}

    def user_cache_written_meanwhile(_need):
        with store.lock:
            store.save_user_cache(written)
        return {}

    monkeypatch.setattr(fund_ops, "_fetch_ljjz_network", user_cache_written_meanwhile)
    monkeypatch.setattr(fund_ops, "_fetch_div_events_network", lambda _need: {})
    fund_ops.build_funds_payload(_views(store), store=store)
    assert loads == [(HELD,), (HELD,)]
    assert store.load_user_cache() == written


def test_out_of_scope_shard_change_keeps_view_and_writeback_leaves_it_alone(loads, monkeypatch):
    store = FakeStore([_bought(HELD)])
    paths = {code: quant_cache_store.entry_path(config.CACHE_FILE, code) for code in (HELD, OTHER)}
    seen_need, disk_after_window = [], {}

    def other_shard_rewritten_meanwhile(need):
        seen_need.extend(need)
        fresh = config.load_cache_view([OTHER])
        fresh[OTHER]["actual"]["nav"] = 2.5
        assert not config.save_cache(fresh)
        disk_after_window.update({code: path.read_bytes() for code, path in paths.items()})
        return {key: {"ljjz": "1.1000", "dwjz": "1.1000"} for key in need}

    monkeypatch.setattr(fund_ops, "_fetch_ljjz_network", other_shard_rewritten_meanwhile)
    monkeypatch.setattr(fund_ops, "_fetch_div_events_network", lambda _need: {})
    payload = fund_ops.build_funds_payload(_views(store), store=store)
    assert seen_need == [(HELD, BUY_DATE)]
    # 范围外的分片变了不影响本账户视图：锁内照旧复用，只多了窗口里那次别处的读取
    assert loads == [(HELD,), (OTHER,)]
    # 写回只落本账户的私有字段，两只基金的分片都没有再被改动
    assert store.user_cache[HELD]["buy_ljjz_map"][BUY_DATE] == {"ljjz": "1.1000", "dwjz": "1.1000"}
    assert {code: path.read_bytes() for code, path in paths.items()} == disk_after_window
    assert [row["code"] for row in payload["funds"]] == [HELD]


def test_in_lock_reuse_requires_overlay_identity(loads, tmp_path, monkeypatch):
    # 没经过 `_overlaid_cache` 的视图没有记下用户文件身份;账户还没有用户缓存文件(身份为 None)时也不能被当成已核过。
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    store = UserStore("tester")
    store.ensure_dirs()
    with store.lock:
        store.save_funds([_row(HELD)])
    assert not store.user_cache_file.exists()
    with config.cache_read_scope((HELD,)):
        bare = config.load_cache()
        assert not hasattr(bare, "user_cache_identity")
        del loads[:]
        with config.CACHE_LOCK:
            fund_ops._prefetch_buy_ljjz_locked(_views(store), {}, store=store, _view=bare)
        assert loads == [(HELD,)]               # 重新载入了一遍
        overlaid = fund_ops._overlaid_cache(store)
        assert overlaid.user_cache_identity is None
        del loads[:]
        with config.CACHE_LOCK:
            assert fund_ops._prefetch_buy_ljjz_locked(_views(store), {}, store=store, _view=overlaid) is overlaid
        assert loads == []                      # 经过叠加、身份对得上(都没有文件)的视图照常复用
