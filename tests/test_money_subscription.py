"""使用虚构的申购金额与净值，验证逐笔和累计份额及舍入边界。"""
from decimal import Decimal

import pytest

from core import config
from core.money import subscription_shares

D = Decimal

# 金额、净值、预期费用、预期份额均为本测试构造。
SYNTHETIC_ORDERS = [
    ("10.10", "2.00", "0.10", "5.00"),
    ("20.20", "1.25", "0.20", "16.00"),
    ("30.30", "4.00", "0.30", "7.50"),
]


@pytest.mark.parametrize(("amount", "nav", "fee", "shares"), SYNTHETIC_ORDERS)
def test_subscription_order(amount, nav, fee, shares):
    actual_fee, net, actual_shares = subscription_shares(D(amount), D("0.01"), D(nav))
    assert (actual_fee, net, actual_shares) == (D(fee), D(amount) - D(fee), D(shares))


def test_cumulative_shares():
    total = sum(subscription_shares(D(a), D("0.01"), D(nav))[2] for a, nav, _, _ in SYNTHETIC_ORDERS)
    assert total == D("28.50")


def test_share_tie_rounds_half_up():
    # 净额 10.01 / 净值 2 = 5.005 恰好平局:HALF_UP → 5.01(Decimal 默认 HALF_EVEN 会给 5.00)
    fee, net, shares = subscription_shares(D("10.01"), D("0"), D("2"))
    assert (fee, net, shares) == (D("0.00"), D("10.01"), D("5.01"))


def test_fee_tie_rounds_half_up_on_fee_not_net():
    # 费用 = 1.025 − 1.025/1.25 = 0.205 恰好平局 → HALF_UP 0.21;净额 = 1.025 − 0.21 = 0.815 → 份额 0.82。
    # xalpha 对净额 HALF_UP(1.025/1.25 = 0.82 → 净额 0.82):两种写法只在这类 .xx5 平局时不同。
    fee, net, shares = subscription_shares(D("1.025"), D("0.25"), D("1"))
    assert fee == D("0.21")
    assert net == D("0.815")
    assert shares == D("0.82")


def test_truncate_rounds_down():
    # 两种规则在份额恰好是两位小数时相同。
    assert subscription_shares(D("16.50"), D("0"), D("2.00"), truncate=True)[2] == D("8.25")
    # 2.008 份:四舍五入 2.01、截断 2.00
    assert subscription_shares(D("2.008"), D("0"), D("1"))[2] == D("2.01")
    assert subscription_shares(D("2.008"), D("0"), D("1"), truncate=True)[2] == D("2.00")


def test_zero_fee_rate():
    assert subscription_shares(D("1000"), D("0"), D("2")) == (D("0.00"), D("1000"), D("500.00"))


def test_truncate_list_starts_empty():

    assert config.SHARE_TRUNCATE_CODES == frozenset()
