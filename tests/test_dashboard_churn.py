'v1.12.22:交易时段跨账户写入共有基金分片时，首页守门只认官净事实。'
import json
import time
from decimal import Decimal
from types import SimpleNamespace

import pytest

from core import config, nav_confirm_log, quant_cache_store as qstore
from core.engine import monitor as monitor_mod
from core.engine.monitor import LiveMonitorEngine
from web import dashboard_identity
from web.services import api_service, monitor_service, page_refresh


def _entry(nav, anchor):
    return {"actual": {"nav": nav, "date": "2026-10-12"}, "actual_ts": time.time(),
            "strategy": {"algo_id": "INDEX", "anchor": anchor}, "pending_estimates": {}}


@pytest.fixture
def shard_cache(tmp_path, monkeypatch):
    cache_file = tmp_path / "quant_engine_cache.json"
    monkeypatch.setattr(config, "CACHE_FILE", cache_file)
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    qstore._memo.clear()
    config.save_cache({"000001": _entry(1.0, "sh000300"), "000002": _entry(2.0, "sz399006"),
                       "000003": _entry(3.0, "sh000905")})
    assert qstore.manifest_path(cache_file).exists()
    return cache_file


def _other_account_writes(code, mutate):
    """模拟另一个账户的 monitor 走真实 CAS 提交路径写回分片。"""
    view = config.load_cache_view((code,))
    mutate(view[code])
    assert config.save_cache(view) == set()


def _learning_write(entry):
    entry["pending_estimates"] = {"20261013": {"rate": 0.42}}
    entry["error_history"] = [{"date": "20261012", "err": 0.1}]


def test_learning_write_by_other_account_keeps_official_facts_current(shard_cache):
    view = config.load_cache_view(("000001", "000002"))
    _other_account_writes("000001", _learning_write)
    assert not config.view_is_current(view)
    assert config.view_official_facts_current(view)


@pytest.mark.parametrize("mutate", [
    lambda e: e["actual"].update(nav=1.5),
    lambda e: e.update(actual={"nav": 1.0, "date": "2026-10-13"}),
    lambda e: e["strategy"].update(anchor="usIEO"),
    lambda e: e.pop("actual"),
], ids=["nav", "nav_date", "anchor", "actual_dropped"])
def test_official_fact_change_still_invalidates(shard_cache, mutate):
    view = config.load_cache_view(("000001", "000002"))
    _other_account_writes("000001", mutate)
    assert not config.view_official_facts_current(view)


def test_deleted_entry_invalidates(shard_cache):
    view = config.load_cache_view(("000001", "000002"))
    assert config.prune_cache_entries(["000001"]) == {"000001"}
    assert not config.view_official_facts_current(view)


def test_unscoped_write_is_irrelevant(shard_cache):
    view = config.load_cache_view(("000001",))
    _other_account_writes("000003", lambda e: e["actual"].update(nav=9.0))
    assert config.view_is_current(view)
    assert config.view_official_facts_current(view)


def test_unreadable_changed_entry_fails_closed(shard_cache, monkeypatch):
    view = config.load_cache_view(("000001",))
    _other_account_writes("000001", _learning_write)

    def broken(*_args, **_kwargs):
        raise RuntimeError("基金缓存读取期间变化")

    monkeypatch.setattr(qstore, "load", broken)
    assert not config.view_official_facts_current(view)


def test_non_snapshot_or_unscoped_view_is_not_current(shard_cache):
    assert not config.view_official_facts_current({"000001": {}})
    assert not config.view_official_facts_current(config.CacheSnapshot({}))


def test_legacy_single_file_layout_stays_strict(tmp_path, monkeypatch):
    cache_file = tmp_path / "quant_engine_cache.json"
    monkeypatch.setattr(config, "CACHE_FILE", cache_file)
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    config.save_json_file(cache_file, {"_version": config.CACHE_VERSION, "000001": _entry(1.0, "sh000300")})
    view = config.load_cache_view(("000001",))
    raw = json.loads(cache_file.read_bytes())
    _learning_write(raw["000001"])
    config.save_json_file(cache_file, raw)
    assert not config.view_official_facts_current(view)


