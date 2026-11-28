"""v1.9.45 行情热流(`core/engine/quote_stream.py`)的独立不变量。

这一层**只管原始行情快照**,不含任何估值 / 金额 / 份额语义 —— 那些仍然只在
`run_monitor` 里发生。因此本文件的断言集中在五类:

1. **发布语义**:快照不可变、按请求集合判覆盖、失败不伪造新鲜度、按 scope 投影;
2. **节拍**:固定 monotonic 起点、不漂移、不补积压、有界重叠 + 如实计 skipped
   (固定网格的时序证据在 `tests/test_quote_stream_cadence.py`);
3. **锁与资源边界**:抓取期间不得持 `CACHE_LOCK`、不得占用 NAV 共享池、无 retry storm、
   种子计划不得走会写盘的 funds 加载链;
4. **生命周期**:start/stop 幂等、超时 stop 后拒绝重启、`FC_REFRESH_STREAM=0` 完全不起线程;
5. **计划**:活跃需求优先于种子、脏 code 不进第三方 URL、超限如实计数。

全部不触网(`FundDataFetcher` 的**单请求**方法整体 patch 掉 —— 打在这一层而不是
`get_prices`,是为了让热流真正的并发 / deadline / 覆盖判定逻辑照常跑)。
v1.16.0 起热流只有 prices 一条腿(盘中估值 GSZ 的取数链已删除)。
"""
import threading
import time
from types import MappingProxyType, SimpleNamespace

import pytest

from core.config import CACHE_LOCK
from core.engine import quote_stream as qs


@pytest.fixture
def stream():
    # round_deadline 给足:直调 `_tick()` 的用例只想验语义,不想被池启动抖动判成超时。
    s = qs.QuoteStream(period_seconds=0.02, round_deadline=5.0)
    yield s
    s.stop(timeout=2.0)


@pytest.fixture
def running_stream():
    """真起线程但把调度短路 —— `acquire_partial` / `publish_inline` 都以「线程在跑」为前提,
    用假 `is_running` 打桩等于把要守的那道闸绕过去了。"""
    s = qs.QuoteStream(period_seconds=3600.0)     # 长周期:本 fixture 内绝不会自发跑一拍
    s._on_grid_point = lambda: None
    assert s.start() is True
    yield s
    s.stop(timeout=2.0)


def _fake_fetcher(monkeypatch, *, prices=None, on_prices=None, price_ok=True, price_exc=None):
    """打在**单请求**层:热流的批次切分、并发、deadline、覆盖判定全部照常执行。"""
    calls = {"prices": []}

    def _request_price_batch(batch, *, session=None, timeout=None):
        calls["prices"].append(list(batch))
        if on_prices is not None:
            on_prices()
        if price_exc is not None:
            raise price_exc
        if not price_ok:
            return {}, False
        wanted = set(batch)
        return {k: dict(v) for k, v in (prices or {}).items() if k in wanted}, True

    monkeypatch.setattr(qs.FETCHER, "_request_price_batch", _request_price_batch)
    return calls


def _no_derived_warm(monkeypatch):
    """FX / 黄金预热是旁路,单测里一律短路 —— 它们各有自己的 TTL / 单飞测试。"""
    monkeypatch.setattr(qs, "warm_gold_prices", lambda *a, **k: False)
    monkeypatch.setattr(qs, "warm_fx_rates", lambda *a, **k: False)


def _no_seed(monkeypatch):
    monkeypatch.setattr(qs.QuoteStream, "_build_seed",
                        staticmethod(lambda: (frozenset(), frozenset(), False)))


