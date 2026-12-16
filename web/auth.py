import base64
import hashlib
import json
import logging
import math
import os
import re
import secrets
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock
from urllib.parse import quote

import bcrypt
from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse

from core.config import DATA_DIR as config_DATA_DIR, chmod_best_effort, load_auth_config as load_auth_config_file, save_auth_config, state_file_lock, write_all
from core.user_store import InvalidUsernameError, UserStore
from web.audit import audit
from web.ip_privacy import mask_ip

logger = logging.getLogger(__name__)


ROLE_ADMIN = "admin"
# v1.9.0 多用户:普通成员 —— 自己数据目录内全权读写,但不可动系统级设置
# (手动锚 anchor_overrides 等仅 ROLE_ADMIN)。read_only 维持只读(可绑 owner 看别人数据,C4)。
ROLE_USER = "user"
ROLE_READ_ONLY = "read_only"
VALID_ROLES = frozenset({ROLE_ADMIN, ROLE_USER, ROLE_READ_ONLY})
READ_ONLY_WRITE_ALLOWLIST = frozenset({"/api/logout"})

# ★ v1.9.23 codex R9-P1#2:可写运行时路径**统一从 `core.config.DATA_DIR` 派生**。
# 原来这里自己算 `BASE_DIR.parent / "data"` —— 与 core 的根定义重复一份,于是
#   (a) 谁把 DATA_DIR 指到别处(测试隔离 / 未来多实例),auth 与 audit 仍写老地方;
#   (b) 测试保护只能靠**枚举每个写函数**去钩,枚举必然漏(备份轮转、restore、migration
#       都绕过 JSON 写原语)。根只有一个,重定向根就够了。
# 常量在 import 时求值:conftest 的 `pytest_configure` 在**收集之前**改 DATA_DIR,
# 所以测试进程里这两个路径天然落在 tmp。
AUTH_FILE = Path(config_DATA_DIR) / ".fc_auth.json"


def initial_password_file() -> Path:
    """v1.15.3(11-10 审查 P2):自动生成的 admin 初始密码写在认证文件旁(0600),登录改密后自动删除。
    按当前 AUTH_FILE 动态取(测试改 AUTH_FILE 时跟着走)。"""
    return AUTH_FILE.with_name(".fc_initial_admin_password")
SESSION_DIR = Path(config_DATA_DIR) / ".fc_sessions"
SESSION_DIR.mkdir(exist_ok=True)
# v1.6.16(deep-audit):session 目录收紧到 0700(mkdir 的 mode 受 umask 影响、且目录已存在时
# 不生效,故显式 chmod)。统一走 core.config.chmod_best_effort。
chmod_best_effort(SESSION_DIR, 0o700)


def _session_ttl_seconds() -> int:
    raw = os.environ.get("FC_SESSION_TTL_HOURS")
    if raw is not None:
        try:
            hours = float(raw)
            # codex P2:inf / nan / 1e309 这类非有限值 float() 不报错,但 int(hours*3600) 会抛
            #   OverflowError,导致 import 期崩溃而非回落默认 —— 显式按非法处理(isfinite 拦
            #   inf/nan;OverflowError 兜底「有限但巨大」如 1e308*3600 溢出到 inf 的边界)。
            if math.isfinite(hours) and hours > 0:
                return int(hours * 3600)
            logger.warning("FC_SESSION_TTL_HOURS=%r 非有限正数,回落默认 7 天", raw)
        except (TypeError, ValueError, OverflowError):
            logger.warning("FC_SESSION_TTL_HOURS=%r 解析失败,回落默认 7 天", raw)
    return 3600 * 24 * 7  # 默认 7 天


SESSION_TTL = _session_ttl_seconds()


LOGIN_ATTEMPTS = {}           # ③ 用户名维度:{count, first_ts, next_ts}
# IP 维度限速:补 username 维度的不足(攻击者枚举不同用户名时各自计数无法挡住单 IP 暴力)
LOGIN_ATTEMPTS_IP: dict = {}
LOGIN_ATTEMPTS_PAIR: dict = {}  # ① 用户名 + IP 组合
LOGIN_ATTEMPTS_LOCK = Lock()
# 热点记录保留独立计数；容量用尽后新来源共用固定数量的后备槽，失败记录不会被挤掉。
_EXACT_ATTEMPT_LIMIT = 4096
_OVERFLOW_ATTEMPT_SLOTS = 64
_OVERFLOW_DELAY = 1  # 共享槽只短暂降速，不让一个来源替别的来源触发长期锁定。
_last_attempt_sweep = 0.0
MAX_ATTEMPTS = 5
MAX_ATTEMPTS_IP = 20  # 单 IP 60s 内允许的总失败次数(覆盖跨用户名枚举场景)
ATTEMPT_WINDOW = 60  # seconds
LOCKOUT_BASE = 300  # 5 minutes
LOCKOUT_MAX = 3600  # 1 hour cap
SLOWDOWN_FROM = 5       # 用户名维度失败达到这个次数后开始放慢
SLOWDOWN_MAX = 60       # 放慢的最长间隔(秒)
USER_ATTEMPT_WINDOW = 900  # 用户名维度的失败计数窗口(秒);放慢需要比 60 秒更长的记忆

# --- Periodic cleanup ---
_LAST_CLEANUP = {"ts": 0.0}
_LAST_CLEANUP_LOCK = Lock()
_CLEANUP_INTERVAL = 300  # 5 min


def _rate_key(username) -> str:
    """rate limiter 归一化键：strip + lower，防止 admin/Admin 绕过分桶计数"""
    return (username or "").strip().lower()


