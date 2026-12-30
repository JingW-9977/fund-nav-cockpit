"""冠军管理的判定逻辑(v1.15.2):每周一批,按冻结的最小评价协议组批、计重试、守冷却、切换与回退。

窗口统计、四道闸、t 检验、整批控制、选谁,都是协议参考实现 ``core/candidate_lab/scoring.py`` 的事,
这里只验执行方的部分,以及「确实调用了参考实现」。
"""
from datetime import date, timedelta

import pytest

from core.candidate_lab import contract, scoring
from core.valuation import champion as ch

AS_OF = date(2026, 12, 21)                 # 周一
CODE = "100001"
TRACK, CORE, EXT = "lab_track_beta", "lab_combo_core", "lab_combo_ext"


def weekday_calendar(day):
    return day.weekday() < 5


def weekdays_before(day, count):
    out, cursor = [], day
    while len(out) < count:
        cursor -= timedelta(days=1)
        if cursor.weekday() < 5:
            out.append(cursor.isoformat())
    return out[::-1]


def series(count, *, baseline=0.4, end=AS_OF, **candidates):
    """最近 ``count`` 个工作日的样本:现行算法的误差在 ±baseline 间交替,候选的误差在各自的幅度间交替。"""
    out = []
    for index, day in enumerate(weekdays_before(end, count)):
        sign = 1 if index % 2 else -1
        out.append(ch.Sample(day, {name: sign * size for name, size in candidates.items()}, sign * baseline))
    return out


def batch(samples, funds=None, *, as_of=AS_OF, lab="cn", **kwargs):
    return ch.evaluate_batch(as_of=as_of, samples_by_lab={lab: {CODE: samples}}, funds=funds or {},
                             is_trading_day=weekday_calendar, **kwargs)


def fund(**overrides):
    return {**ch.empty_fund("cn"), **overrides}


class TestCalendarHelpers:
    def test_shift_trading_days(self):
        assert ch.shift_trading_days(date(2026, 12, 18), 1, weekday_calendar) == date(2026, 12, 21)
        assert ch.shift_trading_days(AS_OF, 20, weekday_calendar) == date(2027, 1, 18)
        assert ch.shift_trading_days(AS_OF, -1, weekday_calendar) == date(2026, 12, 18)
        assert ch.shift_trading_days(AS_OF, 0, weekday_calendar) == AS_OF

    def test_first_trading_day_of_week(self):
        assert ch.first_trading_day_of_week(date(2026, 12, 23), weekday_calendar) == AS_OF
        holiday_monday = lambda day: day.weekday() < 5 and day != AS_OF          # noqa: E731
        assert ch.first_trading_day_of_week(AS_OF, holiday_monday) == date(2026, 12, 22)
        assert ch.first_trading_day_of_week(AS_OF, lambda day: False) is None


class TestSamplesFromRecords:
    def _pair(self, day, *, ts="2026-12-18T16:00:00.000000Z", status="eligible", baseline=0.3, errors=None,
              excluded=None, code=CODE):
        return {"ts": ts, "kind": "fund_pair", "body": {
            "code": code, "date": day, "status": status, "errors": errors or {TRACK: 0.1, CORE: -0.2},
            "excluded": excluded or {}, "baseline": None if baseline is None else {"diff_display": baseline}}}

    def test_only_eligible_unrevised_pairs_before_the_evaluation_day(self):
        records = [
            self._pair("2026-12-14"),
            self._pair("2026-12-15", status="diagnostic"),
            self._pair("2026-12-16", baseline=None),
            self._pair("2026-12-17", excluded={TRACK: "base_check_mismatch"}),
            self._pair("2026-12-18"),
            {"ts": "2026-12-19T16:00:00.000000Z", "kind": "pair_revision",
             "body": {"code": CODE, "date": "2026-12-18", "old": 0.1, "new": 0.2}},
            self._pair("2026-12-21", ts="2026-12-21T16:00:00.000000Z"),            # 评价日当晚才配上的
            {"ts": "2026-12-18T16:00:00.000000Z", "kind": "batch", "body": {}},
        ]
        samples = ch.samples_from_records(records, before_ts="2026-12-20T16:00:00.000000Z")[CODE]
        assert [s.day for s in samples] == ["2026-12-14", "2026-12-17"]
        assert samples[0].errors == {TRACK: 0.1, CORE: -0.2} and samples[0].baseline == 0.3
        assert samples[1].errors == {CORE: -0.2}, "被排除的候选当天的误差不计,别的候选照计"

    def test_a_later_diagnostic_pair_for_the_same_day_drops_the_sample(self):
        records = [self._pair("2026-12-14"), self._pair("2026-12-14", status="diagnostic")]
        assert ch.samples_from_records(records, before_ts="9") == {}


