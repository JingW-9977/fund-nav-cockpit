"""大范围首页构建进程隔离的业务接入(协议见 web/services/build_process.py,方案见
docs/ARCHITECTURE.md)。

主进程侧：
- `handles(store)`:开关打开、本进程不是 builder、账户可寻址基金数 ≥ `FC_BUILD_PROCESS_MIN_FUNDS` 时为真；
- `page_build`:页面 `_build` 里的 builder() 改为请求 builder 执行，自写盘监听者经本次请求的回调闸登记
  (请求结束即关闭，迟到的回调不再执行)，阶段 A / B 由调用时的 cache-only 上下文区分，接受、发布与快照落盘
  仍由主进程原代码完成；builder 侧任一自写盘回调未得到确认，本次构建以 StaleBuild 结束、不发布；
- `monitor_result`:`get_monitor_result` 对大账户的唯一执行出口，请求携带调用方发起时的失效代次；回传的
  计算输入身份(运行前资金指纹与代次，本轮合法结算不改变它)须与调用方一致，已落盘且主进程代次未变才按
  回传的原始时刻写镜像槽；
- 调用处理器：自写盘回调、热流取快照、展示证据写入；通知：热流发布 / FX 需求 / 事实登记。

builder 侧(`serve`,入口 web/builder_entry.py 先按主进程数据根重设路径并标记进程角色):安装热流 / 展示证据 /
事实登记三个替身，注册 page 与 monitor 两类请求。
"""
import logging
import os
import threading
import time
from contextlib import ExitStack

from web.services import build_process

logger = logging.getLogger(__name__)

PAGE_DEADLINE_SECONDS = 120.0
STABILIZE_DEADLINE_SECONDS = 30.0
MONITOR_DEADLINE_SECONDS = 120.0
OWN_WRITE_DEADLINE_SECONDS = 2.0
STREAM_DEADLINE_SECONDS = 2.0
EVIDENCE_DEADLINE_SECONDS = 10.0
MAX_PAGE_REQUESTS = 2
MAX_MONITOR_REQUESTS = 4
GENERATION_KINDS = ("monitor_result", "positions", "funds", "monitor")


class EvidenceRpcFailed(RuntimeError):
    """展示证据批次未送达主进程：账本与观察者都没有这一批。"""


class EvidenceAckLost(RuntimeError):
    """展示证据批次已送达、回执丢失：主进程照常写完并回调观察者，builder 不重发。"""


class MonitorIdentityMismatch(build_process.BuildProcessError):
    """builder 结果绑定的资金指纹或失效代次与调用方发起时不符(重取一次后仍不符)。"""


# 用户名 → 上次读到的规模是否达到门槛。资金文件一时读不出(写入中的身份漂移等)时沿用，大账户不因此
# 回落主进程跑 monitor;从未读到过的账户按小账户留在主进程，由原路径报错。
_KNOWN_LARGE = {}


def handles(store) -> bool:
    if build_process.is_builder() or not build_process.CLIENT.started:
        return False
    username = getattr(store, "username", None)
    if not isinstance(username, str):
        return False
    from web import dashboard_identity
    try:
        codes = dashboard_identity.fund_code_sets(store)[0]
    except Exception:  # noqa: BLE001 — 读不出时沿用上次判定
        return _KNOWN_LARGE.get(username, False)
    large = len(codes) >= build_process.min_funds()
    _KNOWN_LARGE[username] = large
    return large


def _generations(scope, *, monitor_result=None) -> dict:
    """主进程当前失效代次；`monitor_result` 给定时以调用方发起时的代次覆盖该项。"""
    from web.cache_state import cache_generation, scoped_key
    generations = {scoped_key(scope, kind): cache_generation(kind, scope) for kind in GENERATION_KINDS}
    if monitor_result is not None:
        generations[scoped_key(scope, "monitor_result")] = tuple(monitor_result)
    return generations


class _OwnWriteGate:
    """主进程侧一次页面请求的自写盘回调闸。回调与关闭互斥：请求结束(page_build 返回或抛出)前完成的回调
    照常执行，之后到达的一律丢弃 —— builder 等回执超时并释放资金锁后，迟到的回调不能再改写自写盘身份。"""

    def __init__(self, listener):
        self._listener = listener
        self._lock = threading.Lock()
        self._open = listener is not None

    def run(self, phase) -> None:
        with self._lock:
            if self._open and self._listener[phase] is not None:
                self._listener[phase]()

    def close(self) -> None:
        with self._lock:
            self._open = False


def _snapshot(obs) -> dict:
    return {"stages": obs.stages_snapshot(), "metrics": obs.metrics_snapshot()}


def _merge(info, started, remote_wall_ms) -> None:
    """把 builder 记下的阶段与数值元数据并入当前观测，另记往返开销 `build_process_ipc_ms`。"""
    from web.observability import merge_remote, record_metric
    merge_remote(info)
    if remote_wall_ms is not None:
        record_metric("build_process_ipc_ms", max(0.0, (time.perf_counter() - started) * 1000 - remote_wall_ms))


