"""v1.10.23 假期 FX 保底分层:`candidates.bind_last_fresh_fx` / `close_recovery_fx` 单测。

设计稿 `docs/LOGIC.md` §5.2 / §4 L2:
- `bind_last_fresh_fx` 只留痕「最后一次新鲜 FX」,不参与任何估值判定;
- `close_recovery_fx` 是 L2 的唯一判据:同 pair、同美东日、滞后 ∈ [0, 7500](v1.12.9 起;此前 3900)、报价非未来。
"""
from datetime import datetime
from zoneinfo import ZoneInfo

from core.valuation import candidates

_ET = ZoneInfo("America/New_York")


def _et_ts(ymd, hhmm, second=0):
    return datetime.strptime(f"{ymd}{hhmm}", "%Y%m%d%H%M").replace(
        tzinfo=_ET, second=second).timestamp()


def _quote(ts, *, pct=0.12, price=7.1, source="tencent"):
    return {"pair": "USDCNH", "ts": ts, "change_pct": pct, "price": price,
            "prev_close": price / (1 + pct / 100), "source": source}


class TestBindLastFreshFx:
    def test_records_fresh_quote_with_et_date_and_source(self, monkeypatch):
        ts = _et_ts("20260919", "1459", 55)       # 14:59:55 ET = 02:59:55 BJT 次日
        # 新鲜度(15 分钟)按注入钟判定:该 ts 相对真实钟早已过期。
        monkeypatch.setattr(candidates.fx_quality.time, "time", lambda: ts + 60)
        entry = {}
        candidates.bind_last_fresh_fx(entry, {"USDCNH": _quote(ts)}, ["usIXIC"])
        rec = entry["last_fresh_fx"]["USDCNH"]
        assert rec["ts"] == ts
        assert rec["et_date"] == "20260919"
        assert rec["source"] == "tencent"
        assert rec["change_pct"] == 0.12
        assert rec["captured_at"] > 0

    def test_stale_quote_not_recorded(self):
        """超 15 分钟(fx_quote_is_current 契约)的报价不留痕,旧记录保持不动。"""
        import time
        entry = {"last_fresh_fx": {"USDCNH": {"ts": 1.0, "price": 7.0, "change_pct": 0.0,
                                              "source": "x", "et_date": "20260101",
                                              "captured_at": 1.0}}}
        stale = _quote(time.time() - 3600)
        candidates.bind_last_fresh_fx(entry, {"USDCNH": stale}, ["usIXIC"])
        assert entry["last_fresh_fx"]["USDCNH"]["ts"] == 1.0

    def test_anchor_filter_limits_pairs(self):
        import time
        now = time.time()
        entry = {}
        candidates.bind_last_fresh_fx(
            entry, {"USDCNH": _quote(now), "HKDCNH": _quote(now, price=0.9)}, ["usIXIC"])
        assert set(entry["last_fresh_fx"]) == {"USDCNH"}

    def test_domestic_anchor_writes_nothing(self):
        entry = {}
        candidates.bind_last_fresh_fx(entry, {"USDCNH": _quote(1.0)}, ["sh000300"])
        assert "last_fresh_fx" not in entry

    def test_same_quote_keeps_first_capture_and_entry_unchanged(self, monkeypatch):
        """同一笔报价下一轮再绑:记录与场次历史逐字不变,captured_at 停在首次采集,分片不因此重写。"""
        import copy

        from core.money import same_persisted

        ts = _et_ts("20261023", "1030")
        entry = {}
        monkeypatch.setattr(candidates.fx_quality.time, "time", lambda: ts + 5)
        candidates.bind_last_fresh_fx(entry, {"USDCNH": _quote(ts)}, ["usIXIC"])
        before = copy.deepcopy(entry)
        monkeypatch.setattr(candidates.fx_quality.time, "time", lambda: ts + 35)
        candidates.bind_last_fresh_fx(entry, {"USDCNH": _quote(ts)}, ["usIXIC"])

        assert entry == before
        assert same_persisted(entry, before)
        assert entry[candidates.LAST_FRESH_FX_KEY]["USDCNH"]["captured_at"] == ts + 5

    def test_new_quote_ts_replaces_record_and_capture_time(self, monkeypatch):
        first, second = _et_ts("20261023", "1030"), _et_ts("20261023", "1031")
        entry = {}
        monkeypatch.setattr(candidates.fx_quality.time, "time", lambda: first + 5)
        candidates.bind_last_fresh_fx(entry, {"USDCNH": _quote(first)}, ["usIXIC"])
        monkeypatch.setattr(candidates.fx_quality.time, "time", lambda: second + 5)
        candidates.bind_last_fresh_fx(entry, {"USDCNH": _quote(second, price=7.2)}, ["usIXIC"])

        rec = entry[candidates.LAST_FRESH_FX_KEY]["USDCNH"]
        assert (rec["ts"], rec["price"], rec["captured_at"]) == (second, 7.2, second + 5)
        assert [item["ts"] for item in entry[candidates.SESSION_FRESH_FX_KEY]["USDCNH"]["20261023"]] == [second]

    def test_same_ts_revised_fields_still_overwrite(self, monkeypatch):
        """同一 ts 但价位 / 来源被修订不算同一笔:照旧覆盖并刷新采集时刻。"""
        ts = _et_ts("20261023", "1030")
        entry = {}
        monkeypatch.setattr(candidates.fx_quality.time, "time", lambda: ts + 5)
        candidates.bind_last_fresh_fx(entry, {"USDCNH": _quote(ts, price=7.1)}, ["usIXIC"])
        monkeypatch.setattr(candidates.fx_quality.time, "time", lambda: ts + 35)
        candidates.bind_last_fresh_fx(entry, {"USDCNH": _quote(ts, price=7.11, source="push2")}, ["usIXIC"])

        rec = entry[candidates.LAST_FRESH_FX_KEY]["USDCNH"]
        assert (rec["price"], rec["source"], rec["captured_at"]) == (7.11, "push2", ts + 35)
        sessions = entry[candidates.SESSION_FRESH_FX_KEY]["USDCNH"]["20261023"]
        assert [(item["price"], item["source"]) for item in sessions] == [(7.11, "push2")]

    def test_saved_record_without_capture_time_is_rewritten(self, monkeypatch):
        """旧记录缺合法 captured_at 时不沿用,本轮补写完整记录。"""
        ts = _et_ts("20261023", "1030")
        monkeypatch.setattr(candidates.fx_quality.time, "time", lambda: ts + 5)
        entry = {}
        candidates.bind_last_fresh_fx(entry, {"USDCNH": _quote(ts)}, ["usIXIC"])
        entry[candidates.LAST_FRESH_FX_KEY]["USDCNH"].pop("captured_at")
        monkeypatch.setattr(candidates.fx_quality.time, "time", lambda: ts + 35)
        candidates.bind_last_fresh_fx(entry, {"USDCNH": _quote(ts)}, ["usIXIC"])

        assert entry[candidates.LAST_FRESH_FX_KEY]["USDCNH"]["captured_at"] == ts + 35

    def test_keeps_quotes_by_session_when_latest_moves_forward(self, monkeypatch):
        """节后新报价更新 latest 时，假期前 session 的 L2 证据仍可精确取回。"""
        before = _et_ts("20260930", "1459", 55)
        after = _et_ts("20261008", "1459", 55)
        entry = {}
        monkeypatch.setattr(candidates.fx_quality.time, "time", lambda: before + 60)
        candidates.bind_last_fresh_fx(entry, {"USDCNH": _quote(before, price=7.0)}, ["usIXIC"])
        monkeypatch.setattr(candidates.fx_quality.time, "time", lambda: after + 60)
        candidates.bind_last_fresh_fx(entry, {"USDCNH": _quote(after, price=7.1)}, ["usIXIC"])

        assert entry[candidates.LAST_FRESH_FX_KEY]["USDCNH"]["ts"] == after
        sessions = entry[candidates.SESSION_FRESH_FX_KEY]["USDCNH"]
        assert set(sessions) == {"20260930", "20261008"}
        recovered = candidates.close_recovery_fx(
            entry, "usIXIC", "20260930", now=after + 60,
        )
        assert recovered is not None and recovered["ts"] == before

    def test_session_history_is_bounded(self, monkeypatch):
        entry = {}
        for day in range(1, candidates.SESSION_FRESH_FX_MAX_DAYS + 3):
            ymd = f"202609{day:02d}"
            ts = _et_ts(ymd, "1459", 55)
            monkeypatch.setattr(candidates.fx_quality.time, "time", lambda ts=ts: ts + 60)
            candidates.bind_last_fresh_fx(entry, {"USDCNH": _quote(ts)}, ["usIXIC"])
        sessions = entry[candidates.SESSION_FRESH_FX_KEY]["USDCNH"]
        assert len(sessions) == candidates.SESSION_FRESH_FX_MAX_DAYS
        assert "20260901" not in sessions and "20260918" in sessions

    def test_regular_close_keeps_last_quote_before_close(self, monkeypatch):
        """16:05 的同日新报价不能覆盖 15:59 这笔常规收盘 L2 证据。"""
        day = "20260930"
        before = _et_ts(day, "1559")
        after = _et_ts(day, "1605")
        entry = {}
        for ts in (before, after):
            monkeypatch.setattr(candidates.fx_quality.time, "time", lambda ts=ts: ts + 30)
            candidates.bind_last_fresh_fx(entry, {"USDCNH": _quote(ts)}, ["usIXIC"])

        recovered = candidates.close_recovery_fx(
            entry, "usIXIC", day, now=after + 60, close_hhmm="1600",
        )
        assert recovered is not None and recovered["ts"] == before
        assert recovered["lag_seconds"] == 60

    def test_half_day_close_keeps_last_quote_before_close(self, monkeypatch):
        """13:05 的同日新报价不能覆盖 12:59 这笔半日盘收盘 L2 证据。"""
        day = "20261127"
        before = _et_ts(day, "1259")
        after = _et_ts(day, "1305")
        entry = {}
        for ts in (before, after):
            monkeypatch.setattr(candidates.fx_quality.time, "time", lambda ts=ts: ts + 30)
            candidates.bind_last_fresh_fx(entry, {"USDCNH": _quote(ts)}, ["usIXIC"])

        recovered = candidates.close_recovery_fx(
            entry, "usIXIC", day, now=after + 60, close_hhmm="1300",
        )
        assert recovered is not None and recovered["ts"] == before
        assert recovered["lag_seconds"] == 60

    def test_legacy_single_session_record_remains_readable(self):
        """首版 session_fresh_fx 的 day→单 record 缓存平滑升级，不要求先重写。"""
        day = "20260930"
        ts = _et_ts(day, "1559")
        record = {
            "ts": ts, "price": 7.1, "prev_close": 7.09, "change_pct": 0.12,
            "source": "tencent", "et_date": day, "captured_at": ts,
        }
        entry = {candidates.SESSION_FRESH_FX_KEY: {"USDCNH": {day: record}}}
        recovered = candidates.close_recovery_fx(
            entry, "usIXIC", day, now=ts + 3600, close_hhmm="1600",
        )
        assert recovered is not None and recovered["ts"] == ts