class TestSnapshotSemantics:
    def test_view_returns_independent_two_level_copy(self, stream):
        snap = stream._publish(
            prices={"sh000300": {"price": 1.0, "change_pct": 0.5}},
            qt_codes={"sh000300"}, fund_codes={"270042"},
            cycle_ms=1.0, degraded=False, source="stream",
        )
        p1 = snap.view({"sh000300"})
        p2 = snap.view({"sh000300"})
        p1["sh000300"]["price"] = 999.0
        p1["new"] = {}
        assert p2["sh000300"]["price"] == 1.0
        assert "new" not in p2
        # 快照本体也没被污染
        assert snap.prices["sh000300"]["price"] == 1.0

    def test_view_projects_to_the_requested_scope_only(self, stream):
        """☠ P1-3:快照是全实例并集,投影漏一行就能改掉别的 scope 的估值 ——
        monitor 的 `max_price_date` 取的是 prices 里全部 date 的最大值。"""
        snap = stream._publish(
            prices={"sh000300": {"price": 1.0, "date": "20260828"},
                    "usIXIC": {"price": 2.0, "date": "20990101"}},
            qt_codes={"sh000300", "usIXIC"}, fund_codes={"270042", "017730"},
            cycle_ms=1.0, degraded=False, source="stream",
        )
        prices = snap.view(["sh000300"])
        assert set(prices) == {"sh000300"}
        assert max(p["date"] for p in prices.values()) == "20260828"

    def test_acquire_projects_only_requested_scope(self, running_stream):
        stream = running_stream
        stream._publish(
            prices={"sh000300": {"price": 1.0, "date": "20260828"},
                    "usIXIC": {"price": 2.0, "date": "20990101"}},
            qt_codes={"sh000300", "usIXIC"}, fund_codes={"270042", "017730"},
            cycle_ms=1.0, degraded=False, source="stream",
        )
        prices, _meta, missing_qt = stream.acquire_partial(["sh000300"], ["270042"])
        assert set(prices) == {"sh000300"}
        assert not missing_qt

    def test_coverage_uses_requested_set_not_returned_rows(self, stream):
        """上游对某个代码没有返回行仍算已覆盖 —— 缺条目与 inline 路径逐字同义,不能因此每请求退回真抓。
        基金代码的覆盖 = 这份快照的计划里有这只基金。"""
        snap = stream._publish(
            prices={}, qt_codes={"sh000300", "usIXIC"}, fund_codes={"270042", "017730"},
            cycle_ms=1.0, degraded=True, source="stream",
        )
        assert snap.covers({"sh000300"}, {"270042", "017730"}) is True
        assert snap.covers({"sh000300", "sh000905"}, {"270042"}) is False
        assert snap.covers({"sh000300"}, {"999999"}) is False

    def test_acquire_registers_demand_and_returns_none_without_snapshot(self, running_stream, monkeypatch):
        _no_seed(monkeypatch)
        assert running_stream.acquire_partial({"sh000905"}, {"888888"}) is None
        qt, codes = running_stream._plan()
        assert "sh000905" in qt and "888888" in codes

    def test_acquire_and_publish_inline_are_inert_while_stream_is_stopped(self, stream):
        """☠ 热流没在跑时**绝不能**供快照 —— 否则关停后冷启动那份 inline 会被无限期当成
        有效行情,等于把旧计算包装成 fresh。"""
        stream._publish(prices={"sh000300": {"price": 1.0}}, qt_codes={"sh000300"}, fund_codes={"270042"},
                        cycle_ms=1.0, degraded=False, source="stream")
        assert stream.is_running() is False
        assert stream.acquire_partial({"sh000300"}, {"270042"}) is None
        assert stream.publish_inline({"sh000300": {}}, {"sh000300"}, set()) is None

    def test_acquire_hit_returns_copies_and_meta(self, running_stream):
        stream = running_stream
        stream._publish(prices={"sh000300": {"price": 2.0}}, qt_codes={"sh000300"}, fund_codes={"270042"},
                        cycle_ms=3.0, degraded=False, source="stream")
        prices, meta, _missing_qt = stream.acquire_partial({"sh000300"}, {"270042"})
        prices["sh000300"]["price"] = 0.0
        again = stream.acquire_partial({"sh000300"}, {"270042"})
        assert again[0]["sh000300"]["price"] == 2.0
        assert meta["seq"] == 1 and meta["source"] == "stream" and meta["degraded"] is False

    def test_acquire_partial_uses_coverage_not_returned_rows(self, running_stream):
        stream = running_stream
        stream._publish(
            prices={}, qt_codes={"sh600001"}, fund_codes={"fund-covered"},
            cycle_ms=1.0, degraded=True, source="stream",
        )
        prices, meta, missing_qt = stream.acquire_partial(
            {"sh600001", "sh600002"}, {"fund-covered", "fund-missing"})
        assert prices == {}
        assert missing_qt == {"sh600002"}, "只报没覆盖的行情代码;基金代码不对应任何请求"
        assert meta["degraded"] is True

    def test_acquire_partial_is_inert_while_stopped(self, stream):
        stream._publish(prices={}, qt_codes={"qt"}, fund_codes={"fund"},
                        cycle_ms=1.0, degraded=False, source="stream")
        assert stream.acquire_partial({"qt"}, {"fund"}) is None

    def test_mixed_meta_preserves_snapshot_age_and_degraded_state(self):
        original = {
            "seq": 7, "source": "stream", "degraded": True,
            "published_wall": 10.0, "published_monotonic": 5.0, "period_ms": 5000.0,
        }
        mixed = qs.mixed_meta(original)
        assert mixed == {**original, "source": "mixed"}
        assert qs.describe(mixed)["as_of"] == qs.describe(original)["as_of"]

    def test_failed_round_keeps_previous_snapshot_and_does_not_advance_seq(self, stream, monkeypatch):
        _no_seed(monkeypatch)
        _no_derived_warm(monkeypatch)
        _fake_fetcher(monkeypatch, prices={"sh000300": {"price": 1.0}})
        stream.register_demand({"sh000300"}, {"270042"})
        stream._tick()
        first = stream.current()
        assert first.seq == 1

        _fake_fetcher(monkeypatch, price_exc=RuntimeError("upstream down"))
        time.sleep(0.01)
        stream._tick()
        kept = stream.current()
        assert kept is first, "抓取全失败必须保留旧快照对象,不得重建"
        assert kept.seq == 1, "失败不得推进 seq"
        assert kept.age_ms() >= 0
        assert stream.stats()["failures"] == 1

    def test_empty_prices_neither_publishes_nor_reports_healthy(self, stream, monkeypatch):
        """☠ P1-2:`get_prices` 会把 `RequestException` 吞成 {} —— 空结果发布出去就是
        凭空造一份「刚抓过」的假新鲜。必须:不发布 / seq 不动 / 立刻 degraded。"""
        _no_seed(monkeypatch)
        _no_derived_warm(monkeypatch)
        _fake_fetcher(monkeypatch, prices={"sh000300": {"price": 1.0}})
        stream.register_demand({"sh000300"}, {"270042"})
        stream._tick()
        good = stream.current()
        assert good.seq == 1 and good.degraded is False

        _fake_fetcher(monkeypatch, prices={}, price_ok=False)
        stream._tick()
        assert stream.current() is good, "关键腿空必须保留旧快照"
        assert stream.current().seq == 1, "关键腿空不得推进 seq"
        assert stream.stats()["published"] == 1
        assert stream.stats()["failures"] == 1
        assert stream._degraded_now(good) is True, "失败后必须立刻如实 degraded"

    def test_degraded_recovers_after_a_good_round(self, stream, monkeypatch):
        _no_seed(monkeypatch)
        _no_derived_warm(monkeypatch)
        _fake_fetcher(monkeypatch, price_ok=False)
        stream.register_demand({"sh000300"}, set())
        stream._tick()
        assert stream.stats()["consecutive_failures"] == 1
        _fake_fetcher(monkeypatch, prices={"sh000300": {"price": 1.0}})
        stream._tick()
        stats = stream.stats()
        assert stats["consecutive_failures"] == 0, "成功必须让连续失败归零"
        assert stats["failures"] == 1, "累计失败是生命周期量,不得被成功抹掉"

    def test_publish_inline_only_fills_cold_start(self, running_stream):
        stream = running_stream
        first = stream.publish_inline({"sh000300": {"price": 1.0}}, {"sh000300"}, {"270042"})
        assert first is not None and first.source == "inline"
        second = stream.publish_inline({"sh000300": {"price": 5.0}}, {"sh000300"}, {"270042"})
        assert second is None, "已有快照时 inline 不得覆盖(覆盖集合可能更小)"
        assert stream.current().prices["sh000300"]["price"] == 1.0

    def test_inline_round_with_empty_prices_seeds_nothing_and_reports_degraded(self, running_stream):
        """☠ P1-2 的 inline 侧:空 prices 不得种出一份 healthy 快照。"""
        stream = running_stream
        with qs.capture_usage() as usage:
            stream.note_inline_round({}, ["sh000300"], ["270042"])
        assert stream.current() is None, "空 prices 不得垫冷启动快照"
        assert usage.meta["source"] == "inline"
        assert usage.meta["degraded"] is True
        assert usage.meta["seq"] is None

    def test_inline_round_without_qt_demand_is_not_degraded(self, running_stream):
        stream = running_stream
        with qs.capture_usage() as usage:
            stream.note_inline_round({}, [], ["270042"])
        assert usage.meta["degraded"] is False
        assert stream.current() is not None


