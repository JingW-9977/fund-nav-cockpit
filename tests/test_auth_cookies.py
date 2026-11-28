"""v1.6.37-C7:fctoken / fccsrf cookie attributes 契约测试。

修复:samesite='strict' → 'lax' + 显式 expires(双保险 persistent),修 mobile Chrome
重开就要重登的回归。守门点:
  - SameSite=lax(GET 跨站 top-level navigation 带 cookie,POST 类仍受 verify_csrf
    Origin/double-submit/session-bound 三道防线挡;strict 是第 4 道额外保险,改 lax 安全代价可忽略)
  - 同时设 Max-Age 与 Expires(部分老 webview/iOS 只看 Expires 不看 Max-Age,双保险确保 persist)
  - Secure 仅在 HTTPS scheme 下置位(本地 --no-ssl 调试也能用)
  - HttpOnly 只在 fctoken(session token)上;fccsrf 必须前端可读(double-submit pattern)
  - Path=/  适配 SPA
"""
from fastapi import Response

from web.auth import SESSION_TTL, _set_login_cookies


class _MockURL:
    def __init__(self, scheme: str):
        self.scheme = scheme


class _MockReq:
    def __init__(self, scheme: str):
        self.url = _MockURL(scheme)


def _extract_cookies(resp: Response) -> dict[str, str]:
    """从 raw headers 抽取 fctoken / fccsrf 的 Set-Cookie 字符串。"""
    out: dict[str, str] = {}
    for k, v in resp.raw_headers:
        if k != b"set-cookie":
            continue
        s = v.decode()
        if s.startswith("fctoken="):
            out["fctoken"] = s
        elif s.startswith("fccsrf="):
            out["fccsrf"] = s
    return out


class TestSetLoginCookiesHTTPS:
    """HTTPS 场景下 cookie attributes 完整契约。"""

    @classmethod
    def setup_class(cls):
        resp = Response()
        _set_login_cookies(resp, "token-xxx", "csrf-yyy", _MockReq("https"))
        cls.cookies = _extract_cookies(resp)

    def test_both_cookies_emitted(self):
        assert "fctoken" in self.cookies
        assert "fccsrf" in self.cookies

    def test_samesite_lax_not_strict(self):
        # v1.6.37-C7 核心:strict 在 mobile/PWA 持久化失败,改 lax
        for name in ("fctoken", "fccsrf"):
            assert "SameSite=lax" in self.cookies[name], (
                f"{name} 必须 SameSite=lax(C7 修);命中 strict 即回归"
            )
            assert "SameSite=strict" not in self.cookies[name]

    def test_max_age_set(self):
        for name in ("fctoken", "fccsrf"):
            assert f"Max-Age={SESSION_TTL}" in self.cookies[name]

    def test_expires_set(self):
        # v1.6.37-C7 双保险:同时设 Max-Age 与 Expires,防部分老 webview/iOS 只认 Expires
        for name in ("fctoken", "fccsrf"):
            assert "expires=" in self.cookies[name], (
                f"{name} 必须显式设 Expires;只设 Max-Age 在某些场景被降级为 session cookie"
            )

    def test_secure_set_when_https(self):
        for name in ("fctoken", "fccsrf"):
            assert "Secure" in self.cookies[name]

    def test_httponly_only_on_fctoken(self):
        # fctoken 是 session token,JS 不能读(防 XSS 偷 session)
        assert "HttpOnly" in self.cookies["fctoken"]
        # fccsrf 必须前端可读(api/client.ts 走 readCookie 拼 X-CSRF-Token header,double-submit pattern)
        assert "HttpOnly" not in self.cookies["fccsrf"]

    def test_path_root(self):
        for name in ("fctoken", "fccsrf"):
            assert "Path=/" in self.cookies[name]


class TestSetLoginCookiesHTTP:
    """HTTP 场景(本地 --no-ssl 调试)下 Secure 不应置位。"""

    @classmethod
    def setup_class(cls):
        resp = Response()
        _set_login_cookies(resp, "token-xxx", "csrf-yyy", _MockReq("http"))
        cls.cookies = _extract_cookies(resp)

    def test_no_secure_when_http(self):
        for name in ("fctoken", "fccsrf"):
            assert "Secure" not in self.cookies[name], (
                f"{name} 在 http scheme 下不应带 Secure(否则本地 --no-ssl 调试登不上)"
            )

    def test_samesite_still_lax(self):
        for name in ("fctoken", "fccsrf"):
            assert "SameSite=lax" in self.cookies[name]
