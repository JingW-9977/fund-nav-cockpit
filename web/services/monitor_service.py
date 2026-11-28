import time
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock

from core import config as core_config
from core import funds_schema, stage_timing
from core.funds_schema import FundViews
from core.cache_view_capture import capture_cache_view
from core.user_store import require_store
from core.engine import LiveMonitorEngine
from core.engine import cycle_inputs, quote_stream

from web import cache_only
from web.services import build_jobs
from web.cache_state import (
    MONITOR_CACHE_LOCK,
    READ_CACHE_TTL,
    cache_generation,
    get_cached_read,
    monitor_result_slot,
)
from web.fund_ops import build_funds_payload, build_positions_payload
from web.observability import elapsed_ms, record_metric, record_stage, stage, stage_elapsed_ms
from web.services.snapshot_service import record_daily_snapshot


monitor_engine = LiveMonitorEngine()
# v1.9.0 多用户:
# - monitor 结果缓存 / 读缓存 / single-flight 全部按用户 scope 隔离(市场行情抓取层的
#   TTL 缓存在 FETCHER/引擎内部按 qt_code/基金代码共享,重叠持仓天然去重,不随用户翻倍)。
# - _REFRESH_LOCKS:每用户一把"真正去抓行情"的单飞锁 —— 用户 A 的慢刷新不再阻塞用户 B;
#   同一用户并发请求仍串行 + double-check。
# - v1.10.18 T57:store 必传(legacy 全局 funds.json 分支已收口)。
_REFRESH_LOCKS = {}
_REFRESH_META_LOCK = Lock()
_REQUIRE_PERSISTED = ContextVar("page_require_persisted_monitor", default=False)


_MONITOR_MAX_AGE = ContextVar("page_monitor_max_age", default=None)
# 进程隔离(web/services/build_jobs.py):builder 取回本次结果对应的**计算输入**身份 —— 运行前读到的资金指纹、
# 失效代次与结果槽时刻。run_monitor 会把结算就地并入 fund_list,事后从结果重算的指纹不是输入身份。
# 无人登记时 no-op。
_RESULT_IDENTITY = ContextVar("monitor_result_identity", default=None)


@contextmanager
def require_persisted_monitor():
    """后台页面只发布已落盘的监控结果；直接服务/脚本保持原来的降级返回契约。"""
    token = _REQUIRE_PERSISTED.set(True)
    try:
        yield
    finally:
        _REQUIRE_PERSISTED.reset(token)


@contextmanager
def accept_monitor_age(seconds):
    """`with accept_monitor_age(60): build()` —— 区间内 monitor 结果槽按 max(5s, seconds) 判新鲜。

    只放宽读侧命中判定,不改写入、不改失效代次校验、不改 fund_list 指纹校验:
    持仓变了 / 被 invalidate 过的旧结果照样不命中。`seconds=None` 等价于不放宽。
    """
    token = _MONITOR_MAX_AGE.set(None if seconds is None else float(seconds))
    try:
        yield
    finally:
        _MONITOR_MAX_AGE.reset(token)


@contextmanager
def capture_result_identity():
    """`with capture_result_identity() as identity: get_monitor_result(store)` →
    `identity = {"fund_list_key", "generation", "ts"}`;结果未进槽(未落盘)时 ts 为 None。"""
    holder = {}
    token = _RESULT_IDENTITY.set(holder)
    try:
        yield holder
    finally:
        _RESULT_IDENTITY.reset(token)


def _note_result_identity(fund_list_key, generation, ts) -> None:
    holder = _RESULT_IDENTITY.get()
    if holder is not None:
        holder.update(fund_list_key=fund_list_key, generation=generation, ts=ts)


def accepted_monitor_age():
    """当前上下文允许的 monitor 结果最大年龄(秒);None = 默认 TTL。"""
    return _MONITOR_MAX_AGE.get()


def _monitor_result_ttl():
    ttl = READ_CACHE_TTL["monitor_result"]
    override = _MONITOR_MAX_AGE.get()
    return ttl if override is None else max(ttl, override)


def _refresh_lock_for(scope):
    with _REFRESH_META_LOCK:
        lock = _REFRESH_LOCKS.get(scope)
        if lock is None:
            lock = Lock()
            _REFRESH_LOCKS[scope] = lock
        return lock


def _scope_of(store):
    return require_store(store).username


def _record_monitor_cache_size() -> None:
    """热路径只记录旧单文件字节数；分片总量留给按需健康检查。"""
    try:
        metadata = core_config.cache_storage_metadata()
    except (OSError, ValueError, RuntimeError):
        return
    if metadata["bytes"] is None:
        return
    if metadata["layout"] == 5:
        record_metric("monitor_cache_file_bytes", metadata["bytes"])
    else:
        record_metric("monitor_cache_scoped_entry_bytes", metadata["bytes"])


