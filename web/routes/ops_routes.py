"""运维入口路由:CSV 导出 / 备份 / 恢复 / 内部定时刷新。

所有 GET 类(导出 / 备份下载 / 列出版本)走 verify_session;
所有写类(恢复)还需 verify_csrf,且写审计日志。
备份下载 / 恢复另加 require_write_role:整库 zip 含全量业务数据,read_only 一律 403
(v1.9.40 UI-SEC;逐表 CSV 导出维持只读账号可用,与旧行为一致)。
例外:/internal/refresh 无 session(cron 无法登录)→ 靠「仅回环对端」守门,
响应零业务数据,详见端点 docstring。其逐账户刷新另以 `refresh_owner` 供官净写后通知(W6)复用。
"""
import logging
from urllib.parse import quote, unquote

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

from core.user_store import UserStore, iter_user_stores
from web.audit import audit
from web.auth import (
    ROLE_ADMIN,
    ROLE_USER,
    _role_for_user,
    current_user_store,
    require_write_role,
    verify_csrf,
    verify_session,
    verify_session_role,
)
from web.cache_only import CacheOnlyMiss, cache_only_reads
from web.services import page_refresh
from web.services.audit_log_service import read_audit_page
from web.services.export_service import (
    export_funds_csv,
    export_portfolio_history_csv,
    export_positions_csv,
    export_transactions_csv,
)
from web.services.monitor_service import accept_monitor_age, get_monitor_result
from web.services.api_service import get_dashboard_payload, get_valuation_payload
from web.services.system_fund_scope import SystemFundScopeError, filter_writable_owner_stores
from web.services.ops_service import (
    MAX_UPLOAD_BYTES,
    build_backup_zip,
    restore_from_uploaded_bytes,
)


logger = logging.getLogger(__name__)

router = APIRouter()


def _csv_response(filename: str, data: bytes) -> StreamingResponse:
    """中文文件名按 RFC 5987 编码,旧浏览器兼容 fallback 用 ASCII。"""
    safe = quote(filename)
    headers = {
        "Content-Disposition": f"attachment; filename=\"{filename}\"; filename*=UTF-8''{safe}",
        "Content-Type": "text/csv; charset=utf-8",
        "Cache-Control": "no-store",
    }
    return StreamingResponse(iter([data]), media_type="text/csv; charset=utf-8", headers=headers)


def _zip_response(filename: str, data: bytes) -> StreamingResponse:
    safe = quote(filename)
    headers = {
        "Content-Disposition": f"attachment; filename=\"{filename}\"; filename*=UTF-8''{safe}",
        "Content-Type": "application/zip",
        "Cache-Control": "no-store",
    }
    return StreamingResponse(iter([data]), media_type="application/zip", headers=headers)


# ─── audit log(只读,v1.6.44 安全中心)────────────────────────────────────

@router.get("/api/audit/log")
def audit_log(
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    user: str = Depends(verify_session),
    role: str = Depends(verify_session_role),
):
    """操作审计日志分页(新→旧)。只读,无需 CSRF;数据本身就是本系统自己写的审计行。

    v1.9.0 多用户:按 session 用户过滤,只看自己的行(details 可能带基金代码/交易信息,
    跨用户即泄漏);admin 额外可见账号管理/登录类白名单事件,不含他人资产操作。"""
    return read_audit_page(offset=offset, limit=limit, username=user,
                           include_account_events=(role == ROLE_ADMIN))


# ─── export ────────────────────────────────────────────────────────────────

@router.get("/api/export/positions.csv")
def export_positions(user: str = Depends(verify_session), store: UserStore = Depends(current_user_store)):
    fname, data = export_positions_csv(store=store)
    return _csv_response(fname, data)


@router.get("/api/export/funds.csv")
def export_funds(user: str = Depends(verify_session), store: UserStore = Depends(current_user_store)):
    fname, data = export_funds_csv(store=store)
    return _csv_response(fname, data)


