"""互认白天估值、闭市回显、真实分片缓存重启与学习日期的联合回归。"""
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from core import config, hk_mutual, quant_cache_store
from core.engine import monitor
from core.timeutil import BJT
from core.valuation import fx_quality, mutual_sessions as ms
from web.services.daily_pnl_service import echo_valuation_override

CODE = "968997"


def _entry(anchor, day, *, hedged=True):
    strategy = {"anchor": anchor, "algo_id": "BOND" if anchor == ms.MEAN else "INDEX",
                "desc": "示例", "anchor_source": "manual"}
    if anchor.startswith("hk"):
        strategy["fx_hedged"] = hedged
    else:
        strategy["mutual_alignment"] = ms.JOINT
    return {"strategy": strategy, "actual": {
        "official_source": "hk_mutual", "date": day, "nav": "1.0000", "rate": 0,
        "dividend": "0", "base_nav": "1.0000", "base_date": ms.preceding_joint(day).isoformat(),
    }}


def _run(monkeypatch, cache, day, *, pct=1, fx=None, stamp="1610"):
    now = datetime.strptime(day + "1630", "%Y%m%d%H%M").replace(tzinfo=BJT)
    monkeypatch.setattr(monitor, "_now_bjt", lambda: now)
    monkeypatch.setattr(monitor, "today_bjt", lambda: now.date())
    monkeypatch.setattr("core.mutual_identity.today_bjt", lambda: now.date())
    monkeypatch.setattr(fx_quality, "time", SimpleNamespace(time=now.timestamp))
    anchor = cache[CODE]["strategy"]["anchor"]
    prices = {anchor: {"date": day, "change_pct": pct, "time": stamp, "volume": 1}}
    fx_rates = {} if fx is None else {"HKDCNH": {"change_pct": fx, "ts": now.timestamp()}}
    return monitor.LiveMonitorEngine().estimate_one(CODE, "示例", cache, prices=prices,
        bond_avg={CODE: pct} if anchor == ms.MEAN else {}, max_price_date=day,
        is_overseas_keys=set(), fx_rates=fx_rates)


@pytest.mark.parametrize("hedged", [True, False])
def test_hk_uses_all_sessions_without_single_session_warning(monkeypatch, hedged):
    cache = {CODE: _entry("hkHSI", "2026-09-30", hedged=hedged)}
    sessions = ms.market_sessions("20261008", "hk")
    assert len(sessions) > 1
    if not hedged:
        _run(monkeypatch, cache, sessions[0])
        assert not cache[CODE].get(ms.QUOTES_KEY)
    for day in sessions:
        value = _run(monkeypatch, cache, day, fx=0.1)
    assert value.est_rate == pytest.approx(((1.01 if hedged else 1.011) ** len(sessions) - 1) * 100, abs=.0001)
    assert value.confidence_reason != monitor._HK_MULTI_SESSION_REASON
    assert monitor.LiveMonitorEngine._multi_session_gate_reasons(CODE, "", day, "hkHSI") == ("multi_session_target",)
    assert monitor.LiveMonitorEngine._hk_multi_session_note("hkHSI", day) == monitor._HK_MULTI_SESSION_REASON


def test_extra_close_survives_cache_commit_and_stale_writer(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "quant_engine_cache.json")
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    config.save_cache({CODE: _entry("sh000300", "2026-12-24")})
    stale = config.load_cache_view([CODE])
    current = config.load_cache_view([CODE])
    _run(monkeypatch, current, "20261225", pct=2, stamp="1500")
    assert current[CODE].get(ms.QUOTES_KEY), current[CODE]
    assert config.save_cache(current) == set()
    assert config.load_cache_view([CODE])[CODE].get(ms.QUOTES_KEY)
    stale[CODE]["actual_ts"] = 42
    assert config.save_cache(stale) == {CODE}
    quant_cache_store._memo.clear()
    reloaded = config.load_cache_view([CODE])
    assert reloaded[CODE][ms.QUOTES_KEY]["20261225"]["rate"] == 2
    value = _run(monkeypatch, reloaded, "20261228", pct=-1, stamp="1500")
    assert value.est_rate == pytest.approx(.98)
    assert config.save_cache(reloaded) == set()
    assert config.load_cache_view([CODE])[CODE]["pending_estimates"]["20261228"]["display_rate"] == .98


@pytest.mark.parametrize("anchor", ["sh000300", "hkHSI", ms.MEAN])
def test_weekend_echo_never_rewrites_prediction_or_overrides_newer_nav(monkeypatch, anchor):
    entry = _entry(anchor, "2026-11-12")
    _run(monkeypatch, {CODE: entry}, "20261113", pct=1.25)
    previous = deepcopy(entry)
    row = {"code": CODE, "est_source": "官方", "anchor_code": anchor, "is_today_real": False}
    for day in ("20261114", "20261115", "20261116"):
        echo = echo_valuation_override(entry, row, day)
        assert echo["est_rate"] == 1.25 and echo["est_nav"] == Decimal("1.0125")
        assert not echo["is_today_real"] and echo["effective_date"] == "2026-11-13"
    assert entry == previous
    assert not echo_valuation_override(entry, row, "20261117")
    assert not echo_valuation_override(entry, {**row, "no_estimate": True}, "20261114")
    assert not echo_valuation_override(entry, {**row, "is_today_real": True}, "20261114")
    entry["actual"]["date"] = "2026-11-11"
    assert echo_valuation_override(entry, row, "20261114")["est_nav"] is None
    entry["actual"]["date"] = "2026-11-13"
    assert not echo_valuation_override(entry, row, "20261114")


def test_intraday_is_not_a_close_and_unknown_strategy_stays_unverified(monkeypatch):
    entry = _entry("hkHSI", "2026-11-12")
    _run(monkeypatch, {CODE: entry}, "20261113", stamp="1310")
    assert not echo_valuation_override(entry, {"code": CODE, "est_source": "官方"}, "20261114")
    del entry["strategy"]["algo_id"]
    monkeypatch.setattr(hk_mutual, "local_profile", lambda code: None)
    before = deepcopy(entry)
    monitor.LiveMonitorEngine()._init_mutual_strategy(CODE, {}, {CODE: entry}, {CODE: {"anchor": "hkHSI"}})
    assert entry == before and not hk_mutual.strategy_ready(entry["strategy"])


def test_mean_after_hk_holiday_still_pairs(monkeypatch):
    entry = _entry(ms.MEAN, "2026-12-24")
    _run(monkeypatch, {CODE: entry}, "20261228", pct=.5)
    assert ms.learning_gate("20261228", "mean") is None
    assert ms.learning_gate("20261225", "mean")
    assert date.fromisoformat("20261228") == ms.preceding_joint("20261229")
    assert "20261228" in entry.get("pending_estimates", {}), entry
    entry["actual"].update(date="2026-12-28", base_date="2026-12-24", rate=1, nav="1.0100")
    _run(monkeypatch, {CODE: entry}, "20261228")
    assert entry.get("error_history"), entry
    assert any(r["date"].replace("-", "") == "20261228" for r in entry["error_history"])
