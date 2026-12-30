"""漂移检测、区间反馈与每周报告(v1.15.2):只出报告,不自动改任何东西。"""
import importlib.util
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from core.candidate_lab.store import LabStore
from core.valuation import champion_model, drift, profile, profile_store
from core.valuation.constants import _DISPLAY_POLICY_VERSION

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("valuation_weekly_script", ROOT / "scripts" / "valuation_weekly.py")
vw = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(vw)

MONDAY = datetime(2026, 12, 21, 1, 20, tzinfo=timezone.utc)          # 北京时间周一 09:20
CORE = "lab_combo_core"


def _days(count, end=date(2026, 12, 21)):
    out, cursor = [], end
    while len(out) < count:
        cursor -= timedelta(days=1)
        if cursor.weekday() < 5:
            out.append(cursor.isoformat())
    return out[::-1]


def _series(reference, recent, *, moves=(1.0, 1.0), count=50):
    """前面的样本误差幅度是 ``reference``,最近 10 个是 ``recent``;``moves`` 是两段各自的净值波动幅度。"""
    rows = []
    for index, day in enumerate(_days(count)):
        late = index >= count - drift.RECENT_N
        sign = 1 if index % 2 else -1
        rows.append((day, sign * (recent if late else reference), sign * (moves[1] if late else moves[0])))
    return rows


class TestDrift:
    def test_steady_errors_raise_nothing(self):
        assert drift.detect({"100001": _series(0.2, 0.2)}, {"100001": "g"}) == []
        assert drift.detect({"100001": _series(0.2, 0.39)}, {"100001": "g"}) == [], "没到两倍"
        assert drift.detect({"100001": _series(0.02, 0.08)}, {"100001": "g"}) == [], "倍数够了但绝对增加不到 0.1"

    def test_a_fund_that_changed_on_its_own_is_flagged(self):
        series = {"100001": _series(0.2, 0.6), **{f"20000{i}": _series(0.2, 0.2) for i in range(6)}}
        (alert,) = drift.detect(series, {code: "cn:combination" for code in series})
        assert (alert["code"], alert["verdict"], alert["peers"]) == ("100001", "fund_specific", 6)
        assert alert["ratio"] == pytest.approx(3.0) and alert["peer_median_ratio"] == pytest.approx(1.0)
        assert alert["window"] == [_days(50)[-10], _days(50)[-1]]

    def test_market_wide_moves_are_not_blamed_on_the_fund(self):
        series = {f"20000{i}": _series(0.2, 0.6) for i in range(7)}
        alerts = drift.detect(series, {code: "cn:combination" for code in series})
        assert len(alerts) == 7 and {a["verdict"] for a in alerts} == {"market_wide"}

    def test_peers_only_count_within_the_same_group(self):
        series = {"100001": _series(0.2, 0.6), **{f"20000{i}": _series(0.2, 0.6) for i in range(6)}}
        groups = {code: "us:combination" for code in series}
        groups["100001"] = "cn:tracking"
        alerts = {a["code"]: a for a in drift.detect(series, groups)}
        assert alerts["100001"]["verdict"] == "fund_specific" and alerts["100001"]["peers"] == 0

    def test_bigger_market_moves_explain_bigger_errors(self):
        (alert,) = drift.detect({"100001": _series(0.2, 0.6, moves=(1.0, 2.5))}, {"100001": "g"})
        assert alert["verdict"] == "high_volatility" and alert["volatility_ratio"] == pytest.approx(2.5)

    def test_peers_must_be_contemporaneous(self):
        """Review R1-14:同行的样本是去年的,不能拿来证明「大家同期都变大了」。"""
        old_days = _days(50, end=date(2025, 12, 19))
        stale_peer = [(day, row[1], row[2]) for day, row in zip(old_days, _series(0.2, 0.6))]
        series = {"100001": _series(0.2, 0.6), **{f"20000{i}": list(stale_peer) for i in range(6)}}
        alerts = {a["code"]: a for a in drift.detect(series, {code: "g" for code in series})}
        target = alerts["100001"]
        assert (target["verdict"], target["peers"], target["peer_evidence"]) == ("fund_specific", 0, "insufficient")
        assert target["peer_median_ratio"] is None
        # 同期样本太少的同行同样不算:最近窗口里只有 4 天
        thin = [row for row in _series(0.2, 0.6) if row[0] < _days(50)[-10]] + _series(0.2, 0.6)[-4:]
        series = {"100001": _series(0.2, 0.6), **{f"20000{i}": list(thin) for i in range(6)}}
        (alert,) = [a for a in drift.detect(series, {code: "g" for code in series}) if a["code"] == "100001"]
        assert alert["peers"] == 0 and alert["verdict"] == "fund_specific"

    def test_a_previously_exact_model_that_drifts_is_still_flagged(self):
        """Review R1-15:参照期误差为零时倍数算不出来,不能因此整只漏掉。"""
        (alert,) = drift.detect({"100001": _series(0.0, 0.6)}, {"100001": "g"})
        assert alert["ratio"] is None and alert["reference_zero"] is True
        assert (alert["recent_mae"], alert["reference_mae"], alert["verdict"]) == (0.6, 0.0, "fund_specific")
        assert drift.detect({"100001": _series(0.0, 0.05)}, {"100001": "g"}) == [], "绝对增加不到 0.1 仍不报"
        # 同行的参照期也是零:这个同行给不出倍数,不计入
        series = {"100001": _series(0.2, 0.6), **{f"20000{i}": _series(0.0, 0.6) for i in range(6)}}
        alerts = {a["code"]: a for a in drift.detect(series, {code: "g" for code in series})}
        assert alerts["100001"]["peers"] == 0 and len(alerts) == 7

    def test_too_few_samples_are_not_judged(self):
        assert drift.detect({"100001": _series(0.2, 0.9, count=29)}, {"100001": "g"}) == []
        assert drift.windows([0.1] * 29) is None and drift.windows([0.1] * 30) is not None


