"""互认账户实收与官方分红、归档、重启、份额资料及入账日分离。"""
from copy import deepcopy
from datetime import date, datetime, timedelta
from decimal import Decimal as D

import pytest

from core import config, hk_mutual, mutual_cash
from core.disclosure_timing import CN
from web import fund_ops
from web.services import api_service, disclosure_preview_service


CODE = "968997"
ROW = {"FCODE": CODE, "HKFCODE": "1000000001"}
FIRST, NEXT, LAST = "2026-06-29", "2026-06-30", "2026-07-02"


def official(paid="0", state="verified"):
    return dict(date=LAST, nav="1.20", rate=0, official_source="hk_mutual", mutual_days={
        FIRST: dict(nav="1", state="boundary"),
        NEXT: dict(nav="1.10", base_date=FIRST, base_nav="1", state="verified", dividend=paid),
        LAST: dict(nav="1.20", base_date=NEXT, base_nav="1.10", state=state, dividend="0"),
    })


def entry():
    return dict(code=CODE, name="示例人民币分派", created=FIRST, shares="100", cost="1", total_cost="100")


def project(act, row):
    return fund_ops.normalize_fund(row, {CODE: {"actual": act}})


def test_verified_zero_carries_cash_without_writing_user_confirmation():
    row = {**entry(), "cash_dividend": "1.25", "cash_dividend_date": NEXT}
    original = deepcopy(row)
    value = project(official("0.015"), row)
    assert value["pnl_rate"] == pytest.approx(21.25)
    assert value["cash_dividend_counted_date"] == LAST and value["cash_dividend_date"] == NEXT
    assert value["mutual_cash"]["gross"] == D("1.5")
    assert value["mutual_cash"]["difference"] == D("-0.25")
    assert value["mutual_cash"]["last_ex_date"] == NEXT
    assert row == original
    assert project(official(), entry())["pnl_rate"] == pytest.approx(20)
    assert project(official(), entry())["pnl_method"] == "cost_based"


def test_receipt_and_late_correction_never_turn_announcements_into_cash():
    act = official("0.01234")
    row = entry()
    pending = project(act, row)
    assert pending["pnl_method"] == "unavailable"
    assert pending["mutual_cash"]["status"] == "receipt_pending"
    assert pending["mutual_cash"]["gross"] == D("1.234")
    row.update(cash_dividend="1.12", cash_dividend_date=LAST)
    assert project(act, row)["pnl_rate"] == pytest.approx(21.12)
    act["mutual_days"][NEXT]["dividend"] = "0.027"
    assert project(act, row)["pnl_rate"] == pytest.approx(21.12)
    assert project(act, row)["mutual_cash"]["difference"] == D("-1.58")
    row.update(cash_dividend="0", cash_dividend_date=FIRST)
    assert project(act, row)["pnl_method"] == "unavailable"


@pytest.mark.parametrize("change", [dict(state="coverage"), dict(state="dividend", reported_dividend="1"),
                                     dict(base_nav="2"), dict(nav="2"), dict(dividend="-1"),
                                     dict(dividend="NaN"), dict(base_date=FIRST, base_nav="1")])
def test_only_complete_verified_series_can_extend(change):
    act = official()
    act["mutual_days"][LAST].update(change)
    row = {**entry(), "cash_dividend": "1.25", "cash_dividend_date": FIRST}
    assert project(act, row)["pnl_method"] == "unavailable"


def test_old_no_dividend_evidence_survives_process_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(hk_mutual, "local_profile", lambda _: {"hk_code": ROW["HKFCODE"]})
    days = {NEXT: ["1.10", FIRST, "1", "0"], LAST: ["1.20", NEXT, "1.10", "0"]}
    kept = {LAST: days[LAST]}
    archived = mutual_cash.archive_before(ROW, {}, {}, days, kept, {LAST: "1.20"}, [])
    assert archived == {NEXT: days[NEXT]}
    path = hk_mutual._evidence_path(ROW)
    path.parent.mkdir(parents=True, exist_ok=True)
    snap = {"ts": 1, "seq": 0, "code": CODE, "key": ROW["HKFCODE"], "days": kept, "cash_archive": archived}
    config.save_json_file(path, snap, mode=0o600)
    act = official()
    act["mutual_days"] = {NEXT: dict(nav="1.10", state="boundary"), LAST: act["mutual_days"][LAST]}
    assert mutual_cash.amounts_since(CODE, act, FIRST) == {LAST: D(0), NEXT: D(0)}
    with monkeypatch.context() as patch:
        patch.setattr(hk_mutual, "dividends", lambda *_, **kw: [(FIRST, NEXT, LAST, "0.0100")])
        assert mutual_cash.amounts_since(CODE, act, FIRST) is None
    # 副源文件先写成功，持久化新证据后断电，较旧的主文件不得复活旧结论。
    config.save_json_file(hk_mutual._secondary_path(ROW), {**snap, "ts": 2, "cash_archive": {}}, mode=0o600)
    assert mutual_cash.amounts_since(CODE, act, FIRST) is None
    assert not mutual_cash.archive_before(ROW, snap, {}, days, kept, {LAST: "1.20"}, [(NEXT, "0.1")])


