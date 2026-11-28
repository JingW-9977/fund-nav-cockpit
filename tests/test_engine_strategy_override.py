"""v1.6.32:全局 anchor_overrides 显式手动锚覆盖名称自动检测 + 换 anchor 清误差表。

锁住契约(v1.9.0 起显式手动锚真源 = 全局 anchor_overrides 表,funds item 的 strategy 字段被忽略):
1. 冷启动(cache 无 strategy):全局 anchor_overrides 显式 anchor 优先(无效则回退名称自动检测);
   无显式 anchor 时行为与历史完全一致(get_basic_strategy 关键字检测)。
2. 已有 strategy:仅当显式 anchor **有效**且与 cache 现值**不同**才覆盖;覆盖 = 非等价变更,
   级联清 actual/deviation + 显式清 error_history/candidate_errors/error_offset/pending_estimates。
3. 守门:无显式 anchor 一律不动 cache;显式 anchor 与现值相同 → 幂等(不刷 ts、不清表);
   显式 anchor 无效在已有 strategy 时保持现状、在冷启动时回退自动检测;strategy 字段畸形安全降级。
4. 写入 cache 的 strategy 必带 algo_id + desc(desc 是 estimate_one 末尾的硬 key strat["desc"])。
"""
import json

import pytest

from core import anchor_overrides
from core.engine.monitor import LiveMonitorEngine

HSTECH_NAME = "华安恒生科技ETF发起式联接(QDII)A"
# 换 anchor 须清的"旧 anchor 派生累积":误差四表 + 当日快照两表(intraday_carry/pnl_snapshot)。
_ERR_TABLES = ("error_history", "candidate_errors", "error_offset", "pending_estimates",
               "intraday_pnl_snapshot", "intraday_carry")


def _eng():
    return LiveMonitorEngine()


@pytest.fixture
def override_table(monkeypatch):
    """v1.9.0:显式手动锚注入通道 = 全局 anchor_overrides 表(monkeypatch 成内存表)。"""
    table = {}
    monkeypatch.setattr(anchor_overrides, "load_overrides", lambda: table)
    return table


def _entry_with_samples(anchor, desc, ts=12345.0):
    """已积累误差样本 + actual/deviation 的 cache entry(用于验证换 anchor 是否清表)。"""
    return {
        "strategy": {"algo_id": "INDEX", "anchor": anchor, "desc": desc},
        "strategy_ts": ts,
        "error_history": [{"date": "2026-05-28", "diff": 0.5}],
        "candidate_errors": {"fit": [{"date": "2026-05-28", "diff": 0.5}]},
        "error_offset": 0.3,
        "pending_estimates": {"20260601": {"rate": 1.0}},
        "model_shadow_errors": {"holding_top10": [{"date": "2026-05-28", "diff": 0.2}]},
        "intraday_pnl_snapshot": {"date": "20260602", "est_rate": 0.5},
        "intraday_carry": {"date": "20260602", "est_rate": 0.5, "est_source": "拟合(海外)"},
        "actual": {"rate": 0.1}, "actual_ts": 100.0,
        "deviation": {"fit_mae": 0.4}, "deviation_ts": 100.0,
    }


class TestColdStart:
    @pytest.mark.parametrize("resolved,expected_anchor,expected_source", [
        ({}, "sh000300", "default"),
        ({"888888": {"anchor": "sz399986", "anchor_source": "f10", "desc": "对口指数"}},
         "sz399986", "f10"),
    ])
    def test_restore_auto_sentinel_with_dirty_anchor_rebuilds_once(
            self, override_table, monkeypatch, resolved, expected_anchor, expected_source):
        """恢复自动与非字符串脏锚叠加时，sentinel 只表达模式，不能流入锚解析。

        首轮按自动解析/F10 或可信名称关键字重建并清旧锚样本；第二轮消费同一请求时
        锚保持稳定，首轮后新积累的样本不得再次被清除。
        """
        override_table["888888"] = {
            "anchor": "__restore_auto__", "restore_auto": True, "request_token": "req-dirty",
        }
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved", lambda: resolved)
        entry = _entry_with_samples({"dirty": "anchor"}, "脏锚")
        entry["strategy"]["anchor_source"] = "manual"
        cache = {"888888": entry}

        _eng()._init_strategies([{"code": "888888", "name": "某基金"}], cache)
        strategy = cache["888888"]["strategy"]
        assert strategy["anchor"] == expected_anchor
        assert strategy["anchor_source"] == expected_source
        assert strategy["anchor"] != "__restore_auto__"
        assert "error_history" not in cache["888888"]

        cache["888888"]["error_history"] = [{"date": "2026-09-23", "diff": 0.1}]
        _eng()._init_strategies([{"code": "888888", "name": "某基金"}], cache)
        assert cache["888888"]["strategy"]["anchor"] == expected_anchor
        assert cache["888888"]["error_history"] == [{"date": "2026-09-23", "diff": 0.1}]
        assert cache["888888"]["auto_restore_token"] == "req-dirty"

    def test_restore_auto_exits_manual_on_permanent_resolver_miss(self, override_table, monkeypatch):
        override_table["888888"] = {"anchor": "__restore_auto__", "restore_auto": True, "request_token": "req-1"}
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved", lambda: {})
        cache = {"888888": _entry_with_samples("sz399986", "手动锚")}
        cache["888888"]["strategy"]["anchor_source"] = "manual"

        _eng()._init_strategies([{"code": "888888", "name": "某基金"}], cache)

        assert cache["888888"]["strategy"]["anchor_source"] != "manual"
        assert cache["888888"]["strategy"]["anchor"] == "sh000300"
        assert "error_history" not in cache["888888"]

    def test_restore_auto_does_not_invent_anchor_for_repaired_name(self, override_table, monkeypatch):
        override_table["888888"] = {"anchor": "__restore_auto__", "restore_auto": True, "request_token": "req-1"}
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved", lambda: {})
        cache = {"888888": _entry_with_samples("sz399986", "手动锚")}
        cache["888888"]["strategy"]["anchor_source"] = "manual"

        _eng()._init_strategies([{
            "code": "888888", "name": "888888", "_fc_name_repaired": True,
        }], cache)

        assert "strategy" not in cache["888888"]
        assert "error_history" not in cache["888888"]

    def test_restore_auto_same_anchor_only_changes_provenance(self, override_table, monkeypatch):
        override_table["888888"] = {"anchor": "__restore_auto__", "restore_auto": True, "request_token": "req-1"}
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved", lambda: {
            "888888": {"anchor": "sz399986", "anchor_source": "f10", "desc": "对口指数"},
        })
        entry = _entry_with_samples("sz399986", "手动锚")
        entry["strategy"]["anchor_source"] = "manual"
        entry["strategy"]["tracking"] = "旧手动字段"
        cache = {"888888": entry}

        _eng()._init_strategies([{"code": "888888", "name": "某基金"}], cache)

        assert cache["888888"]["strategy"]["anchor_source"] == "f10"
        assert cache["888888"]["strategy"]["desc"] == "对口指数"
        assert cache["888888"]["strategy"].get("tracking") is None
        assert cache["888888"]["error_history"]

    def test_restore_auto_retries_after_cache_commit_is_discarded(self, override_table, monkeypatch):
        override_table["888888"] = {"anchor": "__restore_auto__", "restore_auto": True, "request_token": "req-1"}
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved", lambda: {})
        persisted = _entry_with_samples("sz399986", "手动锚")
        persisted["strategy"]["anchor_source"] = "manual"

        # 第一轮只改工作副本，模拟后续 CAS 冲突导致整轮结果未提交。
        import copy
        discarded = {"888888": copy.deepcopy(persisted)}
        _eng()._init_strategies([{"code": "888888", "name": "某基金"}], discarded)
        assert persisted["strategy"]["anchor_source"] == "manual"
        assert override_table["888888"]["restore_auto"] is True

        # 下一轮仍能消费持久自动模式并完成恢复。
        cache = {"888888": persisted}
        _eng()._init_strategies([{"code": "888888", "name": "某基金"}], cache)
        assert cache["888888"]["strategy"]["anchor_source"] != "manual"

    def test_consumed_restore_token_does_not_repeat_keyword_fallback(self, override_table, monkeypatch):
        override_table["888888"] = {
            "anchor": "__restore_auto__", "restore_auto": True, "request_token": "req-1",
        }
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved", lambda: {})
        cache = {"888888": _entry_with_samples("sz399986", "手动锚")}
        cache["888888"]["strategy"]["anchor_source"] = "manual"

        _eng()._init_strategies([{"code": "888888", "name": "某基金"}], cache)
        first = dict(cache["888888"]["strategy"])
        first_ts = cache["888888"]["strategy_ts"]
        assert cache["888888"]["auto_restore_token"] == "req-1"

        # 名称规则后来变化也不能重复走 keyword/default；已消费 token 回到普通只升级路径。
        _eng()._init_strategies([{"code": "888888", "name": "某纳斯达克基金"}], cache)
        assert cache["888888"]["strategy"] == first
        assert cache["888888"]["strategy_ts"] == first_ts

        # 后续出现权威 F10 解析仍可按既有自动升级路径迁移。
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved", lambda: {
            "888888": {"anchor": "usIXIC", "anchor_source": "f10", "desc": "纳指跟踪"},
        })
        _eng()._init_strategies([{"code": "888888", "name": "某纳斯达克基金"}], cache)
        assert cache["888888"]["strategy"]["anchor"] == "usIXIC"
        assert cache["888888"]["strategy"]["anchor_source"] == "f10"

    def test_restore_auto_stale_token_is_rejected_before_cache_save(self, monkeypatch):
        from core import config as core_config
        from core.engine import monitor as monitor_mod

        cache = {"888888": {
            "strategy": {"algo_id": "INDEX", "anchor": "sh000300", "desc": "自动"},
            "_restore_auto_token": "old-token",
        }}
        monkeypatch.setattr(monitor_mod, "require_store", lambda store: store)
        monkeypatch.setattr(monitor_mod, "extract_user_fields", lambda _cache: {})
        monkeypatch.setattr(
            anchor_overrides, "get_override",
            lambda _code: {"anchor": "sz399986", "request_token": "new-token"},
        )
        saved = []
        monkeypatch.setattr(monitor_mod, "save_cache", lambda _cache: saved.append(True))

        with pytest.raises(core_config.CacheConflictError):
            _eng()._save_cache_scrubbed(cache, object())
        assert saved == []

    def test_restore_runtime_token_is_not_persisted(self, monkeypatch):
        from core.engine import monitor as monitor_mod

        cache = {"888888": {
            "strategy": {"algo_id": "INDEX", "anchor": "sh000300", "desc": "自动"},
            "_restore_auto_token": "req-1",
        }}
        monkeypatch.setattr(monitor_mod, "require_store", lambda store: store)
        monkeypatch.setattr(monitor_mod, "extract_user_fields", lambda _cache: {})
        monkeypatch.setattr(monitor_mod, "overlay_user_cache", lambda *_args: None)
        monkeypatch.setattr(
            anchor_overrides, "get_override",
            lambda _code: {"anchor": "__restore_auto__", "restore_auto": True,
                           "request_token": "req-1"},
        )
        saved = []
        monkeypatch.setattr(
            monitor_mod, "save_cache",
            lambda view: saved.append("_restore_auto_token" in view["888888"]),
        )

        _eng()._save_cache_scrubbed(cache, object())
        assert saved == [False]
        assert cache["888888"]["_restore_auto_token"] == "req-1"

    def test_explicit_anchor_overrides_autodetect(self, override_table):
        c = {}
        override_table["015282"] = {"anchor": "hkHSTECH"}
        _eng()._init_strategies([{"code": "015282", "name": HSTECH_NAME}], c)
        strat = c["015282"]["strategy"]
        assert strat["anchor"] == "hkHSTECH"
        assert strat["algo_id"] == "INDEX"
        assert strat["desc"]  # 非空,防 estimate_one strat["desc"] KeyError
        assert "strategy_ts" in c["015282"]

    def test_no_strategy_falls_back_to_autodetect(self):
        # 对照:不填 strategy → 名称关键字检测,"恒生科技"被关键字"恒生"配成 hkHSI(现状 bug,正是要改的)
        c = {}
        _eng()._init_strategies([{"code": "015282", "name": HSTECH_NAME}], c)
        assert c["015282"]["strategy"]["anchor"] == "hkHSI"

    def test_invalid_explicit_anchor_falls_back(self, override_table):
        c = {}
        override_table["015282"] = {"anchor": "bogusXYZ"}
        _eng()._init_strategies([{"code": "015282", "name": HSTECH_NAME}], c)
        assert c["015282"]["strategy"]["anchor"] == "hkHSI"  # 回退自动检测

    def test_explicit_desc_preserved(self, override_table):
        c = {}
        override_table["015282"] = {"anchor": "hkHSTECH", "desc": "自定义文案"}
        _eng()._init_strategies([{"code": "015282", "name": HSTECH_NAME}], c)
        assert c["015282"]["strategy"]["desc"] == "自定义文案"


class TestAnchorChangeInvalidation:
    def test_change_from_default_adopts_override_desc(self, override_table):
        """v1.12.25 计划文件:override 自带 desc 时，默认锚换到未登记 `_ANCHOR_DESC` 的新锚直接采用它
        (不落「sz159999 拟合」兜底串),换锚清表语义不变。"""
        entry = _entry_with_samples("sh000300", "沪深300拟合", ts=1.0)
        entry["strategy"].update({"algo_id": "BASIC", "anchor_source": "default"})
        c = {"015282": entry}
        override_table["015282"] = {"anchor": "sz159999", "desc": "中证某主题ETF跟踪"}
        assert "sz159999" not in LiveMonitorEngine._ANCHOR_DESC
        _eng()._init_strategies([{"code": "015282", "name": HSTECH_NAME}], c)
        strat = c["015282"]["strategy"]
        assert (strat["anchor"], strat["anchor_source"], strat["desc"]) == ("sz159999", "manual", "中证某主题ETF跟踪")
        assert "error_history" not in c["015282"]

    def test_change_overrides_and_clears_all_tables(self, override_table):
        c = {"015282": _entry_with_samples("hkHSI", "港股跟踪", ts=1.0)}
        override_table["015282"] = {"anchor": "hkHSTECH"}
        _eng()._init_strategies([{"code": "015282", "name": HSTECH_NAME}], c)
        ent = c["015282"]
        assert ent["strategy"]["anchor"] == "hkHSTECH"
        assert ent["strategy"]["desc"] == "恒生科技跟踪"
        assert ent["strategy_ts"] != 1.0  # 刷新
        for k in _ERR_TABLES + ("actual", "deviation"):
            assert k not in ent, f"{k} 应被清除(换 anchor=非等价变更)"
        assert ent["model_shadow_errors"]["holding_top10"][0]["diff"] == 0.2

    def test_change_to_sh513100_for_usinx_funds(self, override_table):
        for code, nm in [("014002", "浦银安盛全球智能科技(QDII)C"),
                         ("017730", "嘉实全球产业升级股票发起式(QDII)A")]:
            c = {code: _entry_with_samples("usINX", "全球QDII(标普近似)", ts=1.0)}
            override_table[code] = {"anchor": "sh513100"}
            _eng()._init_strategies([{"code": code, "name": nm}], c)
            assert c[code]["strategy"]["anchor"] == "sh513100"
            assert "error_history" not in c[code]
            assert "pending_estimates" not in c[code]
            assert "model_shadow_errors" in c[code]


