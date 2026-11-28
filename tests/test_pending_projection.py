'在途(pending)读取原语契约:`core.pending_projection` + `/api/portfolio` 的 pending 汇总。'
import pathlib
from decimal import Decimal

import pytest

from core.config import FUNDS_STATUS_OK
from core.fund_sanitizer import pending_sell_rows
from core.money import DirtyDecimal
from core.pending_projection import (
    active_sell_entries,
    official_nav_of,
    project_buy_amount,
    project_sell_amount,
)
from web.fund_ops import (
    _compute_pending_buy_count,
    _compute_pending_buy_market,
    _compute_pending_count,
    _compute_pending_market,
    normalize_fund,
)
from web.services.fund_service import get_fund_history_payload

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


# ══════════════════════════════════════════════════════════════════════════════
# fixtures:一份覆盖四类队列 + legacy + 脏数据的 funds 视图
# ══════════════════════════════════════════════════════════════════════════════

def _funds():
    """三只基金:A 五类条目全齐、B 只有买入、C 名字缺失 + 坏日期。

    每次调用返回**新对象**,避免用例之间共享可变结构。
    """
    return [
        {
            "code": "005827", "name": "易方达蓝筹", "shares": "1000", "cost": "1.2",
            "history": [{"type": "buy", "date": "2026-01-05", "shares": "1000",
                         "nav": "1.2"}],
            "pending_sells": [{
                "sell_date": "2026-08-20", "sell_shares": "100", "old_cost": "1.5",
                "submitted_at": "2026-08-20 10:00:00",
            }],
            # legacy 单值(v0.5.x 残留),口径上等同一笔 active sell
            "pending_sell": {"sell_date": "2026-08-18", "sell_shares": "10",
                             "old_cost": "2.0"},
            "failed_pending": [{
                "sell_date": "2026-08-10", "sell_shares": "5", "old_cost": "3.0",
                "retry_count": 6,
                "last_error": "KeyError: /root/data/users/alice/funds.json 缺 nav",
                "raw": {"sell_shares": "5", "secret_note": "不许回显"},
            }],
            "pending_buys": [{"buy_date": "2026-08-21", "buy_amount": "1000.00",
                              "submitted_at": "2026-08-21T09:30:00",
                              "src": "dca_prediction"}],
            "failed_pending_buys": [{"buy_date": "2026-08-05", "buy_amount": "500",
                                     "retry_count": 3}],
        },
        {
            "code": "017730", "name": "国泰纳斯达克", "shares": "0", "cost": "0",
            "pending_buys": [{"buy_date": "2026-08-19", "buy_amount": "300.50"}],
        },
        {
            # name 缺失 → 展示域兜底成 code;buy_date 是 dict → 排序沉底
            "code": "270023", "shares": "0", "cost": "0",
            "pending_buys": [{"buy_date": {"bad": 1}, "buy_amount": "20"}],
        },
    ]


def _cache():
    return {"005827": {"actual": {"nav": "1.8", "date": "2026-08-21"}}}


class _FakeStore:
    """最小 UserStore 替身:只提供单基金 history 读链要用的表面。"""

    def __init__(self, funds, username="alice"):
        self._funds = funds
        self.username = username

    def load_funds(self):
        return self._funds

    def load_funds_with_status(self):
        return self._funds, FUNDS_STATUS_OK


# ══════════════════════════════════════════════════════════════════════════════
# 1. 队列归属
# ══════════════════════════════════════════════════════════════════════════════

def test_active_sell_entries_matches_sanitizer_row_set():
    """`active_sell_entries` 与真源 `pending_sell_rows` 逐条等价(同序、同对象引用)。

    两者一旦分叉,`/api/portfolio` 的 `pending` 布尔与 pending 汇总笔数就会对不上。
    """
    for item in _funds():
        assert [e for e, _f in active_sell_entries(item)] == pending_sell_rows(item)
        for (entry, _src), row in zip(active_sell_entries(item), pending_sell_rows(item)):
            assert entry is row


def test_core_module_stays_read_only_and_web_free():
    """源码级扫描:原语层不得出现写盘 / 抓数 / monitor 的名字,也不得反向 import web。"""
    core_src = (_REPO_ROOT / "core/pending_projection.py").read_text(encoding="utf-8")
    for token in ("save_funds", "save_cache", "FETCHER", "GLOBAL_FETCH_POOL",
                  "run_monitor", "get_monitor_result", "requests.", "urlopen"):
        assert token not in core_src, f"pending_projection 出现了不该有的 {token}"
    assert "import web" not in core_src
    assert "from web" not in core_src


