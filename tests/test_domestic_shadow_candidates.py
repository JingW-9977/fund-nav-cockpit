"""v1.13.6 境内 curated 影子候选表(core/valuation/domestic_candidates.py)。

- 表本身:005962 / 005207 / 019458 三只 F10 解析 miss 的主动基金补境内 ETF 候选,全为 A 股 domestic qt(无 FX);
- `_collect_shadow_candidates` 并入:顺序、与 F10 / QDII 候选去重、同过镜像闸、同占 `_SHADOW_QT_BUDGET`、
  BOND 排除、`FC_SHADOW_ANCHORS=0` 关闭;
- `_shadow_snapshot`:域内候选 would-be = 报价涨幅、FX 调整为 0,缺报价 / 死报价 / 日期未对齐跳过。
只读旁路,不改主锚、不动 promotion 守卫。
"""
import time

import pytest

import core.engine.monitor as monitor_mod
from core.config import is_domestic_qt
from core.engine.monitor import LiveMonitorEngine
from core.valuation import candidates
from core.valuation import domestic_candidates as dc
from core.valuation import qdii_candidates
from core.valuation.constants import _ANCHOR_CURRENCY
from core.valuation.regions import overseas_qt_codes

AI_005962 = ["sh515880", "sh512760", "sh588200"]
EQUIP_005207 = ["sh515880", "sh588200", "sh512760"]


def _eng():
    return LiveMonitorEngine()


def _cache(**anchors):
    return {code: {"strategy": {"algo_id": "INDEX", "anchor": anchor}} for code, anchor in anchors.items()}


@pytest.fixture
def no_f10(monkeypatch):
    monkeypatch.delenv("FC_SHADOW_ANCHORS", raising=False)
    monkeypatch.setattr(monitor_mod, "peek_all_shadow_candidates", lambda applied=None: {})


class TestDomesticTable:
    def test_known_funds(self):
        assert dc.curated_domestic_candidates("005962") == AI_005962
        assert dc.curated_domestic_candidates("005207") == EQUIP_005207
        assert dc.curated_domestic_candidates("019458") == ["sh562500"]
        assert dc.curated_domestic_candidates("000000") == []
        assert set(dc.all_curated_domestic_candidates()) == {"005962", "005207", "019458"}

    def test_all_candidates_domestic_without_fx(self):
        # 表内全为 A 股 domestic qt:不命中外币锚,也不在海外滞后口径集合里 → 无 FX、日期资格同域内锚。
        overseas = overseas_qt_codes()
        for code, qts in dc.all_curated_domestic_candidates().items():
            assert len(qts) == len(set(qts)), code
            for qt in qts:
                assert is_domestic_qt(qt), qt
                assert qt not in _ANCHOR_CURRENCY, qt
                assert qt not in overseas, qt

    def test_no_overlap_with_qdii_table(self):
        assert not set(dc.all_curated_domestic_candidates()) & set(qdii_candidates.all_curated_qdii_candidates())

    def test_accessors_return_copies(self):
        got = dc.curated_domestic_candidates("005962")
        got.append("tampered")
        assert dc.curated_domestic_candidates("005962") == AI_005962
        allt = dc.all_curated_domestic_candidates()
        allt["005962"].append("x")
        allt["019458"] = []
        assert dc.curated_domestic_candidates("005962") == AI_005962
        assert dc.curated_domestic_candidates("019458") == ["sh562500"]


