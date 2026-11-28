"""海外按净值日分场复利累计 —— 纯模块契约(core/valuation/overseas_sessions.py)。

覆盖 docs/LOGIC.md §十.11 验收矩阵里能在纯层锁住的行:
两场 +10%/-10% 累计 -1%、同场更新只留一个因子、已收盘+在途分截止、多个净值日未确认的
基准链(N0=1 / T1=+10% / T2=-10%)、T1 官净替换起点、前序缺记录留空、长假应有场次、
美股假日剔除、日历未覆盖 unknown、旧槽 / 损坏结构降级、幂等写入与 raw/display 成对。
"""
from decimal import Decimal

import pytest

from core.valuation import nav_alignment
from core.valuation import overseas_sessions as osx
from core.valuation import session_schedule

pytestmark = pytest.mark.usefixtures("overseas_calendar_coverage_2026")

SAME = nav_alignment.NAV_DAY_MODE_US_SAME
NEXT = nav_alignment.NAV_DAY_MODE_US_NEXT


def _expected_sessions(target, mode):

    if not isinstance(target, str) or len(target) != 8 or not target.isdigit():
        return None, "invalid_target"
    cands = osx.session_candidates(target, mode)
    if cands is None:
        return None, "invalid_target" if osx.parse_ymd(target) is None else "calendar_uncovered:CN"
    uncovered = sorted({c["date"][:4] for c in cands if c["status"] == osx.CANDIDATE_UNCOVERED})
    if uncovered:
        return None, "calendar_uncovered:" + ",".join(uncovered)
    return [c["date"] for c in cands if c["status"] == osx.CANDIDATE_OPEN], "ok"


def _preview_amount(shares, base_nav, growth):

    if base_nav is None or growth is None:
        return None
    return Decimal(str(shares)) * Decimal(str(base_nav)) * (growth - Decimal("1"))


def rec(session, target, rate, *, phase="closed", method="fit", source="拟合(海外)",
        updated_at="2026-10-02 05:02", mode=SAME, compoundable=True, **extra):
    r = {
        "session_date": session, "target_nav_date": target, "nav_day_mode": mode,
        "raw_rate": rate, "raw_source": source, "raw_method": method,
        "formula_version": "fit_fx_nav_v3", "phase": phase, "updated_at": updated_at,
        "quote_as_of": f"{session[:4]}-{session[4:6]}-{session[6:8]} 16:00",
        "compoundable": compoundable,
    }
    r.update(extra)
    return r


def slot_with(*records, rate=None, source="拟合(海外)", **extra):
    slot = {"rate": rate if rate is not None else records[-1]["raw_rate"], "source": source,
            "nav_date": records[-1]["target_nav_date"], "key_shifted": True}
    slot.update(extra)
    for r in records:
        assert osx.upsert_session_record(slot, dict(r))
    return slot


# ---------------------------------------------------------------------------
# 应有场次 / 日历
# ---------------------------------------------------------------------------

class TestExpectedSessions:
    @pytest.mark.parametrize("target", ["2026-10-08", "bad", "20260230", "", None])
    def test_invalid_format_is_not_calendar_unknown(self, target):
        """非法格式和不存在的日期不误报中国日历缺失。"""
        assert _expected_sessions(target, SAME) == (None, "invalid_target")
        assert osx.multi_session_gate(target, SAME) is None

    def test_regular_day_has_exactly_one_session(self):
        assert _expected_sessions("20260911", SAME) == (["20260911"], "ok")

    def test_monday_same_day_only_itself(self):
        # 周六/周日不是工作日,不进枚举
        assert _expected_sessions("20260914", SAME) == (["20260914"], "ok")

    def test_next_day_mode_uses_previous_session(self):
        # us_next_day:周一净值日 ← 周五 session
        assert _expected_sessions("20260914", NEXT) == (["20260911"], "ok")

    def test_national_day_2026_six_sessions(self):
        expected, reason = _expected_sessions("20261008", SAME)
        assert reason == "ok"
        assert expected == ["20261001", "20261002", "20261005", "20261006", "20261007", "20261008"]

    def test_spring_festival_2026_drops_presidents_day(self):
        expected, reason = _expected_sessions("20260224", SAME)
        assert reason == "ok"
        assert "20260216" not in expected, "2026-02-16 华盛顿诞辰 NYSE 休市,不是应有场次"
        assert expected == ["20260217", "20260218", "20260219", "20260220", "20260223", "20260224"]

    def test_us_holiday_on_cn_trading_day_has_no_session(self):
        # 2026-09-07 劳工节:A 股开市、美股休市 → 该净值日没有应有场次(不虚构当日场)
        assert _expected_sessions("20260907", SAME) == ([], "ok")

    def test_uncovered_year_returns_unknown(self):
        expected, reason = _expected_sessions("20280104", SAME)
        assert expected is None
        assert reason == "calendar_uncovered:CN"

    def test_next_day_year_end_does_not_need_following_year_calendar(self):
        """12-31 的 next_day 候选在前一天,不能因无关的下一年未知而拦截。"""
        assert _expected_sessions("20261231", NEXT) == (["20261230"], "ok")

    def test_invalid_target(self):
        assert _expected_sessions("2026-10-08", SAME)[0] is None
        assert _expected_sessions(None, SAME)[0] is None

    def test_session_schedule_holiday_table(self):
        assert session_schedule.is_us_session_day("20261126") is False   # Thanksgiving
        assert session_schedule.is_us_session_day("20261127") is True    # half day still a session
        assert session_schedule.is_us_session_day("20261128") is False   # Saturday
        assert session_schedule.is_us_session_day("20271224") is False   # Christmas observed 2027
        assert session_schedule.is_us_session_day("20280103") is None    # uncovered year
        assert session_schedule.is_us_session_day("bogus") is None


# ---------------------------------------------------------------------------
# 场次记录:幂等 / 成对 / 降级
# ---------------------------------------------------------------------------

class TestSessionRecords:
    def test_same_session_update_keeps_single_factor(self):
        """验收:同场盘中 +1% 更新到 +2% 只留下一个 +2% 因子,不成为 +3.02%。"""
        slot = slot_with(rec("20261001", "20261008", 1.0, phase="inflight"))
        osx.upsert_session_record(slot, rec("20261001", "20261008", 2.0, phase="inflight"))
        acc = osx.derive_target_accumulation(
            slot, target="20261008", mode=SAME, cutoff_session="20261001",
            include_inflight=True, inflight_session="20261001",
        )
        assert acc.session_count == 1
        assert acc.rate == Decimal("2.0")

    def test_raw_rewrite_strips_stale_display(self):
        slot = slot_with(rec("20261001", "20261008", 1.0))
        assert osx.stamp_session_display(
            slot, "20261001", display_rate=0.93, display_source="拟合·校准(海外)",
            display_policy_version="display_policy_v3", fit_amp_beta=0.93, raw_rate=1.0,
        )
        assert slot["sessions"]["20261001"]["display_rate"] == 0.93
        osx.upsert_session_record(slot, rec("20261001", "20261008", 1.5))
        assert "display_rate" not in slot["sessions"]["20261001"]
        assert "display_source" not in slot["sessions"]["20261001"]

    def test_stamp_refuses_mismatched_raw(self):
        """展示章必须绑定产生它的 raw:隔夜 carry 回放的旧展示值不得盖到新 raw 上。"""
        slot = slot_with(rec("20261001", "20261008", 1.0))
        assert not osx.stamp_session_display(
            slot, "20261001", display_rate=0.5, display_source="拟合(海外)",
            display_policy_version="v", raw_rate=0.7,
        )
        assert "display_rate" not in slot["sessions"]["20261001"]

    def test_other_sessions_preserved(self):
        slot = slot_with(rec("20261001", "20261008", 1.0), rec("20261002", "20261008", -0.5))
        osx.upsert_session_record(slot, rec("20261005", "20261008", 0.3, phase="inflight"))
        assert sorted(slot["sessions"]) == ["20261001", "20261002", "20261005"]
        assert slot["sessions"]["20261001"]["raw_rate"] == 1.0

    def test_late_write_does_not_regress_watermark(self):
        """并发 / 延迟响应:迟到的旧结果不能把场次时间水位与 phase 倒退。"""
        slot = slot_with(rec("20261001", "20261008", 2.0, updated_at="2026-10-02 05:02"))
        assert not osx.upsert_session_record(
            slot, rec("20261001", "20261008", 1.0, phase="inflight", updated_at="2026-10-02 03:55"))
        r = slot["sessions"]["20261001"]
        assert r["raw_rate"] == 2.0 and r["phase"] == "closed" and r["updated_at"] == "2026-10-02 05:02"
        # 同一时刻或更晚 → 正常更新
        assert osx.upsert_session_record(slot, rec("20261001", "20261008", 2.5, updated_at="2026-10-02 05:02"))
        assert slot["sessions"]["20261001"]["raw_rate"] == 2.5

    def test_invalid_record_not_written(self):
        slot = {"rate": 1.0}
        assert not osx.upsert_session_record(slot, {"session_date": "20261001"})
        assert not osx.upsert_session_record(slot, rec("20261001", "20261008", float("inf")))
        assert not osx.upsert_session_record(slot, rec("20261001", "20261008", 1.0, phase="open"))
        assert "sessions" not in slot

    def test_corrupted_structure_degrades_to_no_records(self, caplog):
        for bad in ({"sessions": ["x"], "sessions_version": 1},
                    {"sessions": {"20261001": rec("20261001", "20261008", 1.0)}, "sessions_version": 2},
                    {"sessions": {"20261001": rec("20261001", "20261008", 1.0)}},
                    {"sessions": {"20261001": {"session_date": "20261001"}}, "sessions_version": 1}):
            assert osx.session_records(bad) == {}
        acc = osx.derive_target_accumulation(
            {"rate": 0.8, "sessions": "junk", "sessions_version": 1},
            target="20261008", mode=SAME, cutoff_session="20261008", include_inflight=False,
        )
        assert not acc.legacy_slot and acc.completeness == osx.UNKNOWN
        assert acc.completeness_reason == "invalid_session_records"
        assert acc.rate is None

    def test_upsert_on_corrupted_structure_rebuilds(self):
        slot = {"rate": 0.8, "sessions": "junk", "sessions_version": 1}
        assert osx.upsert_session_record(slot, rec("20261001", "20261008", 1.0))
        assert list(slot["sessions"]) == ["20261001"]


