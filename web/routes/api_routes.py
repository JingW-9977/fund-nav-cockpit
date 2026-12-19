"""v1.0 M4:干净 REST API(/api/dashboard / /api/valuation / /api/portfolio 等)。

只读端点,verify_session 守门。SPA 首屏走 /api/dashboard 聚合;/api/valuation 另供批量导入,
/api/valuation / /api/portfolio 也是外部只读工具(Codex-FundAdvisor)在用的契约,不随前端改动删除。
大多数数据由 web.services.api_service 从 get_monitor_result 投影；正式收益曲线由
portfolio_returns_service 读取交易流水与官方复权净值独立计算。
"""
from fastapi import APIRouter, Depends, HTTPException, Query, Request

from core.user_store import UserStore
from core.valuation import market_facts
from web.auth import current_user_store, verify_session
from web.dashboard_identity import IdentityDrift
from web.services.api_service import (
    get_dashboard_payload,
    get_portfolio_history_payload,
    get_portfolio_payload,
    get_valuation_payload,
)
from web.services.calendar_service import find_workday_payload
from web.services.earnings_service import get_monthly_earnings_payload
from web.services.error_history_service import build_error_history_payload
from web.services.monitor_service import get_positions_result
from web.services import build_jobs, dashboard_state, page_refresh
from web.services.page_refresh import BuiltPage, StaleBuild, page_response
from web.services.portfolio_returns_service import (
    get_portfolio_returns_bootstrap, get_portfolio_returns_cache_token, get_portfolio_returns_payload,
    get_portfolio_returns_payloads, validate_returns_params,
)


router = APIRouter()


@router.get("/api/valuation")
def api_valuation(user: str = Depends(verify_session), store: UserStore = Depends(current_user_store)):
    """估值台:每只基金的估值维度(不含持仓),含 M2/M3 候选对比 candidates。"""
    return get_valuation_payload(store=store)


@router.get("/api/portfolio")
def api_portfolio(user: str = Depends(verify_session), store: UserStore = Depends(current_user_store)):
    """持仓页:positions(含盈亏)+ 组合汇总 summary。"""
    return get_portfolio_payload(store=store)


@router.get("/api/portfolio/history")
def api_portfolio_history(days: int = 365, earnings: int = 0, user: str = Depends(verify_session),
                          store: UserStore = Depends(current_user_store)):
    """组合资产每日快照兼容接口;days 限白名单(30/90/180/365/0=全部)。

    只返回资产快照，并剥离历史文件里未经校验的 actual_daily_pnl。月度收益已改由
    ``/api/portfolio/earnings/monthly`` 提供；``earnings`` 参数只为旧前端保留，不再触发
    逐基金历史官净反推(那条同步路径会在上游卡顿时把请求拖到几分钟)。"""
    del earnings
    return get_portfolio_history_payload(days, store=store)


@router.get("/api/portfolio/earnings/monthly")
def api_portfolio_monthly_earnings(refresh: int = 0, user: str = Depends(verify_session),
                                   store: UserStore = Depends(current_user_store)):
    """收益日历：返回已完成的月度收益与完整性标记；需要时在后台计算，不在请求线程里等上游。

    ``state``：ready / refreshing(返回上次结果，同时后台更新)/ calibrating(尚无可用结果)/
    failed；轮询间隔见 ``retry_after_ms``。``refresh=1`` 立即重算(仍单飞，不叠加任务)。"""
    return get_monthly_earnings_payload(store, force=bool(refresh))


