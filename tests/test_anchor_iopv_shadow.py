"""境内 ETF 锚 IOPV 运行时影子 anchor_iopv(2026-10 I2)。

锁住:① 只在北京 T 日 15:02–15:30 且锚报价为 T 日收盘截面时写;同日有盘中 ref_nav 时截面 ref_nav 须与之
相等(ref_check=intraday,不等拒写),当天没有盘中基期照常写并标 ref_check=unverified;
② 同槽写入后不再覆盖(晚间 [81] 切到 NAV(T)、GSZ 仍在的重写轮都不改它);③ 只限策展白名单 +
is_overseas=False;④ FC_IOPV_SHADOW / FC_MODEL_SHADOW 任一关闭即不写,配对侧剥键;
⑤ 只进 model_shadow_errors['anchor_iopv'],候选、主估值、shadow_errors 不受影响。
"""
from datetime import datetime
from unittest.mock import patch

import pytest

from core.engine import monitor as monitor_module
from core.engine.monitor import LiveMonitorEngine
from core.timeutil import BJT
from core.valuation import anchor_iopv, evaluation

T = "20261016"
ANCHOR = "sh512070"
CODE = "000950"
EXPECTED_RATE = round((0.7556 / 0.7563 - 1) * 100, 4)


def _quote(time="1000", *, date=T, iopv=0.7556, ref_nav=0.7563, premium=-0.21):
    quote = {"price": 0.754, "change_pct": -0.53, "date": date, "time": time, "volume": 3467962.0}
    if iopv is not None:
        quote["iopv"] = iopv
    if ref_nav is not None:
        quote["ref_nav"] = ref_nav
    if iopv is not None or ref_nav is not None:
        quote["premium_pct"] = premium
        quote["premium_basis"] = "iopv" if iopv is not None else "nav"
    return quote


def _step(state, quote, now_hhmm, *, now_date=T, target=T, anchor=ANCHOR):
    return anchor_iopv.capture_step(
        state, anchor=anchor, quote=quote, target_date=target, now_date=now_date,
        now_hhmm=now_hhmm, captured_at=f"2026-10-16 {now_hhmm[:2]}:{now_hhmm[2:]}",
    )


