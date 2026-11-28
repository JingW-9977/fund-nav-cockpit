'v1.9.27:fit per-fund 幅度校准(首批受控白名单)。'
import pytest

from core.engine.monitor import LiveMonitorEngine
from core.valuation import evaluation
from core.valuation.constants import _DISPLAY_POLICY_VERSION
from tests.valuation_fixtures import candidate_rows
from core.valuation.constants import _CANDIDATE_FORMULA_VERSIONS

ANCHOR = "sh000300"
PRICES = {ANCHOR: {"date": "20260511", "change_pct": 2.0, "volume": 1000}}
WL_CODE = "160422"      # 在 _FIT_AMP_CODES 内
OTHER_CODE = "999999"   # 不在白名单


def _fit_rows(n=12, scale=0.9, official_abs=2.0, start_day=1, bias=0.0):
    """est = official/scale + bias。

    official 正负交替 ⇒ bias=0 时 signed bias 恰为 0(零截距回归 β 精确等于 scale);
    ★ bias≠0 时 signed bias = bias,用来构造**非零 driven_correction** —— 否则
    「β 生效清 correction」/「β 拒绝保留 correction」两条断言都是空的(codex review
    指出:原构造 bias 恒 0,两边都在断言 0 == 0)。注意 bias 会让零截距回归的 β 略微
    偏离 scale(分母多了 n·bias²),这是构造的正常副作用,不影响契约。
    """
    rows = []
    for i in range(n):
        day = start_day + i
        sign = 1.0 if i % 2 else -1.0
        off = sign * official_abs
        est = off / scale + bias
        rows.append({
            "date": f"2026-04-{day:02d}",
            "est": round(est, 4), "official": round(off, 4),
            "diff": round(est - off, 4),
        })
    return rows


class TestFitAmpBetaGate:
    def test_learns_scale(self):
        assert evaluation.fit_amplitude_beta(_fit_rows(scale=0.9)) == pytest.approx(0.9, abs=1e-4)

    def test_rejects_beta_ge_one(self):
        # est 比 official 小 ⇒ β=1.2 ≥1「该放大」,与联接基金现金仓位的结构性解释矛盾。
        # ★ 必须返 None(no-op 落回原分支),绝不 clamp 到 1.0 —— 那会「输出不变却白丢 offset」。
        assert evaluation.fit_amplitude_beta(_fit_rows(scale=1.2)) is None

    def test_rejects_beta_exactly_one(self):
        rows = _fit_rows(scale=1.0)
        assert evaluation.fit_amplitude_beta(rows) is None

    def test_floor_is_clamped_not_rejected(self):
        # 下界方向与结构性解释一致,只是幅度保守 ⇒ clamp 而非拒绝。
        assert evaluation.fit_amplitude_beta(_fit_rows(scale=0.3)) == pytest.approx(0.5)

    def test_min_samples(self):
        assert evaluation.fit_amplitude_beta(_fit_rows(n=7)) is None
        assert evaluation.fit_amplitude_beta(_fit_rows(n=8)) is not None

    def test_rejects_reversed_direction(self):
        rows = _fit_rows()
        for r in rows:
            r["official"] = -r["official"]
        assert evaluation.fit_amplitude_beta(rows) is None

    def test_ignores_non_finite_and_garbage(self):
        rows = _fit_rows()
        rows.insert(0, {"date": "2026-03-01", "est": "x", "official": 1.0})
        rows.insert(0, "not a dict")
        assert evaluation.fit_amplitude_beta(rows) == pytest.approx(0.9, abs=1e-4)

    def test_empty_and_bad_input(self):
        assert evaluation.fit_amplitude_beta(None) is None
        assert evaluation.fit_amplitude_beta([]) is None
        assert evaluation.fit_amplitude_beta("nope") is None