class TestIntervalStats:
    MODEL = {"candidate": CORE, "lab": "cn", "formula_version": "lab_combo_core_w120_l30_v1",
             "generation": 1, "segment": 1}
    _day = 0

    def _row(self, official, low, high, **extra):
        TestIntervalStats._day += 1
        return {"date": f"2026-12-{TestIntervalStats._day % 28 + 1:02d}", "official": official, "diff_display": 0.1,
                "display_band_low": low, "display_band_high": high,
                "display_policy_version": _DISPLAY_POLICY_VERSION, **extra}

    def _taken(self, official, low, high, **extra):
        return self._row(official, low, high, display_model=dict(self.MODEL), display_source="记账台·组合",
                         display_taken_over=True,
                         display_policy_version=champion_model.display_identity(_DISPLAY_POLICY_VERSION, self.MODEL),
                         **extra)

    def test_coverage_width_and_missing_rate_per_class(self):
        histories = {"A": [
            self._row(0.5, 0.2, 0.8), self._row(1.0, 0.2, 0.8), self._row(0.5, None, None),
            {"official": 0.5, "diff": 0.1},                                   # 没有展示误差:不计
            self._row(0.5, 0.9, 0.1),                                         # 上下界颠倒:当作没有区间
            self._taken(0.3, 0.0, 0.4), "junk",
        ], "B": None}
        stats = drift.interval_stats(histories, vw._row_class)
        assert stats["current"] == {"rows": 4, "with_band": 2, "missing_rate": 0.5, "covered": 1, "coverage": 0.5,
                                    "mean_width": 0.6}
        assert stats["combination"]["coverage"] == 1.0 and stats["combination"]["rows"] == 1

    def test_classes_without_any_band_report_no_coverage(self):
        stats = drift.interval_stats({"A": [self._row(0.5, None, None)]}, lambda row: "x")
        assert stats == {"x": {"rows": 1, "with_band": 0, "missing_rate": 1.0, "covered": 0, "coverage": None,
                               "mean_width": None}}


