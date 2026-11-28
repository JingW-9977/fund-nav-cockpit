'E §7.1。'
from decimal import Decimal as D

from core.money import DirtyDecimal
from web.fund_ops import (
    PNL_WARNING_HISTORY_INCOMPLETE,
    PNL_WARNING_UNKNOWN,
    _collect_buy_dates,
    _pnl_data_warning,
    normalize_fund,
)


def _item(shares, history=None, **extra):
    return {"code": "991803", "name": "x", "shares": D(shares), "cost": D("1.45"),
            "created": "2024-01-15", "history": history or [], **extra}


def _buy(date, shares):
    return {"type": "buy", "date": date, "shares": shares, "nav": "1.0"}


def _sell(date, shares):
    return {"type": "sell", "date": date, "shares": shares, "nav": "1.0"}


class TestRules:
    def test_synthetic_opening_shape_is_incomplete_with_history_shares(self):
        item = _item("1750.25", [_buy("2024-12-18", "100.00"), _buy("2025-02-01", "51.90")])
        assert _pnl_data_warning(item) == (PNL_WARNING_HISTORY_INCOMPLETE, D("151.90"))
        # 加权权重仍是那两笔(70% 分母不受诊断影响)
        assert [sh for _d, sh in _collect_buy_dates(item)] == [D("100.00"), D("51.90")]

    def test_self_consistent_flow_is_null(self):
        item = _item("151.90", [_buy("2024-12-18", "100.00"), _buy("2025-02-01", "51.90")])
        assert _pnl_data_warning(item) == (None, D("151.90"))

    def test_partial_sell_with_zero_seed_is_null(self):
        # E.4:部分卖出后 seed == 0 → null(不能只比 Σbuy 与 cur)
        item = _item("120", [_buy("2025-01-15", "200"), _sell("2025-06-01", "80")])
        assert _pnl_data_warning(item) == (None, D("200"))

    def test_partial_sell_with_positive_seed_is_incomplete(self):
        # 部分卖出但 seed > 0:cur 100 = seed 50 + buy 150 − sell 100
        item = _item("100", [_buy("2025-01-15", "150"), _sell("2025-06-01", "100")])
        assert _pnl_data_warning(item) == (PNL_WARNING_HISTORY_INCOMPLETE, D("150"))

    def test_clearance_then_rebuy_consistent_is_null(self):
        # E.4:清仓后重买且 Σ(collected) == cur → null;collected 只含清仓点之后的 buy
        item = _item("300", [_buy("2025-01-15", "200"), _sell("2025-06-01", "200"), _buy("2025-07-01", "300")])
        assert _pnl_data_warning(item) == (None, D("300"))
        assert [d for d, _ in _collect_buy_dates(item)] == ["2025-07-01"]

    def test_unrecorded_shares_make_sell_not_a_clearance_and_flag_incomplete(self):
        # cur 350 但流水只解释 300:反推 seed=50 > 0 → 6 月那笔 sell 后仍剩 50,不是清仓点(与
        # _collect_buy_dates 同判),collected 是全部两笔 500;诊断 incomplete,份额给流水实际收集数
        item = _item("350", [_buy("2025-01-15", "200"), _sell("2025-06-01", "200"), _buy("2025-07-01", "300")])
        assert _pnl_data_warning(item) == (PNL_WARNING_HISTORY_INCOMPLETE, D("500"))

    def test_clearance_then_rebuy_then_partial_sell_is_null(self):
        item = _item("250", [_buy("2025-01-15", "200"), _sell("2025-06-01", "200"),
                             _buy("2025-07-01", "300"), _sell("2025-08-01", "50")])
        assert _pnl_data_warning(item) == (None, D("300"))

    def test_created_fallback_is_null(self):
        # E.4:只有 created 兜底 → 合成单笔按定义 100% 覆盖
        item = _item("500")
        assert _pnl_data_warning(item) == (None, D("500"))

    def test_pending_sell_in_flight_is_null(self):
        # E.4:pending 卖出在途(shares 已立扣)→ 已计入 sell 事件,seed 0 → null
        item = _item("100", [_buy("2025-01-15", "300")],
                     pending_sells=[{"sell_date": "2025-09-01", "sell_shares": "200", "old_cost": "1.0"}])
        assert _pnl_data_warning(item) == (None, D("300"))

    def test_negative_seed_is_unknown_positive_seed_is_incomplete(self):
        # E.2 #5:seed 显著为负(份额折算减少 / 多记 buy)→ unknown,无法判缺口方向
        item = _item("90", [_buy("2025-01-15", "100")])
        assert _pnl_data_warning(item) == (PNL_WARNING_UNKNOWN, D("100"))
        # 分红再投「多出」份额让 cur > Σbuy − Σsell → seed > 0,与缺期初记录同一形状(E.2 约束段原话),
        # 按规则 #1/#2 报 incomplete;文案只说「买入流水未覆盖当前份额」,不猜是期初还是再投
        item2 = _item("120", [_buy("2025-01-15", "100"), _sell("2025-06-01", "50")])   # 120 ≠ 100−50
        assert _pnl_data_warning(item2) == (PNL_WARNING_HISTORY_INCOMPLETE, D("100"))

    def test_dirty_flow_is_unknown_without_shares(self):
        # 容器 / 条目脏(_collect_buy_dates 返回 [])→ unknown,份额 None;方法侧已是 no_buy_records
        item = _item("100", [{"type": "buy", "date": "2025-01-15", "shares": "junk"}])
        assert _collect_buy_dates(item) == []
        assert _pnl_data_warning(item) == (PNL_WARNING_UNKNOWN, None)
        item2 = _item("100", "not-a-list")
        assert _pnl_data_warning(item2) == (PNL_WARNING_UNKNOWN, None)

    def test_zero_share_watchlist_without_flow_is_null(self):
        # final_consistency P3-5:纯自选(零份额、history 干净为空)无资料可诊断 → null,不是 unknown;
        # 申购在途未确认同理;有份额却无 created 兜底仍 unknown;容器脏仍 unknown
        assert _pnl_data_warning(_item("0")) == (None, None)
        assert _pnl_data_warning({"code": "017730", "shares": "0", "history": [],
                                  "pending_buys": [{"buy_date": "2026-08-19", "buy_amount": "300.50"}]}) == (None, None)
        assert _pnl_data_warning({"code": "x", "shares": "100", "history": []}) == (PNL_WARNING_UNKNOWN, None)
        assert _pnl_data_warning({"code": "x", "shares": "0", "history": "junk"}) == (PNL_WARNING_UNKNOWN, None)


