"""同日回显、官方金额守门与消费版本证明的集成契约。"""

import json
import time
from threading import Event
from types import SimpleNamespace

import pytest

from core import config, nav_confirm_log
from web import dashboard_identity
from web.projection_facts import record_projection_read
from web.services import page_refresh
from web.services.page_refresh import BuiltPage, PageRefresh


def write_json(path, value):
    """故意模拟外部原子写者，不复用进程内 memo。"""
    config.save_json_file(path, value)


@pytest.fixture
def account(tmp_path, monkeypatch):
    root = tmp_path / "alice"
    root.mkdir()
    store = SimpleNamespace(
        username="alice", root=root, funds_file=root / "funds.json",
        user_cache_file=root / "user_cache.json",
    )
    cache = tmp_path / "quant_engine_cache.json"
    nav = tmp_path / "nav_confirm_log.json"
    monkeypatch.setattr(config, "CACHE_FILE", cache)
    monkeypatch.setattr(nav_confirm_log, "_LOG_FILE", nav)
    monkeypatch.setenv("FC_VERSION", "test-candidate")
    write_json(store.funds_file, {"funds": [{"code": "000001"}]})
    write_json(store.user_cache_file, {"funds": {"000001": {}}})
    write_json(cache, {"_version": config.CACHE_VERSION,
                       "000001": {"actual": {"nav": 1, "ljjz": 1}}})
    write_json(nav, {"funds": {}})
    return store, cache, nav


@pytest.mark.parametrize("change", ["quote", "learning", "other_fund", "intraday", "other_nav", "anchor",
                                    "held_nav", "held_booked", "held_ljjz"])
def test_same_day_old_assets_survive_soft_changes(account, change):
    '恢复900秒以上的快照，行情和无关基金变化只要求后台更新。v1.12.41 起持仓基金的官净 / 入账 /。'
    store, cache, nav = account
    before = page_refresh._dashboard_disk_identity(store)
    token = page_refresh.source_token(store)
    value = BuiltPage({"valuation": {"funds": ["assets"]}})
    assert page_refresh._save_dashboard_snapshot(
        store, value, time.time() - 1800, expected_source_token=token,
        expected_identity=before, token_reader=lambda: page_refresh.source_token(store),
    )
    data = json.loads(cache.read_bytes())
    if change == "quote":
        data["000001"]["pending_estimates"] = {"20261001": {"rate": 2}}
    elif change == "learning":
        data["000001"]["error_history"] = [{"date": "20261001", "diff": 1}]
    elif change == "other_fund":
        data["999999"] = {"actual": {"nav": 99}}
    elif change == "intraday":
        write_json(store.user_cache_file, {"funds": {"000001": {"intraday_pnl_snapshot": {"pnl": 9}}}})
    elif change == "other_nav":
        write_json(nav, {"funds": {"999999": {"events": []}}})
    elif change == "held_nav":
        data["000001"]["actual"] = {"nav": 2, "ljjz": 2}
    elif change == "held_booked":
        write_json(nav, {"funds": {"000001": {"events": [{"nav_date": "2026-10-01", "nav": "2"}]}}})
    elif change == "held_ljjz":
        write_json(store.user_cache_file, {"funds": {"000001": {
            "buy_ljjz_map": {"2026-09-01": {"ljjz": 2, "dwjz": 1}}}}})
    else:
        write_json(cache.parent / "anchor_overrides.json", {"000001": "sh000300"})
    if change in {"quote", "learning", "other_fund", "held_nav"}:
        write_json(cache, data)
    after = page_refresh._dashboard_disk_identity(store)
    assert page_refresh._hard_identity(before) == page_refresh._hard_identity(after)
    assert before != after
    if change.startswith("held_"):
        assert before["money_basis"] != after["money_basis"]      # 仍计入金额依据，只是不再硬失效
    pages = PageRefresh()
    gate = Event()
    pages.start()
    key = ("dashboard", ("alice", str(store.root)), ())
    try:
        pages.restore_dashboard(key, lambda: page_refresh.source_token(store), store)
        result = pages.read(
            key, lambda: page_refresh.source_token(store),
            lambda: (gate.wait(3), value)[1], max_age=float("inf"),
            persistent_token_reader=lambda: page_refresh._dashboard_disk_identity(store),
        )
        assert result["valuation"]["funds"] == ["assets"]
        assert result["refresh"]["state"] == "refreshing"
        assert result["refresh"]["age_ms"] >= 1800000
    finally:
        gate.set()
        pages.stop()


