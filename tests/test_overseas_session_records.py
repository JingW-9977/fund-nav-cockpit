"""monitor 接入海外分场记录(docs/LOGIC.md §十.11)。

锁住:
① 真外盘 us 锚 fit 路径按美东 session 日在目标槽内写 `sessions[session_date]`,同一净值日的
  多场(中国长假)各占一条、互不覆盖 —— 这就是 T1 反例「同一净值日不同场次覆盖」的修复面;
② 同一场再次估值只更新同一条(幂等),phase 随钟 inflight → closed;
③ CN 上市 ETF 代理锚不产生美股场次;GSZ/混合 路径整槽替换时旧场次原样搬运;
④ display 章与产生它的 raw 成对:正常轮盖到本轮那一场;隔夜 carry 回放轮不盖(旧展示值不
  配新 raw);跨日休市保留上一交易日的展示;
⑤ 官净配对 pop 槽后 sessions 一并消失(既有确认清理机制不变)。
"""
import time
from copy import deepcopy
from datetime import datetime
from unittest.mock import patch

import pytest

from core.engine.monitor import LiveMonitorEngine
from core.valuation import candidates
from core.valuation.constants import _DISPLAY_POLICY_VERSION
from core.valuation import overseas_sessions as osx
from tests.valuation_fixtures import fx_at_session

FX = {"USDCNH": {"ts": time.time(), "change_pct": 0.2}}
CODE = "016452"
NAME = "南方纳斯达克100指数发起(QDII)A"


def _cache(anchor="usIXIC", act_date="2026-09-29", entry_extra=None):
    entry = {
        "strategy": {"algo_id": "INDEX", "anchor": anchor, "desc": "纳指跟踪"},
        "actual": {"rate": 0.0, "nav": 1.5, "base_nav": 1.5, "date": act_date},
        "deviation": {"fit_mae": 0.2},
    }
    if entry_extra:
        entry.update(entry_extra)
    return {CODE: entry}


def _frozen(bjt):
    return patch("core.engine.monitor._now_bjt", return_value=datetime.strptime(bjt, "%Y-%m-%d %H:%M"))


def _run(eng, cache, *, session, change_pct, bjt, anchor="usIXIC", quote_time="1600",
         max_price_date=None, traded_today=True):
    """traded_today:替代真实美东钟的 _anchor_traded_today 判定(True=正常交易日,
    False=整日休市归零),否则测试会随真实日期漂移。"""
    prices = {anchor: {"date": session, "change_pct": change_pct, "time": quote_time, "volume": 1}}
    fx = {"HKDCNH": FX["USDCNH"]} if anchor.startswith("hk") else FX
    with fx_at_session(fx, session) as aligned_fx, _frozen(bjt), \
         patch.object(LiveMonitorEngine, "_anchor_traded_today", return_value=traded_today):
        return eng.estimate_one(
            CODE, NAME, cache, prices=prices, bond_avg={},
            max_price_date=max_price_date or session, is_overseas_keys=set(),
            has_position=True, fx_rates=aligned_fx,
        )