class TestDateOrderIndependence:
    """append 序被 stale write / 回填打乱时,结果必须与日期升序一致(否则前视泄漏)。"""

    def test_beta_same_under_shuffled_append_order(self):
        rows = _fit_rows(n=14)
        shuffled = [rows[i] for i in (7, 0, 13, 3, 11, 1, 9, 5, 12, 2, 10, 4, 8, 6)]
        assert evaluation.fit_amplitude_beta(shuffled) == pytest.approx(
            evaluation.fit_amplitude_beta(rows), abs=1e-12)

    def test_forward_residuals_same_under_shuffled_order(self):
        rows = _fit_rows(n=14)
        shuffled = list(reversed(rows))
        assert (evaluation.fit_amplitude_forward_residuals(shuffled)
                == evaluation.fit_amplitude_forward_residuals(rows))


class TestForwardResiduals:
    def test_only_effective_days_present(self):
        # 12 条样本:前 8 条前缀不足 8 ⇒ 无 β ⇒ 缺席;剩 4 条生效。
        out = evaluation.fit_amplitude_forward_residuals(_fit_rows(n=12))
        assert len(out) == 4
        assert [d for d, _ in out] == [f"2026-04-{d:02d}" for d in (9, 10, 11, 12)]

    def test_rejected_days_are_absent_not_backfilled(self):
        # 全表 β≥1 ⇒ 每天都被拒 ⇒ 残差序列为空(不借 diff/diff_display 补位)。
        assert evaluation.fit_amplitude_forward_residuals(_fit_rows(n=20, scale=1.2)) == []

    def test_window_counts_original_dates_not_filtered(self):
        # 30 条:窗口是最近 10 个**原始候选日期**,它们前缀都够 ⇒ 10 条全生效。
        out = evaluation.fit_amplitude_forward_residuals(_fit_rows(n=30))
        assert len(out) == 10
        assert out[-1][0] == "2026-04-30"

    def test_prefix_uses_full_history_not_truncated_window(self):
        """窗口内目标日的 β 必须用**完整历史**前缀学,不是把输入裁成 10 条再前缀。

        构造:前 20 条 scale=0.6、后 10 条 scale=0.9。若前缀被裁成窗口内切片,窗口首日
        几乎没有前缀样本、β 应不可用;实际它能用上前 20 条历史,必定出值。
        """
        rows = _fit_rows(n=20, scale=0.6) + _fit_rows(n=10, scale=0.9, start_day=21)
        out = evaluation.fit_amplitude_forward_residuals(rows)
        assert len(out) == 10, "窗口首日应能用完整历史前缀学出 β"

    def test_residual_is_calibrated_not_raw(self):
        rows = _fit_rows(n=12)
        out = dict(evaluation.fit_amplitude_forward_residuals(rows))
        last = rows[-1]
        beta = evaluation.fit_amplitude_beta(rows[:-1])
        assert out[last["date"]] == pytest.approx(
            round(last["est"] * beta - last["official"], 4), abs=1e-6)
        # 校准后残差应显著小于 raw diff(raw 是纯过冲)
        assert abs(out[last["date"]]) < abs(last["diff"])


class TestFitAmpMaeGate:
    def test_none_until_enough_effective_days(self):
        mae, n = evaluation.fit_amplitude_mae(_fit_rows(n=12))
        assert n == 4 and mae is None, "生效日不足门槛时必须返 None,让下游沿用 raw"

    def test_available_when_enough(self):
        mae, n = evaluation.fit_amplitude_mae(_fit_rows(n=20))
        assert n == 10 and mae is not None
        assert mae == pytest.approx(0.0, abs=1e-6), "常数 scale 下校准后残差应归零"

    def test_rejected_days_do_not_inflate_n(self):
        # 全拒绝 ⇒ n=0,绝不能出现「β 一次没生效、n 却凑满」。
        mae, n = evaluation.fit_amplitude_mae(_fit_rows(n=20, scale=1.2))
        assert (mae, n) == (None, 0)


