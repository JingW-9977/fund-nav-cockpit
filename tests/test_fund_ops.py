"""web.fund_ops 钱算式核心路径回归。

锁住的不变量:
- buy_fund:加权平均成本 = (旧份额 × 旧成本 + 新份额 × 净值×(1+费率)) / 新份额
- buy_fund:费率越界(< 0 或 > 1) raise 400
- resolve_sell_shares:shares / percent / all 三模式互斥,SHARES_EPSILON 容差判清仓
- sell_fund:带 nav 立即结算并 append history;不带 nav 进 pending_sells
- sell_fund:fee_rate 在 pending entry 中锁定(settlement 推迟也不跳档)
- _resolve_redeem_fee_rate:payload 显式 > 持仓天数兜底
- _calc_holding_pnl:weighted_navs 缺失或异常时回退成本法
"""
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from web.fund_ops import (
    _calc_holding_pnl,
    _collect_buy_dates,
    _compute_pending_buy_count,
    _compute_failed_pending,
    _compute_pending_buy_market,
    _compute_pending_count,
    _compute_pending_market,
    _enqueue_pending_buy,
    _resolve_redeem_fee_rate,
    _row_pending_fields,
    _validate_sell_date,
    buy_fund,
    normalize_fund,
    resolve_sell_shares,
    sell_fund,
)


D = Decimal

# 「字段整个不存在」哨兵 —— 与「字段存在但值是 None」是两种不同的缺失,est_rate 契约都要覆盖。
_MISSING = object()


def _fresh_item(shares="1000", cost="1.0", code="100001", name="测试基金", history=None, created="2024-01-01"):
    return {
        "code": code,
        "name": name,
        "shares": D(shares),
        "cost": D(cost),
        "total_cost": D(shares) * D(cost),
        "created": created,
        "history": history if history is not None else [],
    }


# ─── buy_fund ─────────────────────────────────────────────────────


class TestBuyFund:
    def test_first_buy_sets_cost(self):
        # 全新基金:旧 shares=0, 旧 cost=0;new_cost = nav*(1+fee_rate)
        item = _fresh_item(shares="0", cost="0")
        buy_fund(item, D("100"), D("2.0"), fee_rate=D("0"), buy_date="2024-02-01")
        assert item["shares"] == D("100.00")
        assert item["cost"] == D("2.0000")
        assert len(item["history"]) == 1
        h = item["history"][0]
        assert h["type"] == "buy"
        assert h["date"] == "2024-02-01"
        assert h["shares"] == D("100")
        assert h["nav"] == D("2.0")
        assert h["fee_rate"] == D("0")

    def test_weighted_average_cost(self):
        # 旧 1000 份 @ cost=2.0,加买 1000 份 @ nav=3.0,fee=0
        # new_cost = (1000*2 + 1000*3) / 2000 = 2.5
        item = _fresh_item(shares="1000", cost="2.0")
        buy_fund(item, D("1000"), D("3.0"), fee_rate=D("0"), buy_date="2024-02-01")
        assert item["shares"] == D("2000.00")
        assert item["cost"] == D("2.5000")

    def test_fee_rate_inflates_cost(self):
        # nav=2.0, fee=0.1 → cost_nav = 2.2; 全新基金 → cost = 2.2
        item = _fresh_item(shares="0", cost="0")
        buy_fund(item, D("100"), D("2.0"), fee_rate=D("0.1"), buy_date="2024-02-01")
        assert item["cost"] == D("2.2000")
        assert item["total_cost"] == D("220.00")

    def test_default_fee_rate_used_when_none(self):
        # fee_rate=None 走 DEFAULT_BUY_FEE_RATE = 0.0008
        item = _fresh_item(shares="0", cost="0")
        buy_fund(item, D("100"), D("1.0"), fee_rate=None, buy_date="2024-02-01")
        # cost = 1.0 * (1 + 0.0008) = 1.0008
        assert item["cost"] == D("1.0008")

    def test_zero_shares_rejected(self):
        item = _fresh_item()
        with pytest.raises(HTTPException) as exc:
            buy_fund(item, D("0"), D("1.0"), fee_rate=D("0"))
        assert exc.value.status_code == 400

    def test_negative_nav_rejected(self):
        item = _fresh_item()
        with pytest.raises(HTTPException) as exc:
            buy_fund(item, D("100"), D("-1.0"), fee_rate=D("0"))
        assert exc.value.status_code == 400

    def test_fee_rate_above_one_rejected(self):
        item = _fresh_item()
        with pytest.raises(HTTPException) as exc:
            buy_fund(item, D("100"), D("1.0"), fee_rate=D("1.5"))
        assert exc.value.status_code == 400

    def test_fee_rate_negative_rejected(self):
        item = _fresh_item()
        with pytest.raises(HTTPException) as exc:
            buy_fund(item, D("100"), D("1.0"), fee_rate=D("-0.01"))
        assert exc.value.status_code == 400

    def test_holding_rate_uses_unrounded_unit_cost_from_total_truth(self):
        item = _fresh_item(shares="3", cost="0.0033")
        item["total_cost"] = D("0.01")
        out = normalize_fund(item, cache={item["code"]: {"actual": {"nav": "1", "rate": "0"}}})
        pnl_amount = D(str(out["pnl_rate"])) * out["total_cost"] / D("100")
        assert pnl_amount.quantize(D("0.01")) == D("2.99")
        assert out["market_val"] - out["total_cost"] == D("2.99")


# ─── resolve_sell_shares ──────────────────────────────────────────


class TestResolveSellShares:
    def test_all_mode_returns_full_shares(self):
        item = _fresh_item(shares="500")
        payload = SimpleNamespace(all=True, percent=None, shares=None)
        sell, is_clear = resolve_sell_shares(item, payload)
        assert sell == D("500")
        assert is_clear is True

    def test_percent_50(self):
        item = _fresh_item(shares="1000")
        payload = SimpleNamespace(all=False, percent=D("50"), shares=None)
        sell, is_clear = resolve_sell_shares(item, payload)
        assert sell == D("500.00")
        assert is_clear is False

    def test_percent_100_marks_clear(self):
        item = _fresh_item(shares="1000")
        payload = SimpleNamespace(all=False, percent=D("100"), shares=None)
        sell, is_clear = resolve_sell_shares(item, payload)
        assert is_clear is True

    @pytest.mark.parametrize("nav", [None, D("3")])
    def test_percent_clear_books_all_legacy_precision(self, nav):
        item = _fresh_item(shares="100.004", cost="2.0")
        sell_fund(item, SimpleNamespace(all=False, percent=D("100"), shares=None, nav=nav,
                                        date="2024-02-01", redeem_fee_rate=D("0")))
        assert item["shares"] == 0
        amount = item["history"][-1]["shares"] if nav else item["pending_sells"][-1]["sell_shares"]
        assert amount == D("100.004")

    def test_percent_over_100_rejected(self):
        item = _fresh_item(shares="1000")
        payload = SimpleNamespace(all=False, percent=D("150"), shares=None)
        with pytest.raises(HTTPException) as exc:
            resolve_sell_shares(item, payload)
        assert exc.value.status_code == 400

    def test_shares_within_epsilon_marks_clear(self):
        # 卖 999.9995,持有 1000 → 差 < 0.001 → 视为清仓
        item = _fresh_item(shares="1000")
        payload = SimpleNamespace(all=False, percent=None, shares=D("999.9995"))
        sell, is_clear = resolve_sell_shares(item, payload)
        assert is_clear is True

    def test_shares_explicit_partial(self):
        item = _fresh_item(shares="1000")
        payload = SimpleNamespace(all=False, percent=None, shares=D("300"))
        sell, is_clear = resolve_sell_shares(item, payload)
        assert sell == D("300")
        assert is_clear is False

    def test_zero_holding_rejected(self):
        item = _fresh_item(shares="0")
        payload = SimpleNamespace(all=True, percent=None, shares=None)
        with pytest.raises(HTTPException) as exc:
            resolve_sell_shares(item, payload)
        assert exc.value.status_code == 400