@router.get("/api/portfolio/returns")
def api_portfolio_returns(
    days: int = Query(30, description="自然日窗口：7 / 30 / 90"),
    scope: str = Query("all", description="all / a_share / overseas"),
    period: str = Query("days", description="days / ytd / holding"),
    user: str = Depends(verify_session),
    store: UserStore = Depends(current_user_store),
):
    """资金流调整后的官方 TWR 主曲线 + 独立今日预估虚线点。"""
    try:
        validate_returns_params(days, scope, period)
        if not page_refresh.PAGES.enabled:
            return get_portfolio_returns_payload(days=days, scope=scope, period=period, store=store)
        return page_response(
            "returns", store,
            lambda: BuiltPage(get_portfolio_returns_payloads(days=days, period=period, store=store)),
            params=(period, days if period == "days" else None),
            scope=scope,
            # 收益构建接受 ≤60s 的 monitor 结果,不排队等 dashboard 的 run_monitor(v1.10.12)。
            monitor_max_age=page_refresh.RETURNS_MONITOR_MAX_AGE_SECONDS,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/api/portfolio/returns/cache-token")
def api_portfolio_returns_cache_token(
    user: str = Depends(verify_session),
    store: UserStore = Depends(current_user_store),
):
    """浏览器收益缓存校验：纯本地强摘要，不触发收益构建或上游请求。"""
    try:
        return get_portfolio_returns_cache_token(user=user, store=store)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/api/portfolio/returns/bootstrap")
def api_portfolio_returns_bootstrap(
    user: str = Depends(verify_session),
    store: UserStore = Depends(current_user_store),
):
    """详情首进一次取全全部期间与分组，首页不调用。"""
    def read_identity():
        try:
            return get_portfolio_returns_cache_token(user=user, store=store)
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    identity = read_identity()

    def read_build_identity():
        # v1.12.16:构建内读身份时文件仍在被并发改写(如同账户首页刷新正写缓存分片 / user_cache)
        # 属于事实变化，与前后身份不同同样作废、立即重建，不计失败退避；文件不可读等仍按失败。
        try:
            return get_portfolio_returns_cache_token(user=user, store=store)
        except IdentityDrift as exc:
            raise StaleBuild("收益事实读取期间仍在变化") from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    def build():
        # 首次 positions 必须绑定读取前的事实身份；取完后才读取 token 会把旧金额
        # 贴到刚更新的官净/累计净值。合法自写也保守重试一次，下一轮缓存已齐备。
        build_identity = read_build_identity()
        # v1.16.0:令牌里有官方市场证据(决定 A股 / 海外 分桶),前后相等却不能证明中途分桶时真的读到了它 ——
        # 那一次读取恰好失败会退回按名称分。所以另取证据的版次(上面读令牌时已查过一次证据):构建期间换过版就作废重建。
        evidence_generation = market_facts.generation()
        positions_data = get_positions_result(store=store)
        if build_identity != read_build_identity():
            raise StaleBuild("持仓取数期间收益事实已变化")
        payload = get_portfolio_returns_bootstrap(store=store, positions_data=positions_data)
        after = read_build_identity()
        if build_identity != after:
            raise StaleBuild("收益事实在构建期间已变更")
        if evidence_generation != market_facts.generation():
            raise StaleBuild("官方市场资料在构建期间换版或读取失败")
        payload["cache_identity"] = after
        return BuiltPage(
            payload,
            strong_token=(after["account"], after["data_token"], after["schema"]),
        )

    if not page_refresh.PAGES.enabled:
        for _attempt in range(2):
            try:
                return build().payload
            except StaleBuild:
                identity = read_identity()
        raise HTTPException(status_code=503, detail="收益事实持续变化，请稍后重试")
    return page_response(
        "returns_bootstrap", store, build,
        strong_token=(identity["account"], identity["data_token"], identity["schema"]),
        allow_running_strong_drift=True,
        monitor_max_age=page_refresh.RETURNS_MONITOR_MAX_AGE_SECONDS,
    )


@router.get("/api/dashboard")
def api_dashboard(request: Request, user: str = Depends(verify_session),
                  store: UserStore = Depends(current_user_store)):
    """首屏聚合:valuation + portfolio + watchlist + 持仓低可信计数,一次返回(省并发请求)。"""
    viewer_role = getattr(request.state, "verified_role", "user")
    access_scope = "admin" if viewer_role == "admin" else "nonadmin"
    if not page_refresh.PAGES.enabled:
        for _attempt in range(2):
            try:
                return get_dashboard_payload(store=store, viewer_role=viewer_role)
            except StaleBuild:
                continue
        raise HTTPException(status_code=503, detail="首页事实持续变化，请稍后重试")

    def build():
        # 进程隔离：大账户首页的 builder() 在 builder 子进程执行；接受、发布与快照落盘仍在本进程。
        if build_jobs.handles(store):
            return build_jobs.page_build(store, viewer_role=viewer_role)
        # v1.13.0 阶段 A:首页状态机启用时(本进程构建的账户)带基底 seed,证据改在发布入口记;关闭时逐位同今。
        seed = {} if dashboard_state.enabled() else None
        return page_refresh.build_dashboard_page(
            store,
            lambda quote_meta: get_dashboard_payload(
                store=store, _quote_meta=quote_meta, viewer_role=viewer_role, _state_seed=seed,
            ),
            seed=seed,
        )

    return page_response("dashboard", store, build, params=(access_scope,))


@router.get("/api/error-history")
def api_error_history(request: Request, user: str = Depends(verify_session),
                      store: UserStore = Depends(current_user_store)):
    """v1.6.4:盘后误差闭环 — 每只持仓基金近 5/20 日 MAE + 最近 5 条 raw 记录。
    复用 v0.5.64 build_error_history_payload(已 sort 误差最大顶到前面),不重抓不重算。
    前端由 DetailDrawer「估值误差」记录使用(v1.12.60 删除误差诊断 Top N 后的唯一消费方)。"""
    return build_error_history_payload(
        store=store, viewer_role=getattr(request.state, "verified_role", "user"),
    )


@router.get("/api/calendar/find-workday")
async def api_find_workday(
    from_date: str = Query(..., alias="from", description="YYYY-MM-DD 起始日"),
    delta: int = Query(0, ge=-365, le=365, description="偏移天数,0=含 from 找第 1 个工作日,1=跳过 from 找下一个"),
    user: str = Depends(verify_session),
    mutual: bool = False,
):
    """v1.6.36:A 股交易日历查询 — 给定日期 + 偏移,返回第 N 个【交易所】交易日。

    交易所口径:排除调休补班的周六/周日(政府工作日但沪深休市,codex v1.6.53 P1)与交易所独有休市日。
    SellModal「下单时段」radio 切换时调用:
      - 「15:00 前」(today T 成交) → from=today, delta=0 → 返回 today(或最近交易日)
      - 「15:00 后」(下一交易日成交) → from=today, delta=1 → 返回下一个交易日(跨周末/节假日/补班周末)

    覆盖年限 = 上游 chinese_calendar + core/cn_calendar_overlay 覆盖层(core.trading_calendar.calendar_coverage);
    都未覆盖的年份降级 weekend-only,响应 fallback=true。
    """
    if mutual:
        return find_workday_payload(from_date, delta, mutual=True)
    return find_workday_payload(from_date, delta)