class TestCaptureStep:
    def test_intraday_ref_then_close_snapshot(self):
        state, snap = _step(None, _quote("1000"), "1000")
        assert snap is None
        assert state == {"anchor": ANCHOR, "ref_date": T, "intraday_ref_nav": 0.7563}
        state, snap = _step(state, _quote("1500"), "1505")
        assert snap == {
            "formula_version": anchor_iopv.FORMULA_VERSION,
            "anchor": ANCHOR,
            "rate": EXPECTED_RATE,
            "iopv": 0.7556,
            "ref_nav": 0.7563,
            "quote_date": T,
            "quote_time": "1500",
            "premium_pct": -0.21,
            "premium_basis": "iopv",
            "ref_check": "intraday",
            "captured_at": "2026-10-16 15:05",
        }
        assert state["last_capture"] == {"target": T, "status": "captured"}

    def test_repeated_intraday_rounds_keep_state_equal(self):
        state, _ = _step(None, _quote("1000"), "1000")
        again, _ = _step(state, _quote("1130"), "1131")
        assert again == state

    def test_outside_window_never_snapshots(self):
        state, _ = _step(None, _quote("1000"), "1000")
        # 15:00 / 15:01 在 2 分钟落定缓冲内:上交所 ETF 此时的 IOPV 可能还不是最终值
        for hhmm in ("1459", "1500", "1501", "1530", "1700", "2000"):
            out, snap = _step(state, _quote("1500"), hhmm)
            assert snap is None
            assert out == state

    def test_window_opens_at_close_settle(self):
        state, _ = _step(None, _quote("1000"), "1000")
        out, snap = _step(state, _quote("1501"), "1501")
        assert snap is None and out == state
        out, snap = _step(state, _quote("1502"), "1502")
        assert snap is not None and snap["quote_time"] == "1502"
        assert out["last_capture"] == {"target": T, "status": "captured"}

    def test_ref_nav_switch_inside_window_is_rejected(self):
        state, _ = _step(None, _quote("1000"), "1000")
        out, snap = _step(state, _quote("1500", ref_nav=0.7556), "1510")
        assert snap is None
        assert out["last_capture"] == {"target": T, "status": "ref_nav_mismatch"}

    def test_missing_intraday_ref_captures_unverified(self):
        # 当天没有盘中轮次(页面没打开、交易时段又没有定时刷新):照常取收盘截面,标待离线复核
        out, snap = _step(None, _quote("1500"), "1505")
        assert snap["rate"] == EXPECTED_RATE and snap["ref_nav"] == 0.7563
        assert snap["ref_check"] == "unverified"
        assert out["last_capture"] == {"target": T, "status": "captured_unverified"}
        # 只有上一交易日的盘中基期,同样不算同日核对
        stale, _ = _step(None, _quote("1000", date="20261015"), "1000", now_date="20261015")
        out, snap = _step(stale, _quote("1500"), "1505")
        assert snap["ref_check"] == "unverified"
        assert out["last_capture"]["status"] == "captured_unverified"

    def test_quote_must_be_target_day_close(self):
        state, _ = _step(None, _quote("1000"), "1000")
        out, snap = _step(state, _quote("1500", date="20261015"), "1505")
        assert snap is None and out["last_capture"]["status"] == "waiting_close_quote"
        # 15:00 后报价仍停在 14:59:盘中分支只刷新 ref,不出快照也不记截面结果
        out, snap = _step(state, _quote("1459"), "1500")
        assert snap is None and "last_capture" not in out

    def test_target_must_be_today(self):
        state, _ = _step(None, _quote("1000"), "1000")
        out, snap = _step(state, _quote("1500"), "1505", target="20261019")
        assert snap is None and out == state

    @pytest.mark.parametrize("quote", [
        _quote("1500", iopv=None),
        {"price": 1.0, "date": T, "time": "1500"},
        _quote("1500", iopv=float("nan")),
        _quote("1500", ref_nav=0.0),
    ])
    def test_no_usable_iopv_in_window(self, quote):
        state, _ = _step(None, _quote("1000"), "1000")
        out, snap = _step(state, quote, "1505")
        assert snap is None and out["last_capture"]["status"] == "no_iopv"

    def test_anchor_change_resets_state(self):
        # 旧锚的盘中基期不能拿来核新锚:状态重来,新锚当天没有盘中基期 → 只记未核对截面
        state, _ = _step(None, _quote("1000"), "1000", anchor="sh512890")
        out, snap = _step(state, _quote("1500"), "1505")
        assert snap["anchor"] == ANCHOR and snap["ref_check"] == "unverified"
        assert "ref_date" not in out and "intraday_ref_nav" not in out
        assert out["anchor"] == ANCHOR and out["last_capture"]["status"] == "captured_unverified"

    def test_whitelist_is_domestic_a_share_only(self):
        for code in ("sh512070", "sh562060", "sz159819", "sh588190"):
            assert code in anchor_iopv.ANCHOR_WHITELIST
        for code in ("sh513100", "sh513500", "sh513060", "sh513070", "sz159792", "sh518880",
                     "sh511360", "sh511010", "sz159315", "sz159985", "sz159980", "sz159981",
                     "sh513880", "sh513800", "sh501025", "sz164824", "sh000300"):
            assert code not in anchor_iopv.ANCHOR_WHITELIST


def _item_cache(name="易方达证券保险ETF联接A", anchor=ANCHOR):
    item = {"code": CODE, "name": name, "shares": 100.0, "cost": 1.0,
            "history": [], "pending_sells": []}
    entry = {
        "strategy": {"algo_id": "INDEX", "anchor": anchor, "desc": ""},
        "actual": {"rate": 0.1, "nav": 1.5, "base_nav": 1.5, "date": "2026-10-15"},
        "deviation": {"fit_mae": 0.2},
    }
    return item, {CODE: entry}


def _run(eng, item, cache, quote, now_hhmm, *, gsz=-0.2, fit=-0.25):
    anchor = cache[CODE]["strategy"]["anchor"]
    now = datetime(2026, 10, 16, int(now_hhmm[:2]), int(now_hhmm[2:]), tzinfo=BJT)
    with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=fit), \
         patch.object(monitor_module, "_now_bjt", return_value=now):
        return eng._estimate_fund(
            item, cache, prices={anchor: quote}, bond_avg={}, max_price_date=T, is_overseas_keys=set(),
        )


def _slot(cache):
    return cache[CODE]["pending_estimates"][T]


