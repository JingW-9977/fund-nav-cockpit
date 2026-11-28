"""v1.9.45 行情热流接进 monitor / 读路径后的**等价性与零网络**证据。

三组不变量:

1. **投影等价**:热流命中时 `_fetch_all_data` 返回的 `prices` 与同一批上游数据走
   inline 真抓**逐字段相同** —— 热流只是换了取数通道,不改任何一个行情值。
2. **热命中零网络**:命中时 `FETCHER.get_prices` 一次都不被调用
   (这是本批要证明的那条主张),未命中时逐字回落 inline 并把需求登记给热流。
3. **身份如实**:自己出网抓的那一轮恒记 `source="inline"`,只有真从已发布快照读到的
   才是 `stream` —— 否则「热命中零网络」的证据就失真了。
   读路径(monitor 结果缓存 / `/api/valuation`)的对应断言在
   `tests/test_quote_stream_read_path.py`。

v1.16.0 起只有 prices 一条腿:盘中估值(GSZ)的取数链已删除,`_fetch_all_data` 只返回 prices。
全部不触网:NAV / 行情 / FX / 黄金全部 patch。
"""
import pytest

from core.engine import quote_stream as qs
from core.engine.monitor import LiveMonitorEngine
from web import cache_state


_FUND_LIST = [{"code": "270042", "name": "广发纳指"}]
_CACHE = {"270042": {"strategy": {"algo_id": "FIT", "anchor": "usIXIC"}}}
_PRICES = {"usIXIC": {"price": 100.0, "change_pct": 1.25, "date": "20260828", "time": "1030", "volume": 3.0}}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    cache_state.MONITOR_RESULT_CACHE.clear()
    # 旁路一律关掉:本文件只测取数通道,不测影子 / 穿透。
    monkeypatch.setenv("FC_MODEL_SHADOW", "0")
    monkeypatch.setenv("FC_SHADOW_ANCHORS", "0")
    yield
    cache_state.MONITOR_RESULT_CACHE.clear()


@pytest.fixture
def engine(monkeypatch):
    eng = LiveMonitorEngine()
    monkeypatch.setattr(eng, "_fetch_nav_worker", lambda code, cache=None: (code, None))
    monkeypatch.setattr("core.engine.monitor.nav_confirm_log.observe_batch", lambda acts: None)
    return eng


@pytest.fixture
def running_stream():
    s = qs.QuoteStream(period_seconds=3600.0)
    s._tick = lambda: None
    s.start()
    original = qs.STREAM
    qs.STREAM = s
    # 模块级函数(monitor / api_service 都走它们)必须指向同一条被测热流
    yield s
    qs.STREAM = original
    s.stop(timeout=2.0)


def _patch_upstream(monkeypatch, calls):
    def get_prices(codes):
        calls["prices"] += 1
        return dict(_PRICES)

    monkeypatch.setattr("core.engine.monitor.FETCHER.get_prices", get_prices)