# --- File-based session store (multi-worker safe) ---
def _session_path(token: str) -> Path:
    h = hashlib.sha256(token.encode()).hexdigest()
    return SESSION_DIR / f"{h}.json"


def _session_set(token: str, data: dict):
    path = _session_path(token)
    tmp = path.parent / f"{path.stem}_{secrets.token_hex(4)}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(data))
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        tmp.replace(path)
        # v1.6.16(deep-audit):session 负载含明文 csrf token + 用户名,默认 umask 022 下落盘
        # 0644 世界可读(削弱 verify_csrf 第三道 session 绑定校验)。收紧到 0600。
        chmod_best_effort(path, 0o600)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _read_auth_snapshot():
    """严格读取认证快照；读失败不当成空账号表，也不触发初始化覆盖。"""
    try:
        config = json.loads(AUTH_FILE.read_text(encoding="utf-8"))
        if (not isinstance(config, dict) or not isinstance(config.get("users"), dict)
                or not isinstance(config.get("_auth_versions", {}), dict)):
            return None
        return config
    except (OSError, ValueError):
        logger.error("认证配置暂不可读，保留原文件与会话并拒绝本次认证")
        return None


def _session_get(token: str) -> dict | None:
    path = _session_path(token)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        # 文件损坏：删掉，触发重新登录
        logger.warning("会话文件 JSON 损坏，已删除: %s", path.name)
        path.unlink(missing_ok=True)
        return None
    except OSError as e:
        # I/O 或权限异常：不删，记录以便排查磁盘问题
        logger.error("读取会话文件失败: %s (%s)", path.name, e)
        return None
    if data.get("expires", 0) < time.time():
        path.unlink(missing_ok=True)
        return None
    config = _read_auth_snapshot()
    if config is None:
        return None
    user = data.get("user")
    if (user not in config.get("users", {})
            or data.get("auth_version", 0) != config.get("_auth_versions", {}).get(user, 0)):
        path.unlink(missing_ok=True)
        return None
    # 目录归属与版本校验使用同一份认证快照，避免校验后切到新 owner。
    entry = config["users"][user]
    data["data_username"] = _data_username_from_entry(user, entry)
    return data


def _session_delete(token: str):
    _session_path(token).unlink(missing_ok=True)


def _cleanup_expired():
    """Sweep expired sessions, stale .tmp files, and stale login attempts. Cheap scan, throttled."""
    now = time.time()
    # check-and-set 加锁,避免并发首请求都通过 if 判断后并发跑 sweep(无害但浪费 IO)
    with _LAST_CLEANUP_LOCK:
        if now - _LAST_CLEANUP["ts"] < _CLEANUP_INTERVAL:
            return
        _LAST_CLEANUP["ts"] = now
    for f in SESSION_DIR.glob("*.json"):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            f.unlink(missing_ok=True)
            continue
        except OSError as e:
            logger.debug("扫描会话文件失败: %s (%s)", f.name, e)
            continue
        if data.get("expires", 0) < now:
            f.unlink(missing_ok=True)
    for f in SESSION_DIR.glob("*.tmp"):
        try:
            if now - f.stat().st_mtime > 60:
                f.unlink(missing_ok=True)
        except OSError as e:
            logger.debug("清理临时会话文件失败: %s (%s)", f.name, e)
    with LOGIN_ATTEMPTS_LOCK:
        _sweep_attempts_locked(now)


def _sweep_attempts_locked(now):
    """只扫描限速表，单独的登录流量也能回收已过期的记录。"""
    global _last_attempt_sweep
    if 0 <= now - _last_attempt_sweep < _CLEANUP_INTERVAL:
        return
    _last_attempt_sweep = now
    for table, deadline, window in (
        (LOGIN_ATTEMPTS, "next_ts", USER_ATTEMPT_WINDOW),
        (LOGIN_ATTEMPTS_IP, "lockout_ts", ATTEMPT_WINDOW),
        (LOGIN_ATTEMPTS_PAIR, "lockout_ts", ATTEMPT_WINDOW),
    ):
        expired = [key for key, record in table.items()
                   if now >= record.get(deadline, 0) and now - record["first_ts"] > window]
        for key in expired:
            del table[key]


def _bounded_rate_key(table, key):
    """已有记录优先；后备槽用整数键，与真实用户名、IP 和组合键互不重叠。"""
    if key in table:
        return key
    slot = hash(key) % _OVERFLOW_ATTEMPT_SLOTS
    if len(table) >= _EXACT_ATTEMPT_LIMIT or slot in table:
        return slot
    return key


def _client_ip(request: Request) -> str:
    """uvicorn 启用 --proxy-headers 后,request.client.host 反映 X-Forwarded-For 解析后的真实 IP"""
    return request.client.host if request.client else ""