# ─── sell_fund ────────────────────────────────────────────────────


class TestSellFundImmediate:
    """带 nav → 立即结算路径。"""

    def test_partial_sell_pnl(self):
        # 1000 份 @ cost=2.0;卖 500 @ nav=3.0,fee=0
        # sell_amount = 500 * 3 * 1 = 1500
        # pnl = 1500 - 500 * 2 = 500
        # remain = 500
        item = _fresh_item(shares="1000", cost="2.0")
        payload = SimpleNamespace(
            all=False, percent=None, shares=D("500"),
            nav=D("3.0"), date="2024-02-01", redeem_fee_rate=D("0"),
        )
        result = sell_fund(item, payload)
        assert result["pending"] is False
        assert result["pnl"] == D("500.00")
        assert item["shares"] == D("500.00")
        assert item["cost"] == D("2.0")  # cost 部分卖出不变
        assert item["total_cost"] == D("1000.00")
        assert len(item["history"]) == 1

    def test_partial_sell_allocates_persisted_total_cost_proportionally(self):
        item = _fresh_item(shares="3", cost="3.3333")
        item["total_cost"] = D("10.00")
        payload = SimpleNamespace(
            all=False, percent=None, shares=D("1"),
            nav=D("5"), date="2024-02-01", redeem_fee_rate=D("0"),
        )
        result = sell_fund(item, payload)
        assert result["pnl"] == D("1.67")
        assert item["shares"] == D("2.00")
        assert item["total_cost"] == D("6.66666667")
        assert item["cost"] == D("3.3333")

    def test_full_clear_resets_cost(self):
        item = _fresh_item(shares="1000", cost="2.0")
        payload = SimpleNamespace(
            all=True, percent=None, shares=None,
            nav=D("3.0"), date="2024-02-01", redeem_fee_rate=D("0"),
        )
        result = sell_fund(item, payload)
        assert item["shares"] == D("0")
        assert item["cost"] == D("0")  # 清仓重置 cost
        # pnl = 1000 * 3 - 1000 * 2 = 1000
        assert result["pnl"] == D("1000.00")

    def test_redeem_fee_eats_into_pnl(self):
        # fee 0.5% 时 sell_amount = 500*3*0.995 = 1492.5; pnl = 492.5
        item = _fresh_item(shares="1000", cost="2.0")
        payload = SimpleNamespace(
            all=False, percent=None, shares=D("500"),
            nav=D("3.0"), date="2024-02-01", redeem_fee_rate=D("0.005"),
        )
        result = sell_fund(item, payload)
        assert result["pnl"] == D("492.50")

    def test_oversell_rejected(self):
        item = _fresh_item(shares="100", cost="2.0")
        payload = SimpleNamespace(
            all=False, percent=None, shares=D("200"),
            nav=D("3.0"), date="2024-02-01", redeem_fee_rate=D("0"),
        )
        with pytest.raises(HTTPException) as exc:
            sell_fund(item, payload)
        assert exc.value.status_code == 400

    def test_immediate_sell_preserves_unsettled_pending(self):
        # v1.6.16 回归(deep-audit HIGH):即时卖出不得丢弃已排队的未结算 pending_sells。
        # 复现路径:先挂一笔 T+1 减仓(无 nav)→ shares 预扣 + pending_sells 入队;
        # 同基金再发一笔即时卖出(带 nav)→ 旧代码会 pop 掉整个 pending_sells,丢失其结算/PnL。
        item = _fresh_item(shares="1000", cost="2.0")
        pending_payload = SimpleNamespace(
            all=False, percent=None, shares=D("400"),
            nav=None, date="2024-02-01", redeem_fee_rate=D("0"),
        )
        sell_fund(item, pending_payload)
        assert item["shares"] == D("600.00")
        assert len(item["pending_sells"]) == 1

        immediate_payload = SimpleNamespace(
            all=False, percent=None, shares=D("200"),
            nav=D("3.0"), date="2024-02-01", redeem_fee_rate=D("0"),
        )
        result = sell_fund(item, immediate_payload)
        assert result["pending"] is False
        assert item["shares"] == D("400.00")  # 600 - 200,只动当前持有份额
        # 关键断言:那笔 400 份的 T+1 卖出仍在队列里,未被吞掉
        assert len(item["pending_sells"]) == 1
        assert item["pending_sells"][0]["sell_shares"] == D("400")

    def test_immediate_sell_clear_keeps_pending(self):
        # 即时卖光"当前持有"(cleared)时,队列里的 pending 卖出仍须保留、各自独立结算。
        # "持有=0 + pending_sells 非空"本就是 pending 全卖路径产生的合法状态。
        item = _fresh_item(shares="1000", cost="2.0")
        sell_fund(item, SimpleNamespace(all=False, percent=None, shares=D("400"),
                                        nav=None, date="2024-02-01", redeem_fee_rate=D("0")))
        # 卖光剩余持有 600 份(即时)
        sell_fund(item, SimpleNamespace(all=True, percent=None, shares=None,
                                        nav=D("3.0"), date="2024-02-02", redeem_fee_rate=D("0")))
        assert item["shares"] == D("0")
        assert item["cost"] == D("0")
        assert len(item["pending_sells"]) == 1  # 那笔 400 份 pending 不丢

    def test_immediate_sell_migrates_legacy_pending(self):
        # 即时路径也要把 legacy 单数 pending_sell 归并进 pending_sells(与 pending 路径口径一致),不丢数据。
        item = _fresh_item(shares="600", cost="2.0")
        item["pending_sell"] = {"sell_shares": D("400"), "old_shares": D("1000"), "old_cost": D("2.0"),
                                "sell_date": "2024-01-15", "is_clear": False, "fee_rate": D("0")}
        sell_fund(item, SimpleNamespace(all=False, percent=None, shares=D("200"),
                                        nav=D("3.0"), date="2024-02-01", redeem_fee_rate=D("0")))
        assert "pending_sell" not in item
        assert len(item["pending_sells"]) == 1
        assert item["pending_sells"][0]["sell_shares"] == D("400")