class TestFetchAllDataParity:
    def test_stream_hit_matches_inline_result_field_by_field(self, engine, monkeypatch, running_stream):
        calls = {"prices": 0}
        _patch_upstream(monkeypatch, calls)
        # ① inline(热流还没快照)—— 与 v1.9.44 逐字相同的那条路径
        inline_prices = engine._fetch_all_data(list(_FUND_LIST), dict(_CACHE))
        assert calls == {"prices": 1} and isinstance(inline_prices, dict)
        # inline 成功顺手垫了冷启动快照
        assert running_stream.current() is not None
        # ② 热流命中 —— 同一批上游数据,结果必须逐字段相同
        hot_prices = engine._fetch_all_data(list(_FUND_LIST), dict(_CACHE))
        assert hot_prices == inline_prices
        assert calls == {"prices": 1}, "热命中不得再发一次行情网络"

    def test_empty_anchor_hot_hit_never_requests_invalid_qt(
        self, engine, monkeypatch, running_stream,
    ):
        """未核实空锚只用合法探针，热命中不把空码排成永久 missing。"""
        calls = []

        def get_prices(codes):
            calls.append(set(codes))
            return {code: {"price": 1.0} for code in codes}

        monkeypatch.setattr("core.engine.monitor.FETCHER.get_prices", get_prices)
        cache = {"003321": {"strategy": {"algo_id": "BASIC", "anchor": ""}}}
        funds = [{"code": "003321", "name": "易方达原油(QDII)"}]
        wanted = engine._collect_needed_qt_codes(funds, cache)
        assert "" not in wanted
        engine._fetch_all_data(funds, cache)
        assert len(calls) == 1 and "" not in calls[0]
        engine._fetch_all_data(funds, cache)
        assert len(calls) == 1, "空锚不得令热流每轮补抓"
        served = running_stream.acquire_partial(["", "not-valid", "usIXIC"], ["003321"])
        assert served is not None
        assert "" not in served[2] and "not-valid" not in served[2]
        assert "" not in running_stream._demand_qt
        assert "not-valid" not in running_stream._demand_qt

    def test_hot_hit_result_is_not_shared_with_the_snapshot(self, engine, monkeypatch, running_stream):
        _patch_upstream(monkeypatch, {"prices": 0})
        engine._fetch_all_data(list(_FUND_LIST), dict(_CACHE))
        first = engine._fetch_all_data(list(_FUND_LIST), dict(_CACHE))
        first["usIXIC"]["price"] = -1.0
        second = engine._fetch_all_data(list(_FUND_LIST), dict(_CACHE))
        assert second["usIXIC"]["price"] == 100.0, "快照必须按行拷贝,禁止跨 scope 串数据"

    def test_new_anchor_outside_the_plan_is_fetched_inline(self, engine, monkeypatch, running_stream):
        calls = {"prices": 0}
        _patch_upstream(monkeypatch, calls)
        engine._fetch_all_data(list(_FUND_LIST), dict(_CACHE))       # 冷启动 inline + 发布
        engine._fetch_all_data(list(_FUND_LIST), dict(_CACHE))       # 热命中
        assert calls == {"prices": 1}
        # 新加一只基金、锚不在快照里:本请求只补抓缺的那个锚,同时登记需求
        bigger = _FUND_LIST + [{"code": "017730", "name": "新基金"}]
        cache2 = dict(_CACHE, **{"017730": {"strategy": {"algo_id": "FIT", "anchor": "sh513100"}}})
        engine._fetch_all_data(bigger, cache2)
        assert calls == {"prices": 2}
        _qt, codes = running_stream._plan()
        assert "017730" in codes

    def test_new_fund_whose_anchor_is_already_covered_is_a_pure_hot_hit(self, engine, monkeypatch, running_stream):
        """v1.16.0:基金代码不再对应任何请求。新基金的锚已在快照里时一个网络请求都不发,仍登记进计划。"""
        calls = {"prices": 0}
        _patch_upstream(monkeypatch, calls)
        engine._fetch_all_data(list(_FUND_LIST), dict(_CACHE))       # 冷启动 inline + 发布
        bigger = _FUND_LIST + [{"code": "160213", "name": "同锚新基金"}]
        cache2 = dict(_CACHE, **{"160213": {"strategy": {"algo_id": "FIT", "anchor": "usIXIC"}}})
        with qs.capture_usage() as usage:
            prices = engine._fetch_all_data(bigger, cache2)
        assert calls == {"prices": 1} and usage.meta["source"] == "stream"
        assert prices["usIXIC"]["price"] == 100.0
        _qt, codes = running_stream._plan()
        assert "160213" in codes

    def test_stopped_stream_always_uses_inline(self, engine, monkeypatch):
        calls = {"prices": 0}
        _patch_upstream(monkeypatch, calls)
        engine._fetch_all_data(list(_FUND_LIST), dict(_CACHE))
        engine._fetch_all_data(list(_FUND_LIST), dict(_CACHE))
        assert calls == {"prices": 2}, "热流没跑时必须每轮真抓(与 v1.9.44 相同)"

    @pytest.mark.parametrize("scope_size", [436, 500])
    def test_large_scope_only_fetches_quotes_beyond_bounded_snapshot(
            self, engine, monkeypatch, running_stream, scope_size):
        codes = [f"{i:06d}" for i in range(scope_size)]
        qt_codes = [f"sh{i:06d}" for i in range(scope_size)]
        covered_qt = set(qt_codes[:400])
        running_stream._publish(
            prices={qt: {"price": i, "date": "20260921"}
                    for i, qt in enumerate(qt_codes[:400])},
            qt_codes=covered_qt, fund_codes=set(codes[:400]),
            cycle_ms=1.0, degraded=False, source="stream",
        )
        monkeypatch.setattr(engine, "_collect_needed_qt_codes",
                            lambda fund_list, cache: list(qt_codes))
        seen = []

        def get_prices(wanted):
            seen.append(tuple(wanted))
            return {qt: {"price": 1.0, "date": "20260921"} for qt in wanted}

        monkeypatch.setattr("core.engine.monitor.FETCHER.get_prices", get_prices)
        funds = [{"code": code, "name": code} for code in codes]
        results = []
        for _ in range(2):
            with qs.capture_usage() as usage:
                prices = engine._fetch_all_data(funds, {})
            results.append((prices, usage.meta))

        expected_qt = tuple(sorted(qt_codes[400:]))
        assert seen == [expected_qt, expected_qt]
        for prices, meta in results:
            assert len(prices) == scope_size
            assert meta["source"] == "mixed"
            assert meta["seq"] == running_stream.current().seq
            assert meta["published_wall"] == running_stream.current().published_wall

    def test_partial_fetches_only_the_missing_quotes(self, engine, monkeypatch, running_stream):
        running_stream._publish(
            prices={"sh600001": {"price": 1.0, "date": "20260921"}},
            qt_codes={"sh600001"}, fund_codes={"fund-a"},
            cycle_ms=1.0, degraded=False, source="stream",
        )
        monkeypatch.setattr(engine, "_collect_needed_qt_codes",
                            lambda fund_list, cache: ["sh600001", "sh600002"])
        seen = []
        monkeypatch.setattr("core.engine.monitor.FETCHER.get_prices",
                            lambda wanted: seen.append(tuple(wanted)) or {})
        with qs.capture_usage() as usage:
            prices = engine._fetch_all_data(
                [{"code": "fund-a", "name": "A"}], {})
        assert seen == [("sh600002",)]
        assert prices == {"sh600001": {"price": 1.0, "date": "20260921"}}
        assert usage.meta["source"] == "mixed" and usage.meta["degraded"] is True

    def test_partial_filters_extra_rows_and_cannot_overwrite_snapshot(
            self, engine, monkeypatch, running_stream):
        cached_price = {"price": 1.0, "date": "20260921"}
        running_stream._publish(
            prices={"sh600001": cached_price},
            qt_codes={"sh600001"}, fund_codes={"fund-a"},
            cycle_ms=1.0, degraded=False, source="stream",
        )
        monkeypatch.setattr(engine, "_collect_needed_qt_codes",
                            lambda fund_list, cache: ["sh600001", "sh600002"])
        monkeypatch.setattr(
            "core.engine.monitor.FETCHER.get_prices",
            lambda wanted: {
                "sh600001": {"price": 99.0, "date": "20990101"},
                "sh600002": {"price": 2.0, "date": "20260921"},
                "sh600003": {"price": 3.0, "date": "20990101"},
            },
        )
        with qs.capture_usage() as usage:
            prices = engine._fetch_all_data(
                [{"code": "fund-a", "name": "A"}, {"code": "fund-b", "name": "B"}], {})
        assert prices == {
            "sh600001": {"price": 1.0, "date": "20260921"},
            "sh600002": {"price": 2.0, "date": "20260921"},
        }
        assert running_stream.current().prices["sh600001"] == cached_price
        assert usage.meta["source"] == "mixed" and usage.meta["degraded"] is False

    def test_unrelated_price_rows_do_not_hide_missing_price_failure(
            self, engine, monkeypatch, running_stream):
        running_stream._publish(
            prices={"sh600001": {"price": 1.0, "date": "20260921"}},
            qt_codes={"sh600001"}, fund_codes=set(),
            cycle_ms=1.0, degraded=False, source="stream",
        )
        monkeypatch.setattr(engine, "_collect_needed_qt_codes",
                            lambda fund_list, cache: ["sh600001", "sh600002"])
        monkeypatch.setattr("core.engine.monitor.FETCHER.get_prices",
                            lambda wanted: {"sh600003": {"price": 9.0, "date": "20990101"}})
        with qs.capture_usage() as usage:
            prices = engine._fetch_all_data([], {})
        assert set(prices) == {"sh600001"}
        assert usage.meta["source"] == "mixed" and usage.meta["degraded"] is True


