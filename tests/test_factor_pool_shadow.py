"""scripts/factor_pool_shadow.py 单测 —— Phase B 影子采样的纯计算/账本层。

钉十件事:① forward_mix_estimates 与 Phase A forward_replay 的 mix_beta1 误差逐日等值
(保真:影子记的就是回放验证过的那套);② 无未来泄漏(权重只用 j<i);③ plan_fund 的
水位语义(首跑只立水位不记样本 / 稳态只收水位后 / backfill 打标,codex round-1 P1);
④ merge_store 幂等 + FIFO cap;⑤ diff 号约定(est − official);⑥ 损坏账本拒绝覆盖
(StoreError,codex round-1 P1);⑦ dry-run 零写盘(不建 .lock,codex round-1 P2);
⑧ v2 为零截距多因子严格前向 ridge;⑨ v1/v2 独立表与水位;
⑩ 两版共享输入的真实 HTTP 上限为 26，官净只取锁定的 7 页窗口。
真实网络取数不在单测范围(与 test_replay_factor_pool 同定位)。
"""
import importlib.util
import json
import math
from datetime import date, timedelta
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, _SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


fps = _load("factor_pool_shadow")
rfp = fps.rfp


def _pair_map():
    """两因子、8 个共同净值日的合成数据(值刻意不对称,便于暴露泄漏)。"""
    dates = [f"2026-07-{d:02d}" for d in range(1, 9)]
    offs = [1.0, -2.0, 0.5, 3.0, -1.0, 2.0, -0.5, 1.5]
    fa = [0.8, -1.5, 0.4, 2.0, -0.8, 1.5, -0.4, 1.2]
    fb = [2.0, -4.0, 1.0, 6.0, -2.0, 4.0, -1.0, 3.0]
    return {
        "a": list(zip(dates, offs, fa)),
        "b": list(zip(dates, offs, fb)),
    }


class TestForwardMixFidelity:
    def test_matches_replay_mix_beta1_errors_daily(self):
        """影子估值的 |est−official| 必须与 Phase A forward_replay 的 mix_beta1 逐日等值。"""
        pm = _pair_map()
        window, min_samples, cap = 4, 2, 0.6
        ests = fps.forward_mix_estimates(pm, window, min_samples, cap)
        errors, _ = rfp.forward_replay(pm, window, min_samples, 0.5, cap)
        replay_mix = dict(errors["mix_beta1"])
        assert ests, "合成数据应产出估值"
        assert len(ests) == len(replay_mix)
        for d, est, official, _w in ests:
            assert abs(abs(official - est) - replay_mix[d]) < 1e-12

    def test_no_future_leakage(self):
        """改动第 i 日自身的因子值不得影响第 i 日的权重(只用 j<i)。"""
        pm = _pair_map()
        base = fps.forward_mix_estimates(pm, 4, 2, 0.6)
        target_date = base[-1][0]
        idx = next(i for i, row in enumerate(pm["a"]) if row[0] == target_date)
        d, off, _ = pm["a"][idx]
        pm["a"][idx] = (d, off, 99.0)  # 只改当日因子值
        mutated = fps.forward_mix_estimates(pm, 4, 2, 0.6)
        assert mutated[-1][3] == base[-1][3], "当日值不得影响当日权重"

    def test_warmup_days_skipped(self):
        pm = _pair_map()
        ests = fps.forward_mix_estimates(pm, 4, 3, 0.6)
        first_date = ests[0][0]
        assert first_date >= pm["a"][3][0], "暖机期(i<min_samples)不出估值"


def _v2_pair_map(count=75):
    rows = {key: [] for key in fps.V2_FACTORS}
    for i in range(count):
        date_s = f"d{i:03d}"
        soxx = math.sin(i / 3) * 1.4 + (i % 5 - 2) * 0.1
        qqq = math.cos(i / 4) * 1.1 + (i % 7 - 3) * 0.07
        hstech = math.sin(i / 5 + 0.8) * 1.7 + (i % 3 - 1) * 0.13
        official = 0.8 * soxx + 0.45 * qqq + 0.25 * hstech
        for key, value in {"soxx": soxx, "qqq": qqq, "hstech": hstech}.items():
            rows[key].append((date_s, official, value))
    return rows