class TestPromotion:
    def test_clearly_better_candidate_is_promoted(self):
        result = batch(series(25, **{CORE: 0.05}))
        (test,) = result["tests"]
        assert (test["challenger"], test["champion"], test["kind"], test["attempt"]) == (CORE, "", "promote", 1)
        assert test["gates"]["passed"] and test["batch_passed"]
        assert test["stats"]["n"] == 20 and test["window"] == [weekdays_before(AS_OF, 20)[0], "2026-12-18"]
        (decision,) = result["decisions"]
        assert (decision["action"], decision["from"], decision["to"]) == ("promote", "", CORE)
        after = result["funds_after"][CODE]
        assert after == {"lab": "cn", "champion": CORE, "previous": "", "since": "2026-12-21",
                         "cooldown_until": "2027-01-18", "retired": {}, "tries": {CORE: ["2026-12-21"]}}

    def test_statistics_come_from_the_reference_implementation(self):
        samples = series(25, **{CORE: 0.05})
        _days, cand, base = ch.common_errors(samples, CORE, "")
        (test,) = batch(samples)["tests"]
        assert test["stats"] == scoring.metrics(cand, base)
        assert test["gates"] == scoring.promotion_gates(scoring.metrics(cand, base))
        assert test["p_value"] == scoring.paired_p_value(cand, base)

    def test_equal_skill_is_evaluated_but_not_promoted_and_the_attempt_is_counted(self):
        result = batch(series(25, **{CORE: 0.4}))
        (test,) = result["tests"]
        assert not test["gates"]["passed"] and result["decisions"] == []
        after = result["funds_after"][CODE]
        assert after["champion"] == "" and after["tries"] == {CORE: ["2026-12-21"]} and after["cooldown_until"] == ""

    @pytest.mark.parametrize("count, end, reason", [
        (19, AS_OF, "not_enough_samples"),
        (25, AS_OF - timedelta(days=10), "stale"),
    ])
    def test_pairs_that_cannot_be_evaluated_are_not_attempts(self, count, end, reason):
        result = batch(series(count, end=end, **{CORE: 0.05}))
        assert result["tests"] == [] and result["funds_after"] == {} and result["decisions"] == []
        assert [(s["challenger"], s["reason"]) for s in result["skipped"]] == [(CORE, reason)]

    def test_cooldown_blocks_every_test_of_the_fund(self):
        result = batch(series(25, **{CORE: 0.05}), {CODE: fund(cooldown_until="2026-12-21")})
        assert result["tests"] == [] and result["skipped"] == [{"code": CODE, "challenger": "*", "reason": "cooldown"}]
        assert batch(series(25, **{CORE: 0.05}), {CODE: fund(cooldown_until="2026-12-18")})["decisions"]

    def test_retry_budget_and_new_sample_requirement(self):
        samples = series(25, **{CORE: 0.4})
        used = fund(tries={CORE: ["2026-11-02", "2026-11-23", "2026-12-07"]})
        assert batch(samples, {CODE: used})["skipped"][0]["reason"] == "retry_budget_used"
        old = fund(tries={CORE: ["2026-08-03", "2026-08-10", "2026-12-07"]})          # 前两次已滚出 60 个交易日
        (test,) = batch(samples, {CODE: old})["tests"]
        assert test["attempt"] == 2 and test["adjusted_p"] == pytest.approx(min(1.0, 2 * test["p_value"]))
        recent = fund(tries={CORE: ["2026-12-16"]})                                    # 之后只新增 3 个样本
        skipped = batch(samples, {CODE: recent})["skipped"][0]
        assert (skipped["reason"], skipped["new_samples"]) == ("too_few_new_samples", 3)

    def test_attempts_accumulate_in_the_state(self):
        before = fund(tries={CORE: ["2026-12-07"]})
        after = batch(series(25, **{CORE: 0.4}), {CODE: before})["funds_after"][CODE]
        assert after["tries"] == {CORE: ["2026-12-07", "2026-12-21"]}
        assert before["tries"] == {CORE: ["2026-12-07"]}, "不改传入的状态"

    def test_two_passing_candidates_one_winner(self):
        result = batch(series(25, **{TRACK: 0.10, CORE: 0.05, EXT: 0.05}))
        assert len(result["tests"]) == 3 and all(t["gates"]["passed"] for t in result["tests"])
        (decision,) = result["decisions"]
        assert decision["to"] == CORE, "误差下降一样多、自身误差也一样时按候选全集里的先后"
        assert set(result["funds_after"][CODE]["tries"]) == {TRACK, CORE, EXT}

    def test_batch_control_can_veto_a_candidate_that_passes_the_gates(self, monkeypatch):
        monkeypatch.setattr(scoring, "benjamini_hochberg", lambda values: [False] * len(values))
        result = batch(series(25, **{CORE: 0.05}))
        assert result["tests"][0]["gates"]["passed"] and not result["tests"][0]["batch_passed"]
        assert result["decisions"] == [] and result["funds_after"][CODE]["champion"] == ""

    def test_batch_control_sees_every_test_of_the_week(self, monkeypatch):
        seen = []
        real = scoring.benjamini_hochberg
        monkeypatch.setattr(scoring, "benjamini_hochberg", lambda values: seen.append(list(values)) or real(values))
        result = ch.evaluate_batch(
            as_of=AS_OF, is_trading_day=weekday_calendar, funds={},
            samples_by_lab={"cn": {"100001": series(25, **{CORE: 0.05, TRACK: 0.4}),
                                   "100002": series(25, **{CORE: 0.4})}})
        assert len(seen) == 1 and len(seen[0]) == 3 == len(result["tests"])
        assert seen[0] == [test["adjusted_p"] for test in result["tests"]]

    def test_only_the_classified_family_can_be_promoted(self):
        samples = series(25, **{TRACK: 0.05, CORE: 0.05})
        result = batch(samples, allowed_families={CODE: "combination"})
        assert [t["challenger"] for t in result["tests"]] == [CORE]
        assert [(s["challenger"], s["reason"]) for s in result["skipped"]] == [(TRACK, "family_not_allowed")]
        for allowed in ({CODE: ""}, {}, {"999999": "combination"}):
            result = batch(samples, allowed_families=allowed)
            assert result["tests"] == [] and {s["reason"] for s in result["skipped"]} == {"profile_pending"}
        assert len(batch(samples)["tests"]) == 2, "不给分类结果 = 不按分类限制(只给测试与离线试验用)"

    def test_switched_off_family_is_not_evaluated(self):
        result = batch(series(25, **{TRACK: 0.05, CORE: 0.05}), families={"tracking"})
        assert [t["challenger"] for t in result["tests"]] == [TRACK]
        assert [(s["challenger"], s["reason"]) for s in result["skipped"]] == [(CORE, "family_switched_off")]