class TestGuards:
    def test_same_anchor_is_idempotent(self, override_table):
        c = {"015282": _entry_with_samples("hkHSTECH", "恒生科技跟踪", ts=12345.0)}
        override_table["015282"] = {"anchor": "hkHSTECH"}
        _eng()._init_strategies([{"code": "015282", "name": HSTECH_NAME}], c)
        ent = c["015282"]
        assert ent["strategy_ts"] == 12345.0  # 未刷新
        for k in _ERR_TABLES:
            assert k in ent, f"{k} 不应被清(anchor 未变,幂等)"

    def test_no_explicit_anchor_leaves_existing_untouched(self):
        c = {"015282": _entry_with_samples("hkHSI", "港股跟踪", ts=12345.0)}
        _eng()._init_strategies([{"code": "015282", "name": HSTECH_NAME}], c)  # 无 strategy
        ent = c["015282"]
        assert ent["strategy"]["anchor"] == "hkHSI"  # 不被自动检测回头覆盖(防启发式改版抖动)
        assert ent["strategy_ts"] == 12345.0
        assert "error_history" in ent

    def test_invalid_anchor_keeps_existing(self, override_table):
        c = {"015282": _entry_with_samples("hkHSI", "港股跟踪", ts=12345.0)}
        override_table["015282"] = {"anchor": "bogusXYZ"}
        _eng()._init_strategies([{"code": "015282", "name": HSTECH_NAME}], c)
        ent = c["015282"]
        assert ent["strategy"]["anchor"] == "hkHSI"  # 保持现状,不回退、不清表
        assert ent["strategy_ts"] == 12345.0
        assert "error_history" in ent

    def test_malformed_override_entry_safe(self, override_table):
        # override 误填成字符串 / 空 dict / anchor 空串或 None → 都安全走自动检测,不抛
        # (真实 load_overrides 会过滤这些形态,这里直注内存表,验证 _has_explicit_anchor 兜底)
        for bad in ("hkHSTECH", {}, {"anchor": ""}, {"anchor": None}):
            c = {}
            override_table.clear()
            override_table["015282"] = bad
            _eng()._init_strategies([{"code": "015282", "name": HSTECH_NAME}], c)
            assert c["015282"]["strategy"]["anchor"] == "hkHSI"


class TestUnchangedLegacyBehavior:
    """无 strategy 字段的旧基金:名称自动检测行为与改造前 100% 一致。"""
    def test_autodetect_various(self):
        eng = _eng()
        cases = [
            ("160213", "国泰纳斯达克100指数", "sh513100"),  # v1.6.49:纳指100 专属规则,改前是 usIXIC
            ("018229", "易方达全球优质企业混合(QDII)A", "usINX"),  # QDII fallback
            ("007474", "华夏创业板成长ETF联接A", "sz399006"),
            ("002963", "易方达黄金ETF联接C", "sh518880"),
            ("018277", "博时稳健增利债券A", "NONE"),  # BOND
        ]
        for code, nm, expect in cases:
            c = {}
            eng._init_strategies([{"code": code, "name": nm}], c)
            got = c[code]["strategy"]["anchor"]
            assert got == expect, f"{code} {nm} → {got} != {expect}"


class TestV1649Nasdaq100Anchor:
    """v1.6.49:纯纳指100 tracker 自动检测走 CN-listed 纳指100 ETF(sh513100,免 FX),
    须先于泛化「纳斯达克」规则命中;泛化纳指综合仍落 usIXIC(顺序守门)。"""

    NASDAQ100_FUNDS = [
        ("016452", "南方纳斯达克100指数发起(QDII)A"),
        ("539001", "建信纳斯达克100指数(QDII)A人民币"),
        ("160213", "国泰纳斯达克100指数"),
    ]

    def test_nasdaq100_maps_to_cn_etf_with_reverse_desc(self):
        eng = _eng()
        for code, nm in self.NASDAQ100_FUNDS:
            c = {}
            eng._init_strategies([{"code": code, "name": nm}], c)
            strat = c[code]["strategy"]
            assert strat["anchor"] == "sh513100", f"{code} {nm} → {strat['anchor']} != sh513100"
            assert strat["algo_id"] == "INDEX"
            assert strat["desc"] == "纳指100ETF跟踪"

    def test_generic_nasdaq_still_usixic(self):
        # 顺序守门:不含「100」的泛化纳斯达克(综合指数)仍走离岸 usIXIC,不被新规则误吞。
        eng = _eng()
        c = {}
        eng._init_strategies([{"code": "X", "name": "某某纳斯达克综合指数(QDII)"}], c)
        assert c["X"]["strategy"]["anchor"] == "usIXIC"

    def test_sh513100_in_pool(self):
        assert _eng()._is_valid_anchor("sh513100"), "sh513100 须在 IDX_TO_QT 行情池内"


class TestV1650SP500Anchor:
    """v1.6.50:纯标普500 tracker 自动检测走 CN-listed 标普500 ETF(sh513500,免 FX),
    须先于泛化「标普」规则;泛化标普(标普科技/红利等 sector)仍落 usINX(顺序守门)。"""

    def test_sp500_maps_to_cn_etf_with_reverse_desc(self):
        eng = _eng()
        c = {}
        eng._init_strategies([{"code": "050025", "name": "博时标普500ETF联接A"}], c)
        strat = c["050025"]["strategy"]
        assert strat["anchor"] == "sh513500"
        assert strat["algo_id"] == "INDEX"
        assert strat["desc"] == "标普500ETF跟踪"

    def test_generic_sp_still_usinx(self):
        # 顺序守门:不含「500」的泛化标普(标普科技/红利等 sector)仍走离岸 usINX。
        eng = _eng()
        c = {}
        eng._init_strategies([{"code": "Y", "name": "某某标普科技指数(QDII)"}], c)
        assert c["Y"]["strategy"]["anchor"] == "usINX"

    def test_sh513500_in_pool(self):
        assert _eng()._is_valid_anchor("sh513500"), "sh513500 须在 IDX_TO_QT 行情池内"


class TestV1650HKBankAnchor:
    """v1.6.50:港股银行 tracker 自动检测走同指数 CN-listed LOF(sh501025,免 FX),
    须先于泛化港股(恒生/港股/香港→hkHSI);其他港股基金仍落 hkHSI(顺序守门)。"""

    def test_hk_bank_maps_to_lof_with_reverse_desc(self):
        eng = _eng()
        for nm in ("泰康香港银行指数A", "泰康港股通中证香港银行投资指数A"):
            c = {}
            eng._init_strategies([{"code": "006809", "name": nm}], c)
            strat = c["006809"]["strategy"]
            assert strat["anchor"] == "sh501025", f"{nm} → {strat['anchor']}"
            assert strat["algo_id"] == "INDEX"
            assert strat["desc"] == "港股银行LOF跟踪"

    def test_generic_hk_still_hsi(self):
        # 顺序守门:不含「银行」的泛化港股(恒生科技/港股通互联网等)仍走 hkHSI。
        eng = _eng()
        c = {}
        eng._init_strategies([{"code": "Z", "name": "某某恒生科技指数(QDII)"}], c)
        assert c["Z"]["strategy"]["anchor"] == "hkHSI"

    def test_sh501025_in_pool(self):
        assert _eng()._is_valid_anchor("sh501025"), "sh501025 须在 IDX_TO_QT 行情池内"


class TestV1633AnchorPool:
    """v1.6.33 扩池:4 个海外 sector/主题 ETF anchor 进 IDX_TO_QT 池,显式覆盖生效 + desc 反推。"""

    # (code, name, 新 anchor, _ANCHOR_DESC 期望 desc)
    POOL_FUNDS = [
        ("019671", "广发港股创新药ETF联接(QDII)C", "sh513120", "港股创新药ETF跟踪"),
        ("017125", "华宝中证港股通互联网ETF发起联接A", "sz159792", "港股通互联网ETF跟踪"),
        ("017434", "华宝中证沪港深新消费指数A", "sh513070", "港股通消费ETF跟踪"),
        ("007280", "摩根日本精选股票(QDII)A", "sh513800", "日本东证ETF跟踪"),
    ]

    def test_new_anchors_in_pool(self):
        eng = _eng()
        for _code, _nm, anchor, _desc in self.POOL_FUNDS:
            assert eng._is_valid_anchor(anchor), f"{anchor} 应在 IDX_TO_QT 行情池内(否则显式 anchor 被拒)"

    def test_cold_start_accepts_with_reverse_desc(self, override_table):
        eng = _eng()
        for code, nm, anchor, desc in self.POOL_FUNDS:
            c = {}
            override_table[code] = {"anchor": anchor}
            eng._init_strategies([{"code": code, "name": nm}], c)
            strat = c[code]["strategy"]
            assert strat["anchor"] == anchor
            assert strat["algo_id"] == "INDEX"
            assert strat["desc"] == desc, f"{code} desc={strat['desc']!r} != {desc!r}(_ANCHOR_DESC 反推)"

    def test_switch_from_broad_index_clears_old_tables(self, override_table):
        # 019671 现状锚 hkHSI(大盘,误差 5pp)→ 换对口 sh513120 港股创新药ETF,清旧累积 forward-only 重攒
        c = {"019671": _entry_with_samples("hkHSI", "港股跟踪", ts=1.0)}
        override_table["019671"] = {"anchor": "sh513120"}
        _eng()._init_strategies([{"code": "019671", "name": "广发港股创新药ETF联接(QDII)C"}], c)
        ent = c["019671"]
        assert ent["strategy"]["anchor"] == "sh513120"
        assert ent["strategy_ts"] != 1.0
        for k in _ERR_TABLES:
            assert k not in ent, f"{k} 应被清(换 anchor=非等价变更)"


class TestEGCHIPMislabelFix:
    """v1.6.33 修 eGCHIP 误标:sz159501 实为'纳指ETF嘉实'(纳指100),非'全球芯片'。"""

    def test_egchip_key_removed_renamed_to_nasdaq_js(self):
        from core.config import INDICES_ETF
        assert "eGCHIP" not in INDICES_ETF, "误标 key eGCHIP 应已移除"
        assert INDICES_ETF.get("eNASDAQ_JS") == "sz159501", "sz159501 应改挂正确 key eNASDAQ_JS"

    def test_sz159501_still_valid_anchor(self):
        # qt code 未变,仍是合法 anchor(纯改 key 名 + 归桶纠正,不影响行情可抓性)
        assert _eng()._is_valid_anchor("sz159501")


class TestV1924AnchorDescHeal:
    """v1.9.24:历次换锚漏登 _ANCHOR_DESC → 存量 strategy.desc 卡在兜底串「{anchor} 拟合」,
    详情页把 qt_code 直显给用户。补表只对**新换的锚**生效(同 anchor 走 continue,desc 永不
    重算),故 _init_strategies 须就地自愈。锁三条:自愈生效、只动兜底串、不刷 ts / 不清表。"""

    CONVBOND_NAME = "中证转债增强债券A"

    def _entry(self, anchor, desc, source="manual", ts=12345.0):
        ent = _entry_with_samples(anchor, desc, ts=ts)
        ent["strategy"]["anchor_source"] = source
        return ent

    def test_bootstrap_desc_healed_to_curated(self, override_table):
        c = {"163816": self._entry("sh000832", "sh000832 拟合")}
        override_table["163816"] = {"anchor": "sh000832"}
        _eng()._init_strategies([{"code": "163816", "name": self.CONVBOND_NAME}], c)
        ent = c["163816"]
        assert ent["strategy"]["desc"] == "中证转债跟踪", "兜底串应被表内真文案替换"
        assert ent["strategy"]["anchor"] == "sh000832"  # anchor 不动
        assert ent["strategy_ts"] == 12345.0, "纯改展示字段,不刷 ts"
        for k in _ERR_TABLES:
            assert k in ent, f"{k} 不应被清(anchor 未变)"

    def test_custom_desc_never_overwritten(self, override_table):
        c = {"163816": self._entry("sh000832", "示例自定义文案")}
        override_table["163816"] = {"anchor": "sh000832"}
        _eng()._init_strategies([{"code": "163816", "name": self.CONVBOND_NAME}], c)
        assert c["163816"]["strategy"]["desc"] == "示例自定义文案"

    def test_override_desc_wins_over_table(self, override_table):
        c = {"163816": self._entry("sh000832", "sh000832 拟合")}
        override_table["163816"] = {"anchor": "sh000832", "desc": "override 手写名"}
        _eng()._init_strategies([{"code": "163816", "name": self.CONVBOND_NAME}], c)
        assert c["163816"]["strategy"]["desc"] == "override 手写名"

    def test_unregistered_anchor_keeps_bootstrap(self, override_table):
        """锚没登记进表 → curated 为空 → noop,继续显示兜底串(不编造文案)。"""
        c = {"163816": self._entry("sh999999", "sh999999 拟合")}
        override_table["163816"] = {"anchor": "sh999999"}
        _eng()._init_strategies([{"code": "163816", "name": self.CONVBOND_NAME}], c)
        assert c["163816"]["strategy"]["desc"] == "sh999999 拟合"

    def test_heal_is_idempotent(self, override_table):
        c = {"163816": self._entry("sh000832", "sh000832 拟合")}
        override_table["163816"] = {"anchor": "sh000832"}
        eng = _eng()
        for _ in range(3):
            eng._init_strategies([{"code": "163816", "name": self.CONVBOND_NAME}], c)
        assert c["163816"]["strategy"]["desc"] == "中证转债跟踪"
        assert c["163816"]["strategy_ts"] == 12345.0

    def test_all_manual_anchors_registered(self):

        expected = {
            "sh000832": "中证转债跟踪",      # 163816 / 470058(2026-07-27 转债轮)
            "sz159157": "工业有色跟踪",      # 017192  ┐
            "sh512070": "证券保险跟踪",      # 000950  │
            "sh515050": "5G通信跟踪",        # 008086  ├ v1.9.22 脏/死锚轮
            "sz159558": "半导体材料设备跟踪",  # 021894(标的指数全称,非场内简称)│
            "sz159560": "芯片产业跟踪",      # 024973  │
            "sh562930": "软件跟踪",          # 562930  ┘
            "sz159796": "电池跟踪",          # 018926  ┐
            "sh562500": "机器人ETF跟踪",     # 020607  ├ 细分主题 ETF 联接轮
            "sz159819": "人工智能跟踪",      # 012733  ┘
        }
        eng = _eng()
        for anchor, desc in expected.items():
            assert eng._ANCHOR_DESC.get(anchor) == desc, f"{anchor} 展示文案缺失或不符"
            assert eng._desc_for_anchor(anchor) == desc, f"{anchor} 不应再走兜底串"

    @pytest.mark.parametrize("anchor,desc", [
        ("sh513060", "恒生医疗保健ETF跟踪"),
        ("sz159557", "恒生医疗保健ETF跟踪"),
        ("sh513040", "中证港股通互联网ETF跟踪"),
        ("sh513230", "中证港股通消费主题ETF跟踪"),
        ("sh513530", "中证港股通高股息投资ETF跟踪"),
        ("sh513200", "中证港股通医药卫生综合ETF跟踪"),
        ("sz159570", "国证港股通创新药ETF跟踪"),
        ("sh513750", "中证港股通非银行金融主题ETF跟踪"),
        ("sh513920", "恒生港股通中国央企红利ETF跟踪"),
        ("sh513910", "中证港股通央企红利ETF跟踪"),
        ("sz159320", "恒生A股电网设备ETF跟踪"),
    ])
    def test_september_manual_anchor_desc_heals_without_reset(self, override_table, anchor, desc):
        """已落盘同锚 manual 行恢复真实名称，保留原样本和策略时间戳。"""
        cache = {"163816": self._entry(anchor, f"{anchor} 拟合")}
        override_table["163816"] = {"anchor": anchor}
        _eng()._init_strategies([{"code": "163816", "name": self.CONVBOND_NAME}], cache)
        entry = cache["163816"]
        assert entry["strategy"]["anchor"] == anchor
        assert entry["strategy"]["anchor_source"] == "manual"
        assert entry["strategy"]["desc"] == desc
        assert entry["strategy_ts"] == 12345.0
        assert entry["error_history"] == [{"date": "2026-05-28", "diff": 0.5}]
        for key in _ERR_TABLES:
            assert key in entry

    @pytest.mark.parametrize("anchor,desc", [
        ("sz159697", "鹏华国证石油天然气ETF跟踪"),
        ("sh516570", "易方达中证石化产业ETF跟踪"),
        ("sh562060", "华宝标普中国A股红利机会ETF跟踪"),
        ("sh513630", "标普港股低波红利ETF代理"),
    ])
    def test_october_override_without_desc_uses_registered_name(
        self, override_table, anchor, desc,
    ):
        """脚本只写目标 anchor 时，新策略与同锚旧兜底文案均能取到实名。"""
        eng = _eng()
        assert eng._desc_for_anchor(anchor) == desc
        cache = {"163816": self._entry(anchor, f"{anchor} 拟合")}
        override_table["163816"] = {"anchor": anchor}
        eng._init_strategies(
            [{"code": "163816", "name": self.CONVBOND_NAME}], cache,
        )
        assert cache["163816"]["strategy"]["desc"] == desc
        assert cache["163816"]["strategy_ts"] == 12345.0

        # 首次脚本显式换锚也只给 anchor；不能先落裸 qt 文案再等同锚自愈。
        fresh_cache = {"163816": self._entry("sh000300", "沪深300拟合")}
        eng._init_strategies(
            [{"code": "163816", "name": self.CONVBOND_NAME}], fresh_cache,
        )
        assert fresh_cache["163816"]["strategy"]["anchor"] == anchor
        assert fresh_cache["163816"]["strategy"]["desc"] == desc

    def test_robot_anchors_not_conflated(self):
        """sh562500(中证机器人 ETF)与 sz399283(机器人指数)是两个标的,文案必须可区分。"""
        eng = _eng()
        assert eng._ANCHOR_DESC["sh562500"] != eng._ANCHOR_DESC["sz399283"]

    def test_resolver_synthesized_shape_also_healed(self, override_table):
        """兜底形状有两种:`_desc_for_anchor` 的 f"{anchor} 拟合" 与 resolver 的
        f"{anchor}跟踪"(anchor_resolver:226 缺 tracking 时合成)。同属把 qt_code 直显给
        用户,后者同样该修(codex round-1 P3 同类扫描)。"""
        c = {"163816": self._entry("sh000832", "sh000832跟踪")}
        override_table["163816"] = {"anchor": "sh000832"}
        _eng()._init_strategies([{"code": "163816", "name": self.CONVBOND_NAME}], c)
        assert c["163816"]["strategy"]["desc"] == "中证转债跟踪"

    def test_curated_names_never_embed_qt_code(self):
        """风格约束(非判据前提)——round-2 P2-2 后判据已改精确匹配三个形状,内嵌 qt_code
        的文案不再被误判;但表内文案本就不该把代码显给用户,保留本例挡住风格倒退。"""
        eng = _eng()
        for anchor, desc in eng._ANCHOR_DESC.items():
            assert anchor not in desc, f"{anchor} 文案 {desc!r} 嵌了 qt_code"

    def test_handwritten_desc_containing_qt_code_not_overwritten(self, override_table):
        """codex round-2 P2-2:初版宽判据 `anchor in desc` 会把这种手写文案误判成兜底串
        并覆盖,与「真文案不覆盖」契约冲突。精确匹配后不再误伤。"""
        c = {"163816": self._entry("sh000832", "自定义 sh000832 展示名")}
        override_table["163816"] = {"anchor": "sh000832"}
        _eng()._init_strategies([{"code": "163816", "name": self.CONVBOND_NAME}], c)
        assert c["163816"]["strategy"]["desc"] == "自定义 sh000832 展示名"

    @pytest.mark.parametrize("dirty", [123, True, 1.5, [], {}])
    def test_dirty_existing_desc_is_repaired(self, override_table, dirty):
        """desc 是**可达脏输入**(anchor_overrides.load_overrides 只校验 entry.anchor 存在,
        cache 内部字段亦无字符串校验)。行为两次演进,保留脉络:
          round-2:判据加 isinstance 守门 → 不再抛 TypeError,但**保守不修**,脏值原样留着;
          round-3(codex P2):保守是错的 —— 脏值留着,下游 `estimate_one` / `anchor_adapt`
            照样崩(见 TestV1924DescValidityForConsumers),故 `_ensure_valid_desc` 必须修。"""
        c = {"163816": self._entry("sh000832", dirty)}
        override_table["163816"] = {"anchor": "sh000832"}
        _eng()._init_strategies([{"code": "163816", "name": self.CONVBOND_NAME}], c)
        assert c["163816"]["strategy"]["desc"] == "中证转债跟踪"

    def test_promoted_shape_recognized(self):
        """round-3 P3:影子晋升在 `promotion.py` 取不到候选名时合成
        f"{anchor}跟踪(影子晋升)"(promote_shadow_anchors:213),是第三种系统兜底形状。
        有真候选名时(「中证转债跟踪(影子晋升)」)则不是兜底,不得误判。"""
        eng = _eng()
        assert eng._is_bootstrap_desc("sh000832跟踪(影子晋升)", "sh000832")
        assert not eng._is_bootstrap_desc("中证转债跟踪(影子晋升)", "sh000832")

    def test_promoted_shape_healed(self, override_table):
        c = {"163816": self._entry("sh000832", "sh000832跟踪(影子晋升)")}
        override_table["163816"] = {"anchor": "sh000832"}
        _eng()._init_strategies([{"code": "163816", "name": self.CONVBOND_NAME}], c)
        assert c["163816"]["strategy"]["desc"] == "中证转债跟踪"

    def test_dirty_override_desc_falls_back_to_table(self, override_table):
        """override 里的脏 desc 走 `_usable_desc` 弃用 → 回落表内真文案,同样不抛。"""
        c = {"163816": self._entry("sh000832", "sh000832 拟合")}
        override_table["163816"] = {"anchor": "sh000832", "desc": 12345}
        _eng()._init_strategies([{"code": "163816", "name": self.CONVBOND_NAME}], c)
        assert c["163816"]["strategy"]["desc"] == "中证转债跟踪"


