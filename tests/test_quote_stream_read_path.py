"""v1.9.45 行情热流在**读路径**上的契约:快照身份随 monitor 结果进槽 + `/api/valuation` 出参。

与 `tests/test_quote_stream_monitor.py`(core 侧取数通道)分工:本文件只管
「这份身份怎么被缓存、怎么出到响应里」,不重复验取数等价性。
"""
import threading
import time

import pytest

from core.engine import quote_stream as qs
from web import cache_state
from web.services import api_service as api_svc
from web.services import monitor_service as ms
from tests.store_helpers import FakeStore

# ── v1.10.18 T57:业务链 store 必传。本模块用内存 FakeStore,每个测试刷新一份。
STORE = FakeStore()


@pytest.fixture(autouse=True)
def _fresh_store():
    global STORE
    STORE = FakeStore()


@pytest.fixture(autouse=True)
def _clean():
    cache_state.MONITOR_RESULT_CACHE.clear()
    yield
    cache_state.MONITOR_RESULT_CACHE.clear()


class TestMonitorServiceCarriesSnapshotIdentity:
    def test_snapshot_meta_travels_with_the_cached_result(self, monkeypatch):
        def fake_run(fund_list, store=None):
            qs.note_usage({"seq": 42, "source": "stream", "degraded": False,
                           "published_wall": time.time(),
                           "published_monotonic": time.monotonic() - 1.0})
            return [], {}, [], {}

        monkeypatch.setattr(ms.monitor_engine, "run_monitor", fake_run)
        monkeypatch.setattr(ms, "record_daily_snapshot", lambda d, store=None: None)
        monkeypatch.setattr(STORE, "load_funds", lambda: [{"code": "270042"}])
        fresh = ms.get_monitor_result(store=STORE)
        assert fresh["quote_snapshot"]["seq"] == 42
        first_age = qs.describe(fresh["quote_snapshot"])["age_ms"]
        time.sleep(0.05)
        cached = ms.get_monitor_result(store=STORE)
        assert cached["cached"] is True
        assert cached["quote_snapshot"]["seq"] == 42, "缓存复用时快照身份不得被换成更新的一份"
        assert qs.describe(cached["quote_snapshot"])["age_ms"] > first_age, "age 必须继续增长"


class TestValuationPayloadExposesSnapshot:
    def _monitor(self, meta):
        return {"results": [], "market_times": {}, "cached": False,
                "server_elapsed_ms": 1.0, "quote_snapshot": meta}

    def test_payload_carries_snapshot_block(self, monkeypatch):
        meta = {"seq": 7, "source": "stream", "degraded": False,
                "published_wall": time.time(), "published_monotonic": time.monotonic()}
        monkeypatch.setattr(api_svc, "get_monitor_result", lambda store=None: self._monitor(meta))
        monkeypatch.setattr(api_svc, "_cache_view", lambda: {})
        monkeypatch.setattr(api_svc, "_funds_view", lambda store, consumer: [])
        payload = api_svc.get_valuation_payload(store=STORE)
        snap = payload["snapshot"]
        assert set(snap) == {"as_of", "age_ms", "seq", "source", "stale", "degraded"}
        assert snap["seq"] == 7 and snap["source"] == "stream" and snap["stale"] is False
        # 既有键一个不少(老客户端零影响)
        assert {"funds", "market_times", "cached", "server_elapsed_ms"} <= set(payload)

    def test_missing_meta_yields_null_snapshot(self, monkeypatch):
        monkeypatch.setattr(api_svc, "get_monitor_result", lambda store=None: self._monitor(None))
        monkeypatch.setattr(api_svc, "_cache_view", lambda: {})
        monkeypatch.setattr(api_svc, "_funds_view", lambda store, consumer: [])
        assert api_svc.get_valuation_payload(store=STORE)["snapshot"] is None


