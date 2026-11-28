"""v1.12.53:首页金额依据按完整文件身份复用金额事实(写入方登记 + 读取方记录)。

钉住四件事:
1. 同一磁盘状态下开 / 关事实记忆的摘要逐位相同(含 monitor 写进内存的 Decimal 官净);
2. 同进程写入方经 `save_cache` / `save_user_cache` 写回后，首页不再读正文;只改盘中字段摘要不变;
3. 绕过登记的外部替换、写入没换身份、开关关闭时一律回到读正文;
4. 记忆有界、fork 后清空，批量分片身份与逐只读取一致。
不触网、不写真实 data/(DATA_DIR 与缓存全在 tmp_path)。
"""
import json
import time
from decimal import Decimal

import pytest

from core import config, money_fact_memo, nav_confirm_log, quant_cache_store as qstore
from core.user_store import UserStore
from web import dashboard_identity
from web.observability import RequestObservation, bind_observation, unbind_observation

CODES = ("000001", "000002")


def _entry(nav):
    return {"actual": {"nav": nav, "date": "2026-10-23", "ljjz": nav},
            "actual_ts": time.time(), "strategy": {"algo_id": "INDEX", "anchor": "sh000300"},
            "pending_estimates": {}}


@pytest.fixture
def account(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    cache_file = tmp_path / "quant_engine_cache.json"
    monkeypatch.setattr(config, "CACHE_FILE", cache_file)
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    nav = tmp_path / "nav_confirm_log.json"
    monkeypatch.setattr(nav_confirm_log, "_LOG_FILE", nav)
    qstore._memo.clear()
    dashboard_identity.clear_memos()
    config.save_cache({"000001": _entry(1.0), "000002": _entry(2.0)})
    store = UserStore("alice")
    store.ensure_dirs()
    config.save_json_file(store.funds_file, {"funds": [
        {"code": "000001", "shares": "100", "cost": "1"}, {"code": "000002", "shares": "50", "cost": "2"}]})
    with store.lock:
        store.save_user_cache({"000001": {"buy_ljjz_map": {"2026-10-01": 1.0}}})
    config.save_json_file(nav, {"funds": {"000001": {"booked": {"2026-10-22": "1.00"}}}})
    yield store
    dashboard_identity.clear_memos()


def _basis(store):
    """返回 (摘要, 实际重读分片数)。"""
    obs = RequestObservation("req-memo")
    token = bind_observation(obs)
    try:
        digest = dashboard_identity.money_basis(store, CODES)
    finally:
        unbind_observation(token)
    return digest, dict(obs.metrics_snapshot())["identity_entries_read"]


def _cold_digest(store, monkeypatch):
    """关闭事实记忆、清空全部记忆后按盘上正文重算 —— 现行实现的基准。"""
    with monkeypatch.context() as patch:
        patch.setenv("FC_MONEY_BASIS_FACT_MEMO", "0")
        dashboard_identity.clear_memos()
        return dashboard_identity.money_basis(store, CODES)


def _other_account_writes(code, mutate):
    view = config.load_cache_view((code,))
    mutate(view[code])
    assert config.save_cache(view) == set()


def test_registered_writes_need_no_entry_reads_and_match_cold_digest(account, monkeypatch):
    first, read = _basis(account)
    assert read == 0                       # 夹具经 save_cache 写入时已登记
    assert first == _cold_digest(account, monkeypatch)


def test_learning_write_keeps_digest_without_rereading(account, monkeypatch):
    before, _read = _basis(account)
    _other_account_writes("000001", lambda e: e.update(pending_estimates={"20261026": {"rate": 0.42}}))
    after, read = _basis(account)
    assert (after, read) == (before, 0)


def test_monitor_decimal_nav_write_matches_disk_digest(account, monkeypatch):
    _basis(account)
    _other_account_writes("000002", lambda e: e["actual"].update(nav=Decimal("2.1300"), ljjz=Decimal("2.1300")))
    digest, read = _basis(account)
    assert read == 0
    assert digest == _cold_digest(account, monkeypatch)


def test_official_fact_change_changes_digest(account, monkeypatch):
    before, _read = _basis(account)
    _other_account_writes("000001", lambda e: e["actual"].update(nav=1.5))
    after, read = _basis(account)
    assert read == 0 and after != before
    assert after == _cold_digest(account, monkeypatch)


def test_external_replace_bypassing_registration_is_reread(account, monkeypatch):
    before, _read = _basis(account)
    path = qstore.entry_path(config.CACHE_FILE, "000002")
    payload = json.loads(path.read_bytes())
    payload["version"] += 1
    payload["entry"]["actual"]["nav"] = 9.0
    config.save_json_file(path, payload)          # 不经 quant_cache_store.save,不登记
    after, read = _basis(account)
    assert read == 1 and after != before
    assert after == _cold_digest(account, monkeypatch)


def test_intraday_user_cache_write_keeps_digest_without_reading(account, monkeypatch):
    before, _read = _basis(account)
    reads = []
    original = dashboard_identity._load_user_funds
    monkeypatch.setattr(dashboard_identity, "_load_user_funds",
                        lambda store, path: reads.append(path) or original(store, path))
    with account.lock:
        account.save_user_cache({"000001": {"buy_ljjz_map": {"2026-10-01": 1.0},
                                            "intraday_pnl_snapshot": {"seq": 7}}})
    after, _read = _basis(account)
    assert after == before and reads == []


def test_user_money_field_change_changes_digest(account, monkeypatch):
    before, _read = _basis(account)
    with account.lock:
        account.save_user_cache({"000001": {"buy_ljjz_map": {"2026-10-01": 1.1}}})
    after, _read = _basis(account)
    assert after != before
    assert after == _cold_digest(account, monkeypatch)


def test_user_cache_write_without_identity_change_is_not_registered(account, monkeypatch):
    path = account.user_cache_file
    stamp = money_fact_memo.file_identity(path)
    money_fact_memo.clear()
    money_fact_memo.note_user_cache_written(path, stamp, {"000001": {"buy_ljjz_map": {"x": 1}}})
    assert money_fact_memo.file_text("user_cache", path, stamp) is None


def test_entry_write_without_identity_change_is_not_registered(account):
    stamp = config.cache_entry_file_identity("000001")
    money_fact_memo.note_entry(config.CACHE_FILE, "000001", None, {"actual": {"nav": 3}})
    assert money_fact_memo.entry_text(config.CACHE_FILE, "000001", stamp) is None


def test_nav_log_reused_until_its_identity_changes(account, monkeypatch):
    before, _read = _basis(account)
    reads = []
    original = dashboard_identity._load_nav_funds
    monkeypatch.setattr(dashboard_identity, "_load_nav_funds", lambda codes: reads.append(codes) or original(codes))
    _other_account_writes("000001", lambda e: e.update(pending_estimates={"20261026": {"rate": 0.1}}))
    assert _basis(account)[0] == before and reads == []
    config.save_json_file(nav_confirm_log._LOG_FILE, {"funds": {"000001": {"booked": {"2026-10-23": "2.00"}}}})
    after, _read = _basis(account)
    assert after != before and len(reads) == 1
    assert after == _cold_digest(account, monkeypatch)


def test_switch_off_registers_nothing_and_rereads(account, monkeypatch):
    monkeypatch.setenv("FC_MONEY_BASIS_FACT_MEMO", "0")
    dashboard_identity.clear_memos()
    _other_account_writes("000001", lambda e: e.update(pending_estimates={"20261026": {"rate": 0.3}}))
    with account.lock:
        account.save_user_cache({"000001": {"buy_ljjz_map": {"2026-10-01": 1.0}}})
    assert not money_fact_memo._entries and not money_fact_memo._files
    assert _basis(account)[1] == len(CODES)


def test_unchanged_fact_texts_reuse_previous_digest(account, monkeypatch):
    _basis(account)
    calls = []
    original = dashboard_identity._facts_digest
    monkeypatch.setattr(dashboard_identity, "_facts_digest", lambda *a: calls.append(1) or original(*a))
    _other_account_writes("000002", lambda e: e.update(pending_estimates={"20261026": {"rate": 0.5}}))
    _basis(account)
    assert calls == []


def test_entry_memo_is_bounded_and_cleared_after_fork(monkeypatch):
    money_fact_memo.clear()
    monkeypatch.setattr(money_fact_memo, "ENTRY_LIMIT", 2)
    for i in range(4):
        money_fact_memo.note_entry("/tmp/cache", f"00000{i}", ((1, i, 0, 0, 1), 0), {"actual": {"nav": i}})
    assert [code for _cache, code in money_fact_memo._entries] == ["000002", "000003"]
    money_fact_memo._after_fork()
    assert not money_fact_memo._entries and not money_fact_memo._files


def test_batch_entry_identities_match_per_code_reader(account):
    batch = config.cache_entry_file_identities(CODES + ("_version",))
    assert batch == tuple((code, config.cache_entry_file_identity(code)) for code in CODES + ("_version",))


def test_registry_text_is_persisted_form_not_shared_object(account):
    entry = {"actual": {"nav": Decimal("1.2300")}}
    money_fact_memo.note_entry(config.CACHE_FILE, "000009", ((1, 2, 3, 4, 5), 0), entry)
    entry["actual"]["nav"] = Decimal("9")
    assert money_fact_memo.entry_text(config.CACHE_FILE, "000009", ((1, 2, 3, 4, 5), 0)) == '{"nav":"1.2300"}'


def test_file_memo_is_bounded_by_total_chars(monkeypatch, tmp_path):
    money_fact_memo.clear()
    monkeypatch.setattr(money_fact_memo, "FILE_MAX_CHARS", 10)
    paths = [tmp_path / f"f{i}" for i in range(3)]
    for i, path in enumerate(paths):
        money_fact_memo.note_file("user_cache", path, ("id", i), "x" * 4)
    assert [money_fact_memo.file_text("user_cache", p, ("id", i)) for i, p in enumerate(paths)] == [None, "xxxx", "xxxx"]
    money_fact_memo.note_file("user_cache", paths[0], ("id", 9), "y" * 11)      # 超上限的单份文本不登记
    assert money_fact_memo.file_text("user_cache", paths[0], ("id", 9)) is None
    assert money_fact_memo._file_chars == 8
    money_fact_memo.clear()
    assert money_fact_memo._file_chars == 0


def test_empty_code_list_skips_layout_and_manifest(tmp_path, monkeypatch):
    """无可寻址基金时与逐只版相同：不检查布局与 manifest,维护标记在场也返回空。"""
    monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "quant_engine_cache.json")
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    config.save_cache({"000001": _entry(1.0)})
    qstore.directory(config.CACHE_FILE).with_name("quant_cache.migrating").mkdir()
    assert config.cache_entry_file_identities(()) == ()
    assert dashboard_identity.cache_identity(()) == ()
    with pytest.raises(RuntimeError):
        config.cache_entry_file_identities(("000001",))