class TestSellFundPending:
    """不带 nav → pending_sells 路径(待结算)。"""

    def test_future_pending_date_must_match_server_calendar_target(self, monkeypatch):
        monkeypatch.setattr('web.fund_ops.today_bjt', lambda: date(2026, 8, 2))
        monkeypatch.setattr(
            'web.services.calendar_service.find_workday_payload',
            lambda _from, delta: {'date': '2026-08-03' if delta == 0 else '2026-08-04'},
        )
        item = _fresh_item(shares='1000', cost='2.0')
        payload = SimpleNamespace(
            all=False, percent=None, shares=D('300'), nav=None, date='2026-08-03',
            cutoff_mode='before15', redeem_fee_rate=D('0'),
        )
        result = sell_fund(item, payload)
        assert result['pending'] is True
        assert item['pending_sells'][0]['sell_date'] == '2026-08-03'
        assert item['pending_sells'][0]['cutoff_mode'] == 'before15'

        invalid = _fresh_item(shares='1000', cost='2.0')
        invalid_payload = SimpleNamespace(
            all=False, percent=None, shares=D('300'), nav=None, date='2026-08-05',
            cutoff_mode='before15', redeem_fee_rate=D('0'),
        )
        with pytest.raises(HTTPException, match='按交易日历计算'):
            sell_fund(invalid, invalid_payload)
        assert invalid['shares'] == D('1000')

    @pytest.mark.parametrize("today,sell_day,mutual,accepted", [
        (date(2026, 12, 22), "2026-12-23", False, True),     # 普通工作日 → 下一交易日
        (date(2026, 12, 22), "2026-12-24", False, False),    # 再远一天仍拒绝
        (date(2026, 12, 25), "2026-12-28", False, True),     # 周五 → 下周一
        (date(2026, 12, 25), "2026-12-26", False, False),    # 周六不开市
        (date(2026, 12, 27), "2026-12-28", False, True),     # 周日当天首个交易日
        (date(2026, 12, 27), "2026-12-29", False, False),
        (date(2026, 12, 31), "2027-01-01", False, False),    # 元旦休市
        (date(2026, 12, 31), "2027-01-04", False, True),
        (date(2026, 12, 24), "2026-12-25", False, True),     # 香港圣诞休市不影响普通基金
        (date(2026, 12, 24), "2026-12-25", True, False),     # 互认按内地与香港共同交易日
        (date(2026, 12, 24), "2026-12-28", True, True),
        (date(2026, 12, 24), "2026-12-29", True, False),
    ])
    def test_manual_date_without_cutoff_mode_uses_real_calendar(self, today, sell_day, mutual, accepted):
        # 手改日期后前端不再附带时段:后端按真实日历只放行今天 / 下一交易日，即时成交仍不接受未来日期。
        for nav, ok in ((None, accepted), (D("1.5"), False)):
            payload = SimpleNamespace(nav=nav, cutoff_mode=None)
            if ok:
                _validate_sell_date(payload, sell_day, today=today, mutual=mutual)
            else:
                with pytest.raises(HTTPException) as caught:
                    _validate_sell_date(payload, sell_day, today=today, mutual=mutual)
                assert caught.value.status_code == 400

    def test_future_immediate_date_rejected_before_mutating_holding(self, monkeypatch):
        monkeypatch.setattr('web.fund_ops.today_bjt', lambda: date(2026, 8, 2))
        item = _fresh_item(shares='1000', cost='2.0')
        payload = SimpleNamespace(
            all=False, percent=None, shares=D('300'), nav=D('3.0'), date='2026-08-03',
            cutoff_mode='before15', redeem_fee_rate=D('0'),
        )
        with pytest.raises(HTTPException, match='即时卖出日期不能晚于今天'):
            sell_fund(item, payload)
        assert item['shares'] == D('1000')

    def test_pending_creates_entry(self):
        item = _fresh_item(shares="1000", cost="2.0")
        payload = SimpleNamespace(
            all=False, percent=None, shares=D("300"),
            nav=None, date="2024-02-01", redeem_fee_rate=D("0.005"),
        )
        result = sell_fund(item, payload)
        assert result["pending"] is True
        assert result["pnl"] is None
        # shares 立刻扣减
        assert item["shares"] == D("700.00")
        assert "pending_sells" in item
        assert len(item["pending_sells"]) == 1
        ps = item["pending_sells"][0]
        # fee_rate 已锁定,settlement 推迟不会跳档
        assert ps["fee_rate"] == D("0.005")
        assert ps["sell_shares"] == D("300")
        assert ps["allocated_cost"] == D("600.00")
        assert item["total_cost"] == D("1400.00")
        assert ps["sell_date"] == "2024-02-01"
        assert ps["submitted_at"]
        assert ps["is_clear"] is False

    def test_pending_clear_marks_is_clear(self):
        # v1.6.51:全清 (all=True) + nav=None 现在**入 pending_sells**(is_clear=True),
        # 与部分卖出同路径,等净值公布后由 monitor 自动结算。原 v1.6.35 三层守门已拆;
        # 根因(结算抹 cost 误伤后续加仓)已在 _settle_pending_sells 治本(仅 shares≈0 才抹)。
        item = _fresh_item(shares="1000", cost="2.0")

        # 1) all=True + nav=None → 入 pending，份额与账面总成本立即清零；卖出分摊成本固化在队列。
        result = sell_fund(item, SimpleNamespace(
            all=True, percent=None, shares=None,
            nav=None, date="2024-02-01", redeem_fee_rate=D("0"),
        ))
        assert result["pending"] is True
        assert result["pnl"] is None
        assert item["shares"] == D("0")
        assert item["cost"] == D("0")
        assert item["total_cost"] == D("0.00")
        assert item["pending_sells"][0]["allocated_cost"] == D("2000.00")
        ps = item["pending_sells"][0]
        assert ps["is_clear"] is True
        assert ps["sell_shares"] == D("1000")

        # 2) all=True + nav=合法 → 走即时分支,cost 立即清(因 cleared_now=True)
        item2 = _fresh_item(shares="1000", cost="2.0")
        sell_fund(item2, SimpleNamespace(
            all=True, percent=None, shares=None,
            nav=D("3.0"), date="2024-02-01", redeem_fee_rate=D("0"),
        ))
        assert item2["shares"] == D("0")
        assert item2["cost"] == D("0")
        # 即时清仓不进 pending_sells (走 cleared 分支后直接 append_history)
        assert "pending_sells" not in item2

    def test_pending_shares_equals_curshares_without_nav(self):
        # 等价 cleared_now 路径:手填 shares 恰好等于持仓 + nav=None → 入 pending(is_clear=True)
        item = _fresh_item(shares="500", cost="2.0")
        result = sell_fund(item, SimpleNamespace(
            all=False, percent=None, shares=D("500"),
            nav=None, date="2024-02-01", redeem_fee_rate=D("0"),
        ))
        assert result["pending"] is True
        assert item["shares"] == D("0")
        ps = item["pending_sells"][0]
        assert ps["is_clear"] is True

    def test_pending_fee_rate_default_when_no_explicit(self):
        # redeem_fee_rate=None 且持仓 100 天 → default_redeem_fee_rate=0.0025
        item = _fresh_item(shares="1000", cost="2.0", created="2024-02-01")
        payload = SimpleNamespace(
            all=False, percent=None, shares=D("300"),
            nav=None, date="2024-05-11", redeem_fee_rate=None,
        )
        sell_fund(item, payload)
        ps = item["pending_sells"][0]
        # 100 天 < 365 → 0.25%
        assert ps["fee_rate"] == D("0.0025")

    def test_legacy_pending_sell_migrated_to_list(self):
        # 旧格式 pending_sell 单值在新一笔 pending 时应被搬到 pending_sells 列表
        item = _fresh_item(shares="1000", cost="2.0")
        item["pending_sell"] = {"sell_shares": D("100"), "old_shares": D("1100"), "old_cost": D("2.0"), "sell_date": "2024-01-15", "is_clear": False, "fee_rate": D("0")}
        payload = SimpleNamespace(
            all=False, percent=None, shares=D("200"),
            nav=None, date="2024-02-01", redeem_fee_rate=D("0"),
        )
        sell_fund(item, payload)
        assert "pending_sell" not in item
        assert len(item["pending_sells"]) == 2  # 旧 + 新