# ══════════════════════════════════════════════════════════════════════════════
# 2. 官净严格可用
# ══════════════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("bad_nav", ["bad", "", None, "NaN", "Infinity",
                                     "0", "0.0", "-1.2", "1e10"])
def test_official_nav_rejects_unusable_values(bad_nav):
    """☠ `D("bad")` 会得到 0 —— 那会把「算不出来」谎报成「官方口径 0 元」。"""
    assert official_nav_of({"005827": {"actual": {"nav": bad_nav}}}, "005827") is None


def test_official_nav_rejects_dirty_zero():
    cache = {"005827": {"actual": {"nav": DirtyDecimal(0)}}}
    assert official_nav_of(cache, "005827") is None


def test_official_nav_accepts_legal_value_and_bad_shapes_are_fail_closed():
    assert official_nav_of({"005827": {"actual": {"nav": "1.8"}}}, "005827") == Decimal("1.8")
    # actual 非 dict / entry 非 dict / cache 非 mapping,一律 None 而不是 500
    assert official_nav_of({"005827": {"actual": ["x"]}}, "005827") is None
    assert official_nav_of({"005827": "broken"}, "005827") is None
    assert official_nav_of(["not-a-mapping"], "005827") is None
    assert official_nav_of({"005827": {"actual": {"nav": "1.8"}}}, "") is None


# ══════════════════════════════════════════════════════════════════════════════
# 3. 金额原语与 `/api/portfolio` 汇总
# ══════════════════════════════════════════════════════════════════════════════

def test_primitives_distinguish_dirty_zero_from_legal_zero():
    """原语层直证:同样是「值 0」,来源不同结论必须不同。"""
    assert project_buy_amount({"buy_amount": 0})[0] == Decimal("0")
    assert project_buy_amount({"buy_amount": 0})[2] == []
    assert project_buy_amount({"buy_amount": DirtyDecimal(0)})[0] is None
    shares, amount, basis, invalid = project_sell_amount({"sell_shares": 0}, None)
    assert (shares, amount, basis, invalid) == (Decimal("0"), None, None,
                                                ["old_cost", "amount"])


def test_legal_data_keeps_existing_portfolio_numbers():
    """回归护栏:合法数据下 `/api/portfolio` 的四个 pending 字段数值一字不变。"""
    funds, cache = _funds(), _cache()
    assert _compute_pending_market(funds, cache) == Decimal("198.0")
    assert _compute_pending_count(funds) == 2
    assert _compute_pending_buy_market(funds) == Decimal("1320.50")
    assert _compute_pending_buy_count(funds) == 3


def test_dirty_nav_falls_back_to_old_cost_in_summary():
    """脏官净不得让在途卖出市值变成 0:汇总退 old_cost 兜底(100×1.5 + 10×2.0)。"""
    funds = _funds()
    assert _compute_pending_market(funds, {"005827": {"actual": {"nav": "坏值"}}}) == Decimal("170.0")


# ══════════════════════════════════════════════════════════════════════════════
# 4. 与 `/api/funds`、单基金 history 的口径边界
# ══════════════════════════════════════════════════════════════════════════════

def test_funds_row_history_count_covers_settled_only():
    """`/api/funds` 每行的 `history_count` 只数**已结算** history,不含任何在途。"""
    row = normalize_fund(_funds()[0], _cache())
    assert row["history_count"] == 1            # 只有那笔 2026-01-05 买入


def test_funds_row_pending_flag_covers_active_sell_or_buy():
    """v1.10.17(T52):顶层 `pending` = 有 active 卖出 **或** active 申购(此前只看卖出);
    两个计数随行区分;它为 false 仍 ≠ 没有失败归档(失败归档只在单基金 history 可见)。"""
    funds, cache = _funds(), _cache()
    sell_row = normalize_fund(funds[0], cache)
    assert sell_row["pending"] is True and sell_row["pending_sell_count"] >= 1
    buy_only = normalize_fund(funds[1], cache)
    assert buy_only["pending"] is True
    assert buy_only["pending_sell_count"] == 0 and buy_only["pending_buy_count"] == 1


def test_history_endpoint_merges_only_one_fund():
    """单基金 history 只覆盖一只基金的在途,不会把别的基金混进来。"""
    hist = get_fund_history_payload("017730", store=_FakeStore(_funds()))["history"]
    assert [h["date"] for h in hist] == ["2026-08-19"]
