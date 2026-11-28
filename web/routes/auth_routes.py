from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from web.auth import (
    change_user_password,
    get_auth_status,
    list_user_sessions,
    login_user,
    login_user_redirect,
    logout_user,
    revoke_other_sessions,
    revoke_user_session,
    verify_csrf,
    verify_login_origin,
    verify_session,
)
from web.schemas import ChangePasswordPayload, LoginPayload, RevokeSessionPayload

router = APIRouter()


@router.post("/api/login")
def login(payload: LoginPayload, request: Request, _: None = Depends(verify_login_origin)):
    # verify_login_origin:登录还没有 csrf token,只能靠 Origin/Referer 防跨站表单
    # 把受害者登成攻击者账号(login CSRF)
    return login_user(payload.username, payload.password, request)


@router.post("/login")
def login_form(
    request: Request,
    username: str = Form(..., max_length=50),
    password: str = Form(..., max_length=128),
    _: None = Depends(verify_login_origin),
):
    # max_length 与 LoginPayload(JSON 路径)一致,挡住超大 form-data 耗内存
    # 失败时 redirect 回 /login?error=... 让登录页 JS 显示友好提示;
    # 旧实现直接抛 HTTPException(401/403/429),浏览器把 JSON `{"detail":"..."}`
    # 当纯文本显示,用户看不到原因。redirect 方案保持 form 自动提交体验
    # (密码管理器、autocomplete 都不受影响)。
    try:
        return login_user_redirect(username, password, request)
    except HTTPException as e:
        msg = e.detail if isinstance(e.detail, str) else "登录失败"
        return RedirectResponse(url=f"/login?error={quote(msg)}", status_code=303)


@router.post("/api/logout")
def logout(request: Request, _user: str = Depends(verify_session), _csrf: None = Depends(verify_csrf)):
    # 依赖按声明顺序执行：先 verify_session（未登录 → 401），再 verify_csrf（缺 token → 403），
    # 与所有受保护写接口的状态码语义一致。
    return logout_user(request)


@router.get("/api/auth/status")
def auth_status(request: Request):
    return get_auth_status(request)


@router.post("/api/auth/change-password")
def change_password(payload: ChangePasswordPayload, request: Request, user: str = Depends(verify_session), _: None = Depends(verify_csrf)):
    return change_user_password(user, payload.old_password, payload.new_password, request)


@router.get("/api/auth/sessions")
def sessions(request: Request, user: str = Depends(verify_session)):
    # 只读列表不需 CSRF;只返回当前用户自己的会话
    return list_user_sessions(user, request)


@router.post("/api/auth/sessions/revoke")
def sessions_revoke(payload: RevokeSessionPayload, request: Request, user: str = Depends(verify_session), _: None = Depends(verify_csrf)):
    return revoke_user_session(user, payload.id, request)


@router.post("/api/auth/sessions/revoke-others")
def sessions_revoke_others(request: Request, user: str = Depends(verify_session), _: None = Depends(verify_csrf)):
    return revoke_other_sessions(user, request)