def _entry_with(ts, *, pct=0.12, et_date="20260918", source="tencent"):
    return {"last_fresh_fx": {"USDCNH": {
        "ts": ts, "price": 7.1, "prev_close": 7.09, "change_pct": pct,
        "source": source, "et_date": et_date, "captured_at": ts}}}


class TestCloseRecoveryFx:
    NOW = _et_ts("20260918", "2300")      # 该场收盘后,远晚于任何被测报价

    def test_lag_3605_accepted(self):

        ts = _et_ts("20260918", "1459", 55)
        out = candidates.close_recovery_fx(
            _entry_with(ts), "usIXIC", "20260918", now=self.NOW)
        assert out is not None
        assert out["pair"] == "USDCNH"
        assert out["lag_seconds"] == 3605
        assert out["change_pct"] == 0.12
        assert out["source"] == "tencent"

    def test_lag_7200_accepted_winter_onshore_shape(self):
        """16:00 − 14:00 = 7200 s ≤ 7500 → 命中:冬令时在岸 03:00 末笔(14:00 ET)距 05:00 CST 收盘的
        实测形态;v1.12.9 放宽前(上限 3900)这一笔被拒、整季收盘轮落 L3。"""
        ts = _et_ts("20260918", "1400")
        out = candidates.close_recovery_fx(
            _entry_with(ts), "usIXIC", "20260918", now=self.NOW)
        assert out is not None
        assert out["lag_seconds"] == 7200
        assert out["change_pct"] == 0.12

    def test_lag_7500_boundary_accepted(self):
        ts = _et_ts("20260918", "1600") - 7500
        out = candidates.close_recovery_fx(
            _entry_with(ts), "usIXIC", "20260918", now=self.NOW)
        assert out is not None and out["lag_seconds"] == 7500

    def test_lag_7501_rejected(self):
        ts = _et_ts("20260918", "1600") - 7501
        assert candidates.close_recovery_fx(
            _entry_with(ts), "usIXIC", "20260918", now=self.NOW) is None

    def test_cross_et_day_rejected(self):
        """报价落在前一美东日 → 拒(不跨 session)。"""
        ts = _et_ts("20260917", "1530")
        assert candidates.close_recovery_fx(
            _entry_with(ts, et_date="20260917"), "usIXIC", "20260918", now=self.NOW) is None

    def test_future_quote_rejected(self):
        ts = _et_ts("20260918", "1530")
        assert candidates.close_recovery_fx(
            _entry_with(ts), "usIXIC", "20260918", now=ts - 60) is None

    def test_pair_mismatch_rejected(self):
        """hk 锚查 HKDCNH,entry 只有 USDCNH → None。"""
        ts = _et_ts("20260918", "1530")
        assert candidates.close_recovery_fx(
            _entry_with(ts), "hkHSI", "20260918", now=self.NOW) is None

    def test_legacy_entry_without_key_returns_none(self):
        assert candidates.close_recovery_fx({}, "usIXIC", "20260918", now=self.NOW) is None

    def test_clamped_pct_rejected(self):
        ts = _et_ts("20260918", "1530")
        assert candidates.close_recovery_fx(
            _entry_with(ts, pct=2.0), "usIXIC", "20260918", now=self.NOW) is None

    def test_negative_lag_rejected(self):
        """报价晚于收盘时刻(盘后 17:05 打印)→ lag < 0 → 拒。"""
        ts = _et_ts("20260918", "1705")
        assert candidates.close_recovery_fx(
            _entry_with(ts), "usIXIC", "20260918", now=self.NOW) is None

    def test_half_day_close_hhmm_shifts_window(self):
        """半日盘 13:00 收盘:12:00 那笔对 1600 超窗,对 1300 命中。"""
        ts = _et_ts("20261127", "1200")
        entry = _entry_with(ts, et_date="20261127")
        now = _et_ts("20261127", "2300")
        assert candidates.close_recovery_fx(entry, "usIXIC", "20261127", now=now, close_hhmm="1600") is None
        assert candidates.close_recovery_fx(entry, "usIXIC", "20261127", now=now)["lag_seconds"] == 3600
        out = candidates.close_recovery_fx(entry, "usIXIC", "20261127", now=now,
                                           close_hhmm="1300")
        assert out is not None and out["lag_seconds"] == 3600

    def test_et_date_contradicting_ts_rejected(self):
        """脏 cache:et_date 与 ts 自相矛盾 → 不采信。"""
        ts = _et_ts("20260917", "1530")
        assert candidates.close_recovery_fx(
            _entry_with(ts, et_date="20260918"), "usIXIC", "20260918", now=self.NOW) is None


