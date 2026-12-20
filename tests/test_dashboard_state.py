"""首页「永不重建」阶段 A4 / A5 / A6:状态机(QuoteEvent / BaseReplaced)、统一发布协议、复合发布、页面接缝与红线。

方案 docs/DASHBOARD_STORAGE.md「测试策略」对应项,并钉住独立 Review R1 的四条 P1:
- 发布校验:同代次三分量各自单调(`(7,106,900,900)` 对 `(7,105,1000,1000)` 被拒)、新基底事实优先、旧基底覆盖被拒、
  时钟桶 / 事实版本不一致被拒、全等不发布;
- 覆盖每拍发布时 `_Entry.completed` 不变、10 s 仍排队重建,`computed_at` / fresh 用覆盖时刻;基底被换掉后旧覆盖值被拒;
- R1-P1-1 持仓投影消费本拍缓存副本:今日预估随新行情变化,官方字段逐字段不变(真实 `project_positions`,不打桩);
- R1-P1-2 复合发布只记最终候选(复合值)的证据,未展示的基底不进账本;复合被拒 → 退回基底、记基底证据;
- R1-P1-3 条目已不在基底上 → 不算、不记;R1-P1-4 基底证据被闸拒绝 → `publish_base` 返回 rejected、不换值,
  `_build` 按 StaleBuild 丢弃(不计失败、不回显);
- 快照未覆盖 / aux 缺失 → 跳过本拍;覆盖期间 data/ 下除展示证据外无文件变化;
- 开关:缺省不起线程、不订阅;`FC_DASHBOARD_STATE=1` 时热流发布 → worker 自动覆盖(端到端)。
"""
import copy
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from core import config, timeutil
from core.engine import quote_stream as qs
from core.engine.monitor import EstimateInputs, LiveMonitorEngine
from tests.store_helpers import FakeStore
from tests.test_estimate_isolation import _entry, _item, _ok_row
from web import fund_ops
from web.services import api_service, dashboard_state as ds, page_refresh
from web.services.page_refresh import BuiltPage, PageRefresh, StaleBuild, _Entry

BJT = timezone(timedelta(hours=8))
NOW = datetime(2026, 10, 30, 10, 30, tzinfo=BJT)          # A 股交易中
NEEDED_QT = ["sh000001", "sz399001", "sz399006", "sh000688", "sh000300"]
CODES = ["000001"]
KEY = ("dashboard", ("demo_user", "/tmp/demo_user"), ("nonadmin",))


def _prices(chg):
    return {qt: {"price": 3000.0 + chg, "change_pct": chg, "date": "20261030"} for qt in NEEDED_QT}


def _snapshot(seq, chg, *, covered_qt=None, covered_codes=None):
    return qs.QuoteSnapshot(
        prices=_prices(chg), covered_qt=frozenset(NEEDED_QT if covered_qt is None else covered_qt),
        covered_codes=frozenset(CODES if covered_codes is None else covered_codes), seq=seq,
        published_wall=1_700_000_000.0 + seq, published_monotonic=100.0 + seq,
        cycle_ms=12.0, degraded=False, source="stream", period_ms=5000,
    )


def _engine():
    """估值桩:est_rate 跟随沪深300涨幅(×0.9),其余字段来自 _ok_row;intraday 快照走真实构建(写进副本)。"""
    eng = LiveMonitorEngine()

    def fake(item, cache, prices, bond_avg, max_date, keys, fx_rates=None):
        chg = (prices.get("sh000300") or {}).get("change_pct", 0.0)
        row = _ok_row(item)
        row.update(est_rate=round(chg * 0.9, 4), is_today_real=True, est_source="实时估值", effective_date="2026-10-30",
                   actual=dict(cache[item["code"]]["actual"]), daily_est_pnl=Decimal(str(round(chg, 2))),
                   confidence="high", confidence_reason="")
        return row

    eng._estimate_fund = fake
    return eng


def _seed(store, eng, chg=0.5, seq=1, *, codes=CODES):
    """模拟 `_get_dashboard_payload` 产出的首页 BuiltPage + 基底 seed(含 `_cycle_inputs` 与推迟的证据批次)。"""
    fund_list = [_item(code) for code in codes]
    # 官净落在上一交易日(10-29):A 股白天市场 + 今日实时估值 → 持仓当日收益走盘中预估,不回显官方
    # (若官净落后 ≥2 个交易日会命中「慢披露始终回显官方」规则,今日预估就不随行情变)。
    cache = {code: {**_entry(), "actual": {**_entry()["actual"], "date": "2026-10-29"}} for code in codes}
    prices = _prices(chg)
    market_times = LiveMonitorEngine.market_times_from(prices, {}, now=NOW)
    cycle_cache = copy.deepcopy(cache)
    with timeutil.clock_override(NOW), eng.cycle_scope({"needed_qt": list(NEEDED_QT)}):
        rows = eng.estimate_rows(EstimateInputs(fund_list=fund_list, cache=cycle_cache, prices=prices, bond_avg={}, max_price_date="20261030", is_overseas_keys=set(),
                                                fx_rates={}, now_bjt=NOW))
        summary = eng.summarize_rows(rows, [])
        cycle_state = eng.cycle_state_snapshot()
    quote_meta = _snapshot(seq, chg).meta()
    monitor_data = {
        "results": rows, "market_times": market_times, "settled_msgs": [], "summary": summary, "fund_list": fund_list,
        "cached": False, "server_elapsed_ms": 5, "quote_snapshot": quote_meta,
        # 周期落盘后的视图 = 含本轮留样(intraday 快照)的 cycle_cache
        "_cycle_inputs": {"fund_list": fund_list, "cache": cycle_cache, "prices": prices, "bond_avg": {},
                          "max_price_date": "20261030", "is_overseas_keys": set(), "fx_rates": {}, "fx_needed": False,
                          "fx_as_of": 0.0, "gold_as_of": 0.0, "market_times": market_times, "settled_msgs": [],
                          "cycle_state": cycle_state},
    }
    with timeutil.clock_override(NOW):
        funds, capture_rows, incomparable = api_service.project_valuation(monitor_data, cycle_cache, fund_list)
        valuation = {"funds": funds, "market_times": market_times, "cached": False, "server_elapsed_ms": 5,
                     "snapshot": qs.describe(quote_meta), "display_evidence_status": {"persisted": None, "reason": "deferred"}}
        positions = fund_ops.project_positions(monitor_data, store, cache=cycle_cache, nav_log_view={})
        portfolio = api_service.portfolio_from_positions(positions)
        watchlist = api_service.get_watchlist_payload(store, _snapshot=api_service._ReadSnapshot(monitor_data, fund_list, cycle_cache))
        payload = api_service.assemble_dashboard(valuation, portfolio, watchlist, funds_revision="1:2:3")
    seed = {"store": store, "viewer_role": "user", "monitor_data": monitor_data, "funds": fund_list, "cache": cycle_cache,
            "funds_revision": "1:2:3", "evidence": {"capture_rows": capture_rows, "incomparable_dates": incomparable,
                                                     "identities": None, "scope": "demo_user"}}
    return BuiltPage(payload, quote_meta, facts={"day": "2026-10-30"}, seed=seed)


class _NoStream:
    def current(self):
        return None


@pytest.fixture
def world(monkeypatch):
    """状态机 + 页面刷新器 + 估值桩,时钟钉在 NOW;持仓投影真实运行(aux 判齐),证据记录打桩成功并记下所记行的 est_rate。"""
    monkeypatch.setattr(ds.timeutil, "now_bjt", lambda: NOW)
    monkeypatch.setattr(fund_ops, "_iter_missing_buy_ljjz", lambda *a, **k: iter(()))
    monkeypatch.setattr(fund_ops, "_collect_div_events_need", lambda *a, **k: {})
    recorded = []
    monkeypatch.setattr(api_service, "record_valuation_evidence",
                        lambda rows, inc, *, scope, identities=None: recorded.append([r["est_rate"] for r in rows])
                        or {"persisted": True, "reason": None})
    monkeypatch.setattr(qs, "STREAM", _NoStream())
    monkeypatch.setattr(qs, "session_active", lambda now=None: True)
    clock = {"now": 1000.0}
    pages = PageRefresh(clock=lambda: clock["now"])
    pages.start()
    pages._dispatch_locked = lambda: None            # 排队项留在 _waiting 里可断言,不真起构建
    monkeypatch.setattr(page_refresh, "PAGES", pages)
    eng = _engine()
    manager = ds.DashboardStateManager(engine=eng, clock=lambda: clock["now"])
    store = FakeStore([{**_item("000001")}], username="demo_user")
    try:
        yield {"pages": pages, "manager": manager, "engine": eng, "store": store, "clock": clock, "recorded": recorded}
    finally:
        manager.stop(timeout=2.0)
        pages.stop()


def _publish_base(world, chg=0.5, seq=1):
    """走统一发布协议:与 `page_refresh._build` 同款的 publish_fn 在页面锁内换值。返回 (entry, 基底 BuiltPage, verdict)。"""
    pages, manager, store = world["pages"], world["manager"], world["store"]
    value = _seed(store, world["engine"], chg=chg, seq=seq)
    entry = _Entry(token=("t",), completed=world["clock"]["now"], completed_wall=time.time())
    with pages._lock:
        pages._entries[KEY] = entry

    def precheck():
        with pages._lock:
            return pages._entries.get(KEY) is entry

    def commit(display):
        with pages._lock:
            if pages._entries.get(KEY) is not entry:
                return False
            entry.base_value = value
            entry.value = display
            entry.completed = world["clock"]["now"]
            entry.completed_wall = time.time()
            return True

    verdict = manager.publish_base(KEY, value, precheck, commit)
    return entry, value, verdict


def _official_fields(positions):
    return [(p["code"], p["nav"], p["pnl_rate"], p["pnl_method"], p["total_cost"], p["shares"]) for p in positions]


# ── 发布校验 ──────────────────────────────────────────────────────────────────

