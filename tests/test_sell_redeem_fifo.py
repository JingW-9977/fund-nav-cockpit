"""卖出按本基金赎回费率表 + 先进先出批次计费(web.fund_ops / fund_service / 路由审计 / monitor 结算透传)。

钉住:没填费率时按批次日期定档(created 早于首笔买入不再把新仓当老仓)、老仓 + 新仓混卖拆档、期初批次、清仓后
重买重置、已在 pending_sells 里的卖出先消耗批次、流水多于份额时的等比缩放与大残差标注、批次对不上 / 流水脏时
整笔按首笔买入日兜底、取不到费率表逐批通用档、场内交易按 0;锁定费率与净值无关、pnl 用量化后的费率;pending
条目与 history 带 fee_basis 并过磁盘 schema 自检;费率表在资金锁外获取、提交时刻在出网前锁定;路由审计带
fee_rate / fee_basis / 批次明细且批次明细不回给前端;monitor 结算把 fee_basis 带进 history。
"""
import threading
from contextlib import ExitStack
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import HTTPException

from core import funds_schema, redeem_fee
from core.engine.monitor import LiveMonitorEngine
from core.redeem_fee import RedeemSchedule, parse_redeem_tiers
from tests.store_helpers import FakeStore
from web.fund_ops import sell_fund
from web.routes import fund_routes
from web.schemas import SellPayload
from web.services import fund_service

D = Decimal


_NOW = datetime.fromisoformat("2026-10-20T10:00:00+08:00")


@pytest.fixture(autouse=True)
def _frozen_clock(monkeypatch):
    """用例里的成交日在 2026-10-19 及以前；把「今天」固定在 10-20,即时卖出不被判为未来日期。"""
    monkeypatch.setattr("web.fund_ops.today_bjt", lambda: _NOW.date())
    monkeypatch.setattr("web.fund_ops.now_bjt", lambda: _NOW)
    monkeypatch.setattr("web.services.fund_service.now_bjt", lambda: _NOW)
    monkeypatch.setattr("web.schemas.today_bjt", lambda: _NOW.date())


def _tiers(*rows):
    return RedeemSchedule(parse_redeem_tiers([{"money": "", "time": t, "source": "", "rate": r} for t, r in rows]))


# 示例阶梯分别覆盖四档费率和七日以内的短期费率。
S_990101 = _tiers(("持有期限 < 7天", "1.50%"), ("7天 ≤ 持有期限 < 365天", "0.50%"),
                  ("365天 ≤ 持有期限 < 730天", "0.25%"), ("持有期限 ≥ 730天", "0.00%"))
S_990102 = _tiers(("持有期限 < 7天", "1.50%"), ("7天 ≤ 持有期限 < 365天", "0.10%"),
                  ("365天 ≤ 持有期限 < 730天", "0.05%"), ("持有期限 ≥ 730天", "0.00%"))
S_990103 = _tiers(("持有期限 < 7天", "1.50%"), ("持有期限 ≥ 7天", "0.00%"))
EXCHANGE = RedeemSchedule((), exchange_traded=True)


def _buy(day, shares, nav="1.6"):
    return {"type": "buy", "date": day, "shares": D(shares), "nav": D(nav), "fee_rate": D("0.0012")}


def _sell_row(day, shares, nav="1.7"):
    return {"type": "sell", "date": day, "shares": D(shares), "nav": D(nav), "pnl": D("0"), "fee_rate": D("0")}


def _item(history, shares, created, code="990101", cost="1.6"):
    shares = D(shares)
    return {"code": code, "name": "测试基金", "shares": shares, "cost": D(cost),
            "total_cost": (shares * D(cost)).quantize(D("0.00000001")), "created": created, "history": history}


def _payload(day, *, shares=None, nav=D("1.7"), all_=False, fee=None):
    return SimpleNamespace(all=all_, percent=None, shares=None if shares is None else D(shares), nav=nav,
                           date=day, redeem_fee_rate=fee, cutoff_mode=None)


# 组合建档时间早于申购，测试按各批份额的确认日计费。

_BUYS_990101 = [
    ('2026-08-24', '17.25'),
    ('2026-08-25', '24.50'),
    ('2026-09-01', '31.75'),
    ('2026-09-11', '42.50'),
    ('2026-09-15', '13.25'),
    ('2026-09-17', '26.50'),
    ('2026-09-18', '38.25'),
]