class TestUsageMetadata:
    def test_inline_and_hot_paths_report_their_own_source(self, engine, monkeypatch, running_stream):
        _patch_upstream(monkeypatch, {"prices": 0})
        with qs.capture_usage() as usage:
            engine._fetch_all_data(list(_FUND_LIST), dict(_CACHE))
        assert usage.meta["source"] == "inline"
        with qs.capture_usage() as usage:
            engine._fetch_all_data(list(_FUND_LIST), dict(_CACHE))
        assert usage.meta["source"] == "stream"
        assert usage.meta["seq"] >= 1

    def test_existing_uncovered_snapshot_reports_mixed_identity(
            self, engine, monkeypatch, running_stream):
        _patch_upstream(monkeypatch, {"prices": 0})
        # 先让热流有一份不覆盖本轮的快照：复用与补抓并存，身份必须是 mixed。
        running_stream._publish(prices={}, qt_codes={"sh000001"}, fund_codes={"000001"},
                                cycle_ms=1.0, degraded=False, source="stream")
        with qs.capture_usage() as usage:
            engine._fetch_all_data(list(_FUND_LIST), dict(_CACHE))
        assert usage.meta["source"] == "mixed" and usage.meta["seq"] is not None
        assert "missing_gsz_count" not in usage.meta and "missing_gsz_count" not in qs.describe(usage.meta)

    def test_only_price_stages_are_recorded(self, engine, monkeypatch, running_stream):
        """v1.16.0:`monitor_gsz_*` 四个阶段随 GSZ 取数链一起消失。"""
        from core import stage_timing
        _patch_upstream(monkeypatch, {"prices": 0})
        stages = []
        with stage_timing.stage_sink(lambda name, ms: stages.append(name)):
            engine._fetch_all_data(list(_FUND_LIST), dict(_CACHE))        # inline
            engine._fetch_all_data(list(_FUND_LIST), dict(_CACHE))        # 热命中
        assert "monitor_nav_wait" in stages and "monitor_price_wait" in stages
        assert {"quote_stream_miss", "quote_stream_hit"} <= set(stages)
        assert not [name for name in stages if "gsz" in name]