class TestAcceptReason:
    V = ds.VersionVector

    def test_same_generation_each_component_must_not_regress(self):
        shown = self.V(7, 105, 1000.0, 1000.0, ("b",), ("f",))
        ok = lambda c: ds.accept_reason(shown, c, current_gen=7, facts_version=("f",), bucket=("b",))  # noqa: E731
        assert ok(self.V(7, 106, 1000.0, 1000.0, ("b",), ("f",))) is None
        assert ok(self.V(7, 106, 900.0, 900.0, ("b",), ("f",))) == "fx_regress"
        assert ok(self.V(7, 106, 1000.0, 900.0, ("b",), ("f",))) == "gold_regress"
        assert ok(self.V(7, 104, 1100.0, 1100.0, ("b",), ("f",))) == "quotes_seq_regress"
        assert ok(self.V(7, 105, 1000.0, 1000.0, ("b",), ("f",))) == "no_change"
        assert ok(self.V(7, 105, 1001.0, 1000.0, ("b",), ("f",))) is None       # 只 FX 更新也算新东西

    def test_new_base_is_facts_first_even_if_quotes_regress(self):
        shown = self.V(7, 105, 1000.0, 1000.0, ("b",), ("f",))
        newer = self.V(8, 103, 900.0, 900.0, ("b",), ("g",))
        assert ds.accept_reason(shown, newer, current_gen=8, facts_version=("g",), bucket=("b",)) is None

    def test_stale_base_bucket_and_facts_rejected(self):
        shown = self.V(7, 105, 1.0, 1.0, ("b",), ("f",))
        assert ds.accept_reason(shown, self.V(6, 200, 9.0, 9.0, ("b",), ("f",)), current_gen=7, facts_version=("f",), bucket=("b",)) == "stale_base"
        assert ds.accept_reason(shown, self.V(7, 106, 1.0, 1.0, ("x",), ("f",)), current_gen=7, facts_version=("f",), bucket=("b",)) == "clock_bucket"
        assert ds.accept_reason(shown, self.V(7, 106, 1.0, 1.0, ("b",), ("z",)), current_gen=7, facts_version=("f",), bucket=("b",)) == "facts_version"
        assert ds.accept_reason(None, self.V(7, 1, 0.0, 0.0, ("b",), ("f",)), current_gen=7, facts_version=("f",), bucket=("b",)) is None

    def test_clock_bucket_from_market_times(self):
        mt = LiveMonitorEngine.market_times_from(_prices(0.1), {}, now=NOW)
        bucket = ds.clock_bucket(mt)
        assert bucket[0] == "2026-10-30" and ("cn", "交易中") in bucket[1] and bucket[2] is True
        closed = LiveMonitorEngine.market_times_from(_prices(0.1), {}, now=NOW.replace(hour=20))
        assert ds.clock_bucket(closed) != bucket


# ── 热流订阅 ──────────────────────────────────────────────────────────────────

class TestQuoteStreamSubscribe:
    def test_publish_notifies_subscribers_and_tolerates_failures(self, monkeypatch):
        monkeypatch.setattr(qs, "_SUBSCRIBERS", [])
        seen, boom = [], []

        def bad(_snapshot):
            boom.append(1)
            raise RuntimeError("subscriber down")

        qs.subscribe(seen.append)
        qs.subscribe(bad)
        qs.subscribe(seen.append)                       # 重复注册只记一次
        stream = qs.QuoteStream(period_seconds=3600.0, round_deadline=5.0)
        monkeypatch.setattr(stream, "_prime_seed", lambda gen: None)
        assert stream.start() is True
        try:
            snap = stream._publish(prices={"sh000300": {"price": 1.0}}, qt_codes={"sh000300"},
                                   fund_codes=set(), cycle_ms=1.0, degraded=False, source="stream")
            assert snap is not None and seen == [snap] and boom == [1]
            qs.unsubscribe(seen.append)
            stream._publish(prices={"sh000300": {"price": 2.0}}, qt_codes={"sh000300"},
                            fund_codes=set(), cycle_ms=1.0, degraded=False, source="stream")
            assert len(seen) == 1 and boom == [1, 1]
        finally:
            stream.stop(timeout=3.0)
        with pytest.raises(TypeError):
            qs.subscribe("not callable")


# ── 页面接缝 ──────────────────────────────────────────────────────────────────

class TestPublishOverlayAndRead:
    def test_overlay_replaces_value_only_when_base_matches(self, world):
        pages, clock = world["pages"], world["clock"]
        base = BuiltPage({"valuation": {}, "portfolio": {"positions": []}}, {"seq": 1, "source": "stream", "published_wall": 1.0})
        entry = _Entry(token=("t",), value=base, base_value=base, completed=clock["now"], completed_wall=time.time())
        with pages._lock:
            pages._entries[KEY] = entry
        overlay = BuiltPage({"valuation": {"x": 1}, "portfolio": {"positions": []}}, {"seq": 2, "source": "stream", "published_wall": 2.0})
        clock["now"] += 5
        assert pages.entry_on_base(KEY, base) is True
        assert pages.publish_overlay(KEY, base, overlay) is True
        assert entry.value is overlay and entry.base_value is base and entry.completed == 1000.0
        assert entry.overlay_rendered_at == 1005.0
        other = BuiltPage({}, None)
        assert pages.entry_on_base(KEY, other) is False
        assert pages.publish_overlay(KEY, other, overlay) is False          # 基底不符
        assert pages.publish_overlay(("dashboard", ("nobody", "/x"), ()), base, overlay) is False

    def test_read_uses_overlay_time_but_still_queues_rebuild_on_cycle_age(self, world):
        pages, clock = world["pages"], world["clock"]
        base = BuiltPage({"valuation": {"funds": []}, "portfolio": {"positions": []}}, {"seq": 1, "source": "stream", "published_wall": 1.0})
        entry = _Entry(token=("t",), value=base, base_value=base, completed=clock["now"], completed_wall=1_700_000_000.0)
        with pages._lock:
            pages._entries[KEY] = entry
        clock["now"] += 12                                                      # 周期年龄 12 s ≥ FRESH_SECONDS
        overlay = BuiltPage({"valuation": {"funds": [1]}, "portfolio": {"positions": []}}, {"seq": 2, "source": "stream", "published_wall": 2.0})
        assert pages.publish_overlay(KEY, base, overlay)
        entry.overlay_rendered_wall = 1_700_000_100.0
        result = pages.read(KEY, lambda: ("t",), lambda: None)
        assert result["valuation"]["funds"] == [1]
        assert result["refresh"]["state"] == "fresh"                             # 覆盖刚发布 → fresh 标签
        assert result["refresh"]["age_ms"] == 0.0
        assert result["refresh"]["computed_at"] == datetime.fromtimestamp(1_700_000_100.0, timezone.utc).isoformat()
        assert KEY in pages._waiting                                           # 但完整周期年龄 ≥ 10 s 仍排队重建
        assert entry.completed == 1000.0

    def test_prebuild_publish_takes_account_lock_and_drops_base(self, world, monkeypatch):
        pages, manager, store = world["pages"], world["manager"], world["store"]
        monkeypatch.setenv("FC_DASHBOARD_STATE", "1")
        monkeypatch.setattr(ds, "MANAGER", manager)
        entry, base_value, verdict = _publish_base(world)
        assert verdict == "published" and manager._state(KEY).base is not None
        prebuilt = BuiltPage({"valuation": {}}, None, facts={"day": "2026-10-30"})
        monkeypatch.setattr(page_refresh, "source_token", lambda s: ("src",))
        monkeypatch.setattr(page_refresh, "_dashboard_disk_identity", lambda s, **k: {"day": "2026-10-30"})
        monkeypatch.setattr(page_refresh, "_save_dashboard_snapshot", lambda *a, **k: True)
        store.root = "/tmp/demo_user"
        key = ("dashboard", ("demo_user", "/tmp/demo_user"), ("nonadmin",))
        assert key == KEY
        assert pages.publish_dashboard(store, prebuilt, source=("src",)) is True
        state = manager._state(KEY)
        assert state.base is None and manager.stats()["bases_dropped"] == 1
        assert manager.overlay(state, _snapshot(2, 1.5)) is False               # 没有基底,不再覆盖

    def test_prebuild_loses_to_base_published_between_its_check_and_swap(self, world, monkeypatch):
        """P1-5:预建核对完盘上身份后，状态机经统一发布协议换上了新基底(官净已更正)。预建在账户发布锁内发现
        条目快照已变，重核盘上身份不再相符 → 不换值、不放弃基底、不落盘;状态机继续在新基底上覆盖。"""
        pages, manager = world["pages"], world["manager"]
        store = world["store"]
        monkeypatch.setenv("FC_DASHBOARD_STATE", "1")
        monkeypatch.setattr(ds, "MANAGER", manager)
        disk = {"identity": {"day": "2026-10-30", "nav": "1.10"}}
        raced = {}

        def identity(_store, **_kwargs):
            current = dict(disk["identity"])
            if not raced:
                disk["identity"] = {"day": "2026-10-30", "nav": "1.11"}
                raced["published"] = _publish_base(world, chg=0.6, seq=2)
            return current

        saved = []
        monkeypatch.setattr(page_refresh, "source_token", lambda s: ("src",))
        monkeypatch.setattr(page_refresh, "_dashboard_disk_identity", identity)
        monkeypatch.setattr(page_refresh, "_save_dashboard_snapshot", lambda *a, **k: saved.append(a) or True)
        store.root = "/tmp/demo_user"
        prebuilt = BuiltPage({"valuation": {}}, None, facts={"day": "2026-10-30", "nav": "1.10"})
        assert pages.publish_dashboard(store, prebuilt, source=("src",)) is False
        entry, base_value, verdict = raced["published"]
        assert verdict == "published"
        assert pages._entries[KEY] is entry and entry.base_value is base_value and entry.value is not prebuilt
        state = manager._state(KEY)
        assert state.base is not None and state.base.value is base_value
        assert manager.stats().get("bases_dropped", 0) == 0 and saved == []
        assert manager.overlay(state, _snapshot(3, 1.5)) is True               # 基底仍在,覆盖照常


# ── 状态机覆盖 ────────────────────────────────────────────────────────────────

