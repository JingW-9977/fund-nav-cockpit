'scripts/replay_factor_pool.py 单测 —— Phase A 回放的纯计算层。'
import importlib.util
import http.client
import urllib.error
from datetime import date, timedelta
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "replay_factor_pool",
    Path(__file__).resolve().parents[1] / "scripts" / "replay_factor_pool.py",
)
rfp = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(rfp)


class TestNavRecordsClean:
    """分页合并后的原始 records:乱序、跨页同日重复、空涨幅都要清干净。"""

    def test_unordered_dedup_and_blank(self):
        records = [
            {"FSRQ": "2026-07-03", "JZZZL": "1.5"},
            {"FSRQ": "2026-07-01", "JZZZL": "--"},        # 空涨幅剔除
            {"FSRQ": "2026-07-02", "JZZZL": "0.8"},
            {"FSRQ": "2026-07-02", "JZZZL": "0.9"},        # 跨页重复:保留后出现者
            {"FSRQ": "2026-07-04", "JZZZL": ""},
            {"FSRQ": None, "JZZZL": "1.0"},
            "not-a-dict",
        ]
        assert rfp.nav_records_to_series(records) == [
            ("2026-07-02", 0.9), ("2026-07-03", 1.5)]

    def test_empty(self):
        assert rfp.nav_records_to_series(None) == []
        assert rfp.nav_records_to_series([]) == []


class TestParseSinaFx:
    def test_parse_and_skip_dirty_rows(self):
        payload = ('/*<script>*/\nvar_t("2026-07-21,6.10,6.05,6.12,6.08,|'
                   '2026-07-22,6.08,6.02,6.09,abc,|short,row|'
                   '2026-07-23,6.05,6.01,6.07,6.03,")')
        assert rfp.parse_sina_fx(payload) == [
            ("2026-07-21", 6.08), ("2026-07-23", 6.03)]

    def test_malformed_payload(self):
        assert rfp.parse_sina_fx("garbage") == []


class TestAlign:
    """窗口复利契约:相邻净值日之间全部 session 复利,窗口两两不相交。"""

    NAV = [("2026-07-01", 1.0), ("2026-07-02", 2.0), ("2026-07-06", 3.0)]
    FACTOR = {"2026-06-30": 0.5, "2026-07-01": 1.1, "2026-07-03": 2.2}

    def test_same_windows(self):
        # 07-02 窗口 (07-01,07-02] 无 session → 弃;07-06 窗口 (07-02,07-06] = {07-03}
        pairs = rfp.align(self.NAV, self.FACTOR, "same")
        assert [(d, y) for d, y, _ in pairs] == [("2026-07-06", 3.0)]
        assert pairs[0][2] == pytest.approx(2.2)

    def test_next_windows_partition_no_reuse(self):
        # 07-02 ← [07-01,07-02) = {07-01};07-06 ← [07-02,07-06) = {07-03};无同场复用
        pairs = rfp.align(self.NAV, self.FACTOR, "next")
        assert [(d, y) for d, y, _ in pairs] == [("2026-07-02", 2.0), ("2026-07-06", 3.0)]
        assert [f for _, _, f in pairs] == [pytest.approx(1.1), pytest.approx(2.2)]

    def test_same_compounds_holiday_sessions(self):
        """长假窗口:多场 session 必须复利合成,不许只取一根。"""
        nav = [("2026-04-30", 0.1), ("2026-05-06", 0.2)]
        factor = {"2026-04-30": 0.3, "2026-05-01": 1.0,
                  "2026-05-02": 2.0, "2026-05-05": -1.0}
        pairs = rfp.align(nav, factor, "same")
        assert len(pairs) == 1
        d, _, f = pairs[0]
        assert d == "2026-05-06"
        assert f == pytest.approx((1.01 * 1.02 * 0.99 - 1) * 100)

    def test_skip_window_before_factor_coverage(self):
        """窗口前界早于因子覆盖起点 → 弃,防止把因子全史复利进单个净值日。"""
        nav = [("2026-06-01", 1.0), ("2026-07-01", 2.0)]
        assert rfp.align(nav, {"2026-06-30": 1.0}, "same") == []

    def test_first_nav_has_no_window(self):
        assert rfp.align([("2026-07-01", 1.0)], self.FACTOR, "same") == []
        assert rfp.align([("2026-07-01", 1.0)], self.FACTOR, "next") == []

    def test_empty_factor(self):
        assert rfp.align(self.NAV, {}, "same") == []

    def test_unknown_mode(self):
        with pytest.raises(ValueError):
            rfp.align(self.NAV, self.FACTOR, "both")


