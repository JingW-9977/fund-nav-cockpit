"""离线验证(v1.15.2):整套重放不偷看未来、代理对照、封存验证只认冻结之后、两个误报率试验照跑整套晋升流程。"""
import importlib.util
import json
from datetime import date, timedelta
from pathlib import Path

import pytest

from core.valuation import champion, offline
from tests.test_candidate_lab_script import _args, cl, lab  # noqa: F401  (复用记账台脚本的测试现场)

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("valuation_offline_script", ROOT / "scripts" / "valuation_offline.py")
vo = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(vo)

TRACK, CORE = "lab_track_beta", "lab_combo_core"


def weekday_calendar(day):
    return day.weekday() < 5


def _days(count, end=date(2026, 12, 19)):
    out, cursor = [], end
    while len(out) < count:
        if cursor.weekday() < 5:
            out.append(cursor.isoformat())
        cursor -= timedelta(days=1)
    return out[::-1]


def _profile(code, anchor="sh000300", bucket=""):
    return {"code": code, "name": "测试基金", "algo_id": "INDEX", "anchor": anchor, "anchor_source": "manual",
            "session_family": "cn", "session_family_source": "x", "bucket": bucket, "currency": "CNY"}


class TestWalkForward:
    DAYS = _days(40)

    def _histories(self):
        nav = {"100001": {day: 0.9 * (1.0 + index % 3) for index, day in enumerate(self.DAYS)}}
        factors = {"sh000300": {day: 1.0 + index % 3 for index, day in enumerate(self.DAYS)}}
        return nav, factors

    def _train(self, calls):
        def train(profiles, nav_history, factor_history, previous):
            calls.append({"nav_max": max(max(rows) for rows in nav_history.values() if rows),
                          "factor_max": max(max(rows) for rows in factor_history.values() if rows),
                          "previous": previous})
            return {"train_cutoff": "", "rejected": {}, "inputs": {}, "funds": {"100001": {
                TRACK: {"formula_version": "lab_track_beta_w120_l10_v1", "beta": 0.9, "anchor": "sh000300"}}}}
        return train

    def test_training_never_sees_the_target_day_or_later(self):
        nav, factors = self._histories()
        calls, targets = [], self.DAYS[-6:]
        result = offline.walk_forward({"100001": _profile("100001")}, nav, factors, days=targets,
                                      train=self._train(calls))
        assert len(calls) == 6 == result["retrained"]
        for call, target in zip(calls, targets):
            assert call["nav_max"] < target and call["factor_max"] < target
        assert calls[0]["previous"] is None and calls[1]["previous"] is not None, "上一次学出的参数传给下一次"

    def test_predictions_use_the_lab_functions_and_the_anchor_is_the_baseline(self):
        nav, factors = self._histories()
        result = offline.walk_forward({"100001": _profile("100001")}, nav, factors, days=self.DAYS[-3:],
                                      train=self._train([]))
        rows = result["panel"]["100001"]
        assert [row["day"] for row in rows] == self.DAYS[-3:]
        for row in rows:
            anchor_rate = factors["sh000300"][row["day"]]
            assert row["baseline"] == anchor_rate and row["official"] == nav["100001"][row["day"]]
            assert row["preds"] == {"lab_track_unit": anchor_rate, TRACK: round(0.9 * anchor_rate, 4)}

    def test_retrain_every_reuses_the_last_parameters(self):
        nav, factors = self._histories()
        calls = []
        result = offline.walk_forward({"100001": _profile("100001")}, nav, factors, days=self.DAYS[-10:],
                                      retrain_every=5, train=self._train(calls))
        assert result["retrained"] == 2 and len(result["panel"]["100001"]) == 10

    def test_days_without_an_official_value_or_a_quote_are_skipped(self):
        nav, factors = self._histories()
        nav["100001"].pop(self.DAYS[-2])
        factors["sh000300"][self.DAYS[-1]] = None
        result = offline.walk_forward({"100001": _profile("100001")}, nav, factors, days=self.DAYS[-4:],
                                      train=self._train([]))
        assert [row["day"] for row in result["panel"]["100001"]] == self.DAYS[-4:-2]

    def test_bond_fund_without_an_anchor_uses_the_twenty_day_mean_as_baseline(self):
        nav = {"100002": {day: 0.01 * (index + 1) for index, day in enumerate(self.DAYS)}}
        factors = {"sh511010": {day: 0.1 for day in self.DAYS}}

        def train(profiles, nav_history, factor_history, previous):
            return {"train_cutoff": "", "rejected": {}, "inputs": {}, "funds": {"100002": {
                "lab_fi_median": {"formula_version": "lab_fi_median_w120_r005_v1", "intercept": 0.01,
                                  "weights": {"sh511010": 0.5}}}}}

        prof = _profile("100002", anchor="", bucket="bond_fof")
        result = offline.walk_forward({"100002": prof}, nav, factors, days=self.DAYS[-1:], train=train)
        (row,) = result["panel"]["100002"]
        earlier = [nav["100002"][day] for day in self.DAYS[-21:-1]]
        assert row["baseline"] == pytest.approx(sum(earlier) / 20, abs=1e-4)
        assert row["preds"] == {"lab_fi_median": round(0.01 + 0.5 * 0.1, 4)}
        short = offline.walk_forward({"100002": prof}, nav, factors, days=self.DAYS[10:11], train=train)
        assert short["panel"] == {}, "之前不足 20 个净值日:没有代理对照,这一天不要"


