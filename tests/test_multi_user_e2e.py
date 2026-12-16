"""v1.9.0 端到端隔离(真 FastAPI TestClient + 真 auth 栈,不 override 依赖):

真实 bcrypt 登录 → session cookie → CSRF 三件套 → 双用户各自建仓 →
互相不可见(API 与磁盘双向验证)+ 手动锚 admin-only 403/200。
只 patch 网络出站(lookup_fund_name / LJJZ 预取 / 锚解析池),鉴权/存储全真。
"""
import json

import pytest
from fastapi.testclient import TestClient

from core import anchor_overrides, config
from web import auth as auth_mod
from web.main import app
from web.services.api_service import funds_revision_of


@pytest.fixture
def env(tmp_path, monkeypatch):
    # ── 数据层全部指向 tmp ──
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "FUNDS_FILE", tmp_path / "funds.json")   # legacy 不存在
    monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "quant_engine_cache.json")
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    # ── auth 层指向 tmp(真实 bcrypt 账号表 + session 目录)──
    auth_file = tmp_path / ".fc_auth.json"
    sess_dir = tmp_path / ".fc_sessions"
    sess_dir.mkdir()
    monkeypatch.setattr(auth_mod, "AUTH_FILE", auth_file)
    monkeypatch.setattr(auth_mod, "SESSION_DIR", sess_dir)
    users = {
        "admin": auth_mod._auth_entry("admin-pass-123", role="admin"),
        "alice": auth_mod._auth_entry("alice-pass-123", role="user"),
        "bob": auth_mod._auth_entry("bob-pass-1234", role="user"),
    }
    users["viewer"] = {
        **auth_mod._auth_entry("viewer-pass-123", role="read_only"),
        "owner": "alice",
    }
    auth_file.write_text(json.dumps({"users": users}), encoding="utf-8")
    # ── 出站网络全部拍死(只挡网络,不挡业务逻辑)──
    monkeypatch.setattr("web.services.fund_service.lookup_fund_name", lambda code: f"测试基金{code}")
    monkeypatch.setattr("web.fund_ops._fetch_ljjz_network", lambda need: {})

    class _NoopPool:
        def submit(self, *a, **k):
            return None

    monkeypatch.setattr("web.services.fund_service.GLOBAL_FETCH_POOL", _NoopPool())
    # 进程内读缓存清场(scope 隔离本身有单测,这里防跨用例串)
    from web import cache_state
    cache_state.READ_CACHE.clear()
    cache_state.MONITOR_RESULT_CACHE.clear()
    return tmp_path


def _login(client: TestClient, user: str, pw: str):
    r = client.post("/api/login", json={"username": user, "password": pw},
                    headers={"origin": "http://testserver"})
    assert r.status_code == 200, r.text
    csrf = client.cookies.get("fccsrf")
    assert csrf
    return {"x-csrf-token": csrf, "origin": "http://testserver", "x-fc-account": user}


def _client():
    # 每个用户一个独立 client(独立 cookie jar = 独立会话)
    return TestClient(app)


