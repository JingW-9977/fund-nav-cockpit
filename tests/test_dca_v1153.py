"""v1.15.3 定投对账(11-10 审查 P2):日历缺年停预判、休市日游标不停摆、失败返回非零、逐只隔离。"""
import json
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

import scripts.dca_reconcile as dca
from core import config, fund_sanitizer
from core.user_store import UserStore
from web import cache_state
from web.decimal_utils import D


def _weekday_calendar(missing_years=()):
    def fake(d: date) -> bool:
        if d.year in missing_years:
            raise NotImplementedError(f"{d.year} 不在日历里")
        return d.weekday() < 5
    return fake


def _nav(*days, value="1.0"):
    return [{"date": d, "dwjz": D(value)} for d in days]


# ── 交易日历没覆盖的年份:停下这一期,不按周末猜 ─────────────────────────────
def test_overnight_prediction_stops_at_unknown_calendar_year(monkeypatch):
    monkeypatch.setattr(dca, "is_trading_day", _weekday_calendar(missing_years={2028}))
    monkeypatch.setattr(dca, "_is_overnight_fund", lambda item, anchor=None: True)
    item = {"code": "160213", "name": "海外", "shares": "0", "cost": "0", "history": [],
            "dca": {"amount": "100", "freq": "daily"}, "dca_last": "2027-12-29"}
    result = dca.compute_planned(item, [], today_str="2028-01-04")
    assert [p["date"] for p in result["pending"]] == ["2027-12-30", "2027-12-31"]
    assert result["calendar_missing"] == [2028]
    # 2028 的计划日没有预判,游标停在它们之前,日历补上后下轮还能补记
    assert result["new_last"] == "2027-12-31"


def test_trading_day_status_unknown_is_none(monkeypatch):
    monkeypatch.setattr(dca, "is_trading_day", _weekday_calendar(missing_years={2028}))
    assert dca._trading_day_status(date(2028, 10, 2)) is None
    assert dca._trading_day_status(date(2027, 10, 4)) is True
    assert dca._trading_day_status(date(2027, 10, 2)) is False


# ── 境内:游标落在休市日不再被连续性守门永远挡住 ───────────────────────────
def _domestic_item(last, freq="daily", day=None):
    plan = {"amount": "100", "freq": freq}
    if day is not None:
        plan["day"] = day
    return {"code": "000001", "name": "境内", "shares": "100", "cost": "1.0", "created": "2024-01-01",
            "history": [{"type": "buy", "date": "2024-01-01", "shares": "100", "nav": "1.0"}],
            "dca": plan, "dca_last": last}


def test_domestic_cursor_on_weekend_proceeds(monkeypatch):
    monkeypatch.setattr(dca, "is_trading_day", _weekday_calendar())
    monkeypatch.setattr(dca, "_is_overnight_fund", lambda item, anchor=None: False)
    # 游标 10-31 是周六;从游标起抓到的最早净值是周一 11-02
    result = dca.compute_planned(_domestic_item("2026-10-31", "monthly", 1),
                                 _nav("2026-11-02", "2026-11-03"), today_str="2026-11-03")
    assert result["gap"] is False
    assert [p["date"] for p in result["planned"]] == ["2026-11-02"]   # 1 号是周日,顺延到周一
    assert result["new_last"] == "2026-11-03"


def test_domestic_gap_still_blocks_when_trading_day_missing(monkeypatch):
    monkeypatch.setattr(dca, "is_trading_day", _weekday_calendar())
    monkeypatch.setattr(dca, "_is_overnight_fund", lambda item, anchor=None: False)
    # 游标周五(交易日)、最早记录下周二:周一的净值缺了 = 抓取不全,照旧不推进
    result = dca.compute_planned(_domestic_item("2026-10-30"), _nav("2026-11-03"), today_str="2026-11-03")
    assert result["gap"] is True and result["new_last"] == "2026-10-30" and result["planned"] == []


def test_domestic_gap_blocks_when_calendar_unknown(monkeypatch):
    monkeypatch.setattr(dca, "is_trading_day", _weekday_calendar(missing_years={2028}))
    monkeypatch.setattr(dca, "_is_overnight_fund", lambda item, anchor=None: False)
    result = dca.compute_planned(_domestic_item("2028-01-01"), _nav("2028-01-03"), today_str="2028-01-03")
    assert result["gap"] is True


# ── 执行链:失败返回非零、一只出错不连累同账户其它基金 ───────────────────────
@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "FUNDS_FILE", tmp_path / "funds.json")
    monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "quant_engine_cache.json")
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    cache_state.READ_CACHE.clear()
    fund_sanitizer.reset_warn_state()
    yield tmp_path
    cache_state.READ_CACHE.clear()
    fund_sanitizer.reset_warn_state()


def _store(rows):
    s = UserStore("alice")
    s.ensure_dirs()
    out = []
    for raw in rows:
        item = dict(raw)
        item.setdefault("total_cost", Decimal(str(item["shares"])) * Decimal(str(item["cost"])))
        out.append(item)
    s.save_funds(out)
    return s