class TestForwardMultifactorV2:
    def test_joint_beta_is_strict_forward_and_recovers_signal(self):
        pair_map = _v2_pair_map()
        estimates = fps.forward_multifactor_estimates(pair_map)
        assert estimates
        date_s, estimate, official, betas = estimates[-1]
        assert date_s == pair_map["soxx"][-1][0]
        assert abs(estimate - official) < 0.2
        assert set(betas) == set(fps.V2_FACTORS)
        assert all(fps.V2_BETA_MIN <= value <= fps.V2_BETA_MAX for value in betas.values())
        assert sum(betas.values()) <= fps.V2_BETA_L1_CAP + 1e-12

    def test_target_and_future_official_cannot_change_target_estimate(self):
        pair_map = _v2_pair_map()
        target_i = fps.V2_MIN_SAMPLES + 5
        before = fps.rolling_multifactor_betas(pair_map, target_i)
        mutated = {key: list(rows) for key, rows in pair_map.items()}
        for key in mutated:
            d, _official, factor = mutated[key][target_i]
            mutated[key][target_i] = (d, 999.0, factor)
            for i in range(target_i + 1, len(mutated[key])):
                d, official, factor = mutated[key][i]
                mutated[key][i] = (d, official * -20, factor * 3)
        assert fps.rolling_multifactor_betas(mutated, target_i) == pytest.approx(before)

    def test_zero_features_do_not_learn_alpha(self):
        pair_map = {
            key: [(f"d{i:03d}", 1.5, 0.0) for i in range(fps.V2_MIN_SAMPLES + 1)]
            for key in fps.V2_FACTORS
        }
        estimates = fps.forward_multifactor_estimates(pair_map)
        assert len(estimates) == 1
        _date, estimate, official, betas = estimates[0]
        assert estimate == pytest.approx(0.0)
        assert official == 1.5
        assert betas == pytest.approx({key: 0.0 for key in fps.V2_FACTORS})

    def test_current_date_mismatch_is_rejected_not_cross_combined(self):
        pair_map = _v2_pair_map(fps.V2_MIN_SAMPLES + 1)
        date_s, official, factor = pair_map["qqq"][-1]
        pair_map["qqq"][-1] = (date_s + "-wrong", official, factor)
        assert fps.forward_multifactor_estimates(pair_map) == []

    def test_formula_contract_is_pre_registered_not_cli_mutable(self):
        assert fps.V2_FORMULA_VERSION == "factor_pool_mix_beta_multi_cny_v2"
        assert fps.V2_FORMULA_PARAMS == {
            "window": 60,
            "min_samples": 40,
            "ridge_lambda": 0.1,
            "beta_min": 0.0,
            "beta_max": 2.0,
            "beta_l1_cap": 2.5,
            "intercept": 0.0,
        }
        assert (fps.V1_WINDOW, fps.V1_MIN_SAMPLES, fps.V1_MIX_CAP) == (10, 5, 0.6)
        assert fps.V1_FACTORS == fps.rfp.FACTORS


def _estimates():
    return [
        ("2026-07-01", 0.51, 0.5, {"a": 1.0}),
        ("2026-07-20", -1.2, -1.0, {"a": 0.6, "b": 0.4}),
        ("2026-07-22", 2.0, 2.3, {"a": 0.6, "b": 0.4}),
    ]