class TestEndToEndIsolation:

    def test_two_users_full_isolation(self, env):
        ca, cb = _client(), _client()
        ha = _login(ca, "alice", "alice-pass-123")
        hb = _login(cb, "bob", "bob-pass-1234")

        # alice 建仓
        r = ca.post("/api/funds", headers=ha, json={
            "code": "005827", "shares": "100", "cost": "1.2345"})
        assert r.status_code == 200, r.text
        # bob 建自己的仓
        r = cb.post("/api/funds", headers=hb, json={
            "code": "009860", "shares": "50", "cost": "1.0"})
        assert r.status_code == 200, r.text

        # API 视角:各自只见自己的
        codes_a = {f["code"] for f in ca.get("/api/funds").json()["funds"]}
        codes_b = {f["code"] for f in cb.get("/api/funds").json()["funds"]}
        assert codes_a == {"005827"} and codes_b == {"009860"}
        # 交叉取单只:404(对方持仓在自己命名空间不存在)
        assert cb.get("/api/funds/005827").status_code == 404
        assert ca.get("/api/funds/009860").status_code == 404

        # 磁盘视角:各自目录各自文件
        fa = json.loads((env / "users" / "alice" / "funds.json").read_text(encoding="utf-8"))
        fb = json.loads((env / "users" / "bob" / "funds.json").read_text(encoding="utf-8"))
        assert [f["code"] for f in fa["funds"]] == ["005827"]
        assert [f["code"] for f in fb["funds"]] == ["009860"]
        assert not (env / "funds.json").exists()   # 全局 legacy 文件不再产生

    def test_anchor_admin_only_end_to_end(self, env):
        ca, cadm = _client(), _client()
        ha = _login(ca, "alice", "alice-pass-123")
        hadm = _login(cadm, "admin", "admin-pass-123")
        r = ca.post("/api/funds", headers=ha, json={"code": "005827", "shares": "1", "cost": "1"})
        assert r.status_code == 200
        # 普通用户改锚 → 403,全局表不动
        r = ca.put("/api/funds/005827", headers=ha, json={"anchor": "sh000300"})
        assert r.status_code == 403
        assert anchor_overrides.load_overrides() == {}
        # admin 改锚 → 200,落全局表(admin 自己空间没有该基金 → 先建)
        r = cadm.post("/api/funds", headers=hadm, json={"code": "005827", "shares": "1", "cost": "1"})
        assert r.status_code == 200
        r = cadm.put("/api/funds/005827", headers=hadm, json={"anchor": "sh000300"})
        assert r.status_code == 200, r.text
        assert anchor_overrides.load_overrides()["005827"]["anchor"] == "sh000300"

    @pytest.mark.parametrize("anchor", ["sh000300", "", "   "])
    def test_user_anchor_mixed_request_leaves_funds_and_override_unchanged(self, env, anchor):
        """直接请求也不能换锚或恢复自动，拒绝后资金文件逐字不变。"""
        ca, cadm = _client(), _client()
        ha = _login(ca, "alice", "alice-pass-123")
        hadm = _login(cadm, "admin", "admin-pass-123")
        for client, headers in ((ca, ha), (cadm, hadm)):
            response = client.post("/api/funds", headers=headers,
                                   json={"code": "005827", "shares": "1", "cost": "1"})
            assert response.status_code == 200
        response = cadm.put("/api/funds/005827", headers=hadm, json={"anchor": "sh000300"})
        assert response.status_code == 200
        funds_file = env / "users" / "alice" / "funds.json"
        before = funds_file.read_bytes()
        overrides = anchor_overrides.load_overrides()
        response = ca.put("/api/funds/005827", headers=ha,
                          json={"anchor": anchor, "name": "新名", "group": "新组"})
        assert response.status_code == 403
        assert funds_file.read_bytes() == before
        assert anchor_overrides.load_overrides() == overrides

    def test_unauthenticated_401(self, env):
        c = _client()
        assert c.get("/api/funds").status_code == 401