class TestCommonPairs:
    def test_intersection_across_factors(self):
        nav = [("2026-07-01", 1.0), ("2026-07-02", 2.0), ("2026-07-03", 3.0)]
        cny = {
            "a": {"2026-07-01": 0.1, "2026-07-02": 0.2, "2026-07-03": 0.3},
            "b": {"2026-07-01": 1.1, "2026-07-03": 1.3},   # b 缺 07-02 session
        }
        pair_map = rfp.build_common_pairs(nav, cny, "same")
        # a 可配 {07-02,07-03},b 只有 {07-03} → 交集 {07-03},两因子同窗
        assert [p[0] for p in pair_map["a"]] == ["2026-07-03"]
        assert [p[0] for p in pair_map["b"]] == ["2026-07-03"]
        assert pair_map["a"][0][2] == pytest.approx(0.3)
        assert pair_map["b"][0][2] == pytest.approx(1.3)


class TestCnyReturns:
    def test_multiplicative_compound(self):
        out = rfp.cny_returns({"2026-07-01": 2.0}, {"2026-07-01": 1.0})
        assert out["2026-07-01"] == pytest.approx(((1.02 * 1.01) - 1) * 100)

    def test_missing_fx_day_is_zero(self):
        out = rfp.cny_returns({"2026-07-01": 2.0}, {"2026-06-30": 1.0})
        assert out["2026-07-01"] == pytest.approx(2.0)

    def test_no_fx_passthrough(self):
        assert rfp.cny_returns({"d": 1.5}, None) == {"d": 1.5}


class TestRollingBeta:
    PAIRS = [(f"2026-07-{i:02d}", 2.0 * i, 1.0 * i) for i in range(1, 11)]

    def test_min_samples_gate(self):
        raw, shrunk = rfp.rolling_beta(self.PAIRS, 3, 10, 5, 0.5)
        assert raw is None and shrunk is None

    def test_beta_and_shrink(self):
        raw, shrunk = rfp.rolling_beta(self.PAIRS, 8, 10, 5, 0.5)
        assert raw == pytest.approx(2.0)
        assert shrunk == pytest.approx(1.5)          # 1 + 0.5·(2−1)

    def test_clamp(self):
        pairs = [(f"d{i}", 100.0 * i, 1.0 * i) for i in range(1, 8)]
        raw, _ = rfp.rolling_beta(pairs, 7, 10, 5, 0.5)
        assert raw == rfp.BETA_CLAMP[1]
        pairs_neg = [(f"d{i}", -1.0 * i, 1.0 * i) for i in range(1, 8)]
        assert rfp.rolling_beta(pairs_neg, 7, 10, 5, 0.5) == (None, None)


class TestCappedWeights:
    def test_nonneg_sum1_cap(self):
        w = rfp.capped_weights({"a": 0.1, "b": 1.0, "c": 5.0}, cap=0.6)
        assert all(v >= 0 for v in w.values())
        assert sum(w.values()) == pytest.approx(1.0)
        assert max(w.values()) <= 0.6 + 1e-9
        assert w["a"] == pytest.approx(0.6)          # 最优因子被 cap 截住

    def test_infeasible_cap_falls_back_equal(self):
        w = rfp.capped_weights({"a": 0.1, "b": 0.2}, cap=0.3)
        assert w == {"a": 0.5, "b": 0.5}