class TestDescribeMetadata:
    def test_shape_and_stale_flag(self, stream):
        snap = stream._publish(prices={}, qt_codes=set(), fund_codes=set(),
                               cycle_ms=1.0, degraded=False, source="stream")
        out = qs.describe(snap.meta())
        assert set(out) == {"as_of", "age_ms", "seq", "source", "stale", "degraded"}
        assert out["stale"] is False and out["seq"] == 1 and out["source"] == "stream"
        assert out["as_of"] and out["age_ms"] >= 0

        stale_meta = dict(snap.meta())
        stale_meta["published_monotonic"] = snap.published_monotonic - 999.0
        assert qs.describe(stale_meta)["stale"] is True

    def test_none_and_malformed_meta_return_none(self):
        assert qs.describe(None) is None
        assert qs.describe({"published_monotonic": "not-a-number"}) is None


class TestUsageCapture:
    def test_capture_usage_collects_and_unbinds(self):
        with qs.capture_usage() as usage:
            qs.note_usage({"seq": 7})
            assert usage.meta == {"seq": 7}
        # 作用域外写入不再落到任何 holder(不跨请求泄漏)
        qs.note_usage({"seq": 8})
        assert qs._usage_holder.get() is None


class TestTickSchedule:
    def test_next_tick_index_is_fixed_grid_without_drift(self):
        origin, period = 100.0, 5.0
        assert qs.QuoteStream.next_tick_index(origin, 100.0, period) == 1
        assert qs.QuoteStream.next_tick_index(origin, 104.9, period) == 1
        assert qs.QuoteStream.next_tick_index(origin, 105.1, period) == 2
        # 一拍跑了 12s:不补积压(不返回 2、3),直接跳到下一个未来网格点
        assert qs.QuoteStream.next_tick_index(origin, 117.0, period) == 4

    def test_round_deadline_is_strictly_inside_one_period(self):
        """deadline 就是「每 5s 真发起一次」的保证机制本身,必须留出收尾余量。"""
        assert qs.ROUND_DEADLINE_SECONDS < qs.PERIOD_SECONDS
        assert qs.QuoteStream()._round_deadline < qs.PERIOD_SECONDS

    def test_overlap_is_bounded(self, monkeypatch):
        _no_seed(monkeypatch)
        _no_derived_warm(monkeypatch)
        stream = qs.QuoteStream(period_seconds=0.01, round_deadline=5.0)
        stream.register_demand({"sh000300"}, set())
        peak = {"n": 0, "cur": 0}
        lock = threading.Lock()

        def slow_batch(batch, *, session=None, timeout=None):
            with lock:
                peak["cur"] += 1
                peak["n"] = max(peak["n"], peak["cur"])
            time.sleep(0.05)
            with lock:
                peak["cur"] -= 1
            return {"sh000300": {"price": 1.0}}, True

        monkeypatch.setattr(qs.FETCHER, "_request_price_batch", slow_batch)
        assert stream.start() is True
        time.sleep(0.3)
        stream.stop(timeout=2.0)
        assert 0 < peak["n"] <= qs.MAX_INFLIGHT_ROUNDS, f"重叠必须有界:峰值 {peak['n']}"

    def test_tick_exception_does_not_kill_the_thread(self, monkeypatch):
        _no_seed(monkeypatch)
        _no_derived_warm(monkeypatch)
        stream = qs.QuoteStream(period_seconds=0.01, round_deadline=5.0)
        calls = {"n": 0}

        def exploding():
            calls["n"] += 1
            raise RuntimeError("boom")

        stream._tick = exploding
        stream.start()
        time.sleep(0.15)
        running = stream.is_running()
        stream.stop(timeout=2.0)
        assert running, "单拍异常不得让热流线程退出"
        assert calls["n"] >= 2