def _seed(data_dir, *, late_error=0.05):
    """一只基金:账户里有它、估值缓存里有它、记账台里有 50 个工作日的合格配对、正式分类是组合型。"""
    user = data_dir / "users" / "u1"
    user.mkdir(parents=True)
    (user / "funds.json").write_text(json.dumps({"funds": [
        {"code": "100001", "name": "测试混合A", "shares": "1", "cost": "1"}]}), encoding="utf-8")
    (data_dir / "quant_engine_cache.json").write_text(json.dumps({"100001": {
        "strategy": {"algo_id": "INDEX", "anchor": "sh000300", "anchor_source": "default"},
        "error_history": [{"date": "2026-12-18", "official": 0.5, "diff": 0.1, "diff_display": 0.1,
                           "display_band_low": 0.2, "display_band_high": 0.8,
                           "display_policy_version": _DISPLAY_POLICY_VERSION}],
    }}), encoding="utf-8")
    ledger = LabStore(data_dir).ledger()
    days = _days(50)
    for index, day in enumerate(days):
        sign = 1 if index % 2 else -1
        late = index >= len(days) - drift.RECENT_N
        stamp = datetime.fromisoformat(day).replace(hour=16, tzinfo=timezone.utc)
        ledger.append([("fund_pair", {
            "schema": 1, "code": "100001", "date": day, "status": "eligible", "reasons": [], "official": sign * 1.0,
            "baseline": {"diff_display": sign * (0.9 if late else 0.3)},
            "errors": {CORE: sign * late_error}, "excluded": {},
        })], now=stamp)
    row = {"name": "测试混合A", "facts": {}, "fetched_at": "t", "allocation_fetched_at": "t", "classified_on": "2026-12-20",
           "result": {"decision": "combination", "step": 9, "reasons": [], "dims": {}, "rules": profile.RULES_VERSION}}
    profile_store.write_payload({"schema": 1, "updated_at": "t", "rules": profile.RULES_VERSION,
                                 "funds": {"100001": row}}, data_dir / "valuation_profile.json")


def _args(data_dir, **overrides):
    return type("Args", (), {"data_dir": Path(data_dir), "execute": False, "force": False, **overrides})()