class TestNoFutureLeakage:
    """核心纪律:改动 i 之后的样本,不得影响 i 及之前的任何前向输出。"""

    @staticmethod
    def _pairs(mut_tail=False):
        base = []
        for i in range(1, 21):
            x = (-1) ** i * (1.0 + i * 0.1)
            y = x * 1.2 + 0.05
            base.append((f"2026-06-{i:02d}", y, x))
        if mut_tail:
            base[-5:] = [(d, y * 10, x * -3) for d, y, x in base[-5:]]
        return base

    def test_forward_outputs_unchanged_before_mutation(self):
        pm_a = {"f1": self._pairs(), "f2": [(d, y, x * 0.5) for d, y, x in self._pairs()]}
        pm_b = {"f1": self._pairs(mut_tail=True),
                "f2": [(d, y, x * 0.5) for d, y, x in self._pairs(mut_tail=True)]}
        err_a, det_a = rfp.forward_replay(pm_a, window=10, min_samples=5, lam=0.5, cap=0.6)
        err_b, det_b = rfp.forward_replay(pm_b, window=10, min_samples=5, lam=0.5, cap=0.6)
        cutoff = "2026-06-16"                        # 突变起点(含)之前的日期必须逐条一致
        for strategy in err_a:
            a = [(d, e) for d, e in err_a[strategy] if d < cutoff]
            b = [(d, e) for d, e in err_b[strategy] if d < cutoff]
            assert a == b, f"{strategy} 泄漏了未来样本"
        assert ([x for x in det_a if x["date"] < cutoff]
                == [x for x in det_b if x["date"] < cutoff])

    def test_beta_only_uses_history(self):
        pairs = self._pairs()
        before = rfp.rolling_beta(pairs, 10, 10, 5, 0.5)
        mutated = pairs[:10] + [(d, y * 100, x) for d, y, x in pairs[10:]]
        assert rfp.rolling_beta(mutated, 10, 10, 5, 0.5) == before


class TestDataGuards:
    """codex P1:数据源失败必须显式报错(DataSourceError → main 非零退出),不许静默降级。"""

    def test_min_points(self):
        rfp.validate_points("x", list(range(5)), 5)
        with pytest.raises(rfp.DataSourceError):
            rfp.validate_points("x", list(range(4)), 5)

    def test_fresh(self):
        rfp.validate_fresh("x", ["2026-07-20", "2026-07-21"], "2026-07-15")
        with pytest.raises(rfp.DataSourceError):
            rfp.validate_fresh("x", ["2026-07-01"], "2026-07-15")
        with pytest.raises(rfp.DataSourceError):
            rfp.validate_fresh("x", [], "2026-07-15")

    def test_nav_gap(self):
        ok = ["2026-07-01", "2026-07-10", "2026-07-20"]
        rfp.validate_max_gap("x", ok, 20)
        with pytest.raises(rfp.DataSourceError):
            rfp.validate_max_gap("x", ["2026-06-01", "2026-07-01"], 20)

    def test_nav_gap_tail_scope(self):
        """断档检查只看最近 tail 条:远古大缺口(停牌)不误伤。

        v1.9.23 P2#6:原用例只有"调用不抛"一行,零断言 —— 若哪天 `tail` 被忽略、
        或整条校验被改成 no-op,它照样绿。补上同数据的**正对照**:不给 tail 时那段
        远古缺口必须真的抛,证明"没抛"是 tail 起了作用,不是校验本身失效了。
        """
        dates = ["2020-01-01", "2020-06-01", "2026-07-01", "2026-07-02", "2026-07-03"]
        rfp.validate_max_gap("x", dates, 20, tail=3)
        with pytest.raises(rfp.DataSourceError):
            rfp.validate_max_gap("x", dates, 20)

    def test_fx_missing_stats(self):
        idx = {"2026-07-01": 1.0, "2026-07-02": 2.0}
        assert rfp.fx_missing_stats(idx, {"2026-07-01": 0.1}) == (1, 2)
        assert rfp.fx_missing_stats(idx, None) == (0, 2)
        assert rfp.fx_missing_stats({}, {"2026-07-01": 0.1}) == (0, 0)


