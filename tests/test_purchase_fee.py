
from contextlib import ExitStack
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from core import purchase_fee
from core.data import DataFetcher
from tests.store_helpers import FakeStore
from web.auth import current_user_store, verify_session
from web.main import app
from web.schemas import BuyPayload
from web.services import fund_service


# ── 解析与换算 ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize(("text", "expected"), [
    ("1.20%", "0.012"), ("0.60%", "0.006"), ("1.60%", "0.016"), (" 1.5 % ", "0.015"),
    ("0.00%", "0"), ("1.25%", "0.0125"),
])
def test_parse_percent_rate(text, expected):
    assert purchase_fee.parse_percent_rate(text) == Decimal(expected)


@pytest.mark.parametrize("text", [None, "", "--", "1.20", "abc%", "NaN%", "Infinity%", "-1%", "6%", 1.2])
def test_parse_percent_rate_rejects_unusable(text):
    assert purchase_fee.parse_percent_rate(text) is None


@pytest.mark.parametrize(("source", "expected"), [
    ("0.012", "0.0012"), ("0.006", "0.0006"), ("0.016", "0.0016"), ("0.0125", "0.00125"), ("0", "0"),
])
def test_cmb_fee_rate_is_one_tenth_in_plain_form(source, expected):
    rate = purchase_fee.cmb_fee_rate(Decimal(source))
    assert rate == Decimal(expected)
    assert format(rate, "f") == expected        # 落盘 / 回显不出现科学计数法与尾随零


def test_default_buy_fee_uses_source_rate():
    fetcher = SimpleNamespace(fetch_purchase_source_rate=lambda code: Decimal("0.012"))
    info = purchase_fee.default_buy_fee("007466", fetcher=fetcher)
    assert info == {"fee_rate": Decimal("0.0012"), "source_rate": Decimal("0.012"),
                    "discount": Decimal("0.1"), "basis": "cmb_discount"}


@pytest.mark.parametrize("fetch", [lambda code: None, lambda code: (_ for _ in ()).throw(RuntimeError("boom"))])
def test_default_buy_fee_falls_back(fetch):
    info = purchase_fee.default_buy_fee("007466", fetcher=SimpleNamespace(fetch_purchase_source_rate=fetch))
    assert info["fee_rate"] == Decimal("0.0008")
    assert info["source_rate"] is None
    assert info["basis"] == "fallback"


# ── 取原费率：缓存与失败边界 ─────────────────────────────────────────────────

class _Resp:
    def __init__(self, body=None, status=200, content=None):
        self._body = body
        self.status_code = status
        self.content = content if content is not None else b"x" * 100

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class _Session:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _ok(code="007466", rate="1.20%"):
    return _Resp({"Datas": {"FCODE": code, "SOURCERATE": rate, "RATE": "0.12%"}, "ErrCode": 0})


def test_fetch_source_rate_parses_and_caches_24h(monkeypatch):
    clock = {"now": 1_000_000.0}
    monkeypatch.setattr("core.data.time.time", lambda: clock["now"])
    fetcher = DataFetcher()
    session = _Session(_ok(), _ok(rate="1.50%"))
    assert fetcher.fetch_purchase_source_rate("007466", session=session) == Decimal("0.012")
    url, kwargs = session.calls[0]
    assert "FundBaseTypeInformation" in url and kwargs["params"]["FCODE"] == "007466"
    clock["now"] += DataFetcher.PURCHASE_RATE_TTL_SECONDS - 1
    assert fetcher.fetch_purchase_source_rate("007466", session=session) == Decimal("0.012")
    assert len(session.calls) == 1
    clock["now"] += 2
    assert fetcher.fetch_purchase_source_rate("007466", session=session) == Decimal("0.015")
    assert len(session.calls) == 2