class TestSessionWrite:
    def test_holiday_sessions_each_get_a_record_not_overwritten(self):
        """T1 反例:10-01 / 10-02 两场同归 10-08 槽,原先整槽替换只剩最后一场。"""
        eng = LiveMonitorEngine()
        cache = _cache()
        _run(eng, cache, session="20261001", change_pct=1.0, bjt="2026-10-02 05:02")
        _run(eng, cache, session="20261002", change_pct=-0.5, bjt="2026-10-03 05:02")
        pending = cache[CODE]["pending_estimates"]
        assert list(pending) == ["20261008"]
        slot = pending["20261008"]
        # 顶层兼容字段仍是最后一场(老消费者语义不变)
        assert abs(slot["rate"] - (-0.5 + 0.2)) < 1e-9
        records = osx.session_records(slot)
        assert sorted(records) == ["20261001", "20261002"]
        first, second = records["20261001"], records["20261002"]
        assert abs(first["raw_rate"] - 1.2) < 1e-9 and abs(second["raw_rate"] - (-0.3)) < 1e-9
        assert first["phase"] == "closed" and second["phase"] == "closed"
        assert first["target_nav_date"] == second["target_nav_date"] == "20261008"
        assert first["raw_method"] == "fit" and first["compoundable"] is True
        assert first["formula_version"] == "fit_fx_nav_v3"
        assert first["anchor"] == "usIXIC" and first["fx_pair"] == "USDCNH"
        assert abs(first["fx_pp"] - 0.2) < 1e-9
        assert first["quote_as_of"] == "2026-10-01 16:00"
        assert first["updated_at"] == "2026-10-02 05:02"
        assert slot["nav_day_mode"] == "us_same_day" and slot["session_family"] == "us"
        assert slot["sessions_version"] == 1

    def test_same_session_updates_in_place_and_phase_follows_clock(self):
        eng = LiveMonitorEngine()
        cache = _cache()
        # 北京 10-02 23:00 = 美东 10-02 11:00:在途
        _run(eng, cache, session="20261002", change_pct=1.0, bjt="2026-10-02 23:00", quote_time="1059")
        rec = osx.session_records(cache[CODE]["pending_estimates"]["20261008"])["20261002"]
        assert rec["phase"] == "inflight" and abs(rec["raw_rate"] - 1.2) < 1e-9
        # 同场更新:仍只有一条,值与 phase 随最新一轮
        _run(eng, cache, session="20261002", change_pct=2.0, bjt="2026-10-03 05:02")
        records = osx.session_records(cache[CODE]["pending_estimates"]["20261008"])
        assert list(records) == ["20261002"]
        assert records["20261002"]["phase"] == "closed"
        assert abs(records["20261002"]["raw_rate"] - 2.2) < 1e-9
        assert records["20261002"]["updated_at"] == "2026-10-03 05:02"

    def test_stale_intraday_quote_after_close_is_not_final(self):
        """Review P1-1:美东 17:00 输入当天 10:00 的旧盘中报价 → 不得凭「现在收盘了」升级成
        最终值;报价时刻 ≥ 收盘时刻(实测 qt 收盘后停在 17:05/17:15)才是收盘证据。"""
        eng = LiveMonitorEngine()
        cache = _cache()
        _run(eng, cache, session="20261001", change_pct=1.0, bjt="2026-10-02 05:02", quote_time="1000")
        slot = cache[CODE]["pending_estimates"]["20261008"]
        rec = osx.session_records(slot)["20261001"]
        assert rec["phase"] == "inflight" and rec["final_quote"] is False and rec["quote_hhmm"] == "1000"
        acc = osx.derive_target_accumulation(
            slot, target="20261008", mode="us_same_day", cutoff_session="20261001",
            include_inflight=False, session_aware=True,
        )
        assert acc.completeness == osx.PARTIAL
        assert ("20261001", "final_quote_missing") in acc.issues and not acc.available
        # 之后拿到收盘后的最终打印(17:15)→ 同一场升级为 closed
        _run(eng, cache, session="20261001", change_pct=1.2, bjt="2026-10-02 05:20", quote_time="1715")
        rec = osx.session_records(cache[CODE]["pending_estimates"]["20261008"])["20261001"]
        assert rec["phase"] == "closed" and rec["final_quote"] is True
        assert abs(rec["raw_rate"] - 1.4) < 1e-9

    def test_half_day_close_evidence_uses_exchange_table(self):
        """半日盘 2026-11-27(13:00 ET 收盘):报价 12:59 不算最终,13:05 算。"""
        eng = LiveMonitorEngine()
        cache = _cache(act_date="2026-11-25")
        _run(eng, cache, session="20261127", change_pct=0.5, bjt="2026-11-28 02:30", quote_time="1259")
        rec = osx.session_records(cache[CODE]["pending_estimates"]["20261127"])["20261127"]
        assert rec["phase"] == "inflight" and rec["final_quote"] is False
        _run(eng, cache, session="20261127", change_pct=0.5, bjt="2026-11-28 02:40", quote_time="1305")
        rec = osx.session_records(cache[CODE]["pending_estimates"]["20261127"])["20261127"]
        assert rec["phase"] == "closed" and rec["final_quote"] is True

    def test_regular_day_session_equals_nav_date(self):
        eng = LiveMonitorEngine()
        cache = _cache(act_date="2026-09-10")
        _run(eng, cache, session="20260911", change_pct=1.0, bjt="2026-09-12 05:02")
        slot = cache[CODE]["pending_estimates"]["20260911"]
        rec = osx.session_records(slot)["20260911"]
        assert rec["target_nav_date"] == "20260911" and rec["phase"] == "closed"

    def test_proxy_anchor_makes_no_us_session(self):
        eng = LiveMonitorEngine()
        cache = _cache(anchor="sh513100")
        _run(eng, cache, session="20261008", change_pct=1.0, bjt="2026-10-08 15:05", anchor="sh513100")
        slot = cache[CODE]["pending_estimates"]["20261008"]
        assert slot["source"] == "拟合(海外)"
        assert "sessions" not in slot and "session_family" not in slot

    def test_stale_quote_does_not_open_new_session(self):
        """钟点已到周一在途,但行情仍停周五 → 只更新周五记录,不虚构周一场。"""
        eng = LiveMonitorEngine()
        cache = _cache(act_date="2026-09-10")
        _run(eng, cache, session="20260911", change_pct=1.0, bjt="2026-09-14 21:35")
        pending = cache[CODE]["pending_estimates"]
        assert list(pending) == ["20260911"]
        assert list(osx.session_records(pending["20260911"])) == ["20260911"]
        assert osx.session_records(pending["20260911"])["20260911"]["phase"] == "closed"


