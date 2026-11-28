"""进程隔离业务接入(web/services/build_jobs.py)与各接缝。

主进程侧用替身 CLIENT(不起进程)核对请求载荷、结果身份校验与镜像槽绑定；builder 侧处理器在本进程直接调用，
以 `parent_generations` 模拟主进程代次。真实子进程见 test_build_process_real.py。
"""
import threading
import time
import uuid
from decimal import Decimal
from types import SimpleNamespace

import pytest

from core import money_fact_memo
from core.engine import quote_stream
from core.engine.monitor import observe_funds_writes
from core.user_store import UserStore
from core.valuation import display_evidence
from web import cache_only, cache_state
from web.observability import (
    bind_observation, merge_remote, record_stage, start_observation, unbind_observation,
)
from web.services import api_service, build_jobs, build_process as bp, monitor_service as ms
from tests.store_helpers import FakeStore


def _funds(n=3):
    return [{"code": f"00000{i}", "name": f"F{i}", "shares": Decimal("100"), "cost": Decimal("1"),
             "total_cost": Decimal("100")} for i in range(1, n + 1)]


@pytest.fixture(autouse=True)
def _clean_monitor_slots():
    cache_state.MONITOR_RESULT_CACHE.clear()
    yield
    cache_state.MONITOR_RESULT_CACHE.clear()


class _StubClient:
    started = True

    def __init__(self):
        self.calls = []
        self.respond = None

    def request(self, kind, payload, *, deadline, context=None):
        self.calls.append({"kind": kind, "payload": dict(payload), "deadline": deadline, "context": context})
        return self.respond(kind, payload, len(self.calls))


@pytest.fixture
def parent(monkeypatch):
    """主进程视角：开关打开、门槛 1 只、本进程禁止自跑 monitor。"""
    client = _StubClient()
    monkeypatch.setattr(bp, "CLIENT", client)
    monkeypatch.setenv(bp.MIN_FUNDS_ENV, "1")
    monkeypatch.delenv(bp.ROLE_ENV, raising=False)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("大账户 monitor 不得在主进程执行")

    monkeypatch.setattr(ms.monitor_engine, "run_monitor", forbidden)
    monkeypatch.setattr(ms, "record_daily_snapshot", forbidden)
    return client


def _monitor_reply(store, *, ts=None, persisted=True, key=None, generation=None):
    fund_list = ms._load_fund_list(store)
    return {
        "value": {"results": [{"code": "000001"}], "fund_list": fund_list, "summary": {}, "cached": False},
        "fund_list_key": ms._fund_list_key(fund_list) if key is None else key,
        "ts": time.time() if ts is None else ts,
        "generation": (cache_state.cache_generation("monitor_result", store.username)
                       if generation is None else generation),
        "persisted": persisted,
        "obs": {"stages": [("monitor_run", 12.0, 1)], "metrics": [("monitor_cache_conflicts", 2)]},
        "wall_ms": 15.0,
    }


def _slot(scope):
    with cache_state.MONITOR_CACHE_LOCK:
        return dict(cache_state.MONITOR_RESULT_CACHE.get(scope) or {})


# ── handles ────────────────────────────────────────────────────────────────

def test_handles_threshold_role_and_started(parent, monkeypatch):
    store = FakeStore(funds=_funds(3))
    monkeypatch.setenv(bp.MIN_FUNDS_ENV, "3")
    assert build_jobs.handles(store)
    monkeypatch.setenv(bp.MIN_FUNDS_ENV, "4")
    assert not build_jobs.handles(store)
    monkeypatch.setenv(bp.MIN_FUNDS_ENV, "1")
    assert not build_jobs.handles(object())                     # 无用户名
    monkeypatch.setenv(bp.ROLE_ENV, "builder")
    assert not build_jobs.handles(store)                        # builder 内一律本地执行
    monkeypatch.delenv(bp.ROLE_ENV)
    parent.started = False
    assert not build_jobs.handles(store)


def test_handles_keeps_last_known_size_when_funds_unreadable(parent, monkeypatch):
    from web import dashboard_identity

    monkeypatch.setattr(build_jobs, "_KNOWN_LARGE", {})
    large = FakeStore(funds=_funds(), username="large")
    assert build_jobs.handles(large)
    real = dashboard_identity.fund_code_sets

    def broken(store):
        raise dashboard_identity.IdentityDrift("资金代码读取期间发生变化")

    monkeypatch.setattr(dashboard_identity, "fund_code_sets", broken)
    assert build_jobs.handles(large)                             # 一时读不出：沿用上次判定，不回落主进程
    assert not build_jobs.handles(FakeStore(funds=_funds(), username="never-seen"))
    monkeypatch.setattr(dashboard_identity, "fund_code_sets", real)


