"""T11 第③组(v1.12.23):收益走势 / 收益日历 / 组合快照 / CSV 导出的读取入口改吃 `FundTable.views`。

此前各自 `sanitize_fund_list(store.load_funds(), ...)`,下游再逐处 `addressable_rows(...)` 复判;现在读取视图只在
加载边界 `validate_rows` 分类一次，经 `funds_schema.read_views` 发出与旧链同一条限频告警，下游函数在签名里标注
`FundViews`(源码扫描闸据此溯源)。这里钉住：视图与退役判据逐位相同、告警口径与限频不变、服务不再调用旧判据。
"""
import logging

import pytest

from core import config, fund_sanitizer, funds_schema
from tests.store_helpers import FakeStore
from web.services import (
    earnings_service,
    export_service,
    official_nav_history,
    portfolio_returns_service,
    snapshot_service,
)


def _row(code, name="基金", **extra):
    return {"code": code, "name": name, "shares": "100", "cost": "1.5000", "total_cost": "150.00",
            "created": "2026-01-05", **extra}


# 行级判据全部分支：ok / 缺 name 兜底 / 非规范但可用的 code / 四类隔离行。
def _raw():
    return [
        _row("005827"),
        {"code": "110011", "shares": "200", "cost": "1.0000", "total_cost": "200.00", "created": "2026-01-05"},
        _row(" 161725 "),
        "not-a-row",
        {"code": ["000001"], "name": "坏码"},
        {"code": "   ", "name": "空码"},
        {"name": "缺码"},
    ]


_SERVICES = (snapshot_service, export_service, portfolio_returns_service, earnings_service, official_nav_history)


@pytest.fixture(autouse=True)
def _fresh_warn_state():
    fund_sanitizer.reset_warn_state()
    yield
    fund_sanitizer.reset_warn_state()


@pytest.fixture
def no_row_predicates(monkeypatch):
    """服务不得再调用退役判据。源模块、web 薄壳，以及各服务模块里 `from ... import` 留下的本地绑定都打桩
    (旧实现正是经本地绑定调用的;新模块没有这些名字，raising=False 补上也不会被用到)。"""
    def boom(*_args, **_kwargs):
        raise AssertionError("读取链不应再逐行跑 sanitize_fund_list / addressable_rows")

    from web import fund_sanitizer as web_sanitizer
    for mod in (fund_sanitizer, web_sanitizer, *_SERVICES):
        monkeypatch.setattr(mod, "sanitize_fund_list", boom, raising=False)
        monkeypatch.setattr(mod, "addressable_rows", boom, raising=False)


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records if r.name == "core.fund_sanitizer"]


class TestReadViews:
    def test_clean_table_returns_views_without_warning(self, caplog):
        rows = [_row("005827"), _row("110011")]
        with caplog.at_level(logging.WARNING):
            out = funds_schema.read_views(funds_schema.validate_rows(rows), consumer="t", scope="u")
        assert out == rows and out[0] is rows[0]
        assert _warnings(caplog) == []

    def test_dirty_table_matches_sanitize_and_shares_its_rate_limit(self, caplog):
        rows = _raw()
        with caplog.at_level(logging.WARNING):
            out = funds_schema.read_views(funds_schema.validate_rows(rows), consumer="export_funds",
                                          scope="scope-alice-7f3")
            # 同 (scope, consumer, 分布) 走同一张限频表：旧入口紧接着再读一次不应再打第二条
            fund_sanitizer.sanitize_fund_list(rows, consumer="export_funds", scope="scope-alice-7f3")
        assert out == fund_sanitizer.project_fund_list(rows)
        assert out[0] is rows[0] and out[1] is not rows[1] and out[1]["name"] == "110011"
        msgs = _warnings(caplog)
        assert len(msgs) == 1
        assert "跳过 4 / 兜底 1" in msgs[0] and "consumer=export_funds" in msgs[0]
        assert "scope-alice-7f3" not in msgs[0]          # scope 只进限频 key、不进日志

    @pytest.mark.parametrize("status", [config.FUNDS_STATUS_DECODE_ERROR, config.FUNDS_STATUS_LIST_INVALID])
    def test_broken_document_returns_empty_without_warning(self, caplog, status):
        with caplog.at_level(logging.WARNING):
            assert funds_schema.read_views(funds_schema.validate_rows([], status=status), consumer="t") == []
        assert _warnings(caplog) == []


class TestServicesReadFundTableViews:
    @pytest.mark.parametrize("read", [
        lambda store: snapshot_service._load_funds_for(store),
        lambda store: export_service._funds_view(store, "export_funds"),
        lambda store: portfolio_returns_service._funds_view(store),
    ], ids=["snapshot", "export", "portfolio_returns"])
    def test_view_matches_retired_sanitize(self, read, no_row_predicates):
        rows = _raw()
        expected = fund_sanitizer.project_fund_list(rows)
        out = read(FakeStore(funds=rows))
        assert out == expected
        assert out[0] is rows[0]                      # ok 行仍是原对象(就地语义不变)

    def test_earnings_funds_matches_retired_chain_only_for_complete_input(self, no_row_predicates):
        # 收益日历会永久记账：保留缺名兜底，但不能把隔离后的子集当成完整输入。
        with pytest.raises(earnings_service._IncompleteHistory):
            earnings_service.earnings_funds(FakeStore(funds=_raw()))
        rows = _raw()[:3]
        expected = official_nav_history._relevant_funds(fund_sanitizer.project_fund_list(rows))
        assert expected, "相关基金为空 = 用例空跑"
        assert earnings_service.earnings_funds(FakeStore(funds=rows)) == expected

    def test_dirty_rows_warn_with_service_consumer(self, caplog):
        with caplog.at_level(logging.WARNING):
            export_service._funds_view(FakeStore(funds=_raw()), "export_transactions")
        msgs = _warnings(caplog)
        assert len(msgs) == 1 and "consumer=export_transactions" in msgs[0]

    def test_downstream_helpers_take_views_directly(self, no_row_predicates):
        views = fund_sanitizer.project_fund_list(_raw())
        scope_by_code = {fund["code"]: "a_share" for fund in views}
        assert portfolio_returns_service._scope_codes(views, scope_by_code, "all") == {"005827", "110011", " 161725 "}
        assert portfolio_returns_service._transaction_fingerprint(views, scope_by_code)
        assert earnings_service.ledger_fingerprint(views).startswith("sha256:")


def test_services_no_longer_import_retired_predicates():
    for module in _SERVICES:
        for name in ("sanitize_fund_list", "addressable_rows"):
            assert not hasattr(module, name), f"{module.__name__} 仍导入退役判据 {name}"