def test_pure_watch_official_nav_is_not_money_basis(account):
    """零份额、无任何记录的纯自选不承载金额:新加自选首次抓到官净、或傍晚自选官净更新,
    都只算行情变化(首页旧金额先展示、后台更新);持仓基金的官净变化改变金额依据摘要
    (v1.12.41 起也是软变化，不进硬身份)。"""
    store, cache, _nav = account
    write_json(store.funds_file, {"funds": [
        {"code": "000001", "shares": "100", "total_cost": "100"},
        {"code": "000002", "shares": "0", "total_cost": "0"},
    ]})
    before = page_refresh._dashboard_disk_identity(store)
    data = json.loads(cache.read_bytes())
    data["000002"] = {"actual": {"nav": 1.5, "ljjz": 1.5}}
    write_json(cache, data)
    watch_nav = page_refresh._dashboard_disk_identity(store)
    assert page_refresh._hard_identity(watch_nav) == page_refresh._hard_identity(before)

    data["000001"]["actual"] = {"nav": 2, "ljjz": 2}
    write_json(cache, data)
    held_nav = page_refresh._dashboard_disk_identity(store)
    assert held_nav["money_basis"] != watch_nav["money_basis"]
    assert page_refresh._hard_identity(held_nav) == page_refresh._hard_identity(watch_nav)


@pytest.mark.parametrize("row", [
    {"code": "000002", "shares": "0", "total_cost": "0", "history": [{"type": "sell", "shares": "10"}]},
    {"code": "000002", "shares": "0", "total_cost": "0", "pending_buys": [{"buy_amount": "100"}]},
    {"code": "000002", "total_cost": "0"},
])
def test_zero_share_rows_with_records_stay_in_money_basis(account, row):
    """零份额但有流水 / 在途,或份额读不出的行仍属金额依据(安全侧):官净变化照旧改变金额依据摘要。"""
    store, cache, _nav = account
    write_json(store.funds_file, {"funds": [{"code": "000001", "shares": "100", "total_cost": "100"}, row]})
    before = page_refresh._dashboard_disk_identity(store)
    data = json.loads(cache.read_bytes())
    data["000002"] = {"actual": {"nav": 1.5, "ljjz": 1.5}}
    write_json(cache, data)
    assert page_refresh._dashboard_disk_identity(store)["money_basis"] != before["money_basis"]


def test_raw_official_basis_does_not_depend_on_read_ttl(account, monkeypatch):
    """官方金额事实摘要不随临时缓存的4小时清理改变。"""
    store, _cache, _nav = account
    first = dashboard_identity.money_basis(store)
    monkeypatch.setattr(config, "clean_expired_cache", lambda data: {"_version": config.CACHE_VERSION})
    dashboard_identity.clear_memos()
    assert dashboard_identity.money_basis(store) == first


def test_consumption_proof_accepts_self_write_before_read(account):
    """自写发生在取数之前时，实际读取身份可以直接签发；写后stamp不冒充旧输入。"""
    store, cache, nav = account

    def build(_quote_meta):
        data = json.loads(cache.read_bytes())
        data["000001"]["pending_estimates"] = {"20261001": {"rate": 2}}
        write_json(cache, data)
        codes = ("000001",)
        for name, identity, reader in (
            ("quant", dashboard_identity.cache_identity(codes),
             lambda: dashboard_identity.cache_identity(codes)),
            ("user_cache", dashboard_identity.file_identity(store.user_cache_file),
             lambda: dashboard_identity.file_identity(store.user_cache_file)),
            ("nav", dashboard_identity.file_identity(nav),
             lambda: dashboard_identity.file_identity(nav)),
        ):
            record_projection_read(name, identity, reader)
        return {"valuation": {"funds": ["new"]}}

    value = page_refresh.build_dashboard_page(store, build)
    assert value.facts == page_refresh._dashboard_disk_identity(store)


