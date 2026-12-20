import logging
import os
import tempfile
import time
from contextlib import asynccontextmanager
from decimal import InvalidOperation
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.gzip import GZipMiddleware

from core import config, quant_cache_store
from core.engine import official_mode, official_stream, quote_stream
from core.valuation import evidence_ledger, ledger_v3
from core.funds_schema import SchemaWriteError
from core.migrate_multi_user import ensure_multi_user_layout
from core.money import DecimalOverflowError
from web.auth import ACCOUNT_HEADER, is_logged_in, session_account_header
from web.decimal_utils import DecimalJSONResponse
from web.observability import (
    bind_observation,
    finish_observation,
    normalize_route,
    start_observation,
    unbind_observation,
)
from web.routes.api_routes import router as api_router
from web.routes.auth_routes import router as auth_router
from web.routes.fund_routes import router as fund_router
from web.routes import ops_routes
from web.routes.ops_routes import router as ops_router
from web.routes.page_routes import router as page_router, spa_router
from web.services import storage_maintenance
from web.services import (
    build_process, dashboard_state, earnings_service, official_notify, official_status, page_refresh,
)


BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
# v0.6.4 M6:Vite+React SPA 构建产物的 hash 化静态资源(frontend/dist/assets)。
# dist 不入库,本地 build / 部署 rsync 才有;check_dir=False 让 dist 缺失时 app 仍能启动。
SPA_ASSETS_DIR = BASE_DIR.parent / "frontend" / "dist" / "assets"

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s',
)
logger = logging.getLogger(__name__)

# F-001/F-002：默认关闭 OpenAPI 规范与文档 UI；开发时设 FC_DOCS=1 临时开启
_DOCS_ENABLED = os.environ.get("FC_DOCS") == "1"


def _ensure_storage_layouts():
    """正式服务启动闸：跨进程锁内核验与空安装初始化。"""
    cache_file = Path(config.CACHE_FILE)
    ledger_file = cache_file.with_name("valuation_replay_ledger.json")
    with config.state_file_lock(cache_file):
        with evidence_ledger._transaction_lock(ledger_file):
            _ensure_storage_layouts_locked()


def _ensure_storage_layouts_locked():
    """先核两个布局，再初始化真正空安装。"""
    cache_file = Path(config.CACHE_FILE)
    ledger_file = cache_file.with_name("valuation_replay_ledger.json")
    cache_dir = quant_cache_store.directory(cache_file)
    cache_manifest = quant_cache_store.manifest_path(cache_file)
    ledger_dir = ledger_v3.directory(ledger_file)
    rollback_marker = ledger_v3.rollback_state_path(ledger_file)
    if rollback_marker.exists():
        raise RuntimeError(f"证据账本回滚未完成；停全部写者后用原命令恢复:{rollback_marker}")

    # 全部先只读检查，避免一个空布局已初始化、另一个旧布局才报错。
    config.require_quant_cache_layout_v6()
    if cache_manifest.exists():
        quant_cache_store.read_manifest(cache_file, config.CACHE_VERSION)
        if not (cache_dir / "entries").is_dir():
            raise RuntimeError(f"缓存分片 entries 目录不存在/损坏:{cache_dir}")
        cache_empty = False
    else:
        if cache_dir.exists():
            raise RuntimeError(f"缓存分片目录缺少 manifest:{cache_dir}")
        cache_empty = True

    if ledger_dir.exists():
        if ledger_file.exists():
            raise RuntimeError("新旧证据账本同时存在；停全部写者并核对显式迁移")
        if not ledger_dir.is_dir():
            raise RuntimeError(f"账本 v3 路径不是目录:{ledger_dir}")
        # 旁路单基金内容由实际读写拒绝，不能让冷分区损坏阻断持仓主服务。
        ledger_v3.read_meta(ledger_dir)
        funds_dir = ledger_dir / "funds"
        if funds_dir.is_symlink() or not funds_dir.is_dir():
            raise RuntimeError(f"账本 v3 funds 目录不存在/损坏:{ledger_dir}")
        ledger_empty = False
    elif ledger_file.exists():
        raise RuntimeError(
            f"旧证据账本 {ledger_file} 尚未迁移；停全部写者后运行 "
            "scripts/migrate_valuation_ledger_v3.py --execute"
        )
    else:
        ledger_empty = True

    if cache_empty:
        # 只有完整目录才可见，初始化被中断时下次启动仍能按空安装恢复。
        with tempfile.TemporaryDirectory(prefix=f".{cache_dir.name}.init-",
                                         dir=cache_dir.parent) as temporary:
            stage = Path(temporary)
            (stage / "entries").mkdir(mode=0o700)
            config.save_json_file(stage / "_manifest.json", {
                "layout": 6, "entry_schema": config.CACHE_VERSION, "tombstones": {},
            }, mode=0o600)
            ledger_v3._fsync_directory(stage)
            os.replace(stage, cache_dir)
            ledger_v3._fsync_directory(cache_dir.parent)
    if ledger_empty:
        ledger_v3.initialize(ledger_dir)