class TestPlanFund:
    def test_first_run_sets_watermark_records_nothing(self):
        """codex round-1 P1:空账本首跑不得把历史记成真前向 —— 只立水位。"""
        rows, wm, note = fps.plan_fund({}, _estimates())
        assert rows == []
        assert wm == "2026-07-22"
        assert "首跑立水位" in note

    def test_steady_state_only_after_watermark(self):
        entry = {"forward_watermark": "2026-07-20"}
        rows, wm, _ = fps.plan_fund(entry, _estimates(), recorded_at="2026-07-23")
        assert [r["date"] for r in rows] == ["2026-07-22"]
        assert all("backfill" not in r for r in rows)
        assert wm == "2026-07-22"

    def test_watermark_monotonic_when_no_new_dates(self):
        entry = {"forward_watermark": "2026-07-23"}
        rows, wm, _ = fps.plan_fund(entry, _estimates())
        assert rows == []
        assert wm == "2026-07-23"   # 不回退

    def test_backfill_takes_all_marks_and_advances_watermark(self):
        rows, wm, _ = fps.plan_fund({}, _estimates(), backfill=True,
                                    recorded_at="2026-07-23")
        assert [r["date"] for r in rows] == ["2026-07-01", "2026-07-20", "2026-07-22"]
        assert all(r["backfill"] is True for r in rows)
        assert wm == "2026-07-22"

    def test_first_run_anchors_to_known_official_beyond_pairs(self):
        """codex round-2 P1 回归:官净领先可配对估值日(因子源滞后)时,首跑水位必须锚到
        已知官净日 —— 否则因子补齐后,首跑前已可见的官净日会被记成真前向。"""
        lagged = [e for e in _estimates() if e[0] <= "2026-07-20"]   # 因子只配到 07-20
        rows, wm, note = fps.plan_fund({}, lagged, known_max_date="2026-07-22")
        assert rows == [] and wm == "2026-07-22"
        assert "已知官净至 2026-07-22" in note
        # 因子补齐后:07-21/07-22 是首跑前已可见的官净日 → 必须被水位挡掉;07-23 才是真前向
        entry = {"forward_watermark": wm}
        caught_up = _estimates() + [
            ("2026-07-21", 0.9, 1.0, {"a": 1.0}),
            ("2026-07-23", 1.0, 0.8, {"a": 1.0}),
        ]
        rows2, wm2, _ = fps.plan_fund(entry, caught_up)
        assert [r["date"] for r in rows2] == ["2026-07-23"]
        assert wm2 == "2026-07-23"

    def test_steady_state_never_anchors_known_max(self):
        """稳态刻意不吃 known_max:因子滞后期间先推水位会把首跑之后的合法官净日永久跳掉。"""
        entry = {"forward_watermark": "2026-07-20"}
        lagged = [e for e in _estimates() if e[0] <= "2026-07-20"]
        rows, wm, _ = fps.plan_fund(entry, lagged, known_max_date="2026-07-22")
        assert rows == [] and wm == "2026-07-20"   # 不因官净领先而推
        # 次日因子补齐 → 07-22 仍能作为真前向收进来
        rows2, wm2, _ = fps.plan_fund({"forward_watermark": wm}, _estimates(),
                                      known_max_date="2026-07-22")
        assert [r["date"] for r in rows2] == ["2026-07-22"]
        assert wm2 == "2026-07-22"

    def test_backfill_also_anchors_known_max(self):
        lagged = [e for e in _estimates() if e[0] <= "2026-07-20"]
        rows, wm, _ = fps.plan_fund({}, lagged, backfill=True,
                                    known_max_date="2026-07-25")
        assert [r["date"] for r in rows] == ["2026-07-01", "2026-07-20"]
        assert wm == "2026-07-25"

    def test_existing_dates_deduped(self):
        entry = {"forward_watermark": "2026-07-01",
                 fps.MODEL_NAME: [{"date": "2026-07-20"}]}
        rows, _, _ = fps.plan_fund(entry, _estimates())
        assert [r["date"] for r in rows] == ["2026-07-22"]

    def test_diff_sign_is_est_minus_official(self):
        entry = {"forward_watermark": "2026-07-01"}
        rows, _, _ = fps.plan_fund(entry, _estimates())
        by_date = {r["date"]: r for r in rows}
        assert by_date["2026-07-20"]["diff"] == -0.2
        assert by_date["2026-07-22"]["diff"] == -0.3
        assert by_date["2026-07-20"]["formula_version"] == fps.FORMULA_VERSION

    def test_v2_has_independent_table_watermark_and_identity(self):
        entry = {
            "forward_watermark": "2026-07-22",
            fps.MODEL_NAME: [{"date": "2026-07-22"}],
        }
        # v1 history must not seed v2: first v2 run only establishes its own watermark.
        rows, watermark, _ = fps.plan_fund(
            entry,
            _estimates(),
            model_name=fps.V2_MODEL_NAME,
        )
        assert rows == []
        assert watermark == "2026-07-22"
        next_entry = {**entry, fps.V2_WATERMARK: watermark}
        estimates = _estimates() + [
            ("2026-07-23", 1.1, 1.0, {key: 0.2 for key in fps.V2_FACTORS}),
        ]
        rows, new_watermark, _ = fps.plan_fund(
            next_entry,
            estimates,
            recorded_at="2026-07-24",
            model_name=fps.V2_MODEL_NAME,
        )
        assert [row["date"] for row in rows] == ["2026-07-23"]
        row = rows[0]
        assert new_watermark == "2026-07-23"
        assert row["formula_version"] == fps.V2_FORMULA_VERSION
        assert row["formula_params"] == fps.V2_FORMULA_PARAMS
        assert row["candidate_identity"] == f"factor_pool:{fps.V2_FORMULA_VERSION}"
        assert row["basket_fingerprint"] == fps.V2_BASKET_FINGERPRINT
        assert row["source_fingerprint"] == fps.V2_SOURCE_FINGERPRINT
        assert "weights" not in row and set(row["betas"]) == set(fps.V2_FACTORS)


