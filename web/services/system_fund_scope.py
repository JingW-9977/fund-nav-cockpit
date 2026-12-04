"""全系统估值统计的基金范围：全部非只读数据 owner，代码跨账户去重。"""
from __future__ import annotations

from pathlib import Path
from threading import RLock

from core.config import DATA_DIR, FUNDS_STATUS_OK, load_auth_config
from core.money_fact_memo import file_identity
from core.user_store import UserStore, iter_user_stores
from web.fund_sanitizer import display_name_or_code, sanitize_fund_list


class SystemFundScopeError(RuntimeError):
    """认证表存在但不可用，不能安全判断 read_only 边界。"""


_SCOPE_LOCK = RLock()
_SCOPE_CACHE = {"stamp": None, "funds": None}


def filter_writable_owner_stores(stores: list[UserStore]) -> list[UserStore]:
    """认证表中的非只读数据 owner；同 owner 只返回一次。"""
    auth_path = Path(DATA_DIR) / ".fc_auth.json"
    try:
        auth = load_auth_config(auth_path, {})
    except (OSError, ValueError, TypeError) as exc:
        raise SystemFundScopeError("认证表不可用，无法排除 read_only 账户") from exc
    users = auth.get("users") if isinstance(auth, dict) else None
    if not isinstance(users, dict):
        if not stores and not auth_path.exists():
            return []
        raise SystemFundScopeError("认证表缺失或不可用，无法排除 read_only 账户")
    owners = set()
    for username, entry in users.items():
        if not isinstance(username, str):
            continue
        role = entry.get("role") if isinstance(entry, dict) else None
        # 缺 role 是历史 admin；非法 role 与认证模块一致按 read_only 处理。
        if role is not None and str(role).strip().lower() not in {"admin", "user"}:
            continue
        # owner 映射只对 read_only 有效；非只读账户的数据目录恒为自身用户名。
        owners.add(username)
    by_name = {store.username: store for store in stores}
    matched = [by_name[owner] for owner in sorted(owners) if owner in by_name]
    # 认证表存在时，只信任其中明确登记的非只读账号。若数据目录与认证表完全脱节，
    # 无法安全区分孤儿目录和有效 owner，交给调用方隔离证据采集。
    if stores and not (set(users) & set(by_name)):
        raise SystemFundScopeError("认证表与用户目录不匹配，无法确定可写 owner")
    return matched


def writable_owner_stores() -> list[UserStore]:
    return filter_writable_owner_stores(iter_user_stores())


def _scope_stamp(paths):
    """缺文件保留路径以区分账户；查文件状态失败时，本次只能读正文。"""
    try:
        return tuple((path, file_identity(path)) for path in paths)
    except OSError:
        return None


def tracked_funds() -> dict[str, dict]:
    """返回 code -> 最小基金信息；read_only 账号及其 owner 映射不重复计入。"""
    stores = writable_owner_stores()
    paths = [Path(DATA_DIR) / ".fc_auth.json", *(store.funds_file for store in stores)]
    stamp = _scope_stamp(paths)
    with _SCOPE_LOCK:
        if stamp is not None and _SCOPE_CACHE["stamp"] == stamp:
            return dict(_SCOPE_CACHE["funds"])
    result = {}
    complete = True
    for store in stores:
        try:
            funds, status = store.load_funds_with_status()
            if status != FUNDS_STATUS_OK:
                complete = False
                continue
            rows = sanitize_fund_list(funds, consumer="system_accuracy", scope=store.username)
        except (OSError, ValueError, TypeError):
            complete = False
            continue
        for row in rows:
            code = row.get("code")
            if code and code not in result:
                result[code] = {"code": code, "name": display_name_or_code(row)}
    # 保留本轮读到的账户，仅整批读取成功且期间文件未变化时才复用。
    if complete and stamp is not None and _scope_stamp(paths) == stamp:
        with _SCOPE_LOCK:
            _SCOPE_CACHE.update({"stamp": stamp, "funds": dict(result)})
    return result
