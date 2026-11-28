"""v1.8.0 影子锚锦标赛 monitor 层集成:
- _collect_shadow_candidates:从 peek_all_shadow_candidates 收候选 + BOND 跳过 + 预算截断 + flag/兜底
- _collect_needed_qt_codes:影子 qt 进报价池 + stash 到 cycle
- _shadow_snapshot:对 cycle 候选锚算 would-be fit(domestic 无 FX)+ 缺报价跳过
零新增网络 —— 候选只多塞报价 qt;影子是只读旁路,失败兜底不拖累主估值。
"""
import core.engine.monitor as monitor_mod
from core.engine.monitor import LiveMonitorEngine
from core.valuation import shadow
from tests.valuation_fixtures import fx_at_session
import time


def _eng():
    return LiveMonitorEngine()


def _idx_cache(*codes, anchor="sz399986"):
    return {c: {"strategy": {"algo_id": "INDEX", "anchor": anchor}} for c in codes}


class TestCollectShadowCandidates:
    def test_collects_from_peek(self, monkeypatch):
        monkeypatch.setattr(monitor_mod, "peek_all_shadow_candidates",
                            lambda applied=None: {"A": ["sz399987"], "B": ["sh000905", "sh000300"]})
        cache = {"A": {"strategy": {"algo_id": "INDEX", "anchor": "sz399986"}},
                 "B": {"strategy": {"algo_id": "INDEX", "anchor": "sh000016"}}}
        m = _eng()._collect_shadow_candidates([{"code": "A"}, {"code": "B"}], cache)
        assert m == {"A": ["sz399987"], "B": ["sh000905", "sh000300"]}

    def test_bond_excluded(self, monkeypatch):
        monkeypatch.setattr(monitor_mod, "peek_all_shadow_candidates",
                            lambda applied=None: {"A": ["sz399987"]})
        cache = {"A": {"strategy": {"algo_id": "BOND", "anchor": "sz399986"}}}
        # BOND 不进 held → 不收影子(债基不走指数拟合)
        assert _eng()._collect_shadow_candidates([{"code": "A"}], cache) == {}

    def test_budget_cap(self, monkeypatch):
        monkeypatch.setattr(monitor_mod, "_SHADOW_QT_BUDGET", 4)
        big = {f"F{i}": [f"sz39900{i}", f"sz39910{i}"] for i in range(5)}  # 5 基金 × 2 = 10 qt
        monkeypatch.setattr(monitor_mod, "peek_all_shadow_candidates", lambda applied=None: big)
        cache = _idx_cache(*[f"F{i}" for i in range(5)], anchor="sh000300")
        m = _eng()._collect_shadow_candidates([{"code": f"F{i}"} for i in range(5)], cache)
        assert sum(len(v) for v in m.values()) == 4   # 按 code 序累计到预算上限即截断

    def test_flag_off_returns_empty(self, monkeypatch):
        monkeypatch.setenv("FC_SHADOW_ANCHORS", "0")   # 共享 helper 读 env,写侧整体停
        monkeypatch.setattr(monitor_mod, "peek_all_shadow_candidates",
                            lambda applied=None: {"A": ["sz399987"]})
        assert _eng()._collect_shadow_candidates([{"code": "A"}], _idx_cache("A")) == {}

    def test_peek_failure_swallowed(self, monkeypatch):
        def boom(applied=None):
            raise RuntimeError("disk")
        monkeypatch.setattr(monitor_mod, "peek_all_shadow_candidates", boom)
        # 影子旁路绝不能让主估值挂 → 兜底 {}
        assert _eng()._collect_shadow_candidates([{"code": "A"}], _idx_cache("A")) == {}

    def test_needed_qt_includes_shadow_and_stashes(self, monkeypatch):
        monkeypatch.setattr(monitor_mod, "peek_all_shadow_candidates",
                            lambda applied=None: {"A": ["sz399987"]})
        eng = _eng()
        needed = eng._collect_needed_qt_codes([{"code": "A"}], _idx_cache("A"))
        assert "sz399987" in needed        # 影子 qt 进报价池
        assert "sz399986" in needed        # 应用锚也在
        assert eng._cycle_shadow_map == {"A": ["sz399987"]}   # stash 供 estimate_one 复用

    def test_mirror_candidate_masked(self, monkeypatch):
        # v1.8.6:F10 候选是当前锚同指数跨所镜像(sh000905↔sz399905)→ 屏蔽,不占 budget
        monkeypatch.setattr(monitor_mod, "peek_all_shadow_candidates",
                            lambda applied=None: {"M": ["sz399905"]})
        cache = {"M": {"strategy": {"algo_id": "INDEX", "anchor": "sh000905"}}}
        assert _eng()._collect_shadow_candidates([{"code": "M"}], cache) == {}

    def test_curated_qdii_candidate_merged(self, monkeypatch):
        # v1.8.6 step2:纳指基金 F10 无候选(miss),curated 表补外盘 usIXIC
        monkeypatch.setattr(monitor_mod, "peek_all_shadow_candidates", lambda applied=None: {})
        cache = {"539001": {"strategy": {"algo_id": "INDEX", "anchor": "sh513100"}}}
        assert _eng()._collect_shadow_candidates([{"code": "539001"}], cache) == {"539001": ["usIXIC"]}

    def test_curated_merge_dedups_with_f10(self, monkeypatch):
        # F10 与 curated 同 qt 不重复;非镜像 F10 候选保留 + curated 追加
        monkeypatch.setattr(monitor_mod, "peek_all_shadow_candidates",
                            lambda applied=None: {"050025": ["sz399987"]})
        cache = {"050025": {"strategy": {"algo_id": "INDEX", "anchor": "sh513500"}}}
        m = _eng()._collect_shadow_candidates([{"code": "050025"}], cache)
        assert m == {"050025": ["sz399987", "usINX"]}   # F10 在前、curated 外盘追加

    def test_curated_mirror_of_current_anchor_masked(self, monkeypatch):
        # v1.9.1:主锚已切外盘(usIXIC)后,curated 表同码条目 == 主锚 → 镜像闸滤掉,
        # 影子停摆(不再攒与主路径完全相同的冗余样本、不占 budget)
        monkeypatch.setattr(monitor_mod, "peek_all_shadow_candidates", lambda applied=None: {})
        cache = {"539001": {"strategy": {"algo_id": "INDEX", "anchor": "usIXIC"}}}
        assert _eng()._collect_shadow_candidates([{"code": "539001"}], cache) == {}

    def test_usndx_curated_for_active_qdii_without_switching_main_anchor(self, monkeypatch):
        monkeypatch.setattr(monitor_mod, "peek_all_shadow_candidates", lambda applied=None: {})
        funds = [{"code": code} for code in ("017730", "018229", "270023")]
        cache = {
            "017730": {"strategy": {"algo_id": "INDEX", "anchor": "sh513100"}},
            "018229": {"strategy": {"algo_id": "INDEX", "anchor": "usINX"}},
            "270023": {"strategy": {"algo_id": "INDEX", "anchor": "usINX"}},
        }
        assert _eng()._collect_shadow_candidates(funds, cache) == {
            "017730": ["usNDX"],
            "018229": ["usNDX"],
            "270023": ["usNDX"],
        }