def test_mutual_booking_hk_holiday_and_actual_pending_do_not_count_zero():
    act = official(state="coverage")
    strat = {"anchor": "usNDX", "algo_id": "INDEX", "fx_hedged": True, "anchor_source": "manual"}
    cache = {CODE: {"actual": act, "strategy": strat}}
    position = {"code": CODE, "preview_nav_date": LAST, "preview_daily_pnl": D("20"), "preview_kind": "live"}
    def preview(now, lag=0):
        return disclosure_preview_service.build_preview(
            [entry()], [position], cache, {}, {}, {}, {CODE: {"lag": lag, "status": "identified"}},
            datetime.fromisoformat(now).replace(tzinfo=CN), "20260702", D("100"))
    assert preview(LAST)["amount"] is None
    assert position["booking_preview"]["reason"] == "official_pending"
    assert preview("2026-07-01")["amount"] == 0
    assert position["booking_preview"]["kind"] == "closed"
    act["date"] = NEXT
    act["mutual_days"].pop(LAST)
    assert preview("2026-07-03", 1)["amount"] == D("20")
    assert position["booking_preview"]["target_nav_date"] == LAST


def test_real_rollover_keeps_cash_evidence_beyond_short_window(tmp_path, monkeypatch):
    from core.engine import official_fetch
    from core.valuation.regions import is_mutual_dealing_day

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(hk_mutual, "local_profile", lambda _: {"hk_code": ROW["HKFCODE"]})
    monkeypatch.setattr("core.mutual_identity.today_bjt", lambda: date(2026, 12, 30))
    candidate = date(2026, 1, 5)
    days = []
    while len(days) < 75:
        if is_mutual_dealing_day(candidate):
            days.append(candidate.isoformat())
        candidate += timedelta(days=1)
    for n in range(21, len(days) + 1):
        prices = dict.fromkeys(days[n-21:n], "1.0000")
        secondary = dict.fromkeys(prices, (D("1"), D("1")))
        previous = hk_mutual._update_evidence(ROW, prices, [], secondary, hk_mutual._begin_fetch(ROW))
    rows = hk_mutual.official_rows(prices, [], secondary, previous)
    act, _ = official_fetch.parse_official_records(rows, today=candidate, mutual=True)
    span = mutual_cash.amounts_since(CODE, act, days[1])
    assert span and len(span) == 73 and not any(span.values())
    snapshot = hk_mutual._snapshot(hk_mutual._evidence_path(ROW))
    assert len(snapshot["days"]) == 60 and len(snapshot["cash_archive"]) == 13
    assert mutual_cash.archive_before(ROW, snapshot, {}, {}, {}, prices, None) == snapshot["cash_archive"]


def test_announcement_is_not_a_receipt(monkeypatch):
    monkeypatch.setattr(hk_mutual, "local_profile", lambda _: {"hk_code": ROW["HKFCODE"]})
    monkeypatch.setattr(hk_mutual, "dividends", lambda *_, **kw: [(FIRST, NEXT, LAST, "0.0100")])
    result = project(official("0.01"), entry())
    assert result["mutual_cash"]["announcement"] == {"registered": FIRST, "issued": LAST, "per_unit": "0.0100"}
    assert result["pnl_method"] == "unavailable"
    assert mutual_cash.announcement(CODE, NEXT, D("0.02")) is None


def test_profile_uses_effective_hedge_only_after_verified_registration(monkeypatch):
    profile = dict(hk_code=ROW["HKFCODE"], currency="CNY", hedge="unknown", payout="distribution")
    monkeypatch.setattr(hk_mutual, "local_profile", lambda _: profile)
    strategy = dict(anchor="usNDX", algo_id="INDEX", anchor_source="manual", fx_hedged=True)
    result = api_service._mutual_profile_fields(CODE, {CODE: {"strategy": strategy}})
    assert result["mutual_profile"]["fx_hedged"] is True
    assert result["mutual_profile"]["hk_code"] == ROW["HKFCODE"]
    assert "anchor" not in profile
    assert api_service._mutual_profile_fields("990001", {}) == {}
    strategy.pop("fx_hedged")
    assert "anchor" not in api_service._mutual_profile_fields(CODE, {CODE: {"strategy": strategy}})["mutual_profile"]