class TestResourceBoundary:
    def test_fetch_does_not_hold_cache_lock(self, stream, monkeypatch):
        """P0 门禁:后台网络等待期间 `CACHE_LOCK` 必须可被别的线程拿到。

        必须从**另一个线程**验 —— `CACHE_LOCK` 是 RLock,同线程重入恒成功,
        在 tick 线程里自测等于没测。
        """
        _no_seed(monkeypatch)
        _no_derived_warm(monkeypatch)
        seen = {}

        def probe():
            def _try():
                got = CACHE_LOCK.acquire(blocking=False)
                seen["free"] = got
                if got:
                    CACHE_LOCK.release()
            t = threading.Thread(target=_try)
            t.start()
            t.join(timeout=2.0)

        _fake_fetcher(monkeypatch, prices={"sh000300": {"price": 1.0}}, on_prices=probe)
        stream.register_demand({"sh000300"}, {"270042"})
        stream._tick()
        assert seen.get("free") is True

    def test_round_never_borrows_the_shared_nav_pool(self, stream, monkeypatch):
        """☠ `GLOBAL_FETCH_POOL` 同时跑 NAV 官净分页(单只最多 250 页),热流挤进去
        就会被 head-of-line 卡住 —— 5s 节拍守不住。"""
        import core.data as cd

        def forbidden(*_a, **_k):
            raise AssertionError("行情热流不得占用 GLOBAL_FETCH_POOL")

        monkeypatch.setattr(cd.GLOBAL_FETCH_POOL, "submit", forbidden)
        _no_seed(monkeypatch)
        _no_derived_warm(monkeypatch)
        _fake_fetcher(monkeypatch, prices={"sh000300": {"price": 1.0}})
        stream.register_demand({"sh000300"}, {"270042"})
        stream._tick()
        assert stream.current().seq == 1

    def test_stream_session_has_no_retry_storm(self):
        """共享 SESSION 带 Retry(total=3):单批 prices 最坏 4 次 × 5s ≈ 20s,直接打穿节拍。"""
        import core.data as cd

        for scheme in ("https://", "http://"):
            adapter = cd.STREAM_SESSION.get_adapter(scheme + "qt.gtimg.cn/")
            assert adapter.max_retries.total == 0
        assert cd.STREAM_PRICE_TIMEOUT < qs.ROUND_DEADLINE_SECONDS

    def test_seed_never_uses_the_writing_funds_loader(self, monkeypatch):
        """种子计划只能走 `load_funds_raw_with_status`(不迁移、不 Decimal 化、绝不写盘)。"""
        import core.user_store as us

        store = us.UserStore("seeduser")
        store.ensure_dirs()
        store.funds_file.write_text(
            '{"funds": [{"code": "270042", "shares": "1", "cost": "1"}]}', encoding="utf-8")
        monkeypatch.setattr(us, "iter_user_stores", lambda: [store])
        monkeypatch.setattr(qs, "load_cache_readonly",
                            lambda: {"270042": {"strategy": {"algo_id": "FIT", "anchor": "usIXIC"}}})

        def forbidden(*_a, **_k):
            raise AssertionError("种子计划不得调用会写盘 / 迁移的 funds 加载链")

        monkeypatch.setattr(us.UserStore, "load_funds", forbidden)
        qt, codes, fx_needed = qs.QuoteStream._build_seed()
        assert "270042" in codes
        assert "usIXIC" in qt
        assert set(qs.MARKET_PROBES.values()).issubset(qt)
        assert fx_needed is True, "usIXIC 是外盘锚,静默实例也该预热 FX"


class TestIdleOwnerPlan:
    def test_real_readonly_cache_covers_returning_owner_after_demand_expires(
            self, monkeypatch, tmp_path, stream):
        """真实只读缓存 + 需求过期 + 下一拍发布，重返首页仍命中完整需求。"""
        import json
        import core.config as config
        import core.user_store as us
        import core.engine.monitor as monitor

        funds = [{"code": "000001"}]
        data = {"_version": config.CACHE_VERSION,
                "000001": {"strategy": {"algo_id": "INDEX", "anchor": "sh000905"}}}
        cache_path = tmp_path / "seed-cache.json"
        cache_path.write_text(json.dumps(data), encoding="utf-8")
        monkeypatch.setattr(config, "CACHE_FILE", cache_path)
        monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
        monkeypatch.setattr(us, "iter_user_stores", lambda: [SimpleNamespace(
            load_funds_raw_with_status=lambda: (funds, "ok"))])
        monkeypatch.setenv("FC_SHADOW_ANCHORS", "1")
        monkeypatch.setattr(monitor, "peek_all_shadow_candidates",
                            lambda **kw: {"000001": ["sh000852"]})
        monkeypatch.setattr(monitor.qdii_candidates, "curated_qdii_candidates", lambda code: [])
        _no_derived_warm(monkeypatch)

        view = config.load_cache_readonly()
        assert isinstance(view, MappingProxyType), "不能用普通 dict 替代生产者契约"
        engine = monitor.LiveMonitorEngine()
        needed = set(engine._collect_needed_qt_codes(funds, data))
        seed_qt, seed_codes, fx = stream._build_seed()
        assert needed <= seed_qt
        assert not fx
        stream._seed_qt, stream._seed_codes = seed_qt, seed_codes
        stream._seed_ts = time.monotonic()
        stream._demand_qt = {q: time.monotonic() - qs.DEMAND_TTL_SECONDS - 1 for q in needed}
        stream._demand_codes = {"000001": time.monotonic() - qs.DEMAND_TTL_SECONDS - 1}
        planned_qt, planned_codes = stream._plan()
        assert not stream._demand_qt and not stream._demand_codes
        assert needed <= planned_qt and "000001" in planned_codes
        _fake_fetcher(monkeypatch, prices={q: {"price": 1.0} for q in planned_qt})
        stream._tick()
        assert stream.current().covers(needed, {"000001"})
        monkeypatch.setattr(stream, "is_running", lambda: True)
        got = stream.acquire_partial(needed, {"000001"})
        assert got is not None and not got[2]                    # 行情代码全覆盖
        assert stream.current().covers(needed, {"000001"})       # 计划里也有这只基金

    def test_shadow_budget_is_applied_per_owner_before_union(self, monkeypatch):
        """多个用户的影子预算各自计算，不能全实例截断后饿死后面的用户。"""
        import core.user_store as us
        import core.engine.monitor as monitor

        owners = [[{"code": "000001"}], [{"code": "000002"}]]
        monkeypatch.setattr(us, "iter_user_stores", lambda: [SimpleNamespace(
            load_funds_raw_with_status=lambda rows=rows: (rows, "ok")) for rows in owners])
        cache = MappingProxyType({row["code"]: {"strategy": {"algo_id": "INDEX", "anchor": "sh000905"}}
                                  for rows in owners for row in rows})
        monkeypatch.setattr(qs, "load_cache_readonly", lambda: cache)
        monkeypatch.setenv("FC_SHADOW_ANCHORS", "1")
        monkeypatch.setattr(monitor, "_SHADOW_QT_BUDGET", 1)
        monkeypatch.setattr(monitor, "peek_all_shadow_candidates",
                            lambda **kw: {"000001": ["sh000852"], "000002": ["sh000906"]})
        monkeypatch.setattr(monitor.qdii_candidates, "curated_qdii_candidates", lambda code: [])
        qt, codes, _fx = qs.QuoteStream._build_seed()
        assert {"sh000852", "sh000906"} <= qt
        assert codes == frozenset({"000001", "000002"})
        monkeypatch.setenv("FC_SHADOW_ANCHORS", "0")
        qt, _codes, _fx = qs.QuoteStream._build_seed()
        assert not {"sh000852", "sh000906"} & qt
        monkeypatch.setattr(us, "iter_user_stores", lambda: [])
        qt, codes, fx = qs.QuoteStream._build_seed()
        assert qt == frozenset(qs.MARKET_PROBES.values())
        assert not codes and not fx

    def test_seed_scopes_cache_read_to_all_owner_codes(self, monkeypatch):
        """60 秒种子刷新只读 owner 代码并集，同时保留零参数 loader 接缝。"""
        import core.config as config
        import core.user_store as us

        owners = [[{"code": "000002"}], [{"code": "000001"}, {"code": "000002"}]]
        monkeypatch.setattr(us, "iter_user_stores", lambda: [SimpleNamespace(
            load_funds_raw_with_status=lambda rows=rows: (rows, "ok"),
        ) for rows in owners])
        seen = []

        def scoped_cache():
            seen.append(config.current_cache_read_scope())
            return MappingProxyType({
                "000001": {"strategy": {"algo_id": "INDEX", "anchor": "sh000905"}},
                "000002": {"strategy": {"algo_id": "INDEX", "anchor": "sh000906"}},
                "OTHER": {"strategy": {"algo_id": "INDEX", "anchor": "sh999999"}},
            })

        monkeypatch.setattr(qs, "load_cache_readonly", scoped_cache)
        monkeypatch.setenv("FC_SHADOW_ANCHORS", "0")

        qt, codes, _fx = qs.QuoteStream._build_seed()

        assert seen == [("000001", "000002")]
        assert codes == frozenset({"000001", "000002"})
        assert {"sh000905", "sh000906"} <= qt
        assert "sh999999" not in qt