# ── 引擎端到端 ──────────────────────────────────────────────────────────────
def _cache(code, *, scale=0.9, n=20, offset=0.4, bias=0.0):
    return {code: {
        "strategy": {"algo_id": "INDEX", "anchor": ANCHOR, "desc": "沪深300跟踪",
                     "anchor_source": "manual"},
        "actual": {"rate": 0.0, "nav": 1.5, "base_nav": 1.5, "date": "2026-05-08"},
        "deviation": {"fit_mae": 0.2},
        "candidate_errors": {"fit": candidate_rows('fit', _fit_rows(n=n, scale=scale, bias=bias))},
        "error_offset": offset,
        "error_history": [
            {"candidate_versions": dict(_CANDIDATE_FORMULA_VERSIONS), "date": r["date"], "est_raw": r["est"], "official": r["official"],
             "diff": r["diff"], "source": "拟合"}
            for r in _fit_rows(n=n, scale=scale, bias=bias)
        ],
    }}


def _seed_stable_offset_history(cache, code, offset=0.4):
    cache[code]["error_history"] = [
        {"candidate_versions": dict(_CANDIDATE_FORMULA_VERSIONS),
            "date": f"2026-03-{day:02d}",
            "est_raw": offset,
            "official": 0.0,
            "diff": offset,
            "source": "拟合",
        }
        for day in range(1, 31)
    ]
    return cache


def _run(eng, cache, code):
    from unittest.mock import patch
    with patch.object(eng, "_anchor_traded_today", return_value=True):
        return eng.estimate_one(
            code, "沪深300联接", cache, prices=PRICES, bond_avg={}, max_price_date="20260511", is_overseas_keys=set(),
            has_position=True, fx_rates={},
        )


class TestEngineFitAmpLive:
    def test_applies_on_pure_fit_fallback_path(self, monkeypatch):
        """★ 最关键一条:只有 fit 一个候选、走现状阶梯时必须生效。"""
        eng = LiveMonitorEngine()
        cache = _cache(WL_CODE)
        vr = _run(eng, cache, WL_CODE)
        assert vr.est_source == "拟合·校准"
        assert vr.fit_amp_beta == pytest.approx(0.9, abs=1e-3)
        assert vr.est_rate == pytest.approx(vr.est_rate_raw * 0.9, abs=1e-3)
        assert vr.error_offset == 0.0, "校准生效时 additive correction 必须归零"
        assert vr.fit_amp_n == 10 and vr.fit_amp_mae is not None
        assert [c.method for c in vr.candidates if c.selected] == ["fit"]

    def test_band_uses_calibrated_residuals(self):
        eng = LiveMonitorEngine()
        vr = _run(eng, _cache(WL_CODE), WL_CODE)
        assert vr.est_rate_band_source is not None
        assert vr.est_rate_band_source.startswith("fit_amp_resid"), vr.est_rate_band_source

    def test_pending_keeps_raw_and_stamps_display_pair(self):
        eng = LiveMonitorEngine()
        cache = _cache(WL_CODE)
        vr = _run(eng, cache, WL_CODE)
        slots = cache[WL_CODE]["pending_estimates"]
        slot = slots[next(iter(slots))]
        assert slot["rate"] == pytest.approx(vr.est_rate_raw, abs=1e-4), "槽 rate 必须是 raw"
        assert slot["source"] == "拟合", "槽 source 必须是 raw 训练口径"
        assert slot["display_rate"] == pytest.approx(vr.est_rate, abs=1e-4)
        assert slot["display_source"] == "拟合·校准"
        assert slot["fit_amp_beta"] == pytest.approx(0.9, abs=1e-3)

    def test_not_whitelisted_falls_back_with_global_offset(self):
        eng = LiveMonitorEngine()
        cache = _seed_stable_offset_history(_cache(OTHER_CODE), OTHER_CODE)
        vr = _run(eng, cache, OTHER_CODE)
        assert vr.est_source == "拟合"
        assert vr.fit_amp_beta is None and vr.fit_amp_n == 0
        assert vr.error_offset == pytest.approx(0.4), "证据过闸的 offset 须保留"

    def test_env_kill_switch(self, monkeypatch):
        monkeypatch.setenv("FC_FIT_AMP", "0")
        eng = LiveMonitorEngine()
        cache = _seed_stable_offset_history(_cache(WL_CODE), WL_CODE)
        vr = _run(eng, cache, WL_CODE)
        assert vr.est_source == "拟合"
        assert vr.fit_amp_beta is None
        assert vr.error_offset == pytest.approx(0.4)

    def test_beta_ge_one_is_noop_keeps_offset(self):
        """上界拒绝 = 模块 no-op 落回原分支,**保留** offset —— 不是 raw×1。"""
        eng = LiveMonitorEngine()
        cache = _seed_stable_offset_history(_cache(WL_CODE, scale=1.2), WL_CODE)
        vr = _run(eng, cache, WL_CODE)
        assert vr.est_source == "拟合"
        assert vr.fit_amp_beta is None
        assert vr.error_offset == pytest.approx(0.4)
        assert vr.est_rate == pytest.approx(vr.est_rate_raw - 0.4, abs=1e-4)

    def test_insufficient_samples_falls_back(self):
        eng = LiveMonitorEngine()
        vr = _run(eng, _cache(WL_CODE, n=7), WL_CODE)
        assert vr.est_source == "拟合"
        assert vr.fit_amp_beta is None


