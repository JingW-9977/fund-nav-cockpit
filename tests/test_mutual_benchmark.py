"""互认业绩基准与估值锚独立，管理员按实际份额核实。"""
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from core import anchor_overrides, hk_mutual, mutual_benchmark
from core.data import FETCHER
from tests.test_hk_mutual_official import CNY, KEY, SIBLING, feed as feed, store as store
from web.schemas import FundCreatePayload, FundUpdatePayload
from web.services import fund_service


def payload(**changes):
    fields = dict(price_anchor="sh000300", total_code="H00300", effective_from="2025-01-06",
                  confirmed=True, expected="")
    return FundUpdatePayload(mutual_benchmark={**fields, **changes})


def register(store, **changes):
    return fund_service.update_fund_entry(CNY, payload(**changes), allow_anchor=True, store=store)["mutual_benchmark"]


@pytest.mark.parametrize("changes", [
    {"confirmed": False}, {"confirmed": 1}, {"price_anchor": "usNDX"}, {"total_code": ""},
    {"effective_from": "2026-02-30"}, {"effective_from": "2100-01-01"}, {"unexpected": 1},
    {"price_anchor": "", "total_code": "", "effective_from": ""},
])
def test_malformed_benchmark_rejected(changes):
    with pytest.raises(ValidationError):
        payload(**changes)


def test_registration_admin_only_before_network_and_mixed_writes_rejected(store, monkeypatch):
    blocked = Mock(side_effect=AssertionError("no network or funds read before authorization"))
    monkeypatch.setattr(FETCHER.mutual_session, "get", blocked)
    monkeypatch.setattr(fund_service, "_load", blocked)
    with pytest.raises(HTTPException) as exc:
        fund_service.update_fund_entry(CNY, payload(), allow_anchor=False, store=store)
    assert exc.value.status_code == 403
    mixed = payload().model_copy(update={"shares": 50})
    with pytest.raises(HTTPException) as exc:
        fund_service.update_fund_entry(CNY, mixed, allow_anchor=True, store=store)
    assert exc.value.status_code == 400
    with pytest.raises(HTTPException) as exc:
        fund_service.update_fund_entry("990001", payload(), allow_anchor=True, store=store)
    assert exc.value.status_code == 400
    blocked.assert_not_called()


def test_verified_total_index_strict_scope_dates_and_stale_forms(store, monkeypatch):
    fund_service.create_fund_entry(FundCreatePayload(code=CNY), store)
    previous = store.funds_file.read_bytes()
    with pytest.raises(HTTPException) as exc:
        register(store, total_code="H00852")
    assert exc.value.status_code == 400
    saved = register(store)
    assert saved["hk_code"] == KEY and saved["revision"]
    assert store.funds_file.read_bytes() == previous
    assert fund_service.get_fund_detail(CNY, store)["fund"]["mutual_benchmark"] == saved
    assert not mutual_benchmark.read(SIBLING)["total_code"]
    with pytest.raises(HTTPException) as exc:
        register(store)
    assert exc.value.status_code == 409
    index = Mock(return_value={"name": "示例全收益", "points": [
        {"date": "2025-01-03", "close": 90}, {"date": "2025-01-06", "close": 100},
        {"date": "2025-01-07", "close": 101}, {"date": "2025-01-08", "close": 102},
    ]})
    monkeypatch.setattr(FETCHER, "get_csi_index_history", index)
    monkeypatch.setattr(anchor_overrides, "get_override", Mock(side_effect=AssertionError("独立于估值锚")))
    chart = fund_service.get_nav_chart_payload(CNY, days=0)
    index.assert_not_called()
    assert chart["benchmark"] is None
    assert chart["summary"]["start_date"] == "2025-01-02"
    assert chart["summary"]["excess_return_pp"] is None
    saved = register(store, effective_from="2025-01-02", expected=saved["revision"])
    # 即使生效日已覆盖，缺少基准起点也不能删掉基金前面的历史。
    assert fund_service.get_nav_chart_payload(CNY, days=0)["benchmark"] is None
    index.return_value["points"].insert(0, {"date": "2025-01-02", "close": 100})
    chart = fund_service.get_nav_chart_payload(CNY, days=0)
    index.assert_called_with("H00300", "2025-01-02", "2025-01-08")
    assert chart["benchmark"]["effective_from"] == "2025-01-02"
    assert chart["benchmark"]["total_return"] is True
    assert chart["summary"]["start_date"] == "2025-01-02"
    assert chart["summary"]["excess_return_pp"] == pytest.approx(-0.655462)
    assert chart["raw_nav_list"][0]["date"] == "2025-01-02"
    assert "reference_difference_pp" not in chart["summary"]
    cleared = register(store, price_anchor="", total_code="", effective_from="", expected=saved["revision"])
    assert not cleared["total_code"] and cleared["revision"] != saved["revision"]
    with pytest.raises(HTTPException) as exc:
        register(store)
    assert exc.value.status_code == 409
    assert register(store, expected=cleared["revision"])["total_code"] == "H00300"


def test_changed_share_and_damaged_registration_never_infer_index(store, monkeypatch):
    fund_service.create_fund_entry(FundCreatePayload(code=CNY), store)
    saved = register(store)
    monkeypatch.setattr(hk_mutual, "local_profile", lambda c: {"hk_code": "9999999999"})
    assert mutual_benchmark.resolve(CNY, FETCHER) == (True, None)
    path = mutual_benchmark._path(CNY)
    path.write_text("{", encoding="utf-8")
    assert fund_service.get_nav_chart_payload(CNY)["benchmark"] is None
    monkeypatch.setattr(hk_mutual, "local_profile", lambda c: {"hk_code": KEY})
    with pytest.raises(HTTPException) as exc:
        register(store, expected=saved["revision"])
    assert exc.value.status_code == 503 and path.read_text() == "{"