class TestChampionIsACandidate:
    SINCE = "2026-11-20"

    def _after_switch(self, *, base_after, core_after, extra=None):
        """切换之前候选远好于现行算法;切换之后按参数给。"""
        before = [s for s in series(60, baseline=0.6, **{CORE: 0.05}) if s.day <= self.SINCE]
        after = [ch.Sample(s.day, {CORE: s.errors[CORE] / 0.05 * core_after, **(extra or {})},
                           s.baseline / 0.6 * base_after)
                 for s in series(60, baseline=0.6, **{CORE: 0.05}) if s.day > self.SINCE]
        return before + after

    def test_rollback_uses_only_samples_after_the_switch(self):
        samples = self._after_switch(base_after=0.05, core_after=0.5)
        state = fund(champion=CORE, since=self.SINCE)
        result = batch(samples, {CODE: state})
        (test,) = result["tests"]
        assert (test["challenger"], test["champion"], test["kind"]) == ("", CORE, "rollback")
        assert test["window"][0] > self.SINCE
        (decision,) = result["decisions"]
        assert (decision["action"], decision["from"], decision["to"]) == ("rollback", CORE, "")
        after = result["funds_after"][CODE]
        assert after["champion"] == "" and after["previous"] == "" and after["since"] == "2026-12-21"
        assert after["retired"] == {CORE: ch.shift_trading_days(AS_OF, 40, weekday_calendar).isoformat()}
        assert after["cooldown_until"] == "2027-01-18" and after["tries"] == {"": ["2026-12-21"]}

    def test_rollback_does_not_wait_for_the_classification(self):
        samples = self._after_switch(base_after=0.05, core_after=0.5)
        result = batch(samples, {CODE: fund(champion=CORE, since=self.SINCE)}, allowed_families={})
        assert [d["action"] for d in result["decisions"]] == ["rollback"]

    def test_no_rollback_while_the_champion_still_holds_up(self):
        samples = self._after_switch(base_after=0.6, core_after=0.05)
        result = batch(samples, {CODE: fund(champion=CORE, since=self.SINCE)})
        assert result["decisions"] == [] and result["funds_after"][CODE]["champion"] == CORE

    def test_rollback_needs_twenty_samples_after_the_switch(self):
        samples = self._after_switch(base_after=0.05, core_after=0.5)
        late = fund(champion=CORE, since="2026-12-01")
        result = batch(samples, {CODE: late})
        assert result["tests"] == [] and result["skipped"][0]["reason"] == "not_enough_samples"

    def test_another_candidate_can_take_over_from_the_champion(self):
        samples = self._after_switch(base_after=0.6, core_after=0.5)
        samples = [ch.Sample(s.day, {**s.errors, EXT: (0.05 if s.errors[CORE] > 0 else -0.05)}, s.baseline)
                   for s in samples]
        result = batch(samples, {CODE: fund(champion=CORE, since=self.SINCE)})
        promoted = [d for d in result["decisions"] if d["action"] == "promote"]
        assert [(d["from"], d["to"]) for d in promoted] == [(CORE, EXT)]
        after = result["funds_after"][CODE]
        assert (after["champion"], after["previous"]) == (EXT, CORE)

    def test_a_rolled_back_candidate_is_barred(self):
        result = batch(series(25, **{CORE: 0.05}), {CODE: fund(retired={CORE: "2026-12-31"})})
        assert result["tests"] == [] and result["skipped"][0]["reason"] == "barred_after_rollback"
        assert batch(series(25, **{CORE: 0.05}), {CODE: fund(retired={CORE: "2026-12-18"})})["decisions"]