# ---------------------------------------------------------------------------
# 累计派生
# ---------------------------------------------------------------------------

T0930_KEY = "20260930"


def _acc(slot, target="20261008", cutoff="20261008", inflight=None, mode=SAME, aware=True,
         fallback_enabled=True):
    return osx.derive_target_accumulation(
        slot, target=target, mode=mode, cutoff_session=cutoff,
        include_inflight=inflight is not None, inflight_session=inflight, session_aware=aware,
        fallback_enabled=fallback_enabled,
    )


class TestAccumulation:
    def test_two_sessions_plus_minus_ten_is_minus_one(self):
        """验收:两场 +10%、-10% 累计 -1%,不为 0%;基准 1、份额 100 → 估算净值 0.99、预估 -1。"""
        slot = slot_with(rec("20261001", "20261008", 10.0), rec("20261002", "20261008", -10.0))
        acc = _acc(slot, cutoff="20261002")
        assert acc.value_kind == osx.VALUE_COMPOUND
        assert acc.rate == Decimal("-1.0000")
        assert acc.growth == Decimal("0.99")
        assert osx.estimated_nav(Decimal("1"), acc.growth) == Decimal("0.9900")
        assert _preview_amount(100, Decimal("1"), acc.growth) == Decimal("-1.00")

    def test_closed_plus_inflight_split_by_cutoff(self):
        """验收:已收盘 +1%、在途 +2% → 不含在途 +1%;含在途 +3.02%(同净值日)。"""
        slot = slot_with(rec("20261001", "20261008", 1.0),
                         rec("20261002", "20261008", 2.0, phase="inflight"))
        pnl = _acc(slot, cutoff="20261001")
        assert pnl.rate == Decimal("1.0") and not pnl.includes_inflight and pnl.session_count == 1
        val = _acc(slot, cutoff="20261002", inflight="20261002")
        assert val.rate == Decimal("3.0200") and val.includes_inflight
        assert val.inflight_count == 1 and val.session_count == 2
        assert val.as_of == "2026-10-02 05:02"

    def test_stale_inflight_sample_is_not_final(self):
        """收盘最终行情缺失:上一场只剩盘中样本 → 缺最终值,标不完整,不当最终值复利。"""
        slot = slot_with(rec("20261001", "20261008", 1.0, phase="inflight"),
                         rec("20261002", "20261008", 2.0))
        acc = _acc(slot, cutoff="20261002")
        assert acc.completeness == osx.PARTIAL
        assert ("20261001", "final_quote_missing") in acc.issues
        assert "20261001" in acc.missing
        assert acc.session_count == 1 and not acc.available

    def test_full_holiday_complete(self):
        slot = slot_with(*[rec(s, "20261008", r) for s, r in (
            ("20261001", 1.0), ("20261002", -0.5), ("20261005", 0.2),
            ("20261006", 0.0), ("20261007", 0.4), ("20261008", -0.3),
        )])
        acc = _acc(slot)
        assert acc.completeness == osx.COMPLETE and acc.available
        assert acc.session_count == 6 and acc.expected == acc.recorded
        assert acc.multi_session
        growth = Decimal("1")
        for r in (1.0, -0.5, 0.2, 0.0, 0.4, -0.3):
            growth *= (Decimal("1") + Decimal(str(r)) / Decimal("100"))
        assert acc.growth == growth
        assert acc.rate == ((growth - 1) * 100).quantize(Decimal("0.0001"))

    def test_missing_middle_session_is_partial(self):
        """缺中间场:明确不完整,缺失不按 0,不出累计主值。"""
        slot = slot_with(rec("20261001", "20261008", 1.0), rec("20261005", "20261008", 0.2))
        acc = _acc(slot, cutoff="20261005")
        assert acc.completeness == osx.PARTIAL
        assert acc.missing == ["20261002"]
        assert acc.rate is not None and not acc.available   # 已记录部分可作明细,不进主金额

    def test_partial_within_cutoff_only_counts_sessions_up_to_cutoff(self):
        """截止到 10-02 时,10-05 之后的应有场次不算缺失(还没到)。"""
        slot = slot_with(rec("20261001", "20261008", 1.0), rec("20261002", "20261008", 0.5))
        acc = _acc(slot, cutoff="20261002")
        assert acc.completeness == osx.COMPLETE
        assert acc.expected == ["20261001", "20261002"]
        assert acc.expected_total and len(acc.expected_total) == 6

    def test_inflight_expected_but_not_recorded_is_missing(self):
        """钟点到了但只有上一场行情 → 在途场未记录 = 缺失,不开新场。"""
        slot = slot_with(rec("20261001", "20261008", 1.0))
        acc = _acc(slot, cutoff="20261002", inflight="20261002")
        assert acc.completeness == osx.PARTIAL and acc.missing == ["20261002"]
        assert not acc.includes_inflight

    def test_single_non_compoundable_record_blocked_on_multi_target(self):
        """Review P1-5:多场目标哪怕只记录了一场,来源不可复利也不能当完整累计;单场目标不受影响。"""
        acc = _acc(slot_with(rec("20261001", "20261008", 1.0, method="holding_top10", compoundable=False)),
                   cutoff="20261001")
        assert acc.compound_block == "source_incompatible:20261001" and acc.rate is None
        assert not acc.available
        single = _acc(slot_with(rec("20260911", "20260911", 1.0, method="holding_top10", compoundable=False)),
                      target="20260911", cutoff="20260911")
        assert single.available and single.rate == Decimal("1.0")

    def test_incompatible_source_blocks_compounding(self):
        slot = slot_with(rec("20261001", "20261008", 1.0),
                         rec("20261002", "20261008", 0.5, method="hybrid", source="混合(海外)",
                             compoundable=False))
        acc = _acc(slot, cutoff="20261002")
        assert acc.rate is None
        assert acc.compound_block == "source_incompatible:20261002"
        assert not acc.available

    def test_formula_or_anchor_mismatch_blocks_compounding(self):
        """公式版本 / 锚变化的场次不静默拼接复利(单场仍可展示)。"""
        a = rec("20261001", "20261008", 1.0)
        b = rec("20261002", "20261008", 0.5)
        b["formula_version"] = "fit_fx_nav_v4"
        acc = _acc(slot_with(a, b), cutoff="20261002")
        assert acc.compound_block == "formula_mismatch:fit_fx_nav_v3,fit_fx_nav_v4" and not acc.available
        c = rec("20261002", "20261008", 0.5, anchor="usNDX")
        a2 = rec("20261001", "20261008", 1.0, anchor="usIXIC")
        acc2 = _acc(slot_with(a2, c), cutoff="20261002")
        assert acc2.compound_block == "anchor_mismatch:usIXIC,usNDX"

    def test_mapping_drift_rejected(self):
        """记录写入时的映射与当前映射不一致(策略/日历变化)→ 不静默拼接。"""
        slot = slot_with(rec("20261001", "20261008", 1.0), rec("20260930", "20261008", 0.7))
        acc = _acc(slot, cutoff="20261001")
        assert ("20260930", "mapping_mismatch") in acc.issues
        assert acc.recorded == ["20261001"]

    def test_mode_drift_rejected(self):
        slot = slot_with(rec("20261001", "20261008", 1.0, mode=NEXT))
        acc = _acc(slot, cutoff="20261001")
        assert ("20261001", "mode_mismatch") in acc.issues and not acc.used

    def test_single_session_degenerates_to_raw(self):
        slot = slot_with(rec("20260911", "20260911", 1.153))
        acc = _acc(slot, target="20260911", cutoff="20260911")
        assert acc.value_kind == osx.VALUE_SINGLE
        assert acc.rate == Decimal("1.153") and acc.completeness == osx.COMPLETE
        assert not acc.multi_session

    def test_uncovered_calendar_year_recorded_session_is_proof(self, monkeypatch):
        """休市表未覆盖的年份:已记录的候选即证实为真场 → 单场常规日仍 complete(Review P1-2b)。"""
        monkeypatch.setattr(osx, "is_trading_day", lambda d: d.weekday() < 5)
        slot = slot_with(rec("20280104", "20280104", 1.0))
        acc = _acc(slot, target="20280104", cutoff="20280104")
        assert acc.completeness == osx.COMPLETE and acc.available

    def test_uncovered_calendar_year_missing_candidate_is_unknown(self, monkeypatch):
        """未覆盖年份里缺一个候选日:分不清假日还是漏记 → unknown,不进主金额。"""
        monkeypatch.setattr(osx, "is_trading_day", lambda d: d.weekday() < 5)
        # 夹具只补齐中国工作日映射;NYSE 仍未知。next_day 的目标 01-18 只有 01-17 候选。
        acc = _acc(None, target="20280118", cutoff="20280118", mode=NEXT)
        assert acc.completeness == osx.UNKNOWN
        assert acc.completeness_reason.startswith("calendar_uncovered:")
        assert not acc.available
        assert _expected_sessions("20280118", NEXT) == (None, "calendar_uncovered:2028")
        assert osx.multi_session_gate("20280118", NEXT) is None          # 单候选:照常学习
        monkeypatch.undo()
        assert osx.multi_session_gate("20261008", SAME) == "multi_session_target"
        assert osx.multi_session_gate("20260911", SAME) is None

    def test_not_session_aware_makes_no_claims(self):
        slot = {"rate": 0.8, "source": "拟合(海外)"}
        acc = _acc(slot, aware=False)
        assert acc.value_kind == osx.VALUE_LEGACY and acc.rate is None
        assert acc.completeness == osx.UNKNOWN and acc.completeness_reason == "not_session_aware"
        assert not acc.multi_session

    def test_legacy_slot_on_multi_session_target_is_unknown(self):
        slot = {"rate": 0.8, "source": "拟合(海外)", "nav_date": "20261008"}
        acc = _acc(slot)
        assert acc.legacy_slot and acc.multi_session
        assert acc.completeness == osx.UNKNOWN and acc.completeness_reason == "legacy_slot"
        assert acc.missing == [] and not acc.available

    def test_missing_slot_is_partial_not_zero(self):
        acc = _acc(None)
        assert acc.completeness == osx.PARTIAL and len(acc.missing) == 6
        assert acc.rate is None and acc.growth is None