class TestWeeklyScript:
    def test_only_runs_on_the_first_trading_day_unless_forced(self, tmp_path, capsys):
        _seed(tmp_path)
        tuesday = MONDAY + timedelta(days=1)
        assert vw.cmd_run(_args(tmp_path, execute=True), clock=lambda: tuesday) == 0
        assert json.loads(capsys.readouterr().out)["result"] == "not_report_day"
        assert not (tmp_path / "valuation_reports").exists()
        assert vw.cmd_run(_args(tmp_path, force=True), clock=lambda: tuesday) == 0
        assert json.loads(capsys.readouterr().out)["result"] == "dry_run"
        assert not (tmp_path / "valuation_reports").exists(), "试运行不写文件"

    def test_report_sections(self, tmp_path, capsys):
        _seed(tmp_path)
        assert vw.cmd_run(_args(tmp_path, execute=True), clock=lambda: MONDAY) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["result"] == "written" and out["file"] == "valuation_reports/weekly-2026-12-21.json"
        path = tmp_path / out["file"]
        assert oct(path.stat().st_mode & 0o777) == "0o600"
        report = json.loads(path.read_text(encoding="utf-8"))
        assert report["schema"] == 1 and report["funds"] == 1 and report["labs"]["cn"]["samples"] == 50
        assert report["profile"]["decisions"] == {"combination": 1} and report["profile"]["unprofiled"] == 0
        assert report["champion"]["live"]["batches"] == 0 and report["champion"]["live"]["last_batch"] is None
        # 现行算法(冠军)最近 10 个样本的误差是之前的 3 倍,波动没变,没有同类可比 → 这只基金自己变了
        (alert,) = report["drift"]
        assert (alert["code"], alert["verdict"]) == ("100001", "fund_specific")
        assert alert["group"] == "cn:combination:current"
        assert report["interval"]["current"]["coverage"] == 1.0
        assert report["suggestions"] == [{"code": "100001", "kind": "weak_anchor_for_combination",
                                          "anchor_source": "default", "anchor": "sh000300"}]
        assert report["second_source"] == {lab: {"status": "not_enabled"} for lab in ("cn", "hk", "us")}
        assert report["display_switch"] == {"status": "ok", "active": {}}
        assert report["snapshots"] == {"cn": {"note": "missing"}}

    def test_type_changes_are_reported_against_the_previous_report(self, tmp_path, capsys):
        _seed(tmp_path)
        vw.cmd_run(_args(tmp_path, execute=True), clock=lambda: MONDAY)
        payload = profile_store.read_payload(tmp_path / "valuation_profile.json")
        payload["funds"]["100001"]["result"]["decision"] = "pending"
        payload["funds"]["100001"]["result"]["reasons"] = ["allocation_unclear"]
        profile_store.write_payload(payload, tmp_path / "valuation_profile.json")
        vw.cmd_run(_args(tmp_path, execute=True), clock=lambda: MONDAY + timedelta(days=7))
        capsys.readouterr()
        report = json.loads((tmp_path / "valuation_reports" / "weekly-2026-12-28.json").read_text(encoding="utf-8"))
        assert report["profile"]["changed"] == [{"code": "100001", "from": "combination", "to": "pending"}]
        assert report["profile"]["pending_reasons"] == {"allocation_unclear": 1}
        assert vw.cmd_show(_args(tmp_path)) == 0
        assert json.loads(capsys.readouterr().out)["type_changes"] == 1

    def test_champion_that_no_longer_matches_the_profile_is_suggested_for_review(self, tmp_path, capsys):
        _seed(tmp_path)
        state = {"100001": {"lab": "cn", "champion": "lab_track_beta", "previous": "", "since": "2026-12-01",
                            "cooldown_until": "", "retired": {}, "tries": {}}}
        def suggest(decisions):
            return vw._suggestions(tmp_path, state, decisions, {}, {}, {}, {}, {})

        kinds = [item["kind"] for item in suggest({"100001": "combination"})]
        assert kinds == ["champion_family_differs_from_profile"]
        assert suggest({"100001": "tracking"}) == []
        assert suggest({})[0]["profile"] == "unclassified"

    def test_switch_advice_skips_unverifiable_mutuals_but_reports_actual_switches(self, tmp_path):
        user = tmp_path / "users" / "u1"
        user.mkdir(parents=True)
        codes = ("100001", "968996", "968998")
        (user / "funds.json").write_text(json.dumps({"funds": [
            {"code": code, "name": "示例", "shares": "1", "cost": "1"} for code in codes]}))
        switches = vw.display_switch.empty_payload()
        for code in codes:
            choice = {"mode": "pin", "lab": "cn", "candidate": "lab_constant"} if code == "968998" else {"mode": "none"}
            switches = vw.display_switch.with_change(switches, code, since="2026-12-01", updated_at="t", **choice)
        vw.display_switch.write_payload(switches, tmp_path / "valuation_display_switch.json")
        report = vw.build_report(tmp_path, MONDAY)
        assert report["display_switch"]["active"] == switches["codes"]
        assert report["input_notes"] and [row["code"] for row in report["suggestions"]] == ["100001"]
        # 缓存恢复后，登记有效的份额才重新参与建议。实际开关始终如实列出。
        cache = {"968996": {
            "strategy": {"anchor": "usNDX", "algo_id": "INDEX", "anchor_source": "manual", "fx_hedged": True},
            "actual": {"date": "2026-12-18", "official_source": "hk_mutual", "nav": "1.01", "rate": 1}}}
        (tmp_path / "quant_engine_cache.json").write_text(json.dumps(cache))
        recovered = vw.build_report(tmp_path, MONDAY)
        assert recovered["display_switch"]["active"] == switches["codes"]
        assert [row["code"] for row in recovered["suggestions"]] == ["100001", "968996"]

    def test_unreadable_inputs_are_reported_not_hidden(self, tmp_path, capsys):
        _seed(tmp_path)
        (tmp_path / "valuation_profile.json").write_text("{broken", encoding="utf-8")
        (tmp_path / "valuation_display_switch.json").write_text("{broken", encoding="utf-8")
        vw.cmd_run(_args(tmp_path, execute=True), clock=lambda: MONDAY)
        capsys.readouterr()
        report = json.loads((tmp_path / "valuation_reports" / "weekly-2026-12-21.json").read_text(encoding="utf-8"))
        assert report["profile"]["status"] == "unreadable" and report["display_switch"]["status"] == "unreadable"

    def test_old_reports_are_pruned(self, tmp_path, capsys):
        _seed(tmp_path)
        folder = tmp_path / "valuation_reports"
        folder.mkdir()
        for index in range(30):
            (folder / f"weekly-2025-{index // 4 + 1:02d}-{index % 4 + 1:02d}.json").write_text("{}", encoding="utf-8")
        vw.cmd_run(_args(tmp_path, execute=True), clock=lambda: MONDAY)
        capsys.readouterr()
        names = sorted(path.name for path in folder.glob("weekly-*.json"))
        assert len(names) == vw.KEEP_REPORTS and names[-1] == "weekly-2026-12-21.json"

    def test_cron_template_schedules_the_report_and_the_profile_refresh(self):
        cron = (ROOT / "scripts" / "valuation-champion.cron").read_text(encoding="utf-8")
        lines = [line for line in cron.splitlines() if line and not line.startswith("#") and "cron_run.sh" in line]
        assert sum(line.endswith("scripts/valuation_weekly.py run --execute") for line in lines) == 1
        refresh = [line for line in lines if "scripts/valuation_profile.py" in line]
        assert len(refresh) == 1 and refresh[0].endswith("scripts/valuation_profile.py refresh --execute")
        assert "CRON_TZ=Asia/Shanghai" in cron.splitlines()
        assert refresh[0].split()[:6] == ["45", "6", "*", "*", "*", "root"]
        assert sum(line.endswith("scripts/valuation_champion.py run --execute") for line in lines) == 3