def test_consumption_proof_rejects_write_after_read(account):
    store, cache, nav = account

    def build(_quote_meta):
        codes = ("000001",)
        record_projection_read("quant", dashboard_identity.cache_identity(codes),
                               lambda: dashboard_identity.cache_identity(codes))
        for name, path in (("user_cache", store.user_cache_file), ("nav", nav)):
            record_projection_read(name, dashboard_identity.file_identity(path),
                                   lambda path=path: dashboard_identity.file_identity(path))
        data = json.loads(cache.read_bytes())
        data["000001"]["actual"]["nav"] = 2
        write_json(cache, data)
        return {"valuation": {"funds": ["old"]}}

    assert page_refresh.build_dashboard_page(store, build).facts is None


def _three_reads(store, nav, then=lambda: None):
    """首页构建的最小替身:登记三份必读资源的身份,中途执行 ``then``(模拟构建期间发生的事)。"""
    def build(_quote_meta):
        codes = ("000001",)
        record_projection_read("quant", dashboard_identity.cache_identity(codes),
                               lambda: dashboard_identity.cache_identity(codes))
        for name, path in (("user_cache", store.user_cache_file), ("nav", nav)):
            record_projection_read(name, dashboard_identity.file_identity(path),
                                   lambda path=path: dashboard_identity.file_identity(path))
        then()
        return {"valuation": {"funds": ["page"]}}
    return build


def _write_market_profile(directory, extra=()):
    from core.valuation import profile

    def entry(code, ftype, index_name):
        return {"name": code, "fetched_at": "", "allocation_fetched_at": "", "classified_on": "",
                "facts": {"ftype": ftype, "index_name": index_name, "holdings": {"stocks": []}},
                "result": {"decision": profile.DECISION_PENDING, "dims": {}}}

    funds = {"000001": entry("000001", "指数型-股票", "恒生A股电网设备指数")}
    funds.update({code: entry(code, "QDII-商品", "") for code in extra})
    (directory / "valuation_profile.json").write_text(json.dumps({
        "schema": 1, "updated_at": "2026-11-17T00:00:00Z", "rules": profile.RULES_VERSION, "funds": funds,
    }), encoding="utf-8")


def test_consumption_proof_covers_the_official_market_evidence(account, tmp_path, monkeypatch):
    """v1.16.0:页面的「A股 / 海外」分组取决于正式资料里的官方市场证据。它在构建期间变了,
    就不给这一页签发持久化证明(页面按旧证据分的组,身份却会读到新证据);没变则照常签发并记进身份。"""
    from core.valuation import market_facts
    store, _cache, nav = account
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    market_facts._reset_cache()
    try:
        stable = page_refresh.build_dashboard_page(store, _three_reads(store, nav))
        assert stable.facts == page_refresh._dashboard_disk_identity(store)
        assert stable.facts["market_evidence"] == []
        changed = page_refresh.build_dashboard_page(
            store, _three_reads(store, nav, then=lambda: _write_market_profile(tmp_path)))
        assert changed.facts is None, "构建期间资料更新改了归属"
        settled = page_refresh.build_dashboard_page(store, _three_reads(store, nav))
        assert settled.facts["market_evidence"] == [["000001", "domestic", "cn"]]
        assert page_refresh._hard_identity(settled.facts) == page_refresh._hard_identity(stable.facts), "只是软变化"
    finally:
        market_facts._reset_cache()


def test_consumption_proof_rejects_a_build_whose_evidence_read_failed_at_the_start(account, tmp_path, monkeypatch):
    """构建开始时正式资料读不出来(页面只能按名称分组),收尾时又读到了:同样不签发证明,下一次构建再签。"""
    from pathlib import Path

    from core.valuation import market_facts
    store, _cache, nav = account
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    _write_market_profile(tmp_path)
    real, left = Path.read_bytes, [1]

    def flaky(self):
        if self.name == "valuation_profile.json" and left[0] > 0:
            left[0] -= 1
            raise OSError("temporary I/O failure")
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", flaky)
    market_facts._reset_cache()
    try:
        assert page_refresh.build_dashboard_page(store, _three_reads(store, nav)).facts is None
        assert left[0] == 0
        assert page_refresh.build_dashboard_page(store, _three_reads(store, nav)).facts["market_evidence"] == [
            ["000001", "domestic", "cn"]]
    finally:
        market_facts._reset_cache()