class TestSeedDerivedFxNeed:
    """P1-4:FX 需求必须能**只从 owner 持仓**推出来 —— 初版要求「先有人开过 dashboard」,
    于是静默 10 分钟的 QDII 户永远等不到预热。"""

    def _seed_with(self, monkeypatch, strategy):
        import core.user_store as us

        store = us.UserStore("fxuser")
        store.ensure_dirs()
        store.funds_file.write_text(
            '{"funds": [{"code": "270042", "shares": "1", "cost": "1"}]}', encoding="utf-8")
        monkeypatch.setattr(us, "iter_user_stores", lambda: [store])
        monkeypatch.setattr(qs, "load_cache_readonly", lambda: {"270042": strategy})
        return qs.QuoteStream._build_seed()

    def test_qdii_owner_needs_fx_without_any_prior_request(self, monkeypatch):
        stream = qs.QuoteStream(period_seconds=3600.0)
        assert stream.fx_needed() is False
        _qt, _codes, fx_needed = self._seed_with(
            monkeypatch, {"strategy": {"algo_id": "FIT", "anchor": "usIXIC"}})
        stream._seed_fx_needed = fx_needed
        assert stream.fx_needed() is True

    def test_pure_a_share_owner_is_not_warmed_for_fx(self, monkeypatch):
        _qt, _codes, fx_needed = self._seed_with(
            monkeypatch, {"strategy": {"algo_id": "FIT", "anchor": "sh000300"}})
        assert fx_needed is False, "纯 A 股组合不该被后台白抓 4 路汇率"

    def test_bond_is_skipped_but_missing_strategy_stays_conservative(self, monkeypatch):
        _qt, _codes, bond = self._seed_with(
            monkeypatch, {"strategy": {"algo_id": "BOND", "anchor": "usIXIC"}})
        assert bond is False
        _qt2, _codes2, unknown = self._seed_with(monkeypatch, {"strategy": None})
        assert unknown is True, "strategy 未初始化时与 _portfolio_needs_fx 同款保守判据"

    def test_runtime_note_still_works_as_a_supplement(self):
        stream = qs.QuoteStream(period_seconds=3600.0)
        stream.note_fx_needed(False)
        assert stream.fx_needed() is False, "不需要 FX 的组合不得被后台白抓汇率"
        stream.note_fx_needed(True)
        assert stream.fx_needed() is True

    @pytest.mark.parametrize("source", ["shadow", "holding"])
    def test_non_primary_fx_need_survives_runtime_registration_expiry(self, monkeypatch, source):
        """主锚是境内 ETF，外盘影子或持仓穿透也应在闲置期间保温 FX。"""
        import core.user_store as us
        import core.engine.monitor as monitor

        code = "017730" if source == "holding" else "000001"
        monkeypatch.setattr(us, "iter_user_stores", lambda: [SimpleNamespace(
            load_funds_raw_with_status=lambda: ([{"code": code}], "ok"))])
        monkeypatch.setattr(qs, "load_cache_readonly", lambda: MappingProxyType({
            code: {"strategy": {"algo_id": "INDEX", "anchor": "sh513100"}}}))
        monkeypatch.setenv("FC_SHADOW_ANCHORS", "1" if source == "shadow" else "0")
        monkeypatch.setenv("FC_MODEL_SHADOW", "1" if source == "holding" else "0")
        monkeypatch.setattr(monitor, "peek_all_shadow_candidates", lambda **kw: {})
        monkeypatch.setattr(monitor.qdii_candidates, "curated_qdii_candidates", lambda code: ["usNDX"])
        s = qs.QuoteStream(period_seconds=3600.0)
        s._fx_needed_ts = time.monotonic() - qs.FX_NEED_TTL_SECONDS - 1
        _qt, _codes, s._seed_fx_needed = s._build_seed()
        assert s.fx_needed()
        monkeypatch.setenv("FC_SHADOW_ANCHORS", "0")
        monkeypatch.setenv("FC_MODEL_SHADOW", "0")
        _qt, _codes, s._seed_fx_needed = s._build_seed()
        assert not s.fx_needed()


