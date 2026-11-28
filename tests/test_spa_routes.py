"""v0.6.7 M7:SPA 切到根 / 后的路由(/ 入口 + catch-all 深链 + dist 降级)。

TestClient 跑真实 app(中间件齐全)。鉴权与 dist 存在性 patch,不依赖是否跑过 npm run build
(frontend/dist 不入库)。未登录用例靠 TestClient 无 cookie 天然未登录。
"""
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from web.main import app

client = TestClient(app)


class TestLegacyLabPath:
    """旧 /lab 书签不再有专用 301:与其它未知路径一样走 SPA catch-all
    (未登录 → /login;已登录 → SPA 入口,由前端 `path="*"` 跳回 /)。"""

    def test_lab_unauthenticated_goes_to_login(self):
        r = client.get("/lab/portfolio", follow_redirects=False)
        assert r.status_code == 303
        assert r.headers["location"] == "/login"


class TestRootEntry:
    def test_root_unauthenticated_returns_login(self):
        # M7:/ 未登录返登录页(200 同页表单),不再是旧 vanilla index。
        r = client.get("/", follow_redirects=False)
        assert r.status_code == 200
        assert "text/html" in r.headers["content-type"]

    def test_root_authenticated_dist_present_returns_spa(self, tmp_path):
        index = tmp_path / "index.html"
        index.write_text("<!doctype html><div id=root></div>", encoding="utf-8")
        with patch("web.routes.page_routes.is_logged_in", return_value=True), \
             patch("web.routes.page_routes.SPA_INDEX", index):
            r = client.get("/")
        assert r.status_code == 200
        assert "text/html" in r.headers["content-type"]
        assert "id=root" in r.text

    def test_root_authenticated_dist_missing_returns_503(self):
        missing = Path("frontend") / "dist" / "__not_built__" / "index.html"
        with patch("web.routes.page_routes.is_logged_in", return_value=True), \
             patch("web.routes.page_routes.SPA_INDEX", missing):
            r = client.get("/")
        assert r.status_code == 503
        assert "npm run build" in r.text


class TestSpaCatchAll:
    def test_subpath_unauthenticated_redirects_login(self):
        # catch-all /{path} 守门:深链(/portfolio)未登录跳 /login,不泄露 SPA 入口。
        r = client.get("/portfolio", follow_redirects=False)
        assert r.status_code == 303
        assert r.headers["location"] == "/login"

    def test_subpath_authenticated_serves_index(self, tmp_path):
        # 深链刷新(已登录)回 SPA index,前端 router 接管,不 404。
        index = tmp_path / "index.html"
        index.write_text("<!doctype html><div id=root></div>", encoding="utf-8")
        with patch("web.routes.page_routes.is_logged_in", return_value=True), \
             patch("web.routes.page_routes.SPA_INDEX", index):
            r = client.get("/portfolio")
        assert r.status_code == 200
        assert "id=root" in r.text

    def test_api_unmatched_404_not_swallowed(self):
        # catch-all 排除 api/:未匹配的 /api/* 返真 404,不吞成 SPA HTML。
        r = client.get("/api/nonexistent-xyz", follow_redirects=False)
        assert r.status_code == 404

    def test_api_exact_path_404_not_spa(self):
        # codex P2:精确 /api(无尾斜杠)也须 404,不落到 SPA(startswith "api/" 漏网)。
        r = client.get("/api", follow_redirects=False)
        assert r.status_code == 404


class TestAssetsGuard:
    def test_assets_unauthenticated_redirects_login(self):
        # /assets/* 由 StaticAuthGuardMiddleware 守门(保护 SPA hash 化业务 JS)。
        r = client.get("/assets/index-abc123.js", follow_redirects=False)
        assert r.status_code == 303
        assert r.headers["location"] == "/login"