def test_consumption_proof_rejects_a_build_whose_grouping_read_failed_midway(account, tmp_path, monkeypatch):
    """复审 B 第三、四轮:构建开始时读到了证据;中途资料文件被刷新(这只基金的证据没变),真正用来分组的那次读取
    恰好失败,页面退回按名称分成「海外」;收尾时又读到了与开头相同的证据。前后相等不能证明中途用的就是它 ——
    证据换过版(含读取失败)这一页就作废重建(StaleBuild):只撤销证明不够,盘上身份前后相等时照样会被保存。"""
    from pathlib import Path

    from core.valuation import market_facts
    from web.fund_ops import resolve_market_group
    store, _cache, nav = account
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    _write_market_profile(tmp_path)
    name = "广发恒生A股电网设备ETF发起式联接C"
    real, left, page = Path.read_bytes, [0], {}

    def flaky(self):
        if self.name == "valuation_profile.json" and left[0] > 0:
            left[0] -= 1
            raise OSError("temporary I/O failure")
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", flaky)

    def refresh_then_group_with_a_failed_read():
        _write_market_profile(tmp_path, extra=("999999",))        # 刷新了另一只基金,000001 的证据不变
        left[0] = 1
        page["group"] = resolve_market_group(name, None, "000001")   # 页面真正分组的那一次

    market_facts._reset_cache()
    try:
        with pytest.raises(page_refresh.StaleBuild):
            page_refresh.build_dashboard_page(
                store, _three_reads(store, nav, then=refresh_then_group_with_a_failed_read))
        assert page["group"] == "海外" and left[0] == 0, "中途那次读取失败,页面只能按名称分"
        assert resolve_market_group(name, None, "000001") == "A股", "收尾时资料又读得到"
        settled = page_refresh.build_dashboard_page(store, _three_reads(store, nav))
        assert settled.facts["market_evidence"] == [["000001", "domestic", "cn"]]
    finally:
        market_facts._reset_cache()


@pytest.mark.parametrize("failed_reads", [2, 3])
def test_page_grouped_by_name_is_never_published_saved_or_restored_as_evidence_based(
        account, tmp_path, monkeypatch, failed_reads):
    """复审 B 第五轮,走真实的发布、保存与恢复入口。外层先读到「A股」证据;随后资料文件刷新了别的基金,
    构建里的预读与真正分组的读取连续失败,页面按名称分成「海外」;之后读取恢复 ——
    failed_reads=2:在本函数收尾读身份时恢复;=3:返回后外层读身份时才恢复。
    两种时机下这一页都不得发布、不得存成快照;下一轮才发布并保存「A股」,恢复出来也是「A股」。"""
    from pathlib import Path

    from core.valuation import market_facts
    from web.fund_ops import resolve_market_group
    store, _cache, nav = account
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    _write_market_profile(tmp_path)
    name = "广发恒生A股电网设备ETF发起式联接C"
    real, left = Path.read_bytes, [0]

    def flaky(self):
        if self.name == "valuation_profile.json" and left[0] > 0:
            left[0] -= 1
            raise OSError("temporary I/O failure")
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", flaky)

    built = []

    def build(quote_meta):
        payload = _three_reads(store, nav)(quote_meta)
        payload["valuation"]["funds"] = [resolve_market_group(name, None, "000001")]   # 页面真正分组的那一次
        built.append(payload["valuation"]["funds"][0])
        return payload

    read_token = lambda: page_refresh.source_token(store)  # noqa: E731
    strict = lambda: page_refresh._dashboard_disk_identity(store)  # noqa: E731
    saved = []

    def persist(value, completed_wall, source, identity):
        if page_refresh._save_dashboard_snapshot(
                store, value, completed_wall, expected_source_token=source,
                expected_identity=identity, token_reader=read_token):
            saved.append(value.payload["valuation"]["funds"][0])

    armed = []

    def builder():
        if not armed:                                    # 外层已读过起点身份之后:资料刷新了别的基金,随后读取连续失败
            armed.append(True)
            _write_market_profile(tmp_path, extra=("999999",))
            left[0] = failed_reads
        return page_refresh.build_dashboard_page(store, build)

    def read(pages, key):
        return pages.read(key, read_token, builder, persist=persist, persistent_token_reader=strict)

    def wait(pages):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            with pages._lock:
                if not pages._running:
                    return
            time.sleep(0.005)
        pytest.fail("后台构建未收尾")

    market_facts._reset_cache()
    pages = PageRefresh()
    pages.start()
    key = ("dashboard", ("alice", str(store.root)), ())
    try:
        assert strict()["market_evidence"] == [["000001", "domestic", "cn"]]      # 外层起点:读得到
        assert read(pages, key).status_code == 202
        wait(pages)
        assert left[0] == 0, "预读、分组(以及 failed_reads=3 时的收尾读身份)都失败过"
        assert built[0] == "海外", "第一轮确实按名称分了组"

        def never_by_name():
            entry = pages._entries.get(key)
            published = entry.value.payload["valuation"]["funds"] if entry is not None and entry.value else None
            restored = page_refresh._load_dashboard_snapshot(store)
            assert published in (None, ["A股"]), "按名称分好的页面不发布"
            assert "海外" not in saved, "也不存成快照"
            assert restored is None or restored[0].payload["valuation"]["funds"] == ["A股"]

        never_by_name()
        for _ in range(4):                               # 作废后的重建:资料读得到
            response = read(pages, key)
            if not hasattr(response, "status_code"):
                break
            wait(pages)
            never_by_name()
        assert response["valuation"]["funds"] == ["A股"]
        assert saved and set(saved) == {"A股"}
        restored = page_refresh._load_dashboard_snapshot(store)
        assert restored[0].payload["valuation"]["funds"] == ["A股"]
        assert restored[2] == strict()
    finally:
        pages.stop()
        market_facts._reset_cache()