def test_created_before_first_buy_uses_lot_dates_990101():
    item = _item([_buy(d, s) for d, s in _BUYS_990101], "194.00", created="2026-08-15")
    result = sell_fund(item, _payload("2026-09-21", all_=True), schedule=S_990101)
    fee = result["fee"]
    # 四批已确认至少七天，其余三批按短期费率计费。
    assert fee.basis == "fund_schedule_fifo"
    assert fee.fee_rate == D("0.00902062")
    row = item["history"][-1]
    assert row["fee_rate"] == D("0.00902062") and row["fee_basis"] == "fund_schedule_fifo"


def test_created_before_first_buy_uses_lot_dates_990102():
    item = _item([_buy("2026-08-24", "72", "1.25"), _buy("2026-09-17", "28", "1.50")],
                 "100", created="2026-07-10", code="990102")
    fee = sell_fund(item, _payload("2026-09-21", all_=True), schedule=S_990102)["fee"]
    expected = (D("72") * D("0.001") + D("28") * D("0.015")) / D("100")
    assert fee.fee_rate == expected == D("0.00492")


def test_mixed_old_and_new_lots_split_by_fifo():
    # 期初 1000 份(无买入流水，锚点 = created 2024-01-01),10-16 新买 200 份;10-19 卖 1100 份:
    # 先吃完 1000 份老仓(≥730 天 0%),再吃 100 份新仓(3 天 1.5%)
    item = _item([_buy("2026-10-16", "200")], "1200", created="2024-01-01")
    fee = sell_fund(item, _payload("2026-10-19", shares="1100"), schedule=S_990101)["fee"]
    assert [(p.lot_day.isoformat(), p.shares, p.rate) for p in fee.parts] == [
        ("2024-01-01", D("1000"), D("0")), ("2026-10-16", D("100"), D("0.015"))]
    assert fee.fee_rate == D("0.00136364")                 # 100 × 1.5% / 1100 = 0.0013636… → 1e-8 HALF_UP


def test_opening_only_holding_uses_created():
    # created 10-10 是周六：顺延到 10-12(周一)为 T,T+1 份额确认 10-13,到 10-19 只持有 6 天 → <7 天 1.5%
    # (按成交日自然日算是 9 天、会少扣成 0.5%)
    item = _item([], "500", created="2026-10-10")
    fee = sell_fund(item, _payload("2026-10-19", shares="100"), schedule=S_990101)["fee"]
    assert fee.basis == "fund_schedule_fifo"
    assert [(p.lot_day.isoformat(), p.confirm_day.isoformat(), p.days) for p in fee.parts] == [
        ("2026-10-10", "2026-10-13", 6)]
    assert fee.fee_rate == D("0.015")


def test_clearance_then_rebuy_resets_lots():
    item = _item([_buy("2026-01-05", "100"), _sell_row("2026-03-01", "100"), _buy("2026-10-17", "50")],
                 "50", created="2026-01-01")
    fee = sell_fund(item, _payload("2026-10-19", all_=True), schedule=S_990101)["fee"]
    assert [p.lot_day.isoformat() for p in fee.parts] == ["2026-10-17"]
    assert fee.fee_rate == D("0.015")


def test_queued_pending_sell_consumes_oldest_lots_first():
    item = _item([_buy("2025-01-01", "100"), _buy("2026-10-16", "100")], "100", created="2025-01-01")
    item["pending_sells"] = [{"sell_shares": D("100"), "old_shares": D("200"), "old_cost": D("1.6"),
                              "allocated_cost": D("160"), "sell_date": "2026-10-17", "is_clear": False,
                              "fee_rate": D("0")}]
    fee = sell_fund(item, _payload("2026-10-19", shares="50", nav=None), schedule=S_990101)["fee"]
    assert [p.lot_day.isoformat() for p in fee.parts] == ["2026-10-16"]
    assert fee.fee_rate == D("0.015")


def test_same_day_buy_then_sell_keeps_write_order():
    # 019458 形态(同日先记买入、再记卖出):沿用份额时间线的写入顺序，同日卖出先吃最老批次
    item = _item([_buy("2026-06-01", "100"), _buy("2026-07-22", "10"), _sell_row("2026-07-22", "10")],
                 "100", created="2026-06-01")
    fee = sell_fund(item, _payload("2026-07-25", shares="100"), schedule=S_990101)["fee"]
    assert [(p.lot_day.isoformat(), p.shares) for p in fee.parts] == [
        ("2026-06-01", D("90")), ("2026-07-22", D("10"))]