class TestShadowSnapshot:
    def test_computes_fit_for_cycle_candidates(self):
        eng = _eng()
        eng._cycle_shadow_map = {"A": ["sz399987", "sh000300"]}
        # domestic 候选 fit = change_pct(nav_date < p_date 时);fx_rates 给了也不叠(非外盘)
        prices = {"sz399987": {"date": "20260512", "change_pct": 0.42},
                  "sh000300": {"date": "20260512", "change_pct": 0.31}}
        assert eng._shadow_snapshot("A", "20260511", prices, {}) == {"sz399987": 0.42, "sh000300": 0.31}

    def test_domestic_candidate_no_fx_even_with_fx_rates(self):
        # v1.8.6:域内候选 calc_fx_adjustment 返 0 → 即便有 fx_rates 也不叠,行为与 v1.8.0 一致
        eng = _eng()
        eng._cycle_shadow_map = {"A": ["sz399987"]}
        prices = {"sz399987": {"date": "20260512", "change_pct": 0.42}}
        fx = {"USDCNH": {"ts": time.time(), "change_pct": 0.3}}
        assert eng._shadow_snapshot("A", "20260511", prices, fx) == {"sz399987": 0.42}

    def test_overseas_candidate_bakes_in_fx(self):
        # v1.8.6 step2 核心:外盘候选 usIXIC would-be = calc_fit_rate(1.0) + FX(USDCNH 0.2) = 1.2
        # (与主路径纯拟合海外 fit_rate = calc_fit_rate + fx_adj_raw 同口径)
        eng = _eng()
        eng._cycle_shadow_map = {"539001": ["usIXIC"]}
        prices = {"usIXIC": {"date": "20260512", "change_pct": 1.0}}
        fx = {"USDCNH": {"ts": time.time(), "change_pct": 0.2}}
        with fx_at_session(fx, "20260512") as aligned_fx:
            out = eng._shadow_snapshot("539001", "20260511", prices, aligned_fx)
        assert set(out) == {"usIXIC"} and abs(out["usIXIC"] - 1.2) < 1e-9

    def test_usndx_candidate_bakes_in_fx(self):
        eng = _eng()
        eng._cycle_shadow_map = {"018229": ["usNDX"]}
        prices = {"usNDX": {"date": "20260512", "change_pct": 1.0}}
        fx = {"USDCNH": {"ts": time.time(), "change_pct": 0.2}}
        with fx_at_session(fx, "20260512") as aligned_fx:
            out = eng._shadow_snapshot("018229", "20260512", prices, aligned_fx)
        assert set(out) == {"usNDX"} and abs(out["usNDX"] - 1.2) < 1e-9

    def test_overseas_candidate_requires_fx_rates(self):
        # 外币涨幅缺少汇率时不作为人民币影子候选入样。
        eng = _eng()
        eng._cycle_shadow_map = {"539001": ["usIXIC"]}
        prices = {"usIXIC": {"date": "20260512", "change_pct": 1.0}}
        out = eng._shadow_snapshot("539001", "20260511", prices, None)
        assert out == {}

    def test_missing_price_skipped(self):
        eng = _eng()
        eng._cycle_shadow_map = {"A": ["sz399987", "sh000300"]}
        prices = {"sz399987": {"date": "20260512", "change_pct": 0.42}}  # sh000300 无报价
        assert eng._shadow_snapshot("A", "20260511", prices, {}) == {"sz399987": 0.42}

    def test_no_candidates_returns_empty(self):
        eng = _eng()
        eng._cycle_shadow_map = {}
        assert eng._shadow_snapshot("A", "20260511", {}, {}) == {}

    def test_unset_cycle_map_safe(self):
        # estimate_one 未经 _collect_needed_qt_codes 直接调(老测试路径)→ getattr 兜底,不抛
        assert _eng()._shadow_snapshot("A", "20260511", {}, {}) == {}