def _load_fund_list(store) -> FundViews:
    """funds.json 的**只读净化视图**(v1.9.23 R5):非 dict / 缺 code 跳过,缺 name 兜底成 code。

    这是 monitor 读取链的唯一入口(get_monitor_result / get_funds_payload /
    get_positions_result 三条都走它),也是脏数据的**最早**爆点 —— 实测一条非 dict 行会让
    下面的 `_fund_list_key` 直接 AttributeError,`/api/dashboard` 与当时的 `/api/health/data`
    同时 500,比 api_service 的硬下标更早。

    ★ 净化只作用于读取视图,**不写回磁盘**:`run_monitor` 的结算写入走的是
    `_try_settle_pending` 锁内重读的 `load_funds_table().writable`(磁盘原件,v1.12.19),脏行不会被抹掉。
    详见 `web/fund_sanitizer.py` 的三条红线。
    ★ v1.12.23 T11 第④组：改读 `FundTable.views`(与此前 `sanitize_fund_list` 逐位相同、同一条脏行告警);
    snapshot_service 的 `_load_funds_for` 同源(第③组),两边 `_funds_fingerprint` 比对口径不变。
    """
    # v1.9.44 第二批:与 api_service._funds_view 同名同口径的阶段(funds.json 读 + 净化),
    # 同名累加 —— 一条请求里被读了几次、总共花了多久,`stage_calls` 一眼可见。
    with stage("funds_view_load"):
        table = require_store(store).load_funds_table()
        return funds_schema.read_views(table, consumer="monitor", scope=_scope_of(store))


def _fund_list_key(fund_list):
    # cache key 含 shares/cost 指纹:用户改持仓字段(不增删基金)时 5s TTL 内也能立刻
    # 反映新值,避免 record_daily_snapshot 拿旧 shares 算今日点。
    # R26-P1#2:量化会把 shares 0 → 0.001 折叠成同 key(5s 窗口内新持仓拿到旧结果);
    # 改 money_state_token —— 无损数值令牌消掉 Decimal('100')/'100.00' 的字面差
    # (当年引入量化的动机),同时保精度与 Dirty 身份。
    # v1.12.59:已收现金分红两字段也进 key —— 只改分红(总成本不变)时，写入前起跑的旧 monitor 结果
    # 若仍命中，持仓投影会拿旧的 fund_list 视图算持有收益。
    from core.money import money_state_token
    return tuple(
        (f.get("code"),
         money_state_token(f.get("shares")),
         money_state_token(f.get("cost")),
         money_state_token(f.get("total_cost")),
         "cash_dividend" in f, money_state_token(f.get("cash_dividend")),
         "cash_dividend_date" in f, repr(f.get("cash_dividend_date")))
        for f in fund_list
    )


def _monitor_view_current(data):
    """相关entry的官净事实漂移后拒绝复用旧估值行，不能把旧官净投影与新缓存身份混拼。

    v1.12.22:按官净事实(`actual` / `strategy`)而非完整文件身份判断 —— 别的账户 monitor 写回
    共有基金的估值槽 / 误差表不再让本账户的估值结果作废(见 `config.view_official_facts_current`)。"""
    view = data.get("_cache_view") if isinstance(data, dict) else None
    return view is None or core_config.view_official_facts_current(view)


def _read_cached(scope, fund_list_key, started=None):
    """从该用户的 monitor 结果槽取还在 TTL 内的快照;命中返回 dict(已带 cached/elapsed),未命中返回 None

    ★ v1.9.44 口径修正:`server_elapsed_ms` = **本次服务耗时**(从 `started` 这个
    `time.perf_counter()` 起点算),不再是「缓存年龄」。旧写法在命中时返回
    `now - cached["ts"]`,数值随 TTL 逼近 5000ms 增长 —— 前端 `服务端 Xms` / 刷新按钮
    直接把它当服务耗时展示,读起来像"越缓存越慢",与事实相反。
    缓存年龄没有丢:它作为**数值元数据** `monitor_cache_age_ms` 只进结构化日志
    (同名多次写取 max),不占 `Server-Timing` 阶段槽 —— 它不是本次服务端处理的耗时,
    当 `dur` 出会被 DevTools 画成一段假瀑布。响应 JSON 结构同样不动。
    `started=None`(legacy / 直接单测调用)时取 0.0 —— 类型恒为 float,与
    `ops_routes` 的 `float(... or 0)` 求和及前端 `number | null` 消费方兼容。
    """
    now = time.time()
    with MONITOR_CACHE_LOCK:
        cached = monitor_result_slot(scope)
        ttl = _monitor_result_ttl()
        if (cached["data"] and cached["fund_list_snapshot"] == fund_list_key
                and cached.get("generation") == cache_generation("monitor_result", scope)
                and now - cached["ts"] < ttl):
            data = dict(cached["data"])
            slot_ts, slot_generation = cached["ts"], cached.get("generation")
            age_ms = max(0.0, (now - cached["ts"]) * 1000)
            data["cached"] = True
            data["server_elapsed_ms"] = elapsed_ms(started) if started is not None else 0.0
        else:
            return None
    # 身份检查会取 CACHE_LOCK/文件锁，不能在 monitor 槽锁内形成反向锁序。
    if not _monitor_view_current(data):
        return None
    record_metric("monitor_cache_age_ms", age_ms)
    _note_result_identity(fund_list_key, slot_generation, slot_ts)
    return data