class TestBatchShape:
    def test_a_code_in_two_labs_is_reported_and_counted_once(self):
        result = ch.evaluate_batch(
            as_of=AS_OF, is_trading_day=weekday_calendar, funds={},
            samples_by_lab={"cn": {CODE: series(25, **{CORE: 0.05})},
                            "us": {CODE: series(25, **{"lab_ov_combo_core": 0.05})}})
        assert result["duplicate_codes"] == [{"code": CODE, "lab": "us"}]
        assert {test["lab"] for test in result["tests"]} == {"cn"}

    def test_state_from_another_lab_is_left_alone(self):
        result = batch(series(25, **{CORE: 0.05}), {CODE: {**ch.empty_fund("us")}})
        assert result["tests"] == [] and result["skipped"][0]["reason"] == "lab_changed"

    def test_overseas_lab_uses_its_own_candidate_order(self):
        samples = series(25, **{"lab_ov_combo_core": 0.05, "lab_ov_combo_ext": 0.05})
        result = batch(samples, lab="us")
        assert result["decisions"][0]["to"] == "lab_ov_combo_core"

    def test_replay_folds_batches_in_order(self):
        first = {"funds_after": {CODE: fund(champion=CORE, since="2026-12-21")}}
        second = {"funds_after": {CODE: fund(champion="", since="2027-02-01"), "100002": fund()}}
        funds = ch.replay([first, second])
        assert funds[CODE]["since"] == "2027-02-01" and set(funds) == {CODE, "100002"}
        assert ch.replay([]) == {}

    def test_protocol_numbers_are_read_from_the_frozen_file(self):
        protocol = contract.load_protocol()
        assert protocol["cadence"]["cooldown_trading_days_after_switch"] == 20
        assert protocol["rollback"]["bar_trading_days_after_rollback"] == 40
        assert protocol["batch_control"]["retry"]["max_attempts_per_60_trading_days"] == 3