def test_snapshot_save_refuses_a_page_grouped_under_other_evidence(account, tmp_path, monkeypatch):
    """保存入口的最后一道闸(直接保存、缓存重算后保存、定时预建都经过它):页面带着的证据来源与要保存的
    身份里记的不是同一份 → 不存;相同才存。"""
    from core.valuation import market_facts
    store, _cache, _nav = account
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    _write_market_profile(tmp_path)
    market_facts._reset_cache()
    try:
        identity = page_refresh._dashboard_disk_identity(store)
        token = page_refresh.source_token(store)

        def save(source):
            return page_refresh._save_dashboard_snapshot(
                store, BuiltPage({"valuation": {"funds": ["page"]}}, evidence_source=source), time.time(),
                expected_source_token=token, expected_identity=identity,
                token_reader=lambda: page_refresh.source_token(store))

        assert identity["market_evidence_source"][0] == "file"
        assert save(["unreadable", *identity["market_evidence_source"][1:]]) is False
        assert save(["absent", identity["market_evidence_source"][1]]) is False
        assert page_refresh._load_dashboard_snapshot(store) is None
        assert save(list(identity["market_evidence_source"])) is True
        assert page_refresh._load_dashboard_snapshot(store) is not None
    finally:
        market_facts._reset_cache()


def test_consumption_proof_survives_a_persistently_unreadable_profile(account, tmp_path, monkeypatch):
    """资料一直读不出来:整轮都按名称分,身份里也是「没有证据」,两者一致 —— 照常签发,不会因此永远存不下首页;
    之后读到了,身份变化,走后台重建。"""
    from pathlib import Path

    from core.valuation import market_facts
    store, _cache, nav = account
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    _write_market_profile(tmp_path)
    real, broken = Path.read_bytes, [True]

    def flaky(self):
        if self.name == "valuation_profile.json" and broken[0]:
            raise OSError("disk trouble")
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", flaky)
    market_facts._reset_cache()
    try:
        first = page_refresh.build_dashboard_page(store, _three_reads(store, nav))
        second = page_refresh.build_dashboard_page(store, _three_reads(store, nav))
        assert first.facts is not None and second.facts is not None
        assert second.facts["market_evidence"] == []
        broken[0] = False
        assert page_refresh._dashboard_disk_identity(store)["market_evidence"] == [["000001", "domestic", "cn"]]
    finally:
        market_facts._reset_cache()


def test_invalid_fact_read_never_serves_old_assets():
    pages = PageRefresh()
    pages.start()
    key = ("dashboard", "alice")
    value = BuiltPage({"valuation": {"funds": ["old"]}}, facts={"money_basis": "valid"})
    pages._entries[key] = page_refresh._Entry(
        ("same",), value=value, persistent_token=value.facts,
        completed=time.monotonic(), completed_wall=time.time(),
    )

    def invalid():
        raise ValueError("损坏")
    try:
        assert pages.read(key, lambda: ("same",), lambda: value,
                          persistent_token_reader=invalid).status_code == 202
    finally:
        pages.stop()


