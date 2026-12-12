"""v1.15.3(11-10 审查 P2):定投自动记账的核对与撤销。"""
import json
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from core import config, dca_records, fund_sanitizer
from core.user_store import UserStore
from web import cache_state
from web.services import fund_service


def _item(**over):
    base = {
        "code": "000001", "name": "测试", "shares": Decimal("200"), "cost": Decimal("1.0500"),
        "total_cost": Decimal("210.00"), "created": "2024-01-01",
        "history": [
            {"type": "buy", "date": "2024-01-01", "shares": "100", "nav": "1.0", "src": "opening"},
            {"type": "buy", "date": "2026-11-12", "shares": "100", "nav": "1.1", "fee_rate": "0", "src": "dca"},
        ],
    }
    base.update(over)
    return base


def test_status_marks_only_dca_rows():
    assert dca_records.dca_status({"type": "buy", "src": "dca"}) == "unchecked"
    assert dca_records.dca_status({"type": "buy", "src": "dca", "dca_checked": "2026-11-13"}) == "checked"
    assert dca_records.dca_status({"src": "dca_prediction", "buy_amount": "100"}) == "unchecked"
    assert dca_records.dca_status({"type": "buy", "src": "opening"}) is None
    assert dca_records.dca_status({"type": "sell", "src": "dca"}) is None


def test_mark_checked_and_unknown_day():
    item = _item()
    assert dca_records.mark_checked(item, "2026-11-12", "2026-11-13") == 1
    assert item["history"][1]["dca_checked"] == "2026-11-13"
    with pytest.raises(dca_records.DcaRecordError) as ei:
        dca_records.mark_checked(item, "2026-11-11", "2026-11-13")
    assert ei.value.status == 404


def test_void_latest_settled_dca_buy_reverses_shares_and_cost():
    item = _item()
    result = dca_records.void(item, "2026-11-12")
    assert result["kind"] == "settled" and result["shares"] == Decimal("100")
    assert item["shares"] == Decimal("100")
    assert item["total_cost"] == Decimal("100.00000000")
    assert [h["src"] for h in item["history"]] == ["opening"]


def test_void_refused_when_later_trade_or_sell_exists():
    later = _item()
    later["history"].append({"type": "buy", "date": "2026-11-13", "shares": "10", "nav": "1.2"})
    with pytest.raises(dca_records.DcaRecordError, match="之后或同一天还有别的交易"):
        dca_records.void(later, "2026-11-12")
    sold = _item(pending_sells=[{"sell_shares": "10", "sell_date": "2026-11-13"}])
    with pytest.raises(dca_records.DcaRecordError, match="已有卖出"):
        dca_records.void(sold, "2026-11-12")
    assert sold["shares"] == Decimal("200") and len(sold["history"]) == 2, "拒绝时不做半截"


def test_void_pending_prediction_removes_only_the_queue_entry():
    item = _item(pending_buys=[{"buy_date": "2026-11-13", "buy_amount": "300", "src": "dca_prediction"},
                               {"buy_date": "2026-11-13", "buy_amount": "50"}])
    result = dca_records.void(item, "2026-11-13")
    assert result["kind"] == "pending"
    assert item["pending_buys"] == [{"buy_date": "2026-11-13", "buy_amount": "50"}]
    assert item["shares"] == Decimal("200") and item["total_cost"] == Decimal("210.00")


def test_void_rejects_inconsistent_aggregate():
    item = _item(shares=Decimal("50"))     # 之后手动调过持仓,份额已经少于这笔
    with pytest.raises(dca_records.DcaRecordError, match="对不上"):
        dca_records.void(item, "2026-11-12")


# ── Review R1:严格校验、按实际扣款减回、来源字段类型 ──────────────────────
@pytest.mark.parametrize("over", [
    {"pending_sells": {"x": 1}},                       # 容器不是列表
    {"failed_pending": "坏"},
    {"pending_sell": "坏"},                             # 旧单值在途卖出(哪怕不是对象)
    {"pending_sells": ["不是对象"]},                     # 在途卖出条目不是对象
])
def test_void_refuses_when_sells_cannot_be_ruled_out(over):
    item = _item(**over)
    with pytest.raises(dca_records.DcaRecordError):
        dca_records.void(item, "2026-11-12")
    assert item["shares"] == Decimal("200") and len(item["history"]) == 2


@pytest.mark.parametrize("fee", ["bad", "NaN", True, "1.5", None])
def test_void_refuses_unreadable_fee(fee):
    item = _item()
    item["history"][1]["fee_rate"] = fee
    with pytest.raises(dca_records.DcaRecordError, match="读不懂"):
        dca_records.void(item, "2026-11-12")