class TestZeroShareRows:
    'T74。'

    def test_liquidated_sell_only_history_is_null_not_unknown(self):
        item = _item("0", [_sell("2026-06-01", "1750.25")])
        assert _pnl_data_warning(item) == (None, None)
        assert _collect_buy_dates(item) == []          # 加权 LJJZ 侧与此前(timeline None → [])等价

    def test_liquidated_multiple_sells_is_null(self):
        item = _item("0", [_sell("2026-05-01", "500"), _sell("2026-06-01", "874.21")])
        assert _pnl_data_warning(item) == (None, None)

    def test_liquidated_full_buy_sell_flow_is_null_with_null_shares(self):
        # buy+sell 对平的清仓行:此前 (None, Decimal(0)),现在与其他零份额行同口径 → (None, None)
        item = _item("0", [_buy("2025-01-15", "200"), _sell("2025-06-01", "200")])
        assert _pnl_data_warning(item) == (None, None)
        assert _collect_buy_dates(item) == []

    def test_zero_shares_after_pending_sell_is_null(self):
        item = _item("0", [_buy("2025-01-15", "300")],
                     pending_sells=[{"sell_date": "2025-09-01", "sell_shares": "300", "old_cost": "1.0"}])
        assert _pnl_data_warning(item) == (None, None)

    def test_zero_shares_but_flow_says_still_holding_is_unknown(self):
        # seed 为负(buy 100 / sell 50 却 0 份):流水不可解释,不因零份额放行
        item = _item("0", [_buy("2025-01-15", "100"), _sell("2025-06-01", "50")])
        assert _pnl_data_warning(item) == (PNL_WARNING_UNKNOWN, D("100"))

    def test_zero_shares_dirty_flow_stays_unknown(self):
        assert _pnl_data_warning(_item("0", [_sell("2026-06-01", "junk")])) == (PNL_WARNING_UNKNOWN, None)
        assert _pnl_data_warning(_item("0", [{"type": "sell", "shares": "10", "nav": "1.0"}])) == (PNL_WARNING_UNKNOWN, None)
        assert _pnl_data_warning(_item("0", [_sell("2026-06-01", "10")], created="not-a-date")) == (PNL_WARNING_UNKNOWN, None)
        assert _pnl_data_warning(_item("0", [_sell("2026-06-01", "10")],
                                       pending_sells=[{"sell_date": "bad", "sell_shares": "1"}])) == (PNL_WARNING_UNKNOWN, None)

    def test_dirty_shares_value_is_not_treated_as_zero_shares(self):
        # 份额本身脏(洗数兜底的 DirtyDecimal / 解析不出的串)不能当「零份额」放行
        item = _item("0", [_sell("2026-06-01", "10")])
        item["shares"] = DirtyDecimal("0")
        assert _pnl_data_warning(item) == (PNL_WARNING_UNKNOWN, None)
        item["shares"] = "junk"
        assert _pnl_data_warning(item) == (PNL_WARNING_UNKNOWN, None)

    def test_missing_none_or_negative_shares_are_not_zero_shares(self):
        # Review R1 P2:缺键 / None / 负数配可解释的 sell-only 流水,旧代码 timeline None → unknown;
        # 不能靠 D() 宽松兜成 0 混进清仓通道(negative 也不给 ε 容差:holding_shares 契约下限 0)
        sell = [_sell("2026-06-01", "10")]
        assert _pnl_data_warning({**_item("0", sell), "shares": None}) == (PNL_WARNING_UNKNOWN, None)
        missing = _item("0", sell)
        del missing["shares"]
        assert _pnl_data_warning(missing) == (PNL_WARNING_UNKNOWN, None)
        assert _collect_buy_dates(missing) == []
        assert _pnl_data_warning(_item("-1", sell)) == (PNL_WARNING_UNKNOWN, None)
        assert _pnl_data_warning(_item("-0.0001", sell)) == (PNL_WARNING_UNKNOWN, None)
        assert _pnl_data_warning({**_item("0", sell), "shares": True}) == (PNL_WARNING_UNKNOWN, None)
        # 有 buy 事件的路径:buy 100 / sell 110 / 当前 −10 反推 seed=0「自洽」,但负份额永远不是合法形状 →
        # unknown、份额 None(此前是 null),不借 T74 通道变「合法清仓」
        assert _pnl_data_warning(_item("-10", [_buy("2025-01-15", "100"), _sell("2025-06-01", "110")])) \
            == (PNL_WARNING_UNKNOWN, None)

    def test_dirty_shares_with_balanced_buy_sell_flow_is_unknown(self):
        # Review R2 P2:有 buy 事件时 cur 曾走宽松 D() —— 缺键 / None / DirtyDecimal / 非法串 / bool 兜成 0,
        # buy 100 / sell 100 对平即「自洽」→ 借 T74 通道成「合法清仓」。现在份额在分流前统一严格解析:
        # 一律 unknown、份额 None;加权 LJJZ 侧同步 [](退成本法),不再拿脏份额行的 buy 当权重
        flow = [_buy("2025-01-01", "100"), _sell("2026-01-01", "100")]
        missing = _item("0", flow)
        del missing["shares"]
        for bad in ({**_item("0", flow), "shares": None}, missing,
                    {**_item("0", flow), "shares": DirtyDecimal("0")},
                    {**_item("0", flow), "shares": "junk"},
                    {**_item("0", flow), "shares": True}):
            assert _pnl_data_warning(bad) == (PNL_WARNING_UNKNOWN, None), bad.get("shares")
            assert _collect_buy_dates(bad) == [], bad.get("shares")
        # 对照:合法精确 0 + 同一流水 → 清仓通道
        assert _pnl_data_warning(_item("0", flow)) == (None, None)
        # 对照:合法持仓 + 脏份额以外一切相同 → 加权侧照常取到 buy 权重(不因本次收紧误伤正常行)
        held = _item("100", [_buy("2025-01-01", "100")])
        assert [d for d, _ in _collect_buy_dates(held)] == ["2025-01-01"]

    def test_held_rows_unchanged(self):
        # 有份额的行规则不动:无 buy 无 created 仍 unknown;created 兜底仍 null;991803 形状仍 incomplete
        assert _pnl_data_warning({"code": "x", "shares": "100", "history": [_sell("2026-06-01", "10")]}) == (PNL_WARNING_UNKNOWN, None)
        assert _pnl_data_warning(_item("500", [_sell("2026-06-01", "10")])) == (None, D("500"))
        item = _item("1750.25", [_buy("2024-12-18", "100.00"), _buy("2025-02-01", "51.90")])
        assert _pnl_data_warning(item) == (PNL_WARNING_HISTORY_INCOMPLETE, D("151.90"))

    def test_normalize_fund_liquidated_row_has_null_diag(self):
        cache = {"991803": {"actual": {"rate": 0.1, "nav": 1.2, "ljjz": 2.0, "date": "2026-05-08"}}}
        row = normalize_fund(_item("0", [_sell("2026-06-01", "1750.25")]), cache)
        assert row["pnl_data_warning"] is None and row["pnl_history_shares"] is None


class TestPayload:
    def test_normalize_fund_carries_diag_independent_of_method(self):
        item = _item("1750.25", [_buy("2024-12-18", "100.00"), _buy("2025-02-01", "51.90")])
        cache = {"991803": {"actual": {"rate": 0.1, "nav": 1.2, "ljjz": 2.0, "date": "2026-05-08"}}}
        row = normalize_fund(item, cache)
        assert row["pnl_data_warning"] == PNL_WARNING_HISTORY_INCOMPLETE
        assert row["pnl_history_shares"] == D("151.90")
        assert row["pnl_method"] in ("cost_based", "dividend_adjusted", "unavailable")   # 方法标签照常
        clean = normalize_fund(_item("151.90", [_buy("2024-12-18", "100.00"), _buy("2025-02-01", "51.90")]), cache)
        assert clean["pnl_data_warning"] is None and clean["pnl_history_shares"] == D("151.90")