class TestOverlay:
    def test_quote_event_overlays_market_fields_and_positions_keep_official(self, world):
        manager = world["manager"]
        entry, base_value, verdict = _publish_base(world, chg=0.5, seq=1)
        assert verdict == "published" and entry.value is base_value
        assert world["recorded"] == [[0.45]]                                      # 基底证据经发布入口记了一次(最终候选 = 基底)
        assert entry.value.payload["valuation"]["display_evidence_status"] == {"persisted": True, "reason": None}
        state = manager._state(KEY)
        before = copy.deepcopy(entry.value.payload)
        assert manager.overlay(state, _snapshot(2, 1.5)) is True
        after = entry.value.payload
        assert after["valuation"]["funds"][0]["est_rate"] == 1.35 and before["valuation"]["funds"][0]["est_rate"] == 0.45
        assert after["valuation"]["snapshot"]["seq"] == 2 and after["valuation"]["cached"] is True
        # R1-P1-1:持仓行消费本拍缓存副本 —— 今日预估随行情更新,官方字段逐字段不变
        pos_before, pos_after = before["portfolio"]["positions"][0], after["portfolio"]["positions"][0]
        assert pos_after["est_rate"] == 1.35 and pos_before["est_rate"] == 0.45
        assert pos_after["estimated_daily_pnl"] is not None and pos_after["estimated_daily_pnl"] != pos_before["estimated_daily_pnl"]
        assert pos_after["estimated_daily_pnl"] > pos_before["estimated_daily_pnl"]
        assert _official_fields(after["portfolio"]["positions"]) == _official_fields(before["portfolio"]["positions"])
        assert after["watchlist"] == before["watchlist"] and after["funds_revision"] == "1:2:3"
        assert entry.completed == 1000.0 and entry.overlay_rendered_at == 1000.0 and entry.base_value is base_value
        assert entry.overlay_rendered_wall > 0.0
        assert state.displayed.quotes_seq == 2 and world["recorded"] == [[0.45], [1.35]]
        assert entry.value.market_version == (2, state.displayed.fx_as_of, state.displayed.gold_as_of)
        assert manager.stats()["overlays_published"] == 1

    def test_base_inputs_are_not_mutated_by_overlays(self, world):
        manager = world["manager"]
        _publish_base(world)
        state = manager._state(KEY)
        frozen = copy.deepcopy(state.base.inputs["cache"])
        assert manager.overlay(state, _snapshot(2, 1.5))
        assert state.base.inputs["cache"] == frozen                              # 留样只推进在副本上

    def test_same_or_older_snapshot_is_skipped(self, world):
        manager = world["manager"]
        _publish_base(world, seq=1)
        state = manager._state(KEY)
        assert manager.overlay(state, _snapshot(1, 9.9)) is False
        assert manager.stats()["skipped_no_change"] == 1

    def test_evidence_rejection_blocks_publication(self, world, monkeypatch):
        manager = world["manager"]
        entry, base_value, _ = _publish_base(world)
        monkeypatch.setattr(api_service, "record_valuation_evidence",
                            lambda rows, inc, *, scope, identities=None: {"persisted": False, "reason": "evidence_gate_rejected"})
        state = manager._state(KEY)
        assert manager.overlay(state, _snapshot(2, 1.5)) is False
        assert entry.value is base_value and state.displayed.quotes_seq == 1
        assert manager.stats()["evidence_rejected"] == 1

    def test_entry_replaced_outside_protocol_is_detected_before_evidence(self, world):
        """R1-P1-3:条目已不在基底上 → 预检拦下,不算、不记证据、基底作废。"""
        manager = world["manager"]
        entry, base_value, _ = _publish_base(world)
        state = manager._state(KEY)
        other = BuiltPage({}, None)
        entry.base_value = other                                                  # 非协议路径换掉了基底
        recorded_before = list(world["recorded"])
        assert manager.overlay(state, _snapshot(2, 1.5)) is False
        assert world["recorded"] == recorded_before
        assert manager.stats()["skipped_entry_replaced"] == 1 and state.base is None and entry.value is base_value

    def test_clock_bucket_change_rejects_until_next_cycle(self, world, monkeypatch):
        manager = world["manager"]
        _publish_base(world)
        state = manager._state(KEY)
        monkeypatch.setattr(ds.timeutil, "now_bjt", lambda: NOW.replace(hour=20))   # 收盘后 → 桶变
        assert manager.overlay(state, _snapshot(2, 1.5)) is False
        assert manager.stats()["publish_rejected_clock_bucket"] == 1

    def test_partial_snapshot_and_missing_aux_skip(self, world, monkeypatch):
        manager = world["manager"]
        _publish_base(world)
        state = manager._state(KEY)
        assert manager.overlay(state, _snapshot(2, 1.5, covered_qt=["sh000300"])) is False
        assert manager.stats()["skipped_snapshot_partial"] == 1
        monkeypatch.setattr(fund_ops, "_iter_missing_buy_ljjz", lambda *a, **k: iter([("000001", "2026-01-05", None)]))
        assert manager.overlay(state, _snapshot(3, 1.5)) is False
        assert manager.stats()["skipped_aux_missing"] == 1

    def test_beat_that_could_not_read_the_lab_ledger_publishes_nothing(self, world):
        """这一拍有基金读不到记账台的记录:它的展示值沿用的是基底副本里的章(或现行算法),而副本可能比盘上的旧——
        别的周期已经把冻结的预测写进了缓存和展示证据。这一拍不出候选、不记证据,留给读盘上缓存的完整周期;
        读得到记录的下一拍照常。"""
        manager, eng = world["manager"], world["engine"]
        _publish_base(world)
        state = manager._state(KEY)
        fake, unreadable = eng._estimate_fund, [True]

        def estimate(item, *args, **kwargs):
            if unreadable[0]:
                eng._cycle_champion_unreadable.append(item["code"])     # 主估值函数读不到记录时记下的
            return fake(item, *args, **kwargs)

        eng._estimate_fund = estimate
        recorded_before = list(world["recorded"])
        assert manager.overlay(state, _snapshot(2, 1.5)) is False
        assert manager.stats()["skipped_lab_ledger_unreadable"] == 1 and world["recorded"] == recorded_before
        unreadable[0] = False
        assert manager.overlay(state, _snapshot(3, 1.5)) is True
        assert len(world["recorded"]) == len(recorded_before) + 1

    def test_stale_base_is_not_overlaid(self, world):
        manager, clock = world["manager"], world["clock"]
        _publish_base(world)
        state = manager._state(KEY)
        clock["now"] += ds.BASE_MAX_AGE_SECONDS + 1
        assert manager.overlay(state, _snapshot(2, 1.5)) is False
        assert manager.stats()["skipped_base_stale"] == 1

    def test_overlay_writes_nothing_but_evidence(self, world):
        manager = world["manager"]
        _publish_base(world)
        state = manager._state(KEY)
        data_dir = config.DATA_DIR
        before = {p: p.stat().st_mtime_ns for p in data_dir.rglob("*") if p.is_file()}
        assert manager.overlay(state, _snapshot(2, 1.5))
        after = {p: p.stat().st_mtime_ns for p in data_dir.rglob("*") if p.is_file()}
        changed = {p for p in set(before) | set(after) if before.get(p) != after.get(p)}
        assert all(p.name == "display_evidence.json" for p in changed), changed


class TestPublishBaseProtocol:
    class _Stream:
        def current(self):
            return _snapshot(3, 2.0)

    def test_composite_records_only_the_final_candidate(self, world, monkeypatch):
        """R1-P1-2:复合值胜出 → 只记复合值的证据,未展示的基底不进账本。"""
        manager = world["manager"]
        monkeypatch.setattr(qs, "STREAM", self._Stream())
        entry, base_value, verdict = _publish_base(world, chg=0.5, seq=1)
        assert verdict == "published" and entry.value is not base_value and entry.base_value is base_value
        assert entry.value.payload["valuation"]["funds"][0]["est_rate"] == 1.8
        assert entry.value.payload["valuation"]["snapshot"]["seq"] == 3
        assert world["recorded"] == [[1.8]]
        state = manager._state(KEY)
        assert state.displayed.quotes_seq == 3 and state.gen == 1
        assert manager.stats()["composite_published"] == 1

    @pytest.mark.parametrize("changed_code, accepted", [
        ("990001", False),   # 只在完整周期读不到
        ("990002", False),   # 只在新行情重算时读不到
        ("990003", True),    # 两次都能读到，别的账户更新它不应挡住整页
    ])
    def test_base_rechecks_only_codes_unreadable_in_either_pass(self, world, monkeypatch, tmp_path,
                                                                changed_code, accepted):
        codes = ("990001", "990002", "990003")
        eng = world["engine"]
        estimate = eng._estimate_fund

        def estimate_with_read_failure(item, *args, **kwargs):
            if item["code"] == unreadable_code:
                eng._cycle_champion_unreadable.append(unreadable_code)
            return estimate(item, *args, **kwargs)

        monkeypatch.setattr(eng, "_estimate_fund", estimate_with_read_failure)
        unreadable_code = codes[0]
        store = FakeStore([_item(code) for code in codes], username="demo_user")
        base = _seed(store, eng, codes=codes)
        monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "quant_engine_cache.json")
        assert config.save_cache(base.seed["cache"]) == set()
        base.seed["monitor_data"]["_cache_view"] = config.load_cache_view(codes)

        # 底稿已算完，另一个写者更新一只基金的分片，官净仍相同。
        changed = config.load_cache_view((changed_code,))
        changed[changed_code]["pending_estimates"] = {"20261030": {"rate": 0.75}}
        assert config.save_cache(changed) == set()
        unreadable_code = codes[1]
        monkeypatch.setattr(qs.STREAM, "current", lambda: _snapshot(3, 2.0, covered_codes=codes))
        published = []
        verdict = world["manager"].publish_base(KEY, base, lambda: True, lambda page: published.append(page) or True)
        assert verdict == ("published" if accepted else "rejected")
        assert published == ([base] if accepted else [])
        assert world["recorded"] == ([[0.45] * len(codes)] if accepted else [])

    def test_unreadable_base_without_new_quotes_still_needs_its_cache_view(self, world):
        value = _seed(world["store"], world["engine"])
        value.seed["monitor_data"]["_cycle_inputs"]["cycle_state"]["champion_unreadable"] = list(CODES)
        calls = []
        verdict = world["manager"].publish_base(KEY, value, lambda: True, calls.append)
        assert verdict == "rejected" and calls == [] and world["recorded"] == []

    def test_composite_rejected_by_gate_falls_back_to_base_evidence(self, world, monkeypatch):
        manager = world["manager"]
        monkeypatch.setattr(qs, "STREAM", self._Stream())
        recorded = []

        def record(rows, inc, *, scope, identities=None):
            rates = [r["est_rate"] for r in rows]
            recorded.append(rates)
            if rates == [1.8]:
                return {"persisted": False, "reason": "evidence_gate_rejected"}
            return {"persisted": True, "reason": None}

        monkeypatch.setattr(api_service, "record_valuation_evidence", record)
        entry, base_value, verdict = _publish_base(world)
        assert verdict == "published" and entry.value is base_value
        assert recorded == [[1.8], [0.45]]
        assert manager.stats()["composite_rejected_evidence"] == 1 and manager._state(KEY).displayed.quotes_seq == 1

    def test_base_rejected_by_gate_is_not_published(self, world, monkeypatch):
        """R1-P1-4:基底证据被闸拒绝 → rejected、publish_fn 不被调用、不换基底。"""
        manager, store = world["manager"], world["store"]
        monkeypatch.setattr(api_service, "record_valuation_evidence",
                            lambda rows, inc, *, scope, identities=None: {"persisted": False, "reason": "evidence_gate_rejected"})
        value = _seed(store, world["engine"])
        calls = []
        assert manager.publish_base(KEY, value, lambda: True, lambda display: calls.append(display) or True) == "rejected"
        assert calls == [] and manager._state(KEY).base is None
        assert manager.stats()["base_rejected_evidence"] == 1

    def test_build_treats_rejected_base_as_stale(self, world, monkeypatch):
        """页面层:_build 收到 rejected → StaleBuild 路径(不发布、不计失败、不进退避)。"""
        pages, manager, store = world["pages"], world["manager"], world["store"]
        monkeypatch.setattr(ds, "MANAGER", manager)
        monkeypatch.setattr(api_service, "record_valuation_evidence",
                            lambda rows, inc, *, scope, identities=None: {"persisted": False, "reason": "evidence_gate_rejected"})
        value = _seed(store, world["engine"])
        entry = _Entry(token=("t",))
        with pages._lock:
            pages._entries[KEY] = entry
            pages._running[KEY] = entry
        pages._build(KEY, entry, pages._generation, lambda: ("t",), lambda: value)
        assert entry.value is None and entry.failed is False and entry.failures == 0 and entry.retry_at == 0.0
        assert manager._state(KEY).base is None

    def test_build_publishes_base_and_registers_state(self, world, monkeypatch):
        pages, manager, store = world["pages"], world["manager"], world["store"]
        monkeypatch.setattr(ds, "MANAGER", manager)
        value = _seed(store, world["engine"])
        entry = _Entry(token=("t",))
        with pages._lock:
            pages._entries[KEY] = entry
            pages._running[KEY] = entry
        pages._build(KEY, entry, pages._generation, lambda: ("t",), lambda: value)
        assert entry.value is value and entry.base_value is value and entry.overlay_rendered_at is None
        assert manager._state(KEY).base is not None and world["recorded"] == [[0.45]]

    def test_composite_failure_leaves_base_visible(self, world, monkeypatch):
        manager = world["manager"]
        monkeypatch.setattr(qs, "STREAM", self._Stream())
        monkeypatch.setattr(manager, "compute", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("boom")))
        entry, base_value, verdict = _publish_base(world)
        assert verdict == "published" and entry.value is base_value and manager.stats()["composite_errors"] == 1
        assert manager._state(KEY).displayed == manager._state(KEY).base.vector

    def test_seed_without_cycle_inputs_registers_no_base(self, world):
        manager, store = world["manager"], world["store"]
        value = BuiltPage({"valuation": {}}, None, seed={"store": store, "monitor_data": {"results": []}})
        shown = []
        assert manager.publish_base(KEY, value, lambda: True, lambda display: shown.append(display) or True) == "published"
        assert shown == [value] and manager.stats()["bases"] == 0

    def test_publish_fn_refusal_keeps_old_state(self, world):
        manager = world["manager"]
        _publish_base(world, seq=1)
        state = manager._state(KEY)
        value = _seed(world["store"], world["engine"], chg=0.7, seq=2)
        recorded_before = list(world["recorded"])
        assert manager.publish_base(KEY, value, lambda: False, lambda display: True) == "discarded"
        assert world["recorded"] == recorded_before                             # 预检不过:不记证据
        assert state.gen == 1 and state.base.quotes_seq == 1
        assert manager.stats()["base_discarded_precheck"] == 1