class TestDashboardHotHitIssuesNoQuoteNetwork:
    """★ 本批的**主张证据**:`/api/dashboard` 在热命中时,prices / FX / 黄金三路
    一次 **HTTP** 都不发。

    断言下沉到 **session 层**(`FETCHER.session.get` / 黄金与 FX 各自的专用 Session),
    而不是函数层 —— 因为 FX / 黄金走的是「热流提前跨过 60s TTL 边界」而非快照投影,
    请求侧**仍会调用** `fetch_gold_prices()` / `fetch_fx_rates()`,只是必然命中内存缓存。
    真正要证明的是「没有出网」,所以探针必须钉在出网那一层,函数被调用与否不是判据。

    NAV(官净)不在断言范围内:它是冷任务,自带 5min/24h TTL,本批**没有**把它搬进 5s
    热流;这里在函数层 stub 掉只是为了让测试不触网。
    """

    def _prepare_store(self, tmp_path, monkeypatch):
        from core import config
        from core.user_store import UserStore

        monkeypatch.setattr(config, "DATA_DIR", tmp_path)
        monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "quant_engine_cache.json")
        store = UserStore("hotuser")
        store.ensure_dirs()
        store.funds_file.write_text(
            '{"funds": [{"code": "270042", "name": "广发纳指",'
            ' "shares": "100", "cost": "1.0"}]}', encoding="utf-8")
        return store

    def test_no_quote_http_on_hot_hit(self, tmp_path, monkeypatch):
        from core.engine import fx_rates as fx_mod
        from core.engine import gold as gold_mod
        from core.engine import monitor as monitor_mod

        monkeypatch.setenv("FC_MODEL_SHADOW", "0")
        monkeypatch.setenv("FC_SHADOW_ANCHORS", "0")
        store = self._prepare_store(tmp_path, monkeypatch)

        prices = {"sh000300": {"price": 3800.0, "change_pct": 0.5, "date": "20260828",
                               "time": "1030", "volume": 1.0}}
        http_calls = {"n": 0}

        def counting_prices(codes):
            http_calls["n"] += 1
            return dict(prices)

        monkeypatch.setattr(monitor_mod.FETCHER, "get_prices", counting_prices)
        monkeypatch.setattr(monitor_mod.FETCHER, "get_nav_raw", lambda code, page_size=3: [])
        monkeypatch.setattr(monitor_mod.LiveMonitorEngine, "_maybe_refresh_anchors",
                            lambda self, fund_list: None)


        monkeypatch.setitem(gold_mod._GOLD_PRICE_CACHE, "data",
                            {"hf_XAU": {"name": "伦敦金", "price": 2400.0, "change_pct": 0.1}})
        monkeypatch.setitem(gold_mod._GOLD_PRICE_CACHE, "ts", time.time())
        monkeypatch.setitem(fx_mod._FX_CACHE, "data",
                            {"USDCNH": {"price": 7.1, "prev_close": 7.1, "change_pct": 0.0, "ts": time.time()}})
        monkeypatch.setitem(fx_mod._FX_CACHE, "ts", time.time())

        stream = qs.QuoteStream(period_seconds=3600.0)
        stream._tick = lambda: None
        stream.start()
        original = qs.STREAM
        qs.STREAM = stream
        try:
            first = api_svc.get_dashboard_payload(store=store)
            assert http_calls["n"] >= 1, "冷启动这一轮必须真抓(inline 正确路径保留)"
            assert first["valuation"]["snapshot"]["source"] == "inline"
            assert stream.current() is not None, "inline 成功必须垫上第一份快照"

            # 第二轮:清掉 5s 结果缓存强制真跑 run_monitor,同时把三条出网通道全部封死。
            cache_state.MONITOR_RESULT_CACHE.clear()
            # ★ 顺带把「后台黄金预热刚失败且缓存已过期」这个最坏组合摆上:
            #   旧行为里请求路径不读 last_fail_ts,dashboard 会替后台再发 2 次 HTTP。
            monkeypatch.setitem(gold_mod._GOLD_PRICE_CACHE, "ts", time.time() - 300)
            monkeypatch.setitem(gold_mod._GOLD_PRICE_CACHE, "last_fail_ts", time.time())

            def forbidden(*_a, **_k):
                raise AssertionError("热命中时不得同步发行情 / FX / 黄金 HTTP")

            monkeypatch.setattr(monitor_mod.FETCHER.session, "get", forbidden)
            monkeypatch.setattr(gold_mod._GOLD_SESSION, "get", forbidden)
            for session in _fx_sessions(fx_mod):
                monkeypatch.setattr(session, "get", forbidden)
            monkeypatch.setattr(monitor_mod.FETCHER, "get_prices", forbidden)

            second = api_svc.get_dashboard_payload(store=store)
            snap = second["valuation"]["snapshot"]
            assert snap["source"] == "stream"
            assert snap["stale"] is False
            # age 对应**真实发布时刻**,不是响应时刻
            assert 0.0 <= snap["age_ms"] < 5000.0
            assert snap["seq"] == stream.current().seq
        finally:
            qs.STREAM = original
            stream.stop(timeout=2.0)
            cache_state.MONITOR_RESULT_CACHE.clear()