def _check_bucket(bucket: dict, key: str, max_attempts: int, now: float):
    """通用桶检查:lockout 中→429;窗口外→重置;达上限→升级 lockout

    lockout_count 不在这里重置:让指数退避对反复触发 lockout 的 IP/账号持续生效,
    彻底脱离 ATTEMPT_WINDOW 闲置后由 _cleanup_expired 整条 pop 才会清零。
    """
    key = _bounded_rate_key(bucket, key)
    record = bucket.get(key)
    if isinstance(key, int):
        if record and now < record.get("next_ts", 0):
            raise HTTPException(status_code=429, detail="登录请求较多，请稍后重试")
        return
    if record and record.get("lockout_ts") and now < record["lockout_ts"]:
        remaining = int(record["lockout_ts"] - now)
        raise HTTPException(status_code=429, detail=f"登录尝试过多，请等待 {remaining} 秒后重试")
    # lockout 已过期但记录还在:清掉计数,给一次干净起点。否则旧 count 仍 >= max_attempts,
    # 用户解禁后第一次失败会被立即再 lockout(且按 lockout_count 升级,半永久放大)。
    if record and record.get("lockout_ts") and now >= record["lockout_ts"]:
        record["count"] = 0
        record["first_ts"] = now
        record["lockout_ts"] = 0
    if record and now - record["first_ts"] > ATTEMPT_WINDOW:
        bucket.pop(key, None)
        record = None
    if record and record["count"] >= max_attempts:
        lockout_count = record.get("lockout_count", 0) + 1
        lockout_seconds = min(LOCKOUT_BASE * (2 ** (lockout_count - 1)), LOCKOUT_MAX)
        record["lockout_ts"] = now + lockout_seconds
        record["lockout_count"] = lockout_count
        raise HTTPException(status_code=429, detail=f"登录尝试过多，请等待 {int(lockout_seconds)} 秒后重试")


def _record_failed_in_bucket(bucket: dict, key: str, now: float, max_attempts: int):
    key = _bounded_rate_key(bucket, key)
    record = bucket.setdefault(key, {"count": 0, "first_ts": now, "lockout_count": 0})
    if now - record["first_ts"] > ATTEMPT_WINDOW:
        record["count"] = 0
        record["first_ts"] = now
    record["count"] += 1
    if isinstance(key, int) and record["count"] >= max_attempts:
        record["next_ts"] = now + _OVERFLOW_DELAY


def _pair_key(key: str, ip: str) -> str:
    return f"{key}\x00{ip}"


def _check_rate_limit(username, request: Request | None = None, *, known_user=None):
    """三层限速(v1.15.3):用户名 + IP 组合硬锁、IP 硬锁、用户名跨 IP 只放慢(见文件头说明)。"""
    key = _rate_key(username)
    ip = _client_ip(request) if request else ""
    now = time.time()
    with LOGIN_ATTEMPTS_LOCK:
        _sweep_attempts_locked(now)
        _check_bucket(LOGIN_ATTEMPTS_PAIR, _pair_key(key, ip), MAX_ATTEMPTS, now)
        if ip:
            _check_bucket(LOGIN_ATTEMPTS_IP, ip, MAX_ATTEMPTS_IP, now)
        # 锁外预检尚未读账号表，只用独立账号计数；锁内确认陌生名字后才适用共享降速。
        user_key = _bounded_rate_key(LOGIN_ATTEMPTS, key) if known_user is False else key
        record = LOGIN_ATTEMPTS.get(user_key)
        if record and now < record.get("next_ts", 0):
            remaining = max(1, int(record["next_ts"] - now + 0.999))
            raise HTTPException(status_code=429, detail=f"该账号近期失败较多，请等待 {remaining} 秒后重试")


def _record_failed_attempt(username, request: Request | None = None, *, known_user=False):
    key = _rate_key(username)
    ip = _client_ip(request) if request else ""
    now = time.time()
    with LOGIN_ATTEMPTS_LOCK:
        _record_failed_in_bucket(LOGIN_ATTEMPTS_PAIR, _pair_key(key, ip), now, MAX_ATTEMPTS)
        if ip:
            _record_failed_in_bucket(LOGIN_ATTEMPTS_IP, ip, now, MAX_ATTEMPTS_IP)
        # 已配置账号始终独立计数，数量由本机账号表限定；陌生名字受精确键与共享槽的容量限制。
        user_key = key if known_user else _bounded_rate_key(LOGIN_ATTEMPTS, key)
        record = LOGIN_ATTEMPTS.setdefault(user_key, {"count": 0, "first_ts": now, "next_ts": 0})
        if now - record["first_ts"] > USER_ATTEMPT_WINDOW:
            record["count"] = 0
            record["first_ts"] = now
        record["count"] += 1
        if record["count"] >= SLOWDOWN_FROM:
            delay = (_OVERFLOW_DELAY if isinstance(user_key, int)
                     else min(2 ** min(record["count"] - SLOWDOWN_FROM, SLOWDOWN_MAX.bit_length()), SLOWDOWN_MAX))
            record["next_ts"] = now + delay


def _clear_rate_limit(username, request: Request | None = None):
    """成功时只清本账号的独立记录，共享 IP 与后备槽继续自然计时。"""
    key = _rate_key(username)
    ip = _client_ip(request) if request else ""
    with LOGIN_ATTEMPTS_LOCK:
        LOGIN_ATTEMPTS.pop(key, None)
        LOGIN_ATTEMPTS_PAIR.pop(_pair_key(key, ip), None)


# --- Password hashing (bcrypt + sha256 prehash only) ---
def _prehash_password(password: str) -> bytes:
    """预哈希:sha256 → base64,绕过 bcrypt 的 72 字节静默截断。
    base64 而非 hex 是因为 base64 信息密度更高(64 字符 vs 88 字符 hex),仍在 72 字节内。
    """
    return base64.b64encode(hashlib.sha256(password.encode()).digest())


def _hash_password_bcrypt(password: str) -> str:
    return bcrypt.hashpw(_prehash_password(password), bcrypt.gensalt(rounds=12)).decode()


def _normalize_role(role) -> str:
    """认证角色归一化。缺省兼容旧账号为 admin;显式非法值按只读处理。"""
    if role is None:
        return ROLE_ADMIN
    role = str(role).strip().lower()
    if role in VALID_ROLES:
        return role
    logger.warning("未知认证角色 %r,按 read_only 处理", role)
    return ROLE_READ_ONLY