# ─── _resolve_redeem_fee_rate ─────────────────────────────────────


class TestResolveRedeemFeeRate:
    def test_explicit_takes_priority(self):
        item = _fresh_item(created="2024-01-01")
        payload = SimpleNamespace(redeem_fee_rate=D("0.012"))
        # 即便持仓 > 1 年,显式优先
        rate = _resolve_redeem_fee_rate(item, payload, "2026-01-01")
        assert rate == D("0.012")

    def test_within_7_days(self):
        item = _fresh_item(created="2024-02-01")
        payload = SimpleNamespace(redeem_fee_rate=None)
        rate = _resolve_redeem_fee_rate(item, payload, "2024-02-05")
        assert rate == D("0.015")

    def test_30_to_365_days(self):
        item = _fresh_item(created="2024-01-01")
        payload = SimpleNamespace(redeem_fee_rate=None)
        # 100 天
        rate = _resolve_redeem_fee_rate(item, payload, "2024-04-10")
        assert rate == D("0.0025")

    def test_over_one_year_zero(self):
        item = _fresh_item(created="2023-01-01")
        payload = SimpleNamespace(redeem_fee_rate=None)
        rate = _resolve_redeem_fee_rate(item, payload, "2024-02-01")
        assert rate == D("0")

    def test_missing_created_zero_with_warning(self, caplog):
        # created 缺失 → days=None → default_redeem_fee_rate(None) = 0;打 warning
        item = _fresh_item(created=None)
        payload = SimpleNamespace(redeem_fee_rate=None)
        rate = _resolve_redeem_fee_rate(item, payload, "2024-02-01")
        assert rate == D("0")
        assert "赎回费率兜底为 0" in caplog.text

    def test_invalid_sell_date_zero_with_warning(self, caplog):
        item = _fresh_item(created="2024-01-01")
        payload = SimpleNamespace(redeem_fee_rate=None)
        rate = _resolve_redeem_fee_rate(item, payload, "not-a-date")
        assert rate == D("0")
        assert "赎回费率兜底为 0" in caplog.text


# ─── _calc_holding_pnl(收益率口径) ──────────────────────────────────


class TestCalcHoldingPnlRate:
    """加权 LJJZ 路径 vs 成本法回退。"""

    def test_no_weighted_navs_falls_back_to_cost_method(self):
        # weighted_navs = (None, None, None) → 回退成本法
        # nav=2.0, cost=1.5 → (2.0-1.5)/1.5 * 100 = 33.33%
        item = _fresh_item()
        rate = _calc_holding_pnl(D("2.0"), D("1.5"), {"ljjz": D("2.0")}, item, {}, weighted_navs=(None, None, None)).rate
        assert abs(rate - 33.333333) < 0.01

    def test_zero_cost_returns_zero(self):
        item = _fresh_item()
        rate = _calc_holding_pnl(D("2.0"), D("0"), {}, item, {}, weighted_navs=(None, None, None)).rate
        assert rate == 0.0

    @staticmethod
    def _records(*events, start="2024-01-01"):
        """v1.12.58:分红金额取官方记录(div_events);events 为 (除息日, 每份现金)。"""
        return {"100001": {"div_events": {
            "from": start, "to": "2026-10-27", "full": False,
            "events": [[day, "cash", cash] for day, cash in events]}}}

    def test_dividend_path_uses_actual_cost_and_increment(self):
        # 加权 LJJZ=8.949, DWJZ=8.449 + ljjz_now=10.413 → 累计净值差 5.8 触发分红路径
        item = _fresh_item()
        weighted = (D("8.949"), D("8.449"), None)
        cache = self._records(("2025-01-09", "1.0"), ("2025-05-13", "1.1"),
                              ("2025-08-20", "2.8"), ("2025-11-25", "0.9"))
        rate = _calc_holding_pnl(
            D("4.113"), D("3.0"), {"ljjz": D("10.413")}, item, cache, weighted_navs=weighted,
        ).rate
        # 持有期间官方分红 1.0 + 1.1 + 2.8 + 0.9 = 5.8,收益分母仍是实际成本。
        assert rate == pytest.approx(float((D("4.113") + D("5.8") - D("3")) / D("3") * 100))

    def test_dividends_before_purchase_do_not_dilute_return(self):
        # 买入前的分红(2023 年)不计入；持有期只有 0.1。
        cache = self._records(("2023-06-01", "0.9"), ("2024-06-01", "0.1"), start="2023-01-01")
        rate = _calc_holding_pnl(
            D("1"), D("1"), {"ljjz": D("2.1")}, _fresh_item(), cache,
            weighted_navs=(D("2"), D("1"), None),
        ).rate
        assert rate == 10.0

    def test_dividend_return_includes_purchase_fee(self):
        rate = _calc_holding_pnl(
            D("1"), D("1.01"), {"ljjz": D("2.1")}, _fresh_item(), self._records(("2024-06-01", "0.1")),
            weighted_navs=(D("2"), D("1"), None),
        ).rate
        assert rate == pytest.approx(float(D("0.09") / D("1.01") * 100))

    def test_no_dividend_falls_back_to_cost(self):
        # weighted LJJZ ≈ DWJZ(无分红)+ ljjz_now ≈ nav → div_since_buy 接近 0,回退成本法
        item = _fresh_item()
        weighted = (D("1.5"), D("1.5"), None)
        rate = _calc_holding_pnl(
            D("2.0"), D("1.5"), {"ljjz": D("2.0")}, item, {}, weighted_navs=weighted,
        ).rate
        # 回退成本法 = 33.33%
        assert abs(rate - 33.333333) < 0.01

    def test_ljjz_now_none_falls_back(self):
        item = _fresh_item()
        weighted = (D("8.949"), D("8.449"), None)
        rate = _calc_holding_pnl(
            D("2.0"), D("1.5"), {}, item, {}, weighted_navs=weighted,
        ).rate
        assert abs(rate - 33.333333) < 0.01