def test_returns_deep_work_leaves_dashboard_slot_available():
    """两个工位时第二个收益深抓排队，首页仍能立即开工。"""
    pages = PageRefresh(workers=2)
    pages.start()
    gate = Event()
    returns_started, dashboard_started = Event(), Event()

    def deep():
        returns_started.set()
        gate.wait(3)
        return BuiltPage({"ok": True})

    try:
        pages.read(("returns_bootstrap", "alice"), lambda: (), deep)
        assert returns_started.wait(1)
        pages.read(("returns_bootstrap", "bob"), lambda: (), deep)
        pages.read(("dashboard", "alice"), lambda: (),
                   lambda: (dashboard_started.set(), BuiltPage({"ok": True}))[1])
        assert dashboard_started.wait(1)
        with pages._lock:
            assert ("returns_bootstrap", "bob") in pages._waiting
    finally:
        gate.set()
        pages.stop()


def test_monitor_view_reuse_keeps_global_baseline_and_private_isolation(account):
    """复用带账户overlay的视图后，金额预取不能把私有字段提交到全局entry。"""
    from core.user_store import overlay_user_cache
    from tests.store_helpers import FakeStore
    from web import fund_ops

    _store, cache_file, _nav = account
    store = FakeStore(root=cache_file.parent / "fake")
    store.user_cache = {"000001": {"buy_ljjz_map": {"2026-09-01": {"ljjz": 1, "dwjz": 1}}}}
    view = config.load_cache_view(("000001",))
    overlay_user_cache(view, store.user_cache)
    with config.cache_read_scope(("000001",)):
        copied = fund_ops._overlaid_cache(store, _view=view)
    assert "buy_ljjz_map" not in copied.baseline["000001"]
    assert copied["000001"]["buy_ljjz_map"] == store.user_cache["000001"]["buy_ljjz_map"]
    copied["000001"]["buy_ljjz_map"]["2026-09-01"]["ljjz"] = 2
    assert view["000001"]["buy_ljjz_map"]["2026-09-01"]["ljjz"] == 1


def test_official_entry_change_rejects_monitor_slot_reuse(account):
    """官净已更新时，五秒内的旧monitor不能再次被签为新金额事实。"""
    from tests.store_helpers import FakeStore
    from web.cache_state import MONITOR_CACHE_LOCK, cache_generation, monitor_result_slot
    from web.services import monitor_service

    _store, cache_file, _nav = account
    store = FakeStore(funds=[{"code": "000001", "name": "A", "shares": "1"}],
                      username="identity-reuse", root=cache_file.parent / "monitor")
    view = config.load_cache_view(("000001",))
    data = {"fund_list": store.funds, "_cache_view": view}
    scope = monitor_service._scope_of(store)
    key = monitor_service._fund_list_key(store.funds)
    with MONITOR_CACHE_LOCK:
        slot = monitor_result_slot(scope)
        slot.update(data=data, ts=time.time(), fund_list_snapshot=key,
                    generation=cache_generation("monitor_result", scope))
    assert monitor_service._read_cached(scope, key) is not None
    assert monitor_service._reuse_monitor_slot(scope, data, store.funds) is data
    raw = json.loads(cache_file.read_bytes())
    raw["000001"]["actual"]["nav"] = 2
    write_json(cache_file, raw)
    assert monitor_service._read_cached(scope, key) is None
    assert monitor_service._reuse_monitor_slot(scope, data, store.funds) is None


def test_monitor_fact_check_never_holds_slot_lock(account, monkeypatch):
    """身份检查等待缓存锁时，另一个线程仍能取得 monitor 槽锁，打断三锁环。"""
    from threading import Thread
    from web.cache_state import MONITOR_CACHE_LOCK, cache_generation, monitor_result_slot
    from web.services import monitor_service

    store, _cache, _nav = account
    scope = monitor_service._scope_of(store)
    funds = [{"code": "000001"}]
    key = monitor_service._fund_list_key(funds)
    with MONITOR_CACHE_LOCK:
        monitor_result_slot(scope).update(
            data={"fund_list": funds}, ts=time.time(), fund_list_snapshot=key,
            generation=cache_generation("monitor_result", scope),
        )
    entered, release, acquired = Event(), Event(), Event()

    def check(_data):
        entered.set()
        return release.wait(2)

    monkeypatch.setattr(monitor_service, "_monitor_view_current", check)
    reader = Thread(target=lambda: monitor_service._read_cached(scope, key))
    contender = Thread(target=lambda: _acquire())
    def _acquire():
        with MONITOR_CACHE_LOCK:
            acquired.set()

    reader.start()
    try:
        assert entered.wait(1)
        contender.start()
        assert acquired.wait(1)
    finally:
        release.set()
        reader.join(3)
        if contender.ident is not None:
            contender.join(3)