# ---------------------------------------------------------------------------
# 基准链
# ---------------------------------------------------------------------------

class TestBaseChain:
    def _entry(self, pending):
        return {"actual": {"date": "2026-09-29", "nav": "1.0"}, "pending_estimates": pending}

    def test_official_base_when_next_workday_is_target(self):
        base = osx.derive_base_chain({}, target="20260930", mode=SAME, act_ymd="20260929", act_nav="1.0")
        assert base.base_kind == osx.BASE_OFFICIAL and base.base_nav == Decimal("1.0")
        assert base.base_nav_date == "20260929"

    def test_chain_n0_t1_t2(self):
        """验收:N0=1、T1=+10%、T2=-10% → T2 起点 1.1、估算净值 0.99;100 份预估 -11,不是 -10。"""
        entry = self._entry({
            "20260930": slot_with(rec("20260930", "20260930", 10.0)),
            "20261008": slot_with(rec("20261001", "20261008", -10.0)),
        })
        base = osx.derive_base_chain(entry, target="20261008", mode=SAME, act_ymd="20260929", act_nav="1")
        assert base.base_kind == osx.BASE_ESTIMATED_CHAIN
        assert base.base_nav == Decimal("1.1")
        assert [c["nav_date"] for c in base.chain] == ["20260930"]
        acc = _acc(entry["pending_estimates"]["20261008"], cutoff="20261001")
        assert acc.rate == Decimal("-10.0")
        assert osx.estimated_nav(base.base_nav, acc.growth) == Decimal("0.9900")
        assert _preview_amount(100, base.base_nav, acc.growth) == Decimal("-11.0")

    def test_official_t1_replaces_chain_base(self):
        """验收:T1 官净变为 1.08 → T2 起点 1.08、估算净值 0.972、金额 -10.8;T2 率仍 -10%。"""
        entry = {"actual": {"date": "2026-09-30", "nav": "1.08"}, "pending_estimates": {
            "20261008": slot_with(rec("20261001", "20261008", -10.0)),
        }}
        base = osx.derive_base_chain(entry, target="20261008", mode=SAME, act_ymd="20260930", act_nav="1.08")
        assert base.base_kind == osx.BASE_OFFICIAL and base.base_nav == Decimal("1.08")
        acc = _acc(entry["pending_estimates"]["20261008"], cutoff="20261001")
        assert acc.rate == Decimal("-10.0")
        assert osx.estimated_nav(base.base_nav, acc.growth) == Decimal("0.9720")
        assert _preview_amount(100, base.base_nav, acc.growth) == Decimal("-10.800")

    def test_missing_prior_target_leaves_base_unavailable(self):
        """验收:前序净值日缺记录 → 目标完整率可显示,估算净值和金额留空,不套 N0。"""
        entry = self._entry({"20261008": slot_with(rec("20261001", "20261008", -10.0))})
        base = osx.derive_base_chain(entry, target="20261008", mode=SAME, act_ymd="20260929", act_nav="1")
        assert base.base_kind == osx.BASE_UNAVAILABLE and base.base_nav is None
        assert base.reason == "chain_incomplete:20260930:missing_sessions"
        acc = _acc(entry["pending_estimates"]["20261008"], cutoff="20261001")
        assert acc.rate == Decimal("-10.0")
        assert osx.estimated_nav(base.base_nav, acc.growth) is None
        assert _preview_amount(100, base.base_nav, acc.growth) is None

    def test_prior_target_incomplete_blocks_chain(self):
        entry = self._entry({
            "20260930": slot_with(rec("20260930", "20260930", 1.0, phase="inflight")),
            "20261008": slot_with(rec("20261001", "20261008", -10.0)),
        })
        base = osx.derive_base_chain(entry, target="20261008", mode=SAME, act_ymd="20260929", act_nav="1")
        assert base.base_kind == osx.BASE_UNAVAILABLE
        assert base.reason.startswith("chain_incomplete:20260930")

    def test_us_holiday_day_in_chain_is_flat(self):
        """劳工节 09-07(A 股开市、美股休市):链上无应有场次 → growth=1,不要求槽。"""
        entry = {"actual": {"date": "2026-09-04", "nav": "2.0"}, "pending_estimates": {
            "20260908": slot_with(rec("20260908", "20260908", 0.5)),
        }}
        base = osx.derive_base_chain(entry, target="20260908", mode=SAME, act_ymd="20260904", act_nav="2.0")
        # 前序全是 flat 日 → 起点仍是最近官净,按 official 返回(chain 保留 flat 明细)
        assert base.base_kind == osx.BASE_OFFICIAL and base.reason == "flat_chain"
        assert base.base_nav == Decimal("2.0")
        assert base.chain == [{"nav_date": "20260907", "growth": Decimal("1"), "kind": "flat"}]

    def test_proxy_anchor_chain_uses_legacy_slot_and_flat_days(self):
        """代理锚(非场次感知):前序日有应有场次 → 用旧槽单场值串接;无应有场次 → flat。"""
        entry = {"actual": {"date": "2026-09-03", "nav": "1.0"}, "pending_estimates": {
            "20260904": {"rate": 1.0, "source": "拟合(海外)"},        # 周五,有场
            "20260908": {"rate": 0.5, "source": "拟合(海外)"},
        }}
        base = osx.derive_base_chain(entry, target="20260908", mode=SAME, act_ymd="20260903",
                                     act_nav="1.0", session_aware=False)
        assert base.base_kind == osx.BASE_ESTIMATED_CHAIN
        assert base.base_nav == Decimal("1.01")
        assert [(c["nav_date"], c["kind"]) for c in base.chain] == [("20260904", "legacy"), ("20260907", "flat")]
        missing = osx.derive_base_chain({"actual": {}, "pending_estimates": {}}, target="20260908",
                                        mode=SAME, act_ymd="20260903", act_nav="1.0", session_aware=False)
        assert missing.base_kind == osx.BASE_UNAVAILABLE and missing.reason == "chain_missing:20260904"

    def test_legacy_prior_slot_uses_display_pair(self):
        entry = self._entry({
            "20260930": {"rate": 2.0, "source": "拟合(海外)", "display_rate": 1.8,
                         "display_source": "拟合·校准(海外)"},
            "20261008": slot_with(rec("20261001", "20261008", -10.0)),
        })
        base = osx.derive_base_chain(entry, target="20261008", mode=SAME, act_ymd="20260929", act_nav="1")
        assert base.base_kind == osx.BASE_ESTIMATED_CHAIN
        assert base.base_nav == Decimal("1.018")
        assert base.chain[0]["kind"] == osx.VALUE_LEGACY

    def test_target_not_after_official(self):
        base = osx.derive_base_chain({}, target="20260929", mode=SAME, act_ymd="20260929", act_nav="1")
        assert base.base_kind == osx.BASE_UNAVAILABLE and base.reason == "target_not_after_official"

    def test_missing_official_nav(self):
        base = osx.derive_base_chain({}, target="20260930", mode=SAME, act_ymd="20260929", act_nav="0")
        assert base.base_kind == osx.BASE_UNAVAILABLE and base.reason == "missing_official"


# ---------------------------------------------------------------------------
# 展示选择
# ---------------------------------------------------------------------------