class TestWriteRejectionOnCorruptFunds:
    """★ v1.9.23 codex R7 起:磁盘上的坏数据让写路径 409,文案必须指向真实存在的处置入口。
    v1.12.62 删除 /api/health/data 后没有页面 / 接口入口,文案直接点名基金与字段,并指向服务器上的
    funds.json 与 .bak 备份;原「同一行在诊断里看得见」的对照随诊断接口一并删除。

    这里全真:真 bcrypt 登录 + 真 CSRF + 真 UserStore 磁盘文件。
    """


    def test_409_on_broken_container_names_fund_and_leaves_file(self, env):
        c = _client()
        h = _login(c, "alice", "alice-pass-123")
        # 先正常建仓(走真实路由建出目录与文件),再把磁盘上的 history 改成显式 null
        assert c.post("/api/funds", headers=h,
                      json={"code": "005827", "shares": "100", "cost": "1.2345"}).status_code == 200
        funds_file = env / "users" / "alice" / "funds.json"
        raw = json.loads(funds_file.read_text(encoding="utf-8"))
        raw["funds"][0]["history"] = None
        funds_file.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

        # ① 写入被拒:409,文案点名基金与字段,并指向 funds.json 与备份(不指向已删的接口 / 面板)
        r = c.post("/api/funds/005827/buy", headers=h, json={"shares": "10", "nav": "1.5"})
        assert r.status_code == 409, r.text
        detail = r.json()["detail"]
        assert "005827" in detail and "history" in detail, detail
        assert "funds.json" in detail and ".bak" in detail, detail
        for gone in ("/api/health/data", "诊断面板", "数据状态", "系统 → 数据健康"):
            assert gone not in detail, f"指向了不存在的入口: {gone}"

        # ② 份额一字未改(拒绝发生在任何 mutation 之前)
        after = json.loads(funds_file.read_text(encoding="utf-8"))["funds"][0]
        assert after["shares"] == "100.00", f"份额被改动了: {after['shares']}"
        assert after["cost"] == "1.2345"
        assert after["history"] is None, "写路径不许在拒绝时顺手「修好」容器"


    def test_write_on_corrupt_funds_is_409_and_file_untouched(self, env):
        """★ R10-P1#1 同类:损坏态上的**用户写路径**必须 409,不能覆写。

        loader 把损坏退化成 `[]`,create 拿它当"当前全部持仓" append 后整份 save ——
        损坏文件被覆写成「只剩这一笔」,原有(读不出来的)持仓全丢(探针坐实:
        create 返回 ok、文件被覆写、原内容只在 .bak 里)。截断 JSON(decode_error)
        与 funds=42(list_invalid)两种形态都要挡;update 同链一并验。
        """
        c = _client()
        h = _login(c, "alice", "alice-pass-123")
        assert c.post("/api/funds", headers=h,
                      json={"code": "005827", "shares": "100", "cost": "1.2345"}).status_code == 200
        funds_file = env / "users" / "alice" / "funds.json"
        for corrupt in (b'{"funds": [{"code"', b'{"funds": 42, "_schema_version": "1.0"}'):
            funds_file.write_bytes(corrupt)
            r = c.post("/api/funds", headers=h,
                       json={"code": "017193", "shares": "10", "cost": "1.0"})
            assert r.status_code == 409, (corrupt, r.text)
            assert "损坏" in r.json()["detail"] and "funds.json" in r.json()["detail"]
            r2 = c.put("/api/funds/005827", headers=h, json={"shares": "80"})
            assert r2.status_code == 409, (corrupt, r2.text)
            assert funds_file.read_bytes() == corrupt, "损坏态下写接口改动了 funds.json"
            assert not list(funds_file.parent.glob("funds.json.bak*")), \
                "损坏态下写接口触发了备份轮转"

    def test_whitespace_code_is_manageable_end_to_end(self, env):
        """★ R9-P1#4:`" 005827 "` 这一行必须能改、能删,快照也要清得掉。

        R8 只让 `get_fund_index` 走了规范身份,cache 那一侧还是原样 key ——
        买卖之后陈旧的盘中快照清不掉,/api/portfolio 继续按变动前份额显示今日预估收益。
        """
        from core.user_store import UserStore
        c = _client()
        h = _login(c, "alice", "alice-pass-123")
        assert c.post("/api/funds", headers=h,
                      json={"code": "005827", "shares": "100", "cost": "1.2345"}).status_code == 200
        funds_file = env / "users" / "alice" / "funds.json"
        raw = json.loads(funds_file.read_text(encoding="utf-8"))
        raw["funds"][0]["code"] = " 005827 "          # 手工编辑留下的前后空白
        funds_file.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        # 该行的 user_cache slot 按**原样 key** 建(monitor 就是这么写的)
        store = UserStore("alice")
        with store.lock:
            store.save_user_cache({" 005827 ": {"intraday_pnl_snapshot": {"est_pnl": "999"}}})

        # ① 单只详情能拿到(CRUD 可达)
        assert c.get("/api/funds/005827").status_code == 200
        # ② 改份额能改到,且陈旧快照被清掉(改份额才触发 invalidate,改分组不触发)
        assert c.put("/api/funds/005827", headers=h, json={"shares": "80"}).status_code == 200
        assert json.loads(funds_file.read_text(encoding="utf-8"))["funds"][0]["shares"] == "80.00"
        assert " 005827 " not in store.load_user_cache(), \
            "规范化只做一半:CRUD 改到了行,cache 里那份陈旧盘中快照却清不掉"
        # ③ 批量删除也能命中(schema 先 strip、服务层按规范身份比)
        r = c.post("/api/funds/batch-delete", headers=h, json={
            "codes": [raw["funds"][0]["code"]], "expected_revision": funds_revision_of(store),
        })
        assert r.status_code == 200, r.text
        assert json.loads(funds_file.read_text(encoding="utf-8"))["funds"] == []

    def test_direct_delete_purges_raw_key_user_cache(self, env):
        """★ R10-P2#1:**直接删除**(不先改份额)也要清得掉原样 key 的 user_cache。

        上面那条 e2e 在②先改了份额 —— invalidate 顺手把 raw-key 快照清了,③的批删
        实际测不到删除链自己的清理;而 `purge_user_cache_entries` 此前是 exact-key pop,
        删除传规范化 code、cache key 是 " 005827 " → 必打空,孤儿留存。
        """
        from core.user_store import UserStore
        c = _client()
        h = _login(c, "alice", "alice-pass-123")
        assert c.post("/api/funds", headers=h,
                      json={"code": "005827", "shares": "100", "cost": "1.2345"}).status_code == 200
        funds_file = env / "users" / "alice" / "funds.json"
        raw = json.loads(funds_file.read_text(encoding="utf-8"))
        raw["funds"][0]["code"] = " 005827 "
        funds_file.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        store = UserStore("alice")
        with store.lock:
            store.save_user_cache({" 005827 ": {"intraday_pnl_snapshot": {"est_pnl": "999"}},
                                   "017193": {"buy_ljjz_map": {}}})

        r = c.delete("/api/funds/005827", headers=h)
        assert r.status_code == 200, r.text
        assert json.loads(funds_file.read_text(encoding="utf-8"))["funds"] == []
        left = store.load_user_cache()
        assert " 005827 " not in left, "直接删除后原样 key 的 user_cache entry 仍残留(孤儿)"
        assert "017193" in left, "只许清被删基金的 entry,别的不许动"


