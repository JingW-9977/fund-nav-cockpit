"""审计日志只读分页(v1.6.44,安全中心「操作日志」)。

数据源:web/audit.py 的 RotatingFileHandler 写出的 data/.fc_audit.log(+轮转
.1 ~ .5,数字越大越旧)。每行一个 JSON 对象 {ts,user,action,ok,ip,details}。
这里只读不写;坏行(轮转切口/历史脏行)跳过不计入分页。
`ip` 出接口前经 `web.ip_privacy.mask_ip` 脱敏；`details` 也只投影 UI 需要的
白名单字段，交易数值固定遮蔽、错误正文与文件名不出接口。原始值只留在磁盘日志里。

分页语义:新 → 旧。offset/limit 都按「有效记录」计(坏行不占位),
has_more = 本页之后还有至少一条有效记录。
"""
import json

from web.audit import AUDIT_FILE, _BACKUP_COUNT
from web.ip_privacy import mask_ip

_MAX_LIMIT = 200

# 安全中心只需要回答「做了什么」，不需要把交易精确值、备份文件名或异常正文送到浏览器。
# 字段存在性仍保留为 ••••，便于 UI 字段化说明本次动作涉及了哪些金额口径。
_SENSITIVE_DETAIL_KEYS = (
    "shares", "nav", "amount", "cost", "pnl", "percent", "fee", "market_val", "value",
)
# 这里只允许「条数 / 个数 / 字节大小」等非财务计数。新增任何金额、收益、份额或
# 净值类数值时必须放入 _SENSITIVE_DETAIL_KEYS；投影层也让敏感名单优先，避免重名时直出。
_COUNT_DETAIL_KEYS = (
    "count", "total", "succeeded_count", "failed_count", "fund_count",
    "size", "declared", "received", "limit",
)
_CHANGED_FIELD_KEYS = frozenset({
    "name", "shares", "cost", "created", "user_tags", "group", "dca", "anchor", "market_group",
})


def project_audit_details(details) -> dict:
    """把落盘审计详情收敛成可公开给安全中心的最小投影。

    防线放在服务端：即使前端脱敏失效，响应体也不含精确交易值、异常正文、
    备份文件名、会话片段或失败基金代码列表。未知字段默认丢弃。
    """
    if not isinstance(details, dict):
        return {}

    projected: dict = {}
    code = details.get("code")
    if (
        isinstance(code, str)
        and 0 < len(code) <= 32
        and all(char.isascii() and (char.isalnum() or char in "-_.") for char in code)
    ):
        projected["code"] = code

    changed_fields: set[str] = set()
    fields = details.get("fields")
    if isinstance(fields, dict):
        changed_fields.update(key for key in fields if key in _CHANGED_FIELD_KEYS)
    raw_changed_fields = details.get("changed_fields")
    if isinstance(raw_changed_fields, list):
        changed_fields.update(key for key in raw_changed_fields if isinstance(key, str) and key in _CHANGED_FIELD_KEYS)
    if "group" in details:
        changed_fields.add("group")
    if changed_fields:
        projected["changed_fields"] = sorted(changed_fields)

    for key in _SENSITIVE_DETAIL_KEYS:
        if details.get(key) is not None:
            projected[key] = "••••"

    for key in _COUNT_DETAIL_KEYS:
        if key in _SENSITIVE_DETAIL_KEYS:
            continue
        value = details.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            projected[key] = value

    for key in ("all", "self"):
        value = details.get(key)
        if isinstance(value, bool):
            projected[key] = value

    if details.get("error") is not None:
        projected["error"] = True
    return projected


def _iter_lines_newest_first():
    """主文件最新在尾部 → 逐文件倒序读;轮转文件 .1 → .N 依次更旧。"""
    files = [AUDIT_FILE] + [AUDIT_FILE.with_name(f"{AUDIT_FILE.name}.{i}") for i in range(1, _BACKUP_COUNT + 1)]
    for path in files:
        if not path.exists():
            continue
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        yield from reversed(lines)


# v1.9.0 多用户审计可见性:账号管理/登录类事件(admin 可跨用户看的白名单)。
# 资产操作(buy/sell/update_fund/backup 等)不在名单 → 即使 admin 也只看自己的,
# 与「纯隔离,admin 看不到别人持仓」拍板一致;跨用户排障走 SSH 看原始日志文件。
ACCOUNT_EVENT_ACTIONS = frozenset({
    "login", "logout", "change_password",
    "session_revoke", "session_revoke_others",
    "create_user", "create_readonly_user", "update_user", "delete_user",
})


def _visible(rec: dict, username, include_account_events: bool) -> bool:
    if username is None:
        return True  # legacy 过渡(未传身份的旧调用方);路由层恒传,C8 收口
    if rec.get("user") == username:
        return True
    return include_account_events and rec.get("action") in ACCOUNT_EVENT_ACTIONS


def read_audit_page(offset: int = 0, limit: int = 50, username=None,
                    include_account_events: bool = False) -> dict:
    limit = max(1, min(int(limit), _MAX_LIMIT))
    offset = max(0, int(offset))
    entries: list[dict] = []
    seen = 0
    has_more = False
    for line in _iter_lines_newest_first():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict):
            continue
        if not _visible(rec, username, include_account_events):
            continue
        if seen < offset:
            seen += 1
            continue
        if len(entries) < limit:
            entries.append({
                "ts": rec.get("ts"),
                "user": rec.get("user"),
                "action": rec.get("action"),
                "ok": bool(rec.get("ok", True)),
                # v1.9.40 UI-SEC:日志文件保留原始 IP(SSH 排障),出接口与
                # /api/auth/sessions 复用同一份 mask_ip 投影
                "ip": mask_ip(rec.get("ip")),
                "details": project_audit_details(rec.get("details")),
            })
            seen += 1
        else:
            has_more = True
            break
    return {"entries": entries, "offset": offset, "limit": limit, "has_more": has_more}