def _captured_cache():
    eng = LiveMonitorEngine()
    item, cache = _item_cache()
    _run(eng, item, cache, _quote("1000"), "1000")
    _run(eng, item, cache, _quote("1500"), "1505")
    return eng, item, cache


class TestMonitorWiring:
    def test_capture_once_then_sticky_across_evening_rewrites(self):
        eng = LiveMonitorEngine()
        item, cache = _item_cache()
        _run(eng, item, cache, _quote("1000"), "1000")
        assert "model_shadow" not in _slot(cache)
        diag = cache[CODE]["model_shadow_diag"][anchor_iopv.MODEL_NAME]
        assert diag["intraday_ref_nav"] == 0.7563 and diag["ref_date"] == T

        _run(eng, item, cache, _quote("1500"), "1505")
        snap = _slot(cache)["model_shadow"][anchor_iopv.MODEL_NAME]
        assert snap["rate"] == EXPECTED_RATE
        assert snap["formula_version"] == anchor_iopv.FORMULA_VERSION
        assert snap["anchor"] == ANCHOR and snap["ref_nav"] == 0.7563
        first = dict(snap)

        # 窗口内 IOPV 继续变 → 首次截面不被覆盖
        _run(eng, item, cache, _quote("1500", iopv=0.7600), "1515")
        # 晚间 [81] 切到 NAV(T)、GSZ 仍在 → 槽照常重写,anchor_iopv 原样沿用
        _run(eng, item, cache, _quote("1600", ref_nav=0.7556), "2005", gsz=-0.3)
        assert _slot(cache)["model_shadow"][anchor_iopv.MODEL_NAME] == first
        assert set(_slot(cache)["model_shadow"]) == {anchor_iopv.MODEL_NAME}

    def test_no_intraday_round_still_captures_unverified(self):

        eng = LiveMonitorEngine()
        item, cache = _item_cache()
        _run(eng, item, cache, _quote("1500"), "1505")
        snap = _slot(cache)["model_shadow"][anchor_iopv.MODEL_NAME]
        assert snap["rate"] == EXPECTED_RATE and snap["ref_check"] == "unverified"
        diag = cache[CODE]["model_shadow_diag"][anchor_iopv.MODEL_NAME]
        assert diag["last_capture"] == {"target": T, "status": "captured_unverified"}
        assert "ref_date" not in diag
        first = dict(snap)
        # 同样一次写定:之后窗口内与晚间的重写轮都不覆盖
        _run(eng, item, cache, _quote("1500", iopv=0.7600), "1515")
        _run(eng, item, cache, _quote("1600", ref_nav=0.7556), "2005", gsz=-0.3)
        assert _slot(cache)["model_shadow"][anchor_iopv.MODEL_NAME] == first

    def test_main_estimate_and_candidates_unaffected(self):
        with_iopv, without_iopv = LiveMonitorEngine(), LiveMonitorEngine()
        item_a, cache_a = _item_cache()
        item_b, cache_b = _item_cache()
        for hhmm, quote_time in (("1000", "1000"), ("1505", "1500")):
            row_a = _run(with_iopv, item_a, cache_a, _quote(quote_time), hhmm)
            row_b = _run(without_iopv, item_b, cache_b,
                         _quote(quote_time, iopv=None, ref_nav=None), hhmm)
        assert row_a["est_rate"] == row_b["est_rate"]
        assert row_a["est_source"] == row_b["est_source"]
        # updated_at 只在槽内容变化时刷新(D17):A 槽多了 model_shadow,时间戳不同属预期。
        slot_a = {k: v for k, v in _slot(cache_a).items() if k not in ("model_shadow", "updated_at")}
        slot_b = {k: v for k, v in _slot(cache_b).items() if k != "updated_at"}
        assert slot_a == slot_b
        assert anchor_iopv.MODEL_NAME in _slot(cache_a)["model_shadow"]
        assert set(slot_a["candidates"]) <= {"gsz", "fit", "hybrid"}

    @pytest.mark.parametrize("name,anchor", [
        ("国泰纳斯达克100ETF联接", "sh513100"),     # 非白名单(美股 ETF)
        ("易方达证券保险全球ETF联接", ANCHOR),       # 白名单锚但基金 is_overseas=True
    ])
    def test_out_of_scope_funds_never_sample(self, name, anchor):
        eng = LiveMonitorEngine()
        item, cache = _item_cache(name=name, anchor=anchor)
        _run(eng, item, cache, _quote("1000"), "1000")
        _run(eng, item, cache, _quote("1500"), "1505")
        assert anchor_iopv.MODEL_NAME not in (cache[CODE].get("model_shadow_diag") or {})
        assert anchor_iopv.MODEL_NAME not in (_slot(cache).get("model_shadow") or {})

    @pytest.mark.parametrize("env", ["FC_IOPV_SHADOW", "FC_MODEL_SHADOW"])
    def test_either_switch_off_disables_writes(self, monkeypatch, env):
        monkeypatch.setenv(env, "0")
        eng = LiveMonitorEngine()
        item, cache = _item_cache()
        _run(eng, item, cache, _quote("1000"), "1000")
        _run(eng, item, cache, _quote("1500"), "1505")
        assert anchor_iopv.MODEL_NAME not in (cache[CODE].get("model_shadow_diag") or {})
        assert "model_shadow" not in _slot(cache)

    def test_kill_switch_washes_carried_snapshot(self, monkeypatch):
        eng, item, cache = _captured_cache()
        monkeypatch.setenv("FC_IOPV_SHADOW", "0")
        _run(eng, item, cache, _quote("1500"), "1600")
        assert "model_shadow" not in _slot(cache)

    def test_kill_switch_strips_pending_at_pairing(self, monkeypatch):
        _eng, _item, cache = _captured_cache()
        entry = cache[CODE]
        monkeypatch.setenv("FC_IOPV_SHADOW", "0")
        assert LiveMonitorEngine._record_error_history(entry, T, -0.30, "任意") is True
        assert anchor_iopv.MODEL_NAME not in (entry.get("model_shadow_errors") or {})
        assert entry["error_history"][-1]["official"] == pytest.approx(-0.30)

    def test_pairing_lands_only_in_model_shadow_errors(self):
        _eng, _item, cache = _captured_cache()
        entry = cache[CODE]
        assert evaluation.record_error_history(entry, T, -0.30, "任意") is True
        row = entry["model_shadow_errors"][anchor_iopv.MODEL_NAME][-1]
        assert row["est"] == EXPECTED_RATE
        assert row["official"] == pytest.approx(-0.30)
        assert row["formula_version"] == anchor_iopv.FORMULA_VERSION
        assert row["iopv"] == 0.7556 and row["ref_nav"] == 0.7563
        assert row["premium_pct"] == -0.21 and row["premium_basis"] == "iopv"
        assert row["anchor"] == ANCHOR
        assert row["quote_date"] == T and row["quote_time"] == "1500"
        assert row["ref_check"] == "intraday"
        assert row["captured_at"] == "2026-10-16 15:05"
        assert anchor_iopv.MODEL_NAME not in (entry.get("shadow_errors") or {})
        assert set(entry.get("candidate_errors") or {}) <= {"gsz", "fit", "hybrid"}

    def test_unverified_tag_lands_with_paired_row(self):
        eng = LiveMonitorEngine()
        item, cache = _item_cache()
        _run(eng, item, cache, _quote("1500"), "1505")
        entry = cache[CODE]
        assert evaluation.record_error_history(entry, T, -0.30, "任意") is True
        row = entry["model_shadow_errors"][anchor_iopv.MODEL_NAME][-1]
        assert row["est"] == EXPECTED_RATE and row["ref_check"] == "unverified"


