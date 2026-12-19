"""互认份额的行级字段与可信度提示：涨幅待核的原因、主动管理份额的指数近似风险。仅用虚构份额与离线数据。"""
from datetime import date
from decimal import Decimal

import pytest

from core import hk_mutual
from core.engine import official_fetch
from core.valuation import regions
from web import fund_ops
from web.services import api_service, daily_pnl_service

CNY = "968998"
TODAY = date(2025, 2, 28)
D = Decimal

PRICES = {"2025-01-02": "1.2000", "2025-01-03": "1.2000", "2025-01-06": "1.1900", "2025-01-07": "1.2019",
          "2025-01-08": "1.2060"}
SECONDARY = {"2025-01-02": ("1.2000", "1.2000"), "2025-01-03": ("1.2000", "1.2100"),
             "2025-01-06": ("1.1900", "1.2000"), "2025-01-07": ("1.2019", "1.2119"),
             "2025-01-08": ("1.2060", "1.2160")}


def window(values=SECONDARY):
    return {day: (D(nav), None if total is None else D(total)) for day, (nav, total) in values.items()}


def actual(events, secondary=SECONDARY, until=None):
    """走真实的官方记录整理，得到与运行时同形的 actual。"""
    rows = hk_mutual.official_rows(PRICES, events, None if secondary is None else window(secondary))
    if until:
        rows = [row for row in rows if row["FSRQ"] <= until]
    act, _ = official_fetch.parse_official_records(rows, today=TODAY, mutual=True)
    return act


def cache_for(act, anchor=None):
    entry = {"actual": act}
    if anchor:
        entry["strategy"] = {"algo_id": "INDEX", "anchor": anchor, "anchor_source": "manual", "fx_hedged": True}
    return {CNY: entry}


@pytest.mark.parametrize("act, expected", [
    (actual([("2025-01-06", "0.0100")]), None),                          # 已核实
    (actual([], until="2025-01-06"), "dividend"),                       # 两处来源在分红上对不上
    (actual(None), "coverage"),                                         # 主源分红表不可用
    ({**actual(None), "rate_pending": "boundary"}, "coverage"),         # 窗口边界与证据不足同样说明
])
def test_row_says_why_official_rate_is_missing(act, expected):
    fields = fund_ops._mutual_row_fields(CNY, cache_for(act, anchor="hkHSI"))
    assert fields == {"nav_only": False, "daily_ready": True, "official_pending": expected}


def test_price_only_and_unanchored_rows_keep_their_own_flags():
    only, _ = official_fetch.parse_official_records(
        hk_mutual.official_rows(PRICES, None, window())[:1], today=TODAY, mutual=True)
    assert fund_ops._mutual_row_fields(CNY, cache_for(only)) == {
        "nav_only": True, "daily_ready": False, "official_pending": None}
    # 官方记录完整、没登记参照指数：不是涨幅待核，页面另按 daily_ready 说明「参照指数待核」。
    assert fund_ops._mutual_row_fields(CNY, cache_for(actual([("2025-01-06", "0.0100")]))) == {
        "nav_only": False, "daily_ready": False, "official_pending": None}
    # 缺记录、旧缓存同样只算只有单价。
    assert fund_ops._mutual_row_fields(CNY, {}) == {"nav_only": True, "daily_ready": False, "official_pending": None}
    legacy = {key: value for key, value in actual(None).items() if key != "official_source"}
    assert fund_ops._mutual_row_fields(CNY, cache_for(legacy))["official_pending"] is None


def test_ordinary_fund_rows_get_no_mutual_fields():
    assert fund_ops._mutual_row_fields("990001", {"990001": {"actual": {"rate": None, "rate_pending": "coverage"}}}) == {}