def _entry_role(stored_entry) -> str:
    if isinstance(stored_entry, dict):
        return _normalize_role(stored_entry.get("role"))
    return ROLE_ADMIN


def _auth_entry(password: str, role: str = ROLE_ADMIN) -> dict:
    return {
        "hash": _hash_password_bcrypt(password),
        "algo": "bcrypt",
        "prehash": "sha256",
        "role": _normalize_role(role),
    }


def _role_for_user(username: str) -> str:
    config = _read_auth_snapshot()
    if config is None:
        raise HTTPException(status_code=503, detail="认证服务暂不可用")
    users = config.get("users", {}) if isinstance(config, dict) else {}
    return _entry_role(users.get(username))


def _session_role(session: dict | None) -> str:
    if not session:
        return ROLE_ADMIN
    if "role" in session:
        return _normalize_role(session.get("role"))
    return _role_for_user(session.get("user") or "")


# F-005：用户名枚举防护用的"消耗"哈希。
# rounds=12 与真实密码哈希保持一致，登录失败走 user-not-found 分支时
# 跑一次 bcrypt.checkpw 把耗时贴齐 user-found-wrong-password 分支，
# 否则两条路径 ~8x 时差可被用来枚举用户名。
#
# 懒生成 + 后台预热：rounds=12 一次同步生成 ~250ms,放在模块顶端会拖慢
# systemd 启动 / pytest collect。改为模块级 None + 后台守护线程预热,
# 第一次失败登录前 99%+ 概率已经填充完毕;就算赶上裸冷启的攻击者首请求,
# _get_dummy_bcrypt_hash 内部 double-check + Lock 也会同步等到生成完。
import threading as _threading  # noqa: E402 — 故意中段 import,贴近下方 F-005 暖机逻辑

_DUMMY_BCRYPT_HASH: bytes | None = None
_DUMMY_BCRYPT_LOCK = Lock()


def _get_dummy_bcrypt_hash() -> bytes:
    global _DUMMY_BCRYPT_HASH
    if _DUMMY_BCRYPT_HASH is not None:
        return _DUMMY_BCRYPT_HASH
    with _DUMMY_BCRYPT_LOCK:
        if _DUMMY_BCRYPT_HASH is None:
            _DUMMY_BCRYPT_HASH = bcrypt.hashpw(secrets.token_bytes(32), bcrypt.gensalt(rounds=12))
        return _DUMMY_BCRYPT_HASH


_threading.Thread(target=_get_dummy_bcrypt_hash, daemon=True, name="bcrypt-dummy-warmup").start()


def _verify_password(password, stored_entry):
    '只认 bcrypt + sha256 预哈希(sha256 → base64 后过 bcrypt,绕过 72 字节截断)。'
    if not (isinstance(stored_entry, dict) and stored_entry.get("algo") == "bcrypt"
            and stored_entry.get("prehash") == "sha256"):
        logger.warning("认证条目不是 bcrypt(sha256 预哈希)格式，旧格式已不支持登录")
        bcrypt.checkpw(_prehash_password(password), _get_dummy_bcrypt_hash())
        return False
    try:
        return bcrypt.checkpw(_prehash_password(password), stored_entry["hash"].encode())
    except (KeyError, AttributeError, ValueError, TypeError) as e:
        # 缺 hash / 类型错 / 非法 bcrypt 串都在真正哈希前就失败:同样补一次占位 bcrypt 贴齐耗时。
        logger.warning("bcrypt 校验异常，密码哈希可能损坏: %s", e)
        bcrypt.checkpw(_prehash_password(password), _get_dummy_bcrypt_hash())
        return False


_MISSING_ADMIN_WARNED = {"ts": 0.0}


def load_auth_config():
    """读取账号表;只在认证文件还不存在(第一次安装)时自动建 admin。

    v1.15.3(11-10 审查 P3,管理员规则):认证文件已存在但没有 admin(被删除)时**不再自动补建**一个随机密码的
    admin —— 删除是有意的操作,静默重建会悄悄多出一个管理员账号。要恢复 admin 用
    `scripts/create_user.py --user admin --role admin`。缺 admin 时每小时记一次 WARNING。
    常规路径只读、不取锁;第一次安装的补建与改密、开户脚本同持认证文件锁,并在锁内重读后再判断(v1.14.1)。
    """
    if AUTH_FILE.exists():
        config = _read_auth_snapshot()
        if config is None:
            raise HTTPException(status_code=503, detail="认证服务暂不可用")
        if "admin" not in config["users"]:
            now = time.time()
            if now - _MISSING_ADMIN_WARNED["ts"] > 3600:
                _MISSING_ADMIN_WARNED["ts"] = now
                logger.warning("认证文件里没有 admin 账号;不会自动重建,需要时用 scripts/create_user.py 创建")
        return config
    with state_file_lock(AUTH_FILE):
        return _bootstrap_auth_config_locked()


def _deliver_initial_password(random_pw: str) -> None:
    """把自动生成的 admin 初始密码写进只有服务账户可读的文件(0600);控制台与日志只提示文件位置。

    v1.15.3(11-10 审查 P2):原先明文写 stderr,而 `run_server.py start --background` 把 stderr 并进
    日志文件,密码会长期留在日志里。调用方先交付密码、再保存账号表:写文件失败时账号表不变,不会出现
    「密码已生效却没人知道」的锁死。"""
    path = initial_password_file()
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        # Review R1:写全并刷盘才算交付;任何一步失败都删掉临时文件、抛出,账号表不保存
        write_all(fd, f"admin 初始密码: {random_pw}\n登录并修改密码后本文件会被自动删除。\n".encode("utf-8"))
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        tmp.unlink(missing_ok=True)
        raise
    os.close(fd)
    os.replace(tmp, path)
    logger.warning("已为 admin 账户生成随机初始密码,写在 %s(仅服务账户可读)", path)
    sys.stderr.write(f"\n{'!'*40}\n[安全提示] 已为 admin 账户生成随机初始密码,写在 {path}(仅服务账户可读)。\n"
                     f"登录并修改密码后该文件会被自动删除。\n{'!'*40}\n")
    sys.stderr.flush()


