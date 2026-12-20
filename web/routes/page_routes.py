import os
import subprocess
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse

from core import config as _core_config
from web.auth import is_logged_in
from web.services import official_status

STATIC_CACHE = "no-cache, no-store, must-revalidate"

router = APIRouter()


def _resolve_version() -> str:
    """v1.6.30:解析当前线上版本字符串,供 /healthz 暴露(线上排查 / 部署后校验)。

    来源优先级(整体 try/except 包好,任何异常一律回落 'unknown',
    绝不让 /healthz 因取版本失败而 500):
      1. 环境变量 FC_VERSION(部署时显式注入,最稳)
      2. git describe --tags --always(subprocess,cwd=仓库根,带超时)
      3. 都拿不到 → 'unknown'
    返回值保证为非空 str(契约:/healthz 的 version 字段)。"""
    try:
        env = os.environ.get("FC_VERSION", "").strip()
        if env:
            return env
        # 仓库根 = 本文件(web/routes/page_routes.py)向上三层
        repo_root = Path(__file__).resolve().parents[2]
        out = subprocess.run(
            ["git", "describe", "--tags", "--always"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        desc = out.stdout.strip()
        if out.returncode == 0 and desc:
            return desc
    except Exception:
        # 无法从 Git 读取版本时，使用下方的默认值。
        pass
    return "unknown"


# 模块级求值一次并缓存:进程生命周期内版本不变,避免每次探活都 fork git
_FC_VERSION = _resolve_version()
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
# v0.6.4 M6:Vite+React SPA(估值台)构建产物。本地 `npm run build` 产出 frontend/dist
# dist 由部署步骤生成或复制，SPA 挂在根路径。
# dist 缺失时 / 返回 503;旧 /lab 书签由 SPA catch-all + 前端 `path="*"` 兜回根路径。
SPA_DIR = Path(__file__).resolve().parent.parent.parent / "frontend" / "dist"
SPA_INDEX = SPA_DIR / "index.html"

# v1.6.34 #8 → v1.9.23 R10:readiness 检查的数据路径锚点**从 core.config.DATA_DIR
# 动态派生**,不再自算 `__file__/../data` —— R9 已把 auth / audit / snapshot 三处重复
# 根定义收敛,这里是最后一个漏网的(测试把可写根整体重定向到临时目录时,readyz 仍
# 探真实仓库 data/,「全部数据路径同一个根」的不变量被打破)。core.config 早在 web
# 装配期就已被 import,这里引用模块属性零新增副作用;/readyz 的红线不变:只
# stat / os.access,不 parse JSON(不碰 FUNDS_LOCK)、不抓行情、不刷新缓存。


def _data_dir() -> Path:
    return Path(_core_config.DATA_DIR)


@router.get("/healthz")
def healthz():
    """liveness 探活:无需认证,只验证进程存活 + 路由可达,不触发任何后端依赖。
    供 systemd / nginx / k8s liveness probe 使用 —— 进程没死 = 200。
    v1.6.30:额外带 version(模块级缓存、非空 str),部署后校验与线上排查用。
    v1.6.34 #8:readiness 语义(SPA dist + 数据文件 + 写权限)拆到 /readyz,此端点保持纯 liveness。"""
    return {"status": "ok", "version": _FC_VERSION}


@router.get("/readyz")
def readyz():
    """readiness 探活:无需认证,供部署后健康校验 / k8s readiness probe 使用。

    与 /healthz(liveness)区分:liveness 只看进程活着没,readiness 看「能不能服务请求」。
    分级:
    - **critical**(503 fail):SPA dist 缺/空(前端整个不可用)、data/ 不可写
      (写不了交易记录与审计日志)。deploy 应回滚。
    - **warning**(200 degraded):funds.json 缺/空(load_funds 会 fallback {} —
      空仓首装路径,app 仍可用)。可见告警但不阻 deploy。
      官净流写权没接管(`FC_OFFICIAL_STREAM=1` 启动失败 / 线程退出;P1-1)同级:官净、入账账本、到期结算与误差配对
      不会更新，页面仍可服务。
      (2026-10 起再平衡 policy 文件已随算法层一并删除,不再参与 readiness。)

    红线:本端点必须快(<100ms),只 os.access + Path.is_file + stat().st_size,
    绝不 parse JSON(避开 FUNDS_LOCK 锁竞争)、绝不抓行情、绝不刷新缓存。
    妥协:损坏的 funds.json(size>0 但 JSON 不合法)在此端点报 ok —— core/config.py
    的 load_json_file 有 fallback 兜底业务不挂,运维需通过 funds.json 备份机制
    与持仓覆盖率独立监控。

    v1.6.34 #8:修已删旧 Windows 部署脚本自承的坑 —— 旧 /healthz 不看 dist/数据文件,
    上传失败仍 200 → 误报部署成功(前端 dist 空/残)。改用 /readyz 探测可发现该故障。
    v1.6.34 codex 轮1 P1 #1/#2:funds.json 与 policy 缺失从 critical 降到 warning,
    防误判空仓首装 / 旧服务器未手工部署 policy 的合法状态。
    """
    checks: dict[str, dict[str, str | int]] = {}
    critical_fail = False
    warning = False
    # R10:每次调用现算(核对 core.config.DATA_DIR 当前值),不冻结在 import 期
    data_dir = _data_dir()
    funds_json = data_dir / "funds.json"

    # ① SPA dist/index.html:critical(缺则前端整个不可用,deploy 不能算成功)
    try:
        if SPA_INDEX.is_file() and SPA_INDEX.stat().st_size > 0:
            checks["spa"] = {"status": "ok", "path": str(SPA_INDEX)}
        else:
            checks["spa"] = {"status": "fail", "path": str(SPA_INDEX), "reason": "missing or empty"}
            critical_fail = True
    except OSError as e:
        checks["spa"] = {"status": "fail", "path": str(SPA_INDEX), "reason": f"stat error: {e}"}
        critical_fail = True

    # ② 持仓文件:warning(degraded)— v1.6.34 codex 轮1 P1 #1 弱化。
    # v1.9.0 多用户:优先查 data/users/*/funds.json(任一存在且非空 → ok,报用户数);
    # 全无则回查 legacy data/funds.json(迁移前旧布局)。缺失/空只算 degraded
    # (空仓首装 / 刚建号未存仓都是合法态),不阻 deploy。
    # 红线:仍**不 parse JSON**(避开锁竞争),代价是损坏 JSON 在 readyz 报 ok —
    # tradeoff 接受,app 层 load_json_file 有 fallback 兜底,业务不挂(轮1 P2 #3 已知妥协)。
    try:
        user_funds = sorted((data_dir / "users").glob("*/funds.json"))
        ok_users = [
            p for p in user_funds
            if p.is_file() and os.access(p, os.R_OK) and p.stat().st_size > 0
        ]
        if ok_users:
            checks["funds_json"] = {
                "status": "ok",
                "path": str(data_dir / "users"),
                "users": len(ok_users),
            }
        elif funds_json.is_file() and os.access(funds_json, os.R_OK) and funds_json.stat().st_size > 0:
            # legacy 单用户布局(尚未迁移)
            checks["funds_json"] = {"status": "ok", "path": str(funds_json), "layout": "legacy"}
        else:
            checks["funds_json"] = {
                "status": "warning",
                "path": str(data_dir / "users"),
                "reason": "missing user funds.json (empty install / pre-first-save; load_funds returns [] fallback)",
            }
            warning = True
    except OSError as e:
        checks["funds_json"] = {"status": "warning", "path": str(funds_json), "reason": f"stat error: {e}"}
        warning = True

    # ③ data/ 可写:critical(不能写就发不了交易记录 / 审计日志)
    try:
        if data_dir.is_dir() and os.access(data_dir, os.W_OK):
            checks["data_writable"] = {"status": "ok", "path": str(data_dir)}
        else:
            checks["data_writable"] = {"status": "fail", "path": str(data_dir), "reason": "not writable"}
            critical_fail = True
    except OSError as e:
        checks["data_writable"] = {"status": "fail", "path": str(data_dir), "reason": f"stat error: {e}"}
        critical_fail = True

    # ④ 官净流接管(P1-1):warning(degraded)。写权模式没接管 = 官净 / 入账账本 / 到期结算 / 误差配对不会更新,
    # 但页面与交易记录仍可服务，不阻 deploy(HTTP 语义不变)。只读启动记录与线程存活，不取官净流的锁。
    try:
        checks["official_stream"] = official_status.readiness_check()
    except Exception as e:  # noqa: BLE001 — 检查项自身出错不能让 /readyz 500
        checks["official_stream"] = {"status": "warning", "reason": f"check error: {type(e).__name__}"}
    if checks["official_stream"].get("status") != "ok":
        warning = True

    if critical_fail:
        status = "fail"
        http_code = 503
    elif warning:
        status = "degraded"
        http_code = 200
    else:
        status = "ok"
        http_code = 200

    body = {"status": status, "checks": checks, "version": _FC_VERSION}
    # FastAPI 直接 return dict 默认 200;非 200 用 JSONResponse 显式指定 status_code
    if http_code == 200:
        return body
    return JSONResponse(content=body, status_code=http_code)


@router.get("/")
def get_index(request: Request):
    # M7:/ 切到 SPA。未登录返登录页(200,同页表单);已登录返 SPA 入口。
    if not is_logged_in(request):
        return FileResponse(STATIC_DIR / "login.html")
    return _spa_index_or_503()


@router.get("/login")
def get_login_page():
    return FileResponse(STATIC_DIR / "login.html")


def _spa_index_or_503():
    """SPA 入口 HTML:dist 未构建返 503 提示。入口不缓存(hash 化 /assets/* 自带长缓存)。"""
    if not SPA_INDEX.is_file():
        return PlainTextResponse(
            "SPA 尚未构建:在 frontend/ 跑 `npm run build`,或部署时 rsync frontend/dist。",
            status_code=503,
        )
    return FileResponse(SPA_INDEX, headers={"Cache-Control": STATIC_CACHE})


# PWA / 浏览器静态:manifest + 图标在 dist 根(vite public/ 产出)。必须在 catch-all 之前显式
# 服务,否则被 SPA catch-all 吞成 index.html。公开静态(不验 session):登录页 / PWA 安装前也要取。
_PWA_STATIC = {
    "manifest.webmanifest": "application/manifest+json",
    "icon.svg": "image/svg+xml",
    "icon-maskable.svg": "image/svg+xml",
    "icon-192.png": "image/png",
    "icon-512.png": "image/png",
}


_PWA_ICON_ALIASES = {
    "favicon.ico": "icon.svg",
    "apple-touch-icon.png": "icon-192.png",
    "apple-touch-icon-precomposed.png": "icon-192.png",
}


@router.get("/favicon.ico")
@router.get("/apple-touch-icon.png")
@router.get("/apple-touch-icon-precomposed.png")
@router.get("/manifest.webmanifest")
@router.get("/icon.svg")
@router.get("/icon-maskable.svg")
@router.get("/icon-192.png")
@router.get("/icon-512.png")
def get_pwa_static(request: Request):
    name = request.url.path.lstrip("/")
    # 默认图标路径复用公开资源，不进入认证跳转或额外重定向。
    name = _PWA_ICON_ALIASES.get(name, name)
    media = _PWA_STATIC.get(name)
    f = SPA_DIR / name
    if media is None or not f.is_file():
        raise HTTPException(status_code=404)
    return FileResponse(f, media_type=media, headers={"Cache-Control": "public, max-age=86400"})


# v1.1.0 ⑤ PWA:Service Worker 必须从根作用域提供(放 /assets 下作用域受限)。
# sw.js 来自 frontend/public(vite 复制到 dist 根)。公开、no-cache(让浏览器校验更新),
# 带 Service-Worker-Allowed: / 允许根作用域。dist 未构建时 404,不影响应用启动。
@router.get("/sw.js")
def get_service_worker():
    f = SPA_DIR / "sw.js"
    if not f.is_file():
        raise HTTPException(status_code=404)
    return FileResponse(
        f, media_type="application/javascript",
        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
    )


# M7:SPA client-side 路由 catch-all。main.py 在所有 /api 等具体路由之后 include,
# 兜底非 api/static/assets 的路径回 SPA index,支持深链刷新(如刷新 /portfolio)。
spa_router = APIRouter()


@spa_router.get("/{full_path:path}")
def spa_catch_all(full_path: str, request: Request):
    # api/static/assets 各有专门处理:未匹配的(含精确无尾斜杠,如 /api)返真 404,不吞成 SPA HTML。
    if full_path in ("api", "static", "assets") or full_path.startswith(("api/", "static/", "assets/")):
        raise HTTPException(status_code=404)
    if not is_logged_in(request):
        return RedirectResponse(url="/login", status_code=303)
    return _spa_index_or_503()
