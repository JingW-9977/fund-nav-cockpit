from fastapi import APIRouter, Depends, HTTPException, Request

from web.audit import audit
from core.user_store import UserStore
from web.auth import ROLE_ADMIN, current_user_store, verify_csrf, verify_session, verify_session_role
from web.schemas import (
    BatchDeletePayload, BatchUpdatePayload, BuyPayload, DcaRecordPayload, FundCreatePayload,
    FundUpdatePayload, MutualPendingCorrectionPayload, MutualPendingVoidPayload,
    ReorderPayload, RetryFailedBuyPayload, SellPayload,
)
from web.services import write_requests
from web.services import (
    batch_delete_funds_entry, batch_update_funds_entry, buy_fund_entry, check_dca_record_entry,
    correct_mutual_pending_entry, create_fund_entry, delete_fund_entry, get_buy_fee_payload, get_fund_detail,
    get_fund_history_payload, get_fund_holdings_payload, get_funds_payload, get_nav_chart_payload, reorder_funds,
    retry_failed_buy_entry, search_funds_payload, sell_fund_entry, update_fund_entry,
    void_dca_record_entry, void_mutual_pending_entry,
)


router = APIRouter()


def _request_key(request):
    """买卖请求的去重标识(请求头 `Idempotency-Key`,v1.14.3);没带返回 None。格式由 service 校验。"""
    headers = getattr(request, "headers", None)
    key = headers.get(write_requests.HEADER) if headers is not None else None
    return key if isinstance(key, str) else None


def _request_retry(request) -> bool:
    """客户端是否标明这个标识此前已经发过、结果未知(请求头 `Idempotency-Retry: 1`)。"""
    headers = getattr(request, "headers", None)
    return headers is not None and headers.get(write_requests.RETRY_HEADER) == "1"


@router.get("/api/funds")
def get_funds(user: str = Depends(verify_session), store: UserStore = Depends(current_user_store)):
    return get_funds_payload(store=store)


@router.get("/api/fund-search")
def fund_search(q: str = "", limit: int = 10, user: str = Depends(verify_session), offset: int = 0):
    """按关键字模糊搜基金,服务于"添加基金"补全场景。"""
    return search_funds_payload(q, limit=limit, offset=offset)


@router.get("/api/funds/{code}/holdings")
def get_holdings(code: str, user: str = Depends(verify_session)):
    """前十大持仓股票披露(季报口径)。"""
    return get_fund_holdings_payload(code)


@router.get("/api/funds/{code}/nav-history")
def get_nav_history(
    code: str, days: int = 90, official_date: str | None = None,
    official_nav: str | None = None, official_ljjz: str | None = None,
    user: str = Depends(verify_session),
):
    """复权总收益走势;官净身份用于核对并刷新旧历史缓存。"""
    return get_nav_chart_payload(
        code, days=days, official_date=official_date,
        official_nav=official_nav, official_ljjz=official_ljjz,
    )


@router.get("/api/funds/{code}")
def get_fund(code: str, user: str = Depends(verify_session), store: UserStore = Depends(current_user_store)):
    return get_fund_detail(code, store=store)


@router.post("/api/funds")
def create_fund(payload: FundCreatePayload, request: Request, user: str = Depends(verify_session),
                store: UserStore = Depends(current_user_store), _: None = Depends(verify_csrf)):
    # 失败路径也审计:HTTPException(400/404) 在 service 层抛出,原版 audit 在 result 之后,
    # 拒绝/校验失败会完全没痕迹,无法用 .fc_audit.log 复盘异常写入尝试。
    # v0.5.53:再补 except Exception 兜底,500 类异常(磁盘满 / IOError / KeyError 等)
    # 也写 ok=False 审计后再 raise,避免事后只看到 nginx 500 没有业务上下文。
    details = {"code": payload.code, "shares": payload.shares, "cost": payload.cost}
    try:
        result = create_fund_entry(payload, store=store)
    except HTTPException as e:
        audit(user, "create_fund", {**details, "error": e.detail}, request=request, ok=False)
        raise
    except Exception as e:
        audit(user, "create_fund", {**details, "error": f"{type(e).__name__}: {e}"}, request=request, ok=False)
        raise
    audit(user, "create_fund", details, request=request)
    return result


@router.post("/api/funds/reorder")
def reorder(payload: ReorderPayload, request: Request, user: str = Depends(verify_session),
            store: UserStore = Depends(current_user_store), _: None = Depends(verify_csrf)):
    """拖拽重排基金顺序(写 funds.json)。"""
    result = reorder_funds(payload.codes, store=store)
    audit(user, "reorder_funds", {"count": result.get("count")}, request=request)
    return result