# ─── _compute_pending_market (v1.6.39) ──────────────────────────────
class TestComputePendingMarket:
    """v1.6.39:pending 赎回中市值估算 — sell_shares × 当前 actual NAV(缺 NAV 退 old_cost)。
    用于 FundsSummaryBar「+ 赎回中市值」副标签,补 v1.6.37 sell 立扣 shares 后对账缺口。"""

    def test_empty_fund_list_returns_zero(self):
        assert _compute_pending_market([], {}) == D("0")

    def test_no_pending_returns_zero(self):
        fund_list = [{"code": "998201", "shares": D("100"), "cost": D("1.5")}]
        cache = {"998201": {"actual": {"nav": "2.0", "date": "2025-03-28"}}}
        assert _compute_pending_market(fund_list, cache) == D("0")

    def test_single_pending_uses_actual_nav(self):
        # 单笔在途市值按卖出份额乘以最新净值。
        fund_list = [{
            "code": "991807", "shares": D("320.50"), "cost": D("1.38"),
            "pending_sells": [{"sell_shares": "78", "old_cost": "1.38", "sell_date": "2026-04-13"}],
        }]
        cache = {"991807": {"actual": {"nav": "1.50", "date": "20260410"}}}
        assert _compute_pending_market(fund_list, cache) == D("78") * D("1.50")

    def test_multi_pending_in_one_fund_sums(self):
        # 同一只基金多笔 pending 求和(罕见但合法)
        fund_list = [{
            "code": "998202", "shares": D("62.75"), "cost": D("1.25"),
            "pending_sells": [
                {"sell_shares": "11.25", "old_cost": "1.25", "sell_date": "2025-03-11"},
                {"sell_shares": "16.50", "old_cost": "1.25", "sell_date": "2025-03-14"},
            ],
        }]
        cache = {"998202": {"actual": {"nav": "1.80", "date": "2025-03-17"}}}
        assert _compute_pending_market(fund_list, cache) == D("27.75") * D("1.80")

    def test_multi_fund_sums(self):
        # 三只示例基金分别使用自己的净值。
        fund_list = [
            {"code": "991807", "shares": D("100"), "cost": D("1.5"),
             "pending_sells": [{"sell_shares": "78", "old_cost": "1.38", "sell_date": "2026-04-13"}]},
            {"code": "991808", "shares": D("100"), "cost": D("2.05"),
             "pending_sells": [{"sell_shares": "51.50", "old_cost": "2.07", "sell_date": "2026-04-13"}]},
            {"code": "991809", "shares": D("100"), "cost": D("2.5"),
             "pending_sells": [{"sell_shares": "93.25", "old_cost": "1.04", "sell_date": "2026-04-13"}]},
        ]
        cache = {
            "991807": {"actual": {"nav": "1.50", "date": "20260410"}},
            "991808": {"actual": {"nav": "2.16", "date": "20260410"}},
            "991809": {"actual": {"nav": "1.12", "date": "20260410"}},
        }
        expected = D("78") * D("1.50") + D("51.50") * D("2.16") + D("93.25") * D("1.12")
        assert _compute_pending_market(fund_list, cache) == expected

    def test_missing_nav_falls_back_to_old_cost(self):
        # cache 完全无该基金 → 用 old_cost 兜底(保守口径,不计未实现 PnL)
        fund_list = [{
            "code": "999999", "shares": D("100"), "cost": D("1.0"),
            "pending_sells": [{"sell_shares": "500", "old_cost": "1.5", "sell_date": "2025-06-10"}],
        }]
        cache = {}
        assert _compute_pending_market(fund_list, cache) == D("500") * D("1.5")

    def test_legacy_pending_sell_singular_field(self):
        # 兼容老字段 pending_sell(单值,在 v0.5.x 时代曾用),与 pending_sells 并存时合并
        fund_list = [{
            "code": "X", "shares": D("100"), "cost": D("1.0"),
            "pending_sell": {"sell_shares": "100", "old_cost": "1.0", "sell_date": "2025-06-10"},
            "pending_sells": [{"sell_shares": "200", "old_cost": "1.0", "sell_date": "2025-06-09"}],
        }]
        cache = {"X": {"actual": {"nav": "1.5", "date": "2025-06-11"}}}
        # 100 + 200 = 300 shares × 1.5 nav = 450
        assert _compute_pending_market(fund_list, cache) == D("300") * D("1.5")

    def test_non_dict_pending_entry_skipped(self):
        # 防御性:pending_sells 里若有坏数据(非 dict)跳过不崩
        fund_list = [{
            "code": "X", "shares": D("100"), "cost": D("1.0"),
            "pending_sells": [
                "garbage",
                {"sell_shares": "100", "old_cost": "1.0", "sell_date": "2025-06-10"},
            ],
        }]
        cache = {"X": {"actual": {"nav": "2.0", "date": "2025-06-11"}}}
        assert _compute_pending_market(fund_list, cache) == D("100") * D("2.0")

    def test_actual_no_nav_field_falls_back(self):
        # cache 有 actual dict 但 nav 缺失 → 走 old_cost 兜底
        fund_list = [{
            "code": "X", "shares": D("100"), "cost": D("1.0"),
            "pending_sells": [{"sell_shares": "100", "old_cost": "1.5", "sell_date": "2025-06-10"}],
        }]
        cache = {"X": {"actual": {"date": "2025-06-11"}}}
        assert _compute_pending_market(fund_list, cache) == D("100") * D("1.5")