def page_build(store, *, viewer_role):
    """在 builder 内执行一次首页 builder();由当前上下文是否 cache-only 区分阶段 A / B 的期限。"""
    from core.engine import monitor as core_monitor
    from web import cache_only
    from web.services import monitor_service
    scope = store.username
    phase_b = cache_only.enabled()
    listener = core_monitor._FUNDS_WRITE_LISTENER.get()
    payload = {
        "username": scope,
        "viewer_role": viewer_role,
        "require_persisted": bool(monitor_service._REQUIRE_PERSISTED.get()),
        "max_age": monitor_service.accepted_monitor_age(),
        "cache_only": phase_b,
        "generations": _generations(scope),
        "listen": listener is not None,
    }
    gate = _OwnWriteGate(listener)
    started = time.perf_counter()
    try:
        result = build_process.CLIENT.request(
            "page", payload, deadline=STABILIZE_DEADLINE_SECONDS if phase_b else PAGE_DEADLINE_SECONDS,
            context={"own_write": gate},
        )
    finally:
        gate.close()
    _merge(result.get("obs"), started, result.get("wall_ms"))
    return result["value"]


def monitor_result(store, *, fund_list_key, generation):
    """大账户 monitor 的唯一执行出口：结果身份逐项核对，镜像槽只收原样绑定。

    builder 按调用方发起时的代次计算(与线程内路径一致：等锁期间发生的失效只让结果不进镜像槽，不让本次失败)。
    比对的是 builder 的计算输入身份；本轮结算就地改写 fund_list 不影响比对，外部改资金则重取一次后失败。"""
    from web.cache_state import MONITOR_CACHE_LOCK, cache_generation, monitor_result_slot
    from web.services import monitor_service
    scope = store.username
    generation = tuple(generation)
    payload = {
        "username": scope,
        "require_persisted": bool(monitor_service._REQUIRE_PERSISTED.get()),
        "max_age": monitor_service.accepted_monitor_age(),
        "generations": _generations(scope, monitor_result=generation),
    }
    for attempt in (1, 2):
        started = time.perf_counter()
        result = build_process.CLIENT.request("monitor", payload, deadline=MONITOR_DEADLINE_SECONDS)
        _merge(result.get("obs"), started, result.get("wall_ms"))
        if result.get("fund_list_key") == fund_list_key and tuple(result.get("generation") or ()) == generation:
            break
        if attempt == 2:
            raise MonitorIdentityMismatch("builder 结果的资金指纹或失效代次与调用方不符")
        payload["generations"] = _generations(scope, monitor_result=generation)
    data = result["value"]
    if (result.get("persisted") and result.get("ts") is not None
            and cache_generation("monitor_result", scope) == generation):
        with MONITOR_CACHE_LOCK:
            slot = monitor_result_slot(scope)
            slot["data"] = data
            slot["ts"] = result["ts"]
            slot["fund_list_snapshot"] = result["fund_list_key"]
            slot["generation"] = generation
    return data


# ── 主进程侧调用处理器 ──────────────────────────────────────────────────────

def _register_exceptions() -> None:
    from core.valuation import evidence_gate
    from web import cache_only, dashboard_identity
    from web.services import page_refresh
    for cls in (page_refresh.StaleBuild, cache_only.CacheOnlyMiss, dashboard_identity.IdentityDrift,
                dashboard_identity.MoneyBasisChanged, dashboard_identity.MoneyBasisUnstable,
                EvidenceRpcFailed, EvidenceAckLost, MonitorIdentityMismatch, evidence_gate.EvidenceGateRejected):
        build_process.register_exception(cls)


def install_parent(client) -> None:
    from core import money_fact_memo
    from core.engine import quote_stream
    from core.valuation import evidence_gate

    _register_exceptions()
    client.set_limit("page", MAX_PAGE_REQUESTS)
    client.set_limit("monitor", MAX_MONITOR_REQUESTS)

    def own_write(rid, phase):
        gate = (client.pending_context(rid) or {}).get("own_write")
        if gate is not None:
            gate.run(phase)

    client.register_call("own_write", own_write)
    client.register_call("stream_acquire", lambda _rid, qt, codes: quote_stream.STREAM.acquire_partial(qt, codes))
    # v1.13.0 阶段 A:builder 转来的证据批次同样过共享证据闸,主进程内全部写者只有这一个入口。
    client.register_call("evidence", lambda _rid, rows, kwargs: evidence_gate.record_display_batch(rows, **kwargs))
    client.register_note("stream_publish", lambda prices, qt, codes: quote_stream.STREAM.publish_inline(
        prices, qt, codes))
    client.register_note("stream_fx", lambda needed: quote_stream.STREAM.note_fx_needed(needed))
    client.register_note("facts", money_fact_memo.apply_forwarded)


# ── builder 侧 ─────────────────────────────────────────────────────────────