# ── codex review 补齐的状态组合回归 ────────────────────────────────────────────
class TestSameDateAndMissingDate:
    """严格 forward 不只靠排序,还必须按日期**去重**、丢弃缺 date(codex review 实测)。"""

    def test_duplicate_date_collapses_to_latest(self):
        """同日重复 ≡ 只有后来者那一条。等价即证明第一条没进任何前缀(否则会用同一天的
        官净学 β 去估这一天 = 前视泄漏)。"""
        rows = _fit_rows(n=12)
        dup = dict(rows[-1])
        dup["est"] = 20.0
        with_dup = rows + [dup]
        clean = rows[:-1] + [dup]          # 同日只留后来者
        assert evaluation._fit_amp_dated_pairs(with_dup) == evaluation._fit_amp_dated_pairs(clean)
        assert (evaluation.fit_amplitude_forward_residuals(with_dup)
                == evaluation.fit_amplitude_forward_residuals(clean))
        pairs = evaluation._fit_amp_dated_pairs(with_dup)
        assert len(pairs) == len(set(d for d, _, _ in pairs)) == 12

    def test_shadowed_same_date_record_cannot_poison_beta(self):
        """同日被覆盖的那条即使是毒值,也不得影响任何一天的 β。"""
        normal = _fit_rows(n=12)
        poisoned = normal[:-1] + [{**normal[-1], "est": 500.0}, normal[-1]]
        assert evaluation.fit_amplitude_beta(poisoned) == pytest.approx(
            evaluation.fit_amplitude_beta(normal), abs=1e-9)
        assert (evaluation.fit_amplitude_forward_residuals(poisoned)
                == evaluation.fit_amplitude_forward_residuals(normal))

    def test_missing_date_is_dropped_not_treated_as_oldest(self):
        rows = _fit_rows(n=12)
        rows.insert(0, {"est": 99.0, "official": 1.0})   # 无 date 的脏记录
        rows.insert(0, {"date": "  ", "est": -99.0, "official": 1.0})
        pairs = evaluation._fit_amp_dated_pairs(rows)
        assert all(d.strip() for d, _, _ in pairs), "缺 date 必须丢弃"
        assert 99.0 not in [e for _, e, _ in pairs]
        assert evaluation.fit_amplitude_beta(rows) == pytest.approx(0.9, abs=1e-4)

    def test_window_counts_unique_dates(self):
        rows = _fit_rows(n=12)
        rows += [dict(r) for r in rows[-3:]]     # 3 天各重复一次
        out = evaluation.fit_amplitude_forward_residuals(rows)
        assert len(out) == len(set(d for d, _ in out)), "窗口内不得出现重复日期"


