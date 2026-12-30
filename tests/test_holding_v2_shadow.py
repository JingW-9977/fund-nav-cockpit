"""holding_top10_v2 影子变体(2026-10 V2):休市腿日历确认 0 收益、日韩腿 FX 中性、离群守卫。

锁住:① raw(build_holding_top10_candidate / 槽 raw 键 / 诊断 raw 子键 / 主估值)含日韩行时逐位不变;
② 逐腿对照目标净值日:日历确认整日休市 → holiday_zero(same / next 两种 US 模式),开市缺报价 →
missing_quote,日历未覆盖 → session_unconfirmed,单一会计日但过期同样逐腿处理,lead 维持 mixed;
③ 离群守卫分市场上限;④ v2 自己的诊断指纹,换仓只清 v2,配对只认当前指纹;⑤ 只进
model_shadow_errors['holding_top10_v2'],不进 RUNTIME 名单 / terminal / 证据账本。
"""
import time

import pytest

from core.engine import monitor as monitor_module
from core.engine.monitor import LiveMonitorEngine
from core.valuation import evaluation, holding_basket, nav_alignment, session_schedule
from tests.valuation_fixtures import fx_at_session, session_timestamp

SAME = nav_alignment.NAV_DAY_MODE_US_SAME
NEXT = nav_alignment.NAV_DAY_MODE_US_NEXT
TS = time.time()
FX = {"USDCNH": {"change_pct": 0.2}, "HKDCNH": {"change_pct": -0.1}}
_CUR = {"CN": "CNY", "HK": "HKD", "US": "USD", "JP": "JPY", "KR": "KRW"}
V2 = holding_basket.V2_MODEL_NAME
RAW = holding_basket.MODEL_NAME


def _leg(code, market, pct, chg, qdate, *, quote_code=None, fresh=True):
    row = {"code": code, "name": code, "position_pct": pct, "market": market,
           "currency": _CUR[market], "change_pct": chg, "quote_date": qdate}
    if quote_code:
        row["quote_code"] = quote_code
    if fresh:
        row.update({"_quote_refreshed": True, "_quote_refresh_ts": TS})
    return row


def _aligned_fx(rows, fx=FX):
    day = next((r["quote_date"] for r in rows if r.get("market") == "US"), None)
    if not day or "USDCNH" not in fx:
        return fx
    ts = session_timestamp(day)
    return {**fx, "USDCNH": {**fx["USDCNH"], "ts": ts}, "_fx_now": ts}


def _v2(rows, target, mode=SAME, fx=FX):
    return holding_basket.build_holding_top10_v2_candidate(
        rows, target_nav_date=target, fx_rates=_aligned_fx(rows, fx), us_nav_day_mode=mode,
    )


def _missing(snap):
    return {m["code"]: m["reason"] for m in snap["missing_quotes"]}


class TestRawGolden:
    def test_raw_market_table_is_untouched(self):
        assert holding_basket.normalize_market("JP") == ""
        assert holding_basket.normalize_market("KR") == ""
        assert set(holding_basket._MARKET_ALIASES.values()) == {"CN", "HK", "US"}

    def test_raw_output_identical_when_rows_carry_jp_kr_quotes(self):
        common = [
            _leg("AMAT", "US", 2.9, 1.0, "20261016"),
            _leg("688361", "CN", 3.07, 2.0, "20261016", quote_code="sh688361"),
            _leg("02513", "HK", 9.01, 4.5, "20261016"),
        ]
        jpkr_default = [  # 默认适配器产出:日韩 --/-- 行无身份、无行情
            {"code": "285A", "name": "KIOXIA", "position_pct": 3.12, "newtexch": "--", "texch": "--"},
            {"code": "000660", "name": "SK海力士", "position_pct": 2.72, "newtexch": "--", "texch": "--"},
        ]
        jpkr_v2 = [  # v2 opt-in 产出:同两行补上 JP / KR 身份与行情
            {**jpkr_default[0], **_leg("285A", "JP", 3.12, 3.84, "20261016"), "name": "KIOXIA",
             "quote_code": "jp285A"},
            {**jpkr_default[1], **_leg("000660", "KR", 2.72, 0.79, "20261016"), "name": "SK海力士",
             "quote_code": "kr000660"},
        ]
        for mode in (SAME, NEXT):
            plain = holding_basket.build_holding_top10_candidate(
                common + jpkr_default, fx_rates=_aligned_fx(common), us_nav_day_mode=mode)
            with_v2_rows = holding_basket.build_holding_top10_candidate(
                common + jpkr_v2, fx_rates=_aligned_fx(common), us_nav_day_mode=mode)
            assert with_v2_rows == plain
            assert _missing(plain) == {"285A": "unknown_market", "000660": "unknown_market"}