EVIDENCE_SOURCE = ["file", "/data/valuation_profile.json", 1, 2]


@pytest.fixture
def market_evidence(monkeypatch):
    """可控的官方市场证据:来源标识与版次(状态机里比对用;真实的分组查询不受影响)。"""
    state = {"source": tuple(EVIDENCE_SOURCE), "generation": 7}
    monkeypatch.setattr(ds.market_facts, "snapshot",
                        lambda: ds.market_facts.Evidence(state["source"], {}, state["generation"]))
    monkeypatch.setattr(ds.market_facts, "generation", lambda: state["generation"])
    return state


def _bump_generation_during_compute(monkeypatch, market_evidence):
    """重算分组的那一刻官方证据换了一版(资料更新 / 没了 / 那一次没读出来)。"""
    real = api_service.project_valuation

    def project(*args, **kwargs):
        market_evidence["generation"] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(api_service, "project_valuation", project)


class TestMarketEvidenceBinding:
    """v1.16.0 复审 B 第六轮:状态机在基底上整页重算(行情覆盖 / 复合发布 / 资金事件),「A股 / 海外」分组也会重算。
    重算必须与基底用同一份官方市场证据,算出来的页面带着同一个来源标识;来源不同、重算期间换版、
    或页面没带来源,都不得换成可见值(页面条目的盘上身份记的是基底那份证据)。"""

    def _based(self, world):
        entry, base_value, verdict = _publish_base(world)
        assert verdict == "published"
        base_value.evidence_source = list(EVIDENCE_SOURCE)        # 基底页面由 build_dashboard_page 带出来源
        return entry, base_value, world["manager"]._state(KEY)

    def test_overlay_carries_the_base_evidence_source(self, world, market_evidence):
        entry, base_value, state = self._based(world)
        assert world["manager"].overlay(state, _snapshot(2, 1.5)) is True
        assert entry.value is not base_value and entry.value.evidence_source == EVIDENCE_SOURCE

    @pytest.mark.parametrize("source", [
        ("unreadable", "/data/valuation_profile.json", 1, 2),     # 此刻资料读不出来:只能按名称分
        ("absent", "/data/valuation_profile.json"),
        ("file", "/data/valuation_profile.json", 9, 2),           # 资料已更新成另一版
    ])
    def test_overlay_is_skipped_when_the_evidence_is_not_the_base_one(self, world, market_evidence, source):
        entry, base_value, state = self._based(world)
        market_evidence["source"] = source
        assert world["manager"].overlay(state, _snapshot(2, 1.5)) is False
        assert entry.value is base_value and world["recorded"] == [[0.45]], "不换值、不记证据"
        assert world["manager"].stats()["skipped_market_evidence_changed"] == 1

    def test_overlay_is_skipped_when_the_evidence_changes_while_regrouping(self, world, monkeypatch, market_evidence):
        entry, base_value, state = self._based(world)
        _bump_generation_during_compute(monkeypatch, market_evidence)
        assert world["manager"].overlay(state, _snapshot(2, 1.5)) is False
        assert entry.value is base_value and world["recorded"] == [[0.45]]
        assert world["manager"].stats()["skipped_market_evidence_changed"] == 1

    def test_composite_falls_back_to_the_base_when_the_evidence_changes_while_regrouping(
            self, world, monkeypatch, market_evidence):
        monkeypatch.setattr(qs, "STREAM", TestPublishBaseProtocol._Stream())
        _bump_generation_during_compute(monkeypatch, market_evidence)
        entry, base_value, verdict = _publish_base(world)
        assert verdict == "published" and entry.value is base_value, "复合值作废,基底单独可见"
        assert world["recorded"] == [[0.45]], "只记基底的证据"
        assert world["manager"].stats()["composite_skipped_market_evidence_changed"] == 1

    def test_funds_event_is_skipped_when_the_evidence_changes_while_regrouping(
            self, world, monkeypatch, market_evidence):
        manager = _armed(world, monkeypatch)
        entry, base_value, _ = _publish_base(world)
        base_value.evidence_source = list(EVIDENCE_SOURCE)
        ticket = manager.register_funds_write(world["store"], _rows(), ["000001"], AFTER, "r")
        ticket.submit()
        _bump_generation_during_compute(monkeypatch, market_evidence)
        assert manager.drain_funds_events() == 1
        assert ticket.wait(0) == "skipped:market_evidence_changed"
        assert world["pages"]._entries[KEY].value is None, "保持等待态,读取照常排队完整重建"

    def test_funds_event_page_carries_the_base_evidence_source(self, world, monkeypatch, market_evidence):
        manager = _armed(world, monkeypatch)
        entry, base_value, _ = _publish_base(world)
        base_value.evidence_source = list(EVIDENCE_SOURCE)
        ticket = manager.register_funds_write(world["store"], _rows(), ["000001"], AFTER, "r")
        ticket.submit()
        assert manager.drain_funds_events() == 1 and ticket.wait(0) == ds.FUNDS_PUBLISHED
        assert world["pages"]._entries[KEY].value.evidence_source == EVIDENCE_SOURCE

    def test_visible_value_is_not_swapped_for_a_page_without_the_base_evidence_source(self, world):
        """换可见值前的最后一道核对(来源丢失 / 来源不同):行情覆盖与资金事件两条提交入口都拒绝。"""
        pages, clock = world["pages"], world["clock"]
        base = BuiltPage({"valuation": {}, "portfolio": {"positions": []}}, {"seq": 1},
                         evidence_source=list(EVIDENCE_SOURCE))
        lost = BuiltPage({"valuation": {"x": 1}, "portfolio": {"positions": []}}, {"seq": 2})
        other = BuiltPage({"valuation": {"x": 2}, "portfolio": {"positions": []}}, {"seq": 2},
                          evidence_source=["unreadable", "/data/valuation_profile.json", 1, 2])
        same = BuiltPage({"valuation": {"x": 3}, "portfolio": {"positions": []}}, {"seq": 2},
                         evidence_source=list(EVIDENCE_SOURCE))
        entry = _Entry(token=AFTER, value=base, base_value=base, completed=clock["now"], completed_wall=time.time())
        with pages._lock:
            pages._entries[KEY] = entry
        for bad in (lost, other):
            assert pages.publish_overlay(KEY, base, bad) is False
            assert pages.publish_funds_event(KEY, AFTER, base, bad) is False
            assert entry.value is base and entry.base_value is base
        assert pages.publish_overlay(KEY, base, same) is True and entry.value is same
        assert pages.publish_funds_event(KEY, AFTER, base, same) is True and entry.base_value is same
        assert page_refresh._same_evidence_as_base(BuiltPage({}), BuiltPage({})) is True, "都不涉及(非首页)算一致"


class TestInterleavings:
    """Review R2 P1:计算中途的软写入 / 硬失效都在账户发布锁下有全序,落选候选不污染证据。"""

    @staticmethod
    def _identity(stamp):
        return {"day": "2026-10-30", "account": "demo_user", "code_version": "v1.13.0", "code_fingerprint": "fp",
                "funds": stamp, "money_basis": "m"}

    def test_soft_write_during_overlay_compute_discards_candidate_without_evidence(self, world, monkeypatch):
        pages, manager = world["pages"], world["manager"]
        monkeypatch.setenv("FC_DASHBOARD_STATE", "1")
        monkeypatch.setattr(ds, "MANAGER", manager)
        entry, base_value, _ = _publish_base(world)
        before, after = ("2026-10-30", "/f", 1), ("2026-10-30", "/f", 2)     # 同日、只有资金文件 stamp 变的 source token
        entry.token = before
        entry.persistent_token = self._identity([1, 2, 3, 4])
        state = manager._state(KEY)
        real_compute = manager.compute

        def compute_then_soft_write(base, snapshot, now=None):
            candidate = real_compute(base, snapshot, now)
            # 覆盖计算期间(锁外)发生自选 / 元信息软写入:保留旧值换新条目
            kept = pages.keep_after_soft_write(KEY[1], before, after, identity=self._identity([9, 9, 9, 9]),
                                               before_identity=self._identity([1, 2, 3, 4]))
            assert kept == 1
            return candidate

        monkeypatch.setattr(manager, "compute", compute_then_soft_write)
        recorded_before = list(world["recorded"])
        assert manager.overlay(state, _snapshot(2, 1.5)) is False
        assert world["recorded"] == recorded_before                             # 落选候选不记证据
        new_entry = pages._entries[KEY]
        assert new_entry is not entry and new_entry.value is base_value and new_entry.token == after
        assert state.base is None and manager.stats()["bases_dropped"] == 1
        assert manager.stats()["skipped_base_replaced"] == 1                 # 软写入已放弃基底,锁内复核拦下

    def test_owner_retired_during_overlay_discards_without_evidence(self, world, monkeypatch):
        manager, pages = world["manager"], world["pages"]
        monkeypatch.setenv("FC_DASHBOARD_STATE", "1")
        monkeypatch.setattr(ds, "MANAGER", manager)
        _publish_base(world)
        other = ("dashboard", ("other", "/tmp/other"), ("nonadmin",))
        pages._entries[other] = _Entry(token=("other",))
        compute = manager.compute

        def compute_then_retire(base, snapshot):
            candidate = compute(base, snapshot)
            pages.retire_owner_dashboards(FakeStore(username=KEY[1][0], root=KEY[1][1]))
            return candidate

        monkeypatch.setattr(manager, "compute", compute_then_retire)
        recorded = list(world["recorded"])
        state = manager._state(KEY)
        assert manager.overlay(state, _snapshot(2, 1.5)) is False
        assert KEY not in pages._entries and other in pages._entries
        assert state.base is None and world["recorded"] == recorded

    def test_hard_invalidation_during_base_compute_discards_without_evidence(self, world, monkeypatch):
        pages, manager, store = world["pages"], world["manager"], world["store"]
        monkeypatch.setenv("FC_DASHBOARD_STATE", "1")
        monkeypatch.setattr(ds, "MANAGER", manager)
        value = _seed(store, world["engine"])
        entry = _Entry(token=("t",))
        with pages._lock:
            pages._entries[KEY] = entry
            pages._running[KEY] = entry

        def compose_then_hard_invalidate(base):
            # 构建收尾、记证据之前:资金文件变化 → read() 硬失效换了新条目
            pages.read(KEY, lambda: ("t-changed",), lambda: None)
            return None

        monkeypatch.setattr(manager, "_compose", compose_then_hard_invalidate)
        pages._build(KEY, entry, pages._generation, lambda: ("t",), lambda: value)
        assert world["recorded"] == []                                           # 预检不过:整份不记
        assert pages._entries[KEY] is not entry and entry.value is None
        assert manager._state(KEY).base is None and manager.stats()["base_discarded_precheck"] == 1

    def test_read_takes_account_lock_before_page_lock(self, world, monkeypatch):
        """锁序:账户发布锁 → PageRefresh._lock(read 在换条目前取账户锁;状态机关闭时为空上下文)。
        不 monkeypatch 内建锁对象的属性(只读,且会让 monkeypatch 的还原链中断);用可还原的替身包住两把锁。"""
        pages, manager = world["pages"], world["manager"]
        monkeypatch.setenv("FC_DASHBOARD_STATE", "1")
        monkeypatch.setattr(ds, "MANAGER", manager)
        order = []

        class SpyLock:
            def __init__(self, inner, tag):
                self.inner, self.tag = inner, tag

            def __enter__(self):
                order.append(self.tag)
                return self.inner.__enter__()

            def __exit__(self, *exc):
                return self.inner.__exit__(*exc)

        monkeypatch.setattr(pages, "_lock", SpyLock(pages._lock, "page"))
        real_key_lock = manager.key_lock
        monkeypatch.setattr(manager, "key_lock", lambda key: SpyLock(real_key_lock(key), "account"))
        pages.read(KEY, lambda: ("t",), lambda: None)
        assert order[:2] == ["account", "page"]
        order.clear()
        monkeypatch.delenv("FC_DASHBOARD_STATE")
        pages.read(KEY, lambda: ("t",), lambda: None)
        assert order[:1] == ["page"]                                            # 关闭时不取账户锁