def _calibrated_carry(today, *, calibrated=True):
    """今晨冻结的隔夜 carry 快照(海外路径)。"""
    return {
        "date": today,
        "est_rate": 0.45, "est_rate_raw": 0.5, "error_offset": 0.0,
        "est_source": "拟合(海外)",
        "display_source": "拟合·校准(海外)" if calibrated else "拟合(海外)",
        "display_policy_version": _DISPLAY_POLICY_VERSION,
        "fit_amp_beta": 0.9 if calibrated else None,
        "fit_amp_mae": 0.1 if calibrated else None,
        "fit_amp_n": 10 if calibrated else 0,
        "est_time": "2026-07-29 09:30", "effective_date": "20260729",
        "band": 0.2, "band_src": "fit_amp_resid", "band_n": 10,
        "est_rate_low": 0.25, "est_rate_high": 0.65,
        "fx_pp": 0.0, "fx_pair": None,
        "confidence": "medium", "confidence_reason": "carry",
        "confidence_raw": "medium", "error_history_n": 10,
        "anomaly": False, "candidates": [],
    }


def _run_carry(eng, cache, code):
    from unittest.mock import patch
    from core.engine.monitor import today_bjt
    today = today_bjt().strftime("%Y%m%d")
    cache[code]["intraday_carry"] = _calibrated_carry(today)
    with patch.object(eng, "_anchor_traded_today", return_value=True), \
         patch.object(eng, "_detect_overseas", return_value=True), \
         patch.object(eng, "_us_has_today_quote", return_value=True), \
         patch.object(eng, "_us_in_session", return_value=False), \
         patch.object(LiveMonitorEngine, "_is_overnight_carry_window", return_value=True):
        return eng.estimate_one(
            code, "海外联接", cache, prices=PRICES, bond_avg={}, max_price_date="20260511", is_overseas_keys=set(),
            has_position=True, fx_rates={})