def test_dashboard_rejects_monitor_input_drift(account, monkeypatch):
    """monitor 返回与共享视图读取之间变化时，整页不能混拼旧估值与新金额。"""
    from web.services import api_service

    store, cache, _nav = account
    view = config.load_cache_view(("000001",))
    old = {"_cache_view": view}
    raw = json.loads(cache.read_bytes())
    raw["000001"]["actual"]["nav"] = 2
    write_json(cache, raw)
    monkeypatch.setattr(api_service, "get_monitor_result", lambda **_kwargs: old)
    with pytest.raises(page_refresh.StaleBuild):
        api_service._get_dashboard_payload(store=store)


@pytest.mark.parametrize("continuous", (False, True))
def test_money_basis_retries_one_drift_and_rejects_continuous_changes(account, monkeypatch, continuous):
    """读取后官净变化要完整重读，不能把旧正文登记成新身份。"""
    import hashlib
    store, cache, _nav = account
    # v1.12.26:时间预算为 0 时退化为「连续最少轮数后拒绝」(预算内等待见 test_dashboard_churn)
    monkeypatch.setattr(dashboard_identity, "_MONEY_READ_BUDGET_SECONDS", 0)
    original_read = config.read_cache_at
    calls = 0
    def change_after_read(path, codes=None):
        nonlocal calls
        data = original_read(path, codes)
        calls += 1
        if continuous or calls == 1:
            disk = json.loads(cache.read_bytes())
            disk["000001"]["actual"] = {"nav": calls + 1, "ljjz": calls + 1}
            write_json(cache, disk)
        return data
    monkeypatch.setattr(config, "read_cache_at", change_after_read)
    if continuous:
        with pytest.raises(RuntimeError, match="金额依据读取期间发生变化"):
            dashboard_identity.money_basis(store)
    else:
        digest = dashboard_identity.money_basis(store)
        facts = {"000001": {"actual": {"nav": 2, "ljjz": 2}, "buy_ljjz_map": None,
                             "buy_ljjz_info": None, "div_events": None, "booked": None}}
        payload = json.dumps(facts, sort_keys=True, ensure_ascii=True,
                             separators=(",", ":"), allow_nan=False).encode("utf-8")
        assert digest == hashlib.sha256(payload).hexdigest()
    # v1.12.22 收敛读取:单次写入后第二轮读到写后正文即收敛;持续变化读满轮数后拒绝
    assert calls == (dashboard_identity._MONEY_READ_ROUNDS if continuous else 2)


def test_sharded_special_codes_keep_official_money_identity_and_funds(account):
    """分片迁移后原始代码不使首页身份失败，官净变化照常进入金额依据摘要(v1.12.41 起不进硬身份)。"""
    from core import quant_cache_store
    from scripts import migrate_quant_cache_layout as migration

    store, cache, _nav = account
    codes = ["005827", " 005827 ", "00 0002", "中文", "../elsewhere"]
    rows = [{"code": code, "name": code, "shares": str(index + 1),
             "total_cost": str(100 + index)} for index, code in enumerate(codes)]
    write_json(store.funds_file, {"funds": rows})
    original_funds = store.funds_file.read_bytes()
    write_json(cache, {"_version": config.CACHE_VERSION,
                       "_entry_versions": {code: 1 for code in codes},
                       **{code: {"actual": {"nav": index + 1, "ljjz": index + 1}}
                          for index, code in enumerate(codes)}})
    migration.migrate(cache)
    first = page_refresh._dashboard_disk_identity(store)
    assert first["money_basis"]
    view = config.load_cache_view(codes)
    assert {code: view[code]["actual"]["nav"] for code in codes} == {
        code: index + 1 for index, code in enumerate(codes)}
    assert config.view_is_current(view)
    assert quant_cache_store.entry_path(cache, "005827") != quant_cache_store.entry_path(cache, " 005827 ")
    view[" 005827 "]["actual"]["nav"] = 99
    assert config.save_cache(view) == set()
    updated = page_refresh._dashboard_disk_identity(store)
    assert updated["money_basis"] != first["money_basis"]
    assert page_refresh._hard_identity(first) == page_refresh._hard_identity(updated)
    assert store.funds_file.read_bytes() == original_funds