def test_void_refuses_unreadable_history_dates_or_rows():
    item = _item()
    item["history"].append({"type": "buy", "date": "坏日期", "shares": "1", "nav": "1"})
    with pytest.raises(dca_records.DcaRecordError, match="读不懂"):
        dca_records.void(item, "2026-11-12")
    item = _item()
    item["history"].insert(0, "不是对象")
    with pytest.raises(dca_records.DcaRecordError, match="读不懂"):
        dca_records.void(item, "2026-11-12")


def test_void_settled_prediction_uses_recorded_amount_and_zeroes_rounding():
    """唯一一笔:100 元 @ 15、费率 0.0016 → 6.66 份;按记下的扣款 100 元精确减回,减到零份额时成本归零。"""
    item = {"code": "000001", "name": "x", "shares": Decimal("6.66"), "cost": Decimal("15.0150"),
            "total_cost": Decimal("100.00"), "history": [
                {"type": "buy", "date": "2026-11-12", "shares": "6.66", "nav": "15", "fee_rate": "0.0016",
                 "src": "dca_prediction", "amount": "100.00"}]}
    result = dca_records.void(item, "2026-11-12")
    assert result["cost"] == Decimal("100.00") and item["shares"] == Decimal("0") and item["total_cost"] == Decimal("0")
    # 旧流水没记 amount:按份额倒推差几分钱,减到零份额时也归零而不是拒绝
    legacy = {"code": "000001", "name": "x", "shares": Decimal("6.66"), "cost": Decimal("15.0150"),
              "total_cost": Decimal("100.00"), "history": [
                  {"type": "buy", "date": "2026-11-12", "shares": "6.66", "nav": "15", "fee_rate": "0.0016",
                   "src": "dca_prediction"}]}
    dca_records.void(legacy, "2026-11-12")
    assert legacy["shares"] == Decimal("0") and legacy["total_cost"] == Decimal("0")


def test_void_remembers_day_and_src_types_are_safe():
    item = _item()
    dca_records.void(item, "2026-11-12")
    assert dca_records.voided_days(item) == ({"2026-11-12"}, True)
    assert dca_records.dca_status({"type": "buy", "src": []}) is None
    assert dca_records.dca_status({"type": "buy", "src": {"a": 1}}) is None
    assert dca_records.voided_days({"dca_voided": "坏"}) == (set(), False)