def _bootstrap_auth_config_locked():
    """持认证文件锁时调用:锁内重读,文件仍不存在才建 admin(v1.15.3 起文件已存在时不再补建)。"""
    if not AUTH_FILE.exists():
        random_pw = secrets.token_hex(8)
        config = {"users": {"admin": _auth_entry(random_pw, role=ROLE_ADMIN)}}
        _deliver_initial_password(random_pw)
        save_auth_config(str(AUTH_FILE), config)
        return config
    config = _read_auth_snapshot()
    if config is None:
        raise HTTPException(status_code=503, detail="认证服务暂不可用")
    return config


load_auth_config()


def verify_session(request: Request):
    _cleanup_expired()
    token = request.cookies.get("fctoken") or request.headers.get("Authorization", "").replace("Bearer ", "")
    if not token:
        raise HTTPException(status_code=401, detail="未登录")
    session = _session_get(token)
    if not session:
        raise HTTPException(status_code=401, detail="登录已过期")
    request.state.verified_data_identity = (session["user"], session["data_username"])
    request.state.verified_role = _session_role(session)
    # Cookie 与 CSRF 均可能已被另一页换新，写入与导出前必须核对发起页面的身份。
    # 只比较已认证的登录账户，不用客户端的值选择数据目录。
    path = getattr(request.scope.get("route"), "path", None) or request.url.path
    if request.method not in ("GET", "HEAD", "OPTIONS") or path.startswith("/api/export/") or path == "/api/backup/download":
        if request.headers.getlist(ACCOUNT_HEADER) != [session_account_header(request)]:
            raise HTTPException(status_code=409, detail="页面账户未确认或已切换，刷新后再操作")
    return session["user"]


# v1.12.41:API 响应标注本次请求实际使用的会话账户。同一浏览器的标签页共用一份登录 cookie,
# 另一标签页换了账户后，旧页面的后续请求已属于新账户；前端发现与本页绑定的账户不一致即整页重载，
# 不在旧顶栏下展示别的账户的数据。只认 verify_session 核实过的会话用户(与 /api/auth/status 的
# user 同源;只读账户是它自己，不是绑定的 owner),未核实的请求不带。
ACCOUNT_HEADER = "X-FC-Account"


def session_account_header(request: Request) -> str | None:
    """本次请求经 verify_session 核实的会话账户(百分号编码，保证是合法头值);未核实返回 None。"""
    identity = getattr(request.state, "verified_data_identity", None)
    if not identity or not isinstance(identity[0], str) or not identity[0]:
        return None
    return quote(identity[0], safe="")


def verify_session_role(request: Request) -> str:
    """FastAPI 依赖:已登录会话的角色(未登录同 verify_session 401)。

    v1.9.0 多用户:系统级设置(手动锚等)按角色门控用。旧 session 无 role 字段 →
    _session_role 回落按 auth 表现查(与 get_auth_status 同口径)。
    """
    token = request.cookies.get("fctoken") or request.headers.get("Authorization", "").replace("Bearer ", "")
    if not token:
        raise HTTPException(status_code=401, detail="未登录")
    session = _session_get(token)
    if not session:
        raise HTTPException(status_code=401, detail="登录已过期")
    return _session_role(session)


def require_write_role(role: str = Depends(verify_session_role)) -> str:
    """FastAPI 依赖:仅 admin / user 通过,read_only 一律 403。

    v1.9.40 UI-SEC:`verify_csrf` 里的只读拦截**只覆盖写方法**(它是 POST/PUT/DELETE
    才挂的依赖),GET 类敏感端点(整库备份下载)不经过它。备份 zip 打包的是
    owner 目录全量业务数据,只读账号不该能整包拖走 —— 所以这里给一个可独立挂在
    任意方法上的角色闸,前端隐藏入口只是展示层配套,权限真源在这。
    """
    if role == ROLE_READ_ONLY:
        raise HTTPException(status_code=403, detail="只读账号不可执行此操作")
    return role


def _data_username_for(username: str) -> str:
    '数据目录归属解析。'
    config = load_auth_config_file(str(AUTH_FILE), {})
    users = config.get("users", {}) if isinstance(config, dict) else {}
    return _data_username_from_entry(username, users.get(username))


def _data_username_from_entry(username, entry):
    """从已校验的认证快照解析目录，避免再次读取变化后的身份。"""
    if isinstance(entry, dict) and _entry_role(entry) == ROLE_READ_ONLY:
        owner = entry.get("owner")
        if isinstance(owner, str) and owner:
            return owner
    return username


def current_user_store(user: str = Depends(verify_session), request: Request = None) -> UserStore:
    """FastAPI 依赖:当前登录用户的数据目录句柄 —— 多用户隔离的唯一取数入口。

    身份只从 session 来(verify_session 作**子依赖**:测试/上层 override verify_session
    自动级联到这里,也保证与各路由 user 参数同一来源);read_only 按 owner 绑定。
    用户名不符路径安全 slug(存量异常账号)→ 500 + 明确修复指引,绝不静默落错目录。
    """
    identity = getattr(request.state, "verified_data_identity", None) if request else None
    data_username = identity[1] if identity and identity[0] == user else _data_username_for(user)
    try:
        return UserStore(data_username)
    except InvalidUsernameError as e:
        logger.error("账号 %r 数据目录名非法: %s", data_username, e)
        raise HTTPException(
            status_code=500,
            detail="账号名不符合数据目录命名规范,请联系管理员用 scripts/create_user.py 规范重建",
        ) from e