class TestMergeStore:
    def _rows(self, dates):
        return [{"date": d, "est": 0.1, "official": 0.0, "diff": 0.1} for d in dates]

    def test_idempotent_append(self):
        store = {}
        n1 = fps.merge_store(store, "017730", self._rows(["2026-07-22", "2026-07-23"]))
        n2 = fps.merge_store(store, "017730", self._rows(["2026-07-22", "2026-07-23"]))
        assert (n1, n2) == (2, 0)
        assert len(store["017730"][fps.MODEL_NAME]) == 2

    def test_cap_fifo_keeps_newest(self):
        store = {}
        fps.merge_store(store, "x", self._rows([f"2026-01-{d:02d}" for d in range(1, 10)]),
                        cap=5)
        table = store["x"][fps.MODEL_NAME]
        assert len(table) == 5
        assert table[0]["date"] == "2026-01-05" and table[-1]["date"] == "2026-01-09"

    def test_store_roundtrip(self, tmp_path):
        p = tmp_path / "s.json"
        store = {}
        fps.merge_store(store, "017730", self._rows(["2026-07-23"]))
        fps._dump_store(p, store)
        loaded = fps._load_store(p)
        assert loaded["_version"] == fps._SCHEMA_VERSION
        assert loaded["017730"][fps.MODEL_NAME][0]["date"] == "2026-07-23"
        assert fps._load_store(tmp_path / "missing.json") == {}

    def test_corrupt_store_raises_never_silently_emptied(self, tmp_path):
        """codex round-1 P1:损坏/类型错账本必须 StoreError,绝不当空表(防覆盖丢样本)。"""
        bad = tmp_path / "bad.json"
        bad.write_text("not json", encoding="utf-8")
        with pytest.raises(fps.StoreError):
            fps._load_store(bad)
        arr = tmp_path / "arr.json"
        arr.write_text("[1,2]", encoding="utf-8")
        with pytest.raises(fps.StoreError):
            fps._load_store(arr)
        assert bad.read_text(encoding="utf-8") == "not json"   # 原文件未被动

    def test_dirty_table_type_guarded(self):
        store = {"x": {fps.MODEL_NAME: "corrupted"}}
        n = fps.merge_store(store, "x", self._rows(["2026-07-23"]))
        assert n == 1
        assert isinstance(store["x"][fps.MODEL_NAME], list)

    def test_v1_v2_same_date_do_not_overwrite_each_other(self):
        store = {}
        v1 = self._rows(["2026-07-23"])
        v2 = [{**v1[0], "formula_version": fps.V2_FORMULA_VERSION}]
        fps.merge_store(store, "017730", v1)
        fps.merge_store(store, "017730", v2, model_name=fps.V2_MODEL_NAME)
        assert store["017730"][fps.MODEL_NAME] == v1
        assert store["017730"][fps.V2_MODEL_NAME] == v2


