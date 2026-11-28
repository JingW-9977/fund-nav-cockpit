"""web.services.fund_service.get_fund_history_payload 回归（v1.6.63 问题4）。

锁住的不变量:
- pending_sells / legacy pending_sell / failed_pending 都注入历史抽屉(已扣份额、
  history 未落账的卖出不漏展示),口径复用 snapshot_service._iter_pending_sells。
- pending 队列里的非 dict 脏条目 / pending_sells 整体非 list → 跳过、不 500。
- 注入条目标 pending=True、nav/pnl=None,最终按 date desc 排序。

直接单测 service 函数 + patch load_funds(不经 TestClient,避开 sync-def 吞错卡死)。
"""
from decimal import Decimal
from unittest.mock import patch

from web.services.fund_service import get_fund_history_payload
import pytest
from tests.store_helpers import FakeStore

# ── v1.10.18 T57:业务链 store 必传。本模块用内存 FakeStore,每个测试刷新一份;
#    原先 monkeypatch / patch 模块级 `load_funds` 的写法改成打在 STORE 上。
STORE = FakeStore()


@pytest.fixture(autouse=True)
def _fresh_store():
    global STORE
    STORE = FakeStore()


D = Decimal


def _funds(history=None, **extra):
    item = {"code": "100001", "name": "测试基金", "shares": D("100"), "history": history or []}
    item.update(extra)
    return [item]


def _run(fund_list):
    with patch.object(STORE, "load_funds_with_status", return_value=(fund_list, "ok")):
        return get_fund_history_payload("100001", store=STORE)