def _set_login_cookies(response, token: str, csrf_token: str, request: Request):
    """把 fctoken / fccsrf 两个 cookie 挂到任意 Response 上。
    is_https 只信 request.url.scheme，不读 x-forwarded-proto（易伪造）；
    如果部署在反代后，请给 uvicorn 加 --proxy-headers --forwarded-allow-ips，
    让 ASGI 层统一重写 scheme。

    v1.6.37-C7（mobile 持久化修复）:
    - samesite='lax'(改自 'strict'):用户实测 mobile Chrome 重开就要重登。
      Strict 模式在某些 mobile/PWA/外部 shortcut 场景被识别为跨站 → cookie 不发。
      Lax 同样挡 POST/PUT/DELETE 类 CSRF(verify_csrf 已有三道防线:Origin +
      double-submit + session 绑定),只放宽 GET 类 top-level navigation,
      对只读 API 无安全增益,标准是业界 Chrome 80+ 的默认值。
    - 同时显式设 expires(=Max-Age 对应的 UTC 时间戳):部分老 webview/iOS Safari
      只看 Expires 不看 Max-Age,双保险确保 persist 7 天而非降级为 session cookie。
    """
    is_https = request.url.scheme == "https"
    # Starlette set_cookie 的 expires=int 被解释为 "seconds from now"(同 max_age 含义),
    # 直接传 absolute timestamp 会被算成几十年后导致超 Chrome 400 天上限(RFC 6265bis cap)。
    # 显式用 datetime UTC 传绝对时间,格式化为 GMT 字符串 — 浏览器解析无歧义。
    expires_dt = datetime.now(tz=timezone.utc) + timedelta(seconds=SESSION_TTL)
    response.set_cookie(key="fctoken", value=token, max_age=SESSION_TTL, expires=expires_dt, httponly=True, secure=is_https, samesite="lax")
    response.set_cookie(key="fccsrf", value=csrf_token, max_age=SESSION_TTL, expires=expires_dt, httponly=False, secure=is_https, samesite="lax")
    return response


def _issue_session(username: str, request: Request | None = None, role: str = ROLE_ADMIN):
    """生成 session token 和 CSRF token，持久化 session，返回 (token, csrf_token)。

    v1.6.44:顺手记 created/ip/ua(安全中心「活跃会话」展示用)。旧会话文件缺这些
    字段 → 前端显示「未知设备」;校验路径不受影响(verify_session 只读 user/expires,
    verify_csrf 只读 csrf)。ua 截断 200 字符防超长头撑大 session 文件。
    """
    token = secrets.token_urlsafe(32)
    csrf_token = secrets.token_urlsafe(32)
    config = load_auth_config_file(str(AUTH_FILE), {})
    _session_set(token, {
        "expires": time.time() + SESSION_TTL,
        "user": username,
        "role": _normalize_role(role),
        "auth_version": config.get("_auth_versions", {}).get(username, 0),
        "csrf": csrf_token,
        "created": int(time.time()),
        "ip": _client_ip(request) if request else "",
        "ua": (request.headers.get("user-agent") or "")[:200] if request else "",
    })
    return token, csrf_token


def build_login_response(username, request: Request, role: str = ROLE_ADMIN):
    role = _normalize_role(role)
    token, csrf_token = _issue_session(username, request, role=role)
    response = JSONResponse({"ok": True, "user": username, "role": role})
    return _set_login_cookies(response, token, csrf_token, request)


def build_login_redirect(username: str, request: Request, redirect_url: str = "/", role: str = ROLE_ADMIN):
    """HTML 表单登录成功后返回 303 重定向并挂 cookie（绕过手动解析 Set-Cookie 的坑）"""
    token, csrf_token = _issue_session(username, request, role=_normalize_role(role))
    response = RedirectResponse(url=redirect_url, status_code=303)
    return _set_login_cookies(response, token, csrf_token, request)


def _origin_matches_host(request: Request) -> bool:
    """校验 Origin/Referer 是否与当前服务端 host 一致。

    - 无 Origin 且无 Referer：允许（非浏览器工具如 curl / 同域服务端调用可能不带）。
    - 有 Origin：必须与 request.url.netloc 完全匹配（含端口）。
    - 仅 Referer：提取其 host 比对。
    跨站 POST 一定带 Origin，浏览器不允许应用自定义伪造。
    """
    from urllib.parse import urlparse
    expected = request.url.netloc
    origin = request.headers.get("origin")
    if origin:
        try:
            return urlparse(origin).netloc == expected
        except ValueError:
            return False
    referer = request.headers.get("referer")
    if referer:
        try:
            return urlparse(referer).netloc == expected
        except ValueError:
            return False
    return True


def verify_login_origin(request: Request):
    """登录端点专用 CSRF 防护:严格要求 Origin/Referer 至少一个存在且匹配 host。

    与 verify_csrf 区别:登录前还没有 session/csrf token,只能靠 Origin。
    与 _origin_matches_host 区别:登录端点不允许"两个都缺失"(挡 form 跨站攻击),
    工具/服务端调用会受影响,需自带 Origin 或走 /api/login(也走此校验)。
    """
    from urllib.parse import urlparse
    expected = request.url.netloc
    origin = request.headers.get("origin")
    referer = request.headers.get("referer")
    if not origin and not referer:
        raise HTTPException(status_code=403, detail="登录请求必须带 Origin 或 Referer")
    for header in (origin, referer):
        if header:
            try:
                if urlparse(header).netloc == expected:
                    return
            except ValueError:
                continue
    raise HTTPException(status_code=403, detail="登录 CSRF 校验失败(Origin 不匹配)")