class _RemoteStream:
    """builder 内的热流替身：取快照与发布转主进程，本轮行情身份写 builder 自己的上下文。"""

    def __init__(self, server):
        self._server = server

    def acquire_partial(self, qt_codes, fund_codes):
        try:
            return self._server.call("stream_acquire", None, list(qt_codes or ()), list(fund_codes or ()),
                                     deadline=STREAM_DEADLINE_SECONDS)
        except Exception:  # noqa: BLE001 — 取不到快照按热流不可用，走现行 inline 路径
            return None

    def note_inline_round(self, prices, qt_codes, fund_codes) -> None:
        from core.engine import quote_stream
        degraded = bool(qt_codes) and not prices
        if not degraded:
            self._server.note("stream_publish", prices, list(qt_codes or ()), list(fund_codes or ()))
        quote_stream.note_usage(quote_stream.inline_meta(degraded=degraded))

    def note_fx_needed(self, needed) -> None:
        self._server.note("stream_fx", bool(needed))


def serve(conn, epoch) -> None:
    """builder 子进程主体。入口 web/builder_entry.py 已先定好数据根与进程角色。"""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] builder %(name)s: %(message)s")
    server = build_process.BuilderServer(conn, epoch)
    _install_builder(server)
    server.run()
    os._exit(0)


def _install_builder(server) -> None:
    from core import money_fact_memo
    from core.engine import quote_stream
    from web.services import api_service

    _register_exceptions()
    quote_stream.STREAM = _RemoteStream(server)

    def record_evidence(rows, **kwargs):
        try:
            return server.call("evidence", None, rows, kwargs, deadline=EVIDENCE_DEADLINE_SECONDS)
        except build_process.CallSendFailed as exc:
            raise EvidenceRpcFailed(str(exc)) from exc
        except build_process.CallTimeout as exc:
            raise EvidenceAckLost(str(exc)) from exc

    api_service._REMOTE_EVIDENCE = record_evidence
    money_fact_memo._FORWARD = lambda record: server.note("facts", record)
    server.register_request("page", lambda rid, payload: _serve_page(server, rid, payload))
    server.register_request("monitor", lambda _rid, payload: _serve_monitor(payload))


def _contexts(stack, payload) -> None:
    from web.cache_state import parent_generations
    from web.services import monitor_service
    stack.enter_context(parent_generations(payload.get("generations")))
    if payload.get("require_persisted"):
        stack.enter_context(monitor_service.require_persisted_monitor())
    stack.enter_context(monitor_service.accept_monitor_age(payload.get("max_age")))


def _serve_page(server, rid, payload) -> dict:
    from core.engine.monitor import observe_funds_writes
    from core.user_store import UserStore
    from web.cache_only import cache_only_reads
    from web.observability import bind_observation, start_observation, unbind_observation
    from web.services import api_service, page_refresh

    store = UserStore(payload["username"])
    obs = start_observation("BUILD")
    token = bind_observation(obs)
    started = time.perf_counter()
    unconfirmed = []

    def relay(phase):
        # core 的监听器会吞掉回调异常；这里先记下失败，收尾时让本次构建不发布。失败后不再回调主进程。
        def notify():
            if unconfirmed:
                return
            try:
                server.call("own_write", rid, phase, deadline=OWN_WRITE_DEADLINE_SECONDS)
            except Exception:
                unconfirmed.append(phase)
                raise
        return notify

    try:
        with ExitStack() as stack:
            _contexts(stack, payload)
            if payload.get("cache_only"):
                stack.enter_context(cache_only_reads())
            if payload.get("listen"):
                stack.enter_context(observe_funds_writes(relay(1), before_write=relay(0)))
            value = page_refresh.build_dashboard_page(
                store,
                lambda quote_meta: api_service.get_dashboard_payload(
                    store=store, _quote_meta=quote_meta, viewer_role=payload["viewer_role"],
                ),
            )
    finally:
        unbind_observation(token)
    if unconfirmed:
        raise page_refresh.StaleBuild("结算写盘回调未得到主进程确认，本次构建不发布")
    return {"value": value, "obs": _snapshot(obs), "wall_ms": (time.perf_counter() - started) * 1000}


def _serve_monitor(payload) -> dict:
    from core.user_store import UserStore
    from web.observability import bind_observation, start_observation, unbind_observation
    from web.services import monitor_service

    store = UserStore(payload["username"])
    obs = start_observation("BUILD")
    token = bind_observation(obs)
    started = time.perf_counter()
    try:
        with ExitStack() as stack:
            _contexts(stack, payload)
            identity = stack.enter_context(monitor_service.capture_result_identity())
            data = monitor_service.get_monitor_result(store)
    finally:
        unbind_observation(token)
    summary = data.get("summary") if isinstance(data.get("summary"), dict) else {}
    return {
        "value": data,
        # 计算输入身份：运行前读到的资金指纹与代次(本轮结算就地改写 fund_list 不影响它)及结果槽时刻
        "fund_list_key": identity.get("fund_list_key"),
        "ts": identity.get("ts"),
        "generation": tuple(identity.get("generation") or ()),
        "persisted": summary.get("cache_persisted") is not False,
        "obs": _snapshot(obs),
        "wall_ms": (time.perf_counter() - started) * 1000,
    }