def test_monitor_result_reuse_follows_official_facts(shard_cache):
    view = config.load_cache_view(("000001", "000002"))
    data = {"_cache_view": view}
    _other_account_writes("000002", _learning_write)
    assert monitor_service._monitor_view_current(data)
    _other_account_writes("000002", lambda e: e["actual"].update(nav=2.5))
    assert not monitor_service._monitor_view_current(data)


class _PastFirstCheck(Exception):
    pass


def test_dashboard_first_check_tolerates_learning_writes(shard_cache, monkeypatch):
    view = config.load_cache_view(("000001", "000002"))
    monkeypatch.setattr(api_service, "get_monitor_result", lambda **_kwargs: {"_cache_view": view})

    def stop(*_args, **_kwargs):
        raise _PastFirstCheck

    monkeypatch.setattr(api_service, "_funds_view", stop)
    store = SimpleNamespace(username="alice")
    _other_account_writes("000001", _learning_write)
    with pytest.raises(_PastFirstCheck):
        api_service._get_dashboard_payload(store=store)
    _other_account_writes("000001", lambda e: e["actual"].update(nav=1.7))
    with pytest.raises(page_refresh.StaleBuild):
        api_service._get_dashboard_payload(store=store)


# ── v1.12.23:monitor 内存里的官净金额是 Decimal，读回分片是定点字符串 ─────────────
# 10-13 v1.12.22 发布后读数：admin 首页仍间歇作废。get_actual_nav 用 D() 产出 nav / ljjz / base_nav /
# prev_ljjz，monitor 每轮写进视图并提交；别的账户随后写回同一分片，重读得到字符串，直接 `!=` 把同值
# 判成官净变化。上面的用例官净用 float、观察方视图直接读盘，覆盖不到这条。

def _fetched_actual(monkeypatch, dwjz="2.1152"):
    """真实 get_actual_nav 产物(金额为 Decimal、含官净窗口)。"""
    recs = [{"FSRQ": "2026-10-12", "DWJZ": dwjz, "LJJZ": dwjz, "JZZZL": "0.69"},
            {"FSRQ": "2026-10-09", "DWJZ": "2.1004", "LJJZ": "2.1004", "JZZZL": "1.52"},
            {"FSRQ": "2026-10-08", "DWJZ": "2.0690", "LJJZ": "2.0690", "JZZZL": "-0.07"}]
    monkeypatch.setattr(monitor_mod.FETCHER, "get_nav_raw", lambda code, page_size=3: recs)
    act = LiveMonitorEngine().get_actual_nav("000001")
    assert isinstance(act["nav"], Decimal) and isinstance(act["base_nav"], Decimal)
    return act


def _monitor_commits_actual(view, code, act):
    """模拟本账户 monitor:把官净写进视图、刷新 actual_ts，走真实 CAS 提交。"""
    view[code]["actual"] = act
    view[code]["actual_ts"] = time.time()
    assert config.save_cache(view) == set()


def test_monitor_decimal_actual_survives_other_account_learning_write(shard_cache, monkeypatch):
    view = config.load_cache_view(("000001", "000002"))
    _monitor_commits_actual(view, "000001", _fetched_actual(monkeypatch))
    assert config.view_official_facts_current(view)
    _other_account_writes("000001", _learning_write)
    assert not config.view_is_current(view)
    assert config.view_official_facts_current(view)
    assert monitor_service._monitor_view_current({"_cache_view": view})


def test_monitor_decimal_actual_still_invalidated_by_real_nav_change(shard_cache, monkeypatch):
    view = config.load_cache_view(("000001",))
    _monitor_commits_actual(view, "000001", _fetched_actual(monkeypatch))
    _other_account_writes("000001", lambda e: e["actual"].update(nav="2.1299"))
    assert not config.view_official_facts_current(view)


def test_dashboard_checks_tolerate_learning_write_after_monitor_decimal_commit(shard_cache, monkeypatch):
    view = config.load_cache_view(("000001", "000002"))
    _monitor_commits_actual(view, "000001", _fetched_actual(monkeypatch))
    monkeypatch.setattr(api_service, "get_monitor_result", lambda **_kwargs: {"_cache_view": view})

    def stop(*_args, **_kwargs):
        raise _PastFirstCheck

    monkeypatch.setattr(api_service, "_funds_view", stop)
    _other_account_writes("000001", _learning_write)
    with pytest.raises(_PastFirstCheck):
        api_service._get_dashboard_payload(store=SimpleNamespace(username="admin"))