# ── monitor:主进程侧 ─────────────────────────────────────────────────────────

def test_monitor_runs_in_builder_and_mirrors_bound_identity(parent):
    store = FakeStore(funds=_funds())
    ts = time.time() - 1.5
    parent.respond = lambda kind, payload, n: _monitor_reply(store, ts=ts)
    first = ms.get_monitor_result(store)
    assert first["results"] == [{"code": "000001"}] and first["cached"] is False
    call = parent.calls[0]
    assert call["kind"] == "monitor" and call["deadline"] == build_jobs.MONITOR_DEADLINE_SECONDS
    assert call["payload"]["username"] == store.username
    assert call["payload"]["require_persisted"] is False and call["payload"]["max_age"] is None
    assert set(call["payload"]["generations"]) == {
        cache_state.scoped_key(store.username, kind) for kind in build_jobs.GENERATION_KINDS}
    slot = _slot(store.username)
    assert slot["ts"] == ts                                      # builder 的原始时刻，不是主进程收到时刻
    assert slot["fund_list_snapshot"] == ms._fund_list_key(ms._load_fund_list(store))
    assert slot["generation"] == cache_state.cache_generation("monitor_result", store.username)
    second = ms.get_monitor_result(store)
    assert second["cached"] is True and len(parent.calls) == 1


def test_monitor_payload_carries_request_context(parent):
    store = FakeStore(funds=_funds())
    parent.respond = lambda kind, payload, n: _monitor_reply(store)
    with ms.require_persisted_monitor(), ms.accept_monitor_age(30):
        ms.get_monitor_result(store)
    assert parent.calls[0]["payload"]["require_persisted"] is True
    assert parent.calls[0]["payload"]["max_age"] == 30.0


@pytest.mark.parametrize("reply_kwargs", [{"persisted": False}, {"ts": None}], ids=["unpersisted", "no_ts"])
def test_monitor_mirror_needs_persisted_result_with_timestamp(parent, reply_kwargs):
    store = FakeStore(funds=_funds())

    def respond(kind, payload, n):
        reply = _monitor_reply(store, **{k: v for k, v in reply_kwargs.items() if k != "ts"})
        if "ts" in reply_kwargs:
            reply["ts"] = reply_kwargs["ts"]
        return reply

    parent.respond = respond
    ms.get_monitor_result(store)
    assert _slot(store.username).get("data") is None
    ms.get_monitor_result(store)
    assert len(parent.calls) == 2


def test_monitor_generation_moved_during_request_is_returned_but_not_mirrored(parent):
    store = FakeStore(funds=_funds())
    started_generation = cache_state.cache_generation("monitor_result", store.username)

    def respond(kind, payload, n):
        reply = _monitor_reply(store, generation=started_generation)
        if n == 1:
            cache_state.invalidate_read_cache("positions", scope=store.username)     # 请求途中主进程写入
        return reply

    parent.respond = respond
    data = ms.get_monitor_result(store)
    assert data["results"] == [{"code": "000001"}]
    assert _slot(store.username).get("data") is None
    parent.respond = lambda kind, payload, n: _monitor_reply(store)
    ms.get_monitor_result(store)
    assert len(parent.calls) == 2
    key = cache_state.scoped_key(store.username, "monitor_result")
    assert parent.calls[1]["payload"]["generations"][key] != parent.calls[0]["payload"]["generations"][key]


def test_monitor_identity_mismatch_retries_once(parent):
    store = FakeStore(funds=_funds())
    stale_key = ((("999999", "1", "1", None),))

    def respond(kind, payload, n):
        return _monitor_reply(store, key=stale_key) if n == 1 else _monitor_reply(store)

    parent.respond = respond
    assert ms.get_monitor_result(store)["results"] == [{"code": "000001"}]
    assert len(parent.calls) == 2 and _slot(store.username)["data"] is not None


def test_monitor_identity_mismatch_twice_raises_without_mirror(parent):
    store = FakeStore(funds=_funds())

    def respond(kind, payload, n):
        # builder 读到的资金已被外部改过：两次回传的指纹都与调用方发起时不同
        store.funds = _funds(4)
        return _monitor_reply(store)

    parent.respond = respond
    with pytest.raises(build_jobs.MonitorIdentityMismatch):
        ms.get_monitor_result(store)
    assert len(parent.calls) == 2 and _slot(store.username).get("data") is None