class TestDisplayPairing:
    def test_display_stamp_binds_to_written_session(self):
        eng = LiveMonitorEngine()
        cache = _cache()
        _run(eng, cache, session="20261001", change_pct=1.0, bjt="2026-10-02 05:02")
        slot = cache[CODE]["pending_estimates"]["20261008"]
        rec = osx.session_records(slot)["20261001"]
        assert slot["display_rate"] == rec["display_rate"]
        assert slot["display_source"] == rec["display_source"] == "拟合(海外)"
        assert rec["display_policy_version"] == slot["display_policy_version"]

    def test_carry_replay_round_does_not_stamp_new_session(self):
        """隔夜 carry 窗:展示值回放今晨快照,本轮写的在途场记录不得被盖上那份旧展示值。"""
        eng = LiveMonitorEngine()
        carry = {
            "date": "20261002", "est_rate": 1.2, "est_rate_raw": 1.2, "error_offset": 0.0,
            "est_source": "拟合(海外)", "display_source": "拟合(海外)",
            "display_policy_version": _DISPLAY_POLICY_VERSION,  # 当前策略的 carry 才可回放
            "fit_amp_beta": None, "fit_amp_mae": None, "fit_amp_n": 0,
            "est_time": "2026-10-01 16:00", "effective_date": "20261008",
            "band": None, "band_src": None, "band_n": 0, "est_rate_low": None, "est_rate_high": None,
            "fx_pp": 0.2, "fx_pair": "USDCNH", "confidence": "medium", "confidence_reason": "x",
            "anomaly": False, "candidates": [],
        }
        cache = _cache()
        _run(eng, cache, session="20261001", change_pct=1.0, bjt="2026-10-02 05:02")
        # 今晨快照固定为夹具值(白天轮会按真实钟重写 intraday_carry),再进入晚间 carry 窗
        cache[CODE]["intraday_carry"] = carry
        with patch.object(LiveMonitorEngine, "_us_has_today_quote", return_value=True), \
             patch.object(LiveMonitorEngine, "_us_in_session", return_value=True), \
             patch.object(LiveMonitorEngine, "_is_overnight_carry_window", return_value=True), \
             patch("core.engine.monitor.today_bjt", return_value=datetime(2026, 10, 2).date()):
            vr = _run(eng, cache, session="20261002", change_pct=-3.0, bjt="2026-10-02 23:00",
                      quote_time="1059")
        assert vr.est_rate == 1.2, "carry 回放:展示值仍是今晨快照"
        records = osx.session_records(cache[CODE]["pending_estimates"]["20261008"])
        inflight = records["20261002"]
        assert inflight["phase"] == "inflight" and abs(inflight["raw_rate"] - (-2.8)) < 1e-9
        assert "display_rate" not in inflight, "旧展示值不得配新 raw"
        assert records["20261001"]["display_rate"] == 1.2, "已收盘场自己的展示章保留"

    @pytest.mark.parametrize("anchor,stamp,hhmm", [
        ("usIXIC", "2026-09-05 02:00", "1359"),
        ("hkHSI", "2026-09-04 15:30", "1530"),
        ("hkHSI", "2026-09-04 16:20", "1530"),  # 过了收市钟，报价仍在盘中
    ])
    def test_weekend_replaces_intraday_only_slot_before_pairing(self, anchor, stamp, hhmm):
        cache = _cache(anchor=anchor, act_date="2026-09-03")
        day = "20260904"
        _run(LiveMonitorEngine(), cache, session=day, anchor=anchor, change_pct=1.0,
             bjt=stamp, quote_time=hhmm)
        assert cache[CODE]["pending_estimates"][day]["rate"] == 1.2
        row = _run(LiveMonitorEngine(), cache, session=day, anchor=anchor, change_pct=2.0,
                   bjt="2026-09-05 16:09", traded_today=False)
        slot = cache[CODE]["pending_estimates"][day]
        assert row.est_rate == 0 and slot["rate"] == slot["candidates"]["fit"] == 2.2
        assert slot["display_status"] == "market_closed_removed" and "display_rate" not in slot
        if anchor.startswith("us"):
            rec = osx.session_records(slot)[day]
            assert rec["phase"] == "closed" and rec["final_quote"] is True
        cache[CODE]["actual"] = {"rate": 2.1, "nav": 1.5315, "base_nav": 1.5, "date": "2026-09-04"}
        _run(LiveMonitorEngine(), cache, session=day, anchor=anchor, change_pct=2.0, bjt="2026-09-08 09:00")
        hist = cache[CODE]["error_history"][-1]
        assert hist["est_raw"] == 2.2 and hist["diff"] == 0.1 and "est_display" not in hist

    def test_weekend_adds_missing_last_session(self):
        cache = _cache()
        _run(LiveMonitorEngine(), cache, session="20261001", change_pct=1.0, bjt="2026-10-02 05:02")
        _run(LiveMonitorEngine(), cache, session="20261002", change_pct=2.0,
             bjt="2026-10-03 16:09", traded_today=False)
        slot = cache[CODE]["pending_estimates"]["20261008"]
        assert set(osx.session_records(slot)) == {"20261001", "20261002"}
        assert slot["rate"] == 2.2

    def test_kept_close_still_recovers_fx(self):
        cache = _cache(act_date="2026-09-03")
        _run(LiveMonitorEngine(), cache, session="20260904", change_pct=1.0, bjt="2026-09-05 05:02")
        slot = cache[CODE]["pending_estimates"]["20260904"]
        close = candidates.fx_quality.us_session_close("20260904").timestamp()
        osx.session_records(slot)["20260904"].update(
            fx_known=False, fx_level_before=7.0, fx_level_before_ts=close - 86400)
        cache[CODE][candidates.LAST_FRESH_FX_KEY] = {"USDCNH": {"price": 7.1, "ts": close}}
        with patch("core.engine.monitor.shadow_helper.fx_fallback_enabled", return_value=True):
            _run(LiveMonitorEngine(), cache, session="20260904", change_pct=2.0,
                 bjt="2026-09-05 16:09", traded_today=False)
        assert slot["rate"] == 1.2 and slot["fx_recovery"]["level_after"] == 7.1

    def test_later_holiday_keeps_friday_session_across_restart(self):
        eng = LiveMonitorEngine()
        cache = _cache(act_date="2026-09-03")
        _run(eng, cache, session="20260904", change_pct=1.0, bjt="2026-09-05 05:02")
        assert "display_rate" in osx.session_records(cache[CODE]["pending_estimates"]["20260904"])["20260904"]
        before = deepcopy(cache[CODE]["pending_estimates"]["20260904"])
        for stamp in ("2026-09-05 16:09", "2026-09-07 22:05"):
            row = _run(LiveMonitorEngine(), cache, session="20260904", change_pct=2.0,
                       bjt=stamp, traded_today=False)
            assert not row.is_today_real and row.est_rate == 0
            assert cache[CODE]["pending_estimates"]["20260904"] == before
        cache[CODE]["actual"] = {"rate": 1.1, "nav": 1.5165, "base_nav": 1.5, "date": "2026-09-04"}
        _run(LiveMonitorEngine(), cache, session="20260904", change_pct=2.0, bjt="2026-09-08 09:00")
        recorded = cache[CODE]["error_history"][-1]
        assert recorded["est_display"] == before["display_rate"]
        assert recorded["diff_display"] == round(before["display_rate"] - 1.1, 4)

    def test_hk_weekend_preserves_previous_display_without_session_records(self):
        cache = _cache(anchor="hkHSI", act_date="2026-09-03")
        _run(LiveMonitorEngine(), cache, session="20260904", anchor="hkHSI",
             change_pct=1.0, bjt="2026-09-04 16:09")
        before = deepcopy(cache[CODE]["pending_estimates"]["20260904"])
        assert before["display_status"] == "recorded"
        row = _run(LiveMonitorEngine(), cache, session="20260904", anchor="hkHSI",
                   change_pct=2.0, bjt="2026-09-05 16:09", traded_today=False)
        assert row.market_closed_today == "港股" and row.est_rate == 0
        assert cache[CODE]["pending_estimates"]["20260904"] == before


class TestConfirmCleanup:
    def test_official_pairing_pops_slot_with_sessions(self):
        eng = LiveMonitorEngine()
        cache = _cache(act_date="2026-09-10")
        _run(eng, cache, session="20260911", change_pct=1.0, bjt="2026-09-12 05:02")
        assert "20260911" in cache[CODE]["pending_estimates"]
        cache[CODE]["actual"] = {"rate": 1.1, "nav": 1.5165, "base_nav": 1.5, "date": "2026-09-11"}
        _run(eng, cache, session="20260911", change_pct=1.0, bjt="2026-09-14 21:00")
        assert "20260911" not in (cache[CODE].get("pending_estimates") or {})
        assert cache[CODE]["error_history"][-1]["date"] == "2026-09-11"