@pytest.mark.parametrize("response", [
    _ok(code="000001"),                                   # 代码对不上
    _Resp({"Datas": {"FCODE": "007466"}}),                 # 缺 SOURCERATE
    _Resp({"Datas": {"FCODE": "007466", "SOURCERATE": "--"}}),
    _Resp({"Datas": None, "ErrCode": 1}),
    _Resp(["not", "a", "dict"]),
    _Resp(ValueError("bad json")),
    _Resp({"Datas": {"FCODE": "007466", "SOURCERATE": "1.20%"}}, status=502),
    _Resp({"Datas": {"FCODE": "007466", "SOURCERATE": "1.20%"}}, content=b"x" * (64 * 1024 + 1)),
    ConnectionError("down"),
])
def test_fetch_source_rate_failures_return_none_and_cache_briefly(monkeypatch, response):
    clock = {"now": 2_000_000.0}
    monkeypatch.setattr("core.data.time.time", lambda: clock["now"])
    fetcher = DataFetcher()
    session = _Session(response, _ok())
    assert fetcher.fetch_purchase_source_rate("007466", session=session) is None
    assert fetcher.fetch_purchase_source_rate("007466", session=session) is None   # 失败短缓存内不出网
    assert len(session.calls) == 1
    clock["now"] += DataFetcher.PURCHASE_RATE_MISS_TTL_SECONDS
    assert fetcher.fetch_purchase_source_rate("007466", session=session) == Decimal("0.012")


@pytest.mark.parametrize("code", ["abc", "0074661", "00746", "", None, 7466])
def test_fetch_source_rate_rejects_bad_codes_without_request(code):
    session = _Session()
    assert DataFetcher().fetch_purchase_source_rate(code, session=session) is None
    assert session.calls == []


# ── 买入服务：只在没填费率时取默认值 ─────────────────────────────────────────

def _fund(code="007466"):
    return {"code": code, "name": "红利低波联接A", "shares": Decimal("100"), "cost": Decimal("1.6"),
            "total_cost": Decimal("160"), "history": []}


@pytest.fixture
def store():
    return FakeStore(funds=[_fund()])


def _service_patches(store):
    stack = ExitStack()
    stack.enter_context(patch("web.services.fund_service.invalidate_read_cache"))
    stack.enter_context(patch("web.services.fund_service.invalidate_today_snapshot"))
    stack.enter_context(patch("web.services.fund_service.invalidate_intraday_pnl_snapshot"))
    stack.enter_context(patch("web.services.fund_service.normalize_fund",
                              side_effect=lambda item, *a, **k: {"code": item["code"]}))
    return stack


def _fee_calls(monkeypatch, rate=Decimal("0.012")):
    calls = []
    real = purchase_fee.default_buy_fee

    def default(code, *, fetcher=None):
        calls.append(code)
        return real(code, fetcher=SimpleNamespace(fetch_purchase_source_rate=lambda c: rate))

    monkeypatch.setattr(purchase_fee, "default_buy_fee", default)
    return calls


def test_pending_buy_without_fee_uses_cmb_default(store, monkeypatch):
    calls = _fee_calls(monkeypatch)
    with _service_patches(store):
        resp = fund_service.buy_fund_entry(
            "007466", BuyPayload(amount=Decimal("3000"), date="2026-10-13"), store=store)
    assert calls == ["007466"]
    assert store.funds[0]["pending_buys"][0]["fee_rate"] == Decimal("0.0012")
    assert resp["fee_rate"] == "0.0012" and resp["fee_basis"] == "cmb_discount"


def test_immediate_buy_without_fee_uses_default_for_cost(store, monkeypatch):
    _fee_calls(monkeypatch, rate=Decimal("0.006"))
    with _service_patches(store):
        resp = fund_service.buy_fund_entry(
            "007466", BuyPayload(shares=Decimal("100"), nav=Decimal("2.0"), date="2026-10-13"), store=store)
    item = store.funds[0]
    assert item["history"][-1]["fee_rate"] == Decimal("0.0006")
    assert item["total_cost"] == Decimal("160") + Decimal("100") * Decimal("2.0") * Decimal("1.0006")
    assert resp["fee_basis"] == "cmb_discount"


def test_explicit_fee_is_kept_and_no_lookup(store, monkeypatch):
    calls = _fee_calls(monkeypatch)
    with _service_patches(store):
        resp = fund_service.buy_fund_entry(
            "007466", BuyPayload(amount=Decimal("1000"), date="2026-10-13", fee_rate=Decimal("0.0015")),
            store=store)
    assert calls == []
    assert store.funds[0]["pending_buys"][0]["fee_rate"] == Decimal("0.0015")
    assert resp["fee_rate"] == "0.0015" and resp["fee_basis"] == "explicit"


def test_explicit_zero_fee_is_not_replaced(store, monkeypatch):
    calls = _fee_calls(monkeypatch)
    with _service_patches(store):
        fund_service.buy_fund_entry(
            "007466", BuyPayload(amount=Decimal("1000"), date="2026-10-13", fee_rate=Decimal("0")), store=store)
    assert calls == []
    assert store.funds[0]["pending_buys"][0]["fee_rate"] == Decimal("0")