def test_monitor_remote_failure_propagates(parent):
    store = FakeStore(funds=_funds())

    def respond(kind, payload, n):
        raise RuntimeError("监控结果未完成持久化")

    parent.respond = respond
    with pytest.raises(RuntimeError, match="未完成持久化"):
        ms.get_monitor_result(store)
    assert _slot(store.username).get("data") is None


def test_monitor_cache_only_miss_never_requests(parent):
    store = FakeStore(funds=_funds())
    with cache_only.cache_only_reads(), pytest.raises(cache_only.CacheOnlyMiss):
        ms.get_monitor_result(store)
    assert parent.calls == []


def test_monitor_requests_single_flight_per_user(parent):
    store = FakeStore(funds=_funds())
    release = threading.Event()

    def respond(kind, payload, n):
        release.wait(5)
        return _monitor_reply(store)

    parent.respond = respond
    results = []
    first = threading.Thread(target=lambda: results.append(ms.get_monitor_result(store)))
    first.start()
    assert _wait(lambda: len(parent.calls) == 1)
    second = threading.Thread(target=lambda: results.append(ms.get_monitor_result(store)))
    second.start()
    time.sleep(0.2)                                              # 第二位排在用户刷新锁上
    release.set()
    first.join(5)
    second.join(5)
    assert len(parent.calls) == 1
    assert sorted(r["cached"] for r in results) == [False, True]


def test_monitor_caller_with_changed_funds_is_not_coalesced(parent):
    store = FakeStore(funds=_funds())
    release = threading.Event()

    def respond(kind, payload, n):
        if n == 1:
            release.wait(5)
        return _monitor_reply(store)                             # builder 按此刻盘上的资金计算

    parent.respond = respond
    out = {}
    old = threading.Thread(target=_capture, args=(out, "old", lambda: ms.get_monitor_result(store)))
    old.start()
    assert _wait(lambda: len(parent.calls) == 1)
    old_key = ms._fund_list_key(ms._load_fund_list(store))
    store.funds = _funds(4)                                       # 外部改资金后到达的新调用方
    new = threading.Thread(target=_capture, args=(out, "new", lambda: ms.get_monitor_result(store)))
    new.start()
    time.sleep(0.2)                                              # 新调用方排在用户刷新锁上
    release.set()
    old.join(5)
    new.join(5)
    # 旧调用方：builder 按新资金算出的结果两次都与它发起时的指纹不符 → 失败，不拿新资金的结果冒充
    assert isinstance(out["old"], build_jobs.MonitorIdentityMismatch)
    # 新调用方：不并入旧请求、不命中镜像，按自己的资金另发一次
    assert len(parent.calls) == 3
    assert len(out["new"]["fund_list"]) == 4 and out["new"]["cached"] is False
    assert _slot(store.username)["fund_list_snapshot"] != old_key


def test_monitor_payload_carries_caller_generation(parent):
    store = FakeStore(funds=_funds())
    scope = store.username
    key = ms._fund_list_key(ms._load_fund_list(store))
    caller_generation = cache_state.cache_generation("monitor_result", scope)
    cache_state.invalidate_read_cache("positions", scope=scope)    # 调用方等锁期间发生的失效
    parent.respond = lambda kind, payload, n: _monitor_reply(
        store, generation=payload["generations"][cache_state.scoped_key(scope, "monitor_result")])
    data = build_jobs.monitor_result(store, fund_list_key=key, generation=caller_generation)
    assert data["results"] == [{"code": "000001"}] and len(parent.calls) == 1   # 不白跑第二次、不失败
    sent = parent.calls[0]["payload"]["generations"]
    assert sent[cache_state.scoped_key(scope, "monitor_result")] == caller_generation
    assert sent[cache_state.scoped_key(scope, "positions")] == cache_state.cache_generation("positions", scope)
    assert _slot(scope).get("data") is None                      # 旧代次结果不进镜像槽


def test_monitor_merges_builder_observations(parent):
    store = FakeStore(funds=_funds())
    parent.respond = lambda kind, payload, n: _monitor_reply(store)
    obs = start_observation("GET")
    token = bind_observation(obs)
    try:
        ms.get_monitor_result(store)
    finally:
        unbind_observation(token)
    stages = {name: count for name, _ms, count in obs.stages_snapshot()}
    metrics = dict(obs.metrics_snapshot())
    assert stages["monitor_run"] == 1
    assert metrics["monitor_cache_conflicts"] == 2 and metrics["build_process_ipc_ms"] >= 0