class TestScopeProjection:
    """★ P1-3:快照是**全实例并集**(所有 owner 的基金 + 锚),`acquire` 必须只把本次
    请求点名的那些行交回去。多给一行就不是「等价换通道」——monitor 的 `max_price_date`
    取的是 prices 里全部 date 的最大值,别的 owner 一条未来日期就能改掉本 scope 的估值。
    """

    _OTHER_LIST = [{"code": "017730", "name": "另一个 owner"}]
    _OTHER_CACHE = {"017730": {"strategy": {"algo_id": "FIT", "anchor": "sh513100"}}}
    _OTHER_PRICES = {"sh513100": {"price": 9.0, "change_pct": 3.0, "date": "20990101",
                                  "time": "1500", "volume": 1.0}}

    def _universe(self, engine):
        """两个 scope 的完整行情并集(= 后台热流一轮真会抓回来的那一份)。"""
        union_qt = set(engine._collect_needed_qt_codes(list(_FUND_LIST), dict(_CACHE)))
        union_qt |= set(engine._collect_needed_qt_codes(list(self._OTHER_LIST), dict(self._OTHER_CACHE)))
        prices = {qt: {"price": 1.0, "change_pct": 0.0, "date": "20260828",
                       "time": "1500", "volume": 1.0} for qt in union_qt}
        prices.update({k: dict(v) for k, v in _PRICES.items()})
        prices.update({k: dict(v) for k, v in self._OTHER_PRICES.items()})
        return prices

    def _patch_scoped_upstream(self, monkeypatch, engine):
        """inline 基线必须**按请求集合**返回,才能和热流投影同口径比。"""
        prices = self._universe(engine)
        calls = {"prices": 0}

        def get_prices(codes):
            calls["prices"] += 1
            wanted = set(codes)
            return {k: dict(v) for k, v in prices.items() if k in wanted}

        monkeypatch.setattr("core.engine.monitor.FETCHER.get_prices", get_prices)
        return calls

    def _publish_union(self, stream, engine):
        """把那份并集当成后台热流已发布的全局快照。"""
        prices = self._universe(engine)
        return stream._publish(
            prices=prices,
            qt_codes=set(prices), fund_codes={"270042", "017730"},
            cycle_ms=1.0, degraded=False, source="stream",
        )

    def test_hot_hit_returns_only_this_scope_and_matches_inline(self, engine, monkeypatch, running_stream):
        calls = self._patch_scoped_upstream(monkeypatch, engine)
        # ① inline 基线:上游只返本 scope 请求的那些行
        inline_prices = engine._fetch_all_data(list(_FUND_LIST), dict(_CACHE))
        # ② 换成「含别的 owner」的全局快照后热命中
        self._publish_union(running_stream, engine)
        hot_prices = engine._fetch_all_data(list(_FUND_LIST), dict(_CACHE))
        assert hot_prices == inline_prices, "热命中必须与 inline 逐字段等价"
        assert "sh513100" not in hot_prices, "别的 owner 的锚不得漏进本 scope"
        assert calls == {"prices": 1}, "热命中不得再出网"

    def test_future_dated_other_scope_quote_cannot_move_max_price_date(self, engine, monkeypatch,
                                                                      running_stream):
        self._patch_scoped_upstream(monkeypatch, engine)
        inline_prices = engine._fetch_all_data(list(_FUND_LIST), dict(_CACHE))
        self._publish_union(running_stream, engine)
        hot_prices = engine._fetch_all_data(list(_FUND_LIST), dict(_CACHE))
        # 与 run_monitor 里 `max_price_date` 逐字同款的算法
        def _max_date(prices):
            dates = [p.get("date", "") for p in prices.values() if p.get("date")]
            return max(dates) if dates else ""
        assert _max_date(hot_prices) == "20260828", f"未来日期串进了本 scope:{hot_prices}"
        assert _max_date(hot_prices) == _max_date(inline_prices)

    def test_other_scope_still_gets_its_own_rows(self, engine, monkeypatch, running_stream):
        self._patch_scoped_upstream(monkeypatch, engine)
        self._publish_union(running_stream, engine)
        prices = engine._fetch_all_data(list(self._OTHER_LIST), dict(self._OTHER_CACHE))
        assert "sh513100" in prices
        wanted = set(engine._collect_needed_qt_codes(list(self._OTHER_LIST), dict(self._OTHER_CACHE)))
        assert set(prices) == wanted, "投影是双向的:B scope 只拿到自己请求的那些行"


class TestFxNeedIsForwarded:
    def test_note_fx_needed_uses_the_existing_monitor_gate(self, monkeypatch):
        stream = qs.QuoteStream(period_seconds=3600.0)
        assert stream.fx_needed() is False
        stream.note_fx_needed(False)
        assert stream.fx_needed() is False, "不需要 FX 的组合不得被后台白抓汇率"
        stream.note_fx_needed(True)
        assert stream.fx_needed() is True