class TestV1924DirtyAnchorGuard:
    """codex round-6 P2:anchor 与 desc 同属**可达脏输入** —— `anchor_overrides.load_overrides`
    只判 `entry.get("anchor")` truthy、不校验类型,而 `_is_valid_anchor` 原写法
    `re.match(anchor or "")` 只挡 falsy。注入 `{"anchor": 123}` 实测抛 TypeError,
    拖垮整轮 `_init_strategies`。

    ★ 参数化只用 **truthy** 脏值:falsy 的(None / "" / [] / {})在 `_has_explicit_anchor`
    的 `bool(override.get("anchor"))` 就被挡住,根本到不了 `_is_valid_anchor`。"""

    TRUTHY_DIRTY = [123, True, 1.5, [1], {"a": 1}, ("sh000300",)]

    @pytest.mark.parametrize("dirty", TRUTHY_DIRTY + [None, "", [], {}])
    def test_is_valid_anchor_rejects_non_str(self, dirty):
        assert _eng()._is_valid_anchor(dirty) is False

    def test_valid_anchors_still_accepted(self):
        eng = _eng()
        assert eng._is_valid_anchor("sh000832")      # 表内登记
        assert eng._is_valid_anchor("sz159157")
        assert eng._is_valid_anchor("sh999999")      # domestic 正则(未登记也合法)
        assert eng._is_valid_anchor("hkHSI")         # IDX_TO_QT 逻辑码
        assert eng._is_valid_anchor("usNDX")         # v1.9.29 纳指100现货
        assert eng._ANCHOR_DESC["usNDX"] == "纳指100跟踪"
        assert not eng._is_valid_anchor("bogus")
        assert not eng._is_valid_anchor("sh00083")   # 位数不足

    @pytest.mark.parametrize("dirty", TRUTHY_DIRTY)
    def test_dirty_override_anchor_keeps_strategy(self, override_table, dirty):
        """脏 override anchor → 判非法 → 保持现状:不崩、不改 anchor/desc、不刷 ts、不清表。"""
        entry = _entry_with_samples("sh000300", "沪深300拟合")
        entry["strategy"]["anchor_source"] = "keyword"
        c = {"888888": entry}
        override_table["888888"] = {"anchor": dirty}
        _eng()._init_strategies([{"code": "888888", "name": "某基金"}], c)
        strat = c["888888"]["strategy"]
        assert strat["anchor"] == "sh000300", "脏 anchor 不得覆盖现状"
        assert strat["desc"] == "沪深300拟合"
        assert c["888888"]["strategy_ts"] == 12345.0, "anchor 未变,不刷 ts"
        for k in _ERR_TABLES:
            assert k in c["888888"], f"{k} 不应被清"

    def test_resolver_cache_dirty_qt_filtered(self, monkeypatch):
        """扫同类第 4/5 处:`anchor_resolver` 的两道 domestic 守门输入来自**可手改的缓存
        文件** `data/anchor_resolve_cache.json`,其 docstring 明说就是为防「缓存被手工污染」
        —— 但原写法 `_DOMESTIC_QT.match(qt or "")` 只挡 falsy,脏类型让守门自己成崩点。"""
        from core.engine import anchor_resolver as ar
        dirty = {"888888": {"anchor": 123, "desc": "x", "tracking": None,
                            "anchor_source": "f10", "candidates": [456, "sh000832", None, {}]}}
        monkeypatch.setattr(ar, "_load", lambda: dirty)
        assert ar.peek_all_resolved() == {}, "脏锚条目应被过滤,且不得抛"
        assert ar._entry_candidates(dirty["888888"]) == ["sh000832"], "脏候选丢弃、合法项保留"

    @pytest.mark.parametrize("dirty", TRUTHY_DIRTY)
    def test_promotion_domestic_guard_rejects_dirty(self, dirty):
        '扫同类:`promotion.py` 的 domestic 守门同款 `or ""` 隐患已一并守。'
        from core.valuation import promotion
        res = promotion.evaluate_promotion(
            code="888888", name="某基金", current_anchor=dirty, current_source="keyword",
            candidate_errors={"fit": [{"date": "2026-07-01", "diff": 0.5, "est": 1.0,
                                       "official": 0.5}]},
            shadow_errors={"sh000832": [{"date": "2026-07-01", "diff": 0.1, "est": 0.6,
                                         "official": 0.5}]},
            error_history_n=99,
        )
        assert res["eligible"] is False
        assert res["skip_reason"] == "当前锚非 A 股 domestic"
        assert res["from_anchor"] is dirty, "脏源原样回带,便于审计定位"

    def test_promotion_domestic_guard_still_passes_valid(self):
        """反例:合法 domestic 锚不能被新守门顺手拦掉(锁住守门没扩大拒绝面)。"""
        from core.valuation import promotion
        res = promotion.evaluate_promotion(
            code="888888", name="某基金", current_anchor="sh000300", current_source="keyword",
            candidate_errors={}, shadow_errors={})
        assert res["skip_reason"] != "当前锚非 A 股 domestic"


