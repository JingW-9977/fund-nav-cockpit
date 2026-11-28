"""v1.9.0 C4:web 层多用户隔离 —— 三缓存按用户 scope、per-user single-flight、
auth→UserStore 解析(owner 绑定)。"""
import json
import pytest
from fastapi import HTTPException

from core import config
from core.user_store import UserStore
from web import cache_state
from web.services import monitor_service as ms
from web.services import snapshot_service as snap


@pytest.fixture(autouse=True)
def _reset_state():
    cache_state.READ_CACHE.clear()
    cache_state.MONITOR_RESULT_CACHE.clear()
    snap._LAST_SNAP_DATE.clear()
    yield
    cache_state.READ_CACHE.clear()
    cache_state.MONITOR_RESULT_CACHE.clear()
    snap._LAST_SNAP_DATE.clear()


@pytest.fixture
def tmp_data(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    return tmp_path


class TestScopedReadCache:
    def test_same_kind_different_scope_isolated(self):
        a = cache_state.get_cached_read("funds", lambda: "A-data", scope="alice")
        b = cache_state.get_cached_read("funds", lambda: "B-data", scope="bob")
        assert (a, b) == ("A-data", "B-data")
        # 命中各自缓存,builder 不再跑
        assert cache_state.get_cached_read("funds", lambda: "A2", scope="alice") == "A-data"

    def test_invalidate_scoped_only_hits_that_user(self):
        cache_state.get_cached_read("funds", lambda: "A", scope="alice")
        cache_state.get_cached_read("funds", lambda: "B", scope="bob")
        cache_state.invalidate_read_cache("funds", scope="alice")
        assert cache_state.get_cached_read("funds", lambda: "A-new", scope="alice") == "A-new"
        assert cache_state.get_cached_read("funds", lambda: "B-new", scope="bob") == "B"

    def test_invalidate_no_scope_clears_all_users(self):
        cache_state.get_cached_read("funds", lambda: "A", scope="alice")
        cache_state.get_cached_read("funds", lambda: "B", scope="bob")
        cache_state.invalidate_read_cache("funds")  # 系统级/legacy:全用户失效
        assert cache_state.get_cached_read("funds", lambda: "A-new", scope="alice") == "A-new"
        assert cache_state.get_cached_read("funds", lambda: "B-new", scope="bob") == "B-new"

    def test_monitor_result_slot_per_scope(self):
        with cache_state.MONITOR_CACHE_LOCK:
            slot_a = cache_state.monitor_result_slot("alice")
            slot_b = cache_state.monitor_result_slot("bob")
            assert slot_a is not slot_b
            slot_a["data"] = {"x": 1}
        cache_state.invalidate_read_cache("monitor_result", scope="alice")
        with cache_state.MONITOR_CACHE_LOCK:
            assert cache_state.monitor_result_slot("alice")["data"] is None
            assert cache_state.monitor_result_slot("bob") is slot_b


class TestMonitorServicePerUser:
    def test_two_stores_get_independent_results(self, tmp_data, monkeypatch):
        alice, bob = UserStore("alice"), UserStore("bob")
        for s, code in ((alice, "111111"), (bob, "222222")):
            with s.lock:
                s.save_funds([{"code": code, "name": "x", "shares": 1, "cost": 1,
                               "total_cost": 1}])

        def fake_run(fund_list, store=None):
            return ([{"code": f["code"]} for f in fund_list], {}, [], {"scope": store.username})

        monkeypatch.setattr(ms.monitor_engine, "run_monitor", fake_run)
        monkeypatch.setattr(ms, "record_daily_snapshot", lambda d, store=None: None)
        ra = ms.get_monitor_result(store=alice)
        rb = ms.get_monitor_result(store=bob)
        assert ra["results"] == [{"code": "111111"}] and ra["summary"]["scope"] == "alice"
        assert rb["results"] == [{"code": "222222"}] and rb["summary"]["scope"] == "bob"
        # 二次读命中各自缓存(不会串槽)
        assert ms.get_monitor_result(store=alice)["cached"] is True
        assert ms.get_monitor_result(store=alice)["results"] == [{"code": "111111"}]

    def test_refresh_locks_are_per_scope(self):
        assert ms._refresh_lock_for("alice") is ms._refresh_lock_for("alice")
        assert ms._refresh_lock_for("alice") is not ms._refresh_lock_for("bob")


class TestSnapshotScope:
    def test_invalidate_scoped(self):
        snap._LAST_SNAP_DATE["alice"] = "2026-07-07"
        snap._LAST_SNAP_DATE["bob"] = "2026-07-07"
        snap.invalidate_today_snapshot(scope="alice")
        assert "alice" not in snap._LAST_SNAP_DATE and snap._LAST_SNAP_DATE["bob"]
        snap.invalidate_today_snapshot()  # legacy 无 scope:全清
        assert snap._LAST_SNAP_DATE == {}

    def test_history_file_per_store(self, tmp_data):
        # 日期取"今天 − 5 天"而非硬编码:get_portfolio_history(days=30) 的 cutoff 随
        # today_bjt() 滚动,固定日期会在写下 30 天后自然掉出窗外(2026-08-07 实翻车)。
        from datetime import timedelta

        from core.timeutil import today_bjt
        recent = str(today_bjt() - timedelta(days=5))
        s = UserStore("alice")
        snap._save_history([{"date": recent, "market_val": 1.0}], store=s)
        assert snap._load_history(store=s)[0]["market_val"] == 1.0
        assert snap._load_history(store=UserStore("bob")) == []
        assert snap.get_portfolio_history(days=30, store=s)[0]["date"] == recent


class TestCurrentUserStore:
    """current_user_store 以 verify_session 为子依赖(override 级联);单测直接传 user 入参。"""

    def _mock_auth(self, monkeypatch, username, role=None, owner=None):
        from web import auth as auth_mod
        entry = {"hash": "x"}
        if role:
            entry["role"] = role
        if owner:
            entry["owner"] = owner
        monkeypatch.setattr(auth_mod, "load_auth_config_file",
                            lambda path, default=None: {"users": {username: entry}})

    def test_normal_user_gets_own_store(self, tmp_data, monkeypatch):
        from web import auth as auth_mod
        self._mock_auth(monkeypatch, "alice", role="user")
        assert auth_mod.current_user_store(user="alice").username == "alice"

    def test_read_only_with_owner_binds_owner_dir(self, tmp_data, monkeypatch):
        from web import auth as auth_mod
        self._mock_auth(monkeypatch, "robot", role="read_only", owner="admin")
        assert auth_mod.current_user_store(user="robot").username == "admin"

    def test_read_only_without_owner_is_self(self, tmp_data, monkeypatch):
        from web import auth as auth_mod
        self._mock_auth(monkeypatch, "robot", role="read_only")
        assert auth_mod.current_user_store(user="robot").username == "robot"

    def test_admin_owner_field_ignored(self, tmp_data, monkeypatch):
        # owner 只对 read_only 生效 —— 防误配把 admin 数据目录指到别人
        from web import auth as auth_mod
        self._mock_auth(monkeypatch, "admin", role="admin", owner="alice")
        assert auth_mod.current_user_store(user="admin").username == "admin"

    def test_invalid_username_500_not_wrong_dir(self, tmp_data, monkeypatch):
        from web import auth as auth_mod
        self._mock_auth(monkeypatch, "bad/../name")
        with pytest.raises(HTTPException) as exc:
            auth_mod.current_user_store(user="bad/../name")
        assert exc.value.status_code == 500


class TestAuditVisibility:
    """C5:审计按用户过滤 —— 普通用户只看自己;admin 额外看账号管理类白名单,
    但看不到他人资产操作(details 带基金代码/交易信息,跨用户即泄漏)。"""

    def _write_log(self, monkeypatch, tmp_path, rows):
        import json
        from web.services import audit_log_service as als
        log = tmp_path / ".fc_audit.log"
        log.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        monkeypatch.setattr(als, "AUDIT_FILE", log)
        return als

    ROWS = [
        {"ts": "t4", "user": "bob", "action": "sell", "ok": True, "details": {"code": "005827"}},
        {"ts": "t3", "user": "alice", "action": "buy", "ok": True, "details": {"code": "009860"}},
        {"ts": "t2", "user": "bob", "action": "login", "ok": True, "details": {}},
        {"ts": "t1", "user": "alice", "action": "login", "ok": False, "details": {}},
    ]

    def test_normal_user_sees_only_own_rows(self, monkeypatch, tmp_path):
        als = self._write_log(monkeypatch, tmp_path, self.ROWS)
        page = als.read_audit_page(username="alice")
        assert [e["ts"] for e in page["entries"]] == ["t1", "t3"]  # 文件尾=最新,倒序读
        assert all(e["user"] == "alice" for e in page["entries"])

    def test_admin_sees_own_plus_account_events_not_others_assets(self, monkeypatch, tmp_path):
        als = self._write_log(monkeypatch, tmp_path, self.ROWS)
        page = als.read_audit_page(username="admin", include_account_events=True)
        actions = {(e["user"], e["action"]) for e in page["entries"]}
        assert ("bob", "login") in actions and ("alice", "login") in actions
        assert ("bob", "sell") not in actions and ("alice", "buy") not in actions

    def test_non_admin_flag_off_blocks_account_events(self, monkeypatch, tmp_path):
        als = self._write_log(monkeypatch, tmp_path, self.ROWS)
        page = als.read_audit_page(username="bob", include_account_events=False)
        assert [(e["user"], e["action"]) for e in page["entries"]] == [("bob", "login"), ("bob", "sell")]

    def test_offset_counts_visible_rows_only(self, monkeypatch, tmp_path):
        als = self._write_log(monkeypatch, tmp_path, self.ROWS)
        page = als.read_audit_page(offset=1, limit=1, username="bob")
        assert [e["ts"] for e in page["entries"]] == ["t4"]  # 可见序列 [t2, t4] 的第 2 条

    def test_legacy_none_username_unfiltered(self, monkeypatch, tmp_path):
        als = self._write_log(monkeypatch, tmp_path, self.ROWS)
        assert len(als.read_audit_page()["entries"]) == 4


class TestInternalRefreshMultiUser:
    """C5:/internal/refresh 遍历全部用户;单用户失败不拖垮整轮(其余照刷),但回 500 partial;全失败 503。"""

    def _call(self, monkeypatch, tmp_data, fail_users=()):
        from fastapi import HTTPException
        from web.routes import ops_routes
        calls = []

        def fake_get_monitor_result(store=None):
            name = store.username if store else "_global"
            if name in fail_users:
                raise RuntimeError("boom")
            calls.append(name)
            return {"cached": False, "server_elapsed_ms": 1.0}

        monkeypatch.setattr(ops_routes, "get_monitor_result", fake_get_monitor_result)

        class _Req:
            client = type("C", (), {"host": "127.0.0.1"})()

        try:
            resp = ops_routes.internal_refresh(_Req())
        except HTTPException as e:
            return calls, e
        return calls, resp

    def test_iterates_all_users(self, monkeypatch, tmp_data):
        for name in ("alice", "bob"):
            s = UserStore(name)
            with s.lock:
                s.save_funds([])
        calls, resp = self._call(monkeypatch, tmp_data)
        assert sorted(calls) == ["alice", "bob"]
        assert resp["users"] == 2 and resp["refreshed"] == 2

    def test_one_failure_does_not_kill_round(self, monkeypatch, tmp_data):
        for name in ("alice", "bob"):
            s = UserStore(name)
            with s.lock:
                s.save_funds([])
        calls, resp = self._call(monkeypatch, tmp_data, fail_users=("alice",))
        assert calls == ["bob"]
        # 部分失败不再回 200:cron 按 HTTP 码记 FAIL,body 给出失败计数(仍零业务数据)。
        assert resp.status_code == 500
        body = json.loads(resp.body)
        assert body["status"] == "partial"
        assert body["users"] == 2 and body["refreshed"] == 1 and body["failed"] == 1

    def test_all_fail_503(self, monkeypatch, tmp_data):
        s = UserStore("alice")
        with s.lock:
            s.save_funds([])
        _, exc = self._call(monkeypatch, tmp_data, fail_users=("alice",))
        assert exc.status_code == 503

    def test_no_users_dir_returns_explicit_empty_state(self, monkeypatch, tmp_data):
        """T57(Review R1 P1):legacy 全局回退已删 —— 空用户目录不调业务服务,直接回明确空状态。"""
        calls, resp = self._call(monkeypatch, tmp_data)
        assert calls == []
        assert resp == {"status": "ok", "users": 0, "refreshed": 0, "failed": 0, "cached": 0, "server_elapsed_ms": 0.0}


class TestUserCacheSplit:
    """C6:三个用户私有字段拆 user_cache.json —— overlay/extract 往返、
    引擎剥离保存、LJJZ 预取按用户落盘、intraday 快照按用户清。"""

    @pytest.fixture
    def tmp_all(self, monkeypatch, tmp_path):
        monkeypatch.setattr(config, "DATA_DIR", tmp_path)
        monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "quant_engine_cache.json")
        monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
        return tmp_path

    def test_overlay_and_extract_roundtrip(self):
        from core.user_store import extract_user_fields, overlay_user_cache
        cache = {"_version": "5.1", "005827": {"actual": {"rate": 0.5}}}
        user_map = {"005827": {"buy_ljjz_map": {"2026-01-01": {"ljjz": 1.5}},
                               "intraday_pnl_snapshot": {"date": "20260707"}}}
        overlay_user_cache(cache, user_map)
        assert cache["005827"]["buy_ljjz_map"]["2026-01-01"]["ljjz"] == 1.5
        assert cache["005827"]["actual"] == {"rate": 0.5}  # 市场数据不受影响
        out = extract_user_fields(cache)
        assert out == user_map                     # 完整剥回
        assert "buy_ljjz_map" not in cache["005827"]  # 视图已洗净,可安全 save_cache
        assert cache["005827"]["actual"] == {"rate": 0.5}

    def test_extract_reflects_pops(self):
        # 业务(换锚)pop 掉视图里的 intraday → extract 后 user_map 里也消失
        from core.user_store import extract_user_fields, overlay_user_cache
        cache = {"005827": {}}
        overlay_user_cache(cache, {"005827": {"intraday_pnl_snapshot": {"date": "x"}}})
        cache["005827"].pop("intraday_pnl_snapshot")
        assert extract_user_fields(cache) == {}

    def test_engine_scrubbed_save_keeps_global_clean(self, tmp_all):
        from core.engine.monitor import LiveMonitorEngine
        s = UserStore("alice")
        eng = LiveMonitorEngine()
        with config.CACHE_LOCK:
            cache = config.load_cache()
            cache.setdefault("005827", {})["actual"] = {"rate": 0.5}
            cache["005827"]["intraday_pnl_snapshot"] = {"date": "20260707", "est_rate": 0.4}
            user_map = eng._save_cache_scrubbed(cache, s)
        # 全局盘上无私有字段,市场数据在
        on_disk = config.read_cache_at(config.CACHE_FILE)
        assert "intraday_pnl_snapshot" not in on_disk["005827"]
        assert on_disk["005827"]["actual"] == {"rate": 0.5}
        # 视图 overlay 回来了(后续代码继续读),user_map 待落
        assert cache["005827"]["intraday_pnl_snapshot"]["est_rate"] == 0.4
        assert user_map["005827"]["intraday_pnl_snapshot"]["est_rate"] == 0.4

    def test_prefetch_ljjz_writes_user_cache_not_global(self, tmp_all, monkeypatch):
        from web import fund_ops
        s = UserStore("alice")
        fund_list = [{"code": "005827", "name": "x", "shares": "10", "cost": "1.0",
                      "total_cost": "10.00",
                      "history": [{"type": "buy", "date": "2026-01-05", "shares": "10"}]}]
        # v1.9.23 R4:prefetch 落盘走陈旧 writer 守门 —— 落盘前会拿权威 funds.json 与
        # 本轮 fund_list 比对完整状态 token。真实调用链的 fund_list 恒来自 store.load_funds(),
        # 这里必须把同一份持仓先落盘,否则权威侧是空列表 = 「视图已过期」被正确放弃。
        with s.lock:
            s.save_funds(fund_list)
        fund_list = s.load_funds()
        fetched = {("005827", "2026-01-05"): {"ljjz": "1.55", "dwjz": "1.50"}}
        with config.CACHE_LOCK:
            cache = fund_ops._prefetch_buy_ljjz_locked(fund_list, fetched, store=s)
        assert cache["005827"]["buy_ljjz_map"]["2026-01-05"]["ljjz"] == "1.55"  # 视图可读
        assert s.load_user_cache()["005827"]["buy_ljjz_map"]["2026-01-05"]["ljjz"] == "1.55"
        on_disk = config.read_cache_at(config.CACHE_FILE)
        assert "buy_ljjz_map" not in on_disk.get("005827", {})  # 全局不承载

    def test_prefetch_need_sees_user_cache(self, tmp_all):
        # 缺口计算在 overlay 视图上做 —— 用户已有的 LJJZ 不会被判缺失重抓
        from web import fund_ops
        s = UserStore("alice")
        with s.lock:
            s.save_user_cache({"005827": {"buy_ljjz_map": {"2026-01-05": {"ljjz": "1.5", "dwjz": "1.4"}}}})
        fund_list = [{"code": "005827", "name": "x", "shares": "10", "cost": "1.0",
                      "history": [{"type": "buy", "date": "2026-01-05", "shares": "10"}]}]
        need = fund_ops._collect_ljjz_need(fund_list, fund_ops._overlaid_cache(s))
        assert need == []

    def test_invalidate_intraday_per_user(self, tmp_all):
        from web.fund_ops import invalidate_intraday_pnl_snapshot
        a, b = UserStore("alice"), UserStore("bob")
        for s in (a, b):
            with s.lock:
                s.save_user_cache({"005827": {"intraday_pnl_snapshot": {"date": "20260707"}}})
        invalidate_intraday_pnl_snapshot("005827", store=a)
        assert a.load_user_cache() == {}          # 剥空的 code 槽整体清掉
        assert "intraday_pnl_snapshot" in b.load_user_cache()["005827"]  # 别人不受影响


class TestExportStoreThreading:
    """codex v1.9.0 P2 回归:positions CSV 导出必须把 store 贯穿到 build_positions_payload
    (overlay 的用户私有缓存决定收益口径,漏传 = 导出与页面口径漂移)。"""

    def test_export_positions_passes_store_through(self, tmp_data, monkeypatch):
        from web.services import export_service
        s = UserStore("alice")
        seen = {}
        monkeypatch.setattr(export_service, "get_monitor_result",
                            lambda store=None: {"results": [], "fund_list": []})

        def fake_build(monitor, store=None):
            seen["store"] = store
            return {"positions": [], "total_market": 0, "total_cost": 0, "total_rate": None}

        monkeypatch.setattr("web.fund_ops.build_positions_payload", fake_build)
        export_service.export_positions_csv(store=s)
        assert seen["store"] is s