class TestSelectDisplayTarget:
    V, P = osx.PURPOSE_VALUATION, osx.PURPOSE_PNL

    def sel(self, purpose, *, act="20260910", closed="20260910", inflight=None, today="20260911", mode=SAME):
        return osx.select_display_target(mode=mode, act_ymd=act, closed_session=closed,
                                         inflight_session=inflight, today_bjt_ymd=today, purpose=purpose)

    def test_no_inflight(self):
        for purpose in (self.V, self.P):
            t = self.sel(purpose)
            assert (t.target, t.cutoff_session, t.include_inflight, t.state) == ("20260910", "20260910", False, "closed")

    def test_evening_same_nav_date_valuation_includes_inflight_pnl_does_not(self):
        # 长假:已收盘 10-01、在途 10-02,两场同归 10-08
        v = self.sel(self.V, act="20260929", closed="20261001", inflight="20261002", today="20261002")
        p = self.sel(self.P, act="20260929", closed="20261001", inflight="20261002", today="20261002")
        assert v.target == "20261008" and v.include_inflight and v.state == "inflight_same_nav"
        assert p.target == "20261008" and not p.include_inflight and p.cutoff_session == "20261001"

    def test_evening_new_nav_date_previous_unconfirmed_holds(self):
        # 周四晚:在途 09-11(→09-11),已收盘 09-10(→09-10)未确认(act 09-09)
        for purpose in (self.V, self.P):
            t = self.sel(purpose, act="20260909", closed="20260910", inflight="20260911", today="20260911")
            assert t.target == "20260910" and not t.include_inflight and t.state == "hold_previous"

    def test_evening_new_nav_date_previous_confirmed(self):
        v = self.sel(self.V, act="20260910", closed="20260910", inflight="20260911", today="20260911")
        p = self.sel(self.P, act="20260910", closed="20260910", inflight="20260911", today="20260911")
        assert v.target == "20260911" and v.include_inflight and v.state == "inflight_new_target"
        assert p.target == "20260910" and not p.include_inflight

    def test_after_midnight_both_include_inflight_even_if_previous_unconfirmed(self):
        for purpose in (self.V, self.P):
            t = self.sel(purpose, act="20260909", closed="20260910", inflight="20260911", today="20260912")
            assert t.target == "20260911" and t.include_inflight and t.state == "inflight_after_midnight"

    def test_saturday_early_morning_friday_session_still_inflight(self):
        """周六凌晨仍可能有周五美股在途:不被北京周末短路。"""
        t = self.sel(self.P, act="20260910", closed="20260910", inflight="20260911", today="20260912")
        assert t.target == "20260911" and t.include_inflight

    def test_next_day_mode_evening(self):
        # us_next_day:在途 09-11(→09-14)、已收盘 09-10(→09-11),act 09-11 已确认 → 估值列切新目标
        v = self.sel(self.V, act="20260911", closed="20260910", inflight="20260911", today="20260911", mode=NEXT)
        assert v.target == "20260914" and v.include_inflight

    def test_invalid_closed_session(self):
        assert osx.select_display_target(mode=SAME, act_ymd="20260910", closed_session="bad",
                                         inflight_session=None, today_bjt_ymd="20260911",
                                         purpose=self.V) is None


    def proxy(self, purpose, **kw):
        kw.setdefault("mode", SAME)
        return osx.select_display_target(
            mode=kw["mode"], act_ymd=kw.get("act", "20260917"), closed_session=kw.get("closed", "20260917"),
            inflight_session=kw.get("inflight"), today_bjt_ymd=kw.get("today", "20260919"),
            purpose=purpose, session_aware=False,
        )

    def test_proxy_after_midnight_rolls_to_inflight_nav_date_without_inflight_value(self):

        for purpose in (self.V, self.P):
            t = self.proxy(purpose, inflight="20260918")
            assert (t.target, t.cutoff_session, t.include_inflight, t.state, t.inflight_session) == (
                "20260918", "20260918", False, osx.STATE_PROXY_AFTER_MIDNIGHT, None)

    def test_proxy_after_midnight_previous_unconfirmed_still_rolls(self):

        t = self.proxy(self.P, act="20260916", inflight="20260918")
        assert t.target == "20260918" and t.state == osx.STATE_PROXY_AFTER_MIDNIGHT

    def test_proxy_evening_before_midnight_holds_closed(self):
        """零点前(北京 09-18 21:35,今日 == 在途场日历日)→ 与旧行为逐位相同:最近已收盘场 09-17;
        代理锚永不出现 inflight_* / hold_previous 状态。"""
        for purpose in (self.V, self.P):
            for act in ("20260917", "20260916"):
                t = self.proxy(purpose, act=act, inflight="20260918", today="20260918")
                assert (t.target, t.cutoff_session, t.include_inflight, t.state) == (
                    "20260917", "20260917", False, "closed")

    def test_proxy_without_inflight_session_unchanged(self):
        """无在途(04:00 后 / 周日凌晨 / 老调用未传钟快照)→ 旧行为:最近已收盘场。"""
        t = self.proxy(self.V, closed="20260918", inflight=None)
        assert (t.target, t.cutoff_session, t.state) == ("20260918", "20260918", "closed")

    def test_proxy_after_midnight_same_nav_date_as_closed_stays_closed(self):
        """长假:已收盘 10-02、在途 10-05 同归 10-08 → 翻页无处可翻,保持已收盘选择(截止 10-02)。"""
        t = self.proxy(self.P, act="20260930", closed="20261002", inflight="20261005", today="20261006")
        assert (t.target, t.cutoff_session, t.include_inflight, t.state) == (
            "20261008", "20261002", False, "closed")

    def test_proxy_saturday_early_morning_rolls_friday_nav_date(self):
        """周六凌晨(含周六凌晨的周五场):代理锚同样翻到周五净值日。"""
        t = self.proxy(self.V, act="20260910", closed="20260910", inflight="20260911", today="20260912")
        assert t.target == "20260911" and t.state == osx.STATE_PROXY_AFTER_MIDNIGHT

    def test_session_aware_default_unchanged_by_new_kwarg(self):
        """默认 session_aware=True:真外盘 us 锚零点后仍是含在途的 inflight_after_midnight。"""
        t = self.sel(self.P, act="20260917", closed="20260917", inflight="20260918", today="20260919")
        assert t.include_inflight and t.state == "inflight_after_midnight"


class TestDetailSerialisation:
    def test_detail_is_json_safe_and_keeps_missing_amount_null(self):
        slot = slot_with(rec("20261001", "20261008", 1.0), rec("20261005", "20261008", 0.2))
        acc = _acc(slot, cutoff="20261005")
        base = osx.derive_base_chain({"pending_estimates": {}}, target="20261008", mode=SAME,
                                     act_ymd="20260929", act_nav="1")
        detail = osx.accumulation_detail(acc, base, estimated_nav_value=None, amount_available=False)
        assert detail["target_nav_date"] == "2026-10-08"
        assert detail["sessions"] == ["2026-10-01", "2026-10-05"]
        assert detail["missing_sessions"] == ["2026-10-02"]
        assert detail["completeness"] == "partial"
        assert detail["estimated_nav"] is None and detail["amount_available"] is False
        assert detail["base_kind"] == "unavailable"
        import json
        json.dumps(detail, allow_nan=False)


# ---------------------------------------------------------------------------
# v1.10.23 假期 FX 保底分层:参考累计 / 整段 FX 补算(设计稿 §6)
# ---------------------------------------------------------------------------

def _ref(session, target, index_rate, *, level_before=7.10, anchor="usIXIC", **extra):
    """一条 L3「FX 未知」参考场记录(fx_pp 恒 0 → index_rate == raw_rate)。

    R4 P2-2:默认带 `anchor` —— `_fx_recovery_growth` 已改 fail-closed(缺锚 / 未知锚
    一律不补算),写侧本就始终写 anchor,fixture 必须跟上真实形状。"""
    return rec(session, target, index_rate, fx_mode=osx.FX_MODE_NEUTRAL_REFERENCE,
               fx_known=False, fx_pp=0.0, fx_pair=None, index_rate=index_rate,
               anchor=anchor, fx_level_before=level_before,
               learning_block="fx_neutral_reference", **extra)


class TestFallbackDisabledFailClosed:
    """R4 P2-1:关闭开关时的拒收判据必须 fail-closed。

    `record_fx_mode` 把缺失 / 非法 `fx_mode` grandfather 成 `fresh`,于是只看 fx_mode
    会让「fx_known=False 但没写或写坏 fx_mode」的脏记录被当 fresh 放行进主估值 ——
    而它的 raw_rate 根本不含 FX。判据改成 fx_mode 与 fx_known 的并集。
    """

    @pytest.mark.parametrize("fx_mode, why", [
        (None, "缺 fx_mode"),
        ("", "空串"),
        ("bogus", "非法值"),
        ("fresh", "被写成 fresh(自相矛盾)"),
    ])
    def test_unknown_fx_without_valid_mode_is_rejected_when_disabled(self, fx_mode, why):
        r = rec("20261001", "20261008", 1.0, fx_known=False, index_rate=1.0, anchor="usIXIC")
        if fx_mode is None:
            r.pop("fx_mode", None)
        else:
            r["fx_mode"] = fx_mode
        slot = slot_with(r)
        acc = _acc(slot, cutoff="20261001", fallback_enabled=False)
        assert acc.session_count == 0, why
        assert acc.rate is None, why
        # R5 P1 起:带保底出身的槽在**进入场次循环之前**就整体拒收,拒收原因落在
        # `completeness_reason`(不再逐场记 issues)。两条路径都可达同一结论:
        # `fallback_rejected` 是消费方唯一该看的字段。
        assert acc.fallback_rejected is True, why
        assert acc.completeness_reason == osx.REASON_FALLBACK_DISABLED, why

    @pytest.mark.parametrize("fx_mode", [None, "", "bogus", "fresh"])
    def test_same_records_are_reference_when_enabled(self, fx_mode):
        """开启时同一批记录按参考态处理(fx_known=False 就是参考场,与 fx_mode 写没写无关)。"""
        r = rec("20261001", "20261008", 1.0, fx_known=False, index_rate=1.0, anchor="usIXIC")
        if fx_mode is None:
            r.pop("fx_mode", None)
        else:
            r["fx_mode"] = fx_mode
        acc = _acc(slot_with(r), cutoff="20261001")
        assert acc.session_count == 1
        assert acc.reference is True
        assert acc.rate == Decimal("1.0000")

    def test_legacy_record_without_both_keys_still_grandfathered(self):
        """两键都缺的旧记录:record_fx_known 返 True、fx_mode 返 fresh → 关闭时照常放行。"""
        slot = slot_with(rec("20261001", "20261008", 1.0))
        acc = _acc(slot, cutoff="20261001", fallback_enabled=False)
        assert acc.session_count == 1
        assert acc.issues == []
        assert acc.rate == Decimal("1.0000")