class TestAdvice:
    """每周报告里的建议(方案 8.5:结构级的调整只出建议)。判据都在 core/valuation/advice.py。"""

    def test_anchor_review_only_compares_like_with_like(self):
        from core.valuation import advice
        decisions = {"A": "tracking", "B": "tracking", "C": "combination", "D": "fixed_income", "E": "tracking"}
        cache = {
            "A": {"strategy": {"anchor": "sh510300", "anchor_source": "resolved"}},
            "B": {"strategy": {"anchor": "sh000905", "anchor_source": "resolved"}},
            "C": {"strategy": {"anchor": "sh000300", "anchor_source": "keyword"}},
            "D": {"strategy": {"anchor": "sh000300", "anchor_source": "default"}},
            "E": {"strategy": {"anchor": "sh510300", "anchor_source": "resolved"}},
        }
        facts = {
            "A": {"holdings": {"etf_code": "510310"}, "index_code": "000300"},      # 挂的 ETF 不是正式披露的目标 ETF
            "B": {"index_code": "000300", "index_name": "沪深300指数"},              # 挂的指数不是正式的跟踪标的
            "E": {"holdings": {"etf_code": "510300"}, "index_code": "000300"},      # ETF 对得上;指数对 ETF 不比
        }
        found = advice.anchor_review(decisions, facts, cache, ("tracking", "combination"))
        assert [(item["code"], item["kind"]) for item in found] == [
            ("A", "anchor_differs_from_target_etf"), ("B", "anchor_differs_from_tracked_index"),
            ("C", "weak_anchor_for_combination")]
        assert found[1]["tracked_index"] == "000300"
        # 跟踪标的不是沪深北能直接取行情的指数(如中证 93 开头、H 开头):挂别的指数代替是正常做法,不提
        proxy = advice.anchor_review({"B": "tracking"}, {"B": {"index_code": "931151"}}, cache, ("tracking",))
        assert proxy == []

    def test_switch_review_lists_types_that_need_a_manual_switch(self):
        from core.valuation import advice
        kwargs = {"none_decision": "none", "constant_decision": "constant", "none_mode": "none", "pin_mode": "pin",
                  "constant_candidate": "lab_constant"}
        decisions = {"A": "none", "B": "none", "C": "constant", "D": "constant", "E": "tracking", "F": "tracking"}
        switches = {"B": {"mode": "none"}, "D": {"mode": "pin", "candidate": "lab_constant"},
                    "E": {"mode": "none"}, "F": {"mode": "pin", "candidate": "lab_constant"},
                    "G": {"mode": "none"}}
        found = advice.switch_review(decisions, switches, **kwargs)
        assert [(item["code"], item["kind"]) for item in found] == [
            ("A", "profile_none_without_switch"), ("C", "profile_constant_without_switch"),
            ("E", "switch_none_but_profile_differs"), ("F", "switch_constant_but_profile_differs"),
            ("G", "switch_none_but_profile_differs")]
        assert found[-1]["profile"] == "unclassified"

    def test_share_classes_that_disagree_are_listed(self):
        from core.valuation import advice
        groups = {"k1": ["A", "B"], "k2": ["C", "D"], "k3": ["E", "F"]}
        decisions = {"A": "tracking", "B": "tracking", "C": "tracking", "D": "pending", "E": "combination",
                     "F": "combination"}
        state = {"E": {"champion": "lab_combo_core"}, "F": {"champion": ""}, "A": {"champion": "lab_track_beta"},
                 "B": {"champion": "lab_track_beta"}}
        found = advice.share_class_review(groups, decisions, state)
        assert [(item["kind"], item["share_key"]) for item in found] == [
            ("share_classes_classified_differently", "k2"), ("share_classes_have_different_champions", "k3")]

    def test_nav_day_shift_needs_a_clear_and_sizable_gain(self):
        from core.valuation import advice
        days = _days(30)
        nav = {day: (1.0 if index % 2 else -1.0) for index, day in enumerate(days)}
        # 预测其实对的是「后一个净值日」:挪一天之后误差几乎为零
        off_by_one = [(day, nav[days[index + 1]] - nav[day], nav[day]) for index, day in enumerate(days[:-1])]
        found = advice.nav_day_shift(off_by_one, nav)
        assert found == {"shift": 1, "n": 29, "mae": 2.0, "shifted_mae": 0.0}
        aligned = [(day, 0.05, nav[day]) for day in days]
        assert advice.nav_day_shift(aligned, nav) is None, "本来就对得上:不提"
        assert advice.nav_day_shift(off_by_one[:10], nav) is None, "样本太少:不提"
        small = [(day, 0.1, nav[day]) for day in days]
        flat = {day: 0.0 for day in days}
        assert advice.nav_day_shift(small, flat) is None, "挪了也只少一点点:不提"

    def test_factor_review_lists_unused_factors_and_widely_used_extension_factors(self):
        from core.valuation import advice
        funds = {f"{100000 + index}": {"lab_combo_ext": {"weights": {"core1": 0.5, "ext1": 0.2 if index < 4 else 0.001}}}
                 for index in range(12)}
        funds["junk"] = {"lab_combo_ext": {"weights": "bad"}}
        count, usage = advice.factor_usage(funds, "lab_combo_ext", 0.005)
        assert (count, usage) == (12, {"core1": 12, "ext1": 4})
        found = advice.factor_review("cn", "lab_combo_ext", ("core1", "ext1", "ext2"), count, usage, core_pool=("core1",))
        assert found == [
            {"kind": "factor_never_used", "lab": "cn", "candidate": "lab_combo_ext", "funds": 12, "count": 1,
             "factors": ["ext2"]},
            {"kind": "factor_candidate_for_core", "lab": "cn", "candidate": "lab_combo_ext", "funds": 12,
             "factors": [{"code": "ext1", "funds": 4}]}]
        assert advice.factor_review("cn", "lab_combo_ext", ("core1", "ext2"), 9, usage) == [], "基金太少:不判"

    def test_suggestions_never_use_blocking_words(self):
        """顾问文案红线:建议只是建议。模块里对外的字符串不出现命令或阻断的字眼。"""
        import re
        source = (ROOT / "core" / "valuation" / "advice.py").read_text(encoding="utf-8")
        kinds = set(re.findall(r'"kind": "([a-z_]+)"', source)) | {"weak_anchor_for_tracking"}
        assert kinds and all(not re.search(r"forbid_|block_until|must|required", kind) for kind in kinds)