# ── monitor:builder 侧代次绑定 ─────────────────────────────────────────────────

@pytest.fixture
def builder_side(monkeypatch):
    """builder 视角：本进程角色为 builder,run_monitor 计数并可卡住；账户为临时数据根下的真实 UserStore。"""
    monkeypatch.setenv(bp.ROLE_ENV, "builder")
    store = UserStore(f"bj{uuid.uuid4().hex[:10]}")
    store.ensure_dirs()
    store.save_funds(_funds())
    state = {"runs": 0, "gate": None}

    def run(fund_list, store=None):
        state["runs"] += 1
        gate = state["gate"]
        if gate is not None and state["runs"] == 1:
            gate.wait(5)
        return [{"code": "000001", "run": state["runs"]}], {}, [], {}

    monkeypatch.setattr(ms.monitor_engine, "run_monitor", run)
    monkeypatch.setattr(ms, "record_daily_snapshot", lambda data, store=None: None)
    state["store"] = store
    return state


def test_builder_monitor_reports_input_identity_after_settlement(builder_side, monkeypatch):
    store = builder_side["store"]

    def settle(fund_list, store=None):
        fund_list[0]["shares"] = Decimal("150")                  # 本轮合法结算：就地并入新份额
        return [{"code": "000001"}], {}, [], {}

    monkeypatch.setattr(ms.monitor_engine, "run_monitor", settle)
    before = ms._fund_list_key(ms._load_fund_list(store))
    result = build_jobs._serve_monitor(_builder_payload(store.username, 1))
    assert result["fund_list_key"] == before
    assert result["fund_list_key"] != ms._fund_list_key(result["value"]["fund_list"])
    assert result["ts"] == _slot(store.username)["ts"] and result["generation"] == (9, 9, 1)


def _builder_payload(scope, last):
    generations = build_jobs._generations(scope)
    generations[cache_state.scoped_key(scope, "monitor_result")] = (9, 9, last)
    return {"username": scope, "generations": generations, "require_persisted": False, "max_age": None}


def test_builder_monitor_binds_slot_to_request_generation(builder_side):
    scope = builder_side["store"].username
    first = build_jobs._serve_monitor(_builder_payload(scope, 1))
    assert builder_side["runs"] == 1
    assert first["generation"] == (9, 9, 1) and first["persisted"] is True
    assert first["fund_list_key"] == ms._fund_list_key(ms._load_fund_list(builder_side["store"]))
    assert first["ts"] == _slot(scope)["ts"]
    again = build_jobs._serve_monitor(_builder_payload(scope, 1))
    assert builder_side["runs"] == 1 and again["ts"] == first["ts"] and again["generation"] == (9, 9, 1)
    newer = build_jobs._serve_monitor(_builder_payload(scope, 2))
    assert builder_side["runs"] == 2 and newer["generation"] == (9, 9, 2)


def test_builder_monitor_old_generation_backfill_misses_newer_request(builder_side):
    scope = builder_side["store"].username
    builder_side["gate"] = threading.Event()
    out = {}
    old = threading.Thread(target=lambda: out.setdefault("old", build_jobs._serve_monitor(_builder_payload(scope, 1))))
    old.start()
    assert _wait(lambda: builder_side["runs"] == 1)
    new = threading.Thread(target=lambda: out.setdefault("new", build_jobs._serve_monitor(_builder_payload(scope, 2))))
    new.start()
    time.sleep(0.2)                                              # 新请求排在 builder 的用户刷新锁上
    builder_side["gate"].set()
    old.join(5)
    new.join(5)
    assert out["old"]["generation"] == (9, 9, 1)
    assert out["new"]["generation"] == (9, 9, 2) and out["new"]["value"]["results"][0]["run"] == 2
    hit = build_jobs._serve_monitor(_builder_payload(scope, 2))
    assert builder_side["runs"] == 2 and hit["ts"] == out["new"]["ts"]


def test_builder_monitor_reports_unpersisted(builder_side, monkeypatch):
    monkeypatch.setattr(ms.monitor_engine, "run_monitor",
                        lambda fund_list, store=None: ([], {}, [], {"cache_persisted": False}))
    payload = _builder_payload(builder_side["store"].username, 1)
    result = build_jobs._serve_monitor(payload)
    assert result["persisted"] is False and result["ts"] is None
    with pytest.raises(RuntimeError, match="未完成持久化"):
        build_jobs._serve_monitor({**payload, "require_persisted": True})