class TestV1924DirtyResolveCacheContainer:
    """codex round-7 P2:round-6 只守了缓存的**字段级**脏值(脏 anchor / 脏 candidates 元素),
    **容器形态**仍能打崩主链。`data/anchor_resolve_cache.json` 同样可被手工编辑 / 外部脚本
    (`reresolve_anchors.py`)写坏,三种形态各自崩在不同层:

      - 根节点非 dict(写成 list)→ `_load().items()` / `.get()` AttributeError;
      - 条目非 dict(`{"888888": 123}`)→ `_entry_to_strategy` 的 `ent.get("anchor")`
        AttributeError,经 `_peek_resolved_for` 直落 `_init_strategies`,整轮 monitor 崩;
      - `candidates` / `candidate_names` / `ts` 非容器 → for / dict() / 减法各自 TypeError。

    守门收口三层:`_load`(根 + 条目)、`_entry_to_strategy`、`_entry_candidates` 与
    `_entry_candidate_names`;`ts` 在 `get_resolved_anchor` 就地判数字。
    """

    @pytest.fixture
    def write_cache(self, monkeypatch, tmp_path):
        """把锚解析缓存指到 tmp(**绝不碰真实 data/**),返回「写任意 JSON 根节点」的函数。

        同时把进程级告警去重集合换成逐测独立的空集 —— 它按设计只警告一次/进程,
        不隔离会让 caplog 断言依赖测试执行顺序。
        """
        from core.engine import anchor_resolver as ar
        path = tmp_path / "anchor_resolve_cache.json"
        monkeypatch.setattr(ar, "_CACHE_FILE", path)
        monkeypatch.setattr(ar, "_DIRTY_CACHE_WARNED", set())

        def _write(obj):
            path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
            return ar
        return _write

    @staticmethod
    def _read_all(ar, code="888888"):
        """把全部纯读 peek_* 跑一遍(任一抛异常即视为热路径会崩)。"""
        return (ar.peek_resolved_anchor(code), ar.peek_all_resolved(),
                ar.peek_all_shadow_candidates().get(code, []), ar.peek_all_shadow_candidates(),
                ar.peek_all_shadow_candidate_names().get(code, {}), ar.peek_all_shadow_candidate_names())

    @pytest.mark.parametrize("root", [[1, 2, 3], "garbage", 123, None, [{"anchor": "sh000300"}]])
    def test_root_not_dict_all_readers_return_empty(self, write_cache, root):
        ar = write_cache(root)
        assert ar._load() == {}
        assert self._read_all(ar) == (None, {}, [], {}, {}, {})

    def test_root_not_dict_monitor_round_falls_back_to_keyword(self, write_cache, override_table):
        """整轮 monitor 端到端:根节点损坏 → 不崩,冷启动照常回落关键字兜底。"""
        write_cache([1, 2, 3])
        c = {}
        _eng()._init_strategies([{"code": "888888", "name": "某中证转债基金"}], c)
        strat = c["888888"]["strategy"]
        # 关键字兜底仍工作(转债关键字命中 → INDEX/中证转债,不是解析锚)
        assert (strat["algo_id"], strat["anchor_source"], strat["desc"]) == (
            "INDEX", "keyword", "中证转债跟踪")

    def test_dirty_entry_dropped_valid_sibling_survives(self, write_cache, override_table):
        """条目级:脏条目被丢弃,**同表合法条目照常解析**(不是整表弃用)。"""
        ar = write_cache({"888888": 123,
                          "163816": {"anchor": "sh000832", "desc": "中证转债跟踪",
                                     "anchor_source": "f10", "tracking": "中证转债", "ts": 1.0}})
        assert set(ar._load()) == {"163816"}
        assert ar.peek_resolved_anchor("888888") is None
        assert set(ar.peek_all_resolved()) == {"163816"}
        c = {}
        _eng()._init_strategies([{"code": "888888", "name": "某中证转债基金"},
                                 {"code": "163816", "name": "某转债基金"}], c)
        assert c["888888"]["strategy"]["anchor_source"] == "keyword"   # 脏条目 → 回落
        assert c["163816"]["strategy"]["anchor_source"] == "f10"       # 合法条目 → 解析锚
        assert c["163816"]["strategy"]["desc"] == "中证转债跟踪"

    @pytest.mark.parametrize("dirty", [123, "sh000300", {"sh000300": 1}, True, 1.5])
    def test_dirty_candidates_container_ignored(self, write_cache, dirty):
        """`candidates` 非 list/tuple → 空候选。str 也不放行(逐字符迭代会静默产垃圾)。"""
        ar = write_cache({"888888": {"anchor": "sh000300", "candidates": dirty, "ts": 1.0}})
        assert ar.peek_all_shadow_candidates().get("888888", []) == []
        assert ar.peek_all_shadow_candidates() == {}

    @pytest.mark.parametrize("dirty", [456, "sh000832", [("sh000832", "中证转债")], True])
    def test_dirty_candidate_names_container_ignored(self, write_cache, dirty):
        """`candidate_names` 非 dict → 空表;两个 peek 口径必须一致(原先只有 all_* 有守门)。"""
        ar = write_cache({"888888": {"anchor": "sh000300", "candidate_names": dirty, "ts": 1.0}})
        assert ar.peek_all_shadow_candidate_names().get("888888", {}) == {}
        assert ar.peek_all_shadow_candidate_names() == {}

    def test_valid_containers_still_read(self, write_cache):
        """反例:合法容器不受新守门影响(锁住没扩大拒绝面)。"""
        ar = write_cache({"888888": {"anchor": "sh000300", "candidates": ["sh000832", "sz159157"],
                                     "candidate_names": {"sh000832": "中证转债"}, "ts": 1.0}})
        assert ar.peek_all_shadow_candidates().get("888888", []) == ["sh000832", "sz159157"]
        assert ar.peek_all_shadow_candidate_names().get("888888", {}) == {"sh000832": "中证转债"}
        assert ar.peek_all_shadow_candidates() == {"888888": ["sh000832", "sz159157"]}

    @pytest.mark.parametrize("dirty_ts", ["1000", None, {"t": 1}, [1000]])
    def test_dirty_ts_treated_as_expired(self, write_cache, dirty_ts):
        """扫同类:脏 ts 让 `now - ts` 抛 TypeError,打崩带外刷新 / 加基金链路。

        非数字 → 视为已过期 → 走重解(fetcher 打桩不触网),脏 ts 被修掉。
        v1.15.3:重解「没找到」时保留有效旧锚(连续 14 天没找到才撤销),不再整条覆盖成 miss。
        """
        ar = write_cache({"888888": {"anchor": "sh000300", "ts": dirty_ts}})

        class _Fetcher:
            def fetch_fund_tracking_index(self, code): return ""
            def fetch_fund_benchmark(self, code): return ""

        kept = ar.get_resolved_anchor("888888", "某基金", fetcher=_Fetcher(), now=1000.0)
        assert kept["anchor"] == "sh000300"
        ent = ar._load()["888888"]
        assert ent["ts"] == 1000.0 and ent["miss_since"] == 1000.0, "脏 ts 被修掉,并记首次落空"

    def test_direct_helper_calls_on_non_dict_entry(self, write_cache):
        """三个派生 helper 被直接喂非 dict 条目(`get_resolved_anchor` / 测试的用法)也不抛。"""
        ar = write_cache({})
        for bad in (123, "x", [1], None, True):
            assert ar._entry_to_strategy(bad) is None
            assert ar._entry_candidates(bad) == []
            assert ar._entry_candidate_names(bad) == {}

    # ── round-8:字段级清洗(容器对了,字段仍能直通到用户可见处)────────────────

    def test_dirty_tracking_never_reaches_payload_or_shared_cache(self, write_cache,
                                                                  override_table):
        """codex round-8 P2:`tracking` 非字符串时原写法两处出血 ——
          ① `desc` 被合成成 "{'polluted': True}跟踪"(是 str,骗过所有 desc 判据);
          ② dict 本体经 monitor 的 `tracking_name=strat.get("tracking")` 进 payload,
             `EstimateDecisionSection.tsx` 拿它当 React child 渲染 → 详情抽屉崩
             (`api/types.ts` 声明的契约是 `string | null`);
          且脏 strategy 会**落盘进全局共享的 quant_engine_cache.json**,污染别的用户同 code。
        """
        from core.valuation import anchor_adapt
        ar = write_cache({"163816": {"anchor": "sh000832", "tracking": {"polluted": True},
                                     "anchor_source": "f10", "ts": 1.0}})
        strat = ar.peek_resolved_anchor("163816")
        assert strat["tracking"] is None, "脏 tracking 必须洗成 None(前端契约 string|null)"
        assert "polluted" not in strat["desc"]

        c = {}
        _eng()._init_strategies([{"code": "163816", "name": "某转债基金"}], c)
        saved = c["163816"]["strategy"]
        assert saved.get("tracking") is None
        assert isinstance(saved["desc"], str) and "polluted" not in saved["desc"]
        anchor_adapt.infer_anchor_source(saved)          # 两个硬消费点跑通
        json.dumps(saved, ensure_ascii=False)            # 落盘可序列化

    @pytest.mark.parametrize("dirty", [{"a": 1}, 123, ["x"], True, "   "])
    def test_entry_desc_always_str_contract(self, write_cache, dirty):
        """`peek_resolved_anchor` 输出契约:desc 恒为非空字符串。

        ★ 诚实标注 —— 这条是**源头兜底的契约锁**,不是活 bug 的修复。monitor 侧每个消费点
        (`_resolve_strategy` / `_override_anchor` / `_heal_anchor_desc`)自 round-3 起都过
        `_pick_desc` / `_usable_desc` 的 isinstance 守门,脏 desc 到不了 `strat["desc"]`;
        变异验证也确认:只去掉这里的 `_clean_str`,现有 consumer 测试无一变红。
        之所以仍洗:tracking / anchor_source 都在同一函数里洗,唯独 desc 不洗会让本函数
        「返回的 strategy 字段可信」这个契约破一个口。锁契约本身,不假造并不存在的崩点。
        """
        ar = write_cache({"163816": {"anchor": "sh000832", "desc": dirty, "ts": 1.0}})
        desc = ar.peek_resolved_anchor("163816")["desc"]
        assert isinstance(desc, str) and desc.strip()
        assert desc == "sh000832跟踪", "脏 desc 弃用 → 合成兜底形状(下游再自愈成真名)"

    @pytest.mark.parametrize("dirty", ["manual", "keyword", "default", "shadow_promoted",
                                       "none", "f10x", 123, True, "   ", {"a": 1},
                                       # ★ round-10 P2:falsy 非法值 —— 原写法 `if not source`
                                       # 把它们当「缺字段」放行改标 f10,实测同样触发换锚。
                                       False, 0, [], {}, 0.0])
    def test_dirty_anchor_source_makes_entry_unusable(self, write_cache, dirty):
        """`anchor_source` **有值但非白名单** → 整条条目判不可用(返 None),不是兜成 f10。

        ★ 演进(round-8 → round-9,codex 点名本条锁了错误结果):round-8 我把所有非法值
        统一改标成 `"f10"`,以为那是「保守默认」。**恰恰相反** —— f10 是 exact 级权威来源:
        它会挡住影子晋升,还会触发「F10 权威换锚」。等于给被篡改过的条目发了权威身份,
        违反不变量②「不伪造权威」。有值但非法只可能是被改过,宁可整条不用、让调用方回落
        关键字兜底(不变量:宁可无策略,不可有假策略)。
        """
        ar = write_cache({"163816": {"anchor": "sh000832", "anchor_source": dirty, "ts": 1.0}})
        assert ar.peek_resolved_anchor("163816") is None
        assert ar.peek_all_resolved() == {}

    @pytest.mark.parametrize("missing", [None, "", "MISSING"])
    def test_absent_anchor_source_still_defaults_to_f10(self, write_cache, missing):
        """反例:**缺字段 / None / 空串** 是老 schema 条目的正当形态,仍按既有默认当 f10 ——
        与「有值但非法」严格区分,别把兼容老数据一起误杀。"""
        ent = {"anchor": "sh000832", "ts": 1.0}
        if missing != "MISSING":
            ent["anchor_source"] = missing
        ar = write_cache({"163816": ent})
        assert ar.peek_resolved_anchor("163816")["anchor_source"] == "f10"

    def test_valid_anchor_sources_preserved(self, write_cache):
        """反例:两个合法来源原样保留(f10_benchmark 决定前端显示「业绩基准主项(锚)」)。"""
        for src in ("f10", "f10_benchmark"):
            ar = write_cache({"163816": {"anchor": "sh000832", "anchor_source": src, "ts": 1.0}})
            assert ar.peek_resolved_anchor("163816")["anchor_source"] == src

    def test_forged_source_cannot_switch_existing_anchor(self, write_cache, override_table):
        """codex round-9 P2 的端到端复现:污染条目 `anchor=sh999999 + anchor_source=manual`
        被读成 f10 后,monitor 会把存量 sh000300 **真的换成 sh999999**(F10 权威换锚路径)。
        修后该条目不可用 → 存量策略原样保留、不刷 ts、不清表。"""
        write_cache({"888888": {"anchor": "sh999999", "anchor_source": "manual", "ts": 1e18}})
        c = {"888888": _entry_with_samples("sh000300", "沪深300拟合")}
        c["888888"]["strategy"]["anchor_source"] = "keyword"
        _eng()._init_strategies([{"code": "888888", "name": "某基金"}], c)
        assert c["888888"]["strategy"]["anchor"] == "sh000300", "脏条目不得触发换锚"
        assert c["888888"]["strategy_ts"] == 12345.0, "未换锚 → 不刷 ts"
        for k in _ERR_TABLES:
            assert k in c["888888"], f"{k} 不应被清"

    @pytest.mark.parametrize("dirty", [False, 0, [], {}, 0.0, "bogus_src", {"a": 1},
                                       "manual_x", 123, True])
    def test_quant_strategy_invalid_source_never_becomes_authoritative(self, dirty,
                                                                       override_table):
        """codex round-11 P2:脏 provenance 的第二个入口是 **quant_engine_cache 的存量 strategy**。

        原写法两处都用泛化 truthiness 判「缺字段」:falsy 非法值(False/0/[]/{}/0.0)被当成老
        schema 交给 legacy backfill,而 backfill 最后一档是「anchor 解释不了 → 保守 manual」——
        那是给**真·老条目**的待遇,篡改过的条目享受它就等于被补成最高权威;truthy 非法串更糟,
        原样留着被 `derive_adapt_status` 判成 exact(挡住影子晋升),非空 dict 还能让 promotion 抛。

        修后:有值但非法 → 就地按事实反推(`infer_anchor_source` 只给 none/keyword/default)。
        """
        c = {"888888": {"strategy": {"algo_id": "INDEX", "anchor": "sh000832",
                                     "desc": "中证转债跟踪", "anchor_source": dirty},
                        "strategy_ts": 12345.0}}
        _eng()._init_strategies([{"code": "888888", "name": "某转债基金"}], c)
        got = c["888888"]["strategy"].get("anchor_source")
        assert got not in ("manual", "f10", "f10_benchmark"), f"非法 source 不得补成权威({got})"
        assert got == "keyword", "应按事实反推成自动近似档"

    @pytest.mark.parametrize("src,expect", [("manual", "manual"), ("keyword", "keyword"),
                                            ("shadow_promoted", "shadow_promoted"),
                                            (None, "keyword"), ("", "keyword"),
                                            ("ABSENT", "keyword")])
    def test_valid_source_preserved_and_absent_source_backfilled(self, src, expect, override_table):
        """反例:合法值原样保留;**真·缺失**(缺键/None/空串)仍走 legacy backfill 的既有语义
        —— 新 catalog 已能把同锚转债识别为 keyword；显式 override 仍由相邻测试锁为 manual。"""
        strat = {"algo_id": "INDEX", "anchor": "sh000832", "desc": "中证转债跟踪"}
        if src != "ABSENT":
            strat["anchor_source"] = src
        c = {"888888": {"strategy": strat, "strategy_ts": 12345.0}}
        _eng()._init_strategies([{"code": "888888", "name": "某转债基金"}], c)
        assert c["888888"]["strategy"]["anchor_source"] == expect

    @pytest.mark.parametrize("dirty", [{"polluted": True}, ["x"], 123, "   ", True])
    def test_quant_strategy_dirty_tracking_never_reaches_payload(self, dirty, override_table):
        """codex round-11 P2:`tracking` 的第二个入口同样是 quant cache —— monitor 原样透出成
        `ValuationResult.tracking_name`,前端 `EstimateDecisionSection.tsx` 拿它当 React child
        渲染,脏 dict 一开详情就崩(`api/types.ts` 声明的契约是 `string | null`)。
        resolver 入口 round-8 已清洗,但手改 quant cache 能绕开。"""
        c = {"163816": {"strategy": {"algo_id": "INDEX", "anchor": "sh000832",
                                     "desc": "中证转债跟踪", "anchor_source": "f10",
                                     "tracking": dirty}, "strategy_ts": 12345.0}}
        _eng()._init_strategies([{"code": "163816", "name": "某转债基金"}], c)
        got = c["163816"]["strategy"].get("tracking")
        assert got is None, f"脏 tracking 必须丢弃(实得 {got!r})"

    def test_valid_tracking_preserved(self, override_table):
        """反例:合法 tracking 原样保留(前端「跟踪标的」行靠它显示真名)。"""
        c = {"163816": {"strategy": {"algo_id": "INDEX", "anchor": "sh000832",
                                     "desc": "中证转债跟踪", "anchor_source": "f10",
                                     "tracking": "中证转债"}, "strategy_ts": 12345.0}}
        _eng()._init_strategies([{"code": "163816", "name": "某转债基金"}], c)
        assert c["163816"]["strategy"]["tracking"] == "中证转债"

    @pytest.mark.parametrize("dirty", ["usINX", "hkHSI", "bogus", "sh000300\n", "sh00030",
                                       "SH000300", " sh000300"])
    def test_non_domestic_cached_anchor_rejected(self, write_cache, dirty, override_table):
        """codex round-10 P2:本模块**通篇承诺只产 A 股 domestic 锚**(`resolve_anchor` 自己
        就是 `if not qt or not _DOMESTIC_QT.match(qt): return None`),缓存里出现非 domestic
        锚只可能是被改过。原写法只判「非空字符串」,实测:

          - `usINX` / `hkHSI` → 零触网按 30 天真命中返回,monitor 收下后**自动换锚,还标成
            权威 f10**(它们恰好都在 `_is_valid_anchor` 的行情池里,过得了 monitor 那道);
          - `bogus` → monitor 虽会拒,但仍把后台重解析挡住 30 天(违反不变量③)。

        `sh000300\\n` 单列:`_DOMESTIC_QT` 的 `$` 允许末尾换行,`match` 会放过,故用 `fullmatch`。
        """
        ar = write_cache({"888888": {"anchor": dirty, "anchor_source": "f10", "ts": 1.0}})
        assert ar.peek_resolved_anchor("888888") is None
        assert ar.peek_all_resolved() == {}
        c = {"888888": _entry_with_samples("sh000905", "中证500拟合")}
        c["888888"]["strategy"]["anchor_source"] = "keyword"
        _eng()._init_strategies([{"code": "888888", "name": "某基金"}], c)
        assert c["888888"]["strategy"]["anchor"] == "sh000905", "非 domestic 脏锚不得触发换锚"
        assert c["888888"]["strategy_ts"] == 12345.0

    @pytest.mark.parametrize("ent,refetch,got", [
        ({"anchor": {"x": 1}, "ts": 1e9 - 1}, True, False),                    # 脏锚:不认命中
        ({"anchor": "sh000300", "anchor_source": "manual", "ts": 1e9 - 1}, True, False),  # 非法源
        ({"anchor": "usINX", "anchor_source": "f10", "ts": 1e9 - 1}, True, False),  # 非 domestic
        ({"anchor": None, "ts": 1e9 - 1}, False, False),                       # 正常 miss:24h TTL
        # ★ round-10 P2:正常 miss 只认 None —— 下面三个 falsy 值是篡改痕迹,不能白等 24h
        ({"anchor": "", "ts": 1e9 - 1}, True, False),
        ({"anchor": 0, "ts": 1e9 - 1}, True, False),
        ({"anchor": False, "ts": 1e9 - 1}, True, False),
        ({"anchor": "sh000300", "anchor_source": "f10", "ts": 1e9 - 1}, False, True),     # 真命中
    ])
    def test_ttl_hit_requires_usable_strategy(self, write_cache, ent, refetch, got):
        """codex round-9 P2(不变量③「不自锁」):TTL 命中判定必须**后验**。

        原写法先按原始 `ent["anchor"]` truthy 选 TTL、再返回可能是 None 的 strategy ——
        脏但非空的锚被当 30 天 hit 却产不出策略:返回 None、触网 0 次,自动修复被这条坏条目
        锁死整整一个 TTL。合法的 `anchor=None`(解析 miss)则仍走 24h 短 TTL,不能一起误杀。
        """
        ar = write_cache({"888888": ent})

        class _Fetcher:
            calls = 0

            def fetch_fund_tracking_index(self, code):
                type(self).calls += 1
                return ""

            def fetch_fund_benchmark(self, code):
                return ""

        f = _Fetcher()
        r = ar.get_resolved_anchor("888888", "某基金", fetcher=f, now=1e9)
        assert (type(f).calls == 1) is refetch
        assert (r is not None) is got

    @pytest.mark.parametrize("huge", [10 ** 309, -(10 ** 400), 10 ** 4096])
    def test_oversized_json_int_ts_does_not_crash(self, write_cache, huge):
        """codex round-9 P3:`math.isfinite(10**309)` **自己抛 OverflowError** —— 310 位整数
        `json.load` 完全解析得出,守门又一次成了崩点。Python int 无上限而 float 有,凡是
        「拿 JSON 整数当浮点用」的地方都有这道坎;先 `float()` 再判有限性。"""
        ar = write_cache({"888888": {"anchor": "sh000300", "anchor_source": "f10", "ts": huge}})
        assert ar._entry_ts({"ts": huge}, 1e9) is None

        class _Fetcher:
            def fetch_fund_tracking_index(self, code): return ""
            def fetch_fund_benchmark(self, code): return ""

        # v1.15.3:重解没找到时保留有效旧锚;超大 ts 不抛、且被修成当前时刻
        assert ar.get_resolved_anchor("888888", "某基金", fetcher=_Fetcher(), now=1e9)["anchor"] == "sh000300"
        assert ar._load()["888888"]["ts"] == 1e9

    def test_dirty_candidate_name_values_cleaned_promotion_survives(self, write_cache):
        """codex round-8 P2:`candidate_names` 的**值**非字符串 → `promotion._norm_index_name`
        的 `.strip()` 抛 AttributeError,打崩整轮晋升评估。清洗后走真 consumer 必须不抛。

        键按 `_entry_candidates` 同口径过 domestic 正则(名只可能来自 resolve_anchor 的
        domestic 候选);值空白视同缺失。
        """
        from core.valuation import promotion
        ar = write_cache({"163816": {"anchor": "sh000300", "ts": 1.0, "candidate_names": {
            "sh000832": {"polluted": True},   # 脏值 → 丢
            "sz159157": "中证A50",             # 合法 → 留
            "bogus": "非法键",                 # 非 domestic 键 → 丢
            "sh000905": "   ",                # 纯空白值 → 丢
            "sh000016": 123,                  # 脏值 → 丢
        }}})
        names = ar.peek_all_shadow_candidate_names().get("163816", {})
        assert names == {"sz159157": "中证A50"}
        assert ar.peek_all_shadow_candidate_names() == {"163816": {"sz159157": "中证A50"}}
        # 真 consumer:清洗后的表喂 evaluate_promotion(内部 _is_mirror → _norm_index_name)
        res = promotion.evaluate_promotion(
            code="163816", name="某转债基金", current_anchor="sh000300",
            current_source="keyword", error_history_n=99,
            candidate_errors={"fit": [{"date": "2026-07-01", "diff": 0.5}]},
            shadow_errors={"sh000832": [{"date": "2026-07-01", "diff": 0.1}],
                           "sz159157": [{"date": "2026-07-01", "diff": 0.1}]},
            candidate_names=names)
        assert res["eligible"] is False and "skip_reason" in res

    @pytest.mark.parametrize("dirty_ts", [float("inf"), float("-inf"), float("nan"),
                                          9e18, True, False, "1000", None, {}, [1]])
    def test_non_finite_or_future_ts_treated_as_expired(self, write_cache, dirty_ts):
        """codex round-8 P3:round-7 的 isinstance 挡不住 Infinity —— `now - inf < ttl` 恒真,
        旧缓存**永久命中**(带外刷新永不触网,`/healthz` 也看不出来)。远期未来 ts 同理。
        bool 单列:`isinstance(True, int)` 会被放过。"""
        ar = write_cache({"888888": {"anchor": "sh000300", "ts": dirty_ts}})

        class _Fetcher:
            calls = 0

            def fetch_fund_tracking_index(self, code):
                type(self).calls += 1
                return ""

            def fetch_fund_benchmark(self, code):
                return ""

        f = _Fetcher()
        ar.get_resolved_anchor("888888", "某基金", fetcher=f, now=1e9)
        assert type(f).calls == 1, "脏 ts 应判过期 → 重解(触网 1 次)"

    @pytest.mark.parametrize("ts,expect_refetch", [(1e9 - 10, False),      # 新鲜
                                                   (1e9 + 3600, False),    # 容差内时钟漂移
                                                   (1e9 + 3 * 86400, True),  # 超容差 → 判脏
                                                   (1e9 - 40 * 86400, True)])  # 真过期
    def test_valid_ts_semantics_unchanged(self, write_cache, ts, expect_refetch):
        """反例:合法 ts 的新鲜 / 过期语义不变,且容下 ±1 天时钟漂移(锁住没扩大拒绝面)。"""
        ar = write_cache({"888888": {"anchor": "sh000300", "ts": ts}})

        class _Fetcher:
            calls = 0

            def fetch_fund_tracking_index(self, code):
                type(self).calls += 1
                return ""

            def fetch_fund_benchmark(self, code):
                return ""

        f = _Fetcher()
        ar.get_resolved_anchor("888888", "某基金", fetcher=f, now=1e9)
        assert (type(f).calls == 1) is expect_refetch

    @pytest.mark.parametrize("dirty", [{"x": 1}, ["sh000300"], 123, True, 1.5, ("sh000300",)])
    def test_dirty_strategy_anchor_in_quant_cache_repaired(self, dirty, override_table):
        """扫同类(round-8 自查,codex 未提):脏 anchor 的另一个入口是 **quant_engine_cache**
        里的存量 strategy —— 它同样可手改,且 `_init_strategies` 对「dict strategy」原样保留。

        下游有 9 处 `anchor in _ANCHOR_CURRENCY` 式**集合成员检查**;不可哈希的脏值
        (dict/list)在那里抛 `TypeError: unhashable type`,整轮 monitor 500。
        ★ round-6 我判过这几处「dict 成员检查对非字符串安全」—— 那只对**可哈希**类型成立,
        对 dict/list 是错的,这条测试就是那个错误结论的回归锁。
        处置同 R27-P2#1(非 dict strategy):没有好锚可保留 → 按缺失重解析。
        """
        from core.valuation import regions
        c = {"163816": {"strategy": {"algo_id": "INDEX", "anchor": dirty, "desc": "某"},
                        "strategy_ts": 12345.0}}
        item = {"code": "163816", "name": "某转债基金"}
        _eng()._init_strategies([item], c)
        strat = c["163816"]["strategy"]
        assert isinstance(strat["anchor"], str) and strat["anchor"]
        assert c["163816"]["strategy_ts"] != 12345.0, "重解析属非等价变更,应刷 ts"
        regions.detect_overseas(item, strat)        # 真 consumer:原先在这里抛 TypeError

    @pytest.mark.parametrize("dirty", [{"x": 1}, ["sh000300"], 123])
    def test_dirty_anchor_reresolve_runs_full_invalidation(self, dirty, override_table):
        """codex round-9 P2:脏锚重解**必须走换锚同款失效范围**。

        ★ 演进(round-8 → round-9):round-8 我不清误差表,理由写的是「脏锚期间攒不出 fit
        样本」——**该理由不成立**。反例正是本例:条目先正常积累了整套样本(`_entry_with_samples`),
        之后才被单独污染 `strategy.anchor`。那些样本一条不少地留着,会继续参与新锚的择源
        打分、offset 自校正与 pending 官方配对。无法证明等价的 strategy 替换 = 换锚口径。
        """
        c = {"163816": _entry_with_samples("sh000832", "中证转债跟踪")}
        c["163816"]["strategy"]["anchor"] = dirty
        _eng()._init_strategies([{"code": "163816", "name": "某转债基金"}], c)
        ent = c["163816"]
        assert isinstance(ent["strategy"]["anchor"], str) and ent["strategy"]["anchor"]
        assert ent["strategy_ts"] != 12345.0, "非等价替换 → 刷 ts"
        for k in _ERR_TABLES + ("actual", "deviation"):
            assert k not in ent, f"{k} 属旧锚派生累积,必须随重解清掉"
        assert ent["model_shadow_errors"]["holding_top10"][0]["diff"] == 0.2, "锚无关数据保留"

    @pytest.mark.parametrize("shape", ["NULL", "ABSENT"])
    def test_null_or_absent_strategy_with_leftovers_invalidates(self, shape, override_table):
        """codex round-11 P2:`entry.get("strategy")` 把「缺键」与「显式 null」合并成 None,
        而非 dict 分支又把 None 排除在外 —— 两种形态都直落冷启动写新锚,却把旧误差表 / pending /
        shadow_errors / 两类当日快照原样留着,随即被静默算给新锚。"""
        c = {"163816": _entry_with_samples("sh000832", "中证转债跟踪")}
        if shape == "NULL":
            c["163816"]["strategy"] = None
        else:
            c["163816"].pop("strategy")
        _eng()._init_strategies([{"code": "163816", "name": "某转债基金"}], c)
        ent = c["163816"]
        assert isinstance(ent["strategy"], dict) and ent["strategy"]["anchor"]
        for k in _ERR_TABLES + ("actual", "deviation"):
            assert k not in ent, f"{k} 属旧锚派生累积,写新策略前必须清"
        assert ent["model_shadow_errors"]["holding_top10"][0]["diff"] == 0.2

    def test_actual_only_entry_is_not_treated_as_leftover(self, override_table):
        """★ 边界(本轮我踩中被既有测试打回,补成显式锁):**只有 actual、还没 strategy** 是
        完全正常的状态(净值先抓到、策略还没推出来)。`actual` 是官方已公布净值 —— **锚无关的
        事实**,不属于「旧锚派生累积」。误清它 = 该基金当轮没 row、金额被悄悄少算。"""
        c = {"007474": {"actual": {"rate": 1.0, "nav": "2.0", "date": "2026-05-08"}}}
        _eng()._init_strategies([{"code": "007474", "name": "华夏创业板成长ETF联接A"}], c)
        assert c["007474"]["actual"]["nav"] == "2.0", "官方净值不得被当成残留清掉"
        assert c["007474"]["strategy"]["anchor"] == "sz399006"

    def test_residual_last_est_is_not_treated_as_leftover(self, override_table):
        """v1.12.7 起旧单槽 last_est 不再迁移、也不属「旧锚派生累积」判据:无 strategy 的
        entry 只残留 last_est 时,冷启动照常写新策略,不触发清表(actual 保留),残留键原样忽略。"""
        c = {"007474": {"actual": {"rate": 1.0, "nav": "2.0", "date": "2026-05-08"},
                        "last_est": {"nav_date": "20260507", "rate": 0.5}}}
        _eng()._init_strategies([{"code": "007474", "name": "华夏创业板成长ETF联接A"}], c)
        assert c["007474"]["strategy"]["anchor"] == "sz399006"
        assert c["007474"]["actual"]["nav"] == "2.0", "只残留 last_est 不得触发清表"
        assert c["007474"]["last_est"] == {"nav_date": "20260507", "rate": 0.5}

    def test_never_written_strategy_keeps_its_accumulation(self, override_table):
        """★ 边界(同上):兜底名基金**长期没有 strategy** 却照常走 `_no_strategy_fallback`
        (纯 GSZ)攒估值,那是正常稳态。清表触发点必须卡在「真要写新策略这一刻」,一进冷启动
        分支就清会让它轮轮饿死。"""
        from core.fund_sanitizer import NAME_REPAIRED_FLAG
        c = {"007474": {"intraday_pnl_snapshot": {"date": "20260602", "est_rate": 0.8},
                        "error_history": [{"diff": 0.5}]}}
        _eng()._init_strategies(
            [{"code": "007474", "name": "007474", NAME_REPAIRED_FLAG: True}], c)
        assert "strategy" not in c["007474"], "兜底名不写策略(前提)"
        assert c["007474"]["intraday_pnl_snapshot"]["est_rate"] == 0.8, "没写新锚就不该清"
        assert c["007474"]["error_history"], "同上"

    @pytest.mark.parametrize("junk", ["junk", 123, ["sh000300"], True, 1.5])
    def test_non_dict_strategy_also_runs_full_invalidation(self, junk, override_table):
        """codex round-10 P2:**整个 strategy 非 dict** 那条路(R27-P2#1)同样要走统一失效链。

        ★ 我上一轮给「只有 anchor 字段坏」补了清表,却漏了紧挨着的这条 —— 单点补丁没扫同类,
        而两者是同一条污染链:旧 actual/deviation、四类误差表、pending 与两个盘中快照
        原样留着,冷启动写入新锚后它们被静默算给新锚(参与择源打分 / offset 自校正 / 官方配对)。
        """
        c = {"163816": _entry_with_samples("sh000832", "中证转债跟踪")}
        c["163816"]["strategy"] = junk
        _eng()._init_strategies([{"code": "163816", "name": "某转债基金"}], c)
        ent = c["163816"]
        assert isinstance(ent["strategy"], dict) and ent["strategy"]["anchor"]
        for k in _ERR_TABLES + ("actual", "deviation"):
            assert k not in ent, f"{k} 属旧锚派生累积,必须随重解清掉"
        assert ent["model_shadow_errors"]["holding_top10"][0]["diff"] == 0.2, "锚无关数据保留"

    def test_dirty_anchor_reresolve_without_replacement_still_invalidates(self, override_table):
        """解析不出替代策略(兜底名 = code → 不许关键字兜底)时:脏 strategy 仍要摘掉,
        旧累积同样要清 —— 否则下一轮冷启动写入新 strategy,这些样本被静默算给新锚。"""
        from core.fund_sanitizer import NAME_REPAIRED_FLAG
        c = {"163816": _entry_with_samples("sh000832", "中证转债跟踪")}
        c["163816"]["strategy"]["anchor"] = {"x": 1}
        # 兜底名标记由投影产生(name 缺失时兜成 code 并打标),它才是 _keyword_fallback_allowed
        # 的真判据 —— 光把 name 写成 code 不够,普通行恒允许兜底。
        _eng()._init_strategies(
            [{"code": "163816", "name": "163816", NAME_REPAIRED_FLAG: True}], c)
        ent = c["163816"]
        assert "strategy" not in ent, "脏 strategy 必须摘掉(留着会打崩下游成员检查)"
        assert "strategy_ts" not in ent
        for k in _ERR_TABLES + ("actual", "deviation"):
            assert k not in ent, f"{k} 应随摘除一并清掉"
        assert "model_shadow_errors" in ent

    @pytest.mark.parametrize("anchor", ["sh000832", "NONE", "", None, "MISSING"])
    def test_sanctioned_strategy_anchor_shapes_untouched(self, anchor, override_table):
        """反例(锁住上一条没扩大拒绝面):合法字符串锚、BOND 的 "NONE"、
        `_no_name_strategy` 正当产出的空串 ""、以及缺键/None,一律保持现状不刷 ts。"""
        strat = {"algo_id": "INDEX", "desc": "某"}
        if anchor != "MISSING":
            strat["anchor"] = anchor
        c = {"163816": {"strategy": strat, "strategy_ts": 12345.0}}
        _eng()._init_strategies([{"code": "163816", "name": "某转债基金"}], c)
        assert c["163816"]["strategy_ts"] == 12345.0, "合法形态不得触发重解析"
        assert c["163816"]["strategy"].get("anchor") == (None if anchor == "MISSING" else anchor)

    def test_dirty_cache_warns_once_per_process(self, write_cache, caplog):
        """告警去重:`_load` 每轮被调 N 次(per-fund peek),脏条目是持久状态,
        不去重会每轮刷 N 条同样 warning。按「根节点 / 条目」两类各一次。"""
        ar = write_cache({"888888": 123})
        with caplog.at_level("WARNING", logger="core.engine.anchor_resolver"):
            for _ in range(5):
                ar._load()
        hits = [r for r in caplog.records if "非 dict" in r.getMessage()]
        assert len(hits) == 1, f"应只告警一次,实际 {len(hits)} 条"
        assert "888888→int" in hits[0].getMessage()