class TestV2Builder:
    def test_same_day_all_markets_with_fx_neutral_jp_kr(self):
        rows = [
            _leg("AMAT", "US", 10.0, 1.0, "20261016"),
            _leg("02513", "HK", 10.0, 2.0, "20261016"),
            _leg("688361", "CN", 10.0, -1.0, "20261016", quote_code="sh688361"),
            _leg("285A", "JP", 10.0, 3.0, "20261016"),
            _leg("000660", "KR", 10.0, -2.0, "20261016"),
        ]
        snap = _v2(rows, "20261016")
        us = (1.01 * 1.002 - 1) * 100
        hk = (1.02 * 0.999 - 1) * 100
        expected = (10 * us + 10 * hk + 10 * -1.0 + 10 * 3.0 + 10 * -2.0) / 100
        assert snap["eligible"] is True
        assert snap["model"] == V2 and snap["formula_version"] == holding_basket.V2_FORMULA_VERSION
        assert snap["basket_nav_date"] == "20261016" and snap["target_nav_date"] == "20261016"
        assert snap["rate"] == pytest.approx(round(expected, 4))
        assert snap["quote_coverage_ratio"] == 1.0
        assert snap["fx_neutral_markets"] == ["JP", "KR"]
        assert "fx_neutral_approx" in snap["diagnostics"]
        assert snap["holiday_zero_markets"] == []

    @pytest.mark.parametrize("mode,target,us_quote", [
        (SAME, "20260907", "20260904"),   # Labor Day:same 模式目标 09-07,US 停在 09-04
        (NEXT, "20260908", "20260904"),   # next 模式目标 09-08 ← US 09-07 场(休市)
    ])
    def test_us_holiday_leg_is_zero_with_weight_kept(self, mode, target, us_quote):
        rows = [
            _leg("AMD", "US", 30.0, 2.0, us_quote),
            _leg("MU", "US", 30.0, -1.0, us_quote),
            _leg("688361", "CN", 20.0, 1.5, target, quote_code="sh688361"),
        ]
        snap = _v2(rows, target, mode)
        assert snap["eligible"] is True
        assert snap["basket_nav_date"] == target
        assert snap["rate"] == pytest.approx(20.0 * 1.5 / 100)
        assert snap["quote_coverage_ratio"] == 1.0
        assert snap["holiday_zero_markets"] == ["US"]
        assert "holiday_zero:US" in snap["diagnostics"]
        assert snap["sleeves"]["US"]["contribution_pp"] == 0.0
        raw = holding_basket.build_holding_top10_candidate(rows, fx_rates=_aligned_fx(rows), us_nav_day_mode=mode)
        assert raw["eligible"] is False and "mixed_nav_dates" in raw["diagnostics"]

    @pytest.mark.parametrize("mode,target", [(SAME, "20261019"), (NEXT, "20261020")])
    def test_us_open_session_not_yet_quoted_is_missing_quote(self, mode, target):
        rows = [
            _leg("AMD", "US", 50.0, 2.0, "20261016"),
            _leg("688361", "CN", 50.0, 1.0, target, quote_code="sh688361"),
        ]
        snap = _v2(rows, target, mode)
        assert _missing(snap) == {"AMD": "missing_quote"}
        assert snap["quote_coverage_ratio"] == 0.5
        assert snap["eligible"] is False and snap["holiday_zero_markets"] == []

    def test_hk_full_close_day_after_chung_yeung(self):
        rows = [
            _leg("02513", "HK", 9.0, 4.0, "20261016"),
            _leg("MU", "US", 50.0, 1.0, "20261019"),
        ]
        snap = _v2(rows, "20261019", SAME, fx={"USDCNH": {"change_pct": 0.0}})
        assert snap["holiday_zero_markets"] == ["HK"]
        assert snap["basket_nav_date"] == "20261019" and snap["eligible"] is True
        assert snap["rate"] == pytest.approx(0.5)

    def test_uncovered_calendar_year_is_session_unconfirmed(self, monkeypatch):
        monkeypatch.setattr(session_schedule, "_HK_FULL_CLOSE", {})
        rows = [
            _leg("02513", "HK", 30.0, 4.0, "20261016"),
            _leg("688361", "CN", 70.0, 1.0, "20261019", quote_code="sh688361"),
        ]
        snap = _v2(rows, "20261019")
        assert _missing(snap) == {"02513": "session_unconfirmed"}
        assert snap["quote_coverage_ratio"] == 0.7
        assert snap["holiday_zero_markets"] == []

    def test_japan_holiday_does_not_create_mixed_dates(self):
        rows = [
            _leg("285A", "JP", 10.0, 3.0, "20261102"),
            _leg("688361", "CN", 60.0, 1.0, "20261103", quote_code="sh688361"),
        ]
        snap = _v2(rows, "20261103")
        assert "mixed_nav_dates" not in snap["diagnostics"]
        assert snap["holiday_zero_markets"] == ["JP"] and snap["eligible"] is True
        raw = holding_basket.build_holding_top10_candidate(rows, fx_rates=FX)
        assert _missing(raw) == {"285A": "unknown_market"}

    def test_single_accounting_date_but_stale_is_handled_per_leg(self):
        us_only = [_leg("AMD", "US", 40.0, 2.0, "20260904"), _leg("MU", "US", 40.0, 1.0, "20260904")]
        raw = holding_basket.build_holding_top10_candidate(us_only, fx_rates=_aligned_fx(us_only))
        assert raw["basket_nav_date"] == "20260904" and raw["eligible"] is True
        snap = _v2(us_only, "20260907")
        assert snap["basket_nav_date"] == "20260907" and snap["rate"] == 0.0
        cn_stale = [_leg("600519", "CN", 70.0, 1.0, "20261015", quote_code="sh600519")]
        snap = _v2(cn_stale, "20261016")
        assert _missing(snap) == {"600519": "missing_quote"} and snap["rate"] is None

    def test_lead_legs_stay_mixed(self):
        rows = [
            _leg("AMD", "US", 40.0, 2.0, "20261016"),
            _leg("688361", "CN", 40.0, 1.0, "20261019", quote_code="sh688361"),
        ]
        snap = _v2(rows, "20261016")
        assert "mixed_nav_dates" in snap["diagnostics"] and snap["eligible"] is False
        assert snap["accounting_nav_dates"] == ["20261016", "20261019"]

    @pytest.mark.parametrize("leg,abnormal", [
        (_leg("KLAC", "US", 10.0, -89.45, "20261016"), True),
        (_leg("02513", "HK", 10.0, 42.72, "20261016"), False),
        (_leg("600519", "CN", 10.0, 11.0, "20261016", quote_code="sh600519"), True),
        (_leg("688361", "CN", 10.0, 15.0, "20261016", quote_code="sh688361"), False),
        (_leg("300408", "CN", 10.0, 20.1, "20261016", quote_code="sz300408"), False),
        (_leg("300408", "CN", 10.0, -21.0, "20261016", quote_code="sz300408"), True),
        (_leg("920001", "CN", 10.0, 29.9, "20261016", quote_code="bj920001"), False),
        (_leg("005930", "KR", 10.0, 30.0, "20261016"), False),
        (_leg("005930", "KR", 10.0, 31.0, "20261016"), True),
        (_leg("285A", "JP", 10.0, -36.0, "20261016"), True),
    ])
    def test_outlier_guard_per_market(self, leg, abnormal):
        snap = _v2([leg], "20261016")
        if abnormal:
            assert _missing(snap) == {leg["code"]: "abnormal_quote"}
            assert snap["nav_covered_pct"] == 0.0
        else:
            assert snap["missing_quotes"] == [] and snap["nav_covered_pct"] == 10.0

    def test_missing_fx_only_hits_us_hk_legs(self):
        rows = [
            _leg("AMD", "US", 20.0, 1.0, "20261016"),
            _leg("285A", "JP", 20.0, 1.0, "20261016"),
            _leg("000660", "KR", 20.0, 1.0, "20261016"),
        ]
        snap = _v2(rows, "20261016", fx={})
        assert _missing(snap) == {"AMD": "missing_fx"}
        assert snap["nav_covered_pct"] == 40.0

    def test_fingerprint_matches_raw(self):
        rows = [_leg("AMD", "US", 20.0, 1.0, "20261016"), _leg("285A", "JP", 20.0, 1.0, "20261016")]
        assert _v2(rows, "20261016")["basket_fingerprint"] == holding_basket.basket_fingerprint(rows)