class TestReferenceAccumulation:
    def test_legacy_record_without_keys_is_grandfathered_fresh(self):
        """旧记录缺 fx_mode / fx_known → fresh + 已知,逐位沿用 v1.10.22 算法。"""
        slot = slot_with(rec("20261001", "20261008", 1.0), rec("20261002", "20261008", -0.5))
        acc = _acc(slot, cutoff="20261002")
        assert acc.reference is False
        assert acc.fx_unknown_sessions == []
        assert acc.index_growth is None and acc.fx_growth is None
        assert acc.rate == Decimal("0.4950")          # 1.01 × 0.995 − 1

    def test_any_unknown_session_marks_reference_and_uses_index_rate(self):
        """任一场 fx_known=False → 整段 reference,**所有场**改用 index_rate 复利。

        已知场 raw 1.20 含 FX 0.20pp → index_rate 1.00;参考场 index 0.50。
        参考累计 = 1.01 × 1.005 − 1 = 1.505%,而非 1.012 × 1.005 − 1。
        """
        known = rec("20261001", "20261008", 1.20, fx_mode=osx.FX_MODE_FRESH, fx_known=True,
                    fx_pp=0.20, fx_pair="USDCNH", index_rate=1.00)
        slot = slot_with(known, _ref("20261002", "20261008", 0.50))
        acc = _acc(slot, cutoff="20261002")
        assert acc.reference is True
        assert acc.fx_unknown_sessions == ["20261002"]
        assert acc.index_growth == Decimal("1.01") * Decimal("1.005")
        assert acc.rate == Decimal("1.5050")
        assert acc.fx_recovered is False and acc.fx_growth is None
        assert acc.available is True                  # 参考只改标签,不影响能否作主值

    def test_fx_recovery_multiplies_whole_segment_once(self):
        """节后 fx_recovery 完整 → growth = index_growth × (after / before),整段一次。"""
        slot = slot_with(_ref("20261001", "20261008", 1.0), _ref("20261002", "20261008", -0.5))
        slot["fx_recovery"] = {"pair": "USDCNH", "level_before": 7.0, "ts_before": 1.0,
                               "level_after": 7.07, "ts_after": 2.0}
        acc = _acc(slot, cutoff="20261002")
        assert acc.fx_recovered is True
        assert acc.fx_growth == Decimal("7.07") / Decimal("7.0")
        assert acc.growth == acc.index_growth * acc.fx_growth
        # 1.01 × 0.995 × 1.01 − 1 = 1.0149995 − 1 = 1.49995% → 4 位量化 1.5000
        assert acc.rate == Decimal("1.5000")

    def test_incomplete_fx_recovery_leaves_reference_uncorrected(self):

        slot = slot_with(_ref("20261001", "20261008", 1.0), _ref("20261002", "20261008", -0.5))
        slot["fx_recovery"] = {"pair": "USDCNH", "level_before": 7.0, "level_after": None}
        acc = _acc(slot, cutoff="20261002")
        assert acc.reference is True and acc.fx_recovered is False
        assert acc.growth == acc.index_growth
        assert acc.rate == Decimal("0.4950")

    def test_non_positive_levels_rejected(self):
        slot = slot_with(_ref("20261001", "20261008", 1.0))
        for bad in ({"level_before": 0.0, "level_after": 7.0},
                    {"level_before": 7.0, "level_after": -1.0},
                    {"level_before": "x", "level_after": 7.0}):
            slot["fx_recovery"] = {"pair": "USDCNH", "ts_before": 1.0, "ts_after": 2.0, **bad}
            assert _acc(slot, cutoff="20261001").fx_recovered is False

    # —— R3 P2:读侧时序 / pair 守门(写侧已有同约束,读侧不假设槽是本版写的)——

    @pytest.mark.parametrize("bad, why", [
        ({"level_before": 7.0, "level_after": 7.07}, "缺两个时间戳"),
        ({"level_before": 7.0, "level_after": 7.07, "ts_before": 1.0}, "缺 ts_after"),
        ({"level_before": 7.0, "level_after": 7.07, "ts_after": 2.0}, "缺 ts_before"),
        ({"level_before": 7.0, "level_after": 7.07, "ts_before": 2.0, "ts_after": 2.0}, "时间戳相等"),
        ({"level_before": 7.0, "level_after": 7.07, "ts_before": 9.0, "ts_after": 2.0}, "时间戳逆序"),
        ({"level_before": 7.0, "level_after": 7.07, "ts_before": "x", "ts_after": 2.0}, "ts 非有限"),
    ])
    def test_timestamp_gate_rejects_incoherent_recovery(self, bad, why):
        """时序是这条补算的全部意义:before 必须是假期前、after 必须是节后。"""
        slot = slot_with(_ref("20261001", "20261008", 1.0))
        slot["fx_recovery"] = {"pair": "USDCNH", **bad}
        acc = _acc(slot, cutoff="20261001")
        assert acc.fx_recovered is False, why
        assert acc.fx_growth is None, why
        assert acc.reference is True                 # 仍是参考累计,只是没补算
        assert acc.growth == acc.index_growth

    @pytest.mark.parametrize("pair", [None, "", "HKDCNH", 123])
    def test_pair_gate_rejects_missing_or_mismatched(self, pair):
        """pair 缺失 / 非串 / 与该锚(usIXIC → USDCNH)不符 → 不补算(错币种比不补更糟)。"""
        slot = slot_with(_ref("20261001", "20261008", 1.0, anchor="usIXIC"))
        slot["fx_recovery"] = {"pair": pair, "level_before": 7.0, "ts_before": 1.0,
                               "level_after": 7.07, "ts_after": 2.0}
        assert _acc(slot, cutoff="20261001").fx_recovered is False

    @pytest.mark.parametrize("anchor, why", [
        (None, "记录缺 anchor"),
        ("", "anchor 空串"),
        ("sh000300", "域内锚,不在 _ANCHOR_CURRENCY"),
        ("usUNKNOWN", "未知 us 锚"),
    ])
    def test_anchor_gate_is_fail_closed(self, anchor, why):
        """R4 P2-2:拿不到锚 / 锚不在 _ANCHOR_CURRENCY → **一律不补算**(不再放行)。

        写侧 `_stamp_fx_recovery` 始终带 anchor(它只对 _ANCHOR_CURRENCY 命中的锚写),
        旧版本根本没有 fx_recovery 这个键 —— 没有真实兼容需求,放行等于给脏槽开后门。
        """
        slot = slot_with(_ref("20261001", "20261008", 1.0, anchor=anchor))
        slot["fx_recovery"] = {"pair": "USDCNH", "level_before": 7.0, "ts_before": 1.0,
                               "level_after": 7.07, "ts_after": 2.0}
        acc = _acc(slot, cutoff="20261001")
        assert acc.fx_recovered is False, why
        assert acc.fx_growth is None, why
        assert acc.reference is True                  # 仍是参考累计,只是没补算
        assert acc.growth == acc.index_growth

    def test_matching_pair_accepted(self):
        slot = slot_with(_ref("20261001", "20261008", 1.0, anchor="usIXIC"))
        slot["fx_recovery"] = {"pair": "USDCNH", "level_before": 7.0, "ts_before": 1.0,
                               "level_after": 7.07, "ts_after": 2.0}
        assert _acc(slot, cutoff="20261001").fx_recovered is True

    def test_hk_anchor_matches_hkdcnh(self):
        """hk 真外盘锚配 HKDCNH 才算一致(证明校验是查表而非硬编码 USDCNH)。"""
        slot = slot_with(_ref("20261001", "20261008", 1.0, anchor="hkHSI"))
        slot["fx_recovery"] = {"pair": "HKDCNH", "level_before": 0.90, "ts_before": 1.0,
                               "level_after": 0.909, "ts_after": 2.0}
        assert _acc(slot, cutoff="20261001").fx_recovered is True

    def test_single_reference_session_still_goes_through_fx_channel(self):
        """单场参考也走整段补算通道,节后首笔新鲜 FX 到来能自动校准。"""
        slot = slot_with(_ref("20261001", "20261008", 1.0))
        slot["fx_recovery"] = {"pair": "USDCNH", "level_before": 7.0, "ts_before": 1.0,
                               "level_after": 7.07, "ts_after": 2.0}
        acc = _acc(slot, cutoff="20261001")
        assert acc.value_kind == osx.VALUE_SINGLE
        assert acc.fx_recovered is True
        assert acc.rate == Decimal("2.0100")          # 1.01 × 1.01 − 1

    def test_missing_index_rate_blocks_compound(self):
        """index_rate 与 raw_rate 同缺(脏记录)→ 不猜,compound_block。"""
        bad = _ref("20261001", "20261008", 1.0)
        bad["index_rate"] = None
        bad["fx_pp"] = None
        bad["raw_rate"] = float("nan")
        slot = {"rate": 1.0, "source": "拟合(海外)", "nav_date": "20261008", "key_shifted": True,
                osx.SESSIONS_KEY: {"20261001": bad}, osx.SESSIONS_VERSION_KEY: 1}
        acc = _acc(slot, cutoff="20261001")
        # raw_rate 非有限 → _valid_record 直接拒,记录不进 used(更早一道门)
        assert acc.session_count == 0

    def test_index_rate_falls_back_to_raw_minus_fx_pp(self):
        """旧记录无 index_rate 键但有 fx_pp → 回落 raw − fx_pp。"""
        old = rec("20261001", "20261008", 1.20, fx_known=False, fx_pp=0.20)
        assert osx.record_index_rate(old) == 1.0
        assert osx.record_fx_mode(old) == osx.FX_MODE_FRESH      # 缺 fx_mode 按 fresh
        assert osx.record_fx_known({"raw_rate": 1.0}) is True     # 缺 fx_known 按 True

    def test_detail_exposes_reference_fields(self):
        slot = slot_with(_ref("20261001", "20261008", 1.0), _ref("20261002", "20261008", -0.5))
        slot["fx_recovery"] = {"pair": "USDCNH", "level_before": 7.0, "ts_before": 1.0,
                               "level_after": 7.07, "ts_after": 2.0}
        detail = osx.accumulation_detail(_acc(slot, cutoff="20261002"))
        assert detail["reference"] is True
        assert detail["fx_unknown_sessions"] == ["2026-10-01", "2026-10-02"]
        assert detail["fx_recovered"] is True
        assert detail["fx_growth"] == str(Decimal("7.07") / Decimal("7.0"))
        assert detail["fx_modes"] == {"2026-10-01": "neutral_reference",
                                      "2026-10-02": "neutral_reference"}
        import json
        json.dumps(detail, allow_nan=False)

    def test_close_recovery_session_is_not_reference(self):
        """L2 回补场 fx_known=True → 不进参考态,逐位沿用既有复利。"""
        l2 = rec("20261001", "20261008", 1.20, fx_mode=osx.FX_MODE_CLOSE_RECOVERY,
                 fx_known=True, fx_pp=0.20, fx_pair="USDCNH", index_rate=1.00,
                 fx_lag_seconds=3605, fx_source="tencent")
        slot = slot_with(l2, rec("20261002", "20261008", -0.5))
        acc = _acc(slot, cutoff="20261002")
        assert acc.reference is False
        assert acc.rate == Decimal("0.6940")          # 1.012 × 0.995 − 1
        assert osx.record_fx_mode(l2) == osx.FX_MODE_CLOSE_RECOVERY