class TestV1924DescValidityForConsumers:
    """codex round-3 P2:desc 正确性兜底必须**走到真正的 consumer**,不能停在
    「_init_strategies 不抛」。两个下游硬消费点各自能崩整轮 monitor:
      - `estimate_one` 末尾的 `desc=strat["desc"]` → 缺键 KeyError;
      - `anchor_adapt.infer_anchor_source`(:79)的 `"转债" in (desc or "")`
        → `123 or ""` 仍是 123 → TypeError。"""

    @staticmethod
    def _consume(strat):
        """把两个硬消费点跑一遍,任一抛异常即视为整轮 monitor 会崩。"""
        from core.valuation import anchor_adapt
        got = strat["desc"]                        # estimate_one 末尾同款硬下标
        anchor_adapt.infer_anchor_source(strat)    # anchor_adapt:79 同款
        return got

    def test_missing_desc_healed_and_consumable(self, override_table):
        """同锚 manual 且**完全缺 desc** —— 原 _heal_anchor_desc 判据不认,直接 return。"""
        c = {"163816": {"strategy": {"algo_id": "INDEX", "anchor": "sh000832",
                                     "anchor_source": "manual"}, "strategy_ts": 12345.0}}
        override_table["163816"] = {"anchor": "sh000832"}
        _eng()._init_strategies([{"code": "163816", "name": "某转债基金"}], c)
        assert self._consume(c["163816"]["strategy"]) == "中证转债跟踪"

    @pytest.mark.parametrize("dirty", [123, True, 1.5, [], {}, "", "   ", None])
    def test_dirty_desc_healed_and_consumable(self, override_table, dirty):
        c = {"888888": {"strategy": {"algo_id": "BASIC", "anchor": "sh000300",
                                     "desc": dirty, "anchor_source": "keyword"},
                        "strategy_ts": 12345.0}}
        _eng()._init_strategies([{"code": "888888", "name": "某基金"}], c)
        got = self._consume(c["888888"]["strategy"])
        assert isinstance(got, str) and got.strip()
        assert got == "沪深300拟合", "表内有真文案 → 直接到位"

    @pytest.mark.parametrize("anchor", ["", "MISSING"])
    def test_no_usable_anchor_falls_back_to_placeholder(self, override_table, anchor):
        """anchor 无可用值 + desc 脏 → 退「名称待补全」,消费点仍不炸。

        ★ 演进(round-3 → round-8):本例原用 `anchor=999`,而 round-8 起**脏类型**的 anchor
        会在 `_init_strategies` 就被判「没有好锚可保留」→ 整条重解析,根本走不到 `_safe_desc`
        的占位兜底。改用 round-8 明确放行的两种正当形态 —— 空串(`_no_name_strategy` 的产物)
        与缺键(存量 cache 合法形态);它们才是「anchor 无可用值但策略保留下来」的真实可达路径,
        也正是 `_safe_desc` 那条 `isinstance` / `_is_valid_anchor` 双重回落还必须存在的理由。
        """
        strat = {"algo_id": "BASIC", "desc": None, "anchor_source": "keyword"}
        if anchor != "MISSING":
            strat["anchor"] = anchor
        c = {"888888": {"strategy": strat, "strategy_ts": 12345.0}}
        _eng()._init_strategies([{"code": "888888", "name": "某基金"}], c)
        assert self._consume(c["888888"]["strategy"]) == "名称待补全"

    def test_unregistered_anchor_gets_bootstrap_then_consumable(self, override_table):
        """锚未登记 → 回落兜底形状(仍是合法 str,可消费),后续有真候选时还能被自愈升级。"""
        c = {"888888": {"strategy": {"algo_id": "INDEX", "anchor": "sh999999", "desc": 123,
                                     "anchor_source": "manual"}, "strategy_ts": 12345.0}}
        _eng()._init_strategies([{"code": "888888", "name": "某基金"}], c)
        strat = c["888888"]["strategy"]
        assert self._consume(strat) == "sh999999 拟合"
        assert _eng()._is_bootstrap_desc(strat["desc"], "sh999999"), "应仍是可升级的兜底形状"

    def test_valid_desc_untouched(self, override_table):
        c = {"888888": {"strategy": {"algo_id": "INDEX", "anchor": "sh000832",
                                     "desc": "我的真文案", "anchor_source": "manual"},
                        "strategy_ts": 12345.0}}
        _eng()._init_strategies([{"code": "888888", "name": "某基金"}], c)
        assert self._consume(c["888888"]["strategy"]) == "我的真文案"
        assert c["888888"]["strategy_ts"] == 12345.0, "纯改展示字段,不刷 ts"

    def test_reaches_real_typeerror_branch(self, monkeypatch, override_table):
        """codex round-4 P3:上面几例都预置了 anchor_source,`infer_anchor_source` 在
        「src 非空」处提前返回,**根本没走到**第 79 行的 `"转债" in desc`。这一例走到:
        缺 anchor_source + name 是 sanitizer 兜底值 → `_keyword_fallback_allowed` False →
        `_backfill_anchor_source` 整条押后(provenance 晚补无损,错补是跨用户假事实)→
        anchor_source 仍缺 → 判定落到 `anchor == "sh000300" and algo == "BASIC"` 分支,
        真正执行 `"转债" in (desc or "")`。修前 desc=123 在此抛 TypeError。"""
        from core.fund_sanitizer import NAME_REPAIRED_FLAG
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved", lambda: {})
        c = {"888888": {"strategy": {"algo_id": "BASIC", "anchor": "sh000300", "desc": 123},
                        "strategy_ts": 12345.0}}
        item = {"code": "888888", "name": "888888", NAME_REPAIRED_FLAG: True}
        _eng()._init_strategies([item], c)
        strat = c["888888"]["strategy"]
        assert "anchor_source" not in strat, "backfill 应按设计押后,否则走不到目标分支"
        assert strat["desc"] == "沪深300拟合", "desc 已被正确性兜底修好"
        from core.valuation import anchor_adapt
        assert anchor_adapt.infer_anchor_source(strat) == anchor_adapt.SOURCE_DEFAULT

    @pytest.mark.parametrize("anchor,expected", [
        ("NONE", "固收类"),          # BOND 合法哨兵 → 真文案,不是「NONE 拟合」
        ("sh000832", "中证转债跟踪"),  # 表内登记 → 一步到位
        ("sh999999", "sh999999 拟合"),  # 合法 domestic 未登记 → 兜底形状(可后续升级)
        ("bogus", "名称待补全"),       # 非法码 → 占位串
        ("   ", "名称待补全"),         # 空白 → 占位串
        ("", "名称待补全"),
        (None, "名称待补全"),
        (999, "名称待补全"),
    ])
    def test_safe_desc_three_tiers(self, anchor, expected):
        """codex round-4 P3:初版只挡非字符串与空串,`"   "`/`"bogus"`/`"NONE"` 会产出
        「    拟合」「bogus 拟合」「NONE 拟合」这类垃圾串 —— 契约比实现强。收紧后三档清晰。"""
        assert _eng()._safe_desc(anchor) == expected

    def test_bond_sentinel_dirty_desc_falls_back_to_fixed_income(self, override_table):
        """BOND 哨兵的真实可达路径:desc 脏 → `_ensure_valid_desc` 回落「固收类」。

        ★ 不测「存量『NONE 拟合』被自愈升级」—— 那个形态**不可达**且自愈也到不了:
        ①BOND 冷启动走 `anchor_catalog` 的 `AnchorRule(("债",...), "NONE", "固收类")`,
          desc 直接是真文案,不经 `_desc_for_anchor`;
        ②override 配 anchor="NONE" 会被 `_is_valid_anchor` 判非法、在显式分支就 continue;
        ③resolver 不产出 NONE。
        而 `_heal_anchor_desc` 只挂在 manual / F10 两条**有候选信息**的分支上,
        「无 override + resolver miss」的债基根本不走那里。故此处只锁兜底正确性。"""
        c = {"888888": {"strategy": {"algo_id": "BOND", "anchor": "NONE",
                                     "desc": 123, "anchor_source": "keyword"},
                        "strategy_ts": 12345.0}}
        _eng()._init_strategies([{"code": "888888", "name": "某债券基金"}], c)
        assert c["888888"]["strategy"]["desc"] == "固收类", "不得回落成「NONE 拟合」"
        assert self._consume(c["888888"]["strategy"]) == "固收类"