def _rows(s):
    return {r["code"]: r for r in json.loads(s.funds_file.read_text("utf-8"))["funds"]}


def _two_funds():
    base = {"shares": "100", "cost": "3.0000", "created": "2024-01-01",
            "history": [{"type": "buy", "date": "2024-01-01", "shares": "100", "nav": "3.0"}],
            "dca": {"amount": "300", "freq": "daily"}, "dca_last": "2026-05-20"}
    return [{"code": "000001", "name": "会出错", **base}, {"code": "000002", "name": "正常", **base}]


def test_one_fund_exception_rolls_back_only_that_fund(env, monkeypatch, capsys):
    monkeypatch.setattr(dca, "FETCHER", SimpleNamespace(
        get_nav_range=lambda code, start, end: _nav("2026-05-20", "2026-05-21", value="3.1")))
    real_buy = dca.buy_fund

    def flaky_buy(item, **kw):
        if item["code"] == "000001":
            raise RuntimeError("模拟买入异常")
        return real_buy(item, **kw)

    monkeypatch.setattr(dca, "buy_fund", flaky_buy)
    s = _store(_two_funds())
    assert dca._process_user(s, SimpleNamespace(execute=True, code=None, user=None)) == 1
    rows = _rows(s)
    assert rows["000001"]["dca_last"] == "2026-05-20", "出错的基金不推进游标"
    assert [h.get("src") for h in rows["000001"]["history"]] == [None], "出错的基金恢复原样,没有半笔"
    assert D(rows["000001"]["shares"]) == D("100") and D(rows["000002"]["shares"]) > D("100")
    assert rows["000002"]["dca_last"] == "2026-05-21", "同账户其它基金照常落账"
    assert [h.get("src") for h in rows["000002"]["history"]] == [None, "dca"]
    assert "000001 落账失败(RuntimeError)" in capsys.readouterr().out


def test_nav_fetch_failure_returns_nonzero(env, monkeypatch, capsys):
    def boom(code, start, end):
        raise RuntimeError("上游 502")

    monkeypatch.setattr(dca, "FETCHER", SimpleNamespace(get_nav_range=boom))
    s = _store(_two_funds()[:1])
    assert dca._process_user(s, SimpleNamespace(execute=True, code=None, user=None)) == 1
    out = capsys.readouterr().out
    assert "000001" in out and "取净值失败" in out
    assert _rows(s)["000001"]["dca_last"] == "2026-05-20"


def test_incomplete_nav_fetch_counts_as_failure(env, monkeypatch, capsys):
    """Review R1 P1:真实抓取吞掉网络异常返回空列表时,也要记为取净值失败、返回 1。"""
    monkeypatch.setattr(dca, "FETCHER", SimpleNamespace(
        get_nav_range_checked=lambda code, start, end: ([], False)))
    s = _store(_two_funds()[:1])
    assert dca._process_user(s, SimpleNamespace(execute=True, code=None, user=None)) == 1
    assert "取净值失败" in capsys.readouterr().out
    assert dca._process_user(s, SimpleNamespace(execute=False, code=None, user=None)) == 1, "dry-run 同样返回 1"


def test_voided_day_is_never_rebooked(env, monkeypatch):
    """Review R1 P0:网页撤销过的日子,即使游标还没越过,下一轮也不重新补记。"""
    monkeypatch.setattr(dca, "FETCHER", SimpleNamespace(
        get_nav_range=lambda code, start, end: _nav("2026-05-20", "2026-05-21", value="3.1")))
    rows = _two_funds()[:1]
    rows[0]["dca_voided"] = ["2026-05-21"]
    s = _store(rows)
    dca._process_user(s, SimpleNamespace(execute=True, code=None, user=None))
    row = _rows(s)["000001"]
    assert [h.get("src") for h in row["history"]] == [None], "撤销过的 05-21 不再补记"
    assert row["dca_last"] == "2026-05-21"