class TestPwaStatic:
    """v1.0.1:PWA manifest/icon 在 dist 根,显式路由(catch-all 之前命中),公开不验 session。"""

    def test_manifest_served_public(self, tmp_path):
        (tmp_path / "manifest.webmanifest").write_text('{"name":"Fund Cockpit"}', encoding="utf-8")
        # TestClient 无 cookie = 未登录,manifest 仍应 200(公开,登录前 PWA 也要取)
        with patch("web.routes.page_routes.SPA_DIR", tmp_path):
            r = client.get("/manifest.webmanifest")
        assert r.status_code == 200
        assert "application/manifest+json" in r.headers["content-type"]

    def test_icon_served_public(self, tmp_path):
        (tmp_path / "icon.svg").write_text("<svg/>", encoding="utf-8")
        with patch("web.routes.page_routes.SPA_DIR", tmp_path):
            r = client.get("/icon.svg")
        assert r.status_code == 200
        assert "image/svg+xml" in r.headers["content-type"]

    def test_all_manifest_icons_are_public_with_declared_media_types(self):
        # 从真实清单枚举，防止新增图标后遗漏公开路由或误返回 SPA HTML。
        public_dir = Path(__file__).resolve().parents[1] / "frontend/public"
        with patch("web.routes.page_routes.SPA_DIR", public_dir):
            manifest = client.get("/manifest.webmanifest", follow_redirects=False)
            assert manifest.status_code == 200
            icons = manifest.json()["icons"]
            assert icons
            for icon in icons:
                path = icon["src"]
                assert path.startswith("/")
                r = client.get(path, follow_redirects=False)
                assert r.status_code == 200, (path, r.status_code)
                assert "location" not in r.headers
                assert r.headers["content-type"].split(";", 1)[0] == icon["type"]
                assert r.content == (public_dir / path.lstrip("/")).read_bytes()

    def test_maskable_icon_missing_returns_404_without_login_redirect(self, tmp_path):
        with patch("web.routes.page_routes.SPA_DIR", tmp_path):
            r = client.get("/icon-maskable.svg", follow_redirects=False)
        assert r.status_code == 404
        assert "location" not in r.headers

    def test_default_favicon_served_public_without_redirect(self, tmp_path):
        # 旧登录页或浏览器仍会请求默认路径；不能落入 SPA 认证跳转消耗登录限额。
        (tmp_path / "icon.svg").write_text("<svg/>", encoding="utf-8")
        with patch("web.routes.page_routes.SPA_DIR", tmp_path):
            r = client.get("/favicon.ico", follow_redirects=False)
        assert r.status_code == 200
        assert r.text == "<svg/>"
        assert "image/svg+xml" in r.headers["content-type"]
        assert r.headers["cache-control"] == "public, max-age=86400"
        assert "location" not in r.headers

    def test_default_favicon_missing_returns_404_without_login_redirect(self, tmp_path):
        with patch("web.routes.page_routes.SPA_DIR", tmp_path):
            r = client.get("/favicon.ico", follow_redirects=False)
        assert r.status_code == 404
        assert "location" not in r.headers

    @pytest.mark.parametrize("path", ["/apple-touch-icon.png", "/apple-touch-icon-precomposed.png"])
    def test_default_apple_icon_served_public_without_redirect(self, tmp_path, path):
        # 默认苹果图标路径与显式声明都复用已有 PNG，不消耗登录页限额。
        image = (Path(__file__).resolve().parents[1] / "frontend/public/icon-192.png").read_bytes()
        (tmp_path / "icon-192.png").write_bytes(image)
        with patch("web.routes.page_routes.SPA_DIR", tmp_path):
            r = client.get(path, follow_redirects=False)
        assert r.status_code == 200
        assert r.content == image
        assert "image/png" in r.headers["content-type"]
        assert r.headers["cache-control"] == "public, max-age=86400"
        assert "location" not in r.headers

    @pytest.mark.parametrize("path", ["/apple-touch-icon.png", "/apple-touch-icon-precomposed.png"])
    def test_default_apple_icon_missing_returns_404_without_login_redirect(self, tmp_path, path):
        with patch("web.routes.page_routes.SPA_DIR", tmp_path):
            r = client.get(path, follow_redirects=False)
        assert r.status_code == 404
        assert "location" not in r.headers

    def test_manifest_missing_returns_404_not_swallowed(self, tmp_path):
        # dist 缺该文件:返真 404(不被 catch-all 吞成 SPA HTML / 不跳 login)。
        with patch("web.routes.page_routes.SPA_DIR", tmp_path):
            r = client.get("/manifest.webmanifest", follow_redirects=False)
        assert r.status_code == 404