# ── 服务层:锁内读改写落盘、交易记录投影 ─────────────────────────────────
@pytest.fixture
def store(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    cache_state.READ_CACHE.clear()
    fund_sanitizer.reset_warn_state()
    s = UserStore("alice")
    s.ensure_dirs()
    row = json.loads(json.dumps(_item(), default=str))
    with s.lock:
        s.save_funds([row])
    yield s
    cache_state.READ_CACHE.clear()


def test_service_check_then_void_round_trip(store):
    history = fund_service.get_fund_history_payload("000001", store)["history"]
    dca_row = next(h for h in history if h.get("src") == "dca")
    assert dca_row["dca_status"] == "unchecked"
    fund_service.check_dca_record_entry("000001", SimpleNamespace(date="2026-11-12"), store)
    history = fund_service.get_fund_history_payload("000001", store)["history"]
    assert next(h for h in history if h.get("src") == "dca")["dca_status"] == "checked"
    out = fund_service.void_dca_record_entry("000001", SimpleNamespace(date="2026-11-12"), store)
    assert out["kind"] == "settled" and "份额减回 100" in out["message"]
    on_disk = json.loads(store.funds_file.read_text("utf-8"))["funds"][0]
    assert Decimal(str(on_disk["shares"])) == Decimal("100")
    assert all(h.get("src") != "dca" for h in on_disk["history"])


def test_service_maps_refusal_to_http(store):
    with pytest.raises(HTTPException) as ei:
        fund_service.void_dca_record_entry("000001", SimpleNamespace(date="2026-11-01"), store)
    assert ei.value.status_code == 404
    with pytest.raises(HTTPException) as ei:
        fund_service.check_dca_record_entry("000001", SimpleNamespace(date="不是日期"), store)
    assert ei.value.status_code == 400


# ── Review R2 ─────────────────────────────────────────────────────────────
def test_void_records_applied_date_too():
    item = _item()
    item["history"][1]["applied_date"] = "2026-11-11"     # 原定 11-11 顺延到 11-12 成交
    dca_records.void(item, "2026-11-12")
    assert dca_records.voided_days(item) == ({"2026-11-11", "2026-11-12"}, True)


def test_void_rejects_dirty_decimal_fee_from_loader():
    from core.money import DirtyDecimal
    item = _item()
    item["history"][1]["fee_rate"] = DirtyDecimal("0")
    with pytest.raises(dca_records.DcaRecordError, match="读不懂"):
        dca_records.void(item, "2026-11-12")


@pytest.mark.parametrize("bad", [None, "坏", ["2026-11-01", "坏日期"]])
def test_void_refuses_unreadable_voided_record_without_touching(bad):
    item = _item(dca_voided=bad)
    with pytest.raises(dca_records.DcaRecordError, match="dca_voided"):
        dca_records.void(item, "2026-11-12")
    assert item["dca_voided"] == bad and len(item["history"]) == 2


def test_voided_days_only_pruned_after_cursor_passes():
    item = _item(dca_last="2026-11-05", dca_voided=[f"2026-10-{d:02d}" for d in range(1, 31)] + ["2026-11-10"])
    dca_records.void(item, "2026-11-12")
    assert item["dca_voided"] == ["2026-11-10", "2026-11-12"], "游标(11-05)之前的才删,之后的全留"
    no_cursor = _item(dca_voided=["2026-01-01"])
    dca_records.void(no_cursor, "2026-11-12")
    assert no_cursor["dca_voided"] == ["2026-01-01", "2026-11-12"], "游标读不出时一个都不删"


def test_exact_amount_path_does_not_absorb_cost_gap():
    """记了扣款金额的流水撤销到零份额时,总成本对不上(差 500)就拒绝,不靠容差抹掉。"""
    item = {"code": "000001", "name": "x", "shares": Decimal("6666.67"), "cost": Decimal("15.0750"),
            "total_cost": Decimal("100500.00"), "history": [
                {"type": "buy", "date": "2026-11-12", "shares": "6666.67", "nav": "15", "fee_rate": "0.0016",
                 "src": "dca_prediction", "amount": "100000.00"}]}
    with pytest.raises(dca_records.DcaRecordError, match="对不上"):
        dca_records.void(item, "2026-11-12")


# ── Review R3 ─────────────────────────────────────────────────────────────
def test_future_or_invalid_cursor_never_prunes_voided_days():
    for cursor in ("2099-01-01", "坏", "  "):
        item = _item(dca_last=cursor, dca_voided=["2026-10-01"])
        dca_records.void(item, "2026-11-12", today="2026-11-13")
        assert item["dca_voided"] == ["2026-10-01", "2026-11-12"], cursor


def test_unreadable_applied_date_refuses_void():
    item = _item()
    item["history"][1]["applied_date"] = "原定某天"
    with pytest.raises(dca_records.DcaRecordError, match="原定扣款日"):
        dca_records.void(item, "2026-11-12", today="2026-11-13")
    assert len(item["history"]) == 2 and "dca_voided" not in item


@pytest.mark.parametrize("field", ["pending_buys", "failed_pending_buys"])
def test_void_protects_landing_while_earlier_prediction_exists(field):
    from core.engine.monitor import LiveMonitorEngine

    older = {"src": "dca_prediction", "buy_date": "2026-10-06", "buy_amount": "100", "fee_rate": "0"}
    current = dict(older, buy_date="2026-10-08")
    item = _item(dca_last="2026-10-12", pending_buys=[current])
    item.setdefault(field, []).append(older)
    dca_records.void(item, "2026-10-08", today="2026-10-12")
    assert item["dca_voided"] == ["2026-10-08"]
    row = json.loads(json.dumps(item, default=str))
    row["pending_buys"] += row.pop("failed_pending_buys", [])
    cache = {"000001": {"actual": {"date": "2026-10-12", "nav": "1.1"}}}
    exact = {("000001", "20261006"): ("20261008", Decimal("1"))}
    before = row["history"][:]
    drops = []
    assert LiveMonitorEngine()._settle_pending_buys([row], cache, exact, dropped=drops) == ([], True)
    assert row["history"] == before and drops == [older] and "pending_buys" not in row
    assert LiveMonitorEngine()._settle_pending_buys([row], cache, exact) == ([], False)


def test_invalid_exclusions_hold_only_predictions_and_manual_buy_can_settle():
    from core.engine.monitor import LiveMonitorEngine

    manual = {"buy_date": "2026-10-08", "buy_amount": "100", "fee_rate": "0"}
    pred = dict(manual, src="dca_prediction")
    row = _item(pending_buys=[pred, manual], dca_voided=["坏日期"])
    cache = {"000001": {"actual": {"date": "2026-10-08", "nav": "1"}}}
    msgs, dirty = LiveMonitorEngine()._settle_pending_buys([row], cache)
    assert dirty and len(msgs) == 1 and row["pending_buys"] == [pred]
    assert row["shares"] == 300 and "retry_count" not in pred