class TestLifecycle:
    def test_start_is_idempotent_and_stop_leaves_no_thread(self, monkeypatch):
        _no_seed(monkeypatch)
        _no_derived_warm(monkeypatch)
        _fake_fetcher(monkeypatch)
        before = {t.name for t in threading.enumerate()}
        stream = qs.QuoteStream(period_seconds=0.01, round_deadline=5.0)
        assert stream.start() is True
        assert stream.start() is False, "重复 start 必须幂等"
        stream.stop(timeout=2.0)
        stream.stop(timeout=2.0)                      # 重复 stop 不抛
        time.sleep(0.05)
        after = {t.name for t in threading.enumerate()}
        assert "fc-quote-stream" not in after - before
        assert stream._generation.pools == {}, "stop 必须关掉并清空该代的全部池"
        assert stream._generation.closed is True

    def test_timed_out_stop_refuses_restart_so_only_one_cadence_exists(self):
        """☠ P2-1:初版 `stop()` 先把 `_thread` 置 None 又共用同一个 Event ——
        join 超时后 `start()` 会再起一条,两条 cadence 同时跑、谁也停不掉谁。"""
        stream = qs.QuoteStream(period_seconds=0.01, round_deadline=5.0)
        gate = threading.Event()
        stream._on_grid_point = lambda: gate.wait(5.0)
        assert stream.start() is True
        time.sleep(0.05)
        stream.stop(timeout=0.05)                     # 卡在慢上游 → join 超时
        assert stream.is_running() is True, "旧线程没死就不能报 not running"
        assert stream.start() is False, "旧线程确认死亡前必须拒绝重启"
        live = [t for t in threading.enumerate() if t.name == "fc-quote-stream" and t.is_alive()]
        assert len(live) == 1, f"任意时刻最多一条 cadence,实际 {len(live)}"
        gate.set()
        stream.stop(timeout=2.0)
        assert stream.is_running() is False
        assert stream.start() is True                 # 确认退出后可以重启
        stream.stop(timeout=2.0)

    def test_each_generation_gets_its_own_state(self):
        """每代独立的不只是 Event —— 池 / in-flight / 单飞标记 / 准入额度 / 计数 / 游标
        全在同一个 `_StreamGeneration` 里换掉(代际隔离的完整回归见
        `tests/test_quote_stream_lifecycle.py::TestGenerationIsolation`)。"""
        stream = qs.QuoteStream(period_seconds=0.01, round_deadline=5.0)
        stream._on_grid_point = lambda: None
        stream.start()
        first = stream._generation
        stream.stop(timeout=2.0)
        stream.start()
        second = stream._generation
        assert second is not first, "每代必须是独立的 generation 对象"
        assert second.stop_event is not first.stop_event, "旧线程不得能停掉新线程"
        assert second.index == first.index + 1
        assert second.counters is not first.counters
        assert second.price_admission is not first.price_admission
        stream.stop(timeout=2.0)

    def test_env_kill_switch_prevents_start(self, monkeypatch):
        monkeypatch.setenv("FC_REFRESH_STREAM", "0")
        assert qs.stream_enabled() is False
        stream = qs.QuoteStream(period_seconds=0.01)
        assert stream.start() is False
        assert stream.is_running() is False

    def test_period_is_a_code_constant_not_env_tunable(self):
        assert qs.PERIOD_SECONDS == 5.0
        src = (__import__("pathlib").Path(qs.__file__)).read_text(encoding="utf-8")
        assert "PERIOD_SECONDS" in src
        # 只有两道回滚闸读 env(整体开关 + 休市降频开关),节拍与休市周期都是代码常量
        assert src.count("os.environ") == 2
        assert "FC_REFRESH_STREAM" in src and "FC_STREAM_IDLE_THROTTLE" in src
        assert qs.IDLE_PERIOD_SECONDS == 60.0


class TestDiagnostics:
    def test_summary_log_is_throttled_and_carries_no_business_data(self, stream, monkeypatch, caplog):
        """`skipped` / `failures` 只能从这行日志读(热流不开放任何接口),所以它必须真的出现;
        同时不得带基金代码、行情值或用户信息。"""
        import logging

        _no_seed(monkeypatch)
        _no_derived_warm(monkeypatch)
        _fake_fetcher(monkeypatch, prices={"sh000300": {"price": 1.0}})
        stream.register_demand({"sh000300"}, {"270042"})
        with caplog.at_level(logging.INFO, logger="core.engine.quote_stream"):
            stream._on_grid_point()
            stream._on_grid_point()
        lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("行情热流摘要")]
        assert len(lines) == 1, f"摘要必须节流成一行:{lines}"
        for leaked in ("270042", "sh000300"):
            assert leaked not in lines[0], f"摘要泄漏了业务数据:{lines[0]}"
        # 结构性守门,比逐个 substring 探针强:摘要的每个值都必须是数 / 布尔 ——
        # 任何基金代码、qt_code 或行情行都不可能以这种形状混进去。
        for key, value in stream.stats().items():
            assert isinstance(value, (int, float, bool)), f"{key} 不是纯计数:{value!r}"
        for key in ("attempts", "dispatched", "skipped", "overruns", "published",
                    "failures", "consecutive_failures", "seed_failures", "generation",
                    "price_submitted", "seq", "plan_qt", "plan_codes"):
            assert key in lines[0]
        stream.stop(timeout=2.0)

    def test_attempts_split_into_dispatched_and_skipped(self, stream, monkeypatch):
        _no_seed(monkeypatch)
        _no_derived_warm(monkeypatch)
        _fake_fetcher(monkeypatch, prices={"sh000300": {"price": 1.0}})
        stream.register_demand({"sh000300"}, set())
        for _ in range(3):
            stream._on_grid_point()
        time.sleep(0.2)
        stats = stream.stats()
        assert stats["attempts"] == 3
        assert stats["attempts"] == stats["dispatched"] + stats["skipped"]
        stream.stop(timeout=2.0)

    def test_stats_counts_the_union_not_the_sum(self, stream, monkeypatch):
        _no_seed(monkeypatch)
        stream._seed_qt = frozenset({"sh000300"})
        stream._seed_codes = frozenset({"270042"})
        stream.register_demand({"sh000300"}, {"270042"})
        stats = stream.stats()
        assert stats["plan_qt"] == 1 and stats["plan_codes"] == 1