def test_us_close_cutoff_applies_to_source_time_and_legacy_pairs(monkeypatch):
    """同一美东日期内，常规盘、半日盘都按当地收盘秒截断，旧记录也重验。"""
    import json

    for day, hhmm in (("20261001", "1600"), ("20261103", "1600"),
                      ("20261127", "1300"), ("20280703", "1300")):
        close = _et_ts(day, hhmm)
        prices = {"usINX": {"date": day, "change_pct": 1.1}}
        entry = {}
        # 收盘后才拿到的收盘价有效；未来容差不允许跨过收盘线。
        monkeypatch.setattr(candidates.fx_quality.time, "time", lambda: close + 30)
        for delta, pct in ((-1, .1), (0, .2), (1, .3)):
            fx = {"USDCNH": _quote(close + delta, pct=pct)}
            expected = (pct, "USDCNH") if delta <= 0 else (None, None)
            assert candidates.fx_pct_for_anchor("usINX", fx, session_date=day) == expected
            bound = candidates.bind_session_fx(entry, prices, fx)
            assert candidates.fx_pct_for_anchor(
                "usINX", bound, session_date=day, anchor_change_pct=1.1,
            ) == (min(pct, .2), "USDCNH")
        saved = json.loads(json.dumps(entry))["session_fx_quotes"]["usINX"]
        assert saved["quote"]["ts"] == close
        usable = candidates.fx_quality.frozen_fx_quote_is_usable
        assert usable(saved, "usINX", day, 1.1, now=close + 3600)
        assert not usable(saved, "usINX", day, 1.1, now=close - 1)
        saved["quote"]["ts"] = close + 1
        assert not usable(saved, "usINX", day, 1.1, now=close + 3600)