@pytest.mark.parametrize("state", ["pending_sells", "failed_pending", "history"])
def test_domestic_late_dca_books_all_days_and_checks_only_impacted_sales(env, monkeypatch, state):
    from fastapi import HTTPException
    from core import cost_order
    from web.schemas import FundUpdatePayload
    from web.services import fund_service

    days = ["2026-05-20", "2026-05-21", "2026-05-22"]
    monkeypatch.setattr(dca, "FETCHER", SimpleNamespace(get_nav_range=lambda *a, **k: _nav(*days, value="2")))
    monkeypatch.setattr(dca.purchase_fee, "default_buy_fee", lambda code: {"fee_rate": D("0"), "basis": "test"})
    row = _two_funds()[0]
    row.update(shares="50", cost="1.0000", total_cost="50.00000000", dca={"amount": "200.00", "freq": "daily"})
    row["history"][0]["nav"] = "1.0000"
    if state == "history":
        row["history"].append(dict(type="sell", date=days[2], shares="50", nav="2", pnl="50", cost_seq=1))
    else:
        row[state] = [dict(sell_date=days[2], submitted_at="2026-05-21T15:30:00+08:00",
                           sell_shares="50", old_shares="100", old_cost="1", allocated_cost="50",
                           fee_rate="0", is_clear=False, cost_seq=1)]
    store = _store([row])
    args = SimpleNamespace(execute=False, code=None, user=None)
    assert dca._process_user(store, args) == 0
    assert "cost_review" not in _rows(store)["000001"]
    args.execute = True
    assert dca._process_user(store, args) == 0
    store = UserStore("alice")
    first = _rows(store)["000001"]
    assert first["dca_last"] == days[2]
    assert first["cost_review"] == {"late": [days[1]]}
    assert D(first["shares"]) == 250 and D(first["total_cost"]) == 450
    assert [h["date"] for h in first["history"] if h.get("src") == "dca"] == days[1:]
    if state != "history":
        assert D(first[state][0]["allocated_cost"]) == 50
    else:
        assert D(first["history"][1]["pnl"]) == 50
    history = fund_service.get_fund_history_payload("000001", store)["history"]
    flagged = [r for r in history if r.get("cost_review_pending")]
    assert len(flagged) == 1 and flagged[0]["type"] == "sell" and flagged[0]["date"] == days[2]
    status = cost_order.review_status(first)
    assert dca._process_user(store, args) == 0
    assert _rows(store)["000001"] == first
    monkeypatch.setattr(fund_service, "normalize_fund", lambda *a, **kw: {})
    payload = FundUpdatePayload(expected={"shares": "250", "total_cost": "450"},
                                cost_review_revision=status["revision"])
    fund_service.update_fund_entry("000001", payload, store=store)
    with pytest.raises(HTTPException, match="持仓已在别处变化"):
        fund_service.update_fund_entry("000001", payload, store=store)
    days.append("2026-05-25")
    assert dca._process_user(store, args) == 0
    latest = _rows(store)["000001"]
    assert "cost_review" not in latest and latest["dca_last"] == days[-1]
    assert "dca_accounted" not in latest
    assert [h["date"] for h in latest["history"] if h.get("src") == "dca"] == days[1:]


def test_dca_same_day_sell_does_not_warn_and_manual_buy_is_still_guarded(env, monkeypatch):
    from fastapi import HTTPException

    rows = _two_funds()[:1]
    rows[0]["pending_sells"] = [{"sell_date": "2026-05-21", "sell_shares": "50", "old_cost": "3"}]
    store = _store(rows)
    monkeypatch.setattr(dca, "FETCHER", SimpleNamespace(
        get_nav_range=lambda *a, **k: _nav("2026-05-20", "2026-05-21")))
    assert dca._process_user(store, SimpleNamespace(execute=True, code=None, user=None)) == 0
    row = store.load_funds()[0]
    assert "cost_review" not in row and row["dca_last"] == "2026-05-21"
    with pytest.raises(HTTPException, match="成本"):
        dca.buy_fund(row, "100", "1", 0, "2026-05-20")


@pytest.mark.parametrize("damaged", [None, [], "bad", {}, {"late": "bad"}, {"deferred": [None]}])
def test_invalid_cost_review_only_holds_one_fund(env, monkeypatch, damaged):
    from web.services import api_service

    rows = _two_funds()
    rows[0]["dca"] = {"amount": "300.00", "freq": "daily"}
    rows[0]["cost_review"] = damaged
    store = _store(rows)
    before = _rows(store)["000001"]
    monkeypatch.setattr(dca, "FETCHER", SimpleNamespace(
        get_nav_range=lambda *a, **k: _nav("2026-05-20", "2026-05-21", value="3.1")))
    for execute in (False, True):
        assert dca._process_user(store, SimpleNamespace(execute=execute, code=None, user=None)) == 1
    first, other = _rows(store).values()
    assert first == before
    assert other["dca_last"] == "2026-05-21" and len(other["history"]) == 2
    first_view, other_view = api_service.get_watchlist_payload(store)["funds"]
    assert first_view["cost_review_invalid"] is True and "cost_review" not in first_view
    assert not other_view.get("cost_review_invalid")


def test_previous_deferred_dates_resume_without_consuming_later_payments(env, monkeypatch):
    from core import cost_order

    rows = _two_funds()[:1]
    row = rows[0]
    row["cost_review"] = {"deferred": ["2026-05-21", "2026-05-22"]}
    row["pending_sells"] = [{"sell_date": "2026-05-22", "sell_shares": "50", "old_cost": "3"}]
    store = _store(rows)
    days = ["2026-05-20", "2026-05-21", "2026-05-22"]
    monkeypatch.setattr(dca, "FETCHER", SimpleNamespace(get_nav_range=lambda *a, **k: _nav(*days)))
    args = SimpleNamespace(execute=True, code=None, user=None)
    assert dca._process_user(store, args) == 0
    days += ["2026-05-25", "2026-05-26"]
    assert dca._process_user(UserStore("alice"), args) == 0
    saved = _rows(store)["000001"]
    assert saved["dca_last"] == days[-1]
    assert saved["cost_review"] == {"late": ["2026-05-21"]}
    assert [h["date"] for h in saved["history"] if h.get("src") == "dca"] == days[1:]
    cost_order.confirm_review(saved)
    assert "dca_accounted" not in saved