# ─── _compute_pending_count (v1.6.39-C2 codex P2 fold) ──────────────
class TestComputePendingCount:
    """v1.6.39-C2:统计 pending 队列实际条目数(非基金数)。
    口径必须跟 _compute_pending_market 一致(逐条目累加),否则前端「N 笔」对不上金额。"""

    def test_empty_returns_zero(self):
        assert _compute_pending_count([]) == 0

    def test_no_pending_returns_zero(self):
        assert _compute_pending_count([{"code": "X", "shares": D("100")}]) == 0

    def test_one_fund_one_entry(self):
        fund_list = [{
            "code": "998203", "shares": D("34.25"),
            "pending_sells": [{"sell_shares": "8.75", "old_cost": "1.42", "sell_date": "2025-04-08"}],
        }]
        assert _compute_pending_count(fund_list) == 1

    def test_one_fund_multi_entries_returns_entries_not_funds(self):
        # codex P2 核心:一只基金多笔 pending 时,旧实现返回 1(基金数),新实现返回 2(条目数)
        fund_list = [{
            "code": "998204", "shares": D("46.75"),
            "pending_sells": [
                {"sell_shares": "9.25", "old_cost": "1.60", "sell_date": "2025-04-15"},
                {"sell_shares": "14.50", "old_cost": "1.60", "sell_date": "2025-04-18"},
            ],
        }]
        assert _compute_pending_count(fund_list) == 2

    def test_multi_fund_each_with_one_entry(self):
        # 三只示例基金各包含一笔待结算卖出。
        fund_list = [
            {"code": "991807", "pending_sells": [{"sell_shares": "78", "sell_date": "2026-04-13"}]},
            {"code": "991808", "pending_sells": [{"sell_shares": "51.50", "sell_date": "2026-04-13"}]},
            {"code": "991809", "pending_sells": [{"sell_shares": "93.25", "sell_date": "2026-04-13"}]},
        ]
        assert _compute_pending_count(fund_list) == 3

    def test_legacy_pending_sell_singular_counted(self):
        # 老字段 pending_sell(单值)+ 新字段 pending_sells 并存
        fund_list = [{
            "code": "X",
            "pending_sell": {"sell_shares": "100", "sell_date": "2025-06-10"},
            "pending_sells": [{"sell_shares": "200", "sell_date": "2025-06-09"}],
        }]
        assert _compute_pending_count(fund_list) == 2

    def test_non_dict_entries_skipped(self):
        # 防御性:坏数据(非 dict 条目)跳过不计数
        fund_list = [{
            "code": "X",
            "pending_sells": [
                "garbage",
                {"sell_shares": "100", "sell_date": "2025-06-10"},
                None,
            ],
        }]
        assert _compute_pending_count(fund_list) == 1

    def test_pending_sells_not_list_handled(self):
        # 防御性:pending_sells 不是 list(可能 None / dict / str 等异常)
        fund_list = [{"code": "X", "pending_sells": "not-a-list"}]
        assert _compute_pending_count(fund_list) == 0

    def test_aligns_with_market_total_for_multi_entry(self):
        # 关键不变量:同样的 fund_list,count 跟 market 的条目数一一对应
        # (一只基金多笔 pending 时,market 累加 N 次,count 也是 N)
        fund_list = [{
            "code": "X", "shares": D("100"),
            "pending_sells": [
                {"sell_shares": "100", "old_cost": "1.0", "sell_date": "2025-06-09"},
                {"sell_shares": "200", "old_cost": "1.0", "sell_date": "2025-06-10"},
                {"sell_shares": "300", "old_cost": "1.0", "sell_date": "2026-06-09"},
            ],
        }]
        cache = {"X": {"actual": {"nav": "2.0", "date": "20260605"}}}
        # market = (100 + 200 + 300) × 2.0 = 1200 (来自 3 条目)
        # count 也应该是 3,不是 1(基金数)
        assert _compute_pending_market(fund_list, cache) == D("600") * D("2.0")
        assert _compute_pending_count(fund_list) == 3


# ─── _compute_pending_count legacy isinstance check (v1.6.39-C3 codex P2 fold) ──
class TestComputePendingCountLegacyDictGuard:
    """v1.6.39-C3:legacy pending_sell 必须 isinstance(dict) 才计入,跟 market 口径对齐。
    原版 truthy 检查会让坏 legacy 值(字符串 / 数字 / list 等)多计 1,但 market 在循环里
    isinstance 跳过 → count > 实际金额来源,前端「N 笔」显错。"""

    def test_legacy_string_skipped(self):
        # legacy pending_sell 是字符串(数据损坏),truthy 但非 dict → 不计数
        fund_list = [{
            "code": "X", "pending_sell": "garbage-legacy-string",
            "pending_sells": [{"sell_shares": "100", "sell_date": "2026-06-08"}],
        }]
        # 只有新队列里那 1 条有效条目
        assert _compute_pending_count(fund_list) == 1

    def test_legacy_int_skipped(self):
        # legacy 是数字(也是异常状态)
        fund_list = [{"code": "X", "pending_sell": 42}]
        assert _compute_pending_count(fund_list) == 0

    def test_legacy_list_skipped(self):
        # legacy 是 list(可能是被误写的)
        fund_list = [{"code": "X", "pending_sell": [{"sell_shares": "100"}]}]
        assert _compute_pending_count(fund_list) == 0

    def test_legacy_dict_still_counted(self):
        # 正确 legacy(dict)仍计 1
        fund_list = [{"code": "X", "pending_sell": {"sell_shares": "100", "sell_date": "2026-06-08"}}]
        assert _compute_pending_count(fund_list) == 1

    def test_count_aligns_with_market_for_corrupt_legacy(self):
        # 不变量:count 与 market 口径一致 —— 坏 legacy 值两边都跳过
        fund_list = [{
            "code": "X", "shares": D("100"),
            "pending_sell": "garbage",  # 坏 legacy
            "pending_sells": [{"sell_shares": "200", "old_cost": "1.5", "sell_date": "2026-06-08"}],
        }]
        cache = {"X": {"actual": {"nav": "2.0", "date": "20260605"}}}
        # market 只算新队列的 200 × 2.0 = 400(坏 legacy 跳过)
        assert _compute_pending_market(fund_list, cache) == D("200") * D("2.0")
        # count 也只算新队列那 1 条,坏 legacy 不计 → 不变量保持
        assert _compute_pending_count(fund_list) == 1