# ---- monitor 接线(next 模式钉住:usIXIC 05-22(周五)→ 槽 key 05-25;港股 05-25 全休) ----
PRICE_DAY = "20260522"
SLOT_KEY = "20260525"
MON_FX = {"USDCNH": {"change_pct": 0.2}, "HKDCNH": {"change_pct": -0.1}}


@pytest.fixture(autouse=True)
def _pin_next_mode_and_fx(monkeypatch, request):
    if request.cls is None or not request.cls.__name__.startswith("TestMonitor"):
        yield
        return
    monkeypatch.setattr(nav_alignment, "us_nav_day_mode", lambda code: NEXT)
    with fx_at_session(MON_FX, PRICE_DAY) as fx:
        request.cls.fx = fx
        yield


def _cache(code="018229"):
    return {code: {
        "strategy": {"algo_id": "INDEX", "anchor": "usIXIC", "desc": "全球跟踪"},
        "actual": {"rate": 0.0, "nav": 1.5, "base_nav": 1.5, "date": "2026-05-21"},
        "deviation": {"fit_mae": 0.2},
    }}


def _us_rows(n=6, chg=1.0):
    return [_leg(f"00TICK{i}", "US", 10.0, chg, PRICE_DAY) for i in range(n)]


def _hk_rows():
    return [_leg("02513", "HK", 9.0, 4.0, PRICE_DAY), _leg("00700", "HK", 8.0, -1.0, PRICE_DAY)]