class TestSmallMonotonicClock:
    """v1.13.1 回归:刚开机的机器单调钟很小,冷启动恢复条目的 completed = clock − age 为负;无覆盖时展示年龄必须按
    completed 算(30 min),不能被 0.0 哨兵顶成「刚算出来」。CI 新 runner 实测 236 s 对 1 800 000 ms。"""

    def test_restored_entry_age_is_not_clamped_by_overlay_sentinel(self, monkeypatch):
        clock = {"now": 236.0}                                   # 开机 236 s
        pages = PageRefresh(clock=lambda: clock["now"])
        pages.start()
        pages._dispatch_locked = lambda: None
        try:
            key = ("dashboard", ("alice", "/x"), ())
            value = BuiltPage({"valuation": {"funds": ["assets"]}, "portfolio": {"positions": []}}, None)
            with pages._lock:
                pages._entries[key] = _Entry(token=("t",), value=value, completed=clock["now"] - 1800.0,
                                             completed_wall=time.time() - 1800.0)
            result = pages.read(key, lambda: ("t",), lambda: None, max_age=float("inf"))
            assert result["refresh"]["state"] == "refreshing"
            assert result["refresh"]["age_ms"] >= 1_800_000
            # 覆盖发布后展示年龄才按覆盖时刻算
            entry = pages._entries[key]
            overlay = BuiltPage({"valuation": {"funds": ["new"]}, "portfolio": {"positions": []}},
                                {"seq": 2, "source": "stream", "published_wall": 1.0})
            assert pages.publish_overlay(key, value, overlay)
            result = pages.read(key, lambda: ("t",), lambda: None, max_age=float("inf"))
            assert result["refresh"]["state"] == "fresh" and result["refresh"]["age_ms"] == 0.0
            assert entry.overlay_rendered_at == 236.0 and entry.completed == -1564.0
        finally:
            pages.stop()


class TestEvictionProtection:
    """Review R3 P1:容量淘汰可由任何 key(含非首页请求)发起;正在「记证据 → 换值」的条目被钉住,淘汰跳过它。"""

    @staticmethod
    def _fill(pages, n, clock):
        for i in range(n):
            key = ("returns", ("other%d" % i, "/x"), ())
            with pages._lock:
                pages._entries[key] = _Entry(token=("t",), value=BuiltPage({}, None), completed=clock["now"])

    def test_evict_helper_skips_pinned_and_stops_when_all_pinned(self, world):
        pages, clock = world["pages"], world["clock"]
        pages._capacity = 2
        a, b, c, d = (("returns", (name, "/x"), ()) for name in "abcd")

        def put(key):
            with pages._lock:
                pages._entries[key] = _Entry(token=("t",), value=BuiltPage({}, None), completed=clock["now"])

        for key in (a, b, c):
            put(key)
        pages.pin(a)
        with pages._lock:
            pages._evict_overflow_locked()
        assert list(pages._entries) == [a, c]                                   # 最旧的 a 被钉住 → 淘汰 b
        pages.pin(c)
        put(b)
        with pages._lock:
            pages._evict_overflow_locked()
        assert list(pages._entries) == [a, c]                                   # a / c 钉住 → 淘汰唯一未钉的 b
        put(d)
        pages.pin(d)
        with pages._lock:
            pages._evict_overflow_locked()
        assert list(pages._entries) == [a, c, d]                                # 全部钉住 → 暂不淘汰(容量只是上限)
        pages.unpin(a)
        with pages._lock:
            pages._evict_overflow_locked()
        assert list(pages._entries) == [c, d]
        pages.pin(c)
        pages.unpin(c)
        assert c in pages._pinned                                               # 计数嵌套:钉两次解一次仍钉住
        pages.unpin(c)
        assert c not in pages._pinned

    def test_overflow_from_another_request_during_evidence_does_not_evict_publishing_entry(self, world, monkeypatch):
        pages, manager, clock = world["pages"], world["manager"], world["clock"]
        entry, base_value, _ = _publish_base(world)
        state = manager._state(KEY)
        # 首页条目是最旧的,再放满到容量上限
        self._fill(pages, pages._capacity - 1, clock)
        assert len(pages._entries) == pages._capacity and next(iter(pages._entries)) == KEY

        def record_then_overflow(rows, inc, *, scope, identities=None):
            # 证据记录期间,另一个(非首页)请求读入一个新 key → 超容量 → 淘汰最旧的未钉住条目
            pages.read(("returns", ("newcomer", "/x"), ()), lambda: ("t",), lambda: None)
            return {"persisted": True, "reason": None}

        monkeypatch.setattr(api_service, "record_valuation_evidence", record_then_overflow)
        assert manager.overlay(state, _snapshot(2, 1.5)) is True
        assert pages._entries[KEY] is entry                                     # 被钉住的首页条目没被淘汰
        assert entry.value.payload["valuation"]["funds"][0]["est_rate"] == 1.35
        assert len(pages._entries) == pages._capacity                           # 新 key 进来了,淘汰的是别的条目
        assert ("returns", ("other0", "/x"), ()) not in pages._entries
        assert KEY not in pages._pinned                                         # 提交完成即解除钉住
        # 解除后再溢出一次,首页条目(最旧)照常可被淘汰 —— 容量只是上限
        pages.read(("returns", ("newcomer2", "/x"), ()), lambda: ("t",), lambda: None)
        assert KEY not in pages._entries

    def test_publish_base_pins_during_commit(self, world, monkeypatch):
        pages, manager, store = world["pages"], world["manager"], world["store"]
        value = _seed(store, world["engine"])
        entry = _Entry(token=("t",))
        with pages._lock:
            pages._entries[KEY] = entry
        seen = {}

        def record(rows, inc, *, scope, identities=None):
            seen["pinned_during_evidence"] = KEY in pages._pinned
            return {"persisted": True, "reason": None}

        monkeypatch.setattr(api_service, "record_valuation_evidence", record)
        verdict = manager.publish_base(KEY, value, lambda: True, lambda display: True)
        assert verdict == "published" and seen == {"pinned_during_evidence": True} and KEY not in pages._pinned


class TestLifecycle:
    def test_disabled_by_default(self, monkeypatch):
        monkeypatch.delenv("FC_DASHBOARD_STATE", raising=False)
        manager = ds.DashboardStateManager(engine=_engine())
        monkeypatch.setattr(qs, "_SUBSCRIBERS", [])
        assert ds.enabled() is False and manager.start() is False
        assert qs._SUBSCRIBERS == [] and manager.is_running() is False

    def test_enabled_worker_overlays_on_quote_event_end_to_end(self, world, monkeypatch):
        manager = world["manager"]
        monkeypatch.setenv("FC_DASHBOARD_STATE", "1")
        monkeypatch.setattr(qs, "_SUBSCRIBERS", [])
        assert manager.start() is True and manager.on_quote_published in qs._SUBSCRIBERS
        entry, base_value, _ = _publish_base(world)
        manager.on_quote_published(_snapshot(2, 1.5))
        deadline = time.monotonic() + 5
        while manager.stats().get("overlays_published", 0) < 1 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert manager.stats()["overlays_published"] == 1
        assert entry.value.payload["valuation"]["funds"][0]["est_rate"] == 1.35
        manager.stop(timeout=2.0)
        assert manager.on_quote_published not in qs._SUBSCRIBERS and manager.is_running() is False


def test_stale_build_import_is_used():
    assert StaleBuild is page_refresh.StaleBuild


# ── 资金事件(阶段 B1)────────────────────────────────────────────────────────
# 写路由(B2 接线)在资金锁内登记 → 释放锁后 submit → wait;这里直接驱动状态机(多数用例不起线程,直接调处理函数)。

AFTER = ("t", "after-1")              # 写后 source token(与 _publish_base 的条目 token ("t",) 同一「北京日」分量)
AFTER2 = ("t", "after-2")


def _armed(world, monkeypatch):
    """开关打开、状态机视为运行中(不起线程)、全局 MANAGER 指向本实例(页面层取账户锁用);store 归属与 KEY 一致。"""
    manager = world["manager"]
    monkeypatch.setenv("FC_DASHBOARD_STATE", "1")
    monkeypatch.setattr(ds, "MANAGER", manager)
    monkeypatch.setattr(manager, "is_running", lambda: True)
    world["store"].root = "/tmp/demo_user"
    return manager


def _rows(shares="60", *extra):
    return [{**_item("000001", shares=shares)}, *extra]


def _positions(entry):
    return {p["code"]: p for p in entry.value.payload["portfolio"]["positions"]}


