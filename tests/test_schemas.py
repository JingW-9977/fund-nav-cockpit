"""schemas 边界校验回归。

聚焦审计中发现的薄弱点:
- BuyPayload / SellPayload 的 shares / nav 在 schema 层不再依赖 services 兜底
- SellPayload 三模式互斥
"""
from datetime import timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError

from core.timeutil import today_bjt
from web.schemas import (
    BatchUpdatePayload,
    BuyPayload,
    FundCreatePayload,
    FundUpdatePayload,
    SellPayload,
)


class TestBuyPayload:
    def test_valid_minimal(self):
        p = BuyPayload(shares=Decimal("100"), nav=Decimal("1.5"))
        assert p.shares == Decimal("100")
        assert p.nav == Decimal("1.5")
        assert p.fee_rate is None

    def test_shares_zero_rejected(self):
        with pytest.raises(ValidationError):
            BuyPayload(shares=Decimal("0"), nav=Decimal("1.5"))

    def test_shares_negative_rejected(self):
        with pytest.raises(ValidationError):
            BuyPayload(shares=Decimal("-1"), nav=Decimal("1.5"))

    def test_nav_zero_rejected(self):
        with pytest.raises(ValidationError):
            BuyPayload(shares=Decimal("100"), nav=Decimal("0"))

    def test_fee_rate_out_of_range(self):
        with pytest.raises(ValidationError):
            BuyPayload(shares=Decimal("100"), nav=Decimal("1.5"), fee_rate=Decimal("1.5"))
        with pytest.raises(ValidationError):
            BuyPayload(shares=Decimal("100"), nav=Decimal("1.5"), fee_rate=Decimal("-0.01"))

    def test_date_format(self):
        p = BuyPayload(shares=Decimal("100"), nav=Decimal("1.5"), date="2024-01-01")
        assert p.date == "2024-01-01"
        with pytest.raises(ValidationError):
            BuyPayload(shares=Decimal("100"), nav=Decimal("1.5"), date="2024/01/01")
        with pytest.raises(ValidationError):
            BuyPayload(shares=Decimal("100"), nav=Decimal("1.5"), date="1999-12-31")


class TestBuyPayloadDualMode:
    """v1.8.5:即时(shares+nav)/ pending(amount)双模式互斥校验。"""

    def test_pending_amount_only(self):
        p = BuyPayload(amount=Decimal("1000"))
        assert p.amount == Decimal("1000")
        assert p.shares is None and p.nav is None

    def test_pending_with_fee_and_date(self):
        p = BuyPayload(amount=Decimal("1000"), fee_rate=Decimal("0.001"), date="2024-01-01")
        assert p.amount == Decimal("1000")
        assert p.fee_rate == Decimal("0.001")

    def test_amount_zero_rejected(self):
        with pytest.raises(ValidationError):
            BuyPayload(amount=Decimal("0"))

    def test_amount_negative_rejected(self):
        with pytest.raises(ValidationError):
            BuyPayload(amount=Decimal("-1"))

    def test_immediate_still_requires_both(self):
        # 不给 amount 时 shares 与 nav 必须同时给(还原旧契约,缺一即拒)
        with pytest.raises(ValidationError):
            BuyPayload(shares=Decimal("100"))
        with pytest.raises(ValidationError):
            BuyPayload(nav=Decimal("1.5"))

    def test_empty_payload_rejected(self):
        with pytest.raises(ValidationError):
            BuyPayload()

    def test_future_pending_date_allowed(self):
        """v1.14.2:15:00 后 / 休市日录入的待结算买入带的是下一交易日,schema 不再一律拒绝未来日期。"""
        future = (today_bjt() + timedelta(days=1)).isoformat()
        p = BuyPayload(amount=Decimal("1000"), date=future, cutoff_mode='after15')
        assert p.date == future and p.cutoff_mode == 'after15'

    def test_future_immediate_date_rejected(self):
        future = (today_bjt() + timedelta(days=1)).isoformat()
        with pytest.raises(ValidationError, match='即时买入日期不能晚于今天'):
            BuyPayload(shares=Decimal("100"), nav=Decimal("1.5"), date=future)

    def test_today_and_past_dates_unchanged(self):
        today = today_bjt().isoformat()
        assert BuyPayload(shares=Decimal("100"), nav=Decimal("1.5"), date=today).date == today
        assert BuyPayload(amount=Decimal("1000"), date=today).date == today
        with pytest.raises(ValidationError, match='日期不能早于'):
            BuyPayload(amount=Decimal("1000"), date="1999-12-31")
        with pytest.raises(ValidationError, match='日期格式须为'):
            BuyPayload(amount=Decimal("1000"), date="2026/01/05")

    def test_amount_mixed_with_shares_rejected(self):
        with pytest.raises(ValidationError):
            BuyPayload(amount=Decimal("1000"), shares=Decimal("100"))

    def test_amount_mixed_with_nav_rejected(self):
        with pytest.raises(ValidationError):
            BuyPayload(amount=Decimal("1000"), nav=Decimal("1.5"))