class TestApplyToStore:
    def _per_code(self):
        return {"017730": (_estimates(), "2026-07-22")}

    def test_dry_run_zero_disk_side_effects(self, tmp_path):
        """codex round-1 P2:dry-run 不建 .lock、不建目录、不写账本。"""
        p = tmp_path / "sub" / "s.json"
        added = fps.apply_to_store(p, self._per_code(), execute=False)
        assert added == {"017730": 0}   # 空账本首跑:只立水位,0 行
        assert not p.exists()
        assert not p.parent.exists()    # 连目录都不建

    def test_execute_first_run_writes_watermark_only(self, tmp_path):
        p = tmp_path / "s.json"
        added = fps.apply_to_store(p, self._per_code(), execute=True)
        assert added == {"017730": 0}
        store = fps._load_store(p)
        assert store["017730"]["forward_watermark"] == "2026-07-22"
        assert fps.MODEL_NAME not in store["017730"]

    def test_execute_second_run_appends_only_new_dates(self, tmp_path):
        p = tmp_path / "s.json"
        fps.apply_to_store(p, self._per_code(), execute=True)   # 首跑立水位 07-22
        newer = {"017730": (_estimates() + [("2026-07-23", 1.0, 0.8, {"a": 1.0})],
                            "2026-07-23")}
        added = fps.apply_to_store(p, newer, execute=True)
        assert added == {"017730": 1}
        store = fps._load_store(p)
        table = store["017730"][fps.MODEL_NAME]
        assert [r["date"] for r in table] == ["2026-07-23"]
        assert store["017730"]["forward_watermark"] == "2026-07-23"
        # 幂等:同输入再跑一遍不重复落账
        again = fps.apply_to_store(p, newer, execute=True)
        assert again == {"017730": 0}
        assert len(fps._load_store(p)["017730"][fps.MODEL_NAME]) == 1

    def test_execute_corrupt_store_aborts_without_overwrite(self, tmp_path):
        p = tmp_path / "s.json"
        p.write_text("not json", encoding="utf-8")
        with pytest.raises(fps.StoreError):
            fps.apply_to_store(p, self._per_code(), execute=True)
        assert p.read_text(encoding="utf-8") == "not json"

    def test_v2_first_run_does_not_change_v1_watermark_or_rows(self, tmp_path):
        p = tmp_path / "s.json"
        fps.apply_to_store(p, self._per_code(), execute=True)
        before = fps._load_store(p)
        fps.apply_to_store(
            p,
            self._per_code(),
            execute=True,
            model_name=fps.V2_MODEL_NAME,
        )
        after = fps._load_store(p)
        assert after["017730"]["forward_watermark"] == before["017730"][
            "forward_watermark"
        ]
        assert after["017730"].get(fps.MODEL_NAME) == before["017730"].get(
            fps.MODEL_NAME
        )
        assert after["017730"][fps.V2_WATERMARK] == "2026-07-22"
        assert fps.V2_MODEL_NAME not in after["017730"]

    def test_invalid_per_fund_entry_fails_closed_without_overwrite(self, tmp_path):
        p = tmp_path / "s.json"
        p.write_text('{"017730":"broken"}', encoding="utf-8")
        with pytest.raises(fps.StoreError):
            fps.apply_to_store(p, self._per_code(), execute=True)
        assert p.read_text(encoding="utf-8") == '{"017730":"broken"}'

    def test_unregistered_model_cannot_choose_another_models_watermark(self, tmp_path):
        with pytest.raises(fps.StoreError, match="未注册"):
            fps.apply_to_store(
                tmp_path / "s.json",
                self._per_code(),
                execute=True,
                model_name="factor_pool_future_without_contract",
            )