class TestMinCommonGate:
    """codex round-2 窄缝:官净只残取最新两页(连续 + 新鲜 + 无断档)时,三闸全过但
    共同回放日塌缩到 ~39 —— 必须在对齐产出后由 MIN_COMMON_POINTS 拦下。"""

    @staticmethod
    def _fixture():
        base = date(2026, 1, 1)
        dates = [(base + timedelta(days=i)).isoformat() for i in range(200)]
        factor_cny = {"f1": {d: 1.0 for d in dates}}
        nav = [(d, 1.2) for d in dates[-41:]]        # 仅"最新两页"量级的连续残史
        return factor_cny, nav

    def test_partial_recent_nav_rejected(self):
        factor_cny, nav = self._fixture()
        # 三闸(点数≥40、新鲜、无断档)对该残史全部无感 —— 共同样本门必须兜住
        rfp.validate_points("官净 x", nav, 40)
        rfp.validate_fresh("官净 x", [d for d, _ in nav], "2026-07-15")  # 末日 07-19,过闸
        rfp.validate_max_gap("官净 x", [d for d, _ in nav], rfp.MAX_NAV_GAP_DAYS)
        with pytest.raises(rfp.DataSourceError):
            rfp.replay_fund("x", nav, factor_cny, window=10,
                            min_samples=5, lam=0.5, cap=0.6)

    def test_explicit_min_common_override_passes(self):
        factor_cny, nav = self._fixture()
        res = rfp.replay_fund("x", nav, factor_cny, window=10,
                              min_samples=5, lam=0.5, cap=0.6, min_common=10)
        assert res["nav_n"] == 41
        assert set(res["alignments"]) == {"same", "next"}


class TestUrlWhitelist:
    """B310 修法:固定 HTTPS 主机、禁重定向，拒答不出网(无网络即可测)。"""

    def test_reject_http_scheme(self):
        with pytest.raises(rfp.DataSourceError):
            rfp._http_text("http://web.ifzq.gtimg.cn/x")

    def test_reject_unknown_host(self):
        with pytest.raises(rfp.DataSourceError):
            rfp._http_text("https://evil.example.com/x")

    def test_factor_and_fx_requests_do_not_follow_redirects(self):
        handler = next(
            item
            for item in rfp._NO_REDIRECT_OPENER.handlers
            if isinstance(item, rfp._NoRedirectHandler)
        )
        assert handler.redirect_request(
            None, None, 302, "Found", {}, "https://web.ifzq.gtimg.cn/next",
        ) is None

    def test_network_failure_is_a_controlled_data_source_error(self, monkeypatch):
        def fail_open(_request, **_kwargs):
            raise urllib.error.URLError(PermissionError("blocked"))

        monkeypatch.setattr(rfp._NO_REDIRECT_OPENER, "open", fail_open)
        with pytest.raises(rfp.DataSourceError, match="公开数据请求失败"):
            rfp._http_text("https://web.ifzq.gtimg.cn/x")

    @pytest.mark.parametrize(
        "read_error",
        [TimeoutError("timed out"), http.client.IncompleteRead(b"partial")],
    )
    def test_response_read_failure_is_controlled(self, monkeypatch, read_error):
        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                raise read_error

        monkeypatch.setattr(
            rfp._NO_REDIRECT_OPENER, "open", lambda _request, **_kwargs: Response(),
        )
        with pytest.raises(rfp.DataSourceError, match="公开数据请求失败"):
            rfp._http_text("https://web.ifzq.gtimg.cn/x")

    @pytest.mark.parametrize("body", ["not-json", "[]"])
    def test_invalid_json_fails_closed(self, monkeypatch, body):
        monkeypatch.setattr(rfp, "_http_text", lambda _url: body)
        with pytest.raises(rfp.DataSourceError, match="JSON"):
            rfp._http_json("https://web.ifzq.gtimg.cn/x")


class TestForwardReplayShape:
    def test_strategies_scored_on_same_window(self):
        pm = {"f1": [(f"d{i:02d}", 1.0 * i, 0.9 * i) for i in range(1, 16)]}
        errors, detail = rfp.forward_replay(pm, window=10, min_samples=5, lam=0.5, cap=0.6)
        n = len(pm["f1"]) - 5                        # 暖机期 = min_samples
        for s in ("dyn_beta1", "dyn_beta_raw", "dyn_beta_shrunk",
                  "mix_beta1", "zero", "fixed_f1"):
            assert len(errors[s]) == n, s
        assert len(detail) == n

    def test_empty_pair_map(self):
        assert rfp.forward_replay({}, 10, 5, 0.5, 0.6) == ({}, [])