class TestShadowNeedsFx:
    """v1.8.6 step2:外盘影子候选(_ANCHOR_CURRENCY)在场时必须触发 FX 抓取,
    不依赖某只无关持仓主锚偶然带 FX(codex High 修复)。"""

    def test_true_when_shadow_has_overseas_candidate(self):
        eng = _eng()
        eng._cycle_shadow_map = {"539001": ["usIXIC"]}   # 主锚 sh513100 不带 FX,但候选要 FX
        assert eng._shadow_needs_fx() is True

    def test_false_when_only_domestic_shadow(self):
        eng = _eng()
        eng._cycle_shadow_map = {"A": ["sz399987", "sh000300"]}
        assert eng._shadow_needs_fx() is False

    def test_false_when_empty_or_unset(self):
        eng = _eng()
        eng._cycle_shadow_map = {}
        assert eng._shadow_needs_fx() is False
        assert _eng()._shadow_needs_fx() is False        # 未 set → getattr 兜底,不抛


class TestCuratedQdiiTable:
    def test_nasdaq100_challenger_keeps_incumbent_unchanged(self, monkeypatch):
        # 两只基金仅增加影子；已选主锚仍保留，主锚镜像被过滤。
        import copy
        from core.engine import monitor
        monkeypatch.setattr(monitor.shadow_helper, 'shadow_enabled', lambda: True)
        monkeypatch.setattr(monitor, 'peek_all_shadow_candidates', lambda **kwargs: {})
        cache = {code: {'strategy': {'algo_id': 'INDEX', 'anchor': 'usIXIC'}}
                 for code in ('016452', '160213')}
        before = copy.deepcopy(cache)
        result = _eng()._collect_shadow_candidates([{'code': c} for c in cache], cache)
        assert result == {'016452': ['usNDX'], '160213': ['usNDX']}
        assert cache == before

    def test_known_funds_map_to_overseas_anchors(self):
        from core.valuation import qdii_candidates as qc
        assert qc.curated_qdii_candidates("539001") == ["usIXIC"]
        assert qc.curated_qdii_candidates("050025") == ["usINX"]
        assert qc.curated_qdii_candidates("017730") == ["usNDX"]
        assert qc.curated_qdii_candidates("018229") == ["usNDX"]
        assert qc.curated_qdii_candidates("270023") == ["usNDX"]
        assert qc.curated_qdii_candidates("000000") == []     # 表外基金 → 空

    def test_accessors_return_copies(self):
        from core.valuation import qdii_candidates as qc
        got = qc.curated_qdii_candidates("539001")
        got.append("tampered")
        assert qc.curated_qdii_candidates("539001") == ["usIXIC"]   # 常量不被污染
        allt = qc.all_curated_qdii_candidates()
        allt["539001"].append("x")
        assert qc.curated_qdii_candidates("539001") == ["usIXIC"]


class TestShadowEnabledFlag:
    """codex P2:FC_SHADOW_ANCHORS 总开关(写侧收集影子误差与晋升共用;读侧「值得切到 X」随 v1.12.62 删除)。"""

    def test_default_on(self, monkeypatch):
        monkeypatch.delenv("FC_SHADOW_ANCHORS", raising=False)
        assert shadow.shadow_enabled() is True

    def test_off_when_zero(self, monkeypatch):
        monkeypatch.setenv("FC_SHADOW_ANCHORS", "0")
        assert shadow.shadow_enabled() is False