def get_monitor_result(store):
    started = time.perf_counter()
    scope = _scope_of(store)
    generation = cache_generation("monitor_result", scope)
    fund_list = _load_fund_list(store)
    fund_list_key = _fund_list_key(fund_list)

    # 快速路径：缓存命中直接返回，连刷新锁都不抢
    lookup_started = time.perf_counter()
    hit = _read_cached(scope, fund_list_key, started=started)
    record_stage("monitor_cache_hit" if hit is not None else "monitor_cache_miss",
                 stage_elapsed_ms(lookup_started))
    if hit is not None:
        return hit
    if cache_only.enabled():
        raise cache_only.CacheOnlyMiss("monitor 结果槽未命中")

    if build_jobs.handles(store):
        # 进程隔离：大账户 monitor 只在 builder 执行。本进程按用户单飞 + 复查镜像槽，未命中才发请求；
        # 回传结果须与这里发起时的资金指纹、失效代次一致(build_jobs.monitor_result)。
        lock_started = time.perf_counter()
        with _refresh_lock_for(scope):
            record_stage("refresh_lock_wait", stage_elapsed_ms(lock_started))
            recheck_started = time.perf_counter()
            hit = _read_cached(scope, fund_list_key, started=started)
            if hit is not None:
                record_stage("monitor_cache_waited", stage_elapsed_ms(recheck_started))
                return hit
            record_stage("monitor_cache_miss", stage_elapsed_ms(recheck_started))
            return build_jobs.monitor_result(store, fund_list_key=fund_list_key, generation=generation)

    # single-flight(按用户):同一用户同一时间只一个请求真正抓行情;其他请求阻塞在锁上,
    # 拿到锁后做 double-check,看前一位是否已经把缓存刷好了
    lock_started = time.perf_counter()
    with _refresh_lock_for(scope):
        # refresh_lock_wait:排队等别人抓行情的时间 —— 尾部延迟的主要嫌疑之一,单独成阶段。
        record_stage("refresh_lock_wait", stage_elapsed_ms(lock_started))
        recheck_started = time.perf_counter()
        hit = _read_cached(scope, fund_list_key, started=started)
        if hit is not None:
            # waited:自己没抓,是等锁期间被前一位刷好的(与 fast-path hit 区分开)。
            record_stage("monitor_cache_waited", stage_elapsed_ms(recheck_started))
            return hit
        record_stage("monitor_cache_miss", stage_elapsed_ms(recheck_started))

        run_started = time.perf_counter()
        # v1.9.44 第二批:把 core 侧的阶段 sink 绑到本请求的 record_stage 上,只覆盖
        # run_monitor 这一段调用范围。core 不 import web —— 它只认 `(name, ms)` 回调
        # (见 core/stage_timing.py)。没有 HTTP 请求时 record_stage 自身 no-op,
        # sink 抛异常也被 core 侧吞掉,估值主链不受任何影响。
        # ★ 不给 run_monitor 加参数:现有测试大量 monkeypatch 成
        #   `lambda fund_list, store=None: ...`,新增必传参会把它们全打挂。
        # v1.9.45:`capture_usage` 与 stage_sink 同款接缝(ContextVar,不给 run_monitor 加参数)
        # —— core 侧 `_fetch_all_data` 在本轮里记下「用的是热流哪一份快照 / 还是 inline 真抓」,
        # 这里取回来跟 monitor 结果**一起进槽**。必须一起进槽:结果缓存 5s 内被复用时,
        # 响应里的 `valuation.snapshot` 必须描述**产出这份结果的那次抓取**,不能改成
        # 「读到这一刻热流最新的那份」——那就成了拿新时间戳给旧计算贴金。
        with stage_timing.stage_sink(record_stage), quote_stream.capture_usage() as usage, \
                capture_cache_view() as captured_view, cycle_inputs.capture_cycle_inputs() as captured_inputs:
            results, market_times, settled_msgs, summary = monitor_engine.run_monitor(fund_list, store=store)
        with core_config.cache_read_scope(tuple(sorted(funds_schema.view_codes(fund_list)))):
            _record_monitor_cache_size()
        persisted = summary.get("cache_persisted") is not False
        if summary.get("cache_conflicts"):
            record_metric("monitor_cache_conflicts", summary["cache_conflicts"])
        if not persisted:
            record_metric("monitor_cache_persist_failed", 1)
        elapsed = time.perf_counter() - run_started
        record_stage("monitor_run", elapsed * 1000)
        # server_elapsed_ms 在此定格 = 载入 funds + 等锁 + run_monitor;锁外的
        # record_daily_snapshot 另计 `daily_snapshot` 阶段(总耗时看 Server-Timing 的 total)。
        data = {"results": results, "market_times": market_times, "settled_msgs": settled_msgs, "summary": summary, "server_elapsed_ms": elapsed_ms(started), "fund_list": fund_list, "cached": False, "quote_snapshot": usage.meta}
        if captured_view.get("view") is not None:
            data["_cache_view"] = captured_view["view"]
        if captured_inputs.get("inputs") is not None:
            # v1.13.0 阶段 A:本轮全部估值输入(私有键),首页状态机以它为基底只换行情重算;其它消费方忽略。
            data["_cycle_inputs"] = captured_inputs["inputs"]
        slot_ts = None
        if persisted:
            with MONITOR_CACHE_LOCK:
                slot = monitor_result_slot(scope)
                slot["data"] = data
                slot["ts"] = slot_ts = time.time()
                slot["fund_list_snapshot"] = fund_list_key
                slot["generation"] = generation
        _note_result_identity(fund_list_key, generation, slot_ts)
    # snapshot 写入移出锁外，避免阻塞下一个等锁的请求
    snapshot_started = time.perf_counter()
    if persisted:
        record_daily_snapshot(data, store=store)
    record_stage("daily_snapshot", stage_elapsed_ms(snapshot_started))
    if not persisted and _REQUIRE_PERSISTED.get():
        raise RuntimeError("监控结果未完成持久化")
    return data