@router.get("/api/export/transactions.csv")
def export_transactions(user: str = Depends(verify_session), store: UserStore = Depends(current_user_store)):
    fname, data = export_transactions_csv(store=store)
    return _csv_response(fname, data)


@router.get("/api/export/portfolio-history.csv")
def export_portfolio_history(user: str = Depends(verify_session), store: UserStore = Depends(current_user_store)):
    fname, data = export_portfolio_history_csv(store=store)
    return _csv_response(fname, data)


# ─── backup ────────────────────────────────────────────────────────────────

@router.get("/api/backup/download")
def backup_download(request: Request, user: str = Depends(verify_session),
                    store: UserStore = Depends(current_user_store),
                    _role: str = Depends(require_write_role)):
    """整库备份 zip 下载 —— **admin / user 才可以**,read_only 403。

    v1.9.40 UI-SEC:这是 GET,不经 `verify_csrf` 的只读拦截,原先只要有 session 就能
    整包拖走 owner 目录的 funds/history/cache。备份内容与 owner 绑定关系不变
    (`current_user_store` 仍是唯一取数入口),这里只收紧「谁能拿」。
    """
    try:
        fname, data = build_backup_zip(store=store)
    except HTTPException as e:
        audit(user, "backup_download", {"error": e.detail}, request=request, ok=False)
        raise
    audit(user, "backup_download", {"filename": fname, "size": len(data)}, request=request)
    return _zip_response(fname, data)


def _restore_and_audit(user: str, filename: str, raw: bytes, store: UserStore, request: Request) -> dict:
    """在工作线程里完成恢复与审计。

    恢复要等资金文件锁、写盘并回读，放在事件循环里会让整站跟着停。审计与恢复放在同一段同步代码里:
    请求协程中途被取消时，已经开始的恢复照样做完并留下一条审计，不会只做一半，也不会有结果却没有记录。
    """
    details = {"filename": filename, "size": len(raw)}
    try:
        result = restore_from_uploaded_bytes(filename, raw, store=store)
    except HTTPException as e:
        audit(user, "backup_upload", {**details, "error": e.detail}, request=request, ok=False)
        raise
    except Exception as e:
        audit(user, "backup_upload", {**details, "error": f"{type(e).__name__}: {e}"}, request=request, ok=False)
        raise
    audit(user, "backup_upload", {**details, "fund_count": result.get("fund_count")}, request=request)
    return result