class TestV1924DescPickOnCreate:
    """v1.9.24 round-2 自审扫同类:strategy **生成**路径(冷启动 / 换锚)的 desc 择取。
    原本是裸 `X.get("desc") or _desc_for_anchor(...)` —— `or` 只挡 falsy,脏类型会原样
    落盘、经 `estimate_one` 的 `desc=strat["desc"]` 透出前端,且此后 `_is_bootstrap_desc`
    不认(非 str)连自愈都修不掉。与 P2-2 同根因,守门覆盖到底。"""

    NAME = "某转债基金"

    def test_cold_start_dirty_override_desc_falls_back(self, override_table):
        override_table["163816"] = {"anchor": "sh000832", "desc": 12345}
        c = {}
        _eng()._init_strategies([{"code": "163816", "name": self.NAME}], c)
        assert c["163816"]["strategy"]["desc"] == "中证转债跟踪", "脏候选弃用 → 表内真文案"

    def test_cold_start_bootstrap_shaped_override_desc_falls_back(self, override_table):
        override_table["163816"] = {"anchor": "sh000832", "desc": "sh000832跟踪"}
        c = {}
        _eng()._init_strategies([{"code": "163816", "name": self.NAME}], c)
        assert c["163816"]["strategy"]["desc"] == "中证转债跟踪"

    def test_cold_start_real_override_desc_kept(self, override_table):
        override_table["163816"] = {"anchor": "sh000832", "desc": "我的真文案"}
        c = {}
        _eng()._init_strategies([{"code": "163816", "name": self.NAME}], c)
        assert c["163816"]["strategy"]["desc"] == "我的真文案"

    def test_cold_start_unregistered_anchor_keeps_bootstrap(self, override_table):
        """锚未登记 + 脏候选 → 回落兜底串:不编造文案,也不让脏值落盘。"""
        override_table["888888"] = {"anchor": "sh999999", "desc": 12345}
        c = {}
        _eng()._init_strategies([{"code": "888888", "name": "某基金"}], c)
        assert c["888888"]["strategy"]["desc"] == "sh999999 拟合"

    def test_anchor_change_dirty_desc_falls_back(self, override_table):
        """换锚(非等价变更)路径同样守门,且不影响清表语义。"""
        entry = _entry_with_samples("sh000300", "沪深300拟合")
        entry["strategy"]["anchor_source"] = "keyword"
        c = {"163816": entry}
        override_table["163816"] = {"anchor": "sh000832", "desc": 12345}
        _eng()._init_strategies([{"code": "163816", "name": self.NAME}], c)
        strat = c["163816"]["strategy"]
        assert strat["anchor"] == "sh000832"
        assert strat["desc"] == "中证转债跟踪"
        for k in _ERR_TABLES:
            assert k not in c["163816"], f"{k} 应随换锚清空"


class TestV1924AnchorDescHealCrossSource:
    'codex round-2 P2-1:provenance **异源升级**执行在 `_heal_anchor_desc` 之前,且原本。'

    def _cache(self, desc, source, anchor="sh999999"):
        return {"888888": {"strategy": {"algo_id": "INDEX", "anchor": anchor,
                                        "desc": desc, "anchor_source": source},
                           "strategy_ts": 12345.0}}

    def _patch_resolver(self, monkeypatch, desc, tracking, anchor="sh999999"):
        monkeypatch.setattr(
            "core.engine.monitor.peek_all_resolved",
            lambda: {"888888": {"algo_id": "INDEX", "anchor": anchor, "desc": desc,
                                  "anchor_source": "f10", "tracking": tracking}})

    def test_keyword_to_f10_bad_candidate_keeps_bootstrap(self, monkeypatch, override_table):
        """keyword→f10 + resolver 合成串 + 锚未登记 → 保持原兜底串(不 churn),
        但 provenance 仍照常升级。"""
        self._patch_resolver(monkeypatch, "sh999999跟踪", None)
        c = self._cache("sh999999 拟合", "keyword")
        _eng()._init_strategies([{"code": "888888", "name": "某某指数基金"}], c)
        strat = c["888888"]["strategy"]
        assert strat["desc"] == "sh999999 拟合"
        assert strat["anchor_source"] == "f10", "provenance 升级不受 desc 守门影响"

    def test_keyword_to_f10_bad_candidate_keeps_real_desc(self, monkeypatch, override_table):
        """最严重场景:存量真文案不得被 resolver 合成串覆盖。"""
        self._patch_resolver(monkeypatch, "sh999999跟踪", None)
        c = self._cache("我的真文案", "keyword")
        _eng()._init_strategies([{"code": "888888", "name": "某某指数基金"}], c)
        assert c["888888"]["strategy"]["desc"] == "我的真文案"

    def test_keyword_to_f10_real_candidate_adopted(self, monkeypatch, override_table):
        """候选是真名 → 照常采用,收紧守门不得丢掉正常升级能力。"""
        self._patch_resolver(monkeypatch, "中证某某指数跟踪", "中证某某指数")
        c = self._cache("sh999999 拟合", "keyword")
        _eng()._init_strategies([{"code": "888888", "name": "某某指数基金"}], c)
        assert c["888888"]["strategy"]["desc"] == "中证某某指数跟踪"

    def test_keyword_to_manual_bad_candidate_falls_back_to_table(self, override_table):
        """keyword→manual 异源:override 手写 desc 命中兜底形状 → 弃用,回落表内文案。"""
        c = self._cache("sh000832 拟合", "keyword", anchor="sh000832")
        override_table["888888"] = {"anchor": "sh000832", "desc": "sh000832跟踪"}
        _eng()._init_strategies([{"code": "888888", "name": "某转债基金"}], c)
        strat = c["888888"]["strategy"]
        assert strat["desc"] == "中证转债跟踪"
        assert strat["anchor_source"] == "manual"

    def test_keyword_to_manual_real_desc_kept(self, override_table):
        """manual 异源 + 原值真文案 + override 无 desc → 保持原值。"""
        c = self._cache("我的真文案", "keyword", anchor="sh000832")
        override_table["888888"] = {"anchor": "sh000832"}
        _eng()._init_strategies([{"code": "888888", "name": "某转债基金"}], c)
        assert c["888888"]["strategy"]["desc"] == "我的真文案"


class TestV1924AnchorDescHealF10:
    """codex round-1 P3:F10 自动锚同锚同源路径的自愈边界。resolver 的 desc 时真时假
    (`anchor_resolver._entry_to_strategy`:226 有 tracking 才是真名,否则合成
    f"{anchor}跟踪"),故不能无条件采用。"""

    NAME = "某某指数增强基金"

    def _entry(self, anchor, desc, ts=12345.0):
        ent = _entry_with_samples(anchor, desc, ts=ts)
        ent["strategy"]["anchor_source"] = "f10"   # 与 resolver 同源 → 走同锚同源分支
        return ent

    def _patch_resolver(self, monkeypatch, anchor, desc, tracking):
        monkeypatch.setattr(
            "core.engine.monitor.peek_all_resolved",
            lambda: {code: {"algo_id": "INDEX", "anchor": anchor, "desc": desc,
                            "anchor_source": "f10", "tracking": tracking}
                     for code in ("888888", "163816")})

    def test_resolver_real_name_adopted(self, monkeypatch, override_table):
        """resolver 有 tracking → desc 是真名,直接采用(锚没登记 _ANCHOR_DESC 也能修)。"""
        self._patch_resolver(monkeypatch, "sh999999", "中证某某指数跟踪", "中证某某指数")
        c = {"888888": self._entry("sh999999", "sh999999 拟合")}
        _eng()._init_strategies([{"code": "888888", "name": self.NAME}], c)
        ent = c["888888"]
        assert ent["strategy"]["desc"] == "中证某某指数跟踪"
        assert ent["strategy"]["anchor"] == "sh999999"
        assert ent["strategy_ts"] == 12345.0, "同锚不刷 ts"
        for k in _ERR_TABLES:
            assert k in ent, f"{k} 不应被清"

    def test_synthesized_desc_not_churned(self, monkeypatch, override_table):
        """P3 核心:resolver 无 tracking → 合成 f"{anchor}跟踪",锚又未登记 →
        **真 noop**,不得把「拟合」兜底串 churn 成「跟踪」兜底串(两者都在显 qt_code)。"""
        self._patch_resolver(monkeypatch, "sh999999", "sh999999跟踪", None)
        c = {"888888": self._entry("sh999999", "sh999999 拟合")}
        _eng()._init_strategies([{"code": "888888", "name": self.NAME}], c)
        assert c["888888"]["strategy"]["desc"] == "sh999999 拟合", "两个都是兜底串,不 churn"

    def test_synthesized_desc_falls_back_to_table(self, monkeypatch, override_table):
        """resolver 合成串被守门②弃用,但锚已登记 → 回落 _ANCHOR_DESC 真文案。"""
        self._patch_resolver(monkeypatch, "sh000832", "sh000832跟踪", None)
        c = {"163816": self._entry("sh000832", "sh000832 拟合")}
        _eng()._init_strategies([{"code": "163816", "name": self.NAME}], c)
        assert c["163816"]["strategy"]["desc"] == "中证转债跟踪"

    def test_real_desc_never_overwritten(self, monkeypatch, override_table):
        """现值已是真文案 → 守门①拦住,resolver 名不覆盖它。"""
        self._patch_resolver(monkeypatch, "sh000832", "中证某某指数跟踪", "中证某某指数")
        c = {"163816": self._entry("sh000832", "示例自定义文案")}
        _eng()._init_strategies([{"code": "163816", "name": self.NAME}], c)
        assert c["163816"]["strategy"]["desc"] == "示例自定义文案"


