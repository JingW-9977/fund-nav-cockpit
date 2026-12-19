"""月报身份校验、缺行情和错误报告期。只用虚构份额与披露。"""
from types import SimpleNamespace

import pytest

from core import hk_mutual, mutual_holdings as reports
from core.data import FETCHER


CODE = "968999"
KEY = "1000000001"
DAY = "2025-04-30"


def record(**overrides):
    return {**dict(ITEMNAME="示例公司", ENDDATE=DAY, PCTNV="5.21", HKFCODE=KEY), **overrides}


def test_report_fetches_latest_identity_checked_month(monkeypatch):
    calls = []

    def get(url, **kw):
        calls.append(url)
        assert url.endswith(CODE) and not kw["allow_redirects"]
        html = b'<select id="compareTargetSel"><option value="2025-03-28"><option value="2025-04-30"></select>'
        return SimpleNamespace(status_code=200, content=html)

    def fetch(_session, params):
        assert params == dict(m="MethodJJZH", hkfcode=KEY, action=1, date=DAY, pageindex=0, pagesize=10)
        return [record(), record(ITEMNAME="另一家", PCTNV="NaN")], 2

    monkeypatch.setattr(FETCHER, "_holdings_cache", {})
    monkeypatch.setattr(FETCHER, "mutual_session", SimpleNamespace(get=get))
    monkeypatch.setattr(hk_mutual, "catalog", lambda _: {CODE: {"HKFCODE": KEY}})
    monkeypatch.setattr(hk_mutual, "_fetch", fetch)
    for _ in range(2):
        result = FETCHER.get_fund_holdings_fresh(CODE)
        assert result["report_date"] == DAY and result["parsed_count"] == 1 and result["source_count"] == 2
        stock, = result["stocks"]
        assert stock["position_pct"] == 5.21 and stock["code"] == ""
        assert stock.get("quote_code") is None and stock.get("change_today") is None
    assert len(calls) == 1


@pytest.mark.parametrize("items", [[record(HKFCODE="1000000002")], [record(ENDDATE="2025-03-31")],
                                    [record(), record()], []])
def test_foreign_or_incomplete_batch_is_unavailable(items):
    with pytest.raises(ValueError):
        reports._monthly_batch(items, len(items), KEY, DAY)


def test_missing_month_does_not_fall_back_to_domestic(monkeypatch):
    monkeypatch.setattr(hk_mutual, "catalog", lambda _: {CODE: {"HKFCODE": KEY}})
    monkeypatch.setattr(FETCHER, "_holdings_cache", {})
    monkeypatch.setattr(FETCHER, "mutual_session", SimpleNamespace(
        get=lambda *_a, **_kw: SimpleNamespace(status_code=200, content=b"<html></html>")))
    assert FETCHER.get_fund_holdings_fresh(CODE)["fetch_status"] == "unavailable"