def test_valuation_row_carries_same_reason_as_holding_row():
    act = actual([], until="2025-01-06")
    cache = cache_for(act)
    row = {"code": CNY, "name": "示例环球人民币对冲分派", "effective_date": "20250106", "est_rate": None,
           "est_nav": None, "est_source": "官方", "region": "MRF", "actual": act, "confidence": "low",
           "confidence_reason": "香港互认基金 · 参照指数待核实"}
    funds = [{"code": CNY, "name": "示例环球人民币对冲分派", "shares": "0", "cost": "0"}]
    projected, _captures, _ = api_service.project_valuation({"results": [row]}, cache, funds)
    assert projected[0]["official_pending"] == "dividend"
    assert projected[0]["nav_only"] is False and projected[0]["daily_ready"] is False
    assert projected[0]["official_pending"] == fund_ops._mutual_row_fields(CNY, cache)["official_pending"]


# ── 主动管理份额的指数近似风险 ──────────────────────────────────────────────

def test_active_mutual_share_counts_as_active_cross_border():
    assert regions.is_active_qdii("MRF", "示例环球股票人民币对冲分派")
    assert not regions.is_active_qdii("MRF", "示例恒生指数人民币累算")      # 被动产品不标主动风险
    assert not regions.is_active_qdii("HK", "示例港股精选")                 # 原有口径不变
    assert regions.is_active_qdii("QDII", "示例全球精选")


def test_active_mutual_share_gets_same_daily_pnl_hint_as_active_qdii():
    row = {"region": "MRF", "name": "示例环球股票人民币对冲分派", "fit_mae": 0.6, "error_history_n": 30,
           "est_source": "拟合(海外)"}
    # 同一档风险；互认份额不是 QDII，文案不借用 QDII 的说法。
    assert daily_pnl_service._classify_pnl_confidence(row, True, 1.0) == (
        "medium", "指数近似估值风险(白天估值仅供参考)")
    assert daily_pnl_service._classify_pnl_confidence({**row, "region": "QDII"}, True, 1.0) == (
        "medium", "QDII Alpha 风险(白天估值仅供参考)")
    passive = {**row, "name": "示例恒生指数人民币累算"}
    assert daily_pnl_service._classify_pnl_confidence(passive, True, 1.0) == ("high", "有效盘中估值")


def test_valuation_row_marks_active_mutual_share():
    act = actual([("2025-01-06", "0.0100")])
    row = {"code": CNY, "name": "示例环球股票人民币对冲分派", "effective_date": "20250108", "est_rate": 0.5,
           "est_nav": 1.2, "est_source": "拟合(海外)", "region": "MRF", "actual": act}
    funds = [{"code": CNY, "name": row["name"], "shares": "0", "cost": "0"}]
    projected, _captures, _ = api_service.project_valuation({"results": [row]}, cache_for(act, "hkHSI"), funds)
    assert projected[0]["active_qdii"] is True


@pytest.mark.parametrize("source", ["均值", "记账台·固收"])
def test_mutual_fixed_income_has_no_index_risk_warning(source):
    act = actual([("2025-01-06", "0.0100")])
    cache = cache_for(act)
    cache[CNY]["strategy"] = {"algo_id": "BOND", "anchor": "mutual_mean", "anchor_source": "manual",
                              "mutual_alignment": "joint"}
    row = {"code": CNY, "name": "示例环球债券分派", "effective_date": "20250108", "est_rate": 0.5,
           "est_nav": 1.2, "est_source": source, "region": "MRF", "actual": act,
           "fit_mae": 0.6, "error_history_n": 30}
    funds = [{"code": CNY, "name": row["name"], "shares": "0", "cost": "0"}]
    projected, *_ = api_service.project_valuation({"results": [row]}, cache, funds)
    assert projected[0]["daily_ready"] and not projected[0]["active_qdii"]
    assert "指数近似" not in daily_pnl_service._classify_pnl_confidence(row, True, 1.0)[1]


def test_mutual_share_without_estimate_is_not_flagged_as_index_approximation():
    act = actual([("2025-01-06", "0.0100")])
    row = {"code": CNY, "name": "示例环球股票人民币对冲分派", "effective_date": "20250108", "est_rate": 0.3411,
           "est_nav": None, "est_source": "官方", "region": "MRF", "actual": act}
    funds = [{"code": CNY, "name": row["name"], "shares": "0", "cost": "0"}]
    projected, _captures, _ = api_service.project_valuation({"results": [row]}, cache_for(act), funds)
    assert projected[0]["daily_ready"] is False and projected[0]["active_qdii"] is False
