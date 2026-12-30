"""v1.10.23 假期 FX 保底分层 —— monitor 端到端(设计稿 §8-3/4/8)。

注入钟 + `fx_rates={}`(假期在岸源闭市、push2 不可达的实测状态)后验证:
- L2 收盘回补(lag 3605)→ fx_mode=close_recovery、fit 仍含 FX、槽不带 learning_block(v1.12.9 起进学习);
- lag 7501(v1.12.9 上限 7500)/ 无 last_fresh_fx → L3 参考值(仅指数变动,FX 因子 1.0);
- 在途场缺 FX → 仍与 v1.10.22 逐位相同(主估值留空、不写场次);
- 关闭保底时不回补，盘中记录不能作为收盘值学习；
- 影子与持仓的美元腿逐项确认终值后才可回补，参考值不作回放证据。
"""
import json
import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from core.engine.monitor import LiveMonitorEngine
from core.valuation import candidates, evaluation
from core.valuation import overseas_sessions as osx

_ET = ZoneInfo("America/New_York")
CODE = "016452"
NAME = "南方纳斯达克100指数发起(QDII)A"
SESSION = "20261001"                # 国庆首场,映射净值日 20261008
TARGET = "20261008"


def _et_ts(ymd, hhmm, second=0):
    return datetime.strptime(f"{ymd}{hhmm}", "%Y%m%d%H%M").replace(
        tzinfo=_ET, second=second).timestamp()


def _last_fresh(ts, *, price=7.10, pct=0.15, pair="USDCNH", et_date=SESSION):
    return {pair: {"ts": ts, "price": price, "prev_close": price / (1 + pct / 100),
                   "change_pct": pct, "source": "tencent", "et_date": et_date,
                   "captured_at": ts}}


def _cache(*, last_fresh=None, anchor="usIXIC"):
    entry = {
        "strategy": {"algo_id": "INDEX", "anchor": anchor, "desc": "纳指跟踪"},
        "actual": {"rate": 0.0, "nav": 1.5, "base_nav": 1.5, "date": "2026-09-29"},
        "deviation": {"fit_mae": 0.2},
    }
    if last_fresh is not None:
        entry[candidates.LAST_FRESH_FX_KEY] = last_fresh
    return {CODE: entry}


