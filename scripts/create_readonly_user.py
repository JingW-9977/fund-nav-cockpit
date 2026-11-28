#!/usr/bin/env python3
"""Create or update a read-only API user in data/.fc_auth.json.

This script intentionally does not import web.auth: importing that module can
create default auth state as a side effect. Keep this as a small file-level
auth config editor for deployment operations.
"""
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
from core.user_store import InvalidUsernameError, validate_username  # noqa: E402


AUTH_FILE = ROOT / "data" / ".fc_auth.json"
ROLE_READ_ONLY = "read_only"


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
        password = getpass.getpass("只读账号密码: ")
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


def _refuse_if_not_readonly(users: dict, username: str) -> None:
    existing = users.get(username)
    existing_role = existing.get("role") if isinstance(existing, dict) else None
    if existing is not None and existing_role != ROLE_READ_ONLY:
        raise SystemExit(
            f"账号 {username!r} 已存在且不是只读账号;拒绝覆盖以免降级管理员"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="创建/更新 Fund Cockpit 只读 API 账号")
    parser.add_argument("--user", default="readonly", help="账号名,默认 readonly")
    parser.add_argument(
        "--password-env",
        help="从指定环境变量读取密码,适合非交互部署;不传则交互输入",
    )
    parser.add_argument(
        "--owner",
        help="v1.9.0 多用户:绑定数据目录属主 —— 只读账号读到的是该用户的数据"
             "(只读用户查看指定账户 → --owner <账户名>);不传则读自己同名目录(通常为空)",
    )
    args = parser.parse_args(argv)

    username = args.user.strip()
    # codex v1.9.0 P3:只读账号名也要过 UserStore slug 校验 —— 不带 owner 时数据目录
    # 名 = 自己账号名,非法 slug(如 ro.bad)会让 current_user_store 登录后恒 500。
    try:
        validate_username(username)
    except InvalidUsernameError as e:
        raise SystemExit(str(e)) from e

    password = _read_password(args.password_env)
    # 算哈希前先查一次:目标是管理员 / 普通账号就直接拒绝(以锁内那次为准)。
    _refuse_if_not_readonly(_load_users(), username)
    entry = {
        "hash": _hash_password(password),
        "algo": "bcrypt",
        "prehash": "sha256",
        "role": ROLE_READ_ONLY,
    }
    owner = None
    if args.owner:
        owner = args.owner.strip()
        try:
            validate_username(owner)   # owner 即数据目录名,同样过 slug 闸
        except InvalidUsernameError as e:
            raise SystemExit(str(e)) from e
        entry["owner"] = owner
    # 整表「读 — 改 — 写」持认证文件锁,并在锁内重读、重新判断(v1.14.1)。此前读表在算哈希之前:
    # 这段时间里网页端的改密、别处的开户都会被这里的旧表整表盖掉。输入与哈希放在锁外。
    with state_file_lock(AUTH_FILE):
        users = _load_users()
        _refuse_if_not_readonly(users, username)
        if owner is not None and owner not in users:
            print(f"[警告] owner {owner!r} 目前不在账号表里(先建属主账号更稳);仍按此写入")
        users[username] = entry
        save_auth_config(str(AUTH_FILE), {"users": users})
    suffix = f"(owner={entry['owner']})" if entry.get("owner") else ""
    print(f"已创建/更新只读账号: {username}{suffix}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