def test_unknown_fund_404_without_fee_lookup(store, monkeypatch):
    calls = _fee_calls(monkeypatch)
    with _service_patches(store), pytest.raises(HTTPException) as exc:
        fund_service.buy_fund_entry("110011", BuyPayload(amount=Decimal("1000")), store=store)
    assert exc.value.status_code == 404
    assert calls == []


@pytest.fixture
def fee_cache(monkeypatch):
    """替身 FETCHER:peek 只看这里的「缓存」,fetch 记录是否出网(Review R1 P3 来源核对只查缓存)。"""
    state = {"cache": {}, "fetched": []}

    def fetch(code):
        state["fetched"].append(code)
        return Decimal("0.012")

    def peek(code):
        return (code in state["cache"]), state["cache"].get(code)

    monkeypatch.setattr("core.data.FETCHER", SimpleNamespace(
        fetch_purchase_source_rate=fetch, peek_purchase_source_rate=peek))
    return state


@pytest.mark.parametrize(("cached", "sent", "basis"), [
    ({"007466": Decimal("0.012")}, Decimal("0.0012"), "cmb_discount"),     # 弹窗预填未改
    ({"007466": Decimal("0.012")}, Decimal("0.00120"), "cmb_discount"),    # 数值相等即可
    ({"007466": None}, Decimal("0.0008"), "fallback"),                     # 预填的是回落默认值
    ({"007466": Decimal("0.012")}, Decimal("0.0015"), "explicit"),         # 用户改过
    ({}, Decimal("0.0012"), "explicit"),                                   # 缓存里没有：不出网、按显式
])
def test_explicit_fee_basis_marks_prefilled_default(store, fee_cache, cached, sent, basis):
    fee_cache["cache"].update(cached)
    with _service_patches(store):
        resp = fund_service.buy_fund_entry(
            "007466", BuyPayload(amount=Decimal("3000"), date="2026-10-13", fee_rate=sent), store=store)
    assert resp["fee_basis"] == basis
    assert store.funds[0]["pending_buys"][0]["fee_rate"] == sent      # 采用的费率不变
    assert fee_cache["fetched"] == []


def _clock(monkeypatch, start, step):
    """now_bjt 每被取一次前进 step;fee 查询期间再额外前进(模拟网络耗时)。"""
    from datetime import datetime, timedelta
    state = {"now": datetime.fromisoformat(start)}

    def now():
        return state["now"]

    monkeypatch.setattr("web.services.fund_service.now_bjt", now)
    monkeypatch.setattr("web.fund_ops.now_bjt", now)
    return state, timedelta(seconds=step)


def test_pending_buy_cutoff_locked_before_fee_lookup(store, monkeypatch):
    """Review R1 P2:14:59:59 提交、取费率耗时 6 s 跨过 15:00,成交日与时段仍按提交时刻。"""
    state, slow = _clock(monkeypatch, "2026-10-14T14:59:59+08:00", 6)
    real = purchase_fee.default_buy_fee

    def slow_fee(code, *, fetcher=None):
        state["now"] += slow
        return real(code, fetcher=SimpleNamespace(fetch_purchase_source_rate=lambda c: Decimal("0.012")))

    monkeypatch.setattr(purchase_fee, "default_buy_fee", slow_fee)
    with _service_patches(store):
        fund_service.buy_fund_entry("007466", BuyPayload(amount=Decimal("3000")), store=store)
    pending = store.funds[0]["pending_buys"][0]
    assert pending["buy_date"] == "2026-10-14"
    assert pending["cutoff_mode"] == "before15"
    assert pending["submitted_at"] == "2026-10-14T14:59:59+08:00"


def test_immediate_buy_default_date_locked_before_fee_lookup(store, monkeypatch):
    state, slow = _clock(monkeypatch, "2026-10-14T23:59:58+08:00", 5)
    real = purchase_fee.default_buy_fee

    def slow_fee(code, *, fetcher=None):
        state["now"] += slow
        return real(code, fetcher=SimpleNamespace(fetch_purchase_source_rate=lambda c: Decimal("0.012")))

    monkeypatch.setattr(purchase_fee, "default_buy_fee", slow_fee)
    with _service_patches(store):
        fund_service.buy_fund_entry("007466", BuyPayload(shares=Decimal("10"), nav=Decimal("1.6")), store=store)
    assert store.funds[0]["history"][-1]["date"] == "2026-10-14"


