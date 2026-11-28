"""T11 第②组(v1.12.20):fund_ops 三条投影(funds / positions / pending 汇总)吃 `FundTable.views`。

持仓投影原先对传入的读取视图再跑一遍 `fund_sanitizer.addressable_codes` 取作用域 code;现改由
`funds_schema.view_codes` 直接收集视图里的 code,行级判据只在加载边界 `validate_rows` 判一次。
这里钉住:取码结果与退役判据逐位相同、三条投影都能直接吃 views、持仓链不再调用旧判据。
"""
from decimal import Decimal

import pytest

from core import config, fund_sanitizer, funds_schema, nav_confirm_log
from tests.store_helpers import FakeStore
from web import fund_ops


def _row(code, name="基金", **extra):
    return {"code": code, "name": name, "shares": "100", "cost": "1.5000", "total_cost": "150.00",
            "created": "2026-01-05", **extra}


# 覆盖行级判据的全部分支:ok / 缺 name 兜底 / 非规范但可用的 code / 四类隔离行。
_RAW = [
    _row("005827"),
    {"code": "110011", "shares": "0", "cost": "0",
     "pending_buys": [{"buy_amount": "500.5", "fee_rate": "0.0", "buy_date": "2026-10-12"}]},
    _row(" 161725 "),
    "not-a-row",
    {"code": ["000001"], "name": "坏码"},
    {"code": "   ", "name": "空码"},
    {"name": "缺码"},
]
_CODES = {"005827", "110011", " 161725 "}


def _boom(*_args, **_kwargs):
    raise AssertionError("三条投影不应再逐行跑 addressable_codes")


def _forbid_row_predicate(monkeypatch):
    # 两处都打桩:源模块,以及 `from ... import` 留在 fund_ops 里的本地绑定(旧实现正是这样引用的)
    monkeypatch.setattr(fund_sanitizer, "addressable_codes", _boom)
    monkeypatch.setattr(fund_ops, "addressable_codes", _boom, raising=False)


def test_view_codes_matches_retired_predicate():
    table = funds_schema.validate_rows(_RAW)
    assert funds_schema.view_codes(table.views) == fund_sanitizer.addressable_codes(_RAW) == _CODES
    sanitized = fund_sanitizer.sanitize_fund_list(_RAW, consumer="test")
    assert funds_schema.view_codes(sanitized) == _CODES


def test_view_codes_empty_inputs():
    assert funds_schema.view_codes(None) == set()
    assert funds_schema.view_codes([]) == set()


@pytest.mark.parametrize("raw, exc", [(["not-a-row"], TypeError), ([{"name": "缺码"}], KeyError)])
def test_view_codes_rejects_unvalidated_rows(raw, exc):
    with pytest.raises(exc):
        funds_schema.view_codes(raw)


def test_fund_ops_no_longer_imports_row_predicate():
    assert not hasattr(fund_ops, "addressable_codes")


def test_positions_projection_scopes_come_from_views(monkeypatch):
    _forbid_row_predicate(monkeypatch)
    scopes, log_scopes = [], []
    real_scope, real_log = config.cache_read_scope, nav_confirm_log.load_log_view

    def spy_scope(codes):
        scopes.append(codes)
        return real_scope(codes)

    def spy_log(codes):
        log_scopes.append(codes)
        return real_log(codes)

    monkeypatch.setattr(config, "cache_read_scope", spy_scope)
    monkeypatch.setattr(nav_confirm_log, "load_log_view", spy_log)
    views = funds_schema.validate_rows(_RAW).views
    monitor = {"results": [], "fund_list": views, "summary": {}, "market_times": {}}
    payload = fund_ops.build_positions_payload(monitor, store=FakeStore(list(_RAW)))
    expected = tuple(sorted(_CODES))
    assert scopes == [expected]
    assert log_scopes == [expected]
    # pending 汇总同样只走视图:隔离行不计入,零份额行的申购在途照常汇总
    assert payload["pending_buy_count"] == 1
    assert payload["pending_buy_market"] == Decimal("500.5")


def test_funds_projection_accepts_views(monkeypatch):
    _forbid_row_predicate(monkeypatch)
    views = funds_schema.validate_rows(_RAW).views
    payload = fund_ops.build_funds_payload(views, store=FakeStore(list(_RAW)))
    names = {row["code"]: row["name"] for row in payload["funds"]}
    assert names == {"005827": "基金", "110011": "110011", " 161725 ": "基金"}
    assert all(fund_sanitizer.NAME_REPAIRED_FLAG not in row for row in payload["funds"])