class TestBuildUpSamples:
    """Review R1-7:建仓期内的样本不计入晋升资格;还在建仓期内的基金不晋升,回退检验照做。"""

    def _batch(self, floors, count=25):
        return batch(series(count, lab_combo_core=0.05), sample_floors=floors)

    def test_samples_before_the_floor_do_not_count(self):
        days = weekdays_before(AS_OF, 25)
        assert len(self._batch(None)["tests"]) == 1 and len(self._batch({})["tests"]) == 1
        assert len(self._batch({CODE: days[0]})["tests"]) == 1, "建仓期早就过了:不受影响"
        late = self._batch({CODE: days[10]})                 # 只剩 15 个建仓期之后的样本
        assert late["tests"] == []
        assert [(item["reason"], item["n"]) for item in late["skipped"]] == [("not_enough_samples", 15)]
        just = self._batch({CODE: days[5]})                  # 正好 20 个
        assert len(just["tests"]) == 1 and just["tests"][0]["window"][0] == days[5]

    def test_a_fund_still_building_up_is_not_promoted(self):
        tomorrow = (AS_OF + timedelta(days=1)).isoformat()
        result = self._batch({CODE: tomorrow})
        assert result["tests"] == [] and result["decisions"] == []
        assert [(item["reason"], item["until"]) for item in result["skipped"]] == [("build_up", tomorrow)]
        today = self._batch({CODE: AS_OF.isoformat()})
        assert all(item["reason"] != "build_up" for item in today["skipped"]), "到了建仓期结束后的第一天就不再挡"

    def test_rollback_is_still_tested_while_building_up(self):
        switched = weekdays_before(AS_OF, 22)[0]
        state = fund(champion="lab_combo_core", since=switched)
        result = batch(series(25, baseline=0.05, lab_combo_core=0.4), {CODE: state},
                       sample_floors={CODE: (AS_OF + timedelta(days=30)).isoformat()})
        kinds = {item["kind"] for item in result["tests"]} | {item.get("kind") for item in result["skipped"]}
        assert "rollback" in kinds
        assert all(item["reason"] != "build_up" for item in result["skipped"] if item.get("kind") == "rollback")

    def test_malformed_floors_are_ignored(self):
        for floor in ("20261101", "", None, 5, "2026-13-40"):
            assert len(self._batch({CODE: floor})["tests"]) == 1


OV_EXT, OV_CORE = "lab_ov_combo_ext", "lab_ov_combo_core"
OV_UNIT, OV_BETA = "lab_ov_track_unit", "lab_ov_track_beta"
OV_DAY = date(2027, 1, 25)
OV_CODE = "990901"


def _overseas_batch(samples, *, state=None, lab="us", allowed="tracking", **kwargs):
    return ch.evaluate_batch(
        as_of=OV_DAY, samples_by_lab={lab: {OV_CODE: samples}}, funds={OV_CODE: state} if state else {},
        is_trading_day=weekday_calendar, overseas_tracking={OV_CODE},
        allowed_families={OV_CODE: allowed} if allowed is not None else None, **kwargs)


@pytest.mark.parametrize("lab", ["hk", "us"])
def test_overseas_tracking_adds_only_the_registered_extension(lab):
    rows = series(30, end=OV_DAY, **{OV_UNIT: .3, OV_BETA: .2, OV_CORE: .01, OV_EXT: .1})
    result = _overseas_batch(rows, lab=lab)
    assert [t["challenger"] for t in result["tests"]] == [OV_UNIT, OV_BETA, OV_EXT]
    assert [(s["challenger"], s["reason"]) for s in result["skipped"]] == [(OV_CORE, "family_not_allowed")]
    assert result["decisions"][0]["to"] == OV_EXT
    off = _overseas_batch(rows, lab=lab, families={"tracking"})
    assert [t["challenger"] for t in off["tests"]] == [OV_UNIT, OV_BETA]
    assert (off["skipped"][-1]["challenger"], off["skipped"][-1]["reason"]) == (OV_EXT, "family_switched_off")
    assert not _overseas_batch(rows, lab=lab, allowed="")["tests"]
    domestic = _overseas_batch(series(30, end=OV_DAY, **{EXT: .1}), lab="cn")
    assert not domestic["tests"] and domestic["skipped"][0]["reason"] == "family_not_allowed"


