"""core/cache_schema.py 单元测试。覆盖 field_expired / invalidate / cascade。"""
import time
from types import MappingProxyType

from core import cache_schema
from core.cache_schema import (
    ACTUAL,
    BOND_AVG,
    BUY_LJJZ_MAP,
    DEVIATION,
    ERROR_HISTORY,
    ERROR_OFFSET,
    MODEL_SHADOW_ERRORS,
    PENDING_ESTIMATES,
    STRATEGY,
    clean_expired_entry,
    field_expired,
    invalidate,
    invalidate_dependents,
)


class TestReadonlyLookup:
    def test_mapping_proxy_keeps_valid_strategy_and_dirty_entries_fail_closed(self):
        """生产只读缓存包装不能被误判成损坏缓存，嵌套脏数据仍按缺失处理。"""
        strategy = {"algo_id": "INDEX", "anchor": "sh000905"}
        data = {"000001": {"strategy": strategy}, "000002": [],
                "000003": {"strategy": "broken"}}
        view = MappingProxyType(data)
        assert cache_schema.entry_of(view, "000001") is data["000001"]
        assert cache_schema.strategy_of(view, "000001") is strategy
        assert cache_schema.entry_of(view, "000002") == {}
        assert cache_schema.strategy_of(view, "000003") == {}
        assert cache_schema.entry_of([], "000001") == {}
        assert cache_schema.entry_of(None, "000001") == {}
        assert cache_schema.entry_of(view, "999999") == {}


class TestFieldExpired:
    def test_no_ttl_field_never_expires(self):
        # buy_ljjz_map 无 ts_field,即便设置巨大 now 也不该被认为过期
        entry = {"buy_ljjz_map": {"2024-01-01": {"ljjz": 1.0, "dwjz": 1.0}}}
        assert field_expired(entry, BUY_LJJZ_MAP, time.time() + 10**9) is False

    def test_missing_ts_means_not_expired(self):
        # 字段在但没 ts(异常状态),保守不当作过期(交给 invalidate 显式清)
        entry = {"actual": {"nav": 1.5}}
        assert field_expired(entry, ACTUAL, time.time()) is False

    def test_within_ttl_not_expired(self):
        now = 1_000_000.0
        entry = {"actual": {"nav": 1.5}, "actual_ts": now - 100}
        assert field_expired(entry, ACTUAL, now) is False

    def test_past_ttl_is_expired(self):
        now = 1_000_000.0
        entry = {"actual": {"nav": 1.5}, "actual_ts": now - 5 * 3600}  # actual TTL 4h
        assert field_expired(entry, ACTUAL, now) is True

    def test_bond_avg_uses_real_field_name(self):
        # 历史 bug 现场:写盘字段名 bond_avg_rate,旧 CACHE_TTL key 写 bond_avg
        # 导致过期检查永远 miss。注册表必须用真实字段名。
        assert BOND_AVG.name == "bond_avg_rate"
        now = 1_000_000.0
        entry = {"bond_avg_rate": 0.05, "bond_avg_ts": now - 13 * 3600}  # TTL 12h
        assert field_expired(entry, BOND_AVG, now) is True


class TestInvalidate:
    def test_invalidate_removes_field_and_ts(self):
        entry = {"actual": {"nav": 1.5}, "actual_ts": 123.0, "other": "keep"}
        invalidate(entry, ACTUAL)
        assert "actual" not in entry
        assert "actual_ts" not in entry
        assert entry["other"] == "keep"

    def test_invalidate_strategy_cascades_to_actual_and_deviation(self):
        entry = {
            "strategy": {"algo_id": "BOND"},
            "strategy_ts": 100.0,
            "actual": {"nav": 1.5},
            "actual_ts": 200.0,
            "deviation": {"value": 0.01},
            "deviation_ts": 300.0,
            "buy_ljjz_map": {"2024-01-01": {}},
        }
        invalidate(entry, STRATEGY)
        # strategy 本体清掉
        assert "strategy" not in entry
        assert "strategy_ts" not in entry
        # 下游 actual / deviation 也跟着清
        assert "actual" not in entry
        assert "actual_ts" not in entry
        assert "deviation" not in entry
        assert "deviation_ts" not in entry
        # 不依赖 strategy 的字段保留
        assert "buy_ljjz_map" in entry

    def test_invalidate_dependents_keeps_field_itself(self):
        entry = {
            "strategy": {"new": True},
            "strategy_ts": 999.0,
            "actual": {"old": True},
            "actual_ts": 100.0,
            "deviation": {"old": True},
            "deviation_ts": 100.0,
        }
        invalidate_dependents(entry, STRATEGY)
        # strategy 本体保留(刚算出的新值)
        assert entry["strategy"] == {"new": True}
        assert entry["strategy_ts"] == 999.0
        # 下游清掉
        assert "actual" not in entry
        assert "deviation" not in entry

    def test_invalidate_actual_does_not_touch_strategy(self):
        # 反向:清下游不动上游
        entry = {
            "strategy": {"keep": True},
            "strategy_ts": 100.0,
            "actual": {"a": 1},
            "actual_ts": 200.0,
        }
        invalidate(entry, ACTUAL)
        assert entry["strategy"] == {"keep": True}
        assert "actual" not in entry

    def test_invalidate_missing_field_is_noop(self):
        entry = {"other": 1}
        invalidate(entry, ACTUAL)
        assert entry == {"other": 1}