class TestRecordVersioning:
    def test_wrong_version_snapshot_is_rejected(self):
        entry = {}
        evaluation.record_model_shadow_errors(entry, T, 0.1, {
            anchor_iopv.MODEL_NAME: {"rate": 0.1, "formula_version": "anchor_iopv_old"},
        })
        assert "model_shadow_errors" not in entry

    def test_unknown_model_is_skipped_for_rollback_compat(self):
        entry = {}
        evaluation.record_model_shadow_errors(entry, T, 0.1, {
            "some_future_model": {"rate": 0.1, "formula_version": "v9"},
        })
        assert "model_shadow_errors" not in entry


def _iopv_snap(anchor, rate=0.1):
    return {anchor_iopv.MODEL_NAME: {"rate": rate, "formula_version": anchor_iopv.FORMULA_VERSION,
                                     "anchor": anchor}}


def _iopv_row(day, anchor, est=0.1, official=0.2):
    return {"date": day, "est": est, "official": official, "diff": round(est - official, 4),
            "formula_version": anchor_iopv.FORMULA_VERSION, "anchor": anchor}


class TestAnchorBinding:
    """换锚路径不清 model_shadow_errors:anchor_iopv 样本按当前 strategy.anchor 绑定,不混锚。"""

    def test_snapshot_from_other_anchor_is_rejected(self):
        entry = {"strategy": {"anchor": "sh515050"}}
        evaluation.record_model_shadow_errors(entry, T, 0.2, _iopv_snap(ANCHOR))
        assert "model_shadow_errors" not in entry

    @pytest.mark.parametrize("anchor", [None, "", "  ", 7])
    def test_snapshot_without_anchor_is_rejected(self, anchor):
        entry = {"strategy": {"anchor": ANCHOR}}
        snap = _iopv_snap(ANCHOR)
        snap[anchor_iopv.MODEL_NAME]["anchor"] = anchor
        evaluation.record_model_shadow_errors(entry, T, 0.2, snap)
        assert "model_shadow_errors" not in entry

    def test_anchor_change_drops_old_anchor_rows(self):
        # A(sh512070)→ B(sh515050):B 的首个样本落表时丢掉 A 的旧行,表内只剩 B
        entry = {
            "strategy": {"anchor": "sh515050"},
            "model_shadow_errors": {anchor_iopv.MODEL_NAME: [
                _iopv_row("2026-10-14", ANCHOR), _iopv_row("2026-10-15", ANCHOR),
            ]},
        }
        evaluation.record_model_shadow_errors(entry, T, 0.2, _iopv_snap("sh515050", rate=0.3))
        rows = entry["model_shadow_errors"][anchor_iopv.MODEL_NAME]
        assert [(r["date"], r["anchor"]) for r in rows] == [("2026-10-16", "sh515050")]

    def test_same_anchor_rows_are_kept(self):
        entry = {
            "strategy": {"anchor": ANCHOR},
            "model_shadow_errors": {anchor_iopv.MODEL_NAME: [_iopv_row("2026-10-15", ANCHOR)]},
        }
        evaluation.record_model_shadow_errors(entry, T, 0.2, _iopv_snap(ANCHOR))
        rows = entry["model_shadow_errors"][anchor_iopv.MODEL_NAME]
        assert [r["date"] for r in rows] == ["2026-10-15", "2026-10-16"]