def test_extension_counts_common_nav_days_before_scoring_only_the_latest_twenty():
    rows = series(23, end=OV_DAY, **{OV_EXT: .1})
    assert rows[0].day == "2026-12-23"
    early = ch.Sample("2026-12-22", {OV_EXT: .1}, .4)
    thin = _overseas_batch([early, *rows[:19]])
    assert not thin["funds_after"] and thin["skipped"][0]["n"] == 19
    assert thin["skipped"][0]["reason"] == "not_enough_samples"
    (test,) = _overseas_batch([early, *rows[:20]])["tests"]
    assert test["window"] == ["2026-12-23", rows[19].day]
    rows[0].errors[OV_EXT] = 8
    (test,) = _overseas_batch(rows[:21])["tests"]
    assert test["window"] == [rows[1].day, rows[20].day] and test["stats"]["candidate_mae"] == pytest.approx(.1)
    later = _overseas_batch(rows[:21], sample_floors={OV_CODE: rows[2].day})
    assert later["skipped"][0]["n"] == 19 and not later["tests"]
    for allowed in ("combination", None):
        (test,) = _overseas_batch([early, *rows[:19]], allowed=allowed)["tests"]
        assert test["window"][0] == early.day and "tracking_extension_from" not in test


def test_extension_uses_frozen_champion_and_preserves_retry_cooldown_and_rollback():
    rows = series(20, end=OV_DAY, baseline=.01, **{OV_EXT: .1, OV_UNIT: .4})
    state = dict(ch.empty_fund("us"), champion=OV_UNIT, since="2026-11-01")
    rows[0].errors.pop(OV_UNIT)
    thin = _overseas_batch(rows, state=state)
    assert not thin["tests"] and all(s["n"] == 19 for s in thin["skipped"])
    rows[0].errors[OV_UNIT] = .4
    state["tries"] = {OV_EXT: [rows[-4].day]}
    retry = _overseas_batch(rows, state=state)
    assert retry["skipped"][0]["new_samples"] == 4 and OV_EXT not in [
        t["challenger"] for t in retry["tests"]]
    state["tries"] = {OV_EXT: [rows[-5].day]}
    result = _overseas_batch(rows, state=state)
    (test,) = [t for t in result["tests"] if t["challenger"] == OV_EXT]
    assert test["champion"] == OV_UNIT and test["stats"]["baseline_mae"] == pytest.approx(.4)
    assert test["attempt"] == 2 and test["adjusted_p"] == scoring.adjusted_p_value(test["p_value"], 2)
    assert _overseas_batch(rows, state=result["funds_after"][OV_CODE])["skipped"][0]["reason"] == "cooldown"
    state["tries"] = {OV_EXT: [rows[i].day for i in (0, 5, 10)]}
    assert _overseas_batch(rows, state=state)["skipped"][0]["reason"] == "retry_budget_used"
    state.update(previous=OV_EXT, tries={})
    prior = series(30, end=OV_DAY, **{OV_EXT: .1, OV_UNIT: .4})
    (rollback,) = _overseas_batch(prior[:11] + prior[-9:], state=state, families=set())["tests"]
    assert rollback["kind"] == ch.ACTION_ROLLBACK and rollback["window"][0] < "2026-12-23"
    assert "tracking_extension_from" not in rollback
    state.update(champion=OV_EXT, previous=OV_UNIT)
    assert all(t["challenger"] != OV_EXT for t in _overseas_batch(rows, state=state)["tests"])


def test_same_batch_new_test_can_change_another_funds_bh_result():
    other = "990902"
    domestic = [ch.Sample(day, {TRACK: 1.1 if i == 0 else .3}, .4)
                for i, day in enumerate(weekdays_before(OV_DAY, 20))]
    inputs = dict(as_of=OV_DAY, funds={}, is_trading_day=weekday_calendar,
                  allowed_families={other: "tracking", OV_CODE: "tracking"},
                  samples_by_lab={"cn": {other: domestic}, "hk": {OV_CODE: series(20, end=OV_DAY, **{OV_EXT: .6})}})
    old = ch.evaluate_batch(**inputs)
    new = ch.evaluate_batch(**inputs, overseas_tracking={OV_CODE})
    (before,) = old["tests"]
    after, added = new["tests"]
    assert before["gates"]["passed"] and .05 < before["adjusted_p"] < .1 and before["batch_passed"]
    assert after == {**before, "batch_passed": False}
    assert added["challenger"] == OV_EXT and not added["batch_passed"]
    assert old["decisions"][0]["code"] == other and not new["decisions"]
    assert old["funds_after"][other]["tries"] == new["funds_after"][other]["tries"]
    assert new["funds_after"][OV_CODE]["tries"] == {OV_EXT: [OV_DAY.isoformat()]}