class TestRecalibrateDoesNotClearAccumulatedHistory:
    """v0.5.71 hotfix:日常"重新校准"按钮跑同算法重算 strategy,**不应**清空
    error_history / error_offset / pending_estimates — 它们是过去 est vs official
    配对的真实样本,清掉会让 5 条 history 激活阈值永远凑不齐、QDII T+N 配对窗口
    永远开不出来。同算法重跑数值波动小,样本仍统计稳定."""

    def _entry_with_accumulated_history(self):
        return {
            "strategy": {"new": True},
            "strategy_ts": 999.0,
            "actual": {"old": True},
            "actual_ts": 100.0,
            "deviation": {"old": True},
            "deviation_ts": 100.0,
            "error_history": [
                {"date": "2026-05-15", "est": 0.012, "official": 0.011, "diff": 0.001},
                {"date": "2026-05-16", "est": -0.005, "official": -0.004, "diff": -0.001},
            ],
            "error_offset": 0.0008,
            "pending_estimates": {
                "20260520": {"rate": 0.007, "nav_date": "20260520", "source": "live"},
            },
        }

    def test_recalibrate_keeps_error_history(self):
        """日常 calibration_service 走 invalidate_dependents(STRATEGY),history 必须保留."""
        entry = self._entry_with_accumulated_history()
        invalidate_dependents(entry, STRATEGY)
        assert entry.get("error_history") and len(entry["error_history"]) == 2

    def test_recalibrate_keeps_error_offset(self):
        entry = self._entry_with_accumulated_history()
        invalidate_dependents(entry, STRATEGY)
        assert entry.get("error_offset") == 0.0008

    def test_recalibrate_keeps_pending_estimates(self):
        entry = self._entry_with_accumulated_history()
        invalidate_dependents(entry, STRATEGY)
        assert entry.get("pending_estimates", {}).get("20260520") is not None

    def test_recalibrate_still_clears_actual_and_deviation(self):
        """语义保留:同一次 invalidate_dependents(STRATEGY) 仍应清 actual/deviation
        (它们是旧 strategy 算出的输出,留着会让 monitor 拿到"新策略+旧 est"撕裂)."""
        entry = self._entry_with_accumulated_history()
        invalidate_dependents(entry, STRATEGY)
        assert "actual" not in entry
        assert "deviation" not in entry

    def test_full_strategy_wipe_also_keeps_history(self):
        """完整 invalidate(STRATEGY) 用例(目前只在 test 里调用,未来若引入"完全
        重置策略"按钮也走这条):history 仍应保留,因为它们是事实样本不依赖 strategy.

        如果未来真的需要"清场重置",应该新加一个显式 reset_fund_history() 操作
        而不是借 invalidate(STRATEGY) 顺手清."""
        entry = self._entry_with_accumulated_history()
        invalidate(entry, STRATEGY)
        # strategy 被清(本测试场景),但 history/offset/pending 保留
        assert "strategy" not in entry
        assert entry.get("error_history") is not None
        assert entry.get("error_offset") == 0.0008
        assert entry.get("pending_estimates", {}).get("20260520") is not None

    def test_offset_still_cascades_from_history(self):
        """ERROR_OFFSET 仍应在 ERROR_HISTORY 被清时跟着清(派生关系保留)."""
        entry = {
            "error_history": [{"diff": 0.001}],
            "error_offset": 0.0005,
        }
        invalidate(entry, ERROR_HISTORY)
        assert "error_history" not in entry
        assert "error_offset" not in entry


class TestCleanExpiredEntry:
    def test_inplace_drops_expired_only(self):
        now = 1_000_000.0
        entry = {
            "actual": {"nav": 1.5},
            "actual_ts": now - 5 * 3600,  # 过期 (TTL 4h)
            "deviation": {"value": 0.01},
            "deviation_ts": now - 100,  # 未过期
            "strategy": {"algo_id": "BOND"},  # 长效
            "buy_ljjz_map": {"2024-01-01": {}},  # 长效
        }
        clean_expired_entry(entry, now)
        assert "actual" not in entry
        assert "actual_ts" not in entry
        assert "deviation" in entry
        assert "strategy" in entry
        assert "buy_ljjz_map" in entry

    def test_strategy_is_long_lived(self):
        # strategy 不带 TTL,即便 ts 是远古值也不会被 clean 清
        now = 1_000_000.0
        entry = {"strategy": {"x": 1}, "strategy_ts": 1.0}
        clean_expired_entry(entry, now)
        assert "strategy" in entry


class TestRegistryShape:
    def test_actual_depends_on_strategy(self):
        assert STRATEGY in ACTUAL.depends_on

    def test_deviation_depends_on_strategy(self):
        assert STRATEGY in DEVIATION.depends_on

    def test_no_circular_deps_in_strategy(self):
        # strategy 必须是顶端,不能反向依赖任何下游
        assert STRATEGY.depends_on == ()

    def test_error_history_does_not_depend_on_strategy(self):
        # v0.5.71 修:同算法重校准不能清 history
        assert STRATEGY not in ERROR_HISTORY.depends_on

    def test_pending_estimates_does_not_depend_on_strategy(self):
        # v0.5.71 修:同算法重校准不能清 pending(否则 QDII T+N 配对永远丢样本)
        assert STRATEGY not in PENDING_ESTIMATES.depends_on

    def test_model_shadow_errors_do_not_depend_on_strategy(self):
        # holding_top10 与 anchor 无关;换锚不靠 schema 级联清,失效轴是 formula_version。
        assert MODEL_SHADOW_ERRORS.name == "model_shadow_errors"
        assert MODEL_SHADOW_ERRORS.depends_on == ()

    def test_error_offset_still_derives_from_history(self):
        # v0.5.71 保留:history 是 offset 的派生源,history 被清时 offset 也要清
        assert ERROR_HISTORY in ERROR_OFFSET.depends_on
        # 但去掉了对 STRATEGY 的 cascade
        assert STRATEGY not in ERROR_OFFSET.depends_on