def test_us_pair_refresh_does_not_roll_back_or_extend_capture(monkeypatch):
    day, anchor = "20261103", "usIXIC"
    close = _et_ts(day, "1600")
    prices = {anchor: {"date": day, "change_pct": 1.1}}
    entry = {}
    for delta, pct in ((0, .2), (-60, .1), (0, .2), (1, .3), (2, 2.0)):
        clock = close + 60 + abs(delta)
        monkeypatch.setattr(candidates.fx_quality.time, "time", lambda: clock)
        quote = _quote(close + delta, pct=pct, source="push2" if delta else "tencent")
        if delta > 0:
            quote.pop("prev_close")
        rates = candidates.bind_session_fx(entry, prices, {"USDCNH": quote})
        candidates.bind_last_fresh_fx(entry, rates)
        saved = entry["session_fx_quotes"][anchor]
        assert (saved["captured_at"], saved["quote"]["ts"]) == (close + 60, close)
        assert candidates.fx_pct_for_anchor(
            anchor, rates, session_date=day, anchor_change_pct=1.1,
        ) == (.2, "USDCNH")
        assert entry["last_fresh_fx"]["USDCNH"]["ts"] == close + (delta > 0)
    assert candidates.close_recovery_fx(entry, anchor, day, now=close + 600)["change_pct"] == .2