def test_unserializable_official_fact_fails_closed(shard_cache):
    view = config.load_cache_view(("000001",))
    _other_account_writes("000001", _learning_write)
    view["000001"]["actual"]["nav"] = object()
    assert not config.view_official_facts_current(view)


# ── 金额依据：两次读取都撞上并发写，但摘要相同 ─────────────────────────────

@pytest.fixture
def account(tmp_path, monkeypatch):
    root = tmp_path / "alice"
    root.mkdir()
    store = SimpleNamespace(username="alice", root=root, funds_file=root / "funds.json",
                            user_cache_file=root / "user_cache.json")
    cache = tmp_path / "quant_engine_cache.json"
    nav = tmp_path / "nav_confirm_log.json"
    monkeypatch.setattr(config, "CACHE_FILE", cache)
    monkeypatch.setattr(nav_confirm_log, "_LOG_FILE", nav)
    config.save_json_file(store.funds_file, {"funds": [{"code": "000001"}]})
    config.save_json_file(store.user_cache_file, {"funds": {"000001": {}}})
    config.save_json_file(cache, {"_version": config.CACHE_VERSION,
                                  "000001": {"actual": {"nav": 1, "ljjz": 1}}})
    config.save_json_file(nav, {"funds": {}})
    return store, cache


def _digest_of(actual):
    import hashlib
    facts = {"000001": {"actual": actual, "buy_ljjz_map": None, "buy_ljjz_info": None, "div_events": None,
                        "booked": None}}
    payload = json.dumps(facts, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _patch_reads(monkeypatch, cache, mutate_on_calls):
    """读完正文后、返回前模拟另一个写者落盘(与真实并发写落在读取窗口内同形)。"""
    original_read = config.read_cache_at
    calls = []

    def read_then_write(path, codes=None):
        data = original_read(path, codes)
        calls.append(tuple(codes) if codes is not None else None)
        mutate = mutate_on_calls(len(calls))
        if mutate is not None:
            disk = json.loads(cache.read_bytes())
            mutate(disk["000001"], len(calls))
            config.save_json_file(cache, disk)
        return data

    monkeypatch.setattr(config, "read_cache_at", read_then_write)
    return calls


def test_money_basis_converges_after_learning_write_burst(account, monkeypatch):
    store, cache = account
    expected = dashboard_identity.money_basis(store)
    dashboard_identity.clear_memos()
    calls = _patch_reads(monkeypatch, cache, lambda n: (lambda e, k: e.update(pending_estimates={"seq": k})) if n <= 2 else None)
    assert dashboard_identity.money_basis(store) == expected
    assert len(calls) == 3
    # 收敛时登记的身份就是此刻磁盘身份:再取一次直接命中记忆，不再读盘
    assert dashboard_identity.money_basis(store) == expected
    assert len(calls) == 3


def test_money_basis_reflects_money_write_detected_during_read(account, monkeypatch):
    """Review P2:第一次读撞上学习类写入、第二次读的窗口内又落了改金额的写入 —— 两次读到的正文摘要相同
    (都是写入前),旧实现据此采用写入前的摘要;收敛读取必须重读到写入后的正文。"""
    store, cache = account
    dashboard_identity.clear_memos()

    def writes(n):
        if n == 1:
            return lambda e, k: e.update(pending_estimates={"seq": k})
        if n == 2:
            return lambda e, k: e.update(actual={"nav": 2, "ljjz": 2})
        return None

    calls = _patch_reads(monkeypatch, cache, writes)
    assert dashboard_identity.money_basis(store) == _digest_of({"nav": 2, "ljjz": 2})
    assert len(calls) == 3


def test_money_basis_rejects_when_writes_never_settle(account, monkeypatch):
    store, cache = account
    dashboard_identity.clear_memos()
    # v1.12.26:时间预算为 0 时退化为「连续最少轮数后拒绝」(预算内的等待另见下方用例)
    monkeypatch.setattr(dashboard_identity, "_MONEY_READ_BUDGET_SECONDS", 0)
    calls = _patch_reads(monkeypatch, cache, lambda n: (lambda e, k: e.update(pending_estimates={"seq": k})))
    with pytest.raises(dashboard_identity.MoneyBasisChanged):
        dashboard_identity.money_basis(store)
    assert len(calls) == dashboard_identity._MONEY_READ_ROUNDS
    assert not dashboard_identity._MONEY_MEMO


@pytest.fixture
def fake_clock(monkeypatch):
    """v1.12.26 时间预算:单调时钟只在让出(sleep)时前进，用例不真睡、轮数确定。"""
    clock = {"now": 100.0, "sleeps": []}

    def sleep(seconds):
        clock["sleeps"].append(seconds)
        clock["now"] += seconds

    monkeypatch.setattr(dashboard_identity, "_monotonic", lambda: clock["now"])
    monkeypatch.setattr(dashboard_identity, "_sleep", sleep)
    return clock


def test_money_basis_waits_out_long_write_burst_within_budget(account, monkeypatch, fake_clock, caplog):
    """10-14 实测：别的账户一轮写回持续 0.3~3.6 s,固定 4 轮约 0.8 s 就放弃 → 202 清空金额约 2 s。
    写入跨过最少轮数后停下：预算内让出再核即收敛，结果是写后真实摘要，不回 202。"""
    store, cache = account
    expected = dashboard_identity.money_basis(store)
    dashboard_identity.clear_memos()
    calls = _patch_reads(monkeypatch, cache,
                         lambda n: (lambda e, k: e.update(pending_estimates={"seq": k})) if n <= 6 else None)
    with caplog.at_level("INFO", logger="web.dashboard_identity"):
        assert dashboard_identity.money_basis(store) == expected
    assert len(calls) == 7
    # 前 4 轮连续核对(与 v1.12.22 相同)，之后每轮让出一次
    assert fake_clock["sleeps"] == [dashboard_identity._MONEY_READ_RETRY_SLEEP_SECONDS] * 3
    assert any("第 7 轮收敛" in r.getMessage() for r in caplog.records)
    assert dashboard_identity._MONEY_MEMO


def test_money_basis_gives_up_when_writes_outlast_budget(account, monkeypatch, fake_clock, caplog):
    store, cache = account
    dashboard_identity.clear_memos()
    # 二进制可精确表示的步长，避免浮点累加误差让轮数漂移
    monkeypatch.setattr(dashboard_identity, "_MONEY_READ_BUDGET_SECONDS", 1.0)
    monkeypatch.setattr(dashboard_identity, "_MONEY_READ_RETRY_SLEEP_SECONDS", 0.25)
    calls = _patch_reads(monkeypatch, cache, lambda n: (lambda e, k: e.update(pending_estimates={"seq": k})))
    with caplog.at_level("INFO", logger="web.dashboard_identity"):
        # v1.12.41:预算用完单列为「读不稳」(首页按软变化回显旧值;构建 / 落盘照旧拒绝)
        with pytest.raises(dashboard_identity.MoneyBasisUnstable):
            dashboard_identity.money_basis(store)
    # 4 轮连续 + 预算 1 s 内每 0.25 s 一轮:第 8 轮核完时预算用尽
    assert len(calls) == 8
    assert len(fake_clock["sleeps"]) == 4
    assert any("8 轮" in r.getMessage() and "无法给出摘要" in r.getMessage() for r in caplog.records)
    assert not dashboard_identity._MONEY_MEMO


def test_money_basis_funds_change_rejects_without_waiting(account, monkeypatch, fake_clock):
    """资金文件变化是真实金额事实变化：立即拒绝，不在预算里等。"""
    store, cache = account
    dashboard_identity.clear_memos()
    original_read = config.read_cache_at
    calls = []

    def read_then_trade(path, codes=None):
        calls.append(1)
        data = original_read(path, codes)
        config.save_json_file(store.funds_file, {"funds": [{"code": "000001", "shares": str(len(calls))}]})
        return data

    monkeypatch.setattr(config, "read_cache_at", read_then_trade)
    with pytest.raises(dashboard_identity.MoneyBasisChanged) as raised:
        dashboard_identity.money_basis(store)
    # 资金文件变化是硬变化，不能被当成可容忍的「读不稳」
    assert not isinstance(raised.value, dashboard_identity.MoneyBasisUnstable)
    assert len(calls) == 1
    assert fake_clock["sleeps"] == []


def test_identity_unreadable_202_logs_reason_with_throttle(monkeypatch, caplog):
    """读首页身份失败回 202 时记一条原因(只记页面类型与异常类型，按两者限频)。"""
    clock = {"now": 50.0}
    monkeypatch.setattr(page_refresh, "_identity_log_clock", lambda: clock["now"])
    monkeypatch.setattr(page_refresh, "_IDENTITY_UNREADABLE_LOGGED", {})
    manager = page_refresh.PageRefresh()

    def unreadable():
        raise dashboard_identity.MoneyBasisChanged("首页金额依据读取期间发生变化")

    def read():
        return manager.read(("dashboard", ("alice", "/tmp/alice"), ()), lambda: "token",
                            lambda: page_refresh.BuiltPage({"valuation": {}}),
                            persistent_token_reader=unreadable)

    with caplog.at_level("INFO", logger="web.services.page_refresh"):
        assert read().status_code == 202
        assert read().status_code == 202
        clock["now"] += page_refresh.IDENTITY_UNREADABLE_LOG_INTERVAL_SECONDS
        assert read().status_code == 202
    lines = [r.getMessage() for r in caplog.records if "identity_unreadable" in r.getMessage()]
    assert lines == ["page.refresh.identity_unreadable kind=dashboard error=MoneyBasisChanged"] * 2
    assert all("alice" not in line for line in lines)


@pytest.mark.parametrize("fact_memo, expected_calls", [
    ("0", lambda codes: [codes, ("000002",)]),
    # v1.12.53:另一账户经 save_cache 写回时已在分片锁内登记新身份下的官净事实，第二轮不必重读。
    ("1", lambda codes: [codes]),
], ids=["fact_memo_off", "fact_memo_on"])
def test_money_basis_rereads_only_rewritten_shards(shard_cache, monkeypatch, tmp_path, fact_memo, expected_calls):
    monkeypatch.setenv("FC_MONEY_BASIS_FACT_MEMO", fact_memo)
    root = tmp_path / "bob"
    root.mkdir()
    store = SimpleNamespace(username="bob", root=root, funds_file=root / "funds.json",
                            user_cache_file=root / "user_cache.json")
    nav = tmp_path / "nav_confirm_log.json"
    monkeypatch.setattr(nav_confirm_log, "_LOG_FILE", nav)
    config.save_json_file(store.funds_file, {"funds": [{"code": "000001"}, {"code": "000002"}]})
    config.save_json_file(store.user_cache_file, {"funds": {}})
    config.save_json_file(nav, {"funds": {}})
    codes = ("000001", "000002")
    expected = dashboard_identity.money_basis(store, codes)
    dashboard_identity.clear_memos()
    original_read = config.read_cache_at
    calls = []

    def read_then_write(path, read_codes=None):
        data = original_read(path, read_codes)
        calls.append(tuple(read_codes))
        if len(calls) == 1:
            _other_account_writes("000002", _learning_write)
        return data

    monkeypatch.setattr(config, "read_cache_at", read_then_write)
    assert dashboard_identity.money_basis(store, codes) == expected
    assert calls == expected_calls(codes)


def test_disk_identity_survives_benign_churn(account, monkeypatch):
    store, cache = account
    # 有份额的行才进金额依据(纯自选行不算)
    config.save_json_file(store.funds_file, {"funds": [{"code": "000001", "name": "A", "shares": "100", "cost": "1.0"}]})
    _patch_reads(monkeypatch, cache, lambda n: (lambda e, k: e.update(intraday_carry={"seq": k})) if n <= 2 else None)
    dashboard_identity.clear_memos()
    identity = page_refresh._dashboard_disk_identity(store)
    assert identity["money_basis"] == _digest_of({"nav": 1, "ljjz": 1})