class TestToshoMismatchMigration:
    """codex R4-#2:裸「东证」误配定向迁移 —— R3-#5 收紧关键词只在冷启动生效,已持久化的
    误配策略(东证融汇系 keyword→sh513880 日股锚)须一次性回正并清误差表 forward 重攒。"""

    TOSHO_NAME = "东证融汇成长优选混合A"

    def _init(self, cache, name=None):
        from unittest.mock import patch
        with patch("core.engine.monitor.peek_all_resolved", return_value={}):
            _eng()._init_strategies([{"code": "970001", "name": name or self.TOSHO_NAME}], cache)

    def _fresh_strategy(self):
        """冷启动同名基金得到的完整策略(迁移结果应与之一致,codex R5-#3)。"""
        cache = {}
        self._init(cache)
        return cache["970001"]["strategy"]

    def test_persisted_mismatch_migrated_and_tables_cleared(self):
        # persisted-cache:旧签名(keyword→sh513880/日股跟踪)+ 已积累误差表 → 迁移走关键字
        # 重算(现表无裸东证 → 沪深300 兜底)+ _ERR_TABLES 全清。
        entry = _entry_with_samples("sh513880", "日股跟踪")
        entry["strategy"]["anchor_source"] = "keyword"
        cache = {"970001": entry}
        self._init(cache)
        strat = cache["970001"]["strategy"]
        assert strat["anchor"] != "sh513880"
        assert strat["anchor"] == "sh000300"          # 混合基金无关键字 → 宽基兜底
        # codex R5-#3:迁移 = 完整冷启动策略(algo_id 等一并回正,不再硬编 INDEX)
        fresh = self._fresh_strategy()
        for k in ("algo_id", "anchor", "anchor_source", "desc"):
            assert strat.get(k) == fresh.get(k), f"迁移结果 {k} 应与冷启动一致"
        for k in _ERR_TABLES:
            assert k not in cache["970001"], f"{k} 应随换锚清空"

    def test_legacy_cache_without_source_preserved_on_resolver_miss(self):
        # round-9 P1:v1.7.0 的 F10/手动路径与旧 keyword 都不落 anchor_source,无来源记录
        # 无法安全区分。resolver miss 时按「只升级不降级」保留锚与误差表,不得猜成名称误配。
        entry = _entry_with_samples("sh513880", "日股跟踪")
        assert "anchor_source" not in entry["strategy"]
        cache = {"970001": entry}
        self._init(cache)
        assert cache["970001"]["strategy"]["anchor"] == "sh513880"
        for k in _ERR_TABLES:
            assert k in cache["970001"], f"{k} 不得在来源不明时被清空"

    def test_f10_source_not_migrated_on_resolver_miss(self):
        # codex R5-#1(红线回归锁):F10 权威解析出的日股锚,resolver 本轮 miss 时必须保留 ——
        # 「解析 miss 只升级不降级」铁律(2026-06-18 reconcile 教训),误配面仅历史 keyword。
        for src in ("f10", "f10_benchmark"):
            entry = _entry_with_samples("sh513880", "日股跟踪")
            entry["strategy"]["anchor_source"] = src
            cache = {"970001": entry}
            self._init(cache)
            assert cache["970001"]["strategy"]["anchor"] == "sh513880", f"{src} 不得被降级"
            assert cache["970001"]["strategy"]["anchor_source"] == src
            assert "error_history" in cache["970001"], f"{src} 误差表不得被清"

    def test_fresh_cache_cold_start_not_jp_anchor(self):
        # fresh-cache:冷启动直接按现表(裸东证已删)→ 不再落日股锚。
        cache = {}
        self._init(cache)
        assert cache["970001"]["strategy"]["anchor"] != "sh513880"

    def test_real_topix_fund_not_migrated(self):
        # 反例:真日股基金(名称含「东证指数」)persisted sh513880 → 不迁移。
        entry = _entry_with_samples("sh513880", "日股跟踪")
        entry["strategy"]["anchor_source"] = "keyword"
        cache = {"970002": entry}
        from unittest.mock import patch
        with patch("core.engine.monitor.peek_all_resolved", return_value={}):
            _eng()._init_strategies([{"code": "970002", "name": "华安东证指数ETF联接"}], cache)
        assert cache["970002"]["strategy"]["anchor"] == "sh513880"
        assert "error_history" in cache["970002"]     # 表未清

    def test_manual_anchor_not_migrated(self):
        # 反例:手动锚(anchor_source=manual)尊重用户,不迁移。
        entry = _entry_with_samples("sh513880", "日股跟踪")
        entry["strategy"]["anchor_source"] = "manual"
        cache = {"970001": entry}
        self._init(cache)
        assert cache["970001"]["strategy"]["anchor"] == "sh513880"

    def test_fixed_income_tosho_name_migrates_to_bond(self):
        # 预审加固:固收名(含「债券」)的东证误配 → 迁到冷启动同款 BOND/NONE(anchor="NONE"
        # 是 BOND 合法哨兵,与显式路径的 _is_valid_anchor 拒绝语义不同,放行)。
        entry = _entry_with_samples("sh513880", "日股跟踪")
        entry["strategy"]["anchor_source"] = "keyword"
        cache = {"970001": entry}
        self._init(cache, name="东证融汇稳健债券A")
        strat = cache["970001"]["strategy"]
        assert strat["algo_id"] == "BOND" and strat["anchor"] == "NONE"
        for k in _ERR_TABLES:
            assert k not in cache["970001"]

    def test_tosho_etf_or_lianjie_name_not_migrated(self):
        # 预审加固:名称含 ETF/联接(真 TOPIX 基金命名惯例,即便缺「指数/日本/日经」)→ 不迁移,
        # 防旧裸「东证」规则正确命中的日股基金被降级(「只升级不降级」铁律同源)。
        for nm in ("XX东证ETF联接", "华安东证ETF"):
            entry = _entry_with_samples("sh513880", "日股跟踪")
            entry["strategy"]["anchor_source"] = "keyword"
            cache = {"970001": entry}
            self._init(cache, name=nm)
            assert cache["970001"]["strategy"]["anchor"] == "sh513880", nm
            assert "error_history" in cache["970001"], nm

    def test_empty_string_source_preserved_as_unknown(self):
        # 空串与缺字段同属来源不明,不能证明是 keyword;backfill 可补 provenance,但不得换锚清表。
        entry = _entry_with_samples("sh513880", "日股跟踪")
        entry["strategy"]["anchor_source"] = ""
        cache = {"970001": entry}
        self._init(cache)
        assert cache["970001"]["strategy"]["anchor"] == "sh513880"
        for k in _ERR_TABLES:
            assert k in cache["970001"]

    # ── T46(v1.10.17):三处补强 ──────────────────────────────────────────
    def test_migration_with_explicit_empty_overrides_table(self, override_table):
        # 显式 mock 掉 load_overrides(内存空表):迁移判断不依赖开发机 data/anchor_overrides.json
        # 的现状;裸东证 keyword 误配在空 overrides 下照迁、误差表照清。
        entry = _entry_with_samples("sh513880", "日股跟踪")
        entry["strategy"]["anchor_source"] = "keyword"
        cache = {"970001": entry}
        self._init(cache)
        assert cache["970001"]["strategy"]["anchor"] == self._fresh_strategy()["anchor"] != "sh513880"
        for k in _ERR_TABLES:
            assert k not in cache["970001"]

    def test_migration_with_explicit_overrides_for_other_fund_only(self, override_table):
        # 表里登记的是别的基金:本基金仍走「无显式锚」分支 → 迁移;登记基金不受影响。
        override_table["970009"] = {"anchor": "sh000300", "desc": "沪深300"}
        entry = _entry_with_samples("sh513880", "日股跟踪")
        entry["strategy"]["anchor_source"] = "keyword"
        cache = {"970001": entry}
        self._init(cache)
        assert cache["970001"]["strategy"]["anchor"] != "sh513880"

    @pytest.mark.parametrize("dirty_strategy", ["junk", 123, ["sh513880"], None])
    def test_dirty_strategy_container_with_tosho_name_does_not_crash(self, dirty_strategy, override_table):
        # 脏 cache 类型守门:strategy 非 dict 时迁移分支的 isinstance 守门与 R27 重建分支协作,
        # 不崩、最终落一个合法策略(冷启动同款,非日股锚)。
        cache = {"970001": {"strategy": dirty_strategy, "error_history": [{"date": "2026-05-28", "diff": 0.5}]}}
        self._init(cache)
        strat = cache["970001"]["strategy"]
        assert isinstance(strat, dict) and strat["anchor"] != "sh513880"

    @pytest.mark.parametrize("dirty_anchor", [{"a": 1}, ["sh513880"], 513880])
    def test_dirty_anchor_type_with_tosho_name_reparsed(self, dirty_anchor, override_table):
        # anchor 本身脏类型(不可哈希 / int)→ 走「脏锚重解析」分支,不进 == sh513880 的迁移判断,
        # 结果同样是合法策略且旧累积被清。
        entry = _entry_with_samples(dirty_anchor, "日股跟踪")
        entry["strategy"]["anchor_source"] = "keyword"
        cache = {"970001": entry}
        self._init(cache)
        strat = cache["970001"]["strategy"]
        assert isinstance(strat.get("anchor"), str) and strat["anchor"] != "sh513880"
        assert "error_history" not in cache["970001"]

    @pytest.mark.parametrize("name", [
        "XX东证指数增强A",      # 只命中「东证指数」
        "东证日本精选混合",      # 只命中「日本」
        "东证日经225跟踪",       # 只命中「日经」
    ])
    def test_each_exemption_word_alone_blocks_migration(self, name, override_table):
        # 豁免词独立测试:每个词单独出现即豁免(既有用例的名称同时含多个词,分不清是谁起作用)。
        entry = _entry_with_samples("sh513880", "日股跟踪")
        entry["strategy"]["anchor_source"] = "keyword"
        cache = {"970001": entry}
        self._init(cache, name=name)
        assert cache["970001"]["strategy"]["anchor"] == "sh513880", name
        assert "error_history" in cache["970001"], name


class TestV1925SingleSourcePredicates:
    """v1.9.25 codex round-11:按类收口后,判据必须只有一份实现 —— 本类锁住「没有第二份」。

    round-10 只在一处把 domestic 判据的 `match` 换成 `fullmatch`,round-11 立刻扫出剩下 6 处
    照旧放行 `"sh000300\\n"`(解析产出 / 影子候选 / 候选名 / 手动锚守门 / 晋升守门)。
    根因不是漏改,是**同一判据有四份正则实现**。收成 `config.is_domestic_qt` 后,这类
    「改了一处漏五处」在结构上不再可能。
    """

    def test_no_second_domestic_regex_in_repo(self):
        """全库不得再出现第二份 domestic 正则(防将来有人又抄一份)。

        v1.13.6 放行 `bj` 后判据变成 `(sh|sz|bj)`:扫描式同步放宽到「sh / sz / bj 任意 ≥2 个的
        前缀交替组,捕获或非捕获」,否则旧式 `\\(sh\\|sz\\)` 在真源改写后一处都扫不到、守门静默失效。
        `core/benchmark_catalog.py` 的 `(?:sh|sz)` 是**另一条判据**(只把中证指数映射到官网全收益
        目录,bj 指数须 fail closed),显式登记为已知例外,其余命中一律算第二份实现。
        """
        import pathlib
        import re
        root = pathlib.Path(__file__).resolve().parent.parent
        pat = re.compile(
            r"re\.compile\(\s*r?[\"'][^\"']*\((?:\?:)?(?:sh|sz|bj)(?:\|(?:sh|sz|bj))+\)")
        offenders = []
        for p in list(root.glob("core/**/*.py")) + list(root.glob("web/**/*.py")) \
                + list(root.glob("scripts/*.py")):
            if "__pycache__" in str(p):
                continue
            for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
                if pat.search(line):
                    offenders.append(str(p.relative_to(root)))
        assert sorted(offenders) == ["core/benchmark_catalog.py", "core/config.py"], \
            f"domestic 判据出现第二份实现: {offenders}"

    @pytest.mark.parametrize("value,expect", [
        ("sh000300", True), ("sz159157", True), ("sh999999", True),
        ("sh000300\n", False),   # `$` 允许末尾换行 —— match 会放过,fullmatch 不会
        (" sh000300", False), ("sh000300 ", False), ("SH000300", False),
        ("sh00030", False), ("sh0003000", False), ("usINX", False), ("hkHSI", False),
        (None, False), (123, False), ({"a": 1}, False), ([], False), ("", False),
        # v1.13.6 北交所:bj + 6 位放行,其余形状照旧 fullmatch 拒绝。
        ("bj899050", True), ("bj899050\n", False), ("bj12345", False), ("BJ899050", False),
        ("bj8990500", False), (" bj899050", False), ("nq899050", False),
    ])
    def test_is_domestic_qt_contract(self, value, expect):
        from core.config import is_domestic_qt
        assert is_domestic_qt(value) is expect

    def test_promoted_source_literal_matches_anchor_adapt(self):
        """`promotion.PROMOTED_SOURCE` 与 `anchor_adapt.SOURCE_SHADOW_PROMOTED` 是同一字面量,
        分处两个模块,锁住不许漂(白名单少一个值就会把合法晋升锚判成篡改)。"""
        from core.valuation import anchor_adapt, promotion
        assert promotion.PROMOTED_SOURCE == anchor_adapt.SOURCE_SHADOW_PROMOTED
        assert anchor_adapt.is_valid_anchor_source(promotion.PROMOTED_SOURCE)

    @pytest.mark.parametrize("value,absent", [
        (None, True), ("", True),
        (False, False), (0, False), (0.0, False), ([], False), ({}, False), ("manual", False),
    ])
    def test_is_absent_anchor_source_contract(self, value, absent):
        """falsy ≠ 缺失 —— 这条判据错一次就是「篡改条目被补成 manual」。"""
        from core.valuation import anchor_adapt
        assert anchor_adapt.is_absent_anchor_source(value) is absent

    @pytest.mark.parametrize("dirty", ["bogus", "manual_x", 123, {"a": 1}, [1], True, 0.5])
    def test_infer_anchor_source_ignores_invalid_recorded_value(self, dirty):
        """`infer_anchor_source` 自身也不许回带非法值。

        ★ 这条必须**直接测该函数**:monitor 侧的净化器会先一步剥掉脏 source,走 `_init_strategies`
        的测试根本触达不到这个分支(变异验证实测:撤掉本守门,那些测试仍全绿)。
        ★★ 更正(codex round-12 P3):初版这里写「web 只读聚合会读到未净化 cache」——**没有那个
        consumer**,我没核就写了。本函数的真实 consumer 只有 monitor 自己(payload 组装处的
        `strat.get("anchor_source") or infer_anchor_source(strat)`)。真正漏守的是**晋升脚本**:
        它从 cache 原样取 anchor_source 喂 `evaluate_promotion`,已在那边补总守门 + 走
        `_evaluate_all` 真实链的回归锁。本条保留为该函数自身的契约锁。
        """
        from core.valuation import anchor_adapt
        got = anchor_adapt.infer_anchor_source(
            {"algo_id": "INDEX", "anchor": "sh000832", "anchor_source": dirty})
        assert got in ("keyword", "default", "none"), f"非法 source 不得回带({got!r})"
        assert anchor_adapt.derive_adapt_status(got, "high", 99) != "exact"

    @pytest.mark.parametrize("src", ["manual", "f10", "f10_benchmark", "keyword",
                                     "default", "none", "shadow_promoted"])
    def test_infer_anchor_source_keeps_valid_value(self, src):
        """反例:七个合法来源一律原样回带(白名单漏一个就会把合法条目当篡改)。"""
        from core.valuation import anchor_adapt
        assert anchor_adapt.infer_anchor_source(
            {"algo_id": "INDEX", "anchor": "sh000832", "anchor_source": src}) == src


class TestV1925DirtySourceDoesNotTriggerMigration:
    'codex round-12 P2:**净化必须晚于「原始来源」取值** —— 这是我 round-11 亲手引入的回归。'

    NAME = "东证融汇丰盈混合"

    @staticmethod
    def _entry(source):
        return {"012345": {
            "strategy": {"algo_id": "INDEX", "anchor": "sh513880", "desc": "日经225跟踪",
                         "anchor_source": source},
            "strategy_ts": 12345.0,
            "error_history": [{"date": "2026-07-01", "diff": 0.5}],
            "candidate_errors": {"fit": [{"date": "2026-07-01", "diff": 0.5}]},
            "shadow_errors": {"sh000832": [{"date": "2026-07-01", "diff": 0.1}]},
            "pending_estimates": {"20260601": {"rate": 1.0}},
        }}

    @pytest.mark.parametrize("dirty", [{"a": 1}, ["x"], 123, True, "bogus", False, 0])
    def test_dirty_source_must_not_migrate(self, dirty, override_table):
        c = self._entry(dirty)
        engine = _eng()
        engine._init_strategies([{"code": "012345", "name": self.NAME}], c)
        # 模拟持久化后下一轮重读，净化来源也不能升级为原始 keyword 证据。
        c = json.loads(json.dumps(c))
        engine._init_strategies([{"code": "012345", "name": self.NAME}], c)
        assert c["012345"]["strategy"]["anchor"] == "sh513880", "脏来源不得触发东证定向迁移"
        for k in ("error_history", "candidate_errors", "shadow_errors", "pending_estimates"):
            assert k in c["012345"], f"{k} 不该被误清(没有真的换锚)"

    def test_genuine_keyword_still_migrates(self, override_table):
        """反例:真正的 `keyword` 来源仍走设计内的定向迁移(锁住没把正常路径一起挡掉)。"""
        c = self._entry("keyword")
        _eng()._init_strategies([{"code": "012345", "name": self.NAME}], c)
        assert c["012345"]["strategy"]["anchor"] == "sh000300", "合法 keyword 该迁移"