def _panel(funds=30, days=60, *, cand=0.05, base=0.4, name=CORE):
    """候选误差幅度 ``cand``、对照误差幅度 ``base`` 的重放结果(官方涨跌幅取 0,预测值就是误差)。"""
    panel = {}
    for index in range(funds):
        rows = []
        for step, day in enumerate(_days(days)):
            sign = 1 if (step + index) % 2 else -1
            rows.append({"day": day, "official": 0.0, "baseline": sign * base, "preds": {name: sign * cand}})
        panel[f"{100000 + index}"] = rows
    return panel


class TestSummaries:
    def test_share_classes_of_one_portfolio_count_once_per_day(self):
        """方案 4.1:误差样本按「组合 + 日期」去重。"""
        panel = _panel(funds=3, days=10)
        plain = offline.summary(panel)[CORE]
        merged = offline.summary(panel, portfolio_of={"100000": "100000", "100001": "100000"})[CORE]
        assert plain["n"] == 30 and merged["n"] == 20
        assert offline.sealed_summary(panel, "cn", portfolio_of={"100001": "100000"})["candidates"][CORE]["n"] <= 20

    def test_summary_compares_on_the_same_rows(self):
        stats = offline.summary(_panel(funds=2, days=10))
        assert stats == {CORE: {"n": 20, "candidate_mae": 0.05, "baseline_mae": 0.4}}

    def test_sealed_validation_only_counts_days_after_the_freeze(self):
        before = offline.sealed_summary(_panel(funds=2, days=10), "cn")
        assert before["freeze_date"] == "2026-11-12" and before["sealed_days"] == 10
        early = {code: [{**row, "day": "2026-10-" + row["day"][-2:]} for row in rows]
                 for code, rows in _panel(funds=2, days=10).items()}
        sealed = offline.sealed_summary(early, "cn")
        assert sealed["sealed_days"] == 0 and sealed["candidates"] == {}, "冻结之前的日子是定公式时看过的"


EXT = "lab_combo_ext"


def _panel2(funds=6, days=60, *, core=0.05, ext=0.05, base=0.4):
    """每只基金两个候选、共用一个对照的重放结果(官方涨跌幅取 0,预测值就是误差)。"""
    panel = _panel(funds, days, cand=core, base=base, name=CORE)
    for index, rows in enumerate(panel.values()):
        for step, row in enumerate(rows):
            sign = 1 if (step + index) % 2 else -1
            row["preds"][EXT] = sign * ext
    return panel