def _run(eng, cache, fx, code="018229"):
    return eng.estimate_one(
        code, "多腿全球基金", cache, prices={"usIXIC": {"date": PRICE_DAY, "change_pct": -0.5}},
        bond_avg={}, max_price_date=PRICE_DAY, is_overseas_keys=set(),
        has_position=True, fx_rates=fx,
    )


class TestMonitorV2Wiring:
    def test_v2_slot_written_while_raw_payload_unchanged(self):
        rows = _us_rows()
        v2_rows = rows + [_leg("285A", "JP", 5.0, 3.0, SLOT_KEY)]
        plain, both = _cache(), _cache()
        eng_plain = LiveMonitorEngine()
        eng_plain._cycle_holding_map = {"018229": rows}
        vr_plain = _run(eng_plain, plain, self.fx)
        eng_both = LiveMonitorEngine()
        eng_both._cycle_holding_map = {"018229": rows}
        eng_both._cycle_holding_v2_map = {"018229": v2_rows}
        vr_both = _run(eng_both, both, self.fx)

        assert (vr_both.est_rate, vr_both.est_source) == (vr_plain.est_rate, vr_plain.est_source)
        slot_plain = plain["018229"]["pending_estimates"][SLOT_KEY]
        slot_both = both["018229"]["pending_estimates"][SLOT_KEY]
        assert slot_both["model_shadow"][RAW] == slot_plain["model_shadow"][RAW]
        assert set(slot_plain["model_shadow"]) == {RAW}
        rest = {k: v for k, v in slot_both.items() if k not in ("model_shadow", "updated_at")}
        assert rest == {k: v for k, v in slot_plain.items() if k not in ("model_shadow", "updated_at")}
        assert both["018229"]["model_shadow_diag"][RAW] == plain["018229"]["model_shadow_diag"][RAW]

        v2 = slot_both["model_shadow"][V2]
        assert v2["formula_version"] == holding_basket.V2_FORMULA_VERSION
        assert v2["basket_nav_date"] == SLOT_KEY and v2["target_nav_date"] == SLOT_KEY
        assert v2["fx_neutral_markets"] == ["JP"] and v2["holiday_zero_markets"] == []
        assert v2["basket_fingerprint"] == holding_basket.basket_fingerprint(v2_rows)
        diag = both["018229"]["model_shadow_diag"][V2]
        assert diag["eligible"] is True and diag["last_basket_fingerprint"] == v2["basket_fingerprint"]
        assert _terminal_is_raw_or_absent(slot_both)

    def test_hk_holiday_mixed_for_raw_but_eligible_for_v2(self):
        rows = _us_rows() + _hk_rows()
        cache = _cache()
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {"018229": rows}
        eng._cycle_holding_v2_map = {"018229": rows}
        _run(eng, cache, self.fx)
        entry = cache["018229"]
        slot = entry["pending_estimates"][SLOT_KEY]
        assert RAW not in slot["model_shadow"]
        assert "mixed_nav_dates" in entry["model_shadow_diag"][RAW]["diagnostics"]
        assert slot["model_shadow"][V2]["holiday_zero_markets"] == ["HK"]
        assert "holiday_zero:HK" in entry["model_shadow_diag"][V2]["diagnostics"]

    def test_pairing_lands_only_in_v2_table_with_bucket_fields(self):
        rows = _us_rows() + _hk_rows() + [_leg("285A", "JP", 5.0, 3.0, SLOT_KEY)]
        cache = _cache()
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {"018229": rows}
        eng._cycle_holding_v2_map = {"018229": rows}
        _run(eng, cache, self.fx)
        entry = cache["018229"]
        est = entry["pending_estimates"][SLOT_KEY]["model_shadow"][V2]["rate"]
        assert evaluation.record_error_history(entry, SLOT_KEY, -0.3, "任意") is True
        row = entry["model_shadow_errors"][V2][-1]
        assert row["est"] == pytest.approx(est)
        assert row["basket_fingerprint"] == entry["model_shadow_diag"][V2]["last_basket_fingerprint"]
        assert row["target_nav_date"] == SLOT_KEY
        assert row["holiday_zero_markets"] == ["HK"] and row["fx_neutral_markets"] == ["JP"]
        assert V2 not in (entry.get("shadow_errors") or {})
        assert set(entry.get("candidate_errors") or {}) <= {"gsz", "fit", "hybrid"}
        assert V2 not in holding_basket.RUNTIME_CANDIDATE_CODES

    def test_basket_change_clears_only_v2(self):
        rows = _us_rows()
        cache = _cache()
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {"018229": rows}
        eng._cycle_holding_v2_map = {"018229": rows}
        _run(eng, cache, self.fx)
        entry = cache["018229"]
        entry["model_shadow_errors"] = {RAW: [{"date": "2026-05-01"}], V2: [{"date": "2026-05-01"}]}
        changed = [{**r, "position_pct": 11.0} for r in rows]
        eng._cycle_holding_v2_map = {"018229": changed}
        _run(eng, cache, self.fx)
        assert RAW in entry["model_shadow_errors"]
        assert V2 not in entry["model_shadow_errors"]
        diag = entry["model_shadow_diag"][V2]
        assert diag["last_basket_fingerprint"] == holding_basket.basket_fingerprint(changed)
        slot_v2 = entry["pending_estimates"][SLOT_KEY]["model_shadow"][V2]
        assert slot_v2["basket_fingerprint"] == diag["last_basket_fingerprint"]

    def test_kill_switch_disables_v2(self, monkeypatch):
        rows = _us_rows()
        cache = _cache()
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {"018229": rows}
        eng._cycle_holding_v2_map = {"018229": rows}
        monkeypatch.setenv("FC_MODEL_SHADOW", "0")
        _run(eng, cache, self.fx)
        assert V2 not in (cache["018229"].get("model_shadow_diag") or {})
        assert "model_shadow" not in cache["018229"]["pending_estimates"][SLOT_KEY]