def test_us_session_holiday_freshness_and_pinned_clock(monkeypatch):
    from core.valuation import fx_quality

    for day in ("20260919", "20261225"):
        ts = _et_ts(day, "1230")
        assert not fx_quality.fx_quote_matches_session(_quote(ts), "usIXIC", day)
        assert candidates.close_recovery_fx(
            _entry_with(ts, et_date=day), "usIXIC", day, now=ts + 18000) is None
    day = "20261103"
    ts = _et_ts(day, "1500")
    prices = {"usIXIC": {"date": day, "change_pct": 1.0}}
    for age in (-61, -60, 900, 901):
        now = ts + age
        entry = {}
        rates = candidates.bind_session_fx(entry, prices, {"USDCNH": _quote(ts)}, now=now)
        monkeypatch.setattr(fx_quality.time, "time", lambda: ts + 3600)
        candidates.bind_last_fresh_fx(entry, rates)
        expected = -60 <= age <= 900
        assert ("session_fx_quotes" in entry) is expected
        assert ("last_fresh_fx" in entry) is expected
        assert (candidates.fx_pct_for_anchor("usIXIC", rates, session_date=day)[1] is not None) is expected


def test_last_fresh_only_upgrade_keeps_the_close_sample_after_restart():
    import json

    day = "20261103"
    for next_day, hhmm in ((day, "2030"), ("20261104", "1100")):
        before = _et_ts(day, "1500")
        entry = _entry_with(before, et_date=day, pct=.15)
        stamp = _et_ts(next_day, hhmm)
        fx = {"USDCNH": _quote(stamp, pct=-.2), "_fx_now": stamp}
        candidates.bind_last_fresh_fx(entry, fx)
        entry = json.loads(json.dumps(entry))
        assert entry["last_fresh_fx"]["USDCNH"]["ts"] == stamp
        prior = candidates.close_recovery_fx(entry, "usIXIC", day, now=stamp)
        assert prior and prior["ts"] == before and prior["change_pct"] == .15
        assert prior["lag_seconds"] == 3600