def verify_csrf(request: Request):
    """三道防线：
    1. Origin / Referer 必须匹配当前 host（挡跨站发起的 POST 表单）
    2. X-CSRF-Token 头 == fccsrf cookie（double-submit）
    3. session 绑定的 csrf token 一致（挡 cookie 固定攻击）
    """
    if not _origin_matches_host(request):
        raise HTTPException(status_code=403, detail="CSRF 校验失败（Origin 不匹配）")
    header_token = request.headers.get("x-csrf-token")
    cookie_token = request.cookies.get("fccsrf")
    if not header_token or not cookie_token or header_token != cookie_token:
        raise HTTPException(status_code=403, detail="CSRF 校验失败")
    session_token = request.cookies.get("fctoken")
    if not session_token:
        raise HTTPException(status_code=403, detail="CSRF 校验失败")
    s = _session_get(session_token)
    if not s or s.get("csrf") != cookie_token:
        raise HTTPException(status_code=403, detail="CSRF 校验失败")
    if _session_role(s) == ROLE_READ_ONLY and request.url.path not in READ_ONLY_WRITE_ALLOWLIST:
        raise HTTPException(status_code=403, detail="只读账号不可执行写操作")


def _unknown_username_tag(username) -> str:
    """登录失败、用户名不存在时写进审计的替代标记:不含原文,同名可对上。"""
    digest = hashlib.sha256(str(username or "").strip().lower().encode("utf-8")).hexdigest()[:8]
    return f"未知用户名#{digest}"


def _authenticate(username, password, request: Request):
    """通用凭据验证：成功 → role；失败 → raise HTTPException"""
    users = load_auth_config()["users"]
    stored_entry = users.get(username)
    _check_rate_limit(username, request, known_user=stored_entry is not None)
    # F-005 timing alignment:在分流前先确保 dummy hash 已就绪。否则冷启动 ~250ms 窗口
    # 内,user-not-found 路径会在 _get_dummy_bcrypt_hash 内同步等待 warmup(~250ms +
    # checkpw),而 user-found 路径直接 checkpw,两条路径耗时相差一个 warmup,timing
    # 防护被绕过。两条路径都先调用一次,把这部分耗时摊到调用上方,分流后只剩 checkpw 差异。
    _get_dummy_bcrypt_hash()
    if stored_entry is None:
        # F-005：用户不存在也跑一次 bcrypt 让响应耗时贴齐 user-found-wrong-password 路径，
        # 结果丢弃。注意必须用 bcrypt.checkpw 而非 hashpw，否则 salt 重新生成会拉长耗时。
        bcrypt.checkpw(_prehash_password(password), _get_dummy_bcrypt_hash())
        ok = False
    else:
        ok = _verify_password(password, stored_entry)
    if not ok:
        _record_failed_attempt(username, request, known_user=stored_entry is not None)
        # v1.15.3(11-10 审查 P3):不存在的用户名不原样进审计(常见的是把密码输进了用户名框),
        # 只记一个短摘要,同一个输错的名字仍能对得上。
        audit(username if stored_entry is not None else _unknown_username_tag(username),
              "login", request=request, ok=False)
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    _clear_rate_limit(username, request)
    role = _entry_role(stored_entry)
    audit(username, "login", request=request, ok=True)
    return role


def login_user(username, password, request: Request):
    """JSON API 登录：返回 JSONResponse + cookies"""
    _check_rate_limit(username, request)  # 已限速请求不等待 bcrypt；锁内仍复查并发失败计数。
    # 密码验证至签发同持认证文件锁，旧凭据不能在账号更新后领到新版本会话。
    with state_file_lock(AUTH_FILE):
        role = _authenticate(username, password, request)
        return build_login_response(username, request, role=role)


def login_user_redirect(username, password, request: Request, redirect_url: str = "/"):
    """HTML 表单登录：返回 RedirectResponse + cookies"""
    _check_rate_limit(username, request)
    with state_file_lock(AUTH_FILE):
        role = _authenticate(username, password, request)
        return build_login_redirect(username, request, redirect_url, role=role)


def logout_user(request: Request):
    token = request.cookies.get("fctoken")
    if token:
        _session_delete(token)
    response = JSONResponse({"ok": True})
    # delete_cookie 必须传与 set_cookie 相同的 samesite/secure 属性,
    # 否则 Chrome/Safari 在严格模式下不会真正删除,登出后 cookie 残留。
    # v1.6.37-C7:samesite 从 strict 改 lax 对齐 _set_login_cookies(否则登出失效)。
    is_https = request.url.scheme == "https"
    response.delete_cookie("fctoken", samesite="lax", secure=is_https)
    response.delete_cookie("fccsrf", samesite="lax", secure=is_https)
    return response


def get_auth_status(request: Request):
    token = request.cookies.get("fctoken")
    if not token:
        return {"logged_in": False}
    s = _session_get(token)
    if s:
        # v1.6.42:带回会话到期时间(epoch 秒),前端 UserMenu 在剩余 <1h 时给临期预警
        return {
            "logged_in": True,
            "user": s["user"],
            "role": _session_role(s),
            "expires_at": int(s.get("expires", 0)),
        }
    return {"logged_in": False}