def test_same_day_sell_recorded_before_buy_falls_back():
    # 同日卖出记在买入之前且超出已有批次(105 > 100):不改同日顺序去凑，整笔按首笔买入日兜底并提示
    item = _item([_buy("2026-06-01", "100"), _sell_row("2026-07-22", "105"), _buy("2026-07-22", "20")],
                 "15", created="2026-06-01")
    fee = sell_fund(item, _payload("2026-07-25", shares="15"), schedule=S_990101)["fee"]
    assert fee.basis == "generic_first_buy"
    assert fee.fee_rate == D("0.0025")                    # created 06-01 → 54 天 → 通用 0.25%
    assert redeem_fee.fee_note(fee).startswith("买入流水无法与当前份额逐批对应")


def test_rounding_level_over_explained_is_exact():
    item = _item([_buy("2026-09-01", "100"), _buy("2026-10-01", "100.02")], "200", created="2026-09-01")
    fee = sell_fund(item, _payload("2026-10-19", all_=True), schedule=S_990101)["fee"]
    assert fee.basis == "fund_schedule_fifo" and fee.lot_quality == "exact"


def test_large_over_explained_is_marked_approx():
    # 交易流水与持仓的差额超过逐笔舍入容差，按比例缩放。
    history = [_buy(f"2026-06-{day:02d}", "40") for day in range(1, 30)]
    item = _item(history, "1069", created="2026-05-01", code="990103")
    fee = sell_fund(item, _payload("2026-10-19", shares="100"), schedule=S_990101)["fee"]
    assert fee.basis == "approx_large"
    assert "按比例缩放" in redeem_fee.fee_note(fee)


def test_dirty_history_falls_back_to_first_buy():
    item = _item([_buy("2026-09-21", "100"), {"type": "dividend", "date": "2026-10-01", "shares": D("1")}],
                 "100", created="2026-09-12")
    fee = sell_fund(item, _payload("2026-10-19", all_=True), schedule=S_990101)["fee"]
    assert fee.basis == "generic_first_buy"
    assert fee.fee_rate == D("0.0025")                    # created 09-12 → 37 天 → 通用 0.25%(现行规则)


def test_no_schedule_uses_generic_tiers_per_lot():
    item = _item([_buy(d, s) for d, s in _BUYS_990101], "194.00", created="2026-08-15")
    result = sell_fund(item, _payload("2026-09-21", all_=True), schedule=None)
    assert result["fee"].basis == "generic_fifo"
    # 前 4 批 7–29 天通用 0.5%,后 3 批 1.5% —— 与本基金表在这段恰好同档
    assert result["fee"].fee_rate == D("0.00902062")


def test_exchange_traded_is_zero():
    item = _item([], "1000", created="2026-10-18", code="518880")
    result = sell_fund(item, _payload("2026-10-19", shares="100"), schedule=EXCHANGE)
    assert result["fee"].fee_rate == D("0") and result["fee"].basis == "exchange_traded"


def test_explicit_rate_wins_over_schedule():
    item = _item([_buy("2026-10-16", "100")], "100", created="2026-10-16")
    result = sell_fund(item, _payload("2026-10-19", all_=True, fee=D("0.001")), schedule=S_990101)
    assert result["fee"].fee_rate == D("0.001") and result["fee"].basis == "explicit"
    assert item["history"][-1]["fee_basis"] == "explicit"


def test_rate_independent_of_nav_and_pnl_uses_locked_rate():
    rates, pnls = set(), []
    for nav in (D("1.5"), D("2.5")):
        item = _item([_buy("2026-09-21", "100"), _buy("2026-10-16", "200")], "300", created="2026-09-01",
                     cost="2")
        result = sell_fund(item, _payload("2026-10-19", all_=True, nav=nav), schedule=S_990101)
        rate = result["fee"].fee_rate
        rates.add(rate)
        # 回款与盈亏只用落盘的(已量化)费率，按 history 可逐分重放
        row = item["history"][-1]
        assert row["pnl"] == (D("300") * nav * (1 - row["fee_rate"]) - D("600")).quantize(D("0.01"))
        pnls.append(result["pnl"])
    assert rates == {D("0.01166667")}                      # (100×0.5% + 200×1.5%)/300 = 0.011666…