class _Resp:
    """够 `_parse_*` 用的最小响应体(黄金按 gbk 解码,故 `encoding` 必须可写)。"""

    def __init__(self, text="", payload=None):
        self.text = text
        self.encoding = "utf-8"
        self._payload = payload

    def json(self):
        return self._payload


def _gold_probe(monkeypatch, *, hold=0.0, fail=False):
    """把探针钉在**出网那一层**:一次成功的黄金刷新恰好 2 个 HTTP(hf_XAU + sh518880)。"""
    calls = {"n": 0}

    def fake_get(url, **_kw):
        calls["n"] += 1
        if hold:
            time.sleep(hold)
        if fail:
            raise RuntimeError("gold upstream down")
        if "hf_XAU" in url:
            return _Resp(text='v_hf_XAU="2400.00,0.15";')
        return _Resp(text='v_sh518880="1~黄金ETF~518880~5.00~4.90~";')

    from core.engine import gold as gold_mod
    monkeypatch.setattr(gold_mod._GOLD_SESSION, "get", fake_get)
    return calls


def _fx_sessions(fx_mod):
    return (*fx_mod._PRIMARY_SESSIONS.values(), fx_mod._TENCENT_SESSION)


def _fx_probe(monkeypatch, *, hold=0.0, fail=False):
    """一次成功的 FX 刷新恰好 4 个 HTTP(push2 四路;四路都成功则不触发腾讯兜底)。"""
    calls = {"n": 0}

    def fake_get(url, **_kw):
        calls["n"] += 1
        if hold:
            time.sleep(hold)
        if fail:
            raise RuntimeError("fx upstream down")
        pair = url.split("secid=133.")[1].split("&")[0]
        return _Resp(payload={"data": {"f43": 71035, "f57": pair, "f59": 4, "f60": 71019, "f86": int(time.time())}})

    from core.engine import fx_rates as fx_mod
    for session in _fx_sessions(fx_mod):
        monkeypatch.setattr(session, "get", fake_get)
    return calls


def _reset_gold(monkeypatch, *, data=None, age=0.0, last_fail=0.0):
    from core.engine import gold as gold_mod
    now = time.time()
    monkeypatch.setitem(gold_mod._GOLD_PRICE_CACHE, "data", data if data is not None else {})
    monkeypatch.setitem(gold_mod._GOLD_PRICE_CACHE, "ts", now - age)
    monkeypatch.setitem(gold_mod._GOLD_PRICE_CACHE, "last_fail_ts",
                        0.0 if not last_fail else now - last_fail)


def _reset_fx(monkeypatch, *, data=None, age=0.0, last_fail=0.0):
    from core.engine import fx_rates as fx_mod
    now = time.time()
    monkeypatch.setitem(fx_mod._FX_CACHE, "data", data if data is not None else {})
    monkeypatch.setitem(fx_mod._FX_CACHE, "ts", now - age)
    monkeypatch.setitem(fx_mod._FX_CACHE, "last_fail_ts", 0.0 if not last_fail else now - last_fail)