_ENERGY_PRODUCTS = [
    ("023145", "汇添富中证油气资源ETF发起式联接C", "sz159309"),
    ("008828", "建信易盛郑商所能源化工期货ETF联接C", "sz159981"),
    ("010806", "东财新能源车C", "sz159637"),
    ("011513", "天弘中证新能源车C", "sz399976"),
    ("009068", "国泰中证新能源汽车ETF联接C", "sz159806"),
    ("013180", "广发国证新能源车电池ETF联接C", "sz159755"),
]


class TestDomesticEnergyPersistedMigration:
    @pytest.mark.parametrize("code,name,anchor", _ENERGY_PRODUCTS)
    def test_verified_old_keyword_migrates_once(self, override_table, monkeypatch, code, name, anchor):
        """已核产品旧锚派生表清除一次，新锚前向样本与独立影子样本保留。"""
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved", lambda: {})
        entry = _entry_with_samples("sz159690", "油气能源跟踪")
        entry["strategy"]["anchor_source"] = "keyword"
        cache = {code: entry}
        engine = _eng()
        engine._init_strategies([{"code": code, "name": name}], cache)
        assert entry["strategy"]["anchor"] == anchor
        assert entry["strategy"]["anchor_source"] == "keyword"
        assert entry["strategy"]["algo_id"] == "INDEX"
        for key in _ERR_TABLES:
            assert key not in entry
        assert entry["model_shadow_errors"]["holding_top10"]

        entry["error_history"] = [{"date": "2026-10-12", "diff": 0.1}]
        migrated_ts = entry["strategy_ts"]
        engine._init_strategies([{"code": code, "name": name}], cache)
        assert entry["error_history"] == [{"date": "2026-10-12", "diff": 0.1}]
        assert entry["strategy_ts"] == migrated_ts

    @pytest.mark.parametrize("source", ["manual", "f10", "f10_benchmark", "default", None, "", {}])
    def test_other_provenance_preserved(self, override_table, monkeypatch, source):
        """来源不明或非关键词的旧策略不能猜测为可迁移。"""
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved", lambda: {})
        entry = _entry_with_samples("sz159690", "油气能源跟踪")
        entry["strategy"]["anchor_source"] = source
        engine = _eng()
        cache = {"010806": entry}
        engine._init_strategies([{"code": "010806", "name": "东财新能源车C"}], cache)
        cache = json.loads(json.dumps(cache))
        engine._init_strategies([{"code": "010806", "name": "东财新能源车C"}], cache)
        entry = cache["010806"]
        assert entry["strategy"]["anchor"] == "sz159690"
        assert entry["strategy_ts"] == 12345.0
        assert entry["error_history"]

    @pytest.mark.parametrize("code,name,desc,repaired", [
        ("999999", "东财新能源车C", "油气能源跟踪", False),
        ("010806", "某某新能源车", "油气能源跟踪", False),
        ("010806", "原油基金", "油气能源跟踪", False),
        ("010806", "东财新能源车C", "用户自定说明", False),
        ("010806", "东财新能源车C", None, False),
        ("010806", "东财新能源车C", "油气能源跟踪", True),
    ])
    def test_unverified_signature_preserved(self, override_table, monkeypatch, code, name, desc, repaired):
        """产品名、代码、原始说明或修复标记不吻合时，保留原锚和历史。"""
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved", lambda: {})
        entry = _entry_with_samples("sz159690", desc)
        entry["strategy"]["anchor_source"] = "keyword"
        _eng()._init_strategies(
            [{"code": code, "name": name, "_fc_name_repaired": repaired}], {code: entry})
        assert entry["strategy"]["anchor"] == "sz159690"
        assert entry["error_history"]

    def test_explicit_manual_wins(self, override_table, monkeypatch):
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved", lambda: {})
        override_table["010806"] = {"anchor": "sz159690", "desc": "手动选定锚"}
        entry = _entry_with_samples("sz159690", "油气能源跟踪")
        entry["strategy"]["anchor_source"] = "keyword"
        _eng()._init_strategies([{"code": "010806", "name": "东财新能源车C"}], {"010806": entry})
        assert entry["strategy"]["anchor"] == "sz159690"
        assert entry["strategy"]["anchor_source"] == "manual"
        assert entry["error_history"]

    def test_resolved_authoritative_anchor_wins(self, override_table, monkeypatch):
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved", lambda: {
            "010806": {"anchor": "sz399986", "anchor_source": "f10", "desc": "对口指数"},
        })
        entry = _entry_with_samples("sz159690", "油气能源跟踪")
        entry["strategy"]["anchor_source"] = "keyword"
        _eng()._init_strategies([{"code": "010806", "name": "东财新能源车C"}], {"010806": entry})
        assert entry["strategy"]["anchor"] == "sz399986"
        assert entry["strategy"]["anchor_source"] == "f10"


_EXACT_SCRIPT_PRODUCTS = [
    ("019828", "鹏华国证石油天然气ETF联接C", "sz159690", "油气能源跟踪", "sz159697"),
    ("020105", "易方达石油化工ETF联接C", "sz159690", "油气能源跟踪", "sh516570"),
    ("005052", "摩根标普港股通低波红利C", "usINX", "标普跟踪", "sh513630"),
    ("005125", "华宝标普中国A股红利机会ETF联接C", "usINX", "标普跟踪", "sh562060"),
    ("007844", "华宝标普油气上游股票人民币C", "usINX", "标普跟踪", "usXOP"),
]
_UNVERIFIED_OIL = [
    ("003321", "易方达原油C类人民币"),
    ("004243", "广发道琼斯石油指数人民币C"),
    ("006476", "南方原油C"),
]


class TestOilAndHongKongAnchorCorrection:
    @pytest.mark.parametrize("code,name,old_anchor,old_desc,new_anchor", _EXACT_SCRIPT_PRODUCTS)
    def test_exact_products_wait_for_explicit_override(
            self, override_table, monkeypatch, code, name, old_anchor, old_desc, new_anchor):
        """精确换锚由受限脚本提交 override；普通部署不抢先改旧值。"""
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved", lambda: {})
        entry = _entry_with_samples(old_anchor, old_desc)
        entry["strategy"]["anchor_source"] = "keyword"
        engine = _eng()
        cache = {code: entry}
        engine._init_strategies([{"code": code, "name": name}], cache)
        assert entry["strategy"]["anchor"] == old_anchor
        assert entry["strategy"]["anchor_source"] == "keyword"
        assert entry["error_history"]

        override_table[code] = {"anchor": new_anchor, "desc": "受限脚本精确目标"}
        engine._init_strategies([{"code": code, "name": name}], cache)
        assert entry["strategy"]["anchor"] == new_anchor
        assert entry["strategy"]["anchor_source"] == "manual"
        for key in _ERR_TABLES:
            assert key not in entry
        assert "actual" not in entry
        assert entry["model_shadow_errors"]["holding_top10"]

    @pytest.mark.parametrize("code,name", _UNVERIFIED_OIL)
    def test_old_oil_keyword_becomes_unverified_without_losing_official(
            self, override_table, monkeypatch, code, name):
        """旧矿业 ETF 错锚停止拟合；官方净值保留，旧锚证据全部失效。"""
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved", lambda: {})
        entry = _entry_with_samples("sz159690", "油气能源跟踪")
        entry["strategy"]["anchor_source"] = "keyword"
        official = entry["actual"]
        engine = _eng()
        cache = {code: entry}
        engine._init_strategies([{"code": code, "name": name}], cache)
        assert entry["strategy"] == {
            "algo_id": "BASIC", "anchor": "", "desc": "油气基准未核实",
            "anchor_source": "default",
        }
        assert entry["actual"] is official
        assert entry["actual_ts"] == 100.0
        for key in _ERR_TABLES:
            assert key not in entry

        entry["error_history"] = [{"date": "2026-10-12", "diff": 0.1}]
        entry["pending_estimates"] = {
            "20261013": {"rate": 0.2, "nav_date": "20261013", "source": "实时(海外)"},
        }
        ts = entry["strategy_ts"]
        cache = json.loads(json.dumps(cache))
        engine._init_strategies([{"code": code, "name": name}], cache)
        restored = cache[code]
        assert restored["strategy_ts"] == ts
        assert restored["strategy"]["anchor"] == ""
        assert restored["error_history"] == [{"date": "2026-10-12", "diff": 0.1}]
        assert restored["pending_estimates"]["20261013"]["rate"] == 0.2

    @pytest.mark.parametrize("code,name", _UNVERIFIED_OIL)
    def test_cold_start_unverified_survives_reload_with_new_gsz_evidence(
            self, override_table, monkeypatch, code, name):
        """冷启动空锚经 JSON 回读后仍是合法策略，不反复失效新 GSZ 样本。"""
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved", lambda: {})
        cache = {code: {"actual": {"date": "2026-09-30", "nav": 1.0, "rate": 0.1}}}
        engine = _eng()
        engine._init_strategies([{"code": code, "name": name}], cache)
        entry = cache[code]
        assert entry["strategy"]["anchor"] == ""
        assert entry["strategy"]["anchor_source"] == "default"
        entry["error_history"] = [{"date": "2026-10-12", "diff": 0.1}]
        entry["pending_estimates"] = {
            "20261013": {"rate": 0.2, "nav_date": "20261013", "source": "实时(海外)"},
        }
        ts = entry["strategy_ts"]
        cache = json.loads(json.dumps(cache))
        engine._init_strategies([{"code": code, "name": name}], cache)
        restored = cache[code]
        assert restored["strategy_ts"] == ts
        assert restored["strategy"]["anchor"] == ""
        assert restored["error_history"] == [{"date": "2026-10-12", "diff": 0.1}]
        assert restored["pending_estimates"]["20261013"]["rate"] == 0.2
        assert restored["actual"]["nav"] == 1.0

    @pytest.mark.parametrize("code,name", _UNVERIFIED_OIL)
    @pytest.mark.parametrize("source", ["manual", "f10", "f10_benchmark", None, "", {}])
    def test_oil_nonkeyword_provenance_never_auto_migrates(
            self, override_table, monkeypatch, code, name, source):
        """不明或权威来源的旧锚，解析缺失时保持原值和历史。"""
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved", lambda: {})
        entry = _entry_with_samples("sz159690", "油气能源跟踪")
        entry["strategy"]["anchor_source"] = source
        _eng()._init_strategies([{"code": code, "name": name}], {code: entry})
        assert entry["strategy"]["anchor"] == "sz159690"
        assert entry["error_history"]

    @pytest.mark.parametrize("code,name,old_desc", [
        ("003321", "另一家原油C", "油气能源跟踪"),
        ("004243", "另一家石油指数", "油气能源跟踪"),
        ("006476", "另一家原油C", "油气能源跟踪"),
        ("003321", "易方达原油C类人民币", "用户说明"),
    ])
    def test_oil_signature_mismatch_does_not_migrate(
            self, override_table, monkeypatch, code, name, old_desc):
        """同码异名或原始说明不符不能越权迁移。"""
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved", lambda: {})
        entry = _entry_with_samples("sz159690", old_desc)
        entry["strategy"]["anchor_source"] = "keyword"
        _eng()._init_strategies([{"code": code, "name": name}], {code: entry})
        assert entry["strategy"]["anchor"] == "sz159690"
        assert entry["error_history"]

    def test_unverified_oil_has_no_fit_even_with_other_quotes(self):
        """空锚不会被默认 sh000300 或旧 sz159690 报价重新激活拟合;这类基金没有模型估值。"""
        from core.valuation import candidates

        strat = _eng().get_basic_strategy("003321", "易方达原油C类人民币")
        prices = {
            "sh000300": {"date": "20261008", "change_pct": 1.0},
            "sz159690": {"date": "20261008", "change_pct": 2.0},
        }
        assert candidates.calc_fit_rate(strat, "20260930", prices) is None
        rates, _ = _eng()._candidate_snapshot(
            strat, prices, {}, True, "20260930", code="003321",
        )
        assert rates == {"fit": None}

    def test_unverified_oil_old_realtime_slot_still_pairs_into_history(self, overseas_calendar_coverage_2026):
        """旧版本留下的「实时」来源槽(v1.16.0 之前由盘中估值写下)仍能与同日官净配进误差历史;
        已退役的 gsz 候选不再写候选误差表,也不会凭空写出 fit 表。"""
        entry = {
            "strategy": _eng().get_basic_strategy("003321", "易方达原油C类人民币"),
            "pending_estimates": {
                "20260911": {
                    "rate": 0.7, "nav_date": "20260911", "source": "实时(海外)",
                    "candidates": {"gsz": 0.7},
                    "candidate_versions": {"gsz": "fundgz_gsz_v2"},
                },
            },
        }
        assert LiveMonitorEngine._record_error_history(
            entry, "20260911", 0.8, "实时(海外)",
            code="003321", name="易方达原油C类人民币",
        ) is True
        assert entry["error_history"][-1]["date"] == "2026-09-11"
        assert not entry.get("candidate_errors")


_UNVERIFIED_OVERSEAS_OIL = [
    ("160416", "华安标普全球石油指数(LOF)A", "标普跟踪"),
    ("160723", "嘉实原油(QDII-LOF)", "全球QDII(标普近似)"),
]


class TestOverseasOilBroadIndexIsolation:
    @pytest.mark.parametrize("code,name,old_desc", _UNVERIFIED_OVERSEAS_OIL)
    def test_old_keyword_migrates_to_no_anchor_and_survives_reload(
            self, override_table, monkeypatch, code, name, old_desc):
        """错误美股宽基只在旧签名完整时隔离，官净可继续留存。"""
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved", lambda: {})
        entry = _entry_with_samples("usINX", old_desc)
        entry["strategy"]["anchor_source"] = "keyword"
        official = entry["actual"]
        cache = {code: entry}
        engine = _eng()
        engine._init_strategies([{"code": code, "name": name}], cache)
        assert entry["strategy"] == {
            "algo_id": "BASIC", "anchor": "", "desc": "油气基准未核实",
            "anchor_source": "default",
        }
        assert entry["actual"] is official
        for key in _ERR_TABLES:
            assert key not in entry
        entry["error_history"] = [{"date": "2026-10-12", "diff": 0.1}]
        entry["pending_estimates"] = {
            "20261013": {"rate": 0.2, "nav_date": "20261013", "source": "实时(海外)"},
        }
        ts = entry["strategy_ts"]
        cache = json.loads(json.dumps(cache))
        engine._init_strategies([{"code": code, "name": name}], cache)
        restored = cache[code]
        assert restored["strategy_ts"] == ts
        assert restored["error_history"]
        assert restored["pending_estimates"]

    @pytest.mark.parametrize("code,name,old_desc", _UNVERIFIED_OVERSEAS_OIL)
    @pytest.mark.parametrize("source", ["manual", "f10", "f10_benchmark", None, "", {}])
    def test_authoritative_or_unknown_source_is_preserved(
            self, override_table, monkeypatch, code, name, old_desc, source):
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved", lambda: {})
        entry = _entry_with_samples("usINX", old_desc)
        entry["strategy"]["anchor_source"] = source
        _eng()._init_strategies([{"code": code, "name": name}], {code: entry})
        assert entry["strategy"]["anchor"] == "usINX"
        assert entry["error_history"]

    @pytest.mark.parametrize("code,name,desc", [
        ("160416", "另一家标普全球石油指数", "标普跟踪"),
        ("160723", "另一家原油QDII", "全球QDII(标普近似)"),
        ("160416", "华安标普全球石油指数(LOF)A", "用户说明"),
        ("160723", "嘉实原油(QDII-LOF)", "用户说明"),
    ])
    def test_mismatched_name_or_desc_is_preserved(
            self, override_table, monkeypatch, code, name, desc):
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved", lambda: {})
        entry = _entry_with_samples("usINX", desc)
        entry["strategy"]["anchor_source"] = "keyword"
        _eng()._init_strategies([{"code": code, "name": name}], {code: entry})
        assert entry["strategy"]["anchor"] == "usINX"
        assert entry["error_history"]