# ── 首页 ─────────────────────────────────────────────────────────────────────

def test_page_build_payload_deadline_and_context(parent):
    store = FakeStore(funds=_funds())
    parent.respond = lambda kind, payload, n: {"value": "PAGE", "obs": {"stages": [], "metrics": []}, "wall_ms": 1.0}
    assert build_jobs.page_build(store, viewer_role="admin") == "PAGE"
    plain = parent.calls[-1]
    assert plain["kind"] == "page" and plain["deadline"] == build_jobs.PAGE_DEADLINE_SECONDS
    assert isinstance(plain["context"]["own_write"], build_jobs._OwnWriteGate)
    assert {k: plain["payload"][k] for k in ("username", "viewer_role", "require_persisted", "max_age",
                                             "cache_only", "listen")} == {
        "username": store.username, "viewer_role": "admin", "require_persisted": False, "max_age": None,
        "cache_only": False, "listen": False}

    def before():
        return None

    def after():
        return None

    with ms.require_persisted_monitor(), ms.accept_monitor_age(5), observe_funds_writes(after, before_write=before):
        build_jobs.page_build(store, viewer_role="user")
    phase_a = parent.calls[-1]
    assert phase_a["payload"]["require_persisted"] is True and phase_a["payload"]["max_age"] == 5.0
    assert phase_a["payload"]["listen"] is True and phase_a["context"]["own_write"]._listener == (before, after)
    with cache_only.cache_only_reads():
        build_jobs.page_build(store, viewer_role="user")
    phase_b = parent.calls[-1]
    assert phase_b["payload"]["cache_only"] is True
    assert phase_b["deadline"] == build_jobs.STABILIZE_DEADLINE_SECONDS


def test_dashboard_route_hands_large_accounts_to_builder(monkeypatch):
    from fastapi.testclient import TestClient
    from web.auth import current_user_store, verify_session
    from web.main import app
    from web.routes import api_routes
    from web.services import page_refresh

    store = FakeStore(funds=_funds())
    seen = []
    monkeypatch.setattr(type(page_refresh.PAGES), "enabled", property(lambda self: True))
    monkeypatch.setattr(api_routes, "page_response", lambda kind, store, build, **_kw: build().payload)
    monkeypatch.setattr(build_jobs, "handles", lambda s: s is store)
    monkeypatch.setattr(build_jobs, "page_build", lambda s, *, viewer_role: (
        seen.append((s, viewer_role)) or SimpleNamespace(payload={"via": "builder"})))
    app.dependency_overrides[verify_session] = lambda: "tester"
    app.dependency_overrides[current_user_store] = lambda: store
    try:
        response = TestClient(app).get("/api/dashboard")
    finally:
        app.dependency_overrides.pop(verify_session, None)
        app.dependency_overrides.pop(current_user_store, None)
    assert response.status_code == 200 and response.json() == {"via": "builder"}
    assert seen == [(store, "user")]


def test_business_exceptions_survive_the_pipe():
    from web.dashboard_identity import IdentityDrift, MoneyBasisChanged, MoneyBasisUnstable
    from web.services.page_refresh import StaleBuild

    build_jobs._register_exceptions()
    for cls in (StaleBuild, cache_only.CacheOnlyMiss, IdentityDrift, MoneyBasisChanged, MoneyBasisUnstable,
                build_jobs.EvidenceRpcFailed, build_jobs.EvidenceAckLost, build_jobs.MonitorIdentityMismatch):
        rebuilt = bp.rebuild_exception(bp.describe_exception(cls("x")))
        assert type(rebuilt) is cls and str(rebuilt) == "x"


# ── 主进程调用处理器 ───────────────────────────────────────────────────────────

class _Recorder:
    def __init__(self):
        self.calls, self.notes, self.limits, self.contexts = {}, {}, {}, {}

    def register_call(self, name, handler):
        self.calls[name] = handler

    def register_note(self, name, handler):
        self.notes[name] = handler

    def set_limit(self, kind, limit):
        self.limits[kind] = limit

    def pending_context(self, rid):
        return self.contexts.get(rid)


class _FakeStream:
    def __init__(self):
        self.events = []

    def acquire_partial(self, qt_codes, fund_codes):
        self.events.append(("acquire", qt_codes, fund_codes))
        return "SNAP"

    def publish_inline(self, prices, qt_codes, fund_codes):
        self.events.append(("publish", prices, qt_codes, fund_codes))

    def note_fx_needed(self, needed):
        self.events.append(("fx", needed))