@router.post("/api/backup/upload")
async def backup_upload(
    request: Request,
    user: str = Depends(verify_session),
    store: UserStore = Depends(current_user_store),
    _: None = Depends(verify_csrf),
    _role: str = Depends(require_write_role),
):
    """接收用户上传的本地备份(zip 或裸 funds.json),验证后写入。

    上传走 raw body(application/octet-stream)而非 multipart:
    - Starlette 的 multipart 解析器(File/UploadFile)在依赖解析阶段就会把
      整个 body spool 到磁盘 / 内存,size 限制即便写在 handler 体内也已晚一步;
      未授权或巨大上传仍能耗资源。
    - 改成 raw body 后,body 字节直到我们调用 request.stream() 才被读取。
      verify_session / verify_csrf 已先跑过,未授权请求在 0 字节代价下被 403/403。
    - Content-Length 早判 + 流式累计 abort 双保险:挡声明就超大的请求,以及
      Content-Length 缺失 / 谎报实际更大的(chunked transfer)。

    filename 通过 X-Filename 头传(URL-encoded 兼容中文),服务端只用作审计标签,
    实际格式判定走 magic bytes(_extract_funds_json_from_zip / 裸 JSON 解析)。
    """
    raw_filename = request.headers.get("x-filename", "uploaded.bin")
    try:
        filename = unquote(raw_filename) or "uploaded.bin"
    except Exception:
        filename = "uploaded.bin"

    # 1. Content-Length 早判 — 在读 body 前就拒掉声明超大的上传
    cl_header = request.headers.get("content-length")
    if cl_header is not None:
        try:
            cl_int = int(cl_header)
        except ValueError:
            audit(
                user, "backup_upload",
                {"filename": filename, "error": "invalid_content_length", "value": cl_header},
                request=request, ok=False,
            )
            raise HTTPException(status_code=400, detail="无效的 Content-Length")
        if cl_int > MAX_UPLOAD_BYTES:
            audit(
                user, "backup_upload",
                {"filename": filename, "error": "too_large", "declared": cl_int, "limit": MAX_UPLOAD_BYTES},
                request=request, ok=False,
            )
            raise HTTPException(
                status_code=413,
                detail=f"上传文件过大(声明 {cl_int} 字节,上限 {MAX_UPLOAD_BYTES})",
            )

    # 2. 流式读 + 累计 abort — 挡 Content-Length 缺失 / 撒谎 / chunked transfer
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        total += len(chunk)
        if total > MAX_UPLOAD_BYTES:
            audit(
                user, "backup_upload",
                {"filename": filename, "error": "too_large_streaming", "received": total, "limit": MAX_UPLOAD_BYTES},
                request=request, ok=False,
            )
            raise HTTPException(
                status_code=413,
                detail=f"上传文件过大(读到 {total} 字节即超过上限 {MAX_UPLOAD_BYTES})",
            )
        chunks.append(chunk)
    raw = b"".join(chunks)

    # 3. 恢复是同步阻塞操作(等资金文件锁、写盘、回读)，交给工作线程，等锁期间其它请求照常响应。
    #    同账户仍由原文件锁串行；取消请求协程不会丢下已开始的线程，也不会再恢复一次。
    return await run_in_threadpool(_restore_and_audit, user, filename, raw, store, request)


# ─── 内部定时刷新入口(v1.8.18 方案A)─────────────────────────────────────

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})


def _client_is_loopback(request: Request) -> bool:
    """请求方是否本机回环。prod 拓扑(2026-07-07 实核):nginx(:8765 TLS,追加式
    $proxy_add_x_forwarded_for)→ uvicorn(127.0.0.1:8766,--proxy-headers
    --forwarded-allow-ips 127.0.0.1,v0.47)。uvicorn ≥0.30 解析 XFF 链从右往左取
    第一个不可信 IP → 外部伪造 XFF:127.0.0.1 会被 nginx 追加真实 IP 而解析回攻击者
    地址,守门不可绕。cron 走 http://127.0.0.1:8766 直连(无 XFF 语义,恒回环);
    nginx 侧另有 location /internal/ 404 兜底(纵深防御,外网根本到不了本端点)。
    ☠ 若把 --forwarded-allow-ips 放宽到非回环网段,此守门随之松动,需重新评估。"""
    client = request.client
    return client is not None and client.host in _LOOPBACK_HOSTS


def _prebuild_dashboard(store: UserStore, monitor_data: dict, role: str) -> bool:
    """复用本轮 monitor，在纯缓存模式下构建并发布带事实证明的首页快照。"""
    source = page_refresh.source_token(store)
    variant = "admin" if role == ROLE_ADMIN else "nonadmin"
    with cache_only_reads(), accept_monitor_age(
        page_refresh.RETURNS_MONITOR_MAX_AGE_SECONDS,
    ):
        built = page_refresh.build_dashboard_page(
            store,
            lambda quote_meta: get_dashboard_payload(
                store=store,
                viewer_role=role,
                _monitor_data=monitor_data,
                _quote_meta=quote_meta,
            ),
        )
    built.market_version = page_refresh.market_version(monitor_data.get("quote_snapshot"),
                                                       monitor_data.get("_cycle_inputs"))
    return page_refresh.PAGES.publish_dashboard(
        store, built, source=source, variant=variant,
    )