class TestDerivedWarmers:
    """FX / 黄金不是快照投影,而是「热流提前跨过 60s TTL 边界」。这一组守住那个提前量 ——
    没有它,请求侧就会在 TTL 边界上自己去抓,「热命中零网络」的主张就有洞。"""

    def test_gold_warms_ahead_of_ttl_and_respects_fail_cooldown(self, monkeypatch):
        from core.engine import gold as gold_mod

        calls = _gold_probe(monkeypatch)
        # 还新:不刷
        _reset_gold(monkeypatch, data={"hf_XAU": {"price": 1.0}}, age=10)
        assert gold_mod.warm_gold_prices() is False and calls["n"] == 0
        # 年龄过了提前量(50s)但还没到 TTL(60s):正是热流该抢先刷的窗口
        _reset_gold(monkeypatch, data={"hf_XAU": {"price": 1.0}},
                    age=gold_mod._GOLD_WARM_AGE_SEC + 1)
        assert gold_mod.warm_gold_prices() is True and calls["n"] == 2
        assert gold_mod._GOLD_WARM_AGE_SEC + 2 * 5.0 <= gold_mod._GOLD_TTL_SEC, \
            "提前量必须至少覆盖两拍,否则请求侧仍可能撞上 TTL 边界"
        # 失败冷却期内不刷(否则 5s 节拍把两路各 2s 的超时空转成刷新风暴)
        _reset_gold(monkeypatch, data={"hf_XAU": {"price": 1.0}},
                    age=gold_mod._GOLD_WARM_AGE_SEC + 1, last_fail=1)
        assert gold_mod.warm_gold_prices() is False and calls["n"] == 2

    def test_fx_warms_ahead_of_ttl_and_respects_fail_cooldown(self, monkeypatch):
        from core.engine import fx_rates as fx_mod

        calls = _fx_probe(monkeypatch)
        _reset_fx(monkeypatch, data={"USDCNH": {"price": 7.1, "ts": time.time()}}, age=10)
        assert fx_mod.warm_fx_rates() is False and calls["n"] == 0
        _reset_fx(monkeypatch, data={"USDCNH": {"price": 7.1, "ts": time.time()}}, age=fx_mod._FX_WARM_AGE_SEC + 1)
        assert fx_mod.warm_fx_rates() is True and calls["n"] == len(fx_mod._FX_PAIRS)
        assert fx_mod._FX_WARM_AGE_SEC + 2 * 5.0 <= fx_mod._FX_TTL_SEC
        _reset_fx(monkeypatch, data={"USDCNH": {"price": 7.1, "ts": time.time()}},
                  age=fx_mod._FX_WARM_AGE_SEC + 1, last_fail=1)
        assert fx_mod.warm_fx_rates() is False and calls["n"] == len(fx_mod._FX_PAIRS)