def _terminal_is_raw_or_absent(slot):
    terminal = slot.get(monitor_module._HOLDING_TERMINAL_KEY)
    return terminal is None or terminal.get("candidate") == RAW


class TestV2RecordFingerprintBinding:
    def _entry(self, current="fpB"):
        return {"model_shadow_diag": {V2: {"last_basket_fingerprint": current}}}

    def _snap(self, fingerprint, rate=0.5):
        return {V2: {"rate": rate, "formula_version": holding_basket.V2_FORMULA_VERSION,
                     "basket_fingerprint": fingerprint, "basket_nav_date": "20261016"}}

    def test_snapshot_from_other_basket_is_rejected(self):
        entry = self._entry()
        evaluation.record_model_shadow_errors(entry, "20261016", 0.1, self._snap("fpA"))
        assert "model_shadow_errors" not in entry
        no_diag = {}
        evaluation.record_model_shadow_errors(no_diag, "20261016", 0.1, self._snap("fpB"))
        assert "model_shadow_errors" not in no_diag

    def test_rows_from_old_basket_are_dropped_on_append(self):
        entry = self._entry()
        entry["model_shadow_errors"] = {V2: [
            {"date": "2026-10-14", "est": 0.1, "official": 0.1, "diff": 0.0,
             "formula_version": holding_basket.V2_FORMULA_VERSION, "basket_fingerprint": "fpA"},
            {"date": "2026-10-15", "est": 0.2, "official": 0.1, "diff": 0.1,
             "formula_version": holding_basket.V2_FORMULA_VERSION, "basket_fingerprint": "fpB"},
        ]}
        evaluation.record_model_shadow_errors(entry, "20261016", 0.1, self._snap("fpB"))
        dates = [r["date"] for r in entry["model_shadow_errors"][V2]]
        assert dates == ["2026-10-15", "2026-10-16"]

    def test_raw_rows_are_not_fingerprint_bound(self):
        entry = self._entry()
        entry["model_shadow_errors"] = {RAW: [
            {"date": "2026-10-15", "est": 0.2, "official": 0.1, "diff": 0.1,
             "formula_version": holding_basket.FORMULA_VERSION, "basket_fingerprint": "old"},
        ]}
        evaluation.record_model_shadow_errors(entry, "20261016", 0.1, {RAW: {
            "rate": 0.3, "formula_version": holding_basket.FORMULA_VERSION,
            "basket_fingerprint": "new",
        }})
        assert [r["date"] for r in entry["model_shadow_errors"][RAW]] == ["2026-10-15", "2026-10-16"]