def _capture_display_evidence(store: UserStore, monitor_data: dict) -> None:
    """复用已完成的 monitor 做展示投影；缺缓存时直接放弃，不允许附属任务出网。"""
    with cache_only_reads(), accept_monitor_age(
        page_refresh.RETURNS_MONITOR_MAX_AGE_SECONDS,
    ):
        get_valuation_payload(store=store, _monitor_data=monitor_data)


# 日志前缀:cron 定时刷新与官净写后通知(W6)共用下面三段逐账户逻辑,日志按来源区分。
_REFRESH_LABEL = "internal refresh"
_NOTIFY_LABEL = "官净写后刷新"


def _evidence_owner_names(all_stores, label: str) -> set:
    """可形成展示证据的 owner 名单。认证边界不可证明时返回空集:仍刷新各数据目录的常规行情,
    但禁止形成全系统展示证据，避免把 read_only 或无效账号纳入共享范围。"""
    try:
        return {store.username for store in filter_writable_owner_stores(all_stores)}
    except SystemFundScopeError:
        logger.exception("%s 认证作用域不可用，跳过展示证据采集", label)
        return set()


def _prebuild_owner_page(store: UserStore, monitor_data: dict, label: str) -> None:
    """复用刚完成的 monitor 为一个可写 owner 预建首页，失败时退回只采展示证据。

    纯缓存模式，禁止补抓行情/NAV。预建是附属任务：monitor 已完成，这里任何异常只记日志、不向上抛,
    不把这个用户计为失败。"""
    try:
        role = _role_for_user(store.username)
        if role not in {ROLE_ADMIN, ROLE_USER} or not any(
            owner.username == store.username
            for owner in filter_writable_owner_stores([store])
        ):
            logger.warning(
                "%s 账号已非可写 owner，跳过展示证据(user=%s)",
                label, store.username,
            )
            return
    except Exception:
        # 认证表损坏、账号删除或角色变化时 fail-closed；这不是首页预建失败，
        # 不能绕过 owner 边界直接执行 valuation 兜底。
        logger.exception(
            "%s 账号权限复核失败，跳过展示证据(user=%s)",
            label, store.username,
        )
        return
    try:
        published = _prebuild_dashboard(store, monitor_data, role)
        if not published:
            logger.info("%s 首页预建未发布(user=%s)", label, store.username)
    except Exception as exc:
        # 首页首验 monitor view 就可能因版本漂移抛 StaleBuild，此时 valuation 尚未
        # 执行；其它预建失败同样尝试保留无人访问时的展示证据。兜底仍是纯缓存投影，
        # 不因附属任务补抓网络，也不改变已成功的 monitor 计数。
        # v1.12.18：StaleBuild 是一致性守门的预期结果（其他账户页面刚改写了共有基金的
        # 缓存分片），与缓存未命中同记 INFO；只有其余异常才是真失败，记 ERROR 带堆栈。
        if isinstance(exc, CacheOnlyMiss):
            logger.info("%s 首页预建缓存未命中(user=%s)", label, store.username)
        elif isinstance(exc, page_refresh.StaleBuild):
            logger.info("%s 首页预建遇共享缓存更新，留待下次访问或下一轮(user=%s)",
                        label, store.username)
        else:
            logger.exception("%s 首页预建失败(user=%s)", label, store.username)
        try:
            _capture_display_evidence(store, monitor_data)
        except Exception:
            logger.exception("%s 展示证据采集失败(user=%s)", label, store.username)


