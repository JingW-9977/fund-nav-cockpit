"""v1.6.24:Google 登录移除后,锁「登录页 = 纯用户名/密码表单」+「Google 入口彻底消失」。

原 tests/test_google_oauth_routes.py::TestLoginPageButton(断言登录页有 Google 按钮)随 Google
一并删除;这里反向守卫,防 Google 登录日后被误重新引入。TestClient 跑真实 app(中间件齐全)。
"""
from fastapi.testclient import TestClient

from web.main import app

client = TestClient(app)


def test_login_page_serves_password_form():
    r = client.get("/login")
    assert r.status_code == 200
    # 密码表单仍在(移除 Google 后这是唯一登录入口)
    assert 'name="username"' in r.text
    assert 'name="password"' in r.text
    assert 'action="/login"' in r.text


def test_login_page_has_no_google_entry():
    r = client.get("/login")
    # Google 登录已移除:登录页不得再有任何 Google 入口/样式痕迹
    assert "/api/auth/google" not in r.text
    assert "google-btn" not in r.text
    assert "Google" not in r.text


def test_google_routes_removed():
    # 后端 Google 路由已删:发起端点应 404(而非旧的 503/303)
    r = client.get("/api/auth/google/login", follow_redirects=False)
    assert r.status_code == 404


def test_login_entries_reference_public_icon():
    # / 和 /login 都可能返回登录页，均应显式取公开图标。
    for path in ("/", "/login"):
        r = client.get(path, follow_redirects=False)
        assert r.status_code == 200
        assert '<link rel="icon" type="image/svg+xml" href="/icon.svg"' in r.text
        assert '<link rel="apple-touch-icon" href="/icon-192.png"' in r.text