# ─── _collect_buy_dates 清仓裁剪 (v1.6.63) ─────────────────────────
class TestCollectBuyDates:
    """v1.6.63:_collect_buy_dates 只保留「最后一次清仓之后」的 buy,让加权 LJJZ 基线
    跟 cost 归零对齐(治清仓后重买的分红型基金 pnl_rate / 组合 total_rate 虚高)。
    部分卖出(未清仓)不裁剪 —— 与「成本价不变」的均价法语义一致。"""

    @staticmethod
    def _dates(item):
        return [d for d, _sh in _collect_buy_dates(item)]

    def test_no_history_buy_falls_back_to_created(self):
        # 无买卖流水(导入持仓)→ 回退 (created, shares)
        item = {"shares": D("100"), "created": "2024-01-01", "history": []}
        assert _collect_buy_dates(item) == [("2024-01-01", D("100"))]

    def test_no_history_buy_cleared_returns_empty(self):
        # 无 buy 流水且已清仓(shares=0)→ 无有效 buy
        item = {"shares": D("0"), "created": "2024-01-01", "history": []}
        assert _collect_buy_dates(item) == []

    def test_single_buy_no_sell(self):
        item = {"shares": D("100"), "created": "2024-01-01",
                "history": [{"type": "buy", "date": "2024-01-01", "shares": D("100")}]}
        assert self._dates(item) == ["2024-01-01"]

    def test_partial_sell_keeps_all_buys(self):
        # 部分卖出(未清仓):均价法语义,不裁剪 → 两笔 buy 都在
        item = {"shares": D("150"), "created": "2024-01-01", "history": [
            {"type": "buy", "date": "2024-01-01", "shares": D("100")},
            {"type": "buy", "date": "2024-02-01", "shares": D("100")},
            {"type": "sell", "date": "2024-03-01", "shares": D("50")},
        ]}
        assert self._dates(item) == ["2024-01-01", "2024-02-01"]

    def test_partial_sell_then_buy_keeps_all(self):
        # 部分卖出后再加仓(始终未清仓)→ 全保留
        item = {"shares": D("80"), "created": "2024-01-01", "history": [
            {"type": "buy", "date": "2024-01-01", "shares": D("100")},
            {"type": "sell", "date": "2024-02-01", "shares": D("50")},
            {"type": "buy", "date": "2024-03-01", "shares": D("30")},
        ]}
        assert self._dates(item) == ["2024-01-01", "2024-03-01"]

    def test_clear_then_rebuy_drops_old_buys(self):
        # 核心修复:清仓(卖光 100)后重买 80 → 只保留重买的 80,老仓出清
        item = {"shares": D("80"), "created": "2024-01-01", "history": [
            {"type": "buy", "date": "2024-01-01", "shares": D("100")},
            {"type": "sell", "date": "2024-06-01", "shares": D("100")},
            {"type": "buy", "date": "2024-09-01", "shares": D("80")},
        ]}
        assert self._dates(item) == ["2024-09-01"]

    def test_multiple_clear_rebuy_keeps_last_segment(self):
        # 多次清仓重买:只留最后一段
        item = {"shares": D("50"), "created": "2024-01-01", "history": [
            {"type": "buy", "date": "2024-01-01", "shares": D("100")},
            {"type": "sell", "date": "2024-02-01", "shares": D("100")},   # 清仓 1
            {"type": "buy", "date": "2024-03-01", "shares": D("70")},
            {"type": "sell", "date": "2024-04-01", "shares": D("70")},    # 清仓 2
            {"type": "buy", "date": "2024-05-01", "shares": D("50")},
        ]}
        assert self._dates(item) == ["2024-05-01"]

    def test_clear_with_seeded_holding(self):
        # created 时已有持仓(seed>0)+ buy + 清仓全部 + 重买 → 只留重买
        # cur=80; buys=50+80=130; sells=150; seed=80-130+150=100 (=created 持仓)
        item = {"shares": D("80"), "created": "2024-01-01", "history": [
            {"type": "buy", "date": "2024-02-01", "shares": D("50")},
            {"type": "sell", "date": "2024-03-01", "shares": D("150")},  # 清掉 seed100+buy50
            {"type": "buy", "date": "2024-04-01", "shares": D("80")},
        ]}
        assert self._dates(item) == ["2024-04-01"]

    def test_pending_sell_clears_then_rebuy(self):
        # pending 卖光(未结算,已扣 shares)+ 重买:pending sell 纳入 → 老仓裁掉
        # cur=80; buys=100+80=180; sells(pending)=100; seed=80-180+100=0
        item = {"shares": D("80"), "created": "2024-01-01",
                "pending_sells": [{"sell_shares": D("100"), "sell_date": "2024-06-01"}],
                "history": [
                    {"type": "buy", "date": "2024-01-01", "shares": D("100")},
                    {"type": "buy", "date": "2024-09-01", "shares": D("80")},
                ]}
        assert self._dates(item) == ["2024-09-01"]

    def test_inconsistent_negative_seed_keeps_all_buys(self):
        # 流水不自洽(份额折算等,反推 seed 显著为负)→ 保守不裁剪,退回全部 buy
        # cur=10; buys=100; sells=0; seed=10-100=-90 < -EPSILON
        item = {"shares": D("10"), "created": "2024-01-01", "history": [
            {"type": "buy", "date": "2024-01-01", "shares": D("100")},
        ]}
        assert self._dates(item) == ["2024-01-01"]


# ─── v1.8.5 买入 pending 入队 + 申购在途汇总 ─────────────────────────


class TestEnqueuePendingBuy:
    """_enqueue_pending_buy:入队不动 shares/cost,fee_rate 入队时刻锁定。"""

    def test_enqueue_does_not_touch_shares_cost(self):
        item = _fresh_item(shares="1000", cost="2.0")
        _enqueue_pending_buy(item, D("1000"), D("0.001"), "2024-02-01")
        # 关键不对称:买入入队不动 shares/cost(还没份额可加)
        assert item["shares"] == D("1000")
        assert item["cost"] == D("2.0")
        assert len(item["pending_buys"]) == 1
        e = item["pending_buys"][0]
        assert e["buy_amount"] == D("1000.00")
        assert e["fee_rate"] == D("0.001")
        assert e["buy_date"] == "2024-02-01"
        assert e["submitted_at"]
        assert e["retry_count"] == 0
        assert e["last_error"] is None

    def test_default_fee_rate_locked_when_none(self):
        from core.config import DEFAULT_BUY_FEE_RATE
        item = _fresh_item(shares="0", cost="0")
        _enqueue_pending_buy(item, D("500"), None, "2024-02-01")
        # _enqueue 用 money 的 D()(走 str 转换得干净 Decimal),与 Decimal(float) 的精度尾巴不同
        assert item["pending_buys"][0]["fee_rate"] == D(str(DEFAULT_BUY_FEE_RATE))

    def test_prediction_source_is_explicit_and_unknown_source_rejected(self):
        item = _fresh_item(shares="0", cost="0")
        _enqueue_pending_buy(
            item, D("500"), D("0"), "2024-02-01", src="dca_prediction",
        )
        assert item["pending_buys"][0]["src"] == "dca_prediction"

        with pytest.raises(ValueError):
            _enqueue_pending_buy(
                item, D("500"), D("0"), "2024-02-02", src="untrusted",
            )

    def test_multiple_enqueue_appends(self):
        item = _fresh_item(shares="0", cost="0")
        _enqueue_pending_buy(item, D("100"), D("0"), "2024-02-01")
        _enqueue_pending_buy(item, D("200"), D("0"), "2024-02-02")
        assert len(item["pending_buys"]) == 2

    def test_zero_amount_rejected(self):
        item = _fresh_item()
        with pytest.raises(HTTPException) as exc:
            _enqueue_pending_buy(item, D("0"), D("0"), "2024-02-01")
        assert exc.value.status_code == 400

    def test_fee_rate_out_of_range_rejected(self):
        item = _fresh_item()
        with pytest.raises(HTTPException):
            _enqueue_pending_buy(item, D("100"), D("1.5"), "2024-02-01")
        with pytest.raises(HTTPException):
            _enqueue_pending_buy(item, D("100"), D("-0.01"), "2024-02-01")


class TestComputePendingBuyMarket:
    """_compute_pending_buy_market/count:申购在途总额 = Σ buy_amount(逐笔)。"""

    def test_empty_returns_zero(self):
        assert _compute_pending_buy_market([]) == D("0")
        assert _compute_pending_buy_count([]) == 0

    def test_no_pending_buys_zero(self):
        fund_list = [{"code": "B1", "shares": D("100")}]
        assert _compute_pending_buy_market(fund_list) == D("0")
        assert _compute_pending_buy_count(fund_list) == 0

    def test_single_and_multi_sum(self):
        fund_list = [
            {"code": "B1", "pending_buys": [{"buy_amount": "1000.00", "fee_rate": "0", "buy_date": "2024-02-01"}]},
            {"code": "B2", "pending_buys": [
                {"buy_amount": "300.00", "fee_rate": "0", "buy_date": "2024-02-01"},
                {"buy_amount": "200.00", "fee_rate": "0", "buy_date": "2024-02-02"},
            ]},
        ]
        assert _compute_pending_buy_market(fund_list) == D("1500.00")
        assert _compute_pending_buy_count(fund_list) == 3

    def test_non_dict_entries_skipped(self):
        fund_list = [{"code": "B1", "pending_buys": ["garbage", None,
                      {"buy_amount": "100.00", "fee_rate": "0", "buy_date": "2024-02-01"}]}]
        assert _compute_pending_buy_market(fund_list) == D("100.00")
        assert _compute_pending_buy_count(fund_list) == 1