class TestTrials:
    """两个误报率试验把冠军管理的正式流程原样联合跑(Review R1-8、9、10)。"""

    def test_joint_samples_put_every_candidate_of_a_fund_in_one_sample(self):
        panel = _panel2(funds=1, days=6, core=0.05, ext=0.1)
        (rows,) = offline.joint_samples(panel).values()
        assert [sorted(s.errors) for s in rows] == [[CORE, EXT]] * 6
        assert [abs(s.errors[CORE]) for s in rows] == [0.05] * 6 and [abs(s.errors[EXT]) for s in rows] == [0.1] * 6
        assert [abs(s.baseline) for s in rows] == [0.4] * 6
        assert all(isinstance(s, champion.Sample) for s in rows)

    def test_lag_counts_trading_days_on_the_calendar_not_available_rows(self):
        """Review R1-9:错后 1 个交易日 = 日历上的前一个交易日;那一天这只基金没有预测就缺样,不拿更早的顶替。"""
        panel = _panel(funds=2, days=8)
        days = [row["day"] for row in panel["100000"]]
        calendar = offline.trading_calendar_between(days[0], days[-1], weekday_calendar)
        assert calendar == days
        panel["100000"] = [row for row in panel["100000"] if row["day"] != days[3]]      # 这只基金缺第 4 天
        lagged = offline.joint_samples(panel, lag=1, calendar=calendar)
        assert [s.day for s in lagged["100001"]] == days[1:]
        got = {s.day: s.errors[CORE] for s in lagged["100000"]}
        assert sorted(got) == [day for day in days[1:] if day not in (days[3], days[4])], \
            "第 5 天的「前一个交易日」是缺的那一天:第 5 天缺样,不拿第 3 天的预测顶上"
        by_day = {row["day"]: row for row in panel["100000"]}
        assert got[days[2]] == by_day[days[1]]["preds"][CORE] - by_day[days[2]]["official"]
        with pytest.raises(ValueError):
            offline.joint_samples(panel, lag=1)

    def test_lag_longer_than_a_funds_history_drops_the_fund_instead_of_failing(self):
        panel = _panel(funds=2, days=6)
        calendar = [row["day"] for row in panel["100001"]]
        panel["100000"] = panel["100000"][:2]                 # 这只基金只有 2 天,错后 3 天取不到任何预测
        lagged = offline.joint_samples(panel, lag=3, calendar=calendar)
        assert "100000" not in lagged and [s.day for s in lagged["100001"]] == calendar[3:]

    def test_blocks_follow_the_trading_calendar_even_when_the_panel_misses_a_day(self):
        """Review R1-9:五个交易日一块按日历切;某一天没有样本,块也不会跨成六个交易日。"""
        days = _days(12)
        calendar = offline.trading_calendar_between(days[0], days[-1], weekday_calendar)
        blocks = offline.calendar_blocks(calendar)
        assert [len(block) for block in blocks] == [5, 5, 2] and blocks[0] == days[:5]
        assert offline.trading_calendar_between("2026-12-19", "2026-12-21", weekday_calendar) == ["2026-12-21"]

    def test_swap_days_exchange_the_two_sides_of_each_comparison(self):
        (rows,) = offline.joint_samples(_panel2(funds=1, days=6, core=0.05, ext=0.1)).values()
        heads = frozenset(s.day for s in rows[:2])
        _days_, cand, base = champion.common_errors(rows, CORE, "", swap_days=heads)
        assert [abs(v) for v in cand] == [0.4, 0.4, 0.05, 0.05, 0.05, 0.05]
        assert [abs(v) for v in base] == [0.05, 0.05, 0.4, 0.4, 0.4, 0.4]
        _days_, cand, base = champion.common_errors(rows, EXT, CORE, swap_days=heads)   # 候选之间比也一样对调
        assert [abs(v) for v in cand] == [0.05, 0.05, 0.1, 0.1, 0.1, 0.1]
        assert champion.common_errors(rows, CORE, "") == champion.common_errors(rows, CORE, "", swap_days=frozenset())

    def test_the_real_pipeline_runs_jointly_with_shared_state(self):
        """Review R1-8:两个候选都明显更好——联合跑时每只基金只换一次冠军(选更好的那个),不是每个候选各晋升一次。"""
        run = offline.promotion_run(offline.joint_samples(_panel2(funds=5, core=0.05, ext=0.1)), lab="cn",
                                    is_trading_day=weekday_calendar)
        assert run["batches"] >= 8 and run["promotions"] == 5 and run["rollbacks"] == 0
        assert run["tests"] >= 10 and run["tests"] == run["promotion_tests"] + run["rollback_tests"]
        alone = offline.promotion_run(offline.joint_samples(_panel(funds=5)), lab="cn", is_trading_day=weekday_calendar)
        assert alone["promotions"] == 5 and alone["tests"] < run["tests"], "单候选时就是原来的流程"

    def test_a_successful_rollback_is_counted(self):
        """候选先更准、后来变差:晋升之后被回退。两次都是「挑战者过关」。"""
        panel = _panel(funds=3, days=70)
        for rows in panel.values():
            for row in rows[25:]:
                row["preds"][CORE], row["baseline"] = row["baseline"], row["preds"][CORE]
        run = offline.promotion_run(offline.joint_samples(panel), lab="cn", is_trading_day=weekday_calendar)
        assert run["promotions"] == 3 and run["rollbacks"] == 3 and run["rollback_tests"] >= 3

    def test_share_counts_every_challenger_that_got_through(self, monkeypatch):
        """Review R1-10:分母含回退检验,分子就要含成功的回退。"""
        counts = {"tests": 2, "promotion_tests": 1, "rollback_tests": 1, "promotions": 1, "rollbacks": 1, "batches": 2}
        monkeypatch.setattr(offline, "promotion_run", lambda *args, **kwargs: dict(counts))
        result = offline.false_promotion_trial(_panel(funds=2), offline.TRIAL_EQUAL, lab="cn",
                                               is_trading_day=weekday_calendar, replications=2)
        assert result["share"] == 1.0 and result["promotion_share"] == 1.0 and result["passed"] is False
        assert (result["tests"], result["promotions"], result["rollbacks"]) == (4, 2, 2)
        assert result["share_max"] == 1.0 and result["replications_over_acceptance"] == 2
        assert result["per_replication"] == [counts, counts]

    def test_equal_skill_trial_runs_the_protocol_and_reports_the_share(self):
        result = offline.false_promotion_trial(_panel2(funds=6, core=0.4, ext=0.4, base=0.4), offline.TRIAL_EQUAL,
                                               lab="cn", is_trading_day=weekday_calendar, replications=3)
        assert result["kind"] == "equal_skill" and result["replications"] == 3 and result["acceptance"] == 0.05
        assert result["candidates"] == [CORE, EXT] and result["calendar_days"] == 60
        assert result["tests"] > 0 and result["promotions"] == 0 and result["share"] == 0.0 and result["passed"] is True

    def test_equal_skill_trial_is_reproducible(self):
        panel = _panel2(funds=4, core=0.1, ext=0.2)
        kwargs = {"lab": "cn", "is_trading_day": weekday_calendar, "replications": 2}
        assert offline.false_promotion_trial(panel, offline.TRIAL_EQUAL, **kwargs) == \
            offline.false_promotion_trial(panel, offline.TRIAL_EQUAL, **kwargs)

    def test_swapping_a_real_edge_in_blocks_lowers_but_shows_the_share(self):
        """候选确实更好时,对调半数日子后仍有一部分会过关——试验报告的是比例,不是「必须为 0」。"""
        result = offline.false_promotion_trial(_panel(funds=6, cand=0.05, base=0.4), offline.TRIAL_EQUAL, lab="cn",
                                               is_trading_day=weekday_calendar, replications=2)
        assert result["share"] is not None and 0.0 <= result["share"] <= 1.0
        assert result["passed"] is (result["share"] <= 0.05)

    def test_clearly_worse_trial_lags_one_to_five_days(self):
        result = offline.false_promotion_trial(_panel2(funds=4, core=0.4, ext=0.4, base=0.4), offline.TRIAL_WORSE,
                                               lab="cn", is_trading_day=weekday_calendar)
        assert result["replications"] == 5 and result["acceptance"] == 0.01 and result["promotions"] == 0
        with pytest.raises(ValueError):
            offline.false_promotion_trial({}, "other", lab="cn", is_trading_day=weekday_calendar)