class TestGetFundHistoryPayload:
    def test_pending_sells_rendered_as_sell(self):
        p = _run(_funds(
            history=[{"type": "buy", "date": "2024-01-01", "shares": D("100"), "nav": D("1.0")}],
            pending_sells=[{"sell_shares": D("50"), "sell_date": "2024-06-01"}],
        ))
        pend = [r for r in p["history"] if r.get("pending")]
        assert len(pend) == 1
        assert pend[0]["type"] == "sell"
        assert pend[0]["date"] == "2024-06-01"
        assert pend[0]["shares"] == D("50")
        assert pend[0]["nav"] is None and pend[0]["pnl"] is None
        assert pend[0]["order_date"] == "2024-06-01"  # 老条目无 submitted_at，兼容回退
        assert pend[0]["order_date_inferred"] is True
        assert pend[0]["expected_trade_date"] == "2024-06-01"
        assert pend[0]["stage"] == "waiting_nav"

    def test_non_dict_pending_entry_does_not_500(self):
        # v1.6.63 核心:坏数据(非 dict 条目)不再 AttributeError 打挂,跳过
        p = _run(_funds(
            history=[{"type": "buy", "date": "2024-01-01", "shares": D("100")}],
            pending_sells=["garbage", {"sell_shares": D("50"), "sell_date": "2024-06-01"}, None],
        ))
        pend = [r for r in p["history"] if r.get("pending")]
        assert len(pend) == 1  # 只有有效 dict 条目
        assert pend[0]["shares"] == D("50")

    def test_pending_sells_not_list_does_not_500(self):
        # pending_sells 非 list(损坏)→ 不抛,history 仍正常返回
        p = _run(_funds(
            history=[{"type": "buy", "date": "2024-01-01", "shares": D("100")}],
            pending_sells="not-a-list",
        ))
        assert len(p["history"]) == 1  # 只有 buy
        assert not any(r.get("pending") for r in p["history"])

    def test_legacy_pending_sell_shown(self):
        # legacy 单值 pending_sell(dict)不再漏展示
        p = _run(_funds(history=[], pending_sell={"sell_shares": D("30"), "sell_date": "2024-05-01"}))
        pend = [r for r in p["history"] if r.get("pending")]
        assert len(pend) == 1
        assert pend[0]["shares"] == D("30") and pend[0]["date"] == "2024-05-01"

    def test_legacy_non_dict_pending_sell_skipped(self):
        # legacy 是坏值(字符串)→ isinstance(dict) 挡掉,不 500、不展示
        p = _run(_funds(history=[{"type": "buy", "date": "2024-01-01", "shares": D("100")}],
                        pending_sell="garbage-legacy"))
        assert not any(r.get("pending") for r in p["history"])

    def test_failed_pending_shown(self):
        # failed_pending(结算重试超限归档、已扣份额、永不进 history)不再漏展示
        p = _run(_funds(history=[], failed_pending=[{"sell_shares": D("20"), "sell_date": "2024-04-01"}]))
        pend = [r for r in p["history"] if r.get("pending")]
        assert len(pend) == 1
        assert pend[0]["shares"] == D("20")
        assert pend[0]["stage"] == "failed"
        assert pend[0]["stage_label"] == "自动结算失败"

    def test_sorted_date_desc(self):
        p = _run(_funds(
            history=[
                {"type": "buy", "date": "2024-01-01", "shares": D("100")},
                {"type": "sell", "date": "2024-03-01", "shares": D("20"), "nav": D("1.2"), "pnl": D("4")},
            ],
            pending_sells=[{"sell_shares": D("50"), "sell_date": "2024-06-01"}],
        ))
        assert [r["date"] for r in p["history"]] == ["2024-06-01", "2024-03-01", "2024-01-01"]

    # v1.8.5 codex P2:待结算买入注入交易记录(否则录入后到结算前在 history 抽屉不可见)
    def test_pending_buys_rendered_as_buy(self):
        p = _run(_funds(
            history=[{"type": "buy", "date": "2024-01-01", "shares": D("100"), "nav": D("1.0")}],
            pending_buys=[{"buy_amount": D("1000.00"), "fee_rate": D("0"),
                           "buy_date": "2024-06-02", "src": "dca_prediction"}],
        ))
        pend = [r for r in p["history"] if r.get("pending")]
        assert len(pend) == 1
        assert pend[0]["type"] == "buy"
        assert pend[0]["date"] == "2024-06-02"
        # 份额/净值未知 → None;amount 透出供前端展示
        assert pend[0]["shares"] is None and pend[0]["nav"] is None
        assert pend[0]["amount"] == D("1000.00")
        assert pend[0]["origin"] == "dca_prediction"
        assert pend[0]["stage"] == "waiting_nav"

    def test_failed_pending_buys_shown(self):
        p = _run(_funds(history=[], failed_pending_buys=[{"buy_amount": D("500.00"), "fee_rate": D("0"), "buy_date": "2024-04-02"}]))
        pend = [r for r in p["history"] if r.get("pending") and r["type"] == "buy"]
        assert len(pend) == 1
        assert pend[0]["amount"] == D("500.00")
        assert pend[0]["stage"] == "failed"

    def test_submitted_at_and_retry_stage(self):
        p = _run(_funds(history=[], pending_sells=[{
            "sell_shares": D("20"), "old_cost": D("1.5"),
            "sell_date": "2024-06-02", "submitted_at": "2024-06-01T15:01:02+08:00",
            "retry_count": 1,
        }]))
        row = next(r for r in p["history"] if r.get("pending"))
        assert row["order_date"] == "2024-06-01"
        assert row["order_date_inferred"] is False
        assert row["expected_trade_date"] == "2024-06-02"
        assert row["reference_amount"] == D("30.00")
        assert row["stage"] == "retrying"
        assert row["next_action"] == "系统将在下次刷新时自动重试"

    def test_pending_buys_non_dict_skipped(self):
        p = _run(_funds(history=[], pending_buys=["garbage", None,
                        {"buy_amount": D("100.00"), "fee_rate": D("0"), "buy_date": "2024-04-02"}]))
        pend = [r for r in p["history"] if r.get("pending")]
        assert len(pend) == 1
        assert pend[0]["amount"] == D("100.00")

    def test_pending_buys_and_sells_coexist(self):
        p = _run(_funds(
            history=[],
            pending_sells=[{"sell_shares": D("50"), "sell_date": "2024-06-01"}],
            pending_buys=[{"buy_amount": D("1000.00"), "fee_rate": D("0"), "buy_date": "2024-06-03"}],
        ))
        types = sorted((r["type"], r.get("pending")) for r in p["history"])
        assert ("buy", True) in types
        assert ("sell", True) in types