class TestQualityBoard:
    def test_iopv_rows_are_separate_from_holding_section(self):
        from scripts import valuation_quality_board as QB

        _eng, _item, cache = _captured_cache()
        evaluation.record_error_history(cache[CODE], T, -0.30, "任意")
        assert QB.build_model_shadow_rows([], cache) == []
        rows = QB.build_anchor_iopv_rows(cache)
        assert len(rows) == 1
        assert rows[0]["code"] == CODE and rows[0]["anchor"] == ANCHOR
        assert rows[0]["n"] == 1 and rows[0]["excluded_other_identity"] == 0
        assert rows[0]["last_capture"] == {"target": T, "status": "captured"}

    def test_board_counts_only_current_anchor_and_formula(self):
        # 换锚 A→B 后表里仍有 A 的旧样本(B 尚未产出新样本前):读数只算 B,A 与旧公式只计数;
        # 状态机仍是 A 的,最近截面不冒充 B
        from scripts import valuation_quality_board as QB

        stale_version = dict(_iopv_row("2026-10-13", "sh515050"), formula_version="anchor_iopv_old")
        cache = {CODE: {
            "strategy": {"anchor": "sh515050"},
            "model_shadow_errors": {anchor_iopv.MODEL_NAME: [
                _iopv_row("2026-10-14", ANCHOR, est=1.0, official=-1.0),
                _iopv_row("2026-10-15", ANCHOR, est=1.0, official=-1.0),
                stale_version,
                _iopv_row("2026-10-16", "sh515050", est=0.3, official=0.2),
            ]},
            "model_shadow_diag": {anchor_iopv.MODEL_NAME: {
                "anchor": ANCHOR, "last_capture": {"target": "20261015", "status": "captured"}}},
        }}
        rows = QB.build_anchor_iopv_rows(cache)
        assert rows[0]["anchor"] == "sh515050"
        assert rows[0]["n"] == 1 and rows[0]["mae"] == pytest.approx(0.1)
        assert rows[0]["excluded_other_identity"] == 3
        assert rows[0]["last_capture"] is None