def get_funds_payload(store):
    def _build():
        # v1.9.44 第二批:/api/funds 的主要投影段(含锁外 LJJZ 预取 + 锁内 normalize)。
        # 只在 30s 读缓存未命中时计入 —— 命中时不出这个阶段,正是排障想区分的两种形态。
        with stage("funds_build"):
            return build_funds_payload(_load_fund_list(store), store=store)

    return get_cached_read("funds", _build, scope=_scope_of(store))


def _reuse_monitor_slot(scope, monitor_data, fund_list):
    """dashboard 复用校验:确认「槽还是这份 monitor_data、指纹一致、未过 TTL」。

    返回可复用的 `monitor_data`,或 None(= 复用被拒,调用方整条走旧路径)。

    ☠ 这不是省略校验,而是**把二次校验完整搬过来**:直接
    `build_positions_payload(snapshot.monitor_data)` 会绕开 `get_positions_result` 的
    `MONITOR_CACHE_LOCK` + `fund_list_snapshot` + TTL 二次校验 —— 若在「monitor 返回」与
    「positions 投影」之间发生买入 / 在途写入并 invalidate 了缓存,旧路径会发现槽已失效
    并重新取数,直连路径却会继续用旧 `monitor_data`,**可能漏掉刚下单的 pending_buy**
    (金额与笔数都少)。省下的只有第二次 funds.json 载入,槽查找一次都没少。

    - 校验全在 `MONITOR_CACHE_LOCK` 内,且**只做三次比较**,不 build、不触网、不读盘
      (指纹在锁外算);锁范围与 `get_positions_result` 一致,没有扩大。
    - **身份校验**用 `fund_list` 引用:`_read_cached` 返回的是 `dict(slot["data"])`
      浅拷贝,`data["fund_list"]` 仍与槽内是同一个 list 对象;miss 路径返回的干脆就是槽内
      那份 dict 本身。所以 `slot["data"]["fund_list"] is monitor_data["fund_list"]`
      恰好回答「槽还是不是这份 monitor_data」—— 被 invalidate(整槽 pop 后重建、data=None)、
      被后来的 run_monitor 换成新对象,两种情况都判否。
    - **指纹校验**用调用方给的 funds 视图(dashboard 在 monitor 之后读的那一份,比
      `get_positions_result` 现读的还新),与槽内 `fund_list_snapshot` 比对,盯的是
      「不走 invalidate 的外部改盘」(直接编辑 funds.json)—— 与旧路径 m21 同口径。
    - TTL 用同一张 `READ_CACHE_TTL["monitor_result"]`。
    """
    if (not isinstance(monitor_data, dict) or fund_list is None
            or not _monitor_view_current(monitor_data)):
        return None
    # 指纹在锁外算(纯 CPU,不占锁)。
    fund_list_key = _fund_list_key(fund_list)
    age_ms = None
    lookup_started = time.perf_counter()
    with MONITOR_CACHE_LOCK:
        cached = monitor_result_slot(scope)
        slot_data = cached["data"]
        ttl = _monitor_result_ttl()
        if (slot_data
                and slot_data.get("fund_list") is monitor_data.get("fund_list")
                and cached.get("generation") == cache_generation("monitor_result", scope)
                and cached["fund_list_snapshot"] == fund_list_key):
            now = time.time()
            if now - cached["ts"] < ttl:
                age_ms = max(0.0, (now - cached["ts"]) * 1000)
    if age_ms is None:
        # 复用被拒(失效 / 过期 / 指纹变了 / 槽被换)——调用方回落完整语义。这条阶段是
        # 排障锚点:出现它就说明 dashboard 这一轮没能省下第二次取数,而不是去重悄悄失效了。
        record_stage("positions_reuse_reject", stage_elapsed_ms(lookup_started))
        return None
    # 与 get_positions_result 的命中路径同口径:记 hit + 缓存年龄元数据。
    record_metric("monitor_cache_age_ms", age_ms)
    record_stage("monitor_cache_hit", stage_elapsed_ms(lookup_started))
    return monitor_data