class _Future:
    def __init__(self, result=None, *, done=True, exc=None):
        self._result, self._done, self._exc = result, done, exc

    def done(self):
        return self._done

    def result(self):
        if self._exc is not None:
            raise self._exc
        return self._result


class _RecordingPool:
    def __init__(self, future_factory=None):
        self.submits = []
        self._factory = future_factory or (lambda fn, args: _Future(fn(*args)))

    def submit(self, fn, *args):
        self.submits.append((fn, args))
        return self._factory(fn, args)


class TestV2FetchPlumbing:
    """Review R1 P2-1:v2 与 raw 分池分任务;raw 的提交 / 收割与接 v2 前逐字相同,v2 慢不拖 raw。"""

    def test_raw_task_is_plain_holdings_fetch(self, monkeypatch):
        raw_pool, v2_pool = _RecordingPool(lambda fn, args: _Future(done=False)), _RecordingPool()
        monkeypatch.setattr(monitor_module, "_HOLDING_FETCH_POOL", raw_pool)
        monkeypatch.setattr(monitor_module, "_HOLDING_V2_FETCH_POOL", v2_pool)
        eng = LiveMonitorEngine()
        eng._submit_holding_fetches([{"code": "018229"}])
        assert raw_pool.submits == [(monitor_module.FETCHER.get_fund_holdings_fresh, ("018229",))]
        assert v2_pool.submits == []

    def test_v2_submitted_after_raw_harvest_on_raw_rows(self, monkeypatch):
        raw_rows = [{"code": "AMD", "change_pct": 1.0}, {"code": "285A", "newtexch": "--", "texch": "--"}]
        v2_rows = [{"code": "AMD", "change_pct": 1.0}, {"code": "285A", "market": "JP"}]
        calls = []

        def fake_overlay(stocks, overrides):
            calls.append((stocks, overrides))
            return v2_rows

        monkeypatch.setattr(monitor_module.FETCHER, "holding_rows_with_identity_overrides", fake_overlay)
        v2_pool = _RecordingPool()
        monkeypatch.setattr(monitor_module, "_HOLDING_V2_FETCH_POOL", v2_pool)
        eng = LiveMonitorEngine()
        eng._holding_futures = {"018229": _Future({"stocks": raw_rows})}
        assert eng._collect_holding_results() == {"018229": raw_rows}
        assert eng._collect_holding_v2_rows() == {}          # 本轮刚提交,下一轮生效
        assert len(v2_pool.submits) == 1
        assert calls == [(raw_rows, monitor_module.HOLDING_V2_IDENTITY_OVERRIDES)]
        assert eng._collect_holding_v2_rows() == {"018229": v2_rows}
        assert len(v2_pool.submits) == 1                      # raw 行没变 → 不重复提交

    def test_slow_v2_never_blocks_raw_and_is_not_stacked(self, monkeypatch):
        v2_pool = _RecordingPool(lambda fn, args: _Future(done=False))      # v2 一直在途(慢 / 卡住)
        monkeypatch.setattr(monitor_module, "_HOLDING_V2_FETCH_POOL", v2_pool)
        eng = LiveMonitorEngine()
        first, second = [{"code": "AMD", "change_pct": 1.0}], [{"code": "AMD", "change_pct": 2.0}]
        eng._holding_futures = {"018229": _Future({"stocks": first})}
        assert eng._collect_holding_results() == {"018229": first}
        eng._collect_holding_v2_rows()
        eng._holding_futures = {"018229": _Future({"stocks": second})}
        assert eng._collect_holding_results() == {"018229": second}    # raw 新结果照常交付
        assert eng._collect_holding_v2_rows() == {}
        assert len(v2_pool.submits) == 1                               # v2 在途不叠加

    def test_v2_failure_keeps_last_good_v2_rows(self, monkeypatch):
        v2_pool = _RecordingPool(lambda fn, args: _Future(exc=RuntimeError("down")))
        monkeypatch.setattr(monitor_module, "_HOLDING_V2_FETCH_POOL", v2_pool)
        eng = LiveMonitorEngine()
        good = [{"code": "AMD"}, {"code": "285A", "market": "JP"}]
        eng._holding_rows_v2 = {"018229": good}
        eng._holding_futures = {"018229": _Future({"stocks": [{"code": "AMD"}]})}
        eng._collect_holding_results()
        eng._collect_holding_v2_rows()                    # 提交(失败的)v2
        assert eng._collect_holding_v2_rows() == {"018229": good}
        assert eng._holding_rows == {"018229": [{"code": "AMD"}]}

    def test_empty_raw_disclosure_never_submits_v2(self, monkeypatch):
        v2_pool = _RecordingPool()
        monkeypatch.setattr(monitor_module, "_HOLDING_V2_FETCH_POOL", v2_pool)
        eng = LiveMonitorEngine()
        eng._holding_futures = {"018229": _Future({"stocks": []})}
        assert eng._collect_holding_results() == {}
        assert eng._collect_holding_v2_rows() == {}
        assert v2_pool.submits == []

    def test_kill_switch_clears_v2_state(self, monkeypatch):
        eng = LiveMonitorEngine()
        eng._holding_rows_v2 = {"018229": [{"code": "AMD"}]}
        eng._holding_v2_futures = {"018229": _Future(done=False)}
        eng._holding_v2_basis = {"018229": []}
        monkeypatch.setenv("FC_MODEL_SHADOW", "0")
        assert eng._collect_holding_v2_rows() == {}
        assert eng._holding_rows_v2 == {} and eng._holding_v2_futures == {} and eng._holding_v2_basis == {}

    def test_v2_task_delegates_to_identity_overlay(self, monkeypatch):
        seen = []
        monkeypatch.setattr(monitor_module.FETCHER, "holding_rows_with_identity_overrides",
                            lambda stocks, overrides: seen.append((stocks, overrides)) or ["x"])
        assert monitor_module._fetch_holding_v2_rows([{"code": "AMD"}]) == ["x"]
        assert seen == [([{"code": "AMD"}], monitor_module.HOLDING_V2_IDENTITY_OVERRIDES)]