@asynccontextmanager
async def _lifespan(app: FastAPI):
    """服务前先守住缓存/账本布局，再执行多用户布局迁移。

    放 lifespan 而非模块 import 期:pytest 收集 import web.main 不应碰真实 data/
    (测试的 TestClient(app) 不带 with,不触发 lifespan);uvicorn / gunicorn 每 worker
    启动必跑,迁移函数自带锁 + 幂等(首个 worker 迁完,其余锁内复查 no-op)。
    迁移失败(布局冲突 / 归属不明)抛异常 = uvicorn 拒绝启动,绝不带病服务。

    v1.9.45:再起一条**盘中行情热流**调度线程(固定 5s 节拍抓 prices,预热 FX /
    黄金),让首屏读路径热命中时一次行情网络都不发。调度线程只做非阻塞派发,真正干活的
    轮次 / 旁路 / 抓取三个有界池按需惰性创建,`stop()` 时一并关闭。五条边界:
      - `FC_REFRESH_STREAM=0` → `start()` 直接返回 False,不起线程,行为回到 v1.9.44;
      - `start()` 会**同步准备一次种子计划**(只读 owner store + cache,零行情网络),
        保证进入 running 后的第一个网格点就有完整计划、不空转一拍;
      - 第一拍落在 `origin + 5s`,`with TestClient(app)` 这类毫秒级 lifespan 进出
        既不出网也不留线程(池要到第一拍才创建,所以连池线程都不会有);
      - 关停必然执行(`finally`),线程本身还是 daemon,双保险不拖住进程退出;
      - `stop()` 先整代失效再 join;join 超时(线程卡在慢上游)时保留该代线程引用并拒绝
        重启,保证任意时刻最多一条 cadence,且旧代任务收尾时碰不到新一代的任何状态。
    与 `CACHE_LOCK` / `READ_CACHE` 同一「常规部署单 worker」假设:多 worker 时每个
    worker 各跑一条热流,上游请求量按 worker 数翻倍。

    官净流写权(W6,`FC_OFFICIAL_STREAM=1`):写后通知线程先于官净流启动并订阅，首条通知不落空;
    关停时官净流先停(此后不再有写入和通知),再停通知线程，最后才停它刷新时要用的构建子进程、
    首页状态机与页面后台。影子 / 关闭模式下通知线程不启动，其余行为不变。
    写权模式下官净流起不来时其余服务照常启动，但记 ERROR 并在 /readyz 报 warning(`web.services.official_status`)。
    """
    _ensure_storage_layouts()
    ensure_multi_user_layout()
    started = quote_stream.start()
    # W6:写权模式先起写后通知(订阅 official_events),再起官净流;影子 / 关闭模式下是空操作。
    notify_started = official_notify.start(ops_routes.refresh_owner)
    # v1.13.9 阶段 C:官净流影子(FC_OFFICIAL_STREAM=shadow 只写 data/official_stream_shadow.json);
    # FC_OFFICIAL_STREAM=1 为写权模式(官净、入账账本、到期结算与误差配对由官净流负责)。
    official_started = official_stream.start()
    # P1-1:写权模式没接管成功(待办读不出 / 损坏、登记写者失败等)不拦其余服务启动,但要明说:官净、入账账本、
    # 到期结算与误差配对在本进程里不会发生(完整周期已让出)。记录结果 + ERROR,/readyz 的 official_stream 项持续报 warning。
    official_status.record_startup(official_started)
    page_refresh.start()
    # v1.13.0 阶段 A:首页状态机(FC_DASHBOARD_STATE=1 才起线程;订阅热流发布,只换行情重算首页)。
    dashboard_state.start()
    build_process.start()
    earnings_service.start()
    storage_maintenance.start()
    if started:
        logger.info("盘中行情热流已启动(节拍 %.1fs)", quote_stream.PERIOD_SECONDS)
    if official_started:
        if official_mode.write_mode():
            logger.info("官净流写权已启动(FC_OFFICIAL_STREAM=1,限速 %.1f req/s,写后通知%s)",
                        official_stream.rps_limit(), "已订阅" if notify_started else "未启动")
        else:
            logger.info("官净流影子已启动(FC_OFFICIAL_STREAM=shadow,限速 %.1f req/s)", official_stream.rps_limit())
    try:
        yield
    finally:
        storage_maintenance.stop()
        earnings_service.stop()
        # 官净流先停：之后不再有写入与写后通知;再停通知线程(退订 + join),
        # 最后才停它刷新首页时依赖的构建子进程、首页状态机与页面后台。
        official_stream.stop()
        official_status.reset()
        official_notify.stop()
        build_process.stop()
        dashboard_state.stop()
        page_refresh.stop()
        quote_stream.stop()