def _invalidate_user_sessions(user):
    for f in SESSION_DIR.glob("*.json"):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            if data.get("user") == user:
                f.unlink(missing_ok=True)
        except Exception:
            logger.debug("读取会话文件失败: %s", f)


def change_user_password(user, old_password, new_password, request: Request):
    # 改密码也走限速:登录用户拿到 session 后仍可能暴力试旧密码(verify_session 不挡)
    _check_rate_limit(user, request)  # 已限速请求不等锁、不跑 bcrypt
    # 读账号表 → 验旧密码 → 只改本人条目 → 整表写回,全程持认证文件锁并在锁内读取(v1.14.1)。
    # 此前读取与校验都在锁外、只有保存取锁:两个账号同时改密(或与开户脚本并发)时,后写者拿自己读到的
    # 旧表整表覆盖,先写者的新密码被盖回旧密码,而他已收到「密码已修改」。
    with state_file_lock(AUTH_FILE):
        auth_config = load_auth_config()
        users = auth_config.get("users", {})
        stored_entry = users.get(user)
        _check_rate_limit(user, request, known_user=stored_entry is not None)
        if not stored_entry or not _verify_password(old_password, stored_entry):
            _record_failed_attempt(user, request, known_user=stored_entry is not None)
            audit(user, "change_password", request=request, ok=False)
            raise HTTPException(status_code=400, detail="原密码错误")
        role = _entry_role(stored_entry)
        if role == ROLE_READ_ONLY:
            audit(user, "change_password", request=request, ok=False)
            raise HTTPException(status_code=403, detail="只读账号不可修改密码")
        if len(new_password) < 8:
            raise HTTPException(status_code=400, detail="新密码至少8位")
        if new_password == old_password:
            raise HTTPException(status_code=400, detail="新密码不能与原密码相同")
        auth_config["users"][user] = _auth_entry(new_password, role=role)
        save_auth_config(str(AUTH_FILE), auth_config)
        if user == "admin":
            # v1.15.3:初始密码已失效,交付文件随之删除。
            initial_password_file().unlink(missing_ok=True)
    _clear_rate_limit(user, request)
    _invalidate_user_sessions(user)
    audit(user, "change_password", request=request, ok=True)
    response = JSONResponse({"ok": True, "message": "密码已修改，请重新登录"})
    # 同 logout_user:删 cookie 时 samesite/secure 必须匹配 set_cookie
    # v1.6.37-C7:samesite 从 strict 改 lax 对齐 _set_login_cookies
    is_https = request.url.scheme == "https"
    response.delete_cookie("fctoken", samesite="lax", secure=is_https)
    response.delete_cookie("fccsrf", samesite="lax", secure=is_https)
    return response


# ── 活跃会话管理(v1.6.44,安全中心)────────────────────────────
# 会话 id = session 文件名 stem = sha256(token) hex。暴露 hash 是安全的(单向,不能反推
# token);拿到 id 也只能经下面两个「校验属主 + 限定本用户」的接口注销,不能冒用会话。

_SESSION_ID_RE = re.compile(r"^[0-9a-f]{64}$")


def _current_session_id(request: Request) -> str | None:
    token = request.cookies.get("fctoken")
    if not token:
        return None
    return hashlib.sha256(token.encode()).hexdigest()


def list_user_sessions(user: str, request: Request):
    """当前用户的活跃(未过期)会话列表,当前会话排最前,其余按创建时间降序。"""
    cur = _current_session_id(request)
    now = time.time()
    sessions = []
    for f in SESSION_DIR.glob("*.json"):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if data.get("user") != user or data.get("expires", 0) < now:
            continue
        sid = f.stem
        sessions.append({
            "id": sid,
            "current": sid == cur,
            "created": int(data["created"]) if data.get("created") else None,
            "expires": int(data.get("expires", 0)),
            # v1.9.40 UI-SEC:会话文件里存原始 IP(本机排障用),出接口统一脱敏
            "ip": mask_ip(data.get("ip")),
            "ua": data.get("ua") or None,
        })
    sessions.sort(key=lambda s: (not s["current"], -(s["created"] or s["expires"])))
    return {"sessions": sessions}


def revoke_user_session(user: str, session_id: str, request: Request):
    """注销本用户的指定会话。属主不符按 404 处理(不泄露他人会话存在性)。"""
    if not _SESSION_ID_RE.fullmatch(session_id or ""):
        raise HTTPException(status_code=400, detail="无效的会话 ID")
    path = SESSION_DIR / f"{session_id}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="会话不存在或已失效")
    except (OSError, json.JSONDecodeError):
        path.unlink(missing_ok=True)  # 损坏会话文件顺手清掉
        raise HTTPException(status_code=404, detail="会话不存在或已失效")
    if data.get("user") != user:
        raise HTTPException(status_code=404, detail="会话不存在或已失效")
    path.unlink(missing_ok=True)
    audit(user, "session_revoke", details={"sid": session_id[:12], "self": session_id == _current_session_id(request)}, request=request)
    return {"ok": True}


def revoke_other_sessions(user: str, request: Request):
    """注销本用户除当前会话外的全部会话(其它设备全踢)。"""
    cur = _current_session_id(request)
    removed = 0
    for f in SESSION_DIR.glob("*.json"):
        if f.stem == cur:
            continue
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if data.get("user") != user:
            continue
        f.unlink(missing_ok=True)
        removed += 1
    audit(user, "session_revoke_others", details={"count": removed}, request=request)
    return {"ok": True, "removed": removed}


def is_logged_in(request: Request):
    token = request.cookies.get("fctoken")
    if not token:
        return False
    return _session_get(token) is not None