def get_positions_result(store, *, _monitor_data=None, _fund_list=None):
    """持仓投影结果(`/api/positions` 与 dashboard 的 portfolio 段共用)。

    `_monitor_data` / `_fund_list` 是**私有** keyword-only 入参,只由
    `api_service.get_dashboard_payload` 的一次性只读快照传入;两者**同时**给出时,先走
    `_reuse_monitor_slot` 那套锁内二次校验,通过就复用调用方已有的 monitor 结果
    (省掉第二次 funds.json 载入)。任一条不成立、或只给了其中一个 → 下面那段旧路径
    **逐字**执行(重读 funds、重查槽,必要时重跑 `get_monitor_result`),语义与去重前相同。

    ★ 之所以不另开一个公开 helper:`/api/dashboard` 的既有调用方与测试都以
    `api_service.get_positions_result` 这个接缝为准(patch / MagicMock 都挂在它上面),
    绕过去等于把契约换了一处 —— 私有 kwargs 让接缝保持唯一。
    """
    scope = _scope_of(store)
    if _monitor_data is not None and _fund_list is not None:
        reused = _reuse_monitor_slot(scope, _monitor_data, _fund_list)
        if reused is not None:
            build_started = time.perf_counter()
            payload = build_positions_payload(reused, store=store)
            record_stage("positions_build", stage_elapsed_ms(build_started))
            return payload
    fund_list = _load_fund_list(store)
    fund_list_key = _fund_list_key(fund_list)
    data = None
    lookup_started = time.perf_counter()
    with MONITOR_CACHE_LOCK:
        cached = monitor_result_slot(scope)
        ttl = _monitor_result_ttl()
        # m21: 与 get_monitor_result 同口径校验 fund_list_snapshot,避免外部 mutation
        # 不走 invalidate 路径(如直接编辑 funds.json)时 positions 短暂用旧 fund_list 数据
        if (cached["data"] and cached["fund_list_snapshot"] == fund_list_key
                and cached.get("generation") == cache_generation("monitor_result", scope)
                and time.time() - cached["ts"] < ttl):
            data = cached["data"]
            record_metric("monitor_cache_age_ms", max(0.0, (time.time() - cached["ts"]) * 1000))
    if data is not None and not _monitor_view_current(data):
        data = None
    if data is None:
        # 未命中不在这里记 miss:下面的 get_monitor_result 会按自己的三态口径记一次,
        # 免得同一次未命中被记成两条,把 cache_state 与阶段计数都算重。
        data = get_monitor_result(store=store)
    else:
        record_stage("monitor_cache_hit", stage_elapsed_ms(lookup_started))
    build_started = time.perf_counter()
    payload = build_positions_payload(data, store=store)
    record_stage("positions_build", stage_elapsed_ms(build_started))
    return payload