class TestSellPayload:
    def test_all_mode(self):
        # v1.6.51:all=True nav 可留空(走 pending 路径);此处带 nav 即时清仓也合法。见 TestFullClearNavOptional
        p = SellPayload(all=True, nav=Decimal("1.5"))
        assert p.all is True

    def test_shares_mode(self):
        p = SellPayload(shares=Decimal("50"))
        assert p.shares == Decimal("50")

    def test_percent_mode(self):
        p = SellPayload(percent=Decimal("50"))
        assert p.percent == Decimal("50")

    def test_no_mode_rejected(self):
        with pytest.raises(ValidationError):
            SellPayload()

    def test_two_modes_rejected(self):
        with pytest.raises(ValidationError):
            SellPayload(shares=Decimal("100"), all=True)
        with pytest.raises(ValidationError):
            SellPayload(shares=Decimal("100"), percent=Decimal("50"))

    def test_percent_over_100(self):
        with pytest.raises(ValidationError):
            SellPayload(percent=Decimal("150"))

    def test_shares_zero(self):
        with pytest.raises(ValidationError):
            SellPayload(shares=Decimal("0"))

    def test_nav_zero(self):
        with pytest.raises(ValidationError):
            SellPayload(all=True, nav=Decimal("0"))

    def test_future_pending_date_allowed_with_cutoff_mode(self):
        future = (today_bjt() + timedelta(days=1)).isoformat()
        p = SellPayload(all=True, date=future, cutoff_mode='before15')
        assert p.date == future
        assert p.nav is None

    def test_future_immediate_date_rejected(self):
        future = (today_bjt() + timedelta(days=1)).isoformat()
        with pytest.raises(ValidationError, match='即时卖出日期不能晚于今天'):
            SellPayload(all=True, date=future, cutoff_mode='before15', nav=Decimal('1.5'))


class TestFullClearNavOptional:
    """v1.6.51:全部清仓 (all 或 percent=100) + nav 留空现在**被接受** —— 入 pending_sells
    (is_clear=True)等净值公布后由 monitor 自动结算,与部分卖出同路径。原 v1.6.35 守门
    (check_full_clear_requires_nav)已删;根因(结算抹 cost 误伤后续加仓)已在
    core/engine/monitor.py _settle_pending_sells 治本(仅当结算时 shares≈0 才抹 cost)。"""

    def test_all_without_nav_ok(self):
        p = SellPayload(all=True)
        assert p.all is True
        assert p.nav is None

    def test_percent_100_without_nav_ok(self):
        p = SellPayload(percent=Decimal("100"))
        assert p.percent == Decimal("100")
        assert p.nav is None

    def test_all_with_nav_ok(self):
        # 即时清仓:有 nav 走即时结算路径,不入 pending_sells
        p = SellPayload(all=True, nav=Decimal("1.5"))
        assert p.all is True
        assert p.nav == Decimal("1.5")

    def test_percent_100_with_nav_ok(self):
        p = SellPayload(percent=Decimal("100"), nav=Decimal("1.5"))
        assert p.percent == Decimal("100")
        assert p.nav == Decimal("1.5")

    def test_percent_50_without_nav_ok(self):
        # 部分赎回:nav 可留空,走 pending 路径
        p = SellPayload(percent=Decimal("50"))
        assert p.percent == Decimal("50")
        assert p.nav is None

    def test_shares_without_nav_ok(self):
        p = SellPayload(shares=Decimal("50"))
        assert p.shares == Decimal("50")
        assert p.nav is None