app = FastAPI(
    title="Fund Cockpit Web",
    default_response_class=DecimalJSONResponse,
    docs_url="/docs" if _DOCS_ENABLED else None,
    redoc_url="/redoc" if _DOCS_ENABLED else None,
    openapi_url="/openapi.json" if _DOCS_ENABLED else None,
    lifespan=_lifespan,
)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self'; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com; "
            "img-src 'self' data:; "
            "connect-src 'self'; "
            "frame-ancestors 'none'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=(), payment=()"
        # F-003：覆盖 Server 头，避免泄露 uvicorn 版本
        response.headers["Server"] = "fund-cockpit"
        if request.url.scheme == "https":
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        path = request.url.path
        if path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
            # v1.12.41:会话账户标注(含 202 / 503 / 4xx);前端据此发现别的标签页已切换账户
            account = session_account_header(request)
            if account is not None:
                response.headers[ACCOUNT_HEADER] = account
        elif path.startswith("/static/"):
            # M7 后 /static 仅剩 login 资源(login.html/login-*.js),不易变 → 200 走 24h 缓存;
            # 非 200(如 guard 跳转)不缓存,避免缓存的 303 把登录后用户推回 /login。
            if response.status_code == 200:
                response.headers["Cache-Control"] = "public, max-age=86400"
            else:
                response.headers["Cache-Control"] = "no-store"
        elif path.startswith("/assets/"):
            # SPA 资源文件名带内容 hash(变更即换名),可 immutable 长缓存;非 200 不缓存。
            if response.status_code == 200:
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            else:
                response.headers["Cache-Control"] = "no-store"
        elif response.headers.get("content-type", "").startswith("text/html"):
            # v1.6.42:HTML 入口(/、/login)原先不写 Cache-Control,浏览器启发式缓存可能拿旧
            # index.html(引用旧 hash bundle)→「新版本提示」点刷新也换不来新版。no-cache =
            # 可缓存但每次须 revalidate(304 廉价),刷新即最新。/api、/static、/assets 分支不受影响。
            response.headers["Cache-Control"] = "no-cache"
        return response