class TestPlanBounds:
    def test_fund_plan_cap_expands_without_changing_qt_cap(self):
        assert qs.MAX_PLAN_CODES == 512
        assert qs.MAX_PLAN_QT == 400

    def test_demand_expires_and_seed_still_covers(self, stream, monkeypatch):
        _no_seed(monkeypatch)
        stream.register_demand({"sh000300"}, {"270042"})
        stream._demand_qt["sh000300"] = time.monotonic() - qs.DEMAND_TTL_SECONDS - 1
        qt, codes = stream._plan()
        assert "sh000300" not in qt
        assert "270042" in codes

    def test_full_seed_does_not_starve_new_demand(self, stream, monkeypatch):
        """☠ P2-2:种子顶满上限后,新登记的需求若排不进计划,那只基金**永远**走 inline。"""
        _no_seed(monkeypatch)
        stream._seed_qt = frozenset(f"sz{i:06d}" for i in range(qs.MAX_PLAN_QT))
        stream._seed_codes = frozenset(f"{i:06d}" for i in range(qs.MAX_PLAN_CODES))
        stream.register_demand({"sh999999"}, {"999999"})
        qt, codes = stream._plan()
        assert "sh999999" in qt, "活跃需求必须优先于种子"
        assert "999999" in codes
        assert len(qt) == qs.MAX_PLAN_QT and len(codes) == qs.MAX_PLAN_CODES
        stats = stream.stats()
        assert stats["plan_dropped_qt"] == 1 and stats["plan_dropped_codes"] == 1, "超限必须如实计数"

    def test_merge_is_deterministic_when_demand_itself_overflows(self):
        demand = {f"d{i:04d}" for i in range(qs.MAX_PLAN_QT + 3)}
        out, dropped = qs.QuoteStream._merge_bounded(demand, frozenset(), qs.MAX_PLAN_QT)
        assert len(out) == qs.MAX_PLAN_QT and dropped == 3
        assert out == frozenset(sorted(demand)[:qs.MAX_PLAN_QT])

    def test_dirty_seed_code_never_reaches_a_third_party_url(self, monkeypatch):
        """盘上 funds.json 是可手改 JSON:`../x`、带换行的代码不得被拼进第三方 URL。"""
        import core.user_store as us

        store = us.UserStore("dirtyuser")
        store.ensure_dirs()
        store.funds_file.write_text(
            '{"funds": [{"code": "270042"}, {"code": "270042\\n"}, {"code": "../etc"},'
            ' {"code": 270042}, {"code": ""}, {"code": "12345"}]}', encoding="utf-8")
        monkeypatch.setattr(us, "iter_user_stores", lambda: [store])
        monkeypatch.setattr(qs, "load_cache_readonly", lambda: {})
        _qt, codes, _fx = qs.QuoteStream._build_seed()
        assert codes == frozenset({"270042"})

    @pytest.mark.parametrize("anchor", ["sh000300\n", ["sh000300"], {"value": "sh000300"}])
    def test_dirty_seed_anchor_is_filtered_by_the_existing_source_of_truth(self, monkeypatch, anchor):
        import core.user_store as us

        monkeypatch.setenv("FC_SHADOW_ANCHORS", "0")
        store = us.UserStore("dirtyanchor")
        store.ensure_dirs()
        store.funds_file.write_text('{"funds": [{"code": "270042"}]}', encoding="utf-8")
        monkeypatch.setattr(us, "iter_user_stores", lambda: [store])
        monkeypatch.setattr(qs, "load_cache_readonly",
                            lambda: {"270042": {"strategy": {"algo_id": "FIT", "anchor": anchor}}})
        qt, _codes, _fx = qs.QuoteStream._build_seed()
        assert "sh000300\n" not in qt
        from core.engine.monitor import LiveMonitorEngine
        assert qt == frozenset(qs.MARKET_PROBES.values()) | LiveMonitorEngine._DISPLAY_QT