def refresh_owner(owner: str) -> bool:
    """单账户刷新(官净写后通知 W6 复用，由 web.main 注入 `web.services.official_notify`)。

    与 `/internal/refresh` 逐账户循环同一段工作:monitor 结果 + 可写 owner 的首页预建(失败退回展示证据)。
    账户目录已不存在返回 False(调用方计为跳过);monitor 失败照常向上抛，由调用方记日志与计数。
    预建经 `PAGES.publish_dashboard` 的来源 token 与盘上身份守门，构建期间资金或官净又变就不发布，旧结果盖不住新事实。
    """
    all_stores = iter_user_stores()
    store = next((s for s in all_stores if s.username == owner), None)
    if store is None:
        return False
    evidence_owners = _evidence_owner_names(all_stores, _NOTIFY_LABEL)
    data = get_monitor_result(store=store)
    if owner in evidence_owners and isinstance(store, UserStore):
        _prebuild_owner_page(store, data, _NOTIFY_LABEL)
    return True


@router.get("/internal/refresh")
def internal_refresh(request: Request):
    """localhost-only 刷新触发器:等效一次页面访问(单飞 + 5s 结果缓存 READ_CACHE_TTL
    吸收重复 poke)。

    给 prod cron 在关键时点 poke(美股收盘 04:02/05:02、A股收盘 15:05、港股收盘 16:20、
    官净披露窗 19:05-23:05),修访问驱动设计在无人时段的盲区 —— 凌晨美股尾盘从不被任何刷新捕捉,
    same-day 槽冻在午夜值(2026-07-07 实证:016452 槽 +0.18 vs 官方 +1.21,-1.03pp)。
    无 session 鉴权(cron 无法登录)→ 靠回环守门;响应只回状态/是否命中缓存/耗时,
    不带任何持仓、行情、基金数据。调用方:scripts/prod_scheduled_refresh.sh。
    """
    if not _client_is_loopback(request):
        raise HTTPException(status_code=403, detail="仅限本机调用")
    # v1.9.0 多用户:遍历全部用户逐个刷新(不活跃用户的估值槽/结算也要在关键时点落);
    # 单用户失败不拖垮整轮(其余用户照常刷新)。响应仍零业务数据(只回汇总计数)。
    # 2026-09(总分支 ①):只有全部用户成功才回 200;部分失败回 500 + status=partial,
    # 全失败 503 —— cron 包装按 HTTP 码记 FAIL,部分失败不再被 200 掩盖。
    all_stores = iter_user_stores()
    evidence_owners = _evidence_owner_names(all_stores, _REFRESH_LABEL)
    if not all_stores:
        # v1.10.18 T57(Review P1):legacy 全局入口已收口 —— 没有任何用户目录(空安装 / 迁移前)
        # 就没有可刷新的持仓,直接回明确的空状态;不再无参调用业务服务(那会 TypeError → 503)。
        return {"status": "ok", "users": 0, "refreshed": 0, "failed": 0, "cached": 0,
                "server_elapsed_ms": 0.0}
    ok_n = 0
    cached_n = 0
    elapsed_total = 0.0
    for s in all_stores:
        try:
            data = get_monitor_result(store=s)
        except Exception:
            logger.exception("internal refresh 刷新失败(user=%s)", s.username)
            continue
        ok_n += 1
        cached_n += 1 if data.get("cached") else 0
        elapsed_total += float(data.get("server_elapsed_ms") or 0)
        # 复用刚完成的 monitor 构建首页快照，纯缓存模式禁止补抓行情/NAV。admin 大账户也
        # 保持逐账户串行，避免与下一账户 monitor 并发争 2 vCPU。预建是附属任务：行情刷新
        # 已完成，异常只记日志，不把这个用户计为失败。
        if s.username in evidence_owners and isinstance(s, UserStore):
            _prebuild_owner_page(s, data, _REFRESH_LABEL)
    if ok_n == 0:
        raise HTTPException(status_code=503, detail="刷新失败")
    summary = {
        "status": "ok" if ok_n == len(all_stores) else "partial",
        "users": len(all_stores),
        "refreshed": ok_n,
        "failed": len(all_stores) - ok_n,
        "cached": cached_n,
        "server_elapsed_ms": round(elapsed_total, 1),
    }
    if summary["failed"]:
        return JSONResponse(status_code=500, content=summary)
    return summary