def test_pending_entry_locks_rate_and_basis_and_passes_schema():
    item = _item([_buy("2026-10-16", "100")], "100", created="2026-10-16")
    result = sell_fund(item, _payload("2026-10-19", shares="40", nav=None), schedule=S_990101)
    entry = item["pending_sells"][-1]
    assert result["pending"] is True
    assert entry["fee_rate"] == D("0.015") and entry["fee_basis"] == "fund_schedule_fifo"
    assert "fee_lots" not in entry                          # 批次明细不入 funds.json
    funds_schema.checked(funds_schema.PendingSell, entry, what="pending_sells 条目")


def test_backdated_sell_before_later_buy_is_rejected_before_fee_calculation():
    # 后发生的买入已影响平均成本，不能靠兜底费率放行。
    item = _item([_buy("2026-10-01", "10"), _buy("2026-10-16", "100")], "110", created="2026-10-01")
    with pytest.raises(HTTPException, match="成本") as exc:
        sell_fund(item, _payload("2026-10-10", shares="50"), schedule=S_990101)
    assert exc.value.status_code == 409 and item["shares"] == D("110")


# ── 服务层：锁外取表、出网前锁定提交时刻、响应字段 ────────────────────────────

def _service_patches():
    stack = ExitStack()
    stack.enter_context(patch("web.services.fund_service.invalidate_read_cache"))
    stack.enter_context(patch("web.services.fund_service.invalidate_today_snapshot"))
    stack.enter_context(patch("web.services.fund_service.invalidate_intraday_pnl_snapshot"))
    stack.enter_context(patch("web.services.fund_service.normalize_fund",
                              side_effect=lambda item, *a, **k: {"code": item["code"]}))
    return stack


def _held_by_other_thread(lock) -> bool:
    """另起线程试抢锁：抢不到 = 当前线程正持有(RLock 对持有线程可重入，只能从别的线程探)。"""
    got = []

    def probe():
        ok = lock.acquire(blocking=False)
        got.append(ok)
        if ok:
            lock.release()

    t = threading.Thread(target=probe)
    t.start()
    t.join()
    return not got[0]


@pytest.fixture
def store():
    return FakeStore(funds=[_item([_buy(d, s) for d, s in _BUYS_990101], "194.00", created="2026-08-15")])


def test_service_fetches_schedule_outside_lock_and_returns_fee(store, monkeypatch):
    seen = []

    def fetch(code, *, fetcher=None):
        seen.append((code, _held_by_other_thread(store.lock)))
        return S_990101

    monkeypatch.setattr(redeem_fee, "fetch_schedule", fetch)
    with _service_patches():
        resp = fund_service.sell_fund_entry(
            "990101", SellPayload(all=True, nav=D("1.7"), date="2026-09-21"), store=store)
    assert seen == [("990101", False)]
    assert resp["fee_rate"] == "0.00902062" and resp["fee_basis"] == "fund_schedule_fifo"
    assert resp["fee_note"] is None
    assert resp["fee_lots"][0] == ["2026-08-24", "17.2500", 27, "0.005", "2026-08-25"]
    assert len(resp["fee_lots"]) == 7


def test_service_explicit_rate_skips_lookup(store, monkeypatch):
    calls = []
    monkeypatch.setattr(redeem_fee, "fetch_schedule", lambda code, **k: calls.append(code))
    with _service_patches():
        resp = fund_service.sell_fund_entry(
            "990101", SellPayload(all=True, nav=D("1.7"), date="2026-10-19", redeem_fee_rate=D("0")), store=store)
    assert calls == []
    assert resp["fee_rate"] == "0" and resp["fee_basis"] == "explicit"


def test_service_unknown_fund_404_without_lookup(store, monkeypatch):
    from fastapi import HTTPException
    calls = []
    monkeypatch.setattr(redeem_fee, "fetch_schedule", lambda code, **k: calls.append(code))
    with _service_patches(), pytest.raises(HTTPException) as exc:
        fund_service.sell_fund_entry("110011", SellPayload(all=True, nav=D("1.7")), store=store)
    assert exc.value.status_code == 404
    assert calls == []