class TestWeeklyNewSections:
    def _profile(self, data_dir, funds):
        row = {"name": "x", "fetched_at": "t", "allocation_fetched_at": "t", "classified_on": "2026-12-20"}
        payload = {"schema": 1, "updated_at": "t", "rules": profile.RULES_VERSION, "funds": {
            code: {**row, "facts": facts, "result": {"decision": decision, "step": 5, "reasons": [], "dims": dims,
                                                     "rules": profile.RULES_VERSION}}
            for code, (decision, facts, dims) in funds.items()}}
        profile_store.write_payload(payload, data_dir / "valuation_profile.json")

    def test_share_classes_holdings_and_dimension_counts_reach_the_report(self, tmp_path, capsys):
        _seed(tmp_path)
        user = tmp_path / "users" / "u1" / "funds.json"
        user.write_text(json.dumps({"funds": [
            {"code": code, "name": code, "shares": "1", "cost": "1"} for code in ("100001", "100002", "100003")]}),
            encoding="utf-8")
        same = {"company_id": "8", "full_name": "同一只基金"}
        self._profile(tmp_path, {
            "100001": ("combination", {**same, "holdings": {"date": "2026-09-30", "fingerprint": "b" * 16,
                                                           "changed_on": "2026-12-19"}},
                       {"currency": "CNY", "disclosure_lag": "same_day", "fx_hedged": False, "build_up": True}),
            "100002": ("pending", same, {"currency": "USD", "disclosure_lag": "t1", "fx_hedged": True}),
            "100003": ("none", {"holdings": {"date": "2026-06-30", "fingerprint": "a" * 16, "changed_on": "2026-10-01"}},
                       {"currency": "CNY", "disclosure_lag": "unknown"}),
        })
        vw.cmd_run(_args(tmp_path, execute=True), clock=lambda: MONDAY)
        digest = json.loads(capsys.readouterr().out)
        report = json.loads((tmp_path / "valuation_reports" / "weekly-2026-12-21.json").read_text(encoding="utf-8"))
        assert report["share_classes"] == {"groups": 1, "funds": 2, "portfolios": 2}
        assert report["holdings"] == {"funds_with_holdings": 2, "changed_this_week": [
            {"code": "100001", "report_date": "2026-09-30", "changed_on": "2026-12-19"}]}
        assert report["profile"]["dimensions"] == {
            "currency": {"CNY": 2, "USD": 1}, "disclosure_lag": {"same_day": 1, "t1": 1, "unknown": 1},
            "fx_hedged": 1, "build_up": 1}
        kinds = {item["kind"] for item in report["suggestions"]}
        assert {"share_classes_classified_differently", "profile_none_without_switch",
                "weak_anchor_for_combination"} <= kinds
        assert digest["share_class_groups"] == 1 and digest["holdings_changed"] == 1
        assert digest["suggestion_kinds"]["profile_none_without_switch"] == 1

    def test_broken_champion_record_is_reported_instead_of_failing_the_report(self, tmp_path, capsys):
        _seed(tmp_path)
        (tmp_path / "valuation_champion_live_head.json").write_text(json.dumps({
            "schema": 1, "seq": 1, "hash": "0" * 64, "ts": "t", "segment": "ledger-202612.jsonl", "offset": 10}),
            encoding="utf-8")                                 # 另存的链头还在,变更记录没了
        assert vw.cmd_run(_args(tmp_path, execute=True), clock=lambda: MONDAY) == 0
        capsys.readouterr()
        report = json.loads((tmp_path / "valuation_reports" / "weekly-2026-12-21.json").read_text(encoding="utf-8"))
        assert report["champion"]["live"]["status"] == "inconsistent" and report["champion"]["live"]["state_matches"] is False
        assert report["champion"]["shadow"]["state_matches"] is True