class TestIdleThrottle:
    'v1.10.12 休市降频:全市场休市时按 `IDLE_PERIOD_SECONDS` 派发,任一开盘立刻回到 5s。'

    @staticmethod
    def _make(monkeypatch, probe, period=0.02, idle=0.06):
        _no_seed(monkeypatch)
        _no_derived_warm(monkeypatch)
        _fake_fetcher(monkeypatch, prices={"sh000300": {"price": 1.0}})
        s = qs.QuoteStream(period_seconds=period, round_deadline=5.0,
                           session_probe=probe, idle_period_seconds=idle)
        s.register_demand({"sh000300"}, set())
        # 人工拍之间等待真实轮次收工,避免零间隔触发撞并发额度;不跳过派发/抓取/发布。
        finished = threading.Event()
        original_worker = s._round_worker
        original_dispatch = s._dispatch_round

        def observed_worker(gen):
            try:
                original_worker(gen)
            finally:
                finished.set()

        def dispatch_and_wait(gen):
            finished.clear()
            accepted = original_dispatch(gen)
            if accepted:
                assert finished.wait(5), "测试抓取轮次未按时结束"
            return accepted

        monkeypatch.setattr(s, "_round_worker", observed_worker)
        monkeypatch.setattr(s, "_dispatch_round", dispatch_and_wait)
        return s

    def test_idle_dispatches_every_nth_grid_point_and_counts_the_rest(self, monkeypatch):
        stream = self._make(monkeypatch, lambda: False)   # idle_every = 0.06 / 0.02 = 3
        try:
            for _ in range(7):
                stream._on_grid_point()
            time.sleep(0.2)
            stats = stream.stats()
            assert stats["session_active"] is False
            assert stats["attempts"] == 7
            assert stats["dispatched"] == 3, stats           # 第 1、4、7 拍
            assert stats["idle_skipped"] == 4, stats
            assert stats["attempts"] == stats["dispatched"] + stats["skipped"] + stats["idle_skipped"]
        finally:
            stream.stop(timeout=2.0)

    def test_market_open_resets_idle_cursor_immediately(self, monkeypatch):
        active = {"v": False}
        stream = self._make(monkeypatch, lambda: active["v"])
        try:
            stream._on_grid_point()                         # 休市第 1 拍:派发
            stream._on_grid_point()                         # 休市第 2 拍:idle_skipped
            active["v"] = True
            stream._on_grid_point()                         # 开盘:不等窗口走完,立即派发
            stream._on_grid_point()
            time.sleep(0.2)
            stats = stream.stats()
            assert stats["dispatched"] == 3 and stats["idle_skipped"] == 1, stats
            assert stats["session_active"] is True
            active["v"] = False
            stream._on_grid_point()                         # 再休市:游标已归零,首拍即派发
            time.sleep(0.1)
            assert stream.stats()["dispatched"] == 4
        finally:
            stream.stop(timeout=2.0)

    def test_no_probe_env_switch_or_probe_error_all_mean_full_speed(self, monkeypatch):
        # ① 无探针(单测 / 未注入)恒全速
        stream = self._make(monkeypatch, None)
        try:
            for _ in range(3):
                stream._on_grid_point()
            time.sleep(0.15)
            assert stream.stats()["idle_skipped"] == 0 and stream.stats()["dispatched"] == 3
        finally:
            stream.stop(timeout=2.0)
        # ② 闸关:FC_STREAM_IDLE_THROTTLE=0 → 探针说休市也照常全速
        monkeypatch.setenv("FC_STREAM_IDLE_THROTTLE", "0")
        stream = self._make(monkeypatch, lambda: False)
        try:
            for _ in range(3):
                stream._on_grid_point()
            time.sleep(0.15)
            assert stream.stats()["idle_skipped"] == 0 and stream.stats()["session_active"] is True
        finally:
            stream.stop(timeout=2.0)
        monkeypatch.delenv("FC_STREAM_IDLE_THROTTLE")

        # ③ 探针抛异常:视为盘中
        def boom():
            raise RuntimeError("clock broken")

        stream = self._make(monkeypatch, boom)
        try:
            for _ in range(3):
                stream._on_grid_point()
            time.sleep(0.15)
            assert stream.stats()["idle_skipped"] == 0 and stream.stats()["dispatched"] == 3
        finally:
            stream.stop(timeout=2.0)

    def test_idle_snapshot_carries_idle_period_so_describe_does_not_cry_stale(self, monkeypatch):
        """休市那拍发布的快照 period_ms=60000:age 40s 不算 stale;盘中快照 15s 即 stale。"""
        stream = self._make(monkeypatch, lambda: False, period=5.0, idle=60.0)
        try:
            snap = stream._publish(prices={}, qt_codes=set(), fund_codes=set(),
                                   cycle_ms=1.0, degraded=False, source="stream")
            assert snap.period_ms == 60000.0
            meta = dict(snap.meta())
            meta["published_monotonic"] = snap.published_monotonic - 40.0
            assert qs.describe(meta)["stale"] is False
            meta["published_monotonic"] = snap.published_monotonic - 200.0
            assert qs.describe(meta)["stale"] is True
            # 盘中口径不放宽:period_ms 缺失 / 5000 都按 15s
            intraday = dict(meta, period_ms=5000.0, published_monotonic=snap.published_monotonic - 20.0)
            assert qs.describe(intraday)["stale"] is True
            legacy = {k: v for k, v in intraday.items() if k != "period_ms"}
            assert qs.describe(legacy)["stale"] is True
        finally:
            stream.stop(timeout=2.0)

    def test_production_singleton_uses_real_session_probe(self):
        assert qs.STREAM._session_probe is qs.session_active
        assert qs.STREAM._idle_every == 12                 # 60s / 5s


class TestSessionActive:
    """钟点窗口:只认本地工作日 + 时段,不预测节假日。"""

    @staticmethod
    def _bjt(y, m, d, hh, mm):
        from datetime import datetime, timedelta, timezone
        return datetime(y, m, d, hh, mm, tzinfo=timezone(timedelta(hours=8)))

    def test_weekday_windows_across_markets(self):
        # 2026-09-09 周三
        assert qs.session_active(self._bjt(2026, 9, 9, 9, 20)) is True      # A 股集合竞价
        assert qs.session_active(self._bjt(2026, 9, 9, 12, 10)) is True     # 午休不拆
        assert qs.session_active(self._bjt(2026, 9, 9, 16, 5)) is True      # 港股收市竞价
        assert qs.session_active(self._bjt(2026, 9, 9, 16, 30)) is False    # 港股收完、美股未开
        assert qs.session_active(self._bjt(2026, 9, 9, 20, 30)) is False
        assert qs.session_active(self._bjt(2026, 9, 9, 21, 35)) is True     # 美股 09:35 ET(夏令时)
        assert qs.session_active(self._bjt(2026, 9, 10, 4, 10)) is False    # 美股 16:10 ET 收完
        assert qs.session_active(self._bjt(2026, 9, 10, 7, 58)) is True     # 日股 08:58 JST
        assert qs.session_active(self._bjt(2026, 9, 10, 8, 40)) is True     # 北京 08:40 = 东京 09:40,日股交易中

    def test_weekend_is_idle_in_every_market(self):
        # 2026-09-12 周六:北京白天 / 美东周五夜 / 东京周六,全部休市
        assert qs.session_active(self._bjt(2026, 9, 12, 10, 0)) is False
        assert qs.session_active(self._bjt(2026, 9, 12, 22, 0)) is False
        # 周六北京 04:00 = 周五 16:00 ET,美股刚收(窗口 16:05 止)→ True;04:10 → False
        assert qs.session_active(self._bjt(2026, 9, 12, 4, 0)) is True
        assert qs.session_active(self._bjt(2026, 9, 12, 4, 10)) is False