@router.put("/api/funds/{code}")
def update_fund(code: str, payload: FundUpdatePayload, request: Request, user: str = Depends(verify_session),
                role: str = Depends(verify_session_role), store: UserStore = Depends(current_user_store),
                _: None = Depends(verify_csrf)):
    details = {"code": code, "fields": payload.model_dump(exclude_none=True, exclude={"expected_dca"})}
    try:
        # 手动锚 = 全局系统级设置(v1.9.0),仅 admin 角色可改;其余字段人人可改自己的
        result = update_fund_entry(code, payload, allow_anchor=(role == ROLE_ADMIN), store=store)
    except HTTPException as e:
        audit(user, "update_fund", {**details, "error": e.detail}, request=request, ok=False)
        raise
    except Exception as e:
        audit(user, "update_fund", {**details, "error": f"{type(e).__name__}: {e}"}, request=request, ok=False)
        raise
    audit(user, "update_fund", details, request=request)
    return result


@router.delete("/api/funds/{code}")
def delete_fund(code: str, request: Request, user: str = Depends(verify_session),
                store: UserStore = Depends(current_user_store), _: None = Depends(verify_csrf)):
    details = {"code": code}
    try:
        result = delete_fund_entry(code, store=store)
    except HTTPException as e:
        audit(user, "delete_fund", {**details, "error": e.detail}, request=request, ok=False)
        raise
    except Exception as e:
        audit(user, "delete_fund", {**details, "error": f"{type(e).__name__}: {e}"}, request=request, ok=False)
        raise
    audit(user, "delete_fund", details, request=request)
    return result


# v1.6.8 P1-5:批量删除 / 批量更新元信息。前端 useFundsActions bulkDelete/bulkMove
# 走单次 POST + partial 报告(succeeded/failed 列表),N <= 100 比逐条 DELETE/PUT 快,
# 失败信息也能聚到一处给 toast。audit 写一条汇总,不为每只 code 单独写一条(否则
# 100 只就是 100 条日志,审计噪音)。
@router.post("/api/funds/batch-delete")
def batch_delete_funds(
    payload: BatchDeletePayload, request: Request, user: str = Depends(verify_session),
    store: UserStore = Depends(current_user_store), _: None = Depends(verify_csrf),
):
    try:
        result = batch_delete_funds_entry(payload.codes, store=store, expected_revision=payload.expected_revision)
    except HTTPException as exc:
        audit(user, "batch_delete_funds", {"total": len(payload.codes), "status": exc.status_code,
              "error": exc.detail}, request=request, ok=False)
        raise
    audit(
        user, "batch_delete_funds",
        {
            "total": result["total"], "succeeded_count": result["succeeded_count"],
            "failed_count": result["failed_count"],
            "failed_codes": [f["code"] for f in result["failed"]],
        },
        request=request, ok=result["ok"],
    )
    return result


@router.post("/api/funds/batch-update")
def batch_update_funds(
    payload: BatchUpdatePayload, request: Request, user: str = Depends(verify_session),
    store: UserStore = Depends(current_user_store), _: None = Depends(verify_csrf),
):
    try:
        result = batch_update_funds_entry(payload.codes, group=payload.group, store=store,
                                          expected_revision=payload.expected_revision)
    except HTTPException as exc:
        audit(user, "batch_update_funds", {"total": len(payload.codes), "status": exc.status_code,
              "error": exc.detail}, request=request, ok=False)
        raise
    audit(
        user, "batch_update_funds",
        {
            "total": result["total"], "succeeded_count": result["succeeded_count"],
            "failed_count": result["failed_count"],
            "failed_codes": [f["code"] for f in result["failed"]],
            "group": payload.group,
        },
        request=request, ok=result["ok"],
    )
    return result


@router.get("/api/funds/{code}/buy-fee")
def get_buy_fee(code: str, user: str = Depends(verify_session), store: UserStore = Depends(current_user_store)):
    '买入弹窗默认申购费率。'
    return get_buy_fee_payload(code, store=store)


@router.post("/api/funds/{code}/buy")
def buy_position(code: str, payload: BuyPayload, request: Request, user: str = Depends(verify_session),
                 store: UserStore = Depends(current_user_store), _: None = Depends(verify_csrf)):
    # v1.8.5:amount 进审计(pending 买入模式 shares/nav 为 None,金额是该笔唯一可追溯入参)。
    payload = payload.for_fund(code)
    details = {"code": code, "shares": payload.shares, "nav": payload.nav, "amount": payload.amount}
    try:
        result = buy_fund_entry(code, payload, store=store, request_key=_request_key(request),
                                request_retry=_request_retry(request))
    except HTTPException as e:
        audit(user, "buy", {**details, "error": e.detail}, request=request, ok=False)
        raise
    except Exception as e:
        audit(user, "buy", {**details, "error": f"{type(e).__name__}: {e}"}, request=request, ok=False)
        raise
    # v1.12.26:实际采用的申购费率与来源(explicit / cmb_discount / fallback)一并进审计;
    # v1.14.3:同一标识的重试没有新写入,审计标 replayed
    audit(user, "buy", {**details, "fee_rate": result.get("fee_rate"), "fee_basis": result.get("fee_basis"),
                        **({"replayed": True} if result.get("replayed") else {})},
          request=request)
    return result