def test_install_parent_handlers(monkeypatch):
    recorder = _Recorder()
    stream = _FakeStream()
    monkeypatch.setattr(quote_stream, "STREAM", stream)
    batches = []
    monkeypatch.setattr(display_evidence, "record_display_batch",
                        lambda rows, **kwargs: batches.append((rows, kwargs)) or "written")
    build_jobs.install_parent(recorder)
    assert recorder.limits == {"page": build_jobs.MAX_PAGE_REQUESTS, "monitor": build_jobs.MAX_MONITOR_REQUESTS}

    phases = []
    recorder.contexts[1] = {"own_write": build_jobs._OwnWriteGate(
        (lambda: phases.append("before"), lambda: phases.append("after")))}
    recorder.contexts[2] = {"own_write": build_jobs._OwnWriteGate((None, lambda: phases.append("only-after")))}
    recorder.calls["own_write"](1, 0)
    recorder.calls["own_write"](1, 1)
    recorder.calls["own_write"](2, 0)                            # 该阶段无监听者
    recorder.calls["own_write"](3, 1)                            # 请求已结束 / 未登记
    recorder.contexts[1]["own_write"].close()
    recorder.calls["own_write"](1, 1)                            # 闸已关：迟到的回调不执行
    assert phases == ["before", "after"]

    assert recorder.calls["evidence"](None, [{"code": "A"}], {"scope": "admin"}) == "written"
    assert batches == [([{"code": "A"}], {"scope": "admin"})]
    assert recorder.calls["stream_acquire"](None, ["sh000001"], ["000001"]) == "SNAP"
    recorder.notes["stream_publish"]({"sh000001": 1}, ["sh000001"], ["000001"])
    recorder.notes["stream_fx"](True)
    assert stream.events == [("acquire", ["sh000001"], ["000001"]),
                             ("publish", {"sh000001": 1}, ["sh000001"], ["000001"]), ("fx", True)]
    assert recorder.notes["facts"] is money_fact_memo.apply_forwarded


def test_own_write_callback_after_page_request_ends_is_dropped(parent, monkeypatch):
    """builder 等回执超时、释放资金锁后，主进程迟到执行的回调不得再改写自写盘身份。"""
    recorder = _Recorder()
    build_jobs.install_parent(recorder)
    phases = []
    captured = {}

    def respond(kind, payload, n):
        captured["context"] = parent.calls[-1]["context"]
        recorder.contexts[7] = captured["context"]
        recorder.calls["own_write"](7, 0)                        # 请求进行中：照常执行
        return {"value": "PAGE", "obs": {"stages": [], "metrics": []}, "wall_ms": 1.0}

    parent.respond = respond
    with observe_funds_writes(lambda: phases.append("after"), before_write=lambda: phases.append("before")):
        build_jobs.page_build(FakeStore(funds=_funds()), viewer_role="admin")
    recorder.calls["own_write"](7, 1)                            # 迟到：page_build 已返回
    assert phases == ["before"]


def test_unconfirmed_own_write_turns_page_into_stale(monkeypatch):
    from core.engine import monitor as core_monitor
    from web.services import page_refresh

    def build(store, build_payload):
        core_monitor.note_funds_writing()
        core_monitor.note_funds_written()
        return "PAGE"

    monkeypatch.setattr(page_refresh, "build_dashboard_page", build)
    payload = {"username": "u", "viewer_role": "admin", "require_persisted": True, "max_age": None,
               "cache_only": False, "generations": {}, "listen": True}
    server = _ServerStub()
    assert build_jobs._serve_page(server, 3, payload)["value"] == "PAGE"
    assert [(c[0], c[1], c[2]) for c in server.calls] == [("own_write", 3, (0,)), ("own_write", 3, (1,))]

    for raised in (bp.CallTimeout("慢"), bp.CallSendFailed("断"), ValueError("主进程回调失败")):
        server = _ServerStub()
        server.fail = raised
        with pytest.raises(page_refresh.StaleBuild):
            build_jobs._serve_page(server, 3, payload)
        assert len(server.calls) == 1                            # 写前回调失败后不再回调主进程


def test_failure_reason_carries_remote_site():
    from web.services import page_refresh
    exc = bp.rebuild_exception({"type": "builtins.RuntimeError", "message": "x",
                                "site": "web/services/api_service.py:1"})
    assert page_refresh._failure_reason(exc)["remote_at"] == "web/services/api_service.py:1"
    assert "remote_at" not in page_refresh._failure_reason(RuntimeError("local"))