class RequestObservabilityMiddleware:
    """请求级可观测性(v1.9.44 第一批):request ID + Server-Timing + 结构化日志。

    ★ 故意写成**纯 ASGI** 而不是 `BaseHTTPMiddleware`:
      1. contextvar 要在**同一个 task** 里 set,下游 sync route 才能通过
         `anyio.to_thread.run_sync` 的 `copy_context()` 拿到同一个 observation 对象;
      2. `BaseHTTPMiddleware` 每请求多一对 anyio 内存流 + 一个 task,本项目正在查的就是
         尾部延迟,观测设施自己不该往热路径上加开销。

    不改任何响应体:request ID 走 `X-Request-ID` 头,阶段耗时走 `Server-Timing` 头。
    注意未捕获异常由更外层的 `ServerErrorMiddleware` 兜底出 500,那条响应不经过本中间件的
    `send`,故没有这两个头 —— 但结构化日志仍会记一条 status=500(见 except 分支)。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        inbound = None
        for key, value in scope.get("headers") or ():
            if key == b"x-request-id":
                inbound = value
                break
        obs = start_observation(method=scope.get("method"), inbound_request_id=inbound)
        token = bind_observation(obs)
        started = time.perf_counter()
        state = {"status": 0}

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                state["status"] = message.get("status", 0)
                headers = MutableHeaders(scope=message)
                headers["X-Request-ID"] = obs.request_id
                timing = obs.server_timing((time.perf_counter() - started) * 1000)
                if timing:
                    headers.append("Server-Timing", timing)
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception:
            state["status"] = state["status"] or 500
            raise
        finally:
            unbind_observation(token)
            try:
                finish_observation(obs, normalize_route(scope), state["status"],
                                   (time.perf_counter() - started) * 1000)
            except Exception:      # 观测永远不能打断请求
                logger.exception("请求观测收尾失败")


class StaticAuthGuardMiddleware(BaseHTTPMiddleware):
    """F-006:保护 SPA 的 hash 化资源(/assets/*)不被未登录用户读到。
    M7 删旧 vanilla 前端后 /static 仅剩 login 公开资源(login.html/login-*.js),无需 guard;
    SPA 业务代码全在 /assets/*(hash 化文件名),由下方 prefix 覆盖。"""
    GUARDED_PATHS: frozenset[str] = frozenset()
    GUARDED_PREFIXES = ("/assets/",)

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        is_guarded = path in self.GUARDED_PATHS or any(path.startswith(p) for p in self.GUARDED_PREFIXES)
        if is_guarded and not is_logged_in(request):
            return RedirectResponse(url="/login", status_code=303)
        return await call_next(request)


# Starlette 后 add 的 middleware 在更外层(请求先到、响应后过);SecurityHeaders 必须
# 在 StaticAuthGuard 外层,否则 guard 直接返回 303 短路时不会进入 SecurityHeaders,
# CSP / X-Frame-Options / Server / Cache-Control 全部丢失。GZip 放最外不影响 headers。
app.add_middleware(StaticAuthGuardMiddleware)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(GZipMiddleware, minimum_size=500)
# 最后 add = 最外层:总耗时覆盖 gzip / 安全头 / guard 全链,且 contextvar 在下游任何
# task / 线程创建之前就已 set(见 RequestObservabilityMiddleware docstring)。
app.add_middleware(RequestObservabilityMiddleware)
app.mount("/static", StaticFiles(directory=STATIC_DIR, html=False), name="static")
# /assets 必须在 include_router(spa_router) 之前 mount,才能先于 catch-all /{full_path:path}
# 命中 SPA 的 hash 化 JS/CSS;check_dir=False 容忍 dist 未构建。
app.mount("/assets", StaticFiles(directory=SPA_ASSETS_DIR, html=False, check_dir=False), name="spa-assets")
app.include_router(page_router)
app.include_router(auth_router)
app.include_router(fund_router)
app.include_router(ops_router)
app.include_router(api_router)  # M4:干净 REST(/api/valuation 等)
app.include_router(spa_router)  # M7:SPA client-side 路由 catch-all,必须在所有具体路由之后


@app.exception_handler(DecimalOverflowError)
async def decimal_overflow_handler(request: Request, exc: DecimalOverflowError):
    return JSONResponse(status_code=400, content={"detail": "数值超出可表示范围或精度"})


@app.exception_handler(InvalidOperation)
async def decimal_invalid_handler(request: Request, exc: InvalidOperation):
    # 算术阶段（buy_fund/sell_fund 里的乘除）直接抛出 InvalidOperation 时也按 400 处理
    return JSONResponse(status_code=400, content={"detail": "数值运算溢出或无效"})


@app.exception_handler(SchemaWriteError)
async def schema_write_handler(request: Request, exc: SchemaWriteError):
    # v1.10.18 T11:新写入不符合磁盘 schema(写入者构造错 / 越过入参契约的输入)—— fail-closed 拒写,
    # 消息只含字段路径不含原始值,按 409 透出而不是吞成 500(final_consistency P3-2)。
    logger.warning("schema 拒写 %s %s: %s", request.method, request.url.path, exc)
    return JSONResponse(status_code=409, content={"detail": f"写入被拒绝:{exc}"})


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.exception("未处理异常 %s %s", request.method, request.url.path)
    return JSONResponse(status_code=500, content={"detail": "服务器内部错误，请稍后重试"})