class TestReviewRound2Weekly:
    """Review 第二轮 P2-6～P2-8。"""

    MODEL = TestIntervalStats.MODEL

    def _row(self, day, **extra):
        return {"date": day, "official": 0.5, "diff_display": 0.1, "display_band_low": 0.2, "display_band_high": 0.8,
                "display_policy_version": _DISPLAY_POLICY_VERSION, **extra}

    def test_invalid_or_old_takeover_rows_and_old_versions_are_not_counted(self):
        identity = champion_model.display_identity(_DISPLAY_POLICY_VERSION, self.MODEL)
        histories = {"A": [
            self._row("2026-12-01"),
            self._row("2026-12-02", display_taken_over=True, display_policy_version="invalid"),     # 证据不成组
            self._row("2026-12-03", display_model=dict(self.MODEL), display_source="记账台·组合",
                      display_policy_version=champion_model.display_identity("display_policy_v1", self.MODEL)),
            self._row("2026-12-04", display_policy_version="display_policy_v1"),                    # 旧全局版本
            self._row("2026-12-05", display_model=dict(self.MODEL), display_source="记账台·组合",
                      display_policy_version=identity),
        ]}
        stats = drift.interval_stats(histories, vw._row_class)
        assert stats["current"]["rows"] == 1 and stats["combination"]["rows"] == 1

    def test_interval_samples_count_a_portfolio_once_per_day(self):
        rows = [self._row("2026-12-01"), self._row("2026-12-02")]
        histories = {code: [dict(row) for row in rows] for code in ("100001", "100002", "100003")}
        portfolio = {"100001": "100001", "100002": "100001"}
        assert drift.interval_stats(histories, vw._row_class)["current"]["rows"] == 6
        assert drift.interval_stats(histories, vw._row_class, portfolio_of=portfolio)["current"]["rows"] == 4

    def test_share_classes_of_one_portfolio_are_not_each_others_peers(self):
        codes = [f"10000{i}" for i in range(6)]
        series = {code: _series(0.2, 0.6) for code in codes}
        groups = {code: "cn:combination" for code in codes}
        alerts = {a["code"]: a for a in drift.detect(series, groups)}
        assert alerts["100000"]["verdict"] == "market_wide", "对照:不知道份额关系时互为同行"
        same = {code: "100000" for code in codes}
        alerts = {a["code"]: a for a in drift.detect(series, groups, portfolio_of=same)}
        assert alerts["100000"]["peers"] == 0 and alerts["100000"]["verdict"] == "fund_specific"
        two = {**same, "100003": "100003", "100004": "100003", "100005": "100003"}
        alerts = {a["code"]: a for a in drift.detect(series, groups, portfolio_of=two)}
        assert alerts["100000"]["peers"] == 1, "另一个组合只算一个同行"

    def test_second_source_section_covers_every_lab(self, tmp_path):
        from core.candidate_lab import overseas, second_source
        state = second_source.empty_state()
        state["excluded"]["hkHSI"] = {"2026-11-11": {"primary": 201.0, "secondary": 205.0}}
        LabStore(tmp_path, overseas.LABS["hk"].store_name).save_second_source(
            state, datetime(2026, 11, 12, tzinfo=timezone.utc))
        broken = LabStore(tmp_path, overseas.LABS["us"].store_name)
        broken.second_source_path.parent.mkdir(parents=True, exist_ok=True)
        broken.second_source_path.write_text("{", encoding="utf-8")
        section = vw._second_source_section(tmp_path)
        assert section["cn"] == {"status": "not_enabled"}
        assert section["hk"]["status"] == "ok" and section["hk"]["excluded"] == {"hkHSI": ["2026-11-11"]}
        assert section["us"]["status"] == "unreadable"