def _basis_rounds(store):
    """返回 (摘要, 实际重读分片数, 收敛轮数)。"""
    obs = RequestObservation("req-rounds")
    token = bind_observation(obs)
    try:
        digest = dashboard_identity.money_basis(store, CODES)
    finally:
        unbind_observation(token)
    metrics = dict(obs.metrics_snapshot())
    return digest, metrics["identity_entries_read"], metrics["identity_money_rounds"]


def test_registered_write_burst_during_check_converges_first_round(account, monkeypatch):
    """v1.12.54:别的账户整批写回进行中(每次核对身份前都有分片刚被改写并登记),首轮即收敛、不读正文。"""
    _basis(account)
    original = config.cache_entry_file_identities
    writes = []

    def churn(codes):
        if len(writes) < 6:
            writes.append(1)
            _other_account_writes(CODES[len(writes) % 2],
                                  lambda e: e.update(pending_estimates={"20261026": {"rate": len(writes)}}))
        return original(codes)

    monkeypatch.setattr(config, "cache_entry_file_identities", churn)
    with dashboard_identity._LOCK:
        dashboard_identity._MONEY_MEMO.clear()
    digest, read, rounds = _basis_rounds(account)
    assert (read, rounds) == (0, 1)
    monkeypatch.setattr(config, "cache_entry_file_identities", original)
    assert digest == _cold_digest(account, monkeypatch)