class TestFundsEventRegistration:
    def test_register_marks_entry_then_processing_publishes_derived_base(self, world, monkeypatch):
        manager, pages = _armed(world, monkeypatch), world["pages"]
        entry, base_value, _ = _publish_base(world)
        state = manager._state(KEY)
        base = state.base
        assert "intraday_pnl_snapshot" in base.inputs["cache"]["000001"]        # 周期在 is_today_real 时写过快照
        frozen_cache = copy.deepcopy(base.inputs["cache"])
        rows = _rows("60")
        ticket = manager.register_funds_write(world["store"], rows, ["000001"], AFTER, "4:5:6")
        assert isinstance(ticket, ds.FundsTicket)
        marked = pages._entries[KEY]
        assert marked is not entry and marked.token == AFTER and marked.value is None and marked.base_value is base_value
        assert state.base is base                                               # 登记不放弃基底
        rows[0]["shares"] = "999"                                               # 登记时已深拷贝:路由之后改原行不影响事件
        assert manager.stats()["funds_events"] == 1 and manager.stats()["funds_pending"] == 1
        assert pages.read(KEY, lambda: AFTER, lambda: None).status_code == 202   # 发布前读取:照旧 202
        assert manager.drain_funds_events() == 0                                # 未 submit:处理屏障挡住
        ticket.submit()                                                          # 写路由释放资金锁、锁外清理后
        assert manager.drain_funds_events() == 1
        assert ticket.wait(0) == "published"
        assert manager._pending_funds == {}
        shown = pages._entries[KEY]
        assert shown is marked and shown.value is not None and shown.base_value is shown.value
        pos = _positions(shown)["000001"]
        assert pos["shares"] == Decimal("60") and pos["total_cost"] == Decimal("60.0000")   # 红线:份额 / 成本 = 写后资金
        assert shown.value.payload["funds_revision"] == "4:5:6"
        assert state.gen == 2 and state.base.gen == 2 and state.base.value is shown.value
        assert state.base.funds_revision == "4:5:6" and state.displayed.base_gen == 2
        assert state.base.vector.facts_version[:2] == (2, "4:5:6")
        assert state.base.vector.clock_bucket == base.vector.clock_bucket and state.base.created_at == base.created_at
        assert "intraday_pnl_snapshot" not in state.base.inputs["cache"]["000001"]   # 副本内同义清快照(#11)
        assert base.inputs["cache"] == frozen_cache                              # 旧基底输入原样
        assert world["recorded"][-1] == [0.45]                                  # 记了资金事件候选的证据(基底行情)
        stats = manager.stats()
        assert stats["funds_published"] == 1 and stats["funds_pending"] == 0 and stats["last_funds_event_ms"] > 0
        assert stats["funds_quotes_base"] == 1
        result = pages.read(KEY, lambda: AFTER, lambda: None)
        assert result["portfolio"]["positions"][0]["shares"] == Decimal("60") and result["refresh"]["state"] == "fresh"
        assert KEY in pages._waiting                                            # 周期年龄已过新鲜期:照常排队完整周期
        # 之后的行情覆盖接在派生基底上
        assert manager.overlay(state, _snapshot(2, 1.5)) is True
        assert _positions(pages._entries[KEY])["000001"]["shares"] == Decimal("60")
        assert pages._entries[KEY].value.payload["valuation"]["funds"][0]["est_rate"] == 1.35

    def test_register_returns_none_without_usable_base(self, world, monkeypatch):
        manager, pages, clock = _armed(world, monkeypatch), world["pages"], world["clock"]
        assert manager.register_funds_write(world["store"], _rows(), ["000001"], AFTER, "r") is None   # 无任何首页条目
        manager._state(KEY)
        assert manager.register_funds_write(world["store"], _rows(), ["000001"], AFTER, "r") is None   # 有状态无基底
        assert manager.stats()["funds_skipped_no_base"] == 1
        entry, base_value, _ = _publish_base(world)
        clock["now"] += ds.BASE_MAX_AGE_SECONDS + 1
        assert manager.register_funds_write(world["store"], _rows(), ["000001"], AFTER, "r") is None
        assert manager.stats()["funds_skipped_base_stale"] == 1 and pages._entries[KEY] is entry
        clock["now"] -= ds.BASE_MAX_AGE_SECONDS + 1
        entry.base_value = BuiltPage({}, None)                                  # 条目已不在基底上
        assert manager.register_funds_write(world["store"], _rows(), ["000001"], AFTER, "r") is None
        assert manager.stats()["funds_skipped_not_marked"] == 1 and pages._entries[KEY] is entry
        entry.base_value = base_value
        assert manager.register_funds_write(world["store"], _rows(), ["000001"], AFTER, "r",
                                            before_token=("t", "other")) is None   # 夹了未登记写入
        assert manager.register_funds_write(world["store"], "not rows", ["000001"], AFTER, "r") is None
        assert manager.stats()["funds_events"] == 0 and pages._entries[KEY] is entry
        monkeypatch.setattr(manager, "is_running", lambda: False)
        assert manager.register_funds_write(world["store"], _rows(), ["000001"], AFTER, "r") is None
        monkeypatch.setattr(manager, "is_running", lambda: True)
        monkeypatch.delenv("FC_DASHBOARD_STATE")
        assert manager.register_funds_write(world["store"], _rows(), ["000001"], AFTER, "r") is None
        assert pages._entries[KEY] is entry

    def test_single_code_string_is_one_code(self, world, monkeypatch):
        manager = _armed(world, monkeypatch)
        _publish_base(world)
        manager.register_funds_write(world["store"], _rows("60"), "000001", AFTER, "r").submit()
        assert manager._pending_funds[KEY].codes == ("000001",)
        manager.drain_funds_events()
        assert "intraday_pnl_snapshot" not in manager._state(KEY).base.inputs["cache"]["000001"]

    def test_register_never_raises_into_the_write(self, world, monkeypatch):
        manager, pages = _armed(world, monkeypatch), world["pages"]
        _publish_base(world)
        monkeypatch.setattr(pages, "mark_funds_write", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
        assert manager.register_funds_write(world["store"], _rows(), ["000001"], AFTER, "r") is None
        assert manager.stats()["funds_errors"] == 1

    def test_newer_registration_supersedes_pending_event_and_chains_ticket(self, world, monkeypatch):
        manager, pages = _armed(world, monkeypatch), world["pages"]
        _publish_base(world)
        first = manager.register_funds_write(world["store"], _rows("60"), ["000001"], AFTER, "r1")
        first.submit()
        second = manager.register_funds_write(world["store"], _rows("30"), ["000001"], AFTER2, "r2")
        second.submit()
        assert pages._entries[KEY].token == AFTER2
        stats = manager.stats()
        assert stats["funds_events"] == 2 and stats["funds_superseded"] == 1 and stats["funds_pending"] == 1
        assert manager.drain_funds_events() == 1                                # 只算最新那份
        assert first.wait(0) == second.wait(0) == "published"
        assert _positions(pages._entries[KEY])["000001"]["shares"] == Decimal("30")
        assert pages._entries[KEY].value.payload["funds_revision"] == "r2"

    def test_registration_during_processing_chains_in_flight_ticket(self, world, monkeypatch):
        manager, pages = _armed(world, monkeypatch), world["pages"]
        _publish_base(world)
        first = manager.register_funds_write(world["store"], _rows("60"), ["000001"], AFTER, "r1")
        first.submit()
        real_compute = manager.compute
        tickets = {}

        def compute_then_second_write(base, snapshot, now=None):
            candidate = real_compute(base, snapshot, now)
            if "second" not in tickets:                                         # 第一份算完、提交前又来一笔写入
                tickets["second"] = manager.register_funds_write(world["store"], _rows("30"), ["000001"], AFTER2, "r2")
                tickets["second"].submit()
            return candidate

        monkeypatch.setattr(manager, "compute", compute_then_second_write)
        recorded_before = list(world["recorded"])
        assert manager.drain_funds_events() == 2
        assert world["recorded"] == recorded_before + [[0.45]]                  # 落选的第一份不记证据
        assert first.wait(0) == tickets["second"].wait(0) == "published"
        assert _positions(pages._entries[KEY])["000001"]["shares"] == Decimal("30")
        assert manager.stats()["funds_superseded"] == 1 and manager.stats()["funds_published"] == 1

    def test_wait_times_out_without_worker_then_answers_after_processing(self, world, monkeypatch):
        manager = _armed(world, monkeypatch)
        _publish_base(world)
        ticket = manager.register_funds_write(world["store"], _rows(), ["000001"], AFTER, "r")
        ticket.submit()                                                          # 没有工作线程在取
        started = time.monotonic()
        assert ticket.wait(0.05) == "timeout"
        assert time.monotonic() - started < 1.0
        manager.drain_funds_events()
        assert ticket.wait(0) == "published"

    def test_stop_answers_pending_tickets(self, world, monkeypatch):
        manager, pages = _armed(world, monkeypatch), world["pages"]
        _publish_base(world)
        ticket = manager.register_funds_write(world["store"], _rows(), ["000001"], AFTER, "r")
        manager.stop(timeout=0.1)
        assert ticket.wait(0) == "skipped:stopped" and manager.stats()["funds_pending"] == 0
        assert pages._entries[KEY].value is None                                # 条目保持等待态 → 202 → 完整周期

    def test_stats_fields_present_by_default(self):
        stats = ds.DashboardStateManager(engine=_engine()).stats()
        for name in ("funds_events", "funds_published", "funds_superseded", "funds_errors", "funds_pending"):
            assert stats[name] == 0
        assert stats["last_funds_event_ms"] == 0.0


class TestFundsEventProcessing:
    def _register(self, world, monkeypatch, rows=None):
        manager = _armed(world, monkeypatch)
        entry, base_value, _ = _publish_base(world)
        ticket = manager.register_funds_write(world["store"], rows or _rows(), ["000001"], AFTER, "r")
        assert ticket is not None
        ticket.submit()
        return manager, ticket, base_value

    def _assert_fallback(self, world, manager, ticket, reason):
        """跳过 = 什么都不发布:条目保持等待态,读取 202(→ 完整周期重建,今天的硬失效路径)。"""
        pages = world["pages"]
        assert ticket.wait(0) == f"skipped:{reason}"
        assert pages._entries[KEY].value is None
        assert pages.read(KEY, lambda: AFTER, lambda: None).status_code == 202
        assert manager.stats()[f"funds_skipped_{reason}"] == 1 and manager.stats().get("funds_published") == 0

    def test_base_replaced_by_new_cycle_after_registration(self, world, monkeypatch):
        manager, ticket, _ = self._register(world, monkeypatch)
        entry, new_base_value, verdict = _publish_base(world, chg=0.7, seq=2)   # 新周期换了基底(也换了条目)
        assert verdict == "published"
        assert manager.drain_funds_events() == 1
        assert ticket.wait(0) == "skipped:stale_base" and manager.stats()["funds_skipped_stale_base"] == 1
        assert world["pages"]._entries[KEY].value is new_base_value             # 新周期结果照常可见,不被资金事件盖掉

    def test_entry_replaced_by_unregistered_write_drops_base(self, world, monkeypatch):
        manager, ticket, _ = self._register(world, monkeypatch)
        assert world["pages"].read(KEY, lambda: ("t", "unregistered"), lambda: None).status_code == 202
        manager.drain_funds_events()
        assert ticket.wait(0) == "skipped:entry_replaced" and manager._state(KEY).base is None
        assert manager.stats()["funds_skipped_entry_replaced"] == 1

    def test_missing_aux_skips_without_publishing(self, world, monkeypatch):
        manager, ticket, _ = self._register(world, monkeypatch)
        monkeypatch.setattr(fund_ops, "_iter_missing_buy_ljjz", lambda *a, **k: iter([("000001", "2026-10-30", None)]))
        recorded_before = list(world["recorded"])
        manager.drain_funds_events()
        self._assert_fallback(world, manager, ticket, "aux_missing")
        assert world["recorded"] == recorded_before and manager._state(KEY).gen == 1

    def test_new_code_in_rows_is_not_handled(self, world, monkeypatch):
        manager, ticket, _ = self._register(world, monkeypatch, rows=_rows("100", {**_item("000009")}))
        manager.drain_funds_events()
        self._assert_fallback(world, manager, ticket, "codes_added")

    def test_base_aged_past_limit_before_processing(self, world, monkeypatch):
        manager, ticket, _ = self._register(world, monkeypatch)
        world["clock"]["now"] += ds.BASE_MAX_AGE_SECONDS + 1
        manager.drain_funds_events()
        self._assert_fallback(world, manager, ticket, "base_stale")

    def test_evidence_rejection_publishes_nothing(self, world, monkeypatch):
        manager, ticket, _ = self._register(world, monkeypatch)
        monkeypatch.setattr(api_service, "record_valuation_evidence",
                            lambda rows, inc, *, scope, identities=None: {"persisted": False, "reason": "evidence_gate_rejected"})
        manager.drain_funds_events()
        self._assert_fallback(world, manager, ticket, "evidence_rejected")
        assert manager._state(KEY).gen == 1 and manager._state(KEY).base is not None

    def test_exception_is_counted_and_answered(self, world, monkeypatch):
        manager, ticket, _ = self._register(world, monkeypatch)
        monkeypatch.setattr(manager, "compute", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("boom")))
        assert manager.process_funds_event(manager._pending_funds.pop(KEY)) == "skipped:error"
        assert ticket.wait(0) == "skipped:error" and manager.stats()["funds_errors"] == 1
        assert world["pages"]._entries[KEY].value is None

    def test_stream_snapshot_used_when_it_covers_the_account(self, world, monkeypatch):
        manager, ticket, _ = self._register(world, monkeypatch)
        monkeypatch.setattr(qs, "STREAM", TestPublishBaseProtocol._Stream())     # 热流当前快照 seq 3
        manager.drain_funds_events()
        assert ticket.wait(0) == "published"
        value = world["pages"]._entries[KEY].value
        assert value.payload["valuation"]["snapshot"]["seq"] == 3 and value.payload["valuation"]["funds"][0]["est_rate"] == 1.8
        assert manager._state(KEY).displayed.quotes_seq == 3 and manager.stats()["funds_quotes_stream"] == 1
        assert manager._state(KEY).base.quotes_seq == 1                          # 派生基底自带行情仍是基底那份

    def test_stream_snapshot_not_covering_falls_back_to_base_quotes(self, world, monkeypatch):
        manager, ticket, _ = self._register(world, monkeypatch)

        class Partial:
            def current(self):
                return _snapshot(3, 2.0, covered_qt=["sh000300"])

        monkeypatch.setattr(qs, "STREAM", Partial())
        manager.drain_funds_events()
        assert ticket.wait(0) == "published"
        value = world["pages"]._entries[KEY].value
        assert value.payload["valuation"]["snapshot"]["seq"] == 1 and manager.stats()["funds_quotes_base"] == 1

    def test_overlay_waits_while_funds_event_pending_and_keeps_base(self, world, monkeypatch):
        manager, ticket, _ = self._register(world, monkeypatch)
        state = manager._state(KEY)
        base = state.base
        recorded_before = list(world["recorded"])
        assert manager.overlay(state, _snapshot(2, 1.5)) is False                # 旧基底 = 写前资金:不算不记
        assert world["recorded"] == recorded_before and state.base is base
        assert manager.stats()["skipped_funds_pending"] == 1
        manager.drain_funds_events()
        assert ticket.wait(0) == "published"

    def test_log_line_has_no_account_name(self, world, monkeypatch, caplog):
        manager, ticket, _ = self._register(world, monkeypatch)
        with caplog.at_level("INFO", logger=ds.__name__):
            manager.drain_funds_events()
        lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("dashboard.funds_event")]
        assert len(lines) == 1 and lines[0].startswith("dashboard.funds_event codes=1 outcome=published ms=")
        assert "demo_user" not in lines[0]

    def test_funds_event_writes_nothing_but_evidence(self, world, monkeypatch):
        manager, ticket, _ = self._register(world, monkeypatch)
        data_dir = config.DATA_DIR
        before = {p: p.stat().st_mtime_ns for p in data_dir.rglob("*") if p.is_file()}
        assert manager.drain_funds_events() == 1 and ticket.wait(0) == "published"
        after = {p: p.stat().st_mtime_ns for p in data_dir.rglob("*") if p.is_file()}
        changed = {p for p in set(before) | set(after) if before.get(p) != after.get(p)}
        assert all(p.name == "display_evidence.json" for p in changed), changed

    def test_processing_takes_neither_funds_lock_nor_cache_lock(self, world, monkeypatch):
        """不变量 #7:写路由持资金锁(甚至别处持 CACHE_LOCK)期间,状态机照常处理完资金事件,不互等。"""
        import threading

        manager, ticket, _ = self._register(world, monkeypatch)
        done = threading.Event()
        with world["store"].lock, config.CACHE_LOCK:
            worker = threading.Thread(target=lambda: (manager.drain_funds_events(), done.set()), daemon=True)
            worker.start()
            assert done.wait(10), "资金事件处理在等资金锁 / CACHE_LOCK"
        worker.join(2)
        assert ticket.wait(0) == "published"