def test_weekly_only_exempts_the_current_overseas_tracking_extension(tmp_path):
    payload = profile_store.empty_payload()
    state = {}
    for code, region, rules, candidate in (
        ("990921", "qdii", profile.RULES_VERSION, "lab_ov_combo_ext"),
        ("990922", "us", profile.RULES_VERSION, "lab_ov_combo_core"),
        ("990923", "cn", profile.RULES_VERSION, "lab_ov_combo_ext"),
        ("990924", "us", "old", "lab_ov_combo_ext"),
        ("968997", "us", profile.RULES_VERSION, "lab_ov_combo_ext"),
    ):
        payload["funds"][code] = {
            "name": code, "facts": {}, "fetched_at": "t", "allocation_fetched_at": "t", "classified_on": "t",
            "result": {"decision": "tracking", "dims": {"region": region}, "rules": rules},
        }
        state[code] = {"lab": "us", "champion": candidate}
    path = tmp_path / "valuation_profile.json"
    profile_store.write_payload(payload, path)

    def warnings():
        _, decisions, facts, tracking = vw._profile_section(tmp_path, state, None)
        suggestions = vw._suggestions(tmp_path, state, decisions, facts, {}, {}, {}, {}, overseas_tracking=tracking)
        return {item["code"] for item in suggestions if item["kind"] == "champion_family_differs_from_profile"}

    assert warnings() == {"990922", "990923", "990924", "968997"}
    payload["funds"]["990921"]["result"]["decision"] = "fixed_income"
    profile_store.write_payload(payload, path)
    assert warnings() == set(state)
    payload["funds"]["968997"]["result"]["decision"] = "combination"
    profile_store.write_payload(payload, path)
    assert warnings() == set(state) - {"968997"}