# ── builder 侧替身 ─────────────────────────────────────────────────────────────

class _ServerStub:
    def __init__(self):
        self.calls, self.notes, self.requests = [], [], {}
        self.fail = None
        self.reply = "OK"

    def call(self, name, rid, *args, deadline):
        self.calls.append((name, rid, args, deadline))
        if self.fail is not None:
            raise self.fail
        return self.reply

    def note(self, name, *args):
        self.notes.append((name, args))

    def register_request(self, kind, handler):
        self.requests[kind] = handler


def test_remote_stream_forwards_and_keeps_usage_local():
    server = _ServerStub()
    server.reply = "SNAP"
    stream = build_jobs._RemoteStream(server)
    assert stream.acquire_partial(("sh000001",), ("000001",)) == "SNAP"
    assert server.calls[-1] == ("stream_acquire", None, (["sh000001"], ["000001"]),
                                build_jobs.STREAM_DEADLINE_SECONDS)
    server.fail = bp.CallTimeout("慢")
    assert stream.acquire_partial(["sh000001"], ["000001"]) is None   # 按热流不可用走 inline

    with quote_stream.capture_usage() as usage:
        stream.note_inline_round({"sh000001": 1.0}, ["sh000001"], ["000001"])
    assert server.notes[-1] == ("stream_publish", ({"sh000001": 1.0}, ["sh000001"], ["000001"]))
    assert usage.meta["source"] == "inline" and usage.meta["degraded"] is False

    server.notes.clear()
    with quote_stream.capture_usage() as usage:
        stream.note_inline_round({}, ["sh000001"], ["000001"])   # 关键腿为空：不垫快照
    assert server.notes == [] and usage.meta["degraded"] is True

    stream.note_fx_needed(1)
    assert server.notes == [("stream_fx", (True,))]


def test_install_builder_routes_evidence_and_facts(monkeypatch):
    monkeypatch.setattr(quote_stream, "STREAM", quote_stream.STREAM)
    monkeypatch.setattr(api_service, "_REMOTE_EVIDENCE", None)
    monkeypatch.setattr(money_fact_memo, "_FORWARD", None)
    server = _ServerStub()
    build_jobs._install_builder(server)
    assert isinstance(quote_stream.STREAM, build_jobs._RemoteStream)
    assert set(server.requests) == {"page", "monitor"}

    remote = api_service._REMOTE_EVIDENCE
    assert remote([{"code": "A"}], scope="admin") == "OK"
    assert server.calls[-1] == ("evidence", None, ([{"code": "A"}], {"scope": "admin"}),
                                build_jobs.EVIDENCE_DEADLINE_SECONDS)
    for raised, expected in ((bp.CallSendFailed("断"), build_jobs.EvidenceRpcFailed),
                             (bp.CallTimeout("慢"), build_jobs.EvidenceAckLost),
                             (ValueError("坏"), ValueError)):
        server.fail = raised
        with pytest.raises(expected):
            remote([], scope="admin")

    money_fact_memo._FORWARD(("entry", "c", "000001", None, None))
    assert server.notes[-1] == ("facts", (("entry", "c", "000001", None, None),))


@pytest.mark.parametrize("raised, expected", [
    (None, {"persisted": True, "reason": None}),
    (build_jobs.EvidenceAckLost("慢"), {"persisted": None, "reason": "evidence_ack_lost"}),
    (build_jobs.EvidenceRpcFailed("断"), {"persisted": False, "reason": "evidence_rpc_failed"}),
    (RuntimeError("主进程写失败"), {"persisted": False, "reason": "evidence_write_failed"}),
    (bp.RemoteError("core.valuation.display_evidence.DisplayEvidenceCorruptError", "坏"),
     {"persisted": False, "reason": "evidence_write_failed"}),
], ids=["ok", "ack_lost", "rpc_failed", "write_failed", "remote_unknown"])
def test_valuation_evidence_status_through_remote_writer(monkeypatch, raised, expected):
    monkeypatch.setattr("web.services.api_service.get_monitor_result",
                        lambda **_: {"results": [], "quote_snapshot": {}})
    monkeypatch.setattr("web.services.api_service._cache_view", lambda: {})

    def local(*_args, **_kwargs):
        raise AssertionError("builder 内不得本地写证据")

    monkeypatch.setattr(display_evidence, "record_display_batch", local)

    def remote(rows, **kwargs):
        if raised is not None:
            raise raised
        return None

    monkeypatch.setattr(api_service, "_REMOTE_EVIDENCE", remote)
    payload = api_service.get_valuation_payload(FakeStore(funds=[]))
    assert payload["display_evidence_status"] == expected


