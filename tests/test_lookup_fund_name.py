"""v1.13.6 `web.fund_ops.lookup_fund_name`:fundgz 下线后改走 fundsuggest(`FETCHER.search_funds`)。

锁住的不变量:
- 只认 `code` 精确相等的那条,返回其 name;
- 无精确匹配(含场内 ETF 被 search_funds 过滤)、上游异常、名称含非法字符、代码不是 6 位数字 → "";
- 全部不触网:假 session 打在 `FETCHER.session.get` 上。
"""
import json

import pytest
import requests

from core.data import FETCHER
from web.fund_ops import lookup_fund_name


class _FakeResp:
    def __init__(self, payload):
        self._payload = payload
        self.content = json.dumps(payload).encode("utf-8")

    def json(self):
        return self._payload


def _item(code, name, *, minsg="10"):
    return {"CODE": code, "NAME": name, "CATEGORYDESC": "基金",
            "FundBaseInfo": {"FTYPE": "指数型-股票", "MINSG": minsg}}


def _serve(monkeypatch, datas=None, exc=None):
    seen = []

    def fake_get(url, *, params=None, **_kw):
        seen.append((url, dict(params or {})))
        if exc is not None:
            raise exc
        return _FakeResp({"Datas": datas or []})

    monkeypatch.setattr(FETCHER.session, "get", fake_get)
    return seen


def test_returns_name_of_exact_code_match(monkeypatch):
    seen = _serve(monkeypatch, [_item("270043", "相邻基金A"), _item("270042", "广发纳斯达克100ETF联接A")])
    assert lookup_fund_name(" 270042 ") == "广发纳斯达克100ETF联接A"
    assert len(seen) == 1
    url, params = seen[0]
    assert url.startswith("https://fundsuggest.eastmoney.com/")
    assert params["key"] == "270042"


@pytest.mark.parametrize("code, datas, exc", [
    ("270042", [_item("270043", "相邻基金A")], None),                 # 只有相近代码
    ("510300", [_item("510300", "沪深300ETF", minsg="")], None),       # 场内 ETF:search_funds 过滤
    ("270042", None, requests.ConnectionError("down")),               # 上游异常
    ("270042", [_item("270042", "<script>坏名</script>")], None),     # 名称含非法字符
])
def test_no_exact_match_or_failure_returns_empty(monkeypatch, code, datas, exc):
    _serve(monkeypatch, datas, exc)
    assert lookup_fund_name(code) == ""


def test_search_raising_returns_empty(monkeypatch):
    def boom(*_a, **_kw):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(FETCHER, "search_funds", boom)
    assert lookup_fund_name("270042") == ""


@pytest.mark.parametrize("code", ["", None, "27004", "2700421", "../x", "abcdef"])
def test_invalid_code_never_queries_upstream(monkeypatch, code):
    seen = _serve(monkeypatch, [_item("270042", "不应被查到")])
    assert lookup_fund_name(code) == ""
    assert seen == []