class TestFallbackProvenanceBypass:
    """R5 P1:两类槽绕过关闭开关 —— 判定必须落在**槽的出身**上,不能从最终 issues 反推。

    (a) 无 `sessions` 但槽级带 `fx_mode` / `learning_block=fx_*` → 被判 legacy_slot、
        issues 恒空,消费方判不出拒收,关闭时仍出主值 / 估算净值 / 金额;
    (b) L2/L3 记录先命中 mapping_mismatch / mode_mismatch 就 continue,轮不到关闭判据,
        issues 里留的是 mismatch 而非 fx_fallback_disabled。
    """

    @pytest.mark.parametrize("slot, expect, why", [
        ({}, False, "空槽"),
        ({"rate": 1.0, "source": "拟合(海外)"}, False, "纯旧槽,无任何新字段"),
        ({"fx_mode": osx.FX_MODE_NEUTRAL_REFERENCE}, True, "槽级 L3 标记"),
        ({"fx_mode": osx.FX_MODE_CLOSE_RECOVERY}, True, "槽级 L2 标记"),
        ({"fx_mode": osx.FX_MODE_FRESH}, False, "槽级标记是 fresh"),
        ({"learning_block": "fx_neutral_reference"}, True, "槽级学习闸(L3)"),
        ({"learning_block": "fx_close_recovery"}, True, "槽级学习闸(L2)"),
        ({"learning_block": "multi_session_target"}, False, "非 fx_ 前缀的学习闸"),
    ])
    def test_slot_level_provenance(self, slot, expect, why):
        assert osx.slot_has_fallback_provenance(slot) is expect, why

    def test_record_level_provenance(self):
        """任一原始场次记录带保底层即为真。

        R6 起**直接扫描原始 `slot["sessions"]`,不经 `session_records()`** ——
        后者会用 `_valid_record` 滤掉缺必填字段的记录,一条损坏的 L3 就能让判定漏掉。
        """
        assert osx.slot_has_fallback_provenance(
            slot_with(_ref("20261001", "20261008", 1.0))) is True
        assert osx.slot_has_fallback_provenance(
            slot_with(rec("20261001", "20261008", 1.0, fx_known=False))) is True
        assert osx.slot_has_fallback_provenance(
            slot_with(rec("20261001", "20261008", 1.0))) is False

    # —— (a) 无 sessions 的槽级标记槽 ——

    def test_marked_legacy_slot_rejected_when_disabled(self):
        slot = {"rate": 1.23, "source": "拟合(海外)", "nav_date": "20261008",
                "key_shifted": True, "fx_mode": osx.FX_MODE_NEUTRAL_REFERENCE,
                "learning_block": "fx_neutral_reference"}
        acc = _acc(slot, cutoff="20261008", fallback_enabled=False)
        assert acc.fallback_rejected is True
        assert acc.legacy_slot is False, "带保底出身的槽不得享受 legacy 豁免"
        assert acc.completeness == osx.PARTIAL
        assert acc.completeness_reason == osx.REASON_FALLBACK_DISABLED
        assert acc.rate is None and acc.growth is None
        assert acc.session_count == 0
        assert acc.available is False

    def test_marked_legacy_slot_still_works_when_enabled(self):
        slot = {"rate": 1.23, "source": "拟合(海外)", "nav_date": "20261008",
                "key_shifted": True, "fx_mode": osx.FX_MODE_NEUTRAL_REFERENCE}
        acc = _acc(slot, cutoff="20261008")
        assert acc.fallback_rejected is False
        assert acc.legacy_slot is True          # 开启时仍按既有升级窗口兼容处理

    def test_unmarked_legacy_slot_grandfathered_when_disabled(self):
        """反向守门:真正没有任何新字段的旧槽继续 grandfather。"""
        slot = {"rate": 1.23, "source": "拟合(海外)", "nav_date": "20261008",
                "key_shifted": True}
        acc = _acc(slot, cutoff="20261008", fallback_enabled=False)
        assert acc.fallback_rejected is False
        assert acc.legacy_slot is True
        assert acc.completeness_reason == "legacy_slot"

    # —— (b) 先命中 mismatch 的 L2/L3 记录 ——

    @pytest.mark.parametrize("mutate, why", [
        ({"target_nav_date": "20261009"}, "mapping_mismatch 先命中"),
        ({"nav_day_mode": NEXT}, "mode_mismatch 先命中"),
    ])
    def test_mismatched_fallback_record_still_reports_disabled(self, mutate, why):
        r = _ref("20261001", "20261008", 1.0)
        r.update(mutate)
        slot = {"rate": 1.0, "source": "拟合(海外)", "nav_date": "20261008",
                "key_shifted": True, osx.SESSIONS_KEY: {"20261001": r},
                osx.SESSIONS_VERSION_KEY: 1}
        acc = _acc(slot, cutoff="20261008", fallback_enabled=False)
        assert acc.fallback_rejected is True, why
        assert acc.session_count == 0, why
        assert acc.rate is None, why

    def test_fresh_mismatch_still_reports_mismatch_when_disabled(self):
        """反向守门:fresh 记录的 mapping_mismatch 原因不被本次改动改写。"""
        r = rec("20261001", "20261008", 1.0)
        r["target_nav_date"] = "20261009"
        slot = {"rate": 1.0, "source": "拟合(海外)", "nav_date": "20261008",
                "key_shifted": True, osx.SESSIONS_KEY: {"20261001": r},
                osx.SESSIONS_VERSION_KEY: 1}
        acc = _acc(slot, cutoff="20261008", fallback_enabled=False)
        assert acc.fallback_rejected is False
        assert [w for _s, w in acc.issues] == ["mapping_mismatch"]

    def test_detail_exposes_fallback_rejected(self):
        slot = {"rate": 1.23, "source": "拟合(海外)", "nav_date": "20261008",
                "key_shifted": True, "learning_block": "fx_close_recovery"}
        d = osx.accumulation_detail(_acc(slot, cutoff="20261008", fallback_enabled=False))
        assert d["fallback_rejected"] is True
        assert d["completeness_reason"] == osx.REASON_FALLBACK_DISABLED
        import json
        json.dumps(d, allow_nan=False)

    # —— 起点链 ——

    def test_base_chain_rejects_marked_prior_day_when_disabled(self):
        e = {"pending_estimates": {
            T0930_KEY: {"rate": 10.0, "source": "拟合(海外)", "nav_date": T0930_KEY,
                        "key_shifted": True, "fx_mode": osx.FX_MODE_NEUTRAL_REFERENCE},
        }}
        base = osx.derive_base_chain(e, target="20261008", mode=SAME, act_ymd="20260929",
                                     act_nav="1.0", fallback_enabled=False)
        assert base.available is False
        assert base.reason.startswith("chain_fx_fallback_disabled")

    def test_base_chain_keeps_unmarked_prior_day(self):
        """反向守门:无标记的前序旧槽仍照常串接。"""
        e = {"pending_estimates": {
            T0930_KEY: {"rate": 10.0, "source": "拟合(海外)", "nav_date": T0930_KEY,
                        "key_shifted": True},
        }}
        base = osx.derive_base_chain(e, target="20261008", mode=SAME, act_ymd="20260929",
                                     act_nav="1.0", fallback_enabled=False)
        assert base.available is True
        assert base.base_kind == osx.BASE_ESTIMATED_CHAIN