# ── 接缝：事实转发、代次覆盖、观测合并 ─────────────────────────────────────────

@pytest.fixture
def memo(monkeypatch):
    monkeypatch.delenv("FC_MONEY_BASIS_FACT_MEMO", raising=False)
    forwarded = []
    monkeypatch.setattr(money_fact_memo, "_FORWARD", forwarded.append)
    money_fact_memo.clear()
    yield forwarded
    money_fact_memo.clear()


def test_fact_memo_forwards_and_applies(memo, tmp_path, monkeypatch):
    identity = ("/x", 1, 2, 3, 4, 5)
    money_fact_memo.note_entry("/cache", "000001", identity, {"actual": {"date": "2026-10-23", "nav": "1.0"}})
    text = money_fact_memo.entry_text("/cache", "000001", identity)
    path = tmp_path / "user_cache.json"
    money_fact_memo.note_file("user_cache", path, identity, "TEXT", extra="money")
    assert [record[0] for record in memo] == ["entry", "file"]

    money_fact_memo.clear()
    assert money_fact_memo.entry_text("/cache", "000001", identity) is None
    for record in memo:
        money_fact_memo.apply_forwarded(record)
    assert money_fact_memo.entry_text("/cache", "000001", identity) == text
    assert money_fact_memo.file_text("user_cache", path, identity, extra="money") == "TEXT"

    money_fact_memo.clear()
    for bad in (None, (), ("entry", 1), ("file", "a", "b"), ("other", 1, 2, 3, 4)):
        money_fact_memo.apply_forwarded(bad)
    monkeypatch.setenv("FC_MONEY_BASIS_FACT_MEMO", "0")
    money_fact_memo.apply_forwarded(memo[0])
    monkeypatch.delenv("FC_MONEY_BASIS_FACT_MEMO")
    assert money_fact_memo.entry_text("/cache", "000001", identity) is None


def test_fact_memo_forward_failure_is_swallowed(memo, monkeypatch):
    def broken(_record):
        raise OSError("管道已断")

    monkeypatch.setattr(money_fact_memo, "_FORWARD", broken)
    identity = ("/x", 1, 2, 3, 4, 5)
    money_fact_memo.note_entry("/cache", "000001", identity, {"actual": None})
    assert money_fact_memo.entry_text("/cache", "000001", identity) == "null"


def test_parent_generations_override_scoped_keys_only():
    key = cache_state.scoped_key("u", "monitor_result")
    base = cache_state.cache_generation("monitor_result", "u")
    funds = cache_state.cache_generation("funds", "u")
    with cache_state.parent_generations({key: [7, 7, 7]}):
        assert cache_state.cache_generation("monitor_result", "u") == (7, 7, 7)
        assert cache_state.cache_generation("funds", "u") == funds
        assert cache_state.cache_generation("monitor_result", "v") == cache_state.cache_generation(
            "monitor_result", "v")
        with cache_state.parent_generations({}):
            assert cache_state.cache_generation("monitor_result", "u") == base
        assert cache_state.cache_generation("monitor_result", "u") == (7, 7, 7)
    assert cache_state.cache_generation("monitor_result", "u") == base


def test_merge_remote_adds_totals_and_drops_invalid():
    obs = start_observation("GET")
    token = bind_observation(obs)
    try:
        record_stage("monitor_run", 5.0)
        merge_remote({"stages": [("monitor_run", 7.0, 2), ("Bad Name", 1.0, 1), ("qcache_read", -1.0, 1),
                                 ("daily_snapshot", 1.0, 0)],
                      "metrics": [("monitor_cache_conflicts", 3)]})
    finally:
        unbind_observation(token)
    stages = {name: (total, count) for name, total, count in obs.stages_snapshot()}
    assert stages["monitor_run"] == (12.0, 3)
    assert "daily_snapshot" not in stages and obs.dropped == 3
    assert dict(obs.metrics_snapshot())["monitor_cache_conflicts"] == 3
    merge_remote({"stages": [("monitor_run", 1.0, 1)]})          # 没有当前观测：no-op
    merge_remote(None)


def _capture(out, key, fn):
    try:
        out[key] = fn()
    except Exception as exc:  # noqa: BLE001 — 由断言检查异常类型
        out[key] = exc


def _wait(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False