@router.post("/api/funds/{code}/sell")
def sell_position(code: str, payload: SellPayload, request: Request, user: str = Depends(verify_session),
                  store: UserStore = Depends(current_user_store), _: None = Depends(verify_csrf)):
    payload = payload.for_fund(code)
    details = {"code": code, "shares": payload.shares, "percent": payload.percent, "all": payload.all, "nav": payload.nav}
    try:
        result = sell_fund_entry(code, payload, store=store, request_key=_request_key(request),
                                 request_retry=_request_retry(request))
    except HTTPException as e:
        audit(user, "sell", {**details, "error": e.detail}, request=request, ok=False)
        raise
    except Exception as e:
        audit(user, "sell", {**details, "error": f"{type(e).__name__}: {e}"}, request=request, ok=False)
        raise
    # 实际锁定的赎回费率、依据与先进先出批次明细进审计;批次明细只进审计、不入 funds.json,也不回给前端。
    fee_lots = result.pop("fee_lots", None)
    audit(user, "sell", {**details, "pnl": result.get("pnl"), "fee_rate": result.get("fee_rate"),
                         "fee_basis": result.get("fee_basis"), "fee_lots": fee_lots,
                         **({"replayed": True} if result.get("replayed") else {})}, request=request)
    return result


@router.get("/api/funds/{code}/history")
def get_fund_history(code: str, user: str = Depends(verify_session), store: UserStore = Depends(current_user_store)):
    return get_fund_history_payload(code, store=store)


# v1.15.3(11-10 审查 P2):定投自动记账的核对与更正 —— 与券商流水对过标「已核对」;那天实际没扣款时撤销。
@router.post("/api/funds/{code}/dca-records/check")
def check_dca_record(code: str, payload: DcaRecordPayload, request: Request, user: str = Depends(verify_session),
                     store: UserStore = Depends(current_user_store), _: None = Depends(verify_csrf)):
    try:
        result = check_dca_record_entry(code, payload, store=store)
    except HTTPException as e:
        audit(user, "dca_check", {"code": code, "date": payload.date, "error": e.detail}, request=request, ok=False)
        raise
    audit(user, "dca_check", {"code": code, "date": payload.date, "checked": result["checked"]}, request=request)
    return result


@router.post("/api/funds/{code}/dca-records/void")
def void_dca_record(code: str, payload: DcaRecordPayload, request: Request, user: str = Depends(verify_session),
                    store: UserStore = Depends(current_user_store), _: None = Depends(verify_csrf)):
    try:
        result = void_dca_record_entry(code, payload, store=store)
    except HTTPException as e:
        audit(user, "dca_void", {"code": code, "date": payload.date, "error": e.detail}, request=request, ok=False)
        raise
    audit(user, "dca_void", {"code": code, "date": payload.date, "kind": result["kind"],
                             "shares": result["shares"], "cost": result["cost"]}, request=request)
    return result


@router.post("/api/funds/{code}/mutual-pending/void")
def void_mutual_pending(code: str, payload: MutualPendingVoidPayload, request: Request,
                        user: str = Depends(verify_session), store: UserStore = Depends(current_user_store),
                        _: None = Depends(verify_csrf)):
    details = {"code": code, "void_id": payload.void_id, "mode": payload.mode}
    try:
        result = void_mutual_pending_entry(code, payload, store)
    except HTTPException as exc:
        audit(user, "void_mutual_pending", {**details, "error": exc.detail}, request=request, ok=False)
        raise
    except Exception as exc:
        audit(user, "void_mutual_pending", {**details, "error": type(exc).__name__}, request=request, ok=False)
        raise
    audit(user, "void_mutual_pending", {**details, "date": result["date"], "type": result["type"]}, request=request)
    return result


@router.post("/api/funds/{code}/mutual-pending/correct")
def correct_mutual_pending(code: str, payload: MutualPendingCorrectionPayload, request: Request,
                           user: str = Depends(verify_session), store: UserStore = Depends(current_user_store),
                           _: None = Depends(verify_csrf)):
    details = {"code": code, **payload.model_dump(mode="json", exclude_none=True)}
    try:
        result = correct_mutual_pending_entry(code, payload, store)
    except HTTPException as exc:
        audit(user, "correct_mutual_pending", {**details, "error": exc.detail}, request=request, ok=False)
        raise
    except Exception as exc:
        audit(user, "correct_mutual_pending", {**details, "error": type(exc).__name__}, request=request, ok=False)
        raise
    audit(user, "correct_mutual_pending", {**details, "original_date": result["original_date"]}, request=request)
    return result


@router.post("/api/funds/{code}/failed-buys/retry")
def retry_failed_buy(code: str, payload: RetryFailedBuyPayload, request: Request, user: str = Depends(verify_session),
                     store: UserStore = Depends(current_user_store), _: None = Depends(verify_csrf)):
    details = {"code": code, "retry_id": payload.retry_id}
    try:
        result = retry_failed_buy_entry(code, payload, store)
    except HTTPException as exc:
        audit(user, "retry_failed_buy", {**details, "error": exc.detail}, request=request, ok=False)
        raise
    except Exception as exc:
        audit(user, "retry_failed_buy", {**details, "error": type(exc).__name__}, request=request, ok=False)
        raise
    audit(user, "retry_failed_buy", {**details, "date": result["date"]}, request=request)
    return result