class TestDerivedNegativeCacheAndSingleFlight:
    """P1-4:预热与请求路径是**同一族**抓取,必须共享失败负缓存与单飞 ——
    否则「预热失败 → 每条 dashboard 再替它重试一遍」、「预热与请求撞在一起各打一轮」,
    热流省下的请求被自己抵消掉。"""

    def test_failed_gold_warm_leaves_the_request_path_with_zero_http(self, monkeypatch):
        from core.engine import gold as gold_mod

        calls = _gold_probe(monkeypatch, fail=True)
        _reset_gold(monkeypatch, data={"hf_XAU": {"price": 1.0}},
                    age=gold_mod._GOLD_TTL_SEC + 5)
        assert gold_mod.warm_gold_prices() is True          # 真去抓了,但两路都挂
        failed_calls = calls["n"]
        assert failed_calls == 2
        # ☠ 旧行为:请求路径不读 last_fail_ts,于是紧接着的 dashboard 又发 2 次 HTTP
        out = gold_mod.fetch_gold_prices()
        assert calls["n"] == failed_calls, "冷却期内请求路径不得替后台做故障重试"
        assert out == {"hf_XAU": {"price": 1.0}}, "冷却期内必须返回 last-good,而不是空"

    def test_failed_fx_warm_leaves_the_request_path_with_zero_http(self, monkeypatch):
        from core.engine import fx_rates as fx_mod

        calls = _fx_probe(monkeypatch, fail=True)
        _reset_fx(monkeypatch, data={"USDCNH": {"price": 7.1, "ts": time.time()}}, age=fx_mod._FX_TTL_SEC + 5)
        assert fx_mod.warm_fx_rates() is True
        failed_calls = calls["n"]
        assert failed_calls > 0
        out = fx_mod.fetch_fx_rates()
        assert calls["n"] == failed_calls, "冷却期内请求路径不得替后台做故障重试"
        assert out["USDCNH"]["price"] == 7.1, "冷却期内必须返回 last-good"

    def test_gold_warm_and_request_race_issue_a_single_http_round(self, monkeypatch):
        from core.engine import gold as gold_mod

        calls = _gold_probe(monkeypatch, hold=0.08)
        _reset_gold(monkeypatch, data={"hf_XAU": {"price": 1.0}},
                    age=gold_mod._GOLD_TTL_SEC + 5)
        errors = []

        def warm():
            try:
                gold_mod.warm_gold_prices()
            except Exception as e:                          # pragma: no cover — 只为暴露异常
                errors.append(e)

        t = threading.Thread(target=warm)
        t.start()
        time.sleep(0.01)                                    # 让预热先拿到锁
        gold_mod.fetch_gold_prices()
        t.join(timeout=5.0)
        assert not errors
        assert calls["n"] == 2, f"预热与请求撞在一起必须只出网一轮,实际 {calls['n']} 次"

    def test_fx_warm_and_request_race_issue_a_single_http_round(self, monkeypatch):
        from core.engine import fx_rates as fx_mod

        calls = _fx_probe(monkeypatch, hold=0.02)
        _reset_fx(monkeypatch, data={"USDCNH": {"price": 7.1, "ts": time.time()}}, age=fx_mod._FX_TTL_SEC + 5)
        errors = []

        def warm():
            try:
                fx_mod.warm_fx_rates()
            except Exception as e:                          # pragma: no cover
                errors.append(e)

        t = threading.Thread(target=warm)
        t.start()
        time.sleep(0.01)
        fx_mod.fetch_fx_rates()
        t.join(timeout=5.0)
        assert not errors
        assert calls["n"] == len(fx_mod._FX_PAIRS), \
            f"预热与请求撞在一起必须只出网一轮,实际 {calls['n']} 次"


def _blocking_probe(monkeypatch, sessions, responder, *, hold):
    """把上游钉成「已经出网、正卡在响应上」:`entered` 一置位就说明锁已被持有。"""
    state = {"n": 0, "entered": threading.Event()}

    def fake_get(url, **_kw):
        state["n"] += 1
        state["entered"].set()
        time.sleep(hold)
        return responder(url)

    for session in sessions:
        monkeypatch.setattr(session, "get", fake_get)
    return state