class TestCollectDomesticCurated:
    def test_005962_gets_three_in_table_order(self, no_f10):
        cache = _cache(**{"005962": "sz399006"})
        assert _eng()._collect_shadow_candidates([{"code": "005962"}], cache) == {"005962": AI_005962}

    def test_current_anchor_entry_masked_by_mirror_gate(self, no_f10):
        cache = _cache(**{"005962": "sh515880"})
        assert _eng()._collect_shadow_candidates([{"code": "005962"}], cache) == {
            "005962": ["sh512760", "sh588200"]}

    def test_019458_empty_when_anchor_already_candidate(self, no_f10):
        cache = _cache(**{"019458": "sh562500"})
        assert _eng()._collect_shadow_candidates([{"code": "019458"}], cache) == {}

    def test_019458_default_anchor_gets_candidate(self, no_f10):
        cache = _cache(**{"019458": "sh000300"})
        assert _eng()._collect_shadow_candidates([{"code": "019458"}], cache) == {"019458": ["sh562500"]}

    def test_dedups_with_f10_candidates(self, monkeypatch):
        monkeypatch.delenv("FC_SHADOW_ANCHORS", raising=False)
        monkeypatch.setattr(monitor_mod, "peek_all_shadow_candidates",
                            lambda applied=None: {"005962": ["sh515880", "sz399987"]})
        cache = _cache(**{"005962": "sz399006"})
        got = _eng()._collect_shadow_candidates([{"code": "005962"}], cache)
        # F10 在前保持原序;curated 已在 F10 中的 sh515880 不重复,其余按表序追加。
        assert got == {"005962": ["sh515880", "sz399987", "sh512760", "sh588200"]}

    def test_dedups_with_qdii_candidates(self, monkeypatch, no_f10):
        monkeypatch.setattr(monitor_mod.qdii_candidates, "curated_qdii_candidates",
                            lambda code: ["sh512760"] if code == "005962" else [])
        cache = _cache(**{"005962": "sz399006"})
        assert _eng()._collect_shadow_candidates([{"code": "005962"}], cache) == {
            "005962": ["sh512760", "sh515880", "sh588200"]}

    def test_domestic_curated_counts_toward_budget(self, monkeypatch):
        # code 序:000001(F10 两个)→ 005207(curated 三个,剩 2 个名额)→ 005962 无名额截断。
        monkeypatch.delenv("FC_SHADOW_ANCHORS", raising=False)
        monkeypatch.setattr(monitor_mod, "_SHADOW_QT_BUDGET", 4)
        monkeypatch.setattr(monitor_mod, "peek_all_shadow_candidates",
                            lambda applied=None: {"000001": ["sz399987", "sh000905"]})
        cache = _cache(**{"000001": "sh000300", "005207": "sh000688", "005962": "sz399006"})
        funds = [{"code": c} for c in ("005962", "005207", "000001")]
        got = _eng()._collect_shadow_candidates(funds, cache)
        assert got == {"000001": ["sz399987", "sh000905"], "005207": ["sh515880", "sh588200"]}
        assert sum(len(v) for v in got.values()) == 4

    def test_domestic_only_budget_truncation(self, monkeypatch, no_f10):
        monkeypatch.setattr(monitor_mod, "_SHADOW_QT_BUDGET", 5)
        cache = _cache(**{"005207": "sh000688", "005962": "sz399006", "019458": "sh000300"})
        funds = [{"code": c} for c in cache]
        got = _eng()._collect_shadow_candidates(funds, cache)
        assert got == {"005207": EQUIP_005207, "005962": ["sh515880", "sh512760"]}
        assert "019458" not in got

    def test_flag_off_returns_empty(self, monkeypatch):
        monkeypatch.setenv("FC_SHADOW_ANCHORS", "0")
        monkeypatch.setattr(monitor_mod, "peek_all_shadow_candidates", lambda applied=None: {})
        cache = _cache(**{"005962": "sz399006", "019458": "sh000300"})
        assert _eng()._collect_shadow_candidates([{"code": "005962"}, {"code": "019458"}], cache) == {}

    def test_bond_excluded(self, no_f10):
        cache = {"005962": {"strategy": {"algo_id": "BOND", "anchor": "sz399006"}}}
        assert _eng()._collect_shadow_candidates([{"code": "005962"}], cache) == {}

    def test_needed_qt_includes_domestic_curated(self, no_f10):
        eng = _eng()
        needed = eng._collect_needed_qt_codes([{"code": "005962"}], _cache(**{"005962": "sz399006"}))
        assert set(AI_005962) <= set(needed)
        assert eng._cycle_shadow_map == {"005962": AI_005962}
        assert eng._shadow_needs_fx() is False

    def test_collect_does_not_mutate_cache(self, no_f10):
        import copy
        cache = _cache(**{"005962": "sz399006", "019458": "sh000300"})
        before = copy.deepcopy(cache)
        _eng()._collect_shadow_candidates([{"code": "005962"}, {"code": "019458"}], cache)
        assert cache == before


class TestDomesticShadowSnapshot:
    NAV_DATE = "20261030"

    def _live(self, pct, date="20261102", volume=123456):
        return {"date": date, "time": "1500", "change_pct": pct, "volume": volume}

    def test_live_quotes_give_would_be_rate_without_fx(self):
        eng = _eng()
        eng._cycle_shadow_map = {"005962": list(AI_005962)}
        prices = {"sh515880": self._live(1.25), "sh512760": self._live(-0.5)}   # sh588200 缺报价
        fx = {"USDCNH": {"ts": time.time(), "change_pct": 0.3}}
        out = eng._shadow_snapshot("005962", self.NAV_DATE, prices, fx)
        assert out == {"sh515880": 1.25, "sh512760": -0.5}

    def test_fx_adjustment_is_zero_for_domestic_candidates(self):
        prices = {qt: self._live(0.8) for qt in AI_005962}
        fx = {"USDCNH": {"ts": time.time(), "change_pct": 0.3}, "USDCNY": {"ts": time.time(), "change_pct": 0.3}}
        for qt in AI_005962:
            strat = {"algo_id": "INDEX", "anchor": qt}
            assert candidates.calc_fx_adjustment(strat, self.NAV_DATE, prices, fx) == (0.0, None)

    def test_dead_or_stale_or_missing_quotes_skipped(self):
        eng = _eng()
        eng._cycle_shadow_map = {"005207": list(EQUIP_005207)}
        prices = {
            "sh515880": self._live(0.7, volume=0),            # 死报价 / 未成交占位 → 活性闸拦
            "sh588200": self._live(0.9, date=self.NAV_DATE),  # 报价日 == 净值日:域内要求 nav_date < p_date
        }                                                     # sh512760 缺报价
        assert eng._shadow_snapshot("005207", self.NAV_DATE, prices, {}) == {}