def _run(eng, cache, *, session=SESSION, change_pct=1.0, bjt="2026-10-02 05:02",
         quote_time="1600", fx_rates=None, anchor="usIXIC"):
    """假期常态:fx_rates={} —— 在岸源闭市、push2 整站不可达,L1 必然失败。"""
    prices = {anchor: {"date": session, "change_pct": change_pct, "time": quote_time,
                       "volume": 1}}
    frozen = datetime.strptime(bjt, "%Y-%m-%d %H:%M")


    wall = frozen.replace(tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
    with patch("core.engine.monitor._now_bjt", return_value=frozen), \
         patch("core.valuation.fx_quality.time", SimpleNamespace(time=lambda: wall)), \
         patch.object(LiveMonitorEngine, "_anchor_traded_today", return_value=True):
        return eng.estimate_one(
            CODE, NAME, cache, prices=prices, bond_avg={},
            max_price_date=session, is_overseas_keys=set(), has_position=True,
            fx_rates={} if fx_rates is None else fx_rates,
        )


def _fresh_fx(*, session=SESSION, bjt="2026-10-02 04:02", pct=0.2, price=7.10):
    """构造一笔「相对注入钟新鲜、且落在 session 那个美东日」的实时 FX。

    `_run` 把 fx_quality 的钟注入成 bjt 对应的 epoch,这里的 ts 取同一时刻往前 5 分钟 ——
    既 <15 分钟(fx_quote_is_current),又落在 session 的美东日(北京 04:02 = 美东前一日 16:02)。
    """
    wall = datetime.strptime(bjt, "%Y-%m-%d %H:%M").replace(
        tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
    ts = wall - 300
    assert datetime.fromtimestamp(ts, _ET).strftime("%Y%m%d") == session
    return {"USDCNH": {"pair": "USDCNH", "ts": ts, "change_pct": pct, "price": price,
                       "prev_close": price / (1 + pct / 100), "source": "tencent"}}


def _record(cache):
    slot = (cache[CODE].get("pending_estimates") or {}).get(TARGET)
    return slot, osx.session_records(slot or {}).get(SESSION)


class TestSessionCutoff:
    @pytest.mark.parametrize("fallback", ["0", "1"])
    @pytest.mark.parametrize("source,prev", [("push2", 7.00), ("tencent", 7.01), ("tencent", None)])
    def test_early_close_survives_rollover_and_restart(self, monkeypatch, fallback, source, prev):
        """收盘价延迟送到，旧场跨源换昨收和重启后不漂移。下一场仍可用新的日涨跌。"""
        monkeypatch.setenv("FC_FX_FALLBACK", fallback)
        day = "20261127"
        close = _et_ts(day, "1300")
        cache = _cache()
        cache[CODE]["actual"]["date"] = "2026-11-25"
        quote = {"ts": close, "price": 7.014, "prev_close": 7.0, "change_pct": .2, "source": "push2"}
        fx = {"USDCNH": quote}
        _run(LiveMonitorEngine(), cache, session=day, quote_time="1300",
             bjt="2026-11-28 02:08", fx_rates=fx)
        original = cache[CODE]["session_fx_quotes"]["usIXIC"]
        assert original["quote"] == {"ts": close, "change_pct": .2, "source": "push2", "prev_close": 7.0}
        for bjt in ("2026-11-28 09:35", "2026-11-28 12:45"):
            cache = json.loads(json.dumps(cache))
            fx = _fresh_fx(session=day, bjt=bjt, pct=-.1, price=7.003)
            fx["USDCNH"]["source"] = source
            if prev is None:
                fx["USDCNH"].pop("prev_close")
            else:
                fx["USDCNH"]["prev_close"] = prev
            vr = _run(LiveMonitorEngine(), cache, session=day, quote_time="1300", bjt=bjt, fx_rates=fx)
            assert cache[CODE]["session_fx_quotes"]["usIXIC"] == original
            slot = cache[CODE]["pending_estimates"][day]
            rec = osx.session_records(slot)[day]
            assert vr.est_rate_raw == slot["rate"] == slot["candidates"]["fit"] == rec["raw_rate"] == 1.2
            assert rec["display_rate"] == slot["display_rate"] == vr.est_rate
            assert rec["fx_pair"] == vr.fx_pair == "USDCNH"
            assert rec["fx_pp"] == vr.fx_adjustment_pp == .2
            assert osx.slot_fx_learning_block(slot) is None
            if fallback == "1":
                assert (rec["fx_mode"], rec["fx_ts"], rec["fx_source"]) == ("fresh", close, "push2")
                assert cache[CODE]["last_fresh_fx"]["USDCNH"]["price"] == 7.003
            else:
                assert "fx_mode" not in rec and "last_fresh_fx" not in cache[CODE]
        next_day = "20261130"
        bjt = "2026-12-01 05:02"
        vr = _run(LiveMonitorEngine(), cache, session=next_day, bjt=bjt,
                  fx_rates=_fresh_fx(session=next_day, bjt=bjt, pct=-.1, price=7.003))
        assert vr.est_rate_raw == .9 and vr.fx_adjustment_pp == -.1
        assert cache[CODE]["session_fx_quotes"]["usIXIC"]["session_date"] == next_day

    @pytest.mark.parametrize("day, bjt, frozen", [
        ("20261007", "2026-10-08 04:05", True),
        ("20261103", "2026-11-04 05:05", False),
    ])
    def test_late_close_quote_cannot_unfreeze_multi_session(self, day, bjt, frozen):
        cache = _cache()
        eng = LiveMonitorEngine()
        _run(eng, cache, session=day, bjt=bjt[:-1] + "2")
        slot = cache[CODE]["pending_estimates"][TARGET if frozen else day]
        assert osx.session_records(slot)[day]["fx_known"] is False
        vr = _run(eng, cache, session=day, bjt=bjt, fx_rates=_fresh_fx(session=day, bjt=bjt))
        slot = cache[CODE]["pending_estimates"][TARGET if frozen else day]
        rec = osx.session_records(slot)[day]
        if frozen:
            assert rec["fx_mode"] == osx.FX_MODE_NEUTRAL_REFERENCE
            assert slot["learning_block"] == "fx_neutral_reference" and vr.est_rate_raw == 1.0
        else:
            assert rec["fx_mode"] == osx.FX_MODE_FRESH and rec["fx_pp"] == .2
            assert "learning_block" not in slot and vr.est_rate_raw == 1.2

    @pytest.mark.parametrize("with_recovery", [True, False])
    @pytest.mark.parametrize("display_taken_over", [True, False])
    def test_old_post_close_pair_does_not_protect_a_bad_pending_slot(self, with_recovery, display_taken_over):
        """旧版收盘后写成 fresh 的待配槽不能阻挡合格回补或被误当作训练样本。"""
        day = "20261103"
        cache = _cache()
        _run(LiveMonitorEngine(), cache, session=day, bjt="2026-11-04 05:02",
             fx_rates=_fresh_fx(session=day, bjt="2026-11-04 05:02"))
        entry = cache[CODE]
        closed = entry["pending_estimates"][day]
        old = osx.session_records(closed)[day]
        old["fx_ts"] = None
        old["fx_source"] = ""
        if display_taken_over:
            old.update(fx_pp=0.0, fx_pair=None, index_rate=old["raw_rate"])
        late = _et_ts(day, "2030")
        entry["session_fx_quotes"]["usIXIC"] = {
            "session_date": day, "anchor_change_pct": 1.0, "captured_at": late,
            "quote": {"ts": late, "change_pct": .2},
        }
        untouched = json.loads(json.dumps(entry))
        with patch.object(LiveMonitorEngine, "_multi_session_gate_reasons", return_value=()), \
             patch.object(LiveMonitorEngine, "_official_label_gate", return_value=None):
            LiveMonitorEngine._record_error_history(
                untouched, day, 1.23, "拟合(海外)", code=CODE, name=NAME,
                act={"rate": 1.23, "date": "2026-11-03", "nav": 1.52},
            )
        assert not untouched.get("error_history") and not untouched.get("candidate_errors")
        entry.pop("session_fresh_fx")
        entry.pop("last_fresh_fx")
        if with_recovery:
            entry["last_fresh_fx"] = _last_fresh(_et_ts(day, "1400"), et_date=day)
        cache = json.loads(json.dumps(cache))
        vr = _run(LiveMonitorEngine(), cache, session=day, bjt="2026-11-04 10:00")
        slot = cache[CODE]["pending_estimates"][day]
        rec = osx.session_records(slot)[day]
        assert vr.est_rate_raw == rec["raw_rate"] == slot["rate"] == (1.15 if with_recovery else 1.0)
        assert rec["fx_known"] is with_recovery
        assert (osx.slot_fx_learning_block(slot) is None) is with_recovery

    def test_single_reference_cannot_recover_from_two_post_close_prices(self):
        day = "20261127"
        cache = _cache()
        cache[CODE]["actual"]["date"] = "2026-11-25"
        for bjt, price in (("2026-11-28 03:05", 7.00), ("2026-11-28 10:05", 7.07)):
            vr = _run(LiveMonitorEngine(), cache, session=day, bjt=bjt, quote_time="1300",
                      fx_rates=_fresh_fx(session=day, bjt=bjt, price=price))
            slot = cache[CODE]["pending_estimates"][day]
            assert slot["learning_block"] == "fx_neutral_reference" and "fx_recovery" not in slot
            assert cache[CODE]["last_fresh_fx"]["USDCNH"]["price"] == price
            acc = osx.derive_target_accumulation(slot, target=day, mode="us_same_day",
                                                 cutoff_session=day, include_inflight=False)
            assert acc.reference and not acc.fx_recovered and acc.rate == vr.est_rate_raw == 1
            cache = json.loads(json.dumps(cache))

    def test_display_takeover_keeps_raw_session_fx(self):
        from core.valuation import champion_display

        cache = _cache(last_fresh=_last_fresh(_et_ts(SESSION, "1500")))
        eng = LiveMonitorEngine()
        choice = champion_display.Choice("us", "lab_ov_track_beta", "tracking",
                                         "lab_ov_track_beta_w120_l10_v1", 1, "champion")
        model = champion_display.display_model(choice, 1)
        with patch.object(eng, "_champion_choice", return_value=choice), \
             patch.object(champion_display, "display_value", return_value=(.7, "", model)):
            vr = _run(eng, cache)
        slot, rec = _record(cache)
        assert slot["display_rate"] == vr.est_rate == .7
        assert vr.fx_adjustment_pp == 0 and vr.fx_pair is None
        assert rec["raw_rate"] == slot["rate"] == 1.15
        assert rec["index_rate"] == 1 and rec["fx_pp"] == .15 and rec["fx_pair"] == "USDCNH"


class TestLayerSelection:
    def test_0305_refresh_capture_is_consumed_by_close_l2(self):
        """03:05 刷新保存 03:00 报价，04:02 收盘轮无实时 FX 时走 L2。"""
        cache = _cache()
        eng = LiveMonitorEngine()

        _run(
            eng, cache, bjt="2026-10-02 03:05", quote_time="1000",
            fx_rates=_fresh_fx(bjt="2026-10-02 03:05"),
        )
        captured = cache[CODE][candidates.LAST_FRESH_FX_KEY]["USDCNH"]
        assert datetime.fromtimestamp(captured["ts"], _ET).strftime("%Y%m%d%H%M") == "202610011500"

        # 收盘终值与盘中指数不同，冻结配对不能复用，只能消费 03:05 留下的 last_fresh_fx。
        _run(eng, cache, bjt="2026-10-02 04:02", quote_time="1600", change_pct=1.1)
        _slot, rec = _record(cache)
        assert rec["fx_mode"] == osx.FX_MODE_CLOSE_RECOVERY
        assert rec["fx_lag_seconds"] == 3600

    def test_l2_close_recovery_at_lag_3605(self):
        """14:59:55 ET 那笔 FX 距 16:00 收盘 3605 s ≤ 7500 → 回补,fit 含该笔 FX。"""
        ts = _et_ts(SESSION, "1459", 55)
        cache = _cache(last_fresh=_last_fresh(ts))
        vr = _run(LiveMonitorEngine(), cache)
        slot, rec = _record(cache)
        assert rec is not None
        assert rec["fx_mode"] == osx.FX_MODE_CLOSE_RECOVERY
        assert rec["fx_known"] is True
        assert rec["fx_lag_seconds"] == 3605
        assert rec["fx_source"] == "tencent"
        assert rec["fx_pair"] == "USDCNH"
        assert abs(rec["fx_pp"] - 0.15) < 1e-9
        assert abs(rec["raw_rate"] - 1.15) < 1e-9          # 指数 1.0 + FX 0.15
        assert abs(rec["index_rate"] - 1.0) < 1e-9
        assert rec["learning_block"] is None
        assert "learning_block" not in slot
        assert slot["fx_mode"] == osx.FX_MODE_CLOSE_RECOVERY
        assert vr.est_source.endswith("(海外)")

    def test_l2_close_recovery_at_winter_lag_7200(self):
        """冬令时形态:在岸 03:00 末笔 = 14:00 ET,距 16:00 收盘 7200 s ≤ 7500(v1.12.9 放宽前上限 3900 → L3)
        → 回补、fit 含该笔 FX、进学习。"""
        ts = _et_ts(SESSION, "1400")
        cache = _cache(last_fresh=_last_fresh(ts))
        _run(LiveMonitorEngine(), cache)
        slot, rec = _record(cache)
        assert rec["fx_mode"] == osx.FX_MODE_CLOSE_RECOVERY
        assert rec["fx_known"] is True and rec["fx_lag_seconds"] == 7200
        assert abs(rec["fx_pp"] - 0.15) < 1e-9 and abs(rec["raw_rate"] - 1.15) < 1e-9
        assert rec["learning_block"] is None and "learning_block" not in slot

    def test_l3_neutral_reference_when_lag_too_large(self):
        """7501 s 超窗(v1.12.9 上限 7500)→ 退 L3:只保留指数变动,FX 因子 1.0,不透出 fx_pair。"""
        ts = _et_ts(SESSION, "1600") - 7501
        cache = _cache(last_fresh=_last_fresh(ts, price=7.05))
        _run(LiveMonitorEngine(), cache)
        slot, rec = _record(cache)
        assert rec["fx_mode"] == osx.FX_MODE_NEUTRAL_REFERENCE
        assert rec["fx_known"] is False
        assert rec["fx_pair"] is None and rec["fx_pp"] == 0.0
        assert abs(rec["raw_rate"] - 1.0) < 1e-9 and abs(rec["index_rate"] - 1.0) < 1e-9
        assert rec["fx_ts"] is None and rec["fx_lag_seconds"] is None
        assert rec["fx_level_before"] == 7.05             # 供节后整段补算取 before
        assert slot["learning_block"] == "fx_neutral_reference"

    def test_l3_when_no_last_fresh_fx_at_all(self):
        """从未见过新鲜 FX(全新 entry)→ 仍给 L3 参考值,不再无解释留空。"""
        cache = _cache()
        _run(LiveMonitorEngine(), cache)
        _slot, rec = _record(cache)
        assert rec["fx_mode"] == osx.FX_MODE_NEUTRAL_REFERENCE
        assert rec["fx_level_before"] is None

    def test_cross_et_day_fx_falls_to_l3(self):
        ts = _et_ts("20260930", "1530")
        cache = _cache(last_fresh=_last_fresh(ts, et_date="20260930"))
        _run(LiveMonitorEngine(), cache)
        _slot, rec = _record(cache)
        assert rec["fx_mode"] == osx.FX_MODE_NEUTRAL_REFERENCE

    def test_inflight_session_without_fx_stays_empty(self):
        """在途场(报价还是盘中时刻)缺 FX → 与 v1.10.22 逐位相同:不进 L2/L3。"""
        ts = _et_ts(SESSION, "1459", 55)
        cache = _cache(last_fresh=_last_fresh(ts))
        # 报价 13:33(盘中)+ 钟停在美股盘中 → 既不是最终报价也没收盘
        _run(LiveMonitorEngine(), cache, quote_time="1333", bjt="2026-10-02 01:33")
        slot = (cache[CODE].get("pending_estimates") or {}).get(TARGET)
        assert slot is None or osx.session_records(slot).get(SESSION) is None

    def test_stale_intraday_sample_after_close_stays_inflight(self):
        """钟已过收盘但报价仍是盘中时刻 → v1.10.14 规则不放宽,不进 L2/L3。"""
        ts = _et_ts(SESSION, "1459", 55)
        cache = _cache(last_fresh=_last_fresh(ts))
        _run(LiveMonitorEngine(), cache, quote_time="1333", bjt="2026-10-02 05:02")
        slot = (cache[CODE].get("pending_estimates") or {}).get(TARGET)
        assert slot is None or osx.session_records(slot).get(SESSION) is None


class TestSwitchOff:
    """FC_FX_FALLBACK=0 → 与 v1.10.22 逐位相同。"""

    @pytest.fixture(autouse=True)
    def _off(self, monkeypatch):
        monkeypatch.setenv("FC_FX_FALLBACK", "0")

    def test_no_fallback_no_session_no_keys(self):
        ts = _et_ts(SESSION, "1459", 55)
        cache = _cache(last_fresh=_last_fresh(ts))
        _run(LiveMonitorEngine(), cache)
        slot = (cache[CODE].get("pending_estimates") or {}).get(TARGET)
        assert slot is None or osx.session_records(slot).get(SESSION) is None

    def test_last_fresh_fx_not_written(self):
        cache = _cache()
        fresh = {"USDCNH": {"ts": time.time(), "change_pct": 0.1, "price": 7.1,
                            "prev_close": 7.09, "source": "tencent"}}
        _run(LiveMonitorEngine(), cache, fx_rates=fresh)
        assert candidates.LAST_FRESH_FX_KEY not in cache[CODE]

    def test_matches_v11022_record_shape(self):
        """L1 正常(有新鲜同场 FX)时,关开关的记录不带任何 v1.10.23 新键。"""
        cache = _cache()
        _run(LiveMonitorEngine(), cache, bjt="2026-10-02 04:02", fx_rates=_fresh_fx())
        _slot, rec = _record(cache)
        assert rec is not None
        for key in ("fx_mode", "fx_known", "fx_ts", "fx_lag_seconds", "fx_source",
                    "index_rate", "learning_block", "fx_level_before"):
            assert key not in rec, key


class TestL1StillWins:
    def test_fresh_same_session_fx_keeps_fresh_mode(self):
        """L1 可用时判定顺序不变:fx_mode=fresh、fx_known=True、无 learning_block。"""
        cache = _cache()
        _run(LiveMonitorEngine(), cache, bjt="2026-10-02 04:02", fx_rates=_fresh_fx(pct=0.2))
        slot, rec = _record(cache)
        assert rec["fx_mode"] == osx.FX_MODE_FRESH
        assert rec["fx_known"] is True
        assert rec["learning_block"] is None
        assert "learning_block" not in slot
        assert abs(rec["fx_pp"] - 0.2) < 1e-9
        assert abs(rec["index_rate"] - 1.0) < 1e-9

    def test_later_fallback_does_not_replace_learnable_slot(self):
        """同一场已有正常收盘样本时，后续 L2/L3 不洗掉训练证据。"""
        cache = _cache()
        eng = LiveMonitorEngine()
        _run(eng, cache, bjt="2026-10-02 04:02", fx_rates=_fresh_fx(pct=0.2))
        normal_slot = dict(cache[CODE]["pending_estimates"][TARGET])
        assert osx.session_records(normal_slot)[SESSION]["phase"] == osx.PHASE_CLOSED
        assert osx.session_records(normal_slot)[SESSION]["fx_mode"] == osx.FX_MODE_FRESH

        # 终值变化使冻结 FX 失配，本轮进入 L2；同场已闭市 fresh 证据应被保留。
        _run(eng, cache, change_pct=1.1)

        slot = cache[CODE]["pending_estimates"][TARGET]
        assert slot == normal_slot
        assert "learning_block" not in slot

    def test_fresh_first_session_then_fallback_second_session_keeps_both(self):
        """同目标的前一场 fresh 不得阻止长假第二场 fallback 写入。"""
        cache = _cache()
        eng = LiveMonitorEngine()
        _run(eng, cache, session="20261001", bjt="2026-10-02 04:02",
             fx_rates=_fresh_fx(session="20261001", bjt="2026-10-02 04:02"))
        _run(eng, cache, session="20261002", bjt="2026-10-03 04:02")

        slot = cache[CODE]["pending_estimates"][TARGET]
        records = osx.session_records(slot)
        assert set(records) == {"20261001", "20261002"}
        assert records["20261001"]["fx_mode"] == osx.FX_MODE_FRESH
        assert records["20261002"]["fx_mode"] == osx.FX_MODE_NEUTRAL_REFERENCE
        assert slot["learning_block"] == "fx_neutral_reference"

    def test_inflight_fresh_session_is_replaced_by_closed_fallback(self):
        """同场盘中普通快照不可被 preserve；收盘 fallback 必须接管并阻断学习。"""
        cache = _cache()
        eng = LiveMonitorEngine()
        _run(eng, cache, quote_time="1000", bjt="2026-10-01 22:00",
             fx_rates=_fresh_fx(session=SESSION, bjt="2026-10-01 22:00"))
        first = osx.session_records(cache[CODE]["pending_estimates"][TARGET])[SESSION]
        assert first["phase"] == osx.PHASE_INFLIGHT
        assert first["fx_mode"] == osx.FX_MODE_FRESH

        # 指数终值已从盘中 1.0 变为 1.1，冻结 FX 的逐位相等守门应拒绝旧配对。
        _run(eng, cache, change_pct=1.1, quote_time="1600", bjt="2026-10-02 05:02")

        slot = cache[CODE]["pending_estimates"][TARGET]
        closed = osx.session_records(slot)[SESSION]
        assert closed["phase"] == osx.PHASE_CLOSED
        assert closed["final_quote"] is True
        assert closed["fx_mode"] == osx.FX_MODE_NEUTRAL_REFERENCE
        assert slot["learning_block"] == "fx_neutral_reference"

    def test_fallback_slot_still_accepts_later_holiday_sessions(self):
        """保护正常证据不应冻结长假保底槽；同目标的后续场仍需累积。"""
        cache = _cache()
        eng = LiveMonitorEngine()
        _run(eng, cache, session="20261001", bjt="2026-10-02 05:02")
        _run(eng, cache, session="20261002", bjt="2026-10-03 05:02")
        slot = cache[CODE]["pending_estimates"][TARGET]
        assert set(osx.session_records(slot)) == {"20261001", "20261002"}
        assert slot["learning_block"] == "fx_neutral_reference"


class TestLearningBlocked:
    @pytest.mark.parametrize("bad_known", ["false", 0, None, []])
    def test_malformed_record_metadata_blocks_all_four_tables(self, bad_known):
        """槽级标记丢失时，损坏的显式 fx_known 仍不能把参考值送入学习。"""
        cache = _cache()
        _run(LiveMonitorEngine(), cache)
        entry = cache[CODE]
        slot = entry["pending_estimates"][TARGET]
        record = osx.session_records(slot)[SESSION]
        slot.pop("learning_block", None)
        slot.pop("fx_mode", None)
        record.update({"fx_mode": osx.FX_MODE_FRESH, "fx_known": bad_known})
        record.pop("learning_block", None)
        assert osx.slot_has_fallback_provenance(slot)
        with patch.object(LiveMonitorEngine, "_multi_session_gate_reasons", return_value=()):
            LiveMonitorEngine._record_error_history(
                entry, TARGET, 1.23, "拟合(海外)", code=CODE, name=NAME,
                act={"rate": 1.23, "date": "2026-10-08", "nav": 1.52},
            )
        for key in ("error_history", "candidate_errors", "shadow_errors",
                    "model_shadow_errors"):
            assert not entry.get(key)
        assert entry["multi_session_diag"][-1]["block"] == "fx_fallback_provenance"
        assert TARGET not in entry.get("pending_estimates", {})

    @pytest.mark.parametrize("legacy", [False, True])
    def test_valid_fresh_and_legacy_metadata_are_not_blocked(self, legacy):
        """合法 fresh 与两键都缺的旧记录不触发新增的来源闸。"""
        cache = _cache()
        _run(LiveMonitorEngine(), cache)
        entry = cache[CODE]
        slot = entry["pending_estimates"][TARGET]
        record = osx.session_records(slot)[SESSION]
        slot.pop("learning_block", None)
        slot.pop("fx_mode", None)
        record.pop("learning_block", None)
        record.pop("fx_mode", None)
        record.pop("fx_known", None)
        if not legacy:
            record.update({"fx_mode": osx.FX_MODE_FRESH, "fx_known": True})
        assert not osx.slot_has_fallback_provenance(slot)
        captured = {}

        def _spy(entry_, nav_date, official, src, *, learning_block=None, label_reject=None):
            captured["block"] = learning_block
            return False
        with patch.object(LiveMonitorEngine, "_multi_session_gate_reasons", return_value=()), \
             patch.object(evaluation, "record_error_history", _spy):
            LiveMonitorEngine._record_error_history(
                entry, TARGET, 1.23, "拟合(海外)", code=CODE, name=NAME,
                act={"rate": 1.23, "date": "2026-10-08", "nav": 1.52},
            )
        assert captured["block"] is None

    def test_four_tables_get_nothing_on_reference_pairing(self):
        """L3 参考槽在官净落账配对时,四张误差表一条不写(唯一配对入口)。"""
        cache = _cache()
        _run(LiveMonitorEngine(), cache)
        entry = cache[CODE]
        assert entry["pending_estimates"][TARGET]["learning_block"] == "fx_neutral_reference"
        # 直接走配对入口(不经日历闸,证明采纳的是槽级 learning_block)
        with patch.object(LiveMonitorEngine, "_multi_session_gate_reasons", return_value=()):
            LiveMonitorEngine._record_error_history(
                entry, TARGET, 1.23, "拟合(海外)", code=CODE, name=NAME,
                act={"rate": 1.23, "date": "2026-10-08", "nav": 1.52},
            )
        assert not entry.get("error_history")
        assert not entry.get("candidate_errors")
        assert not entry.get("shadow_errors")
        assert not entry.get("model_shadow_errors")
        assert TARGET not in entry.get("pending_estimates", {})   # 槽照常弹出

    def test_slot_block_does_not_override_multi_session_gate(self):
        """多场目标闸先到时保持原因不变(两者都只是「不学」)。"""
        cache = _cache()
        _run(LiveMonitorEngine(), cache)
        entry = cache[CODE]
        captured = {}

        def _spy(entry_, nav_date, official, src, *, learning_block=None, label_reject=None):
            captured["block"] = learning_block
            return False

        with patch.object(evaluation, "record_error_history", _spy):
            LiveMonitorEngine._record_error_history(
                entry, TARGET, 1.23, "拟合(海外)", code=CODE, name=NAME,
                act={"rate": 1.23, "date": "2026-10-08", "nav": 1.52},
            )
        # 20261008 按中国映射应有 6 场 → 多场闸先命中
        assert captured["block"] == "multi_session_target"

    def test_close_recovery_slot_pairs_into_error_history(self):
        """v1.12.9:L2 收盘回补槽在官净落账时照常进学习表(不写多场诊断,槽照常弹出)。"""
        ts = _et_ts(SESSION, "1459", 55)
        cache = _cache(last_fresh=_last_fresh(ts))
        _run(LiveMonitorEngine(), cache)
        entry = cache[CODE]
        slot = entry["pending_estimates"][TARGET]
        assert slot["fx_mode"] == osx.FX_MODE_CLOSE_RECOVERY
        assert "learning_block" not in slot
        assert osx.slot_has_fallback_provenance(slot)      # 出身仍是保底(开关关闭时拒收)
        assert osx.slot_fx_learning_block(slot) is None
        expected_raw = slot["rate"]
        with patch.object(LiveMonitorEngine, "_multi_session_gate_reasons", return_value=()), \
             patch.object(LiveMonitorEngine, "_official_label_gate", return_value=None):
            assert LiveMonitorEngine._record_error_history(
                entry, TARGET, 1.23, "拟合(海外)", code=CODE, name=NAME,
                act={"rate": 1.23, "date": "2026-10-08", "nav": 1.52},
            )
        assert entry["error_history"][-1]["date"] == "2026-10-08"
        assert abs(entry["error_history"][-1]["est_raw"] - expected_raw) < 1e-9
        assert not entry.get("multi_session_diag")
        assert TARGET not in entry.get("pending_estimates", {})

    def test_legacy_close_recovery_label_is_learnable(self):
        """v1.12.9 前落盘的 `learning_block=fx_close_recovery` 旧槽(含记录级)按 L2 可学习读。"""
        ts = _et_ts(SESSION, "1459", 55)
        cache = _cache(last_fresh=_last_fresh(ts))
        _run(LiveMonitorEngine(), cache)
        entry = cache[CODE]
        slot = entry["pending_estimates"][TARGET]
        slot["learning_block"] = "fx_close_recovery"
        osx.session_records(slot)[SESSION]["learning_block"] = "fx_close_recovery"
        assert osx.slot_fx_learning_block(slot) is None
        captured = {}

        def _spy(entry_, nav_date, official, src, *, learning_block=None, label_reject=None):
            captured["block"] = learning_block
            return False
        with patch.object(LiveMonitorEngine, "_multi_session_gate_reasons", return_value=()), \
             patch.object(evaluation, "record_error_history", _spy):
            LiveMonitorEngine._record_error_history(
                entry, TARGET, 1.23, "拟合(海外)", code=CODE, name=NAME,
                act={"rate": 1.23, "date": "2026-10-08", "nav": 1.52},
            )
        assert captured["block"] is None


class TestSideChannelsUnaffected:
    def test_shadow_and_holding_never_inherit_reference_fx(self):
        """L3 轮次无合格留价，不能复制主拟合的中性假设。"""
        cache = _cache()
        eng = LiveMonitorEngine()
        with patch.object(LiveMonitorEngine, "_shadow_snapshot", return_value={}) as shadow, \
             patch.object(LiveMonitorEngine, "_holding_top10_snapshot", return_value={}) as hold:
            _run(eng, cache)
        # 两条旁路拿到的仍是原始 fx_rates({}),不是回补 / 参考 FX
        for spy in (shadow, hold):
            assert spy.called
            assert spy.call_args.args[-1] == {}

    def test_shadow_snapshot_still_drops_overseas_candidate_without_fx(self):
        """影子的 `qt in _ANCHOR_CURRENCY and _fx_pair is None → None` 分支未被放宽。"""
        eng = LiveMonitorEngine()
        eng._cycle_shadow_map = {CODE: ["usNDX"]}
        prices = {"usNDX": {"date": SESSION, "change_pct": 1.0, "time": "1600", "volume": 1}}
        assert eng._shadow_snapshot(CODE, "20260929", prices, {}) == {}


class TestReplayGate:
    def test_replay_observation_is_ineligible_with_fx_mode_reason(self):
        eng = LiveMonitorEngine()
        sink = []
        eng._cycle_replay_observations = sink
        eng._collect_replay_observations(
            code=CODE, entry={"actual": {"date": "2026-09-29"}},
            strat={"algo_id": "INDEX", "anchor": "usIXIC"}, name=NAME, market_group="海外",
            target_date=TARGET, candidate_rates={"fit": 1.0}, shadow_rates={},
            model_shadow_snap={}, selected_method="fit", holding_candidate_rate=None,
            prices={}, fx_rates={}, fx_mode=osx.FX_MODE_NEUTRAL_REFERENCE,
        )
        fit = [row for _code, row in sink if row.get("candidate") == "fit"]
        assert len(fit) == 1
        assert fit[0]["eligible"] is False
        assert "fx_mode:neutral_reference" in fit[0]["gate_reasons"]


class TestFxRecoveryStamp:
    @pytest.mark.parametrize("bad_known", ["false", 0, None, []])
    def test_malformed_known_reference_can_stamp_recovery(self, bad_known):
        """读侧判为未知 FX 的场次，写侧也要认出其可补算的起点。"""
        cache = _cache(last_fresh=_last_fresh(_et_ts("20260930", "1200"),
                                              price=7.00, et_date="20260930"))
        _run(LiveMonitorEngine(), cache)
        entry = cache[CODE]
        slot = entry["pending_estimates"][TARGET]
        rec = osx.session_records(slot)[SESSION]
        rec["fx_known"] = bad_known
        entry[candidates.LAST_FRESH_FX_KEY] = _last_fresh(
            _et_ts("20261008", "1600"), price=7.07, et_date="20261008")
        LiveMonitorEngine._stamp_fx_recovery(entry, slot, entry["strategy"])
        assert slot["fx_recovery"]["level_before"] == 7.00
        assert slot["fx_recovery"]["level_after"] == 7.07

    def test_post_holiday_fresh_fx_stamps_recovery_pair(self):
        """假期 L3 参考场积累后,节后首笔新鲜 FX 到来 → 槽写 fx_recovery 整段补算对。"""
        eng = LiveMonitorEngine()
        cache = _cache(last_fresh=_last_fresh(_et_ts("20260930", "1200"), price=7.00,
                                              et_date="20260930"))
        _run(eng, cache, session="20261001", change_pct=1.0, bjt="2026-10-02 05:02")
        _run(eng, cache, session="20261002", change_pct=-0.5, bjt="2026-10-03 05:02")
        slot = cache[CODE]["pending_estimates"][TARGET]
        assert "fx_recovery" not in slot          # 假期里 last_fresh 一直是假前那笔
        # 节后 10-08 场:本轮 FX 真新鲜(同场)→ L1 命中 + 写 fx_recovery
        _run(eng, cache, session="20261008", change_pct=0.2, bjt="2026-10-09 04:02",
             fx_rates=_fresh_fx(session="20261008", bjt="2026-10-09 04:02",
                                pct=0.3, price=7.07))
        slot = cache[CODE]["pending_estimates"][TARGET]
        recovery = slot.get("fx_recovery")
        assert recovery is not None
        assert recovery["pair"] == "USDCNH"
        assert recovery["level_before"] == 7.00
        assert recovery["level_after"] == 7.07
        acc = osx.derive_target_accumulation(
            slot, target=TARGET, mode="us_same_day", cutoff_session="20261008",
            include_inflight=False, session_aware=True,
        )
        assert acc.reference is True and acc.fx_recovered is True


class TestFxRecoveryCarriedAcrossRebuild:
    'v1.12.8:monitor 每轮按 `pending[key] = {...}` 整槽重建,槽级 `fx_recovery` 必须随旧槽。'

    BEFORE_TS = _et_ts("20260930", "1200")          # 假期前最后一笔新鲜 FX(level_before 来源)
    COMPLETE = {"pair": "USDCNH", "level_before": 7.00, "ts_before": BEFORE_TS,
                "level_after": 7.07, "ts_after": BEFORE_TS + 8 * 86400}

    def _holiday_cache(self, eng):
        """国庆首场已落 L3 参考场(fx_level_before=7.00)、槽内尚无 fx_recovery。"""
        cache = _cache(last_fresh=_last_fresh(self.BEFORE_TS, price=7.00, et_date="20260930"))
        _run(eng, cache, session=SESSION, bjt="2026-10-02 05:02")
        assert "fx_recovery" not in cache[CODE]["pending_estimates"][TARGET]
        return cache

    @staticmethod
    def _post_holiday_round(eng, cache, *, bjt, price, change_pct=0.2):
        """节后 10-08 场一轮:本轮 FX 真新鲜(L1),槽照常整槽重建。"""
        _run(eng, cache, session="20261008", change_pct=change_pct, bjt=bjt,
             fx_rates=_fresh_fx(session="20261008", bjt=bjt, pct=0.3, price=price))
        slot = cache[CODE]["pending_estimates"][TARGET]
        assert slot["updated_at"] == bjt          # 本轮确实整槽重建,不是保留旧槽
        return slot

    def test_later_fresh_fx_does_not_restamp_first_pair(self):
        """首次补算对写入后,更晚、价位不同的新鲜 FX 不再改写它,读侧补算系数随之冻结。"""
        eng = LiveMonitorEngine()
        cache = self._holiday_cache(eng)
        first = dict(self._post_holiday_round(eng, cache, bjt="2026-10-09 04:02",
                                              price=7.07)["fx_recovery"])
        assert first["level_before"] == 7.00 and first["level_after"] == 7.07
        slot = self._post_holiday_round(eng, cache, bjt="2026-10-09 04:07", price=7.09,
                                        change_pct=0.25)
        # entry 已拿到更晚、价位不同的新鲜报价,槽级补算对仍是首次那一对
        latest = cache[CODE][candidates.LAST_FRESH_FX_KEY]["USDCNH"]
        assert latest["price"] == 7.09 and latest["ts"] > first["ts_after"]
        assert slot["fx_recovery"] == first
        acc = osx.derive_target_accumulation(
            slot, target=TARGET, mode="us_same_day", cutoff_session="20261008",
            include_inflight=False, session_aware=True,
        )
        assert acc.fx_recovered is True
        assert abs(float(acc.fx_growth) - 7.07 / 7.00) < 1e-12

    @pytest.mark.parametrize("prior", [
        None,                                                     # 旧槽无该键
        {"pair": "USDCNH", "level_before": 7.00, "ts_before": BEFORE_TS,
         "level_after": None, "ts_after": None},                  # 半截:尚无 level_after
        "dirty",                                                  # 非 dict:不搬
    ])
    def test_slot_without_complete_pair_stamps_as_before(self, prior):
        """回归:旧槽没有完整补算对时,首笔节后新鲜 FX 仍按既有规则写入。"""
        eng = LiveMonitorEngine()
        cache = self._holiday_cache(eng)
        if prior is not None:
            cache[CODE]["pending_estimates"][TARGET]["fx_recovery"] = prior
        slot = self._post_holiday_round(eng, cache, bjt="2026-10-09 04:02", price=7.07)
        after = cache[CODE][candidates.LAST_FRESH_FX_KEY]["USDCNH"]
        assert slot["fx_recovery"] == {
            "pair": "USDCNH", "level_before": 7.00, "ts_before": self.BEFORE_TS,
            "level_after": 7.07, "ts_after": after["ts"],
        }

    @pytest.mark.parametrize("prior, carried", [(COMPLETE, True), ("dirty", False)])
    def test_carry_precedes_record_early_return(self, prior, carried):
        """搬运早于「非真 us 锚 / 非隔夜 → return None」:本轮不记场次也不丢补算对。
        只搬 dict,数值不在写侧校验(读侧 `_fx_recovery_growth` 自有守门)。"""
        cache = self._holiday_cache(LiveMonitorEngine())
        prev = cache[CODE]["pending_estimates"][TARGET]
        prev["fx_recovery"] = prior
        new_slot = {}
        written = LiveMonitorEngine._record_overseas_session(
            code=CODE, name=NAME, strat={"algo_id": "INDEX", "anchor": "sh513100"},
            is_overseas=True, prev_slot=prev, new_slot=new_slot, est_trading_date=TARGET,
            session_date=SESSION, est_rate_raw=1.0, est_source="拟合(海外)",
            candidate_versions={}, fx_adjustment_pp=0.0, fx_pair=None, prices={},
            updated_at="2026-10-09 04:02",
        )
        assert written is None
        assert osx.session_records(new_slot) == osx.session_records(prev)
        if carried:
            assert new_slot["fx_recovery"] == prior
        else:
            assert "fx_recovery" not in new_slot

    def test_switch_off_neither_drops_nor_restamps_pair(self, monkeypatch):
        """开关关闭不门控搬运:已落盘的补算对与 L2/L3 场次记录同口径 —— 留在槽里、读侧
        不消费(fallback_rejected);重新打开后仍是首次那一对,不按关停后的新报价重盖。"""
        eng = LiveMonitorEngine()
        cache = self._holiday_cache(eng)
        first = dict(self._post_holiday_round(eng, cache, bjt="2026-10-09 04:02",
                                              price=7.07)["fx_recovery"])
        monkeypatch.setenv("FC_FX_FALLBACK", "0")
        slot = self._post_holiday_round(eng, cache, bjt="2026-10-09 04:07", price=7.09)
        assert slot["fx_recovery"] == first
        acc = osx.derive_target_accumulation(
            slot, target=TARGET, mode="us_same_day", cutoff_session="20261008",
            include_inflight=False, session_aware=True, fallback_enabled=False,
        )
        assert acc.fallback_rejected is True and acc.fx_growth is None
        monkeypatch.setenv("FC_FX_FALLBACK", "1")
        slot = self._post_holiday_round(eng, cache, bjt="2026-10-09 04:12", price=7.11)
        assert cache[CODE][candidates.LAST_FRESH_FX_KEY]["USDCNH"]["price"] == 7.11
        assert slot["fx_recovery"] == first


class TestClosedReferenceFrozenInMultiTarget:
    """多场已冻结参考场沿用首次价位，即使收到同场迟到报价，也只按整段补算一次。"""

    S1007 = "20261007"                         # 国庆最后一场:北京 10-08 04:00 收盘,映射多场目标 20261008
    PRE_TS = _et_ts("20260930", "1200")        # 节前最后一笔新鲜 FX(7.00)

    def _l3_1007(self, eng):
        """10-07 场 04:02 收盘轮落 L3(在岸假期停市,无 L1 / L2)。"""
        cache = _cache(last_fresh=_last_fresh(self.PRE_TS, price=7.00, et_date="20260930"))
        _run(eng, cache, session=self.S1007, bjt="2026-10-08 04:02")
        rec = osx.session_records(cache[CODE]["pending_estimates"][TARGET])[self.S1007]
        assert rec["fx_mode"] == osx.FX_MODE_NEUTRAL_REFERENCE
        assert osx.multi_session_gate(TARGET, "us_same_day") == "multi_session_target"
        return cache

    def _morning(self, eng, cache, bjt, price, *, pct=0.4, fx_session=None):
        """anchor 仍停在 10-07 场终值的一轮;新鲜 FX 默认与该场同一美东日(北京 12:00 前)。"""
        return _run(eng, cache, session=self.S1007, bjt=bjt,
                    fx_rates=_fresh_fx(session=fx_session or self.S1007, bjt=bjt,
                                       pct=pct, price=price))

    def _records(self, cache):
        slot = cache[CODE]["pending_estimates"][TARGET]
        return slot, osx.session_records(slot)

    def test_closed_l3_not_rerecorded_fresh_by_next_morning_fx(self):
        """09:35 新鲜 FX 不再把冻结场改记 fresh;槽级 rate / learning_block / fx_mode 与记录同为 L3,
        该场照常重记(不是跳过写入),展示章成对盖到冻结场。"""
        eng = LiveMonitorEngine()
        cache = self._l3_1007(eng)
        vr = self._morning(eng, cache, "2026-10-08 09:35", 7.12)
        slot, records = self._records(cache)
        rec = records[self.S1007]
        assert rec["fx_mode"] == osx.FX_MODE_NEUTRAL_REFERENCE and rec["fx_known"] is False
        assert rec["fx_pp"] == 0.0 and rec["raw_rate"] == rec["index_rate"] == 1.0
        assert rec["updated_at"] == "2026-10-08 09:35"
        assert slot["rate"] == 1.0 and vr.est_rate_raw == 1.0
        assert slot["learning_block"] == "fx_neutral_reference"
        assert slot["fx_mode"] == osx.FX_MODE_NEUTRAL_REFERENCE
        assert rec["display_rate"] == slot["display_rate"]

    def test_frozen_l3_pins_before_level_and_recovery_pair(self):
        """冻结场重记 L3 沿用首次 fx_level_before(节前 7.00):节后第一笔新鲜 FX 盖上补算对,
        更晚的报价不再改写 before 或补算对。"""
        eng = LiveMonitorEngine()
        cache = self._l3_1007(eng)
        self._morning(eng, cache, "2026-10-08 09:35", 7.12)
        first_after_ts = cache[CODE][candidates.LAST_FRESH_FX_KEY]["USDCNH"]["ts"]
        self._morning(eng, cache, "2026-10-08 09:40", 7.13)
        slot, records = self._records(cache)
        rec = records[self.S1007]
        assert rec["updated_at"] == "2026-10-08 09:40"
        assert rec["fx_level_before"] == 7.00 and rec["fx_level_before_ts"] == self.PRE_TS
        assert slot["fx_recovery"] == {
            "pair": "USDCNH", "level_before": 7.00, "ts_before": self.PRE_TS,
            "level_after": 7.12, "ts_after": first_after_ts,
        }
        acc = osx.derive_target_accumulation(
            slot, target=TARGET, mode="us_same_day", cutoff_session=self.S1007,
            include_inflight=False, session_aware=True,
        )
        assert acc.reference is True and acc.fx_recovered is True
        assert abs(float(acc.fx_growth) - 7.12 / 7.00) < 1e-12

    def test_frozen_pairing_after_et_date_flip_is_also_rejected(self):
        """旧版本留下的跨日错误配对，美东翻页后不能从冻结路径再次进入。"""
        eng = LiveMonitorEngine()
        cache = self._l3_1007(eng)
        self._morning(eng, cache, "2026-10-08 09:35", 7.12)
        assert "session_fx_quotes" not in cache[CODE]
        bad_ts = _et_ts(self.S1007, "2130")
        cache[CODE]["session_fx_quotes"] = {"usIXIC": {
            "session_date": self.S1007, "anchor_change_pct": 1.0, "captured_at": bad_ts,
            "quote": {"ts": bad_ts, "change_pct": .4},
        }}
        seen = []
        real = LiveMonitorEngine._calc_fx_adjustment

        def spy(self_, *args, **kwargs):
            out = real(self_, *args, **kwargs)
            seen.append(out)
            return out

        with patch.object(LiveMonitorEngine, "_calc_fx_adjustment", spy):
            self._morning(eng, cache, "2026-10-08 12:30", 7.14, fx_session="20261008")
        assert seen and all(result == (0.0, None) for result in seen)
        _slot, records = self._records(cache)
        assert records[self.S1007]["fx_mode"] == osx.FX_MODE_NEUTRAL_REFERENCE
        assert records[self.S1007]["updated_at"] == "2026-10-08 12:30"

    def test_next_session_in_same_target_keeps_its_own_l1(self):
        """同目标下一场(10-08)照常按自己的 L1 记 fresh,冻结场原样保留。"""
        eng = LiveMonitorEngine()
        cache = self._l3_1007(eng)
        self._morning(eng, cache, "2026-10-08 09:35", 7.12)
        frozen_rec = dict(self._records(cache)[1][self.S1007])
        assert frozen_rec["fx_mode"] == osx.FX_MODE_NEUTRAL_REFERENCE
        _run(eng, cache, session="20261008", change_pct=0.6, bjt="2026-10-09 04:02",
             fx_rates=_fresh_fx(session="20261008", bjt="2026-10-09 04:02", pct=0.2, price=7.15))
        _slot, records = self._records(cache)
        assert records["20261008"]["fx_mode"] == osx.FX_MODE_FRESH
        assert abs(records["20261008"]["fx_pp"] - 0.2) < 1e-9
        assert records[self.S1007] == frozen_rec

    def test_first_write_with_post_close_fresh_quote_is_reference(self):
        """首次写入，源时间已过收盘一分钟，不能凭同日或容差认定为本场。"""
        wall = datetime.strptime("2026-10-09 04:02", "%Y-%m-%d %H:%M").replace(
            tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        fx = {"USDCNH": {"pair": "USDCNH", "ts": wall - 60, "change_pct": 0.2, "price": 7.10,
                         "prev_close": 7.10 / 1.002, "source": "tencent"}}
        cache = _cache()
        _run(LiveMonitorEngine(), cache, session="20261008", bjt="2026-10-09 04:02", fx_rates=fx)
        rec = self._records(cache)[1]["20261008"]
        assert rec["fx_mode"] == osx.FX_MODE_NEUTRAL_REFERENCE and rec["fx_pp"] == 0.0
        assert not rec["fx_known"] and rec["learning_block"] == "fx_neutral_reference"
        assert "session_fx_quotes" not in cache[CODE]

    def test_closed_l2_session_keeps_recovery_after_rollover(self):
        """03:05 捕获、04:02 回补，09:35 的下一场报价只更新价位。"""
        eng = LiveMonitorEngine()
        cache = _cache()
        _run(eng, cache, session="20261008", bjt="2026-10-09 03:05", quote_time="1500",
             fx_rates=_fresh_fx(session="20261008", bjt="2026-10-09 03:05"))
        _run(eng, cache, session="20261008", bjt="2026-10-09 04:02", change_pct=1.1)
        assert self._records(cache)[1]["20261008"]["fx_mode"] == osx.FX_MODE_CLOSE_RECOVERY
        _run(eng, cache, session="20261008", bjt="2026-10-09 09:35", change_pct=1.1,
             fx_rates=_fresh_fx(session="20261008", bjt="2026-10-09 09:35", pct=0.05))
        rec = self._records(cache)[1]["20261008"]
        assert rec["fx_mode"] == osx.FX_MODE_CLOSE_RECOVERY and rec["fx_pp"] == .2
        assert rec["fx_ts"] == _et_ts("20261008", "1500")
        assert rec["fx_lag_seconds"] == 3600 and rec["raw_rate"] == 1.3

    def test_switch_off_rejects_post_close_amount_without_new_fallback(self, monkeypatch):
        eng = LiveMonitorEngine()
        cache = self._l3_1007(eng)
        before = dict(self._records(cache)[1][self.S1007])
        monkeypatch.setenv("FC_FX_FALLBACK", "0")
        vr = self._morning(eng, cache, "2026-10-08 09:35", 7.12)
        assert self._records(cache)[1][self.S1007] == before
        assert not vr.is_today_real and vr.fx_adjustment_pp == 0.0
        assert "session_fx_quotes" not in cache[CODE]

    def test_l1_frozen_only_for_real_us_anchor_closed_frozen_record(self, monkeypatch):
        """`_l1_frozen` 边界:代理锚、hk 锚、非隔夜、当前报价非最终、首次写入、开关关闭恒 False。"""
        eng = LiveMonitorEngine()
        cache = self._l3_1007(eng)
        entry = cache[CODE]

        def frozen(anchor="usIXIC", *, quote_time="1600", is_overseas=True, ent=entry):
            prices = {anchor: {"date": self.S1007, "change_pct": 1.0, "time": quote_time,
                               "volume": 1}}
            with patch("core.engine.monitor._now_bjt", return_value=datetime(2026, 10, 8, 9, 35)):
                return eng._l1_frozen({"algo_id": "INDEX", "anchor": anchor}, anchor, prices,
                                      "20260929", is_overseas, ent, code=CODE)

        assert frozen() is True
        assert frozen("sh513100") is False
        assert frozen("hkHSI") is False
        assert frozen(is_overseas=False) is False
        assert frozen(quote_time="1333") is False
        assert frozen(ent={"strategy": entry["strategy"]}) is False
        monkeypatch.setenv("FC_FX_FALLBACK", "0")
        assert frozen() is False

    def test_frozen_but_fallback_unreachable_keeps_l1_value(self):
        """冻结命中而保底分支返回 None(入口同源,理论不可达)时保留 L1 值,绝不把估值置空。"""
        eng = LiveMonitorEngine()
        cache = self._l3_1007(eng)
        calls = []
        real_frozen = LiveMonitorEngine._l1_frozen

        def spy(self_, *args, **kwargs):
            out = real_frozen(self_, *args, **kwargs)
            calls.append(out)
            return out

        with patch.object(LiveMonitorEngine, "_l1_frozen", spy), \
             patch.object(LiveMonitorEngine, "_fx_fallback_mode_and_adj", return_value=None):
            vr = self._morning(eng, cache, "2026-10-08 04:05", 7.12)
        assert True in calls
        assert abs(vr.est_rate_raw - 1.4) < 1e-9
        assert abs(cache[CODE]["pending_estimates"][TARGET]["rate"] - 1.4) < 1e-9

    def test_single_session_target_is_not_frozen_scope_b(self):
        """范围 B 锁定现状:冬令时单场目标 20261103 场 05:02 收盘轮命中 L2(03:00 报价距 05:00 收盘
        7200 s ≤ 7500,v1.12.9 放宽前落 L3)、照常学习;09:35 在岸报价换日，仍按原 L2 学习。
        单场不冻结(冻结只作用于多场目标)。"""
        session = target = "20261103"
        cache = _cache()
        cache[CODE]["actual"]["date"] = "2026-11-02"
        eng = LiveMonitorEngine()
        _run(eng, cache, session=session, bjt="2026-11-04 03:05", quote_time="1400",
             change_pct=0.9,
             fx_rates=_fresh_fx(session=session, bjt="2026-11-04 03:05", pct=0.1, price=7.10))
        _run(eng, cache, session=session, bjt="2026-11-04 05:02")
        slot = cache[CODE]["pending_estimates"][target]
        rec = osx.session_records(slot)[session]
        assert rec["fx_mode"] == osx.FX_MODE_CLOSE_RECOVERY
        assert rec["fx_lag_seconds"] == 7200 and abs(rec["fx_pp"] - 0.1) < 1e-9
        assert rec["learning_block"] is None and "learning_block" not in slot
        assert osx.multi_session_gate(target, "us_same_day") is None
        prices = {"usIXIC": {"date": session, "change_pct": 1.0, "time": "1600", "volume": 1}}
        with patch("core.engine.monitor._now_bjt", return_value=datetime(2026, 11, 4, 9, 35)):
            assert eng._l1_frozen(cache[CODE]["strategy"], "usIXIC", prices, "20261102", True,
                                  cache[CODE], code=CODE) is False
        _run(eng, cache, session=session, bjt="2026-11-04 09:35",
             fx_rates=_fresh_fx(session=session, bjt="2026-11-04 09:35", pct=0.02, price=7.11))
        slot = cache[CODE]["pending_estimates"][target]
        rec = osx.session_records(slot)[session]
        assert rec["fx_mode"] == osx.FX_MODE_CLOSE_RECOVERY and rec["fx_pp"] == .1
        assert rec["raw_rate"] == slot["rate"] == 1.1
        assert osx.slot_fx_learning_block(slot) is None and osx.slot_has_fallback_provenance(slot)

    def test_frozen_l3_keeps_multi_target_reference_without_fx_overlap(self):
        """多场目标前几场汇率已知、只有 10-07 场 L3:冻结后整目标走参考累计(各场纯指数复利 ×
        整段补算),不会出现「10-07 改记 fresh 取整个休市期 fx_pp」与其它场 fx_pp 叠加。"""
        eng = LiveMonitorEngine()
        cache = _cache()
        fresh_sessions = (
            ("20261001", "2026-10-02 04:02", 0.5, 7.00),
            ("20261002", "2026-10-03 04:02", -0.3, 7.01),
            ("20261005", "2026-10-06 04:02", 0.8, 7.02),
            ("20261006", "2026-10-07 04:02", 0.2, 7.03),
        )
        for session, bjt, change, price in fresh_sessions:
            _run(eng, cache, session=session, change_pct=change, bjt=bjt,
                 fx_rates=_fresh_fx(session=session, bjt=bjt, pct=0.1, price=price))
        _run(eng, cache, session=self.S1007, bjt="2026-10-08 04:02")
        self._morning(eng, cache, "2026-10-08 09:35", 7.12)
        slot, records = self._records(cache)
        assert [records[s]["fx_mode"] for s, *_ in fresh_sessions] == [osx.FX_MODE_FRESH] * 4
        assert records[self.S1007]["fx_mode"] == osx.FX_MODE_NEUTRAL_REFERENCE
        assert records[self.S1007]["fx_level_before"] == 7.03
        acc = osx.derive_target_accumulation(
            slot, target=TARGET, mode="us_same_day", cutoff_session=self.S1007,
            include_inflight=False, session_aware=True,
        )
        assert acc.reference is True and acc.fx_recovered is True
        assert acc.fx_unknown_sessions == [self.S1007]
        growth = 7.12 / 7.03
        for change in (0.5, -0.3, 0.8, 0.2, 1.0):
            growth *= 1 + change / 100
        assert abs(float(acc.rate) - (growth - 1) * 100) < 1e-3


class TestNonCompoundableSourceRecordsFit:
    """§6 270023 规则:多场目标下中选来源不可复利 → 改记 fit 候选为该场样本。"""

    @staticmethod
    def _write(*, est_source, candidate_rates, target=TARGET, session=SESSION,
               fit_fx_mode=None, fit_fx_pp=0.0, fit_fx_pair=None, bjt="2026-10-02 05:02"):
        slot = {}
        frozen = datetime.strptime(bjt, "%Y-%m-%d %H:%M")
        wall = frozen.replace(tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        with patch("core.engine.monitor._now_bjt", return_value=frozen), \
             patch("core.valuation.fx_quality.time", SimpleNamespace(time=lambda: wall)):
            written = LiveMonitorEngine._record_overseas_session(
                code="270023", name="广发全球精选(QDII)", is_overseas=True,
                strat={"algo_id": "INDEX", "anchor": "usINX"},
                prev_slot=None, new_slot=slot, est_trading_date=target,
                session_date=session, est_rate_raw=9.99, est_source=est_source,
                candidate_versions={"fit": "fit_fx_nav_v3"},
                fx_adjustment_pp=0.0, fx_pair=None,
                prices={"usINX": {"date": session, "change_pct": 1.0, "time": "1600",
                                  "volume": 1}},
                updated_at="2026-10-02 05:02",
                fx_mode=None,
                fx_recovery_meta={"record": None, "fit_fx_pp": fit_fx_pp,
                                  "fit_fx_pair": fit_fx_pair, "fit_fx_mode": fit_fx_mode},
                candidate_rates=candidate_rates, entry={},
            )
        return written, osx.session_records(slot).get(session)

    def test_multi_session_target_swaps_in_fit_candidate(self):
        written, rec = self._write(est_source="持仓穿透(海外)",
                                   candidate_rates={"fit": 1.0, "holding_top10": 9.99},
                                   fit_fx_mode=osx.FX_MODE_NEUTRAL_REFERENCE)
        assert written == SESSION
        assert rec["raw_method"] == "fit"
        assert rec["raw_source"] == "拟合(海外)"
        assert rec["raw_rate"] == 1.0                 # 不再是不可复利的 9.99
        assert rec["compoundable"] is True
        assert rec["fx_mode"] == osx.FX_MODE_NEUTRAL_REFERENCE
        assert rec["fx_known"] is False

    def test_single_session_target_keeps_incumbent_source(self):
        """单场目标不变:既有行为一字不动(仍记不可复利的中选源)。"""
        written, rec = self._write(est_source="持仓穿透(海外)",
                                   candidate_rates={"fit": 1.0, "holding_top10": 9.99},
                                   target="20260911", session="20260911",
                                   bjt="2026-09-12 05:02")
        assert written == "20260911"
        assert rec["raw_method"] == "holding_top10"
        assert rec["raw_rate"] == 9.99
        assert rec["compoundable"] is False

    def test_no_fit_candidate_keeps_incumbent(self):
        _written, rec = self._write(est_source="持仓穿透(海外)",
                                    candidate_rates={"holding_top10": 9.99})
        assert rec["raw_method"] == "holding_top10"
        assert rec["raw_rate"] == 9.99

    def test_compoundable_incumbent_untouched(self):
        _written, rec = self._write(est_source="拟合(海外)", candidate_rates={"fit": 9.99})
        assert rec["raw_method"] == "fit"
        assert rec["raw_rate"] == 9.99

    def test_switch_off_keeps_incumbent(self, monkeypatch):
        monkeypatch.setenv("FC_FX_FALLBACK", "0")
        _written, rec = self._write(est_source="持仓穿透(海外)",
                                    candidate_rates={"fit": 1.0, "holding_top10": 9.99})
        assert rec["raw_method"] == "holding_top10"
        assert "fx_mode" not in rec


class TestModelPairFollowsTheAnchorSession:
    """v1.16.0:模型估值代表的净值日只由 fit 锚的报价场次决定(此前混合估值还要看盘中估值 GSZ 是否同一天)。"""

    def test_pair_is_the_mapped_nav_day_and_the_session_day(self):
        eng = LiveMonitorEngine()
        strat = {"algo_id": "INDEX", "anchor": "usIXIC"}
        prices = {"usIXIC": {"date": SESSION, "change_pct": 1.0, "time": "1600"}}
        assert eng._model_effective_pair(CODE, strat, "20260929", prices, SESSION, True) == (TARGET, SESSION)

    def test_no_anchor_quote_falls_back_to_the_global_price_date(self):
        eng = LiveMonitorEngine()
        strat = {"algo_id": "INDEX", "anchor": "usIXIC"}
        assert eng._model_effective_pair(CODE, strat, "20260929", {}, SESSION, True) == (SESSION, "")


@pytest.mark.parametrize("hidden_pair", [False, True])
def test_old_conflict_survives_next_session_restart_and_late_official(hidden_pair):
    day, following = "20261103", "20261104"
    cache = _cache()
    cache[CODE]["actual"]["date"] = "2026-11-02"
    _run(LiveMonitorEngine(), cache, session=day, bjt="2026-11-04 05:02",
         fx_rates=_fresh_fx(session=day, bjt="2026-11-04 05:02"))
    entry = cache[CODE]
    prior = entry["pending_estimates"][day]
    rec = osx.session_records(prior)[day]
    rec.update(fx_ts=None, fx_source="")
    if hidden_pair:
        rec.update(fx_pp=0.0, fx_pair=None, index_rate=rec["raw_rate"])
    late = _et_ts(day, "2030")
    entry["session_fx_quotes"]["usIXIC"] = {
        "session_date": day, "anchor_change_pct": 1.0, "captured_at": late,
        "quote": {"ts": late, "change_pct": .2},
    }
    assert osx.session_fx_conflicts(rec, entry)
    _run(LiveMonitorEngine(), cache, session=following, bjt="2026-11-05 05:02",
         fx_rates=_fresh_fx(session=following, bjt="2026-11-05 05:02", pct=-.1))
    entry = json.loads(json.dumps(entry))
    assert entry["session_fx_quotes"]["usIXIC"]["session_date"] == following
    acc = osx.derive_target_accumulation(
        entry["pending_estimates"][day], target=day, mode="us_same_day",
        cutoff_session=day, include_inflight=False, entry=entry)
    assert not acc.available and acc.completeness_reason == osx.REASON_FX_SESSION_MISMATCH
    assert not osx.derive_base_chain(entry, target=following, mode="us_same_day",
                                     act_ymd="20261102", act_nav="1.5").available
    act = {"rate": 1.23, "date": "2026-11-03", "nav": 1.52}
    assert LiveMonitorEngine.pair_official(entry, code=CODE, name=NAME, act=act) == []
    assert not entry.get("error_history") and not entry.get("candidate_errors")
    assert entry["multi_session_diag"][-1]["block"] == osx.REASON_FX_SESSION_MISMATCH
    assert following in entry["pending_estimates"] and day not in entry["pending_estimates"]


def test_single_value_cache_still_funds_l2_when_the_first_refresh_is_after_close(monkeypatch):
    monkeypatch.setenv("FC_FX_FALLBACK", "1")
    day, bjt = "20261103", "2026-11-04 09:35"
    cache = _cache(last_fresh=_last_fresh(_et_ts(day, "1500"), et_date=day))
    cache[CODE]["actual"]["date"] = "2026-11-02"
    cache[CODE]["last_fresh_fx"]["USDCNH"].pop("captured_at")
    _run(LiveMonitorEngine(), cache, session=day, bjt=bjt, fx_rates=_fresh_fx(session=day, bjt=bjt, pct=-.1))
    entry = json.loads(json.dumps(cache[CODE]))
    slot = entry["pending_estimates"][day]
    rec = osx.session_records(slot)[day]
    assert slot["rate"] == rec["raw_rate"] == 1.15
    assert rec["fx_mode"] == osx.FX_MODE_CLOSE_RECOVERY and rec["fx_ts"] == _et_ts(day, "1500")
    assert not osx.slot_fx_learning_block(slot)


class TestUSCloseEvidence:
    code, name, day = "990863", "合成纳斯达克指数(QDII)", "20261103"

    @pytest.fixture(autouse=True)
    def setup(self, monkeypatch):
        monkeypatch.setenv("FC_FX_FALLBACK", "1")
        self.item = {"code": self.code, "name": self.name, "cost": "150", "shares": "100"}
        self.cache = {self.code: _cache()[CODE]}
        self.cache[self.code]["actual"]["date"] = "2026-11-02"

    def visit(self, hm, *, fx=None, stamp="1600", shadow_day=None):
        from core.timeutil import BJT, clock_override
        from web.services.api_service import project_valuation

        self.cache = json.loads(json.dumps(self.cache))
        engine = LiveMonitorEngine()
        engine._cycle_shadow_map = {self.code: ["usNDX"]}
        engine._cycle_replay_observations = []
        now = datetime.fromisoformat("2026-11-04 " + hm).replace(tzinfo=BJT)
        first = hm == "03:05"
        prices = {
            "usIXIC": {"date": self.day, "time": "1405" if first else "1600", "change_pct": .8 if first else 1.0},
            "usNDX": {"date": shadow_day or self.day, "time": "1405" if first else stamp,
                      "change_pct": .9 if first else 1.2},
        }
        with clock_override(now), patch("core.valuation.fx_quality.time", SimpleNamespace(time=now.timestamp)):
            row = engine._estimate_fund(self.item, self.cache, prices, {}, self.day, set(), fx_rates=fx or {})
            shown = project_valuation({"results": [row]}, self.cache, [self.item])[0][0]
        self.entry = self.cache[self.code]
        self.slot = self.entry["pending_estimates"][self.day]
        self.replay = {r["candidate"]: r for _, r in engine._cycle_replay_observations}
        return shown

    def seed(self):
        self.visit("03:05", fx=_fresh_fx(session=self.day, bjt="2026-11-04 03:05", pct=.1))
        assert self.slot["rate"] == .9 and self.slot["shadow"] == {"usNDX": 1.0}

    def pair(self):
        self.entry = json.loads(json.dumps(self.entry))
        return LiveMonitorEngine.pair_official(
            self.entry, code=self.code, name=self.name,
            act={"date": "2026-11-03", "rate": 1.3, "base_nav": 1.5, "nav": 1.5195},
        )

    @pytest.mark.parametrize("stamp,shadow_day,eligible", [
        ("1600", None, True), ("1559", None, False), ("", None, False),
        ("1660", None, False), ("1600", "20261102", False),
    ])
    def test_each_index_needs_its_own_final_quote(self, stamp, shadow_day, eligible):
        self.seed()
        for hm, fx in (("05:02", {}), ("09:35", _fresh_fx(session=self.day, bjt="2026-11-04 09:35", pct=.02))):
            shown = self.visit(hm, fx=fx, stamp=stamp, shadow_day=shadow_day)
            assert shown["est_rate"] == 1.1
            assert self.replay["fit"]["eligible"] and self.replay["fit"]["pipeline_health"]["fx_ok"]
            if eligible:
                assert self.slot["shadow"]["usNDX"] == 1.3
                obs = self.replay["shadow:usNDX"]
                assert obs["eligible"] and obs["estimate"] == 1.3 and obs["pipeline_health"]["fx_ok"]
            else:
                assert "shadow:usNDX" not in self.replay
        assert self.pair() == [self.day]
        assert self.entry["candidate_errors"]["fit"][-1]["est"] == 1.1
        learned = self.entry.get("shadow_errors", {}).get("usNDX", [])
        assert [row["est"] for row in learned] == ([1.3] if eligible else [])

    @pytest.mark.parametrize("reopen", [False, True])
    def test_disabled_never_pairs_intraday_even_after_restart(self, monkeypatch, reopen):
        monkeypatch.setenv("FC_FX_FALLBACK", "0")
        self.seed()
        for hm, fx in (("05:02", {}), ("09:35", _fresh_fx(session=self.day, bjt="2026-11-04 09:35", pct=.02))):
            shown = self.visit(hm, fx=fx)
            assert shown["est_rate"] is None and shown["est_nav"] is None
            assert shown["est_accumulation"].get("partial_rate") is None
            assert self.slot["sessions"][self.day]["phase"] == "inflight"
            assert not self.entry.get("session_fresh_fx")
        if reopen:
            monkeypatch.setenv("FC_FX_FALLBACK", "1")
        assert self.pair() == []
        assert self.entry["multi_session_diag"][-1]["block"] == "final_quote_missing"
        assert not self.entry.get("pending_estimates")
        for table in ("error_history", "candidate_errors", "shadow_errors", "model_shadow_errors"):
            assert not self.entry.get(table)

    def test_disable_after_capture_rejects_history_but_accepts_live_terminal(self, monkeypatch):
        self.seed()
        monkeypatch.setenv("FC_FX_FALLBACK", "0")
        assert self.visit("05:02")["est_rate"] is None
        fresh = _fresh_fx(session=self.day, bjt="2026-11-04 05:02", pct=.1)
        assert self.visit("05:03", fx=fresh)["est_rate"] == 1.1
        assert self.pair() == [self.day]
        assert self.entry["shadow_errors"]["usNDX"][-1]["est"] == 1.3

    def test_reference_never_makes_shadow_or_replay_eligible(self):
        self.seed()
        for key in ("last_fresh_fx", "session_fresh_fx"):
            self.entry.pop(key, None)
        shown = self.visit("05:02")
        assert shown["est_accumulation"]["reference"]
        assert not self.replay["fit"]["eligible"] and not self.replay["fit"]["pipeline_health"]["fx_ok"]
        assert "shadow:usNDX" not in self.replay
        assert self.pair() == []