def test_create_fund_default_created_locked_before_name_lookup(monkeypatch):
    """Review R1 P2 同类：加基金先出网查名称，缺省建仓日按请求进入时的日期。"""
    from datetime import date
    from web.schemas import FundCreatePayload
    days = iter([date(2026, 10, 14), date(2026, 10, 15)])
    monkeypatch.setattr("core.timeutil.today_bjt", lambda: next(days))
    monkeypatch.setattr("web.services.fund_service.lookup_fund_name", lambda code: "新基金")
    store = FakeStore(funds=[])
    with _service_patches(store), patch("web.services.fund_service.GLOBAL_FETCH_POOL"):
        fund_service.create_fund_entry(FundCreatePayload(code="519736", shares=0, cost=0), store=store)
    assert store.funds[-1]["created"] == "2026-10-14"


def test_peek_never_requests(monkeypatch):
    clock = {"now": 3_000_000.0}
    monkeypatch.setattr("core.data.time.time", lambda: clock["now"])
    fetcher = DataFetcher()
    assert fetcher.peek_purchase_source_rate("007466") == (False, None)
    session = _Session(_ok())
    fetcher.fetch_purchase_source_rate("007466", session=session)
    assert fetcher.peek_purchase_source_rate("007466") == (True, Decimal("0.012"))
    clock["now"] += DataFetcher.PURCHASE_RATE_TTL_SECONDS
    assert fetcher.peek_purchase_source_rate("007466") == (False, None)
    assert fetcher.peek_purchase_source_rate("abc") == (False, None)
    assert len(session.calls) == 1


@pytest.mark.parametrize(("info", "text"), [
    ({"fee_rate": Decimal("0.0012"), "source_rate": Decimal("0.012"), "discount": Decimal("0.1"),
      "basis": "cmb_discount"}, "0.12%(招行一折：原费率 1.2% × 0.1)"),
    ({"fee_rate": Decimal("0.0006"), "source_rate": Decimal("0.006"), "discount": Decimal("0.1"),
      "basis": "cmb_discount"}, "0.06%(招行一折：原费率 0.6% × 0.1)"),
    ({"fee_rate": Decimal("0.0008"), "source_rate": None, "discount": Decimal("0.1"),
      "basis": "fallback"}, "0.08%(原费率未取到，按默认)"),
])
def test_describe(info, text):
    assert purchase_fee.describe(info) == text


def test_lookup_failure_falls_back_to_global_default(store, monkeypatch):
    _fee_calls(monkeypatch, rate=None)              # 原费率取不到
    with _service_patches(store):
        resp = fund_service.buy_fund_entry(
            "007466", BuyPayload(amount=Decimal("1000"), date="2026-10-13"), store=store)
    assert store.funds[0]["pending_buys"][0]["fee_rate"] == Decimal("0.0008")
    assert resp["fee_basis"] == "fallback"


# ── 弹窗接口 ─────────────────────────────────────────────────────────────────

@pytest.fixture
def client(store):
    app.dependency_overrides[verify_session] = lambda: "tester"
    app.dependency_overrides[current_user_store] = lambda: store
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(verify_session, None)
        app.dependency_overrides.pop(current_user_store, None)


def test_buy_fee_endpoint_returns_cmb_default(client, monkeypatch):
    _fee_calls(monkeypatch)
    resp = client.get("/api/funds/007466/buy-fee")
    assert resp.status_code == 200
    assert resp.json() == {"code": "007466", "fee_rate": "0.0012", "source_rate": "0.012",
                           "discount": "0.1", "basis": "cmb_discount"}


def test_buy_fee_endpoint_fallback_shape(client, monkeypatch):
    _fee_calls(monkeypatch, rate=None)
    body = client.get("/api/funds/007466/buy-fee").json()
    assert body == {"code": "007466", "fee_rate": "0.0008", "source_rate": None,
                    "discount": "0.1", "basis": "fallback"}


def test_buy_fee_endpoint_only_for_listed_funds(client, monkeypatch):
    calls = _fee_calls(monkeypatch)
    assert client.get("/api/funds/110011/buy-fee").status_code == 404
    assert client.get("/api/funds/abc/buy-fee").status_code == 400
    assert calls == []


def test_buy_fee_endpoint_requires_login(store):
    app.dependency_overrides.pop(verify_session, None)
    assert TestClient(app).get("/api/funds/007466/buy-fee").status_code == 401