def test_service_lookup_failure_still_sells_with_generic_note(store, monkeypatch):
    def boom(code):
        raise RuntimeError("upstream down")

    monkeypatch.setattr("core.data.FETCHER", SimpleNamespace(fetch_redeem_schedule=boom))
    with _service_patches():
        resp = fund_service.sell_fund_entry(
            "990101", SellPayload(shares=D("100"), nav=D("1.7"), date="2026-10-19"), store=store)
    assert resp["ok"] is True
    assert resp["fee_basis"] == "generic_fifo"
    assert resp["fee_note"] == "未取到本基金赎回费率表，按通用费率档估算"


def test_service_submit_time_locked_before_lookup(store, monkeypatch):
    """23:59:58 提交、取费率表耗时 5 s 跨过零点:默认成交日、未来日校验的「今天」与 submitted_at 仍按提交时刻。"""
    state = {"now": datetime.fromisoformat("2026-10-19T23:59:58+08:00")}
    monkeypatch.setattr("web.services.fund_service.now_bjt", lambda: state["now"])
    monkeypatch.setattr("web.fund_ops.now_bjt", lambda: state["now"])
    monkeypatch.setattr("web.fund_ops.today_bjt", lambda: state["now"].date())

    def slow_fetch(code, *, fetcher=None):
        state["now"] += timedelta(seconds=5)
        return S_990101

    monkeypatch.setattr(redeem_fee, "fetch_schedule", slow_fetch)
    with _service_patches():
        fund_service.sell_fund_entry("990101", SellPayload(shares=D("100")), store=store)
    entry = store.funds[0]["pending_sells"][-1]
    assert entry["sell_date"] == "2026-10-19"
    assert entry["submitted_at"] == "2026-10-19T23:59:58+08:00"


def test_route_audits_fee_and_strips_lots(monkeypatch):
    audited = []
    monkeypatch.setattr(fund_routes, "audit", lambda user, action, details, **k: audited.append((action, details)))
    monkeypatch.setattr(fund_routes, "sell_fund_entry", lambda code, payload, store, **_request: {
        "ok": True, "pending": False, "pnl": D("1.00"), "fee_rate": "0.005", "fee_basis": "fund_schedule_fifo",
        "fee_note": None, "fee_lots": [["2026-09-21", "10.0000", 28, "0.005"]]})
    resp = fund_routes.sell_position("990101", SellPayload(shares=D("10"), nav=D("1.7")), request=None,
                                     user="tester", store=None, _=None)
    assert "fee_lots" not in resp
    assert resp["fee_rate"] == "0.005" and resp["fee_basis"] == "fund_schedule_fifo"
    action, details = audited[0]
    assert action == "sell"
    assert details["fee_rate"] == "0.005" and details["fee_basis"] == "fund_schedule_fifo"
    assert details["fee_lots"] == [["2026-09-21", "10.0000", 28, "0.005"]]


# ── monitor 结算：fee_basis 带进 history ─────────────────────────────────────

def _settle(entry):
    engine = LiveMonitorEngine()
    act = {"date": "2024-01-15", "base_nav": D("2.0000"), "nav": D("2.1000"), "rate": 5.0}
    item = {"code": "000001", "name": "测试基金", "cost": D("1.5"), "shares": D("70"), "total_cost": D("105"),
            "pending_sells": [entry]}
    msgs, _ = engine._settle_pending_sells([item], {"000001": {"actual": act}},
                                           exact_navs={("000001", "20240110"): D("2.0000")})
    assert len(msgs) == 1
    return item["history"][-1]


def _pending(**extra):
    return {"sell_date": "2024-01-10", "sell_shares": "30", "old_cost": "1.5", "allocated_cost": "45",
            "fee_rate": "0.00875", "is_clear": False, **extra}


def test_settlement_carries_fee_basis():
    row = _settle(_pending(fee_basis="approx_large"))
    assert row["fee_basis"] == "approx_large"
    assert row["fee_rate"] == D("0.00875")
    assert row["pnl"] == (D("30") * D("2") * (1 - D("0.00875")) - D("45")).quantize(D("0.01"))


@pytest.mark.parametrize("basis", [None, "", "bogus", 7])
def test_settlement_drops_missing_or_unknown_basis(basis):
    entry = _pending() if basis is None else _pending(fee_basis=basis)
    assert "fee_basis" not in _settle(entry)