def test_registered_user_cache_rewrite_during_check_converges_first_round(account, monkeypatch):
    """核对时 user_cache 刚被同进程写回(已登记):就地采用，不多转一轮。"""
    _basis(account)
    original = dashboard_identity.file_identity
    rewrites = []

    def rewrite_once(path):
        # 第 0 次是签名、第 1 次是本轮开头取数，第 2 次是本轮末尾核对：在核对那一刻之前写回。
        if path == account.user_cache_file and len(rewrites) == 2:
            with account.lock:
                account.save_user_cache({"000001": {"buy_ljjz_map": {"2026-10-01": 1.0},
                                                    "intraday_pnl_snapshot": {"seq": 9}}})
        if path == account.user_cache_file:
            rewrites.append(1)
        return original(path)

    monkeypatch.setattr(dashboard_identity, "file_identity", rewrite_once)
    with dashboard_identity._LOCK:
        dashboard_identity._MONEY_MEMO.clear()
    digest, read, rounds = _basis_rounds(account)
    assert (read, rounds) == (0, 1)
    monkeypatch.setattr(dashboard_identity, "file_identity", original)
    assert digest == _cold_digest(account, monkeypatch)


def test_registered_official_change_at_check_converges_and_changes_digest(account, monkeypatch):
    """核对那一刻同进程写回改了官净 actual(已登记):首轮采用新事实，摘要随之变化且与冷算一致。"""
    before, _read = _basis(account)
    original = config.cache_entry_file_identities
    calls = []

    def write_at_check(codes):
        calls.append(1)
        if len(calls) == 2:                     # 第 1 次是签名，第 2 次是首轮末尾核对
            _other_account_writes("000002", lambda e: e["actual"].update(nav=2.5))
        return original(codes)

    monkeypatch.setattr(config, "cache_entry_file_identities", write_at_check)
    with dashboard_identity._LOCK:
        dashboard_identity._MONEY_MEMO.clear()
    digest, read, rounds = _basis_rounds(account)
    monkeypatch.setattr(config, "cache_entry_file_identities", original)
    assert (read, rounds) == (0, 1)
    assert digest != before and digest == _cold_digest(account, monkeypatch)


def test_unregistered_replace_at_check_is_reread(account, monkeypatch):
    """核对那一刻有绕过登记的外部替换：查不到记录，下一轮读正文后才收敛，摘要与冷算一致。"""
    before, _read = _basis(account)
    original = config.cache_entry_file_identities
    calls = []

    def replace_at_check(codes):
        calls.append(1)
        if len(calls) == 2:
            path = qstore.entry_path(config.CACHE_FILE, "000002")
            payload = json.loads(path.read_bytes())
            payload["version"] += 1
            payload["entry"]["actual"]["nav"] = 9.5
            config.save_json_file(path, payload)      # 不经 quant_cache_store.save,不登记
        return original(codes)

    monkeypatch.setattr(config, "cache_entry_file_identities", replace_at_check)
    with dashboard_identity._LOCK:
        dashboard_identity._MONEY_MEMO.clear()
    digest, read, rounds = _basis_rounds(account)
    monkeypatch.setattr(config, "cache_entry_file_identities", original)
    assert (read, rounds) == (1, 2)
    assert digest != before and digest == _cold_digest(account, monkeypatch)
