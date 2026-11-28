"""v1.13.9(Review R2 P2-A):`get_ljjz_at_date(session=..., on_request=...)` 的扩展,缺省行为不变。

- `session` 指定时三段路径(精确日 / 30 天回退 / 末页)都走它,不碰 `FETCHER.session`;
- `on_request` 在**每次 HTTP 之前**被调用一次(回调次数 = HTTP 次数),返回 False 立即返回 None、不再发请求;
- 两参数都不传时走 `self.session`,结果与原实现相同(既有 `test_ljjz_at_date_fallback.py` 一行未改);
- Review R3 P2-1:传了 `on_request` 时不跟随重定向(`allow_redirects=False`),3xx 按无数据放弃、不再发请求;
  缺省路径不传 `allow_redirects`(沿用 requests 默认)。
"""
import json
from decimal import Decimal

from core.data import FETCHER


class _Resp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.content = json.dumps(payload).encode("utf-8")
        self.headers = {}

    def json(self):
        return self._payload


def _rows(dates):
    return [{"FSRQ": d, "DWJZ": f"1.{d[-2:]}", "LJJZ": f"2.{d[-2:]}"} for d in dates]


class _Session:
    """精确日空 → 回退首页 20 行、TotalCount 21 → 末页 1 行:三段路径各一次 HTTP。"""

    def __init__(self):
        self.calls = []
        self.kwargs = []

    def get(self, url, params=None, headers=None, timeout=None, **kwargs):
        self.calls.append(dict(params))
        self.kwargs.append(kwargs)
        if params["startDate"] == params["endDate"]:
            return _Resp({"Data": {"LSJZList": []}, "TotalCount": 0})
        if params["pageIndex"] == 1:
            return _Resp({"Data": {"LSJZList": _rows([f"2026-08-{d:02d}" for d in range(24, 4, -1)])},
                          "TotalCount": 21})
        return _Resp({"Data": {"LSJZList": _rows(["2026-08-03"])}, "TotalCount": 21})


class _Forbidden:
    def get(self, *_a, **_k):
        raise AssertionError("指定 session 时不得走 FETCHER.session")


def test_session_and_on_request_cover_all_three_requests(monkeypatch):
    monkeypatch.setattr(FETCHER, "session", _Forbidden())
    sess = _Session()
    hooks = []

    def on_request():
        hooks.append(len(sess.calls))      # 回调发生在本次 HTTP 之前
        return True

    got = FETCHER.get_ljjz_at_date("270023", "2026-08-01", session=sess, on_request=on_request)
    assert got == (Decimal("2.03"), Decimal("1.03"))
    assert len(sess.calls) == 3
    assert hooks == [0, 1, 2], "三段路径(精确日 / 30 天回退 / 末页)每次 HTTP 之前各回调一次"


def test_on_request_false_stops_immediately(monkeypatch):
    sess = _Session()
    answers = iter([True, False, True])
    got = FETCHER.get_ljjz_at_date("270023", "2026-08-01", session=sess, on_request=lambda: next(answers))
    assert got is None
    assert len(sess.calls) == 1, "第二次回调返回 False:不再发任何请求"


def test_on_request_false_on_last_page_returns_none(monkeypatch):
    sess = _Session()
    answers = iter([True, True, False])
    got = FETCHER.get_ljjz_at_date("270023", "2026-08-01", session=sess, on_request=lambda: next(answers))
    assert got is None, "末页被拒不退回首页末条:整次取价放弃"
    assert len(sess.calls) == 2


def test_default_arguments_unchanged(monkeypatch):
    sess = _Session()
    monkeypatch.setattr(FETCHER, "session", sess)
    got = FETCHER.get_ljjz_at_date("270023", "2026-08-01")
    assert got == (Decimal("2.03"), Decimal("1.03"))
    assert len(sess.calls) == 3


def test_hook_mode_does_not_follow_redirects():
    sess = _Session()
    hooks = []
    FETCHER.get_ljjz_at_date("270023", "2026-08-01", session=sess, on_request=lambda: hooks.append(1) or True)
    assert all(kw.get("allow_redirects") is False for kw in sess.kwargs)


def test_redirect_in_hook_mode_gives_up_without_more_requests():
    class _Redirect(_Session):
        def get(self, url, params=None, headers=None, timeout=None, **kwargs):
            super().get(url, params=params, headers=headers, timeout=timeout, **kwargs)
            return _Resp({}, status=302)

    sess = _Redirect()
    hooks = []
    got = FETCHER.get_ljjz_at_date("270023", "2026-08-01", session=sess,
                                   on_request=lambda: hooks.append(1) or True)
    assert got is None
    assert len(sess.calls) == 1 and len(hooks) == 1


def test_default_path_does_not_pass_allow_redirects(monkeypatch):
    sess = _Session()
    monkeypatch.setattr(FETCHER, "session", sess)
    FETCHER.get_ljjz_at_date("270023", "2026-08-01")
    assert sess.kwargs and all("allow_redirects" not in kw for kw in sess.kwargs)


# ── v1.13.9 final_consistency P2:`get_nav_raw(session=..., on_request=...)` 同一套扩展,缺省行为不变 ──
class _NavSession:
    def __init__(self, status=200, rows=None):
        self.calls = []
        self.kwargs = []
        self.status = status
        self.rows = rows or []

    def get(self, url, params=None, headers=None, timeout=None, **kwargs):
        self.calls.append(dict(params))
        self.kwargs.append(kwargs)
        return _Resp({"Data": {"LSJZList": self.rows}}, status=self.status)


def test_get_nav_raw_default_path_unchanged(monkeypatch):
    sess = _NavSession(rows=_rows(["2026-08-04", "2026-08-03"]))
    monkeypatch.setattr(FETCHER, "session", sess)
    got = FETCHER.get_nav_raw("270023", page_size=3)
    assert [r["FSRQ"] for r in got] == ["2026-08-04", "2026-08-03"]
    assert sess.kwargs == [{}], "缺省路径不传 allow_redirects,沿用 requests 默认"
    assert sess.calls[0]["pageSize"] == 20


def test_get_nav_raw_with_hook_uses_session_and_no_redirect(monkeypatch):
    monkeypatch.setattr(FETCHER, "session", _Forbidden())
    sess = _NavSession(rows=_rows(["2026-08-04"]))
    hooks = []
    got = FETCHER.get_nav_raw("270023", page_size=3, session=sess, on_request=lambda: hooks.append(1) or True)
    assert [r["FSRQ"] for r in got] == ["2026-08-04"] and hooks == [1]
    assert sess.kwargs == [{"allow_redirects": False}]


def test_get_nav_raw_redirect_or_denied_returns_empty(monkeypatch):
    monkeypatch.setattr(FETCHER, "session", _Forbidden())
    sess = _NavSession(status=302, rows=_rows(["2026-08-04"]))
    assert FETCHER.get_nav_raw("270023", session=sess, on_request=lambda: True) == []
    assert len(sess.calls) == 1, "3xx 不跟随、不再发请求"
    sess2 = _NavSession(rows=_rows(["2026-08-04"]))
    assert FETCHER.get_nav_raw("270023", session=sess2, on_request=lambda: False) == []
    assert sess2.calls == [], "回调拒绝:不发请求"