class TestRowPendingFields:
    """v1.10.17(T52):行级在途字段 —— pending 纳入申购在途,逐笔计数与金额同汇总口径。"""

    def test_sell_only(self):
        item = {"code": "B1", "pending_sells": [{"sell_shares": "10", "sell_date": "2026-05-09"}]}
        assert _row_pending_fields(item) == {
            "pending": True, "pending_sell_count": 1, "pending_buy_count": 0, "pending_buy_amount": D("0"),
            "failed_pending_count": 0,
        }

    def test_buy_only_marks_pending_with_amount(self):
        item = {"code": "B1", "shares": "0", "pending_buys": [
            {"buy_amount": "300.00", "fee_rate": "0", "buy_date": "2026-05-09"},
            {"buy_amount": "200.50", "fee_rate": "0", "buy_date": "2026-05-10"},
            "garbage",
        ]}
        assert _row_pending_fields(item) == {
            "pending": True, "pending_sell_count": 0, "pending_buy_count": 2, "pending_buy_amount": D("500.50"),
            "failed_pending_count": 0,
        }

    def test_legacy_single_sell_and_unparsable_buy_amount(self):
        item = {"code": "B1", "pending_sell": {"sell_shares": "5", "sell_date": "2026-05-09"},
                "pending_buys": [{"buy_amount": "junk", "fee_rate": "0", "buy_date": "2026-05-09"}]}
        fields = _row_pending_fields(item)
        assert fields["pending"] is True and fields["pending_sell_count"] == 1
        assert fields["pending_buy_count"] == 1 and fields["pending_buy_amount"] == D("0")   # 只计笔数不计金额

    def test_nothing_pending(self):
        assert _row_pending_fields({"code": "B1"}) == {
            "pending": False, "pending_sell_count": 0, "pending_buy_count": 0, "pending_buy_amount": D("0"),
            "failed_pending_count": 0,
        }

    def test_failed_queues_counted_separately(self):
        """v1.15.3(Review R1):结算失败待处理单独计数,不进 pending。"""
        item = {"code": "B1", "failed_pending": [{"sell_shares": "1"}], "failed_pending_buys": [{"buy_amount": "5"}]}
        fields = _row_pending_fields(item)
        assert fields["pending"] is False and fields["failed_pending_count"] == 2

    def test_normalize_fund_row_carries_pending_buy(self):
        from web.fund_ops import normalize_fund
        item = _fresh_item(shares="0", cost="0")
        item["pending_buys"] = [{"buy_amount": "1000", "fee_rate": "0", "buy_date": "2026-05-09"}]
        row = normalize_fund(item, {item["code"]: {"actual": {"rate": 0.1, "nav": 1.2, "date": "2026-05-08"}}})
        assert row["pending"] is True and row["pending_buy_count"] == 1 and row["pending_buy_amount"] == D("1000")
        assert row["pending_sell_count"] == 0


class TestResolveMarketGroup:
    """v1.8.12 #11:市场桶解析 —— 覆盖优先 / 脏值与缺失回退按名派生。"""

    def test_override_wins(self):
        from web.fund_ops import resolve_market_group
        assert resolve_market_group("某某优选混合A", "海外") == "海外"
        assert resolve_market_group("建信纳斯达克100", "A股") == "A股"

    def test_missing_or_empty_falls_back_to_name(self):
        from web.fund_ops import resolve_market_group
        assert resolve_market_group("建信纳斯达克100", None) == "海外"
        assert resolve_market_group("建信纳斯达克100", "") == "海外"
        assert resolve_market_group("华夏中证500ETF联接A", "  ") == "A股"

    def test_dirty_override_falls_back(self):
        from web.fund_ops import resolve_market_group
        assert resolve_market_group("华夏中证500ETF联接A", "port股") == "A股"
        # v1.8.12 两桶合并后,存量旧三桶 override(美股/海外其他)按脏值回退派生 —— 纳指名派生即海外,语义无损
        assert resolve_market_group("建信纳斯达克100", "美股") == "海外"
        assert resolve_market_group("易方达全球优质企业混合(QDII)A", "海外其他") == "海外"
        assert resolve_market_group("华夏中证500ETF联接A", 123) == "A股"

    def test_empty_name_defaults_a(self):
        from web.fund_ops import resolve_market_group
        assert resolve_market_group(None, None) == "A股"


class TestNormalizeFundEstRate:
    """M7 展示契约:normalize_fund 的 est_rate「合法 0 保留、缺失/非法 → None」。

    旧写法 `float(x) if isinstance(x,(int,float)) else 0.0` 把「actual.rate 缺失 /
    非数值」渲染成「今日 0.00%」,与真实平盘不可区分;前端口径是
    「0 是有效值,只有 null 才隐藏」(FundsMobileList.tsx),后端必须给 None。
    """

    @staticmethod
    def _est_rate(rate_field):
        from web.fund_ops import normalize_fund
        item = _fresh_item()
        act = {"nav": 1.5, "date": "20260101"}
        if rate_field is not _MISSING:
            act["rate"] = rate_field
        return normalize_fund(item, {item["code"]: {"actual": act}})["est_rate"]

    def test_legal_zero_preserved(self):
        assert self._est_rate(0.0) == 0.0
        assert self._est_rate(0) == 0.0

    def test_normal_rate_passes_through(self):
        assert self._est_rate(1.25) == 1.25
        assert self._est_rate(-0.42) == -0.42

    def test_missing_rate_is_none(self):
        assert self._est_rate(_MISSING) is None

    def test_illegal_rate_is_none(self):
        assert self._est_rate(None) is None
        assert self._est_rate("--") is None
        assert self._est_rate(float("nan")) is None
        assert self._est_rate(True) is None, "bool 是 int 子类,不能变成 +1.00%"

    def test_missing_actual_entirely_is_none(self):
        from web.fund_ops import normalize_fund
        item = _fresh_item()
        assert normalize_fund(item, {})["est_rate"] is None


def test_compute_failed_pending_sums_both_queues_separately():
    """v1.15.3(11-10 审查 P2):结算失败、等人工处理的在途单列笔数与金额,不进正常在途。"""
    items = [
        {"code": "100001", "pending_sells": [{"sell_shares": "10", "old_cost": "1.0"}],
         "failed_pending": [{"sell_shares": "100", "old_cost": "1.5", "retry_count": 9}],
         "failed_pending_buys": [{"buy_amount": "300.00", "retry_count": 9}]},
        # 归档的脏条目只计笔数、不计金额
        {"code": "100002", "failed_pending": [{"original_type": "int", "raw": "5"}]},
        {"code": "100003", "pending_buys": [{"buy_amount": "50"}]},
    ]
    cache = {"100001": {"actual": {"nav": "2.0", "date": "2026-11-12"}}}
    got = _compute_failed_pending(items, cache)
    assert got["failed_pending_count"] == 3
    assert got["failed_pending_market"] == D("500.00")   # 100 × 官净 2.0 + 300
    # 正常在途口径不受影响
    assert _compute_pending_count(items) == 1
    assert _compute_pending_buy_market(items) == D("50")
    assert _compute_failed_pending([], {}) == {"failed_pending_count": 0, "failed_pending_market": D("0")}