class TestFundsEventWorker:
    def test_submit_wakes_worker_funds_before_overlay(self, world, monkeypatch):
        manager = world["manager"]
        monkeypatch.setenv("FC_DASHBOARD_STATE", "1")
        monkeypatch.setattr(ds, "MANAGER", manager)
        monkeypatch.setattr(qs, "_SUBSCRIBERS", [])
        world["store"].root = "/tmp/demo_user"
        entry, base_value, _ = _publish_base(world)
        order = []
        real_process, real_overlay = manager.process_funds_event, manager.overlay
        monkeypatch.setattr(manager, "process_funds_event", lambda event: order.append("funds") or real_process(event))
        monkeypatch.setattr(manager, "overlay", lambda state, snap: order.append("overlay") or real_overlay(state, snap))
        assert manager.start() is True
        with manager._lock:
            manager._latest_snapshot = _snapshot(2, 1.5)                         # 已有一拍新行情待覆盖(不入队)
        ticket = manager.register_funds_write(world["store"], _rows("60"), ["000001"], AFTER, "r")
        ticket.submit()
        assert ticket.wait(5) == "published"
        deadline = time.monotonic() + 5
        while manager.stats().get("overlays_published", 0) < 1 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert order[:2] == ["funds", "overlay"]                                 # 同一次唤醒:资金事件先于行情覆盖
        shown = world["pages"]._entries[KEY].value
        assert shown.payload["valuation"]["funds"][0]["est_rate"] == 1.35          # 覆盖接在派生基底上
        assert _positions(world["pages"]._entries[KEY])["000001"]["shares"] == Decimal("60")
        manager.stop(timeout=2.0)

    def test_worker_survives_processing_exception(self, world, monkeypatch):
        manager = world["manager"]
        monkeypatch.setenv("FC_DASHBOARD_STATE", "1")
        monkeypatch.setattr(ds, "MANAGER", manager)
        monkeypatch.setattr(qs, "_SUBSCRIBERS", [])
        world["store"].root = "/tmp/demo_user"
        _publish_base(world)
        real_compute = manager.compute
        calls = []

        def flaky(base, snapshot, now=None):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("boom")
            return real_compute(base, snapshot, now)

        monkeypatch.setattr(manager, "compute", flaky)
        assert manager.start() is True
        first = manager.register_funds_write(world["store"], _rows("60"), ["000001"], AFTER, "r1")
        first.submit()
        assert first.wait(5) == "skipped:error" and manager.stats()["funds_errors"] == 1
        assert manager.is_running()                                              # 不吞线程
        second = manager.register_funds_write(world["store"], _rows("30"), ["000001"], AFTER2, "r2")
        second.submit()
        assert second.wait(5) == "published"
        assert _positions(world["pages"]._entries[KEY])["000001"]["shares"] == Decimal("30")
        manager.stop(timeout=2.0)


class TestPendingInvalidations:
    """Review first_full P1:账户待清快照代码只在完整周期基底提交 / 放弃基底时清空,资金事件发布不清。"""

    def test_cleared_only_by_full_cycle_base_or_drop(self, world, monkeypatch):
        manager = _armed(world, monkeypatch)
        _publish_base(world)
        state = manager._state(KEY)
        assert state.pending_invalidations == set()
        ticket = manager.register_funds_write(world["store"], _rows("60"), ["000001"], AFTER, "r")
        ticket.submit()
        assert state.pending_invalidations == {"000001"}
        assert manager.drain_funds_events() == 1 and ticket.wait(0) == "published"
        assert state.pending_invalidations == {"000001"}                          # 资金事件发布后不清
        value = _seed(world["store"], world["engine"], chg=0.7, seq=2)
        assert manager.publish_base(KEY, value, lambda: False, lambda display: True) == "discarded"
        assert state.pending_invalidations == {"000001"}                          # 未换基底(预检不过)不清
        _publish_base(world, chg=0.7, seq=2)                                     # 完整周期换基底
        assert state.pending_invalidations == set()
        ticket = manager.register_funds_write(world["store"], _rows("30"), ["000001"], AFTER2, "r2")
        assert ticket is not None and state.pending_invalidations == {"000001"}
        manager.drop_base(KEY)                                                   # 放弃基底
        assert state.pending_invalidations == set()

    def test_superseded_event_codes_merge_into_newer(self, world, monkeypatch):
        manager = _armed(world, monkeypatch)
        _publish_base(world)
        manager.register_funds_write(world["store"], _rows("60"), ["000001"], AFTER, "r1")
        manager.register_funds_write(world["store"], _rows("60"), ["000009"], AFTER2, "r2")
        assert manager._pending_funds[KEY].codes == ("000001", "000009")
        assert manager._state(KEY).pending_invalidations == {"000001", "000009"}