class TestFundCreatePayload:
    def test_valid(self):
        p = FundCreatePayload(code="123456", name="测试基金")
        assert p.code == "123456"

    def test_html_in_name_rejected(self):
        with pytest.raises(ValidationError):
            FundCreatePayload(code="123456", name="<script>alert(1)</script>")

    def test_short_code_rejected(self):
        with pytest.raises(ValidationError):
            FundCreatePayload(code="12345")


class TestGroupValidation:
    """v1.8.3:分组名校验 —— 'mkt:' 是系统市场分组保留前缀,用户分组不得占用
    (否则前端 isMarketTab 会把同名手动分组误路由进市场过滤分支,显示错行/空)。"""

    def test_normal_group_ok(self):
        assert FundUpdatePayload(group="核心仓").group == "核心仓"
        assert BatchUpdatePayload(codes=["000001"], group="核心仓").group == "核心仓"

    def test_group_stripped(self):
        assert FundUpdatePayload(group="  核心仓  ").group == "核心仓"

    def test_empty_group_ok(self):
        assert FundUpdatePayload(group="").group == ""  # '' = 移出分组

    def test_mkt_prefix_rejected_single(self):
        with pytest.raises(ValidationError):
            FundUpdatePayload(group="mkt:美股")
        with pytest.raises(ValidationError):
            FundUpdatePayload(group="mkt:foo")

    def test_mkt_prefix_rejected_batch(self):
        with pytest.raises(ValidationError):
            BatchUpdatePayload(codes=["000001"], group="mkt:A股")

    def test_mkt_after_strip_rejected(self):
        # 前导空格 strip 后仍以 mkt: 开头 → 拒
        with pytest.raises(ValidationError):
            FundUpdatePayload(group="  mkt:港日")

    def test_mkt_not_at_start_ok(self):
        # 'mkt' 出现在中间/词内不触发保留前缀(只防开头)
        assert FundUpdatePayload(group="我的mkt组").group == "我的mkt组"
        assert FundUpdatePayload(group="amkt:x").group == "amkt:x"

    def test_reserved_builtin_tab_names_rejected(self):
        # v1.8.12 #2:内建 tab 字面量保留 —— 同名分组会被 filterFundsRows 内建分支吞掉
        # (分组叫 'holding' → 点它显示持仓列表,且两个 tab 同时高亮)。大小写不敏感。
        for bad in ("all", "summary", "holding", "watch", "All", "HOLDING",
                    "汇总", "持仓", "自选", "全部", " 持仓 "):
            with pytest.raises(ValidationError):
                FundUpdatePayload(group=bad)
        with pytest.raises(ValidationError):
            BatchUpdatePayload(codes=["000001"], group="all")

    def test_reserved_name_as_substring_ok(self):
        # 只挡整名相等,含保留词的正常分组不受影响
        assert FundUpdatePayload(group="核心持仓").group == "核心持仓"
        assert FundUpdatePayload(group="all-in组").group == "all-in组"

    def test_html_in_group_rejected(self):
        with pytest.raises(ValidationError):
            FundUpdatePayload(group="<script>")


class TestMarketGroupOverrideValidation:
    """v1.8.12 #11:市场归属手动覆盖 —— None=不改;''=恢复自动;仅三桶字面量合法。"""

    def test_valid_buckets_ok(self):
        for g in ("A股", "海外"):
            assert FundUpdatePayload(market_group=g).market_group == g

    def test_empty_clears(self):
        assert FundUpdatePayload(market_group="").market_group == ""
        assert FundUpdatePayload(market_group="  ").market_group == ""

    def test_none_means_unchanged(self):
        assert FundUpdatePayload().market_group is None

    def test_unknown_bucket_rejected(self):
        for bad in ("港股", "美国", "美股", "海外其他", "mkt:A股", "all"):
            with pytest.raises(ValidationError):
                FundUpdatePayload(market_group=bad)