class TestUsedAnchorConsistency:
    """R5 P2:整段 FX 补算要求 acc.used 每条都有同一个已知锚。"""

    def _slot(self, *anchors):
        days = ("20261001", "20261002", "20261005")
        recs = []
        for day, a in zip(days, anchors):
            r = _ref(day, "20261008", 1.0, anchor=a)
            if a is None:
                r.pop("anchor", None)
            recs.append(r)
        slot = slot_with(*recs)
        slot["fx_recovery"] = {"pair": "USDCNH", "level_before": 7.0, "ts_before": 1.0,
                               "level_after": 7.07, "ts_after": 2.0}
        return slot

    @pytest.mark.parametrize("anchors, why", [
        ((None, "usIXIC"), "缺失项在首场"),
        (("usIXIC", None), "缺失项在末场"),
        ((None, None), "全缺"),
        (("usIXIC", "sh000300"), "混入域内锚"),
        (("usIXIC", "usUNKNOWN"), "混入未知锚"),
    ])
    def test_inconsistent_anchors_block_recovery(self, anchors, why):
        acc = _acc(self._slot(*anchors), cutoff="20261005")
        assert acc.fx_recovered is False, why
        assert acc.fx_growth is None, why
        assert acc.reference is True                  # 仍是参考累计,只是没补算
        assert acc.growth == acc.index_growth

    def test_all_same_known_anchor_allows_recovery(self):
        acc = _acc(self._slot("usIXIC", "usIXIC"), cutoff="20261005")
        assert acc.fx_recovered is True
        assert acc.fx_growth == Decimal("7.07") / Decimal("7.0")

    def test_single_session_missing_anchor_still_blocked(self):
        """既有用例语义保留:单场缺 anchor 同样不补算。"""
        acc = _acc(self._slot(None), cutoff="20261001")
        assert acc.fx_recovered is False


class TestProvenanceBeatsEarlyReturns:
    """R6 P1:provenance 判定必须排在**所有**早返回之前,且不漏无效原始记录。

    三个绕过点:① `calendar_uncovered:CN` 先返回(2028 目标);② `not session_aware`
    先返回(基金改锚到代理锚后读历史 L2/L3 槽);③ helper 经 `session_records()`
    过滤,缺必填字段的 fallback 记录被滤掉 → helper 返 False。
    """

    MARK = {"fx_mode": osx.FX_MODE_NEUTRAL_REFERENCE,
            "learning_block": "fx_neutral_reference"}

    def _slot(self, nav_date, **extra):
        s = {"rate": 1.23, "source": "拟合(海外)", "nav_date": nav_date, "key_shifted": True}
        s.update(extra)
        return s

    # —— ① 日历未覆盖(2028)——

    def test_calendar_uncovered_target_still_rejected(self):
        acc = _acc(self._slot("20281003", **self.MARK), target="20281003",
                   cutoff="20281003", fallback_enabled=False)
        assert acc.fallback_rejected is True
        assert acc.completeness_reason == osx.REASON_FALLBACK_DISABLED
        assert acc.rate is None and acc.session_count == 0

    def test_calendar_uncovered_unmarked_still_reports_calendar(self):
        """反向守门:无标记的槽在日历未覆盖时仍报 calendar_uncovered:CN。"""
        acc = _acc(self._slot("20281003"), target="20281003", cutoff="20281003",
                   fallback_enabled=False)
        assert acc.fallback_rejected is False
        assert acc.completeness_reason == "calendar_uncovered:CN"

    # —— ② 代理锚(session_aware=False)——

    def test_proxy_anchor_slot_still_rejected(self):
        acc = _acc(self._slot("20261008", **self.MARK), cutoff="20261008",
                   aware=False, fallback_enabled=False)
        assert acc.fallback_rejected is True
        assert acc.completeness_reason == osx.REASON_FALLBACK_DISABLED
        assert acc.legacy_slot is False, "拒收后不得再享受 legacy 豁免"

    def test_proxy_anchor_unmarked_still_not_session_aware(self):
        acc = _acc(self._slot("20261008"), cutoff="20261008", aware=False,
                   fallback_enabled=False)
        assert acc.fallback_rejected is False
        assert acc.completeness_reason == "not_session_aware"
        assert acc.legacy_slot is True

    # —— ③ 无效原始记录 ——

    @pytest.mark.parametrize("drop", ["updated_at", "raw_source", "phase", "raw_rate"])
    def test_invalid_fallback_record_still_detected(self, drop):
        """缺必填字段的 L3 记录会被 `_valid_record` 滤掉,但出身仍在。"""
        bad = _ref("20261001", "20261008", 1.0)
        bad.pop(drop, None)
        slot = self._slot("20261008", **{osx.SESSIONS_KEY: {"20261001": bad},
                                         osx.SESSIONS_VERSION_KEY: 1})
        assert osx.slot_has_fallback_provenance(slot) is True, drop
        acc = _acc(slot, cutoff="20261008", fallback_enabled=False)
        assert acc.fallback_rejected is True, drop
        assert acc.rate is None, drop

    def test_record_level_learning_block_detected(self):
        """记录级 learning_block(fx_ 前缀)同样算出身。"""
        rec_only_block = rec("20261001", "20261008", 1.0,
                             learning_block="fx_close_recovery")
        slot = self._slot("20261008", **{osx.SESSIONS_KEY: {"20261001": rec_only_block},
                                         osx.SESSIONS_VERSION_KEY: 1})
        assert osx.slot_has_fallback_provenance(slot) is True

    def test_helper_has_no_log_side_effect(self, caplog):
        """helper 是纯判定,会被前序日循环反复调用 —— 不得对损坏槽打 warning。"""
        import logging
        broken = {"rate": 1.0, "source": "x", "nav_date": "20261008",
                  osx.SESSIONS_KEY: {"20261001": {"junk": True}},
                  osx.SESSIONS_VERSION_KEY: 1}
        with caplog.at_level(logging.WARNING, logger="core.valuation.overseas_sessions"):
            assert osx.slot_has_fallback_provenance(broken) is False
        assert caplog.records == [], "helper 不该有日志副作用"

    def test_non_dict_session_values_ignored(self):
        slot = self._slot("20261008", **{osx.SESSIONS_KEY: {"20261001": "junk", "x": 5},
                                         osx.SESSIONS_VERSION_KEY: 1})
        assert osx.slot_has_fallback_provenance(slot) is False

    # —— 早返回不再伪造 missing ——

    def test_rejection_does_not_fabricate_missing(self):
        acc = _acc(self._slot("20261008", **self.MARK), cutoff="20261008",
                   fallback_enabled=False)
        assert acc.missing == [], "拒收发生在数场次之前,不该拼出 missing"
        assert acc.issues == [], "issues 不承担开关拒收信号"

    # —— 起点链同样受益 ——

    def test_base_chain_rejects_invalid_fallback_record(self):
        bad = _ref("20260930", T0930_KEY, 10.0)
        bad.pop("updated_at", None)
        e = {"pending_estimates": {T0930_KEY: {
            "rate": 10.0, "source": "拟合(海外)", "nav_date": T0930_KEY, "key_shifted": True,
            osx.SESSIONS_KEY: {"20260930": bad}, osx.SESSIONS_VERSION_KEY: 1}}}
        base = osx.derive_base_chain(e, target="20261008", mode=SAME, act_ymd="20260929",
                                     act_nav="1.0", fallback_enabled=False)
        assert base.available is False
        assert base.reason.startswith("chain_fx_fallback_disabled")


