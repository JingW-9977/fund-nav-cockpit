"""v1.6.30:整链「真实起服」冒烟 —— 用 fastapi TestClient 跑真实 web.main:app(中间件齐全),
把 健康探活 / 登录页 / 静态资源鉴权 / SPA 深链守门 / 已登录主链路 在同一个真实 app 上串一遍。

定位与 test_spa_routes 互补:那边细测 SPA catch-all / PWA / lab 重定向的各分支;这里只取
每条关键链路的「主路径」做一次端到端冒烟,新增重点是 /healthz(此前散测零覆盖)+ 其 version 契约。

未登录用例靠 TestClient 无 cookie 天然未登录;需登录态/dist 存在的用例用 patch 打桩
(参照 test_spa_routes:patch web.routes.page_routes.is_logged_in / SPA_INDEX),不依赖是否
跑过 npm run build(frontend/dist 不入库)。
"""
from unittest.mock import patch

from fastapi.testclient import TestClient

from web.main import app

client = TestClient(app)


class TestUvicornSmoke:
    """真实 app 整链冒烟:健康 / 登录 / 鉴权 / 深链 / SPA 主链路各跑一遍。"""

    def test_healthz_ok_with_version(self):
        """GET /healthz 返 200,JSON status=='ok' 且含非空字符串 version 字段(探活契约)。"""
        r = client.get("/healthz")
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "ok"
        # ★ v1.6.30 契约:本批为 /healthz 新增 version 字段(供探活/部署核对版本号),
        #   须存在且为非空 str。
        assert "version" in body
        assert isinstance(body["version"], str)
        assert body["version"]

    def test_login_page_is_html(self):
        """GET /login 返 200 且 content-type 含 text/html(登录页公开可达,无需 cookie)。"""
        r = client.get("/login")
        assert r.status_code == 200
        assert "text/html" in r.headers["content-type"]

    def test_assets_js_unauthenticated_redirects_login(self):
        """/assets/ 下业务 JS 未登录 → 303 跳 /login(StaticAuthGuardMiddleware 守 SPA hash 化 JS)。"""
        r = client.get("/assets/index-smoke.js", follow_redirects=False)
        assert r.status_code == 303
        assert r.headers["location"] == "/login"

    def test_spa_deeplink_unauthenticated_redirects_login(self):
        """SPA 深链(/portfolio)未登录 → 303 跳 /login(catch-all 守门,不泄露 SPA 入口)。"""
        r = client.get("/portfolio", follow_redirects=False)
        assert r.status_code == 303
        assert r.headers["location"] == "/login"

    def test_root_authenticated_dist_present_serves_spa(self, tmp_path):
        """已登录 + dist 存在(patch is_logged_in=True / SPA_INDEX 指向临时 index)→ GET / 返 200
        且含 SPA 挂载点 id=root(前端 router 接管的主链路出口)。"""
        index = tmp_path / "index.html"
        index.write_text("<!doctype html><div id=root></div>", encoding="utf-8")
        with patch("web.routes.page_routes.is_logged_in", return_value=True), \
             patch("web.routes.page_routes.SPA_INDEX", index):
            r = client.get("/")
        assert r.status_code == 200
        assert "id=root" in r.text