class TestRequestBudget:
    def test_v1_v2_share_bounded_real_http_budget(self):
        assert fps.request_budget(fps.rfp.DEFAULT_FUNDS) == {
            "factor": 3,
            "fx": 2,
            "nav_pages": 21,
            "total": 26,
        }

    def test_extra_fund_is_visible_before_request(self):
        assert fps.request_budget((*fps.rfp.DEFAULT_FUNDS, "extra"))["total"] == 33

    def test_nav_history_uses_locked_page_cap_and_requires_complete(self):
        calls = []

        class Fetcher:
            def get_nav_full(self, code, **kwargs):
                calls.append((code, kwargs))
                return []

        assert fps.fetch_nav_history("017730", fetcher=Fetcher()) == []
        assert calls == [(
            "017730",
            {"max_pages": fps.NAV_HISTORY_PAGES, "require_complete": True},
        )]

    def test_shadow_nav_fetcher_has_no_retry_redirect_or_runtime_session_mutation(
        self, monkeypatch,
    ):
        import requests

        from core.config import SESSION

        seen = []

        def fake_get(_self, url, **kwargs):
            seen.append((url, kwargs))
            return object()

        monkeypatch.setattr(requests.Session, "get", fake_get)
        with fps.rfp.bounded_shadow_nav_fetcher() as fetcher:
            assert fetcher.session is not SESSION
            assert fetcher.session.adapters["https://"].max_retries.total == 0
            fetcher.session.get("https://example.invalid/test")
        assert seen == [(
            "https://example.invalid/test",
            {"allow_redirects": False},
        )]

    def test_locked_140_row_horizon_preserves_latest_v1_and_v2_estimates(self):
        full = _v2_pair_map(220)
        bounded = {key: rows[-140:] for key, rows in full.items()}

        full_v1 = fps.forward_mix_estimates(
            full, fps.V1_WINDOW, fps.V1_MIN_SAMPLES, fps.V1_MIX_CAP,
        )[-1]
        bounded_v1 = fps.forward_mix_estimates(
            bounded, fps.V1_WINDOW, fps.V1_MIN_SAMPLES, fps.V1_MIX_CAP,
        )[-1]
        assert bounded_v1[0] == full_v1[0]
        assert bounded_v1[1:3] == pytest.approx(full_v1[1:3])
        assert bounded_v1[3] == pytest.approx(full_v1[3])

        full_v2 = fps.forward_multifactor_estimates(full)[-1]
        bounded_v2 = fps.forward_multifactor_estimates(bounded)[-1]
        assert bounded_v2[0] == full_v2[0]
        assert bounded_v2[1:3] == pytest.approx(full_v2[1:3])
        assert bounded_v2[3] == pytest.approx(full_v2[3])


class TestMainSharedFetch:
    def test_default_dry_run_reuses_inputs_and_writes_nothing(
        self, tmp_path, monkeypatch,
    ):
        end = date.today()
        dates = [end - timedelta(days=offset) for offset in reversed(range(220))]
        closes = [(day.isoformat(), 100.0 + index) for index, day in enumerate(dates)]
        fx_closes = [(day.isoformat(), 7.0 + index / 1000) for index, day in enumerate(dates)]
        nav = [
            {"FSRQ": day.isoformat(), "JZZZL": str((index % 7 - 3) / 10)}
            for index, day in enumerate(dates)
        ]
        calls = {"factor": [], "fx": [], "nav": [], "sleep": []}

        def fetch_factor(code):
            calls["factor"].append(code)
            return closes

        def fetch_fx(pair):
            calls["fx"].append(pair)
            return fx_closes

        def fetch_nav(code, *, fetcher):
            assert fetcher is not None
            calls["nav"].append(code)
            return nav

        monkeypatch.setattr(fps.rfp, "fetch_qt_kline", fetch_factor)
        monkeypatch.setattr(fps.rfp, "fetch_sina_fx_kline", fetch_fx)
        monkeypatch.setattr(fps, "fetch_nav_history", fetch_nav)
        monkeypatch.setattr(fps.time, "sleep", calls["sleep"].append)
        store = tmp_path / "shadow.json"
        monkeypatch.setattr(fps.sys, "argv", ["factor_pool_shadow.py", "--store", str(store)])

        assert fps.main() == 0
        assert len(calls["factor"]) == 3
        assert set(calls["fx"]) == {"USDCNH", "HKDCNH"}
        assert calls["nav"] == list(fps.rfp.DEFAULT_FUNDS)
        assert calls["sleep"] == [fps.REQUEST_INTERVAL_SECONDS] * 8
        assert not store.exists()
        assert not store.with_suffix(".json.lock").exists()


class TestStoreLock:
    def test_lock_creates_sidecar_and_releases(self, tmp_path):
        p = tmp_path / "s.json"
        with fps._store_lock(p):
            assert (tmp_path / "s.json.lock").exists()
        with fps._store_lock(p):  # 可重入再取(已释放)
            pass

    def test_dump_atomic_no_tmp_left(self, tmp_path):
        p = tmp_path / "s.json"
        fps._dump_store(p, {"a": 1})
        assert not p.with_suffix(".json.tmp").exists()
        assert json.loads(p.read_text(encoding="utf-8"))["a"] == 1