def test_shared_session_refuses_old_tab_before_write_or_download(env):
    from core.user_store import UserStore

    client = _client()
    old = _login(client, "alice", "alice-pass-123")
    current = _login(client, "bob", "bob-pass-1234")
    assert client.post("/api/funds", headers=current,
                       json={"code": "990884", "shares": "1", "cost": "1"}).status_code == 200
    path = UserStore("bob").funds_file
    before = path.read_bytes()
    # 旧页拿到新会话的防伪标记也不能写；旧客户端完全不传账户同样拒绝。
    for expected in (old["x-fc-account"], None):
        headers = current.copy()
        if expected:
            headers["x-fc-account"] = expected
        else:
            headers.pop("x-fc-account")
        calls = [
            client.delete("/api/funds/990884", headers=headers),
            client.post("/api/backup/upload", headers={**headers, "x-filename": "demo.json"},
                        content=b'{"funds":[]}'),
            client.get("/api/backup/download", headers=headers),
            client.get("/api/export/funds.csv", headers=headers),
        ]
        assert all(r.status_code == 409 and r.headers["X-FC-Account"] == "bob" for r in calls)
        assert path.read_bytes() == before
    assert client.get("/api/export/funds.csv", headers=current).status_code == 200


def test_retry_failed_buy_requires_fresh_manual_row_and_preserves_monetary_facts(env, monkeypatch):
    from core.user_store import UserStore
    from core.engine.monitor import LiveMonitorEngine
    from core.money import D

    code = "990885"
    client = _client()
    headers = _login(client, "alice", "alice-pass-123")
    store = UserStore("alice")
    original = {"buy_date": "2024-03-12", "buy_amount": "125.00", "fee_rate": "0",
                "retry_count": 10, "last_error": "example"}
    with store.lock:
        store.save_funds([{"code": code, "name": "示例", "shares": "100", "cost": "1", "total_cost": "100",
                           "failed_pending_buys": [original, dict(original), {**original, "src": "dca_prediction"},
                                                   {**original, "buy_amount": "0"}]}])
    url = f"/api/funds/{code}/failed-buys/retry"
    rows = client.get(f"/api/funds/{code}/history").json()["history"]
    tokens = [row["retry_id"] for row in rows if "retry_id" in row]
    assert len(tokens) == len(set(tokens)) == 2
    body = {"retry_id": tokens[1]}
    before = store.funds_file.read_bytes()
    viewer = _client()
    readonly = _login(viewer, "viewer", "viewer-pass-123")
    assert viewer.post(url, headers=readonly, json=body).status_code == 403
    assert client.post(url, headers=headers, json={**body, "buy_amount": 5}).status_code == 422
    audits = []
    monkeypatch.setattr("web.routes.fund_routes.audit", lambda user, action, details, **kwargs:
                        audits.append((action, details, kwargs.get("ok", True))))
    stale = client.post(url, headers=headers, json={"retry_id": "f" * 64})
    assert stale.status_code == 409
    assert audits[-1][0] == "retry_failed_buy" and not audits[-1][2]
    assert audits[-1][1]["error"] == stale.json()["detail"]
    missing = client.post("/api/funds/990887/failed-buys/retry", headers=headers, json=body)
    assert missing.status_code == 404
    assert audits[-1][1]["error"] == missing.json()["detail"] != stale.json()["detail"]
    assert store.funds_file.read_bytes() == before
    assert client.post(url, headers=headers, json=body).status_code == 200
    assert audits[-1][2] and "error" not in audits[-1][1]
    for token in tokens:
        assert client.post(url, headers=headers, json={"retry_id": token}).status_code == 409
    # 重开存储后，仍只有原单在等待结算，保留未选择的归档记录。
    item, = UserStore("alice").load_funds()
    assert item["total_cost"] == item["shares"] == D("100")
    assert len(item["failed_pending_buys"]) == 3
    pending, = item["pending_buys"]
    assert pending["retry_count"] == 0 and pending["buy_amount"] == original["buy_amount"]
    assert pending["buy_date"] == original["buy_date"] and pending["last_error"] is None
    cache = {code: {"actual": {"date": original["buy_date"], "nav": D("1.25")}}}
    assert LiveMonitorEngine()._settle_pending_buys([item], cache)[1]
    assert item["total_cost"] == D("225") and item["shares"] == D("200")
    assert not LiveMonitorEngine()._settle_pending_buys([item], cache)[1]