@pytest.mark.parametrize("drift", [True, False])
def test_dashboard_final_identity_distinguishes_drift_from_damage(account, monkeypatch, drift):
    """收尾竞争转为良性过期，坏数据仍拒绝构建而非伪装成竞争。"""
    store, _cache, _nav = account

    def build(_quote_meta):
        for name in ("quant", "user_cache", "nav"):
            record_projection_read(name, 1, lambda: 1)
        return {"valuation": {"funds": ["unverified"]}}

    def failed_identity(_store):
        if drift:
            raise dashboard_identity.MoneyBasisChanged("continuous changes")
        raise ValueError("damaged official facts")

    monkeypatch.setattr(page_refresh, "_dashboard_disk_identity", failed_identity)
    expected = page_refresh.StaleBuild if drift else ValueError
    with pytest.raises(expected):
        page_refresh.build_dashboard_page(store, build)


def test_unstable_money_basis_serves_old_assets_but_funds_change_still_rejects(account, monkeypatch):
    'v1.12.41:金额依据读不稳(预算内仍在被改写)只算软变化 —— 首页回显旧值并后台重建。'
    store, _cache, _nav = account
    value = BuiltPage({"valuation": {"funds": ["old"]}})
    pages = PageRefresh()
    pages.start()
    key = ("dashboard", ("alice", str(store.root)), ("nonadmin",))
    pages._entries[key] = page_refresh._Entry(
        page_refresh.source_token(store), value=value,
        persistent_token=page_refresh._dashboard_disk_identity(store),
        completed=time.monotonic(), completed_wall=time.time(),
    )
    gate = Event()
    token_reader = lambda: page_refresh.source_token(store)  # noqa: E731
    builder = lambda: (gate.wait(3), value)[1]  # noqa: E731
    strict = lambda: page_refresh._dashboard_disk_identity(store)  # noqa: E731
    tolerant = lambda: page_refresh._dashboard_disk_identity(store, tolerate_unstable_money=True)  # noqa: E731

    def unstable(*_args, **_kwargs):
        raise dashboard_identity.MoneyBasisUnstable("首页金额依据读取期间发生变化")

    def funds_changed(*_args, **_kwargs):
        raise dashboard_identity.MoneyBasisChanged("首页金额依据读取期间发生变化")

    try:
        monkeypatch.setattr(dashboard_identity, "money_basis", unstable)
        with pytest.raises(dashboard_identity.MoneyBasisUnstable):
            strict()
        assert tolerant()["money_basis"] is None
        # 只给严格身份(v1.12.40 及以前首页的接法):读不稳即 202
        assert pages.read(key, token_reader, builder, persistent_token_reader=strict).status_code == 202
        served = pages.read(key, token_reader, builder,
                            persistent_token_reader=strict, serve_token_reader=tolerant)
        assert served["valuation"]["funds"] == ["old"]
        assert served["refresh"]["state"] == "refreshing"

        monkeypatch.setattr(dashboard_identity, "money_basis", funds_changed)
        with pytest.raises(dashboard_identity.MoneyBasisChanged):
            tolerant()
        assert pages.read(key, token_reader, builder, persistent_token_reader=strict,
                          serve_token_reader=tolerant).status_code == 202
    finally:
        gate.set()
        pages.stop()


def test_dashboard_page_response_wires_tolerant_serve_identity(account, monkeypatch):
    """首页路由接线：回显判断用容忍读不稳的身份，排队构建 / 落盘仍用严格身份。"""
    store, _cache, _nav = account
    captured = {}

    class FakePages:
        enabled = True

        def restore_dashboard(self, *_args, **_kwargs):
            return None

        def read(self, _key, _token_reader, _builder, **kwargs):
            captured.update(kwargs)
            return "served"

    calls = []

    def identity(_store, **kwargs):
        calls.append(kwargs)
        return {}

    monkeypatch.setattr(page_refresh, "PAGES", FakePages())
    monkeypatch.setattr(page_refresh, "_dashboard_disk_identity", identity)
    assert page_refresh.page_response("dashboard", store, lambda: None, params=("nonadmin",)) == "served"
    captured["persistent_token_reader"]()
    captured["serve_token_reader"]()
    assert calls == [{}, {"tolerate_unstable_money": True}]