class TestFundsEventSubmitBarrier:
    """Review first_full / 第 2 轮 P2:登记后到写路由 submit(已释放资金锁、锁外清理已做完)之前,任何唤醒都不处理该事件;
    未 submit 的事件超过 FUNDS_EVENT_UNSUBMITTED_TIMEOUT_SECONDS 只答复 skipped:unsubmitted、不计算不发布;
    取代时以新事件自己的 submit 为准。"""

    @staticmethod
    def _start(world, monkeypatch):
        manager = world["manager"]
        monkeypatch.setenv("FC_DASHBOARD_STATE", "1")
        monkeypatch.setattr(ds, "MANAGER", manager)
        monkeypatch.setattr(qs, "_SUBSCRIBERS", [])
        world["store"].root = "/tmp/demo_user"
        _publish_base(world)
        assert manager.start() is True
        return manager

    @staticmethod
    def _until(predicate, seconds=5.0):
        deadline = time.monotonic() + seconds
        while not predicate() and time.monotonic() < deadline:
            time.sleep(0.02)
        return predicate()

    def test_quote_wake_does_not_process_unsubmitted_event(self, world, monkeypatch):
        manager, pages = self._start(world, monkeypatch), world["pages"]
        with world["store"].lock:                                                # 写线程仍持资金锁
            ticket = manager.register_funds_write(world["store"], _rows("60"), ["000001"], AFTER, "r")
            manager.on_quote_published(_snapshot(2, 1.5))                       # 一拍行情唤醒工作线程
            assert self._until(lambda: manager.stats().get("skipped_funds_pending", 0) >= 1)   # 覆盖轮已走过本账户
            assert manager.stats()["funds_pending"] == 1 and manager.stats()["funds_published"] == 0
            assert ticket.wait(0) == "timeout" and pages._entries[KEY].value is None   # 回执未解决、条目仍等待态
        ticket.submit()                                                          # 锁外清理完成后
        assert ticket.wait(5) == "published"
        assert _positions(pages._entries[KEY])["000001"]["shares"] == Decimal("60")
        manager.stop(timeout=2.0)

    def test_unsubmitted_event_answered_after_timeout_by_idle_worker(self, world, monkeypatch):
        """Review 第 2 轮 P2:未提交事件过了回执超时只答 skipped:unsubmitted —— 不计算、不发布、条目仍等待态。"""
        manager, clock, pages = self._start(world, monkeypatch), world["clock"], world["pages"]
        ticket = manager.register_funds_write(world["store"], _rows("60"), ["000001"], AFTER, "r")
        recorded_before = list(world["recorded"])
        time.sleep(1.2)                                                          # 至少一次空闲扫描:未超时不答复
        assert ticket.wait(0) == "timeout" and manager.stats()["funds_pending"] == 1
        clock["now"] += ds.FUNDS_EVENT_UNSUBMITTED_TIMEOUT_SECONDS               # 写线程没走到 submit
        assert ticket.wait(5) == "skipped:unsubmitted"
        stats = manager.stats()
        assert stats["funds_skipped_unsubmitted"] == 1 and stats["funds_published"] == 0 and stats["funds_pending"] == 0
        assert pages._entries[KEY].value is None and world["recorded"] == recorded_before
        assert pages.read(KEY, lambda: AFTER, lambda: None).status_code == 202   # → 完整周期重建
        manager.stop(timeout=2.0)

    def test_unsubmitted_timeout_on_direct_drain(self, world, monkeypatch):
        manager, clock, pages = _armed(world, monkeypatch), world["clock"], world["pages"]
        _publish_base(world)
        ticket = manager.register_funds_write(world["store"], _rows("60"), ["000001"], AFTER, "r")
        clock["now"] += ds.FUNDS_EVENT_UNSUBMITTED_TIMEOUT_SECONDS - 1
        assert manager.drain_funds_events() == 0 and manager.stats()["funds_pending"] == 1
        clock["now"] += 1
        assert manager.drain_funds_events() == 0                                 # 只答复,不处理
        assert ticket.wait(0) == "skipped:unsubmitted" and manager.stats()["funds_skipped_unsubmitted"] == 1
        assert manager.stats()["funds_pending"] == 0 and pages._entries[KEY].value is None
        assert manager._state(KEY).gen == 1 and manager._state(KEY).pending_invalidations == {"000001"}
        ticket.submit()                                                          # 迟到的 submit 无事可做
        assert manager.drain_funds_events() == 0 and manager.stats().get("funds_published") == 0

    def test_timeout_while_writer_holds_funds_lock_never_publishes(self, world, monkeypatch):
        """Reviewer 复现:真实工作线程 + 写线程仍持资金锁 + 时钟推过 30 s → 不发布(只答 skipped:unsubmitted)。"""
        manager, clock, pages = self._start(world, monkeypatch), world["clock"], world["pages"]
        with world["store"].lock:
            ticket = manager.register_funds_write(world["store"], _rows("60"), ["000001"], AFTER, "r")
            clock["now"] += ds.FUNDS_EVENT_UNSUBMITTED_TIMEOUT_SECONDS + 1
            manager.on_quote_published(_snapshot(2, 1.5))
            assert ticket.wait(5) == "skipped:unsubmitted"
            assert pages._entries[KEY].value is None and manager.stats()["funds_published"] == 0
        assert manager.stats()["funds_skipped_unsubmitted"] == 1
        manager.stop(timeout=2.0)

    def test_superseding_event_waits_for_its_own_submit(self, world, monkeypatch):
        manager = _armed(world, monkeypatch)
        _publish_base(world)
        first = manager.register_funds_write(world["store"], _rows("60"), ["000001"], AFTER, "r1")
        first.submit()
        second = manager.register_funds_write(world["store"], _rows("30"), ["000001"], AFTER2, "r2")
        assert manager.drain_funds_events() == 0                                 # 新事件未 submit:不因旧 submit 处理
        assert first.wait(0) == "timeout"
        second.submit()
        assert manager.drain_funds_events() == 1
        assert first.wait(0) == second.wait(0) == "published"
        assert _positions(world["pages"]._entries[KEY])["000001"]["shares"] == Decimal("30")

    def test_unsubmitted_earlier_event_answered_by_submitted_newer(self, world, monkeypatch):
        manager = _armed(world, monkeypatch)
        _publish_base(world)
        first = manager.register_funds_write(world["store"], _rows("60"), ["000001"], AFTER, "r1")
        second = manager.register_funds_write(world["store"], _rows("30"), ["000001"], AFTER2, "r2")
        second.submit()
        assert manager.drain_funds_events() == 1
        assert first.wait(0) == second.wait(0) == "published"
        first.submit()                                                           # 迟到的旧 submit 无副作用
        assert manager.drain_funds_events() == 0


class TestChainCodesBaseBoundary:
    """Review 第 2 轮 P1:取代链(排队 / 计算中)只在同一基底上合并待清代码;跨基底只链回执。"""

    @staticmethod
    def _event(base, codes, token):
        return ds.FundsEvent(key=KEY, base=base, rows=[], codes=codes, after_token=token, after_revision="r",
                             registered_at=time.perf_counter(), outcomes=[ds._FundsOutcome()])

    def test_chain_to_newer_merges_codes_only_on_same_base(self, world):
        manager = world["manager"]
        old_base, new_base = object(), object()
        for newer_base, expected in ((new_base, ("000002",)), (old_base, ("000001", "000002"))):
            older = self._event(old_base, ("000001",), AFTER)
            newer = self._event(newer_base, ("000002",), AFTER2)
            with manager._lock:
                manager._pending_funds[KEY] = newer
            assert manager._chain_to_newer(older) is True
            assert newer.codes == expected and newer.outcomes[:1] == older.outcomes   # 回执总是链上
            with manager._lock:
                manager._pending_funds.clear()

    def test_enqueue_merges_codes_only_on_same_base(self, world):
        manager = world["manager"]
        old_base, new_base = object(), object()
        manager._enqueue_funds(self._event(old_base, ("000001",), AFTER))
        crossed = self._event(new_base, ("000002",), AFTER2)
        manager._enqueue_funds(crossed)
        assert crossed.codes == ("000002",) and len(crossed.outcomes) == 2
        same = self._event(new_base, ("000003",), AFTER2)
        manager._enqueue_funds(same)
        assert same.codes == ("000002", "000003") and len(same.outcomes) == 3


@pytest.mark.parametrize("delete", [False, True])
def test_auto_disclosure_funds_event_publishes_without_full_rebuild(world, monkeypatch, tmp_path, delete):
    """自动日期适配沿用资金事件快通道，删除代码后只保留剩余分类身份。"""
    from core import disclosure_timing
    monkeypatch.setenv("FC_DISCLOSURE_TIMING", "auto")
    monkeypatch.setattr(disclosure_timing.config, "DATA_DIR", tmp_path)
    manager = _armed(world, monkeypatch)
    _publish_base(world)
    before = manager._state(KEY).base.disclosure_profiles
    rows = [] if delete else _rows("60")
    ticket = manager.register_funds_write(world["store"], rows, ["000001"], AFTER, "auto-r1")
    ticket.submit()
    assert manager.drain_funds_events() == 1
    assert ticket.wait(0) == "published"
    base = manager._state(KEY).base
    assert base.disclosure_profiles is not None
    assert base.disclosure_profiles["identity"] == (() if delete else before["identity"])
    assert len(world["pages"]._entries[KEY].value.payload["portfolio"]["positions"]) == (0 if delete else 1)


def test_auto_disclosure_missing_attached_snapshot_is_read_only_recovered(world, monkeypatch, tmp_path):
    """监控浅拷贝没有附带分类时，建基底只读补齐后仍能产生热流候选。"""
    from core import disclosure_timing
    monkeypatch.setenv("FC_DISCLOSURE_TIMING", "auto")
    monkeypatch.setattr(disclosure_timing.config, "DATA_DIR", tmp_path)
    value = _seed(world["store"], world["engine"])
    monitor = value.seed["monitor_data"]
    monitor.pop("_disclosure_profiles", None)
    manager = world["manager"]
    base = manager._make_base(KEY, manager._state(KEY), value.seed, value, monitor)
    candidate = manager.compute(base, _snapshot(2, 1.5), now=NOW)
    assert base.disclosure_profiles is not None
    assert "booking_preview" in candidate.payload["portfolio"]["summary"]
    assert not (tmp_path / "disclosure_timing").exists()


def test_auto_disclosure_stale_snapshot_skips_before_estimating(world, monkeypatch, tmp_path):
    """分类已换版先跳过计算，末尾守卫仍负责计算期间的并发变化。"""
    from core import disclosure_timing
    monkeypatch.setenv("FC_DISCLOSURE_TIMING", "auto")
    monkeypatch.setattr(disclosure_timing.config, "DATA_DIR", tmp_path)
    manager = world["manager"]
    _publish_base(world)
    base = manager._state(KEY).base
    monkeypatch.setattr(disclosure_timing, "file_identities", lambda _codes: (("000001", "changed"),))
    monkeypatch.setattr(world["engine"], "estimate_rows", lambda *_: pytest.fail("陈旧分类不能先跑估值"))
    with pytest.raises(ds.OverlaySkipped, match="disclosure_changed"):
        manager.compute(base, _snapshot(2, 1.5), now=NOW)


def test_auto_disclosure_snapshot_race_keeps_full_page_without_error_stack(world, monkeypatch, tmp_path, caplog):
    """正常分类换版只放弃本拍基底，完整页面仍发布，不冒充业务故障。"""
    from core import disclosure_timing
    monkeypatch.setenv("FC_DISCLOSURE_TIMING", "auto")
    monkeypatch.setattr(disclosure_timing.config, "DATA_DIR", tmp_path)
    manager = world["manager"]
    value = _seed(world["store"], world["engine"])
    value.seed["monitor_data"].pop("_disclosure_profiles", None)
    def changed(*_args):
        raise disclosure_timing.ProfileSnapshotChanged("changed")
    monkeypatch.setattr(disclosure_timing, "capture_profiles", changed)
    published = []
    assert manager.publish_base(KEY, value, lambda: True, lambda result: published.append(result) or True) == "published"
    assert published == [value]
    assert manager.stats()["base_skipped_disclosure_changed"] == 1
    assert manager.stats().get("publish_base_errors", 0) == 0
    assert not any(record.exc_info for record in caplog.records)
