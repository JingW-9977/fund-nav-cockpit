#!/usr/bin/env python3
'创建 Fund Cockpit 普通用户账号。'
from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bcrypt  # noqa: E402

from core.config import save_auth_config, state_file_lock  # noqa: E402
from core.user_store import InvalidUsernameError, UserStore, validate_username  # noqa: E402

AUTH_FILE = ROOT / "data" / ".fc_auth.json"
ALLOWED_ROLES = ("user", "admin")


def _prehash_password(password: str) -> bytes:
    return base64.b64encode(hashlib.sha256(password.encode()).digest())


def _hash_password(password: str) -> str:
    return bcrypt.hashpw(_prehash_password(password), bcrypt.gensalt(rounds=12)).decode()


def _read_password(env_name: str | None) -> str:
    if env_name:
        password = os.environ.get(env_name)
        if password is None:
            raise SystemExit(f"环境变量 {env_name} 未设置")
    else:
        password = getpass.getpass("新账号密码: ")
        confirm = getpass.getpass("再次输入密码: ")
        if password != confirm:
            raise SystemExit("两次输入的密码不一致")
    if len(password) < 8:
        raise SystemExit("密码至少 8 位")
    return password


def _load_users() -> dict:
    """读账号表。v1.15.3(11-10 审查 P2):认证文件存在却读不出、JSON 损坏或结构异常时直接拒绝,
    不再按空账号表处理、整表写回(那样会抹掉全部账号)。错误只报类型,不回显文件内容。"""
    if not AUTH_FILE.exists():
        return {}
    try:
        config = json.loads(AUTH_FILE.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise SystemExit(f"认证文件读不出({type(exc).__name__}),拒绝改写;先修复 {AUTH_FILE}") from None
    users = config.get("users") if isinstance(config, dict) else None
    if not isinstance(users, dict):
        raise SystemExit(f"认证文件结构异常(没有 users 对象),拒绝改写;先修复 {AUTH_FILE}")
    return dict(users)


def _refuse_if_taken(users: dict, username: str) -> None:
    if username in users:
        raise SystemExit(f"账号 {username!r} 已存在;拒绝覆盖(改密走 web 界面)")
    # 大小写不敏感唯一:用户名即目录名,大小写不敏感 FS(Win/mac)上会撞同一目录
    lowered = {u.lower() for u in users}
    if username.lower() in lowered:
        raise SystemExit(f"已存在仅大小写不同的账号(与 {username!r} 会撞数据目录),拒绝创建")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="创建 Fund Cockpit 普通用户账号(多用户)")
    parser.add_argument("--user", required=True, help="账号名(路径安全 slug:字母数字开头,可含 _-,≤32)")
    parser.add_argument("--role", choices=ALLOWED_ROLES, default="user",
                        help="角色(默认 user;admin 可动系统级设置)")
    parser.add_argument("--password-env", help="从指定环境变量读取密码,适合非交互部署;不传则交互输入")
    args = parser.parse_args(argv)

    username = args.user.strip()
    try:
        validate_username(username)
    except InvalidUsernameError as e:
        raise SystemExit(str(e)) from e

    # 输密码前先查一次:账号已存在就不必让管理员再敲两遍密码(以锁内那次为准)。
    _refuse_if_taken(_load_users(), username)

    password = _read_password(args.password_env)
    entry = {
        "hash": _hash_password(password),
        "algo": "bcrypt",
        "prehash": "sha256",
        "role": args.role,
    }
    # 整表「读 — 改 — 写」持认证文件锁,并在锁内重读、重新查重(v1.14.1)。此前读表在等待输入密码之前:
    # 这段时间里网页端的改密、别处的开户都会被这里的旧表整表盖掉。输入与哈希放在锁外,不占着锁等人。
    with state_file_lock(AUTH_FILE):
        users = _load_users()
        _refuse_if_taken(users, username)
        users[username] = entry
        save_auth_config(str(AUTH_FILE), {"users": users})
    # 建数据目录(空持仓;funds.json 由首次保存生成)
    UserStore(username).ensure_dirs()
    print(f"已创建账号 {username}(role={args.role}),数据目录 data/users/{username}/")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