class TestScript:
    def _backfilled(self, lab, capsys):  # noqa: F811
        assert cl.cmd_backfill(_args(lab.data_dir, execute=True), clock=lab.clock) == 0
        capsys.readouterr()

    def test_replay_trial_and_sealed_on_a_real_training_history(self, lab, capsys, tmp_path):  # noqa: F811
        self._backfilled(lab, capsys)
        out = tmp_path / "panel.json"
        before = sorted(str(p) for p in Path(lab.data_dir).rglob("*") if p.is_file())
        assert vo.main(["--data-dir", str(lab.data_dir), "replay", "--days", "12", "--retrain-every", "6",
                        "--out", str(out)]) == 0
        report = json.loads(capsys.readouterr().out)
        assert report["kind_of_evidence"] == "replay_not_forward" and report["rows"] > 0
        assert "lab_track_unit" in report["candidates"]
        assert sorted(str(p) for p in Path(lab.data_dir).rglob("*") if p.is_file()) == before, "不写数据目录"
        payload = json.loads(out.read_text(encoding="utf-8"))
        assert payload["schema"] == 1 and payload["retrained"] == 2
        assert vo.main(["sealed", "--panel", str(out)]) == 0
        sealed = json.loads(capsys.readouterr().out)
        assert sealed["freeze_date"] == "2026-11-12" and sealed["sealed_days"] >= 0
        detail = tmp_path / "trial.json"
        rc = vo.main(["trial", "--kind", "clearly_worse", "--panel", str(out), "--out", str(detail)])
        trial = json.loads(capsys.readouterr().out)
        assert rc == (0 if trial["passed"] else 1) and trial["replications"] == 5
        assert "per_replication" not in trial and trial["out"] == str(detail)
        saved = json.loads(detail.read_text(encoding="utf-8"))
        assert len(saved["per_replication"]) == 5 and saved["share"] == trial["share"]

    def test_missing_history_or_broken_panel_is_an_input_error(self, tmp_path, capsys):
        assert vo.main(["--data-dir", str(tmp_path), "replay"]) == 2
        broken = tmp_path / "panel.json"
        broken.write_text("{broken", encoding="utf-8")
        assert vo.main(["sealed", "--panel", str(broken)]) == 2
        broken.write_text(json.dumps({"schema": 1, "lab": "us", "panel": {}}), encoding="utf-8")
        assert vo.main(["sealed", "--panel", str(broken)]) == 2
        capsys.readouterr()

    def test_target_days_leave_room_for_the_first_training_window(self):
        nav = {"100001": {day: 0.1 for day in _days(80)}}
        days = vo.target_days(nav, 120)
        assert len(days) == 80 - vo.contract.TRAIN_MIN_ROWS and days[0] == _days(80)[vo.contract.TRAIN_MIN_ROWS]
        assert vo.target_days(nav, 5) == _days(80)[-5:]