class TestDerivedRequestPathNeverQueuesBehindWarm:
    """☠ P1-3:`with _LOCK` 是**阻塞**获取 —— 后台预热持锁出网期间,正常请求会整段排在
    它后面。黄金一轮实测可达约 4s、FX 最坏更长,那正是本批本来要消灭的 dashboard 长尾,
    等于换个地方重新制造出来。

    正常请求(`force_refresh=False`)在 stale 且锁已被占时必须:**立刻**返回 last-good
    (从没成功过则返回空),不等待、不再出网;只有自己非阻塞拿到锁才做同步刷新。
    `force_refresh=True` 的调试语义不在此列(它本来就要真刷)。
    """

    # 严格小于模拟预热持锁时长（黄金 2×0.3s，FX 四路并发各 0.15s）
    MAX_WAIT = 0.12

    def _run_blocked(self, warm_fn, request_fn, state):
        errors = []

        def warm():
            try:
                warm_fn()
            except Exception as e:                          # pragma: no cover
                errors.append(e)

        t = threading.Thread(target=warm)
        t.start()
        try:
            assert state["entered"].wait(5.0), "预热没能拿到锁并出网,前提不成立"
            started = time.perf_counter()
            out = request_fn()
            waited = time.perf_counter() - started
        finally:
            t.join(timeout=10.0)
        assert not errors
        assert waited < self.MAX_WAIT, f"请求路径排队等预热 {waited:.3f}s"
        return out, waited

    def test_gold_request_returns_last_good_without_waiting_or_refetching(self, monkeypatch):
        from core.engine import gold as gold_mod

        state = _blocking_probe(
            monkeypatch, (gold_mod._GOLD_SESSION,),
            lambda url: (_Resp(text='v_hf_XAU="2400.00,0.15";') if "hf_XAU" in url
                         else _Resp(text='v_sh518880="1~黄金ETF~518880~5.00~4.90~";')),
            hold=0.3)
        _reset_gold(monkeypatch, data={"hf_XAU": {"price": 1.0}},
                    age=gold_mod._GOLD_TTL_SEC + 5)
        out, _ = self._run_blocked(gold_mod.warm_gold_prices, gold_mod.fetch_gold_prices, state)
        assert out == {"hf_XAU": {"price": 1.0}}, "必须立刻返回 last-good"
        assert state["n"] == 2, f"只允许存在预热那一轮上游调用,实际 {state['n']} 次"

    def test_gold_request_returns_empty_when_it_never_succeeded(self, monkeypatch):
        from core.engine import gold as gold_mod

        state = _blocking_probe(
            monkeypatch, (gold_mod._GOLD_SESSION,),
            lambda url: _Resp(text='v_hf_XAU="2400.00,0.15";'), hold=0.3)
        _reset_gold(monkeypatch, data={}, age=gold_mod._GOLD_TTL_SEC + 5)
        out, _ = self._run_blocked(gold_mod.warm_gold_prices, gold_mod.fetch_gold_prices, state)
        assert out == {}, "从没成功过时返回空,调用方照旧 fallback"
        assert state["n"] == 2

    def test_fx_request_returns_last_good_without_waiting_or_refetching(self, monkeypatch):
        from core.engine import fx_rates as fx_mod

        def responder(url):
            pair = url.split("secid=133.")[1].split("&")[0]
            return _Resp(payload={"data": {"f43": 71035, "f57": pair, "f59": 4,
                                           "f60": 71019, "f86": int(time.time())}})

        state = _blocking_probe(monkeypatch, _fx_sessions(fx_mod), responder, hold=0.15)
        _reset_fx(monkeypatch, data={"USDCNH": {"price": 7.1, "ts": time.time()}}, age=fx_mod._FX_TTL_SEC + 5)
        out, _ = self._run_blocked(fx_mod.warm_fx_rates, fx_mod.fetch_fx_rates, state)
        assert out["USDCNH"]["price"] == 7.1, "必须立刻返回 last-good"
        assert state["n"] == len(fx_mod._FX_PAIRS), \
            f"只允许存在预热那一轮上游调用,实际 {state['n']} 次"

    def test_fx_request_returns_empty_when_it_never_succeeded(self, monkeypatch):
        from core.engine import fx_rates as fx_mod

        def responder(url):
            pair = url.split("secid=133.")[1].split("&")[0]
            return _Resp(payload={"data": {"f43": 71035, "f57": pair, "f59": 4,
                                           "f60": 71019, "f86": int(time.time())}})

        state = _blocking_probe(monkeypatch, _fx_sessions(fx_mod), responder, hold=0.15)
        _reset_fx(monkeypatch, data={}, age=fx_mod._FX_TTL_SEC + 5)
        out, _ = self._run_blocked(fx_mod.warm_fx_rates, fx_mod.fetch_fx_rates, state)
        assert out == {}
        assert state["n"] == len(fx_mod._FX_PAIRS)

    def test_force_refresh_keeps_its_blocking_debug_semantics(self, monkeypatch):
        """调试入口不受影响:绕过 TTL / 冷却,真去抓一轮(允许等锁)。"""
        from core.engine import fx_rates as fx_mod
        from core.engine import gold as gold_mod

        gold_calls = _gold_probe(monkeypatch)
        _reset_gold(monkeypatch, data={"hf_XAU": {"price": 1.0}}, age=0.0, last_fail=1)
        assert gold_mod.fetch_gold_prices(force_refresh=True)["hf_XAU"]["price"] == 2400.0
        assert gold_calls["n"] == 2, "force_refresh 必须绕过 TTL 与失败冷却真去抓"

        fx_calls = _fx_probe(monkeypatch)
        _reset_fx(monkeypatch, data={"USDCNH": {"price": 7.1, "ts": time.time()}}, age=0.0, last_fail=1)
        assert fx_mod.fetch_fx_rates(force_refresh=True)["USDCNH"]["price"] == 7.1035
        assert fx_calls["n"] == len(fx_mod._FX_PAIRS)