class TestCarryKillSwitch:
    """carry 跨重启保留 —— 回放必须重新校验开关与白名单,否则 kill-switch 形同虚设。"""

    def test_carry_replays_calibration_when_enabled(self):
        eng = LiveMonitorEngine()
        vr = _run_carry(eng, _cache(WL_CODE), WL_CODE)
        assert vr.est_source == "拟合·校准(海外)"
        assert vr.fit_amp_beta == pytest.approx(0.9)
        assert vr.est_rate == pytest.approx(0.45)

    def test_env_kill_switch_also_kills_carry(self, monkeypatch):
        # 修复前:开关已关、fit_amp_enabled() 为 False,carry 仍原样回放
        # 「拟合·校准(海外) β=0.9」—— 改 env + 重启也退不出去。
        monkeypatch.setenv("FC_FIT_AMP", "0")
        eng = LiveMonitorEngine()
        vr = _run_carry(eng, _cache(WL_CODE), WL_CODE)
        assert "校准" not in vr.est_source, "关开关后校准 carry 必须整段不用"
        assert vr.fit_amp_beta is None
        assert vr.est_rate != pytest.approx(0.45), "应回落本轮实时路径,而非冻结值"

    def test_delisting_from_whitelist_also_kills_carry(self):
        eng = LiveMonitorEngine()
        vr = _run_carry(eng, _cache(OTHER_CODE), OTHER_CODE)
        assert "校准" not in vr.est_source
        assert vr.fit_amp_beta is None

    @pytest.mark.parametrize("dirty", [
        {"a": 1}, ["拟合·校准(海外)"], 123, "", None, "__missing__",
        # Review R3 P1:类型合法、语义非法 —— 未知串 / 漏「·」/ 后缀不齐 / 配错 raw 族的校准标签
        "corrupt", "拟合校准(海外)", "拟合·校准", "持仓穿透·校准(海外)", "实时(海外)",
    ])
    @pytest.mark.parametrize("switch_on", [False, True])
    def test_dirty_display_source_cannot_bypass_kill_switch(self, monkeypatch, dirty, switch_on):
        # Review R2 P1:校准 carry 的 display_source 被污染(dict / list / 数值 / 空 / 缺键)时,
        # `str(dict)` 无「拟合·校准」前缀曾绕过 FC_FIT_AMP=0 —— 数值仍是校准值 0.45、标签却回落原始
        # 「拟合(海外)」、β=0.9 照旧。R3 P1:"corrupt" / "拟合校准(海外)" 这类非空串同样绕过,还把脏串
        # 直接对外展示。来源身份不可证明 → 整份 carry 不回放并从运行态移除,开关开着也一样。
        from unittest.mock import patch
        from core.engine.monitor import today_bjt
        monkeypatch.setenv("FC_FIT_AMP", "1" if switch_on else "0")
        eng = LiveMonitorEngine()
        cache = _cache(WL_CODE)
        carry = _calibrated_carry(today_bjt().strftime("%Y%m%d"))
        if dirty == "__missing__":
            carry.pop("display_source")
        else:
            carry["display_source"] = dirty
        cache[WL_CODE]["intraday_carry"] = carry
        with patch.object(eng, "_anchor_traded_today", return_value=True), \
             patch.object(eng, "_detect_overseas", return_value=True), \
             patch.object(eng, "_us_has_today_quote", return_value=True), \
             patch.object(eng, "_us_in_session", return_value=False), \
             patch.object(LiveMonitorEngine, "_is_overnight_carry_window", return_value=True):
            vr = eng.estimate_one(
                WL_CODE, "海外联接", cache, prices=PRICES, bond_avg={}, max_price_date="20260511", is_overseas_keys=set(),
                has_position=True, fx_rates={})
        assert vr.est_rate != pytest.approx(0.45), "脏身份的校准值不得回放"
        assert "intraday_carry" not in cache[WL_CODE]
        assert vr.est_source in ("拟合(海外)", "拟合·校准(海外)")            # 脏串绝不对外展示
        if not switch_on:
            assert "校准" not in vr.est_source and vr.fit_amp_beta is None

    def test_unknown_raw_source_label_is_not_replayed(self, monkeypatch):
        # Review R3 P1:est_source 不在 raw 词表(自洽的 "corrupt"/"corrupt" 也一样)→ 不可回放
        from unittest.mock import patch
        from core.engine.monitor import today_bjt
        monkeypatch.setenv("FC_FIT_AMP", "0")
        for est, disp in (("corrupt", "corrupt"), ("拟合校准(海外)", "拟合校准(海外)"), ("官方", "官方")):
            eng = LiveMonitorEngine()
            cache = _cache(WL_CODE)
            carry = _calibrated_carry(today_bjt().strftime("%Y%m%d"))
            carry["est_source"], carry["display_source"] = est, disp
            cache[WL_CODE]["intraday_carry"] = carry
            with patch.object(eng, "_anchor_traded_today", return_value=True), \
                 patch.object(eng, "_detect_overseas", return_value=True), \
                 patch.object(eng, "_us_has_today_quote", return_value=True), \
                 patch.object(eng, "_us_in_session", return_value=False), \
                 patch.object(LiveMonitorEngine, "_is_overnight_carry_window", return_value=True):
                vr = eng.estimate_one(
                    WL_CODE, "海外联接", cache, prices=PRICES, bond_avg={}, max_price_date="20260511", is_overseas_keys=set(),
                    has_position=True, fx_rates={})
            assert vr.est_rate != pytest.approx(0.45), (est, disp)
            assert vr.est_source == "拟合(海外)" and vr.fit_amp_beta is None, (est, disp)
            assert "intraday_carry" not in cache[WL_CODE], (est, disp)


class TestWhitelistMembership:


    def test_v1935_roster_locked(self):
        from core.engine.monitor import _FIT_AMP_CODES
        assert _FIT_AMP_CODES == frozenset({"160422", "011608", "160119", "009860"})
        assert "006809" not in _FIT_AMP_CODES and "217002" not in _FIT_AMP_CODES