class TestIllegalFxModeFailsClosed:
    """R7 P2:**显式非法** fx_mode 不得绕过关闭开关。

    判据必须是「键在且值 != fresh」,不是「值 ∈ 两个已知枚举」—— 后者会让
    `fx_mode="bogus"` / None / "" 且 `fx_known=True` 的脏记录漏成 fresh,
    关闭时照常完整展示(实测 est_rate=1.23 / est_nav=1.0123)。
    只有**缺键**的旧记录才 grandfather。
    """

    ILLEGAL = [None, "", "bogus", 0, False, [], {"x": 1}]

    # —— 记录级 ——

    @pytest.mark.parametrize("bad", ILLEGAL)
    def test_record_level_illegal_mode_is_provenance(self, bad):
        r = rec("20261001", "20261008", 1.0, fx_known=True)   # fx_known 明确为真
        r["fx_mode"] = bad
        slot = slot_with(r)
        assert osx.slot_has_fallback_provenance(slot) is True, repr(bad)
        acc = _acc(slot, cutoff="20261008", fallback_enabled=False)
        assert acc.fallback_rejected is True, repr(bad)
        assert acc.rate is None and acc.session_count == 0, repr(bad)

    def test_record_level_explicit_fresh_is_not_provenance(self):
        """显式写 fresh 是正常 L1 记录,不算保底出身。"""
        r = rec("20261001", "20261008", 1.0, fx_known=True, fx_mode=osx.FX_MODE_FRESH)
        assert osx.slot_has_fallback_provenance(slot_with(r)) is False

    def test_record_level_missing_key_grandfathered(self):
        """反向守门:缺键的真旧记录继续 grandfather。"""
        assert osx.slot_has_fallback_provenance(
            slot_with(rec("20261001", "20261008", 1.0))) is False

    # —— 槽级 ——

    @pytest.mark.parametrize("bad", ILLEGAL)
    def test_slot_level_illegal_mode_is_provenance(self, bad):
        """槽级从不写 fresh(只在 L2/L3 中选时写),任何显式非 fresh 值都算保底出身。"""
        slot = {"rate": 1.23, "source": "拟合(海外)", "nav_date": "20261008",
                "key_shifted": True, "fx_mode": bad}
        assert osx.slot_has_fallback_provenance(slot) is True, repr(bad)
        acc = _acc(slot, cutoff="20261008", fallback_enabled=False)
        assert acc.fallback_rejected is True, repr(bad)
        assert acc.rate is None, repr(bad)

    def test_slot_level_explicit_fresh_is_not_provenance(self):
        slot = {"rate": 1.23, "source": "拟合(海外)", "nav_date": "20261008",
                "key_shifted": True, "fx_mode": osx.FX_MODE_FRESH}
        assert osx.slot_has_fallback_provenance(slot) is False

    def test_slot_level_missing_key_grandfathered(self):
        slot = {"rate": 1.23, "source": "拟合(海外)", "nav_date": "20261008",
                "key_shifted": True}
        assert osx.slot_has_fallback_provenance(slot) is False
        acc = _acc(slot, cutoff="20261008", fallback_enabled=False)
        assert acc.fallback_rejected is False
        assert acc.legacy_slot is True

    # —— 开启时损坏字段按未知 FX 收口 ——

    @pytest.mark.parametrize("field,bad", [
        ("fx_mode", None), ("fx_mode", ""), ("fx_mode", "bogus"),
        ("fx_mode", []), ("fx_mode", {"x": 1}),
        ("fx_known", None), ("fx_known", "false"), ("fx_known", 0),
        ("fx_known", []), ("fx_known", {"x": 1}),
    ])
    def test_enabled_malformed_metadata_is_reference(self, field, bad):
        r = rec("20261001", "20261008", 1.2, fx_mode=osx.FX_MODE_FRESH,
                fx_known=True, fx_pp=0.2, index_rate=1.0, anchor="usIXIC")
        r[field] = bad
        slot = slot_with(r)
        acc = _acc(slot, cutoff="20261008")
        assert osx.record_fx_mode(r) == osx.FX_MODE_NEUTRAL_REFERENCE
        assert osx.record_fx_known(r) is False
        assert osx.slot_has_fallback_provenance(slot) is True
        assert acc.fallback_rejected is False
        assert acc.reference is True
        assert acc.rate == Decimal("1.0000")
        assert osx.accumulation_detail(acc)["fx_modes"] == {
            "2026-10-01": osx.FX_MODE_NEUTRAL_REFERENCE}
        assert _acc(slot, cutoff="20261008", fallback_enabled=False).fallback_rejected is True

    def test_missing_keys_and_legal_metadata_keep_existing_meaning(self):
        old = rec("20261001", "20261008", 1.0)
        assert osx.record_fx_mode(old) == osx.FX_MODE_FRESH
        assert osx.record_fx_known(old) is True
        for mode, known in ((osx.FX_MODE_FRESH, True),
                            (osx.FX_MODE_CLOSE_RECOVERY, True),
                            (osx.FX_MODE_NEUTRAL_REFERENCE, False)):
            r = {**old, "fx_mode": mode, "fx_known": known}
            assert osx.record_fx_mode(r) == mode
            assert osx.record_fx_known(r) is known


class TestRecordIsFrozenReference:
    """v1.12.8:冻结判据真值表 —— 已收盘 + `final_quote is True` + FX 未知;FX 元数据显式损坏
    按未知(与读侧 record_fx_known 同为 fail-closed),缺键的旧记录按已知不冻结。"""

    BASE = {"phase": osx.PHASE_CLOSED, "final_quote": True,
            "fx_mode": osx.FX_MODE_NEUTRAL_REFERENCE, "fx_known": False}

    @pytest.mark.parametrize(("overrides", "expected"), [
        ({}, True),
        ({"fx_known": "false"}, True),
        ({"fx_known": None}, True),
        ({"fx_mode": "bogus", "fx_known": True}, True),
        ({"fx_mode": osx.FX_MODE_FRESH, "fx_known": True}, False),
        ({"fx_mode": osx.FX_MODE_CLOSE_RECOVERY, "fx_known": True}, False),
        ({"phase": osx.PHASE_INFLIGHT}, False),
        ({"final_quote": False}, False),
        ({"final_quote": "true"}, False),
    ])
    def test_truth_table(self, overrides, expected):
        assert osx.record_is_frozen_reference({**self.BASE, **overrides}) is expected

    def test_legacy_record_without_fx_keys_is_not_frozen(self):
        legacy = {k: v for k, v in self.BASE.items() if k not in ("fx_mode", "fx_known")}
        assert osx.record_is_frozen_reference(legacy) is False

    @pytest.mark.parametrize("bad", [None, [], "closed"])
    def test_non_dict_is_not_frozen(self, bad):
        assert osx.record_is_frozen_reference(bad) is False


class TestSlotFxLearningBlock:
    """v1.12.9:保底出身 ≠ 学习阻断 —— 只有 L3 / 显式损坏阻断,L2 与旧 `fx_close_recovery` 标签可学习。"""

    @pytest.mark.parametrize("slot, expect, why", [
        ({}, None, "空槽"),
        ({"rate": 1.0, "source": "拟合(海外)"}, None, "纯旧槽"),
        ({"fx_mode": osx.FX_MODE_FRESH}, None, "槽级 fresh"),
        ({"fx_mode": osx.FX_MODE_CLOSE_RECOVERY}, None, "槽级 L2"),
        ({"fx_mode": osx.FX_MODE_NEUTRAL_REFERENCE}, "fx_neutral_reference", "槽级 L3"),
        ({"fx_mode": "bogus"}, "fx_fallback_provenance", "槽级 fx_mode 非法"),
        ({"fx_mode": None}, "fx_fallback_provenance", "槽级 fx_mode 键在但为 None"),
        ({"learning_block": osx.L2_LEGACY_LEARNING_BLOCK}, None, "v1.12.9 前的 L2 标签"),
        ({"learning_block": "fx_neutral_reference"}, "fx_neutral_reference", "L3 标签"),
        ({"learning_block": "multi_session_target"}, "multi_session_target", "非 FX 标签原样采用"),
        ({"learning_block": osx.L2_LEGACY_LEARNING_BLOCK, "fx_mode": osx.FX_MODE_NEUTRAL_REFERENCE},
         "fx_neutral_reference", "旧 L2 标签但槽级已是 L3"),
        ("junk", None, "非 dict"),
    ])
    def test_slot_level(self, slot, expect, why):
        assert osx.slot_fx_learning_block(slot) == expect, why

    def test_record_level(self):
        l2 = rec("20261001", "20261008", 1.0, fx_mode=osx.FX_MODE_CLOSE_RECOVERY,
                 learning_block=osx.L2_LEGACY_LEARNING_BLOCK)
        assert osx.slot_fx_learning_block(slot_with(l2)) is None
        assert osx.slot_fx_learning_block(
            slot_with(_ref("20261001", "20261008", 1.0))) == "fx_neutral_reference"
        assert osx.slot_fx_learning_block(
            slot_with(rec("20261001", "20261008", 1.0, fx_known=False))) == "fx_neutral_reference"
        assert osx.slot_fx_learning_block(
            slot_with(rec("20261001", "20261008", 1.0, learning_block="fx_neutral_reference"))) == "fx_neutral_reference"
        assert osx.slot_fx_learning_block(
            slot_with(rec("20261001", "20261008", 1.0, fx_known="false"))) == "fx_fallback_provenance"
        assert osx.slot_fx_learning_block(slot_with(rec("20261001", "20261008", 1.0))) is None

    def test_malformed_wins_over_reference_and_ignores_junk_values(self):
        """任一记录损坏即 fail-closed;非 dict 场次值忽略;与 provenance 判定不互相替代。"""
        broken = rec("20261001", "20261008", 1.0, fx_known="false")
        ref = _ref("20261002", "20261008", 1.0)
        slot = slot_with(ref, broken)
        slot[osx.SESSIONS_KEY]["x"] = "junk"
        assert osx.slot_fx_learning_block(slot) == "fx_fallback_provenance"
        assert osx.slot_has_fallback_provenance(slot) is True
        assert osx.slot_has_fallback_provenance({"fx_mode": osx.FX_MODE_CLOSE_RECOVERY}) is True
        assert osx.slot_fx_learning_block({"fx_mode": osx.FX_MODE_CLOSE_RECOVERY}) is None
