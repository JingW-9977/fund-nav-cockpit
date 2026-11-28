import json
import logging
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

from core.config import DATA_DIR, chmod_best_effort
from core.money import decimal_default
from core.timeutil import BJT

# ★ v1.9.23 codex R9-P1#2:从 core.config.DATA_DIR 派生(可写运行时根只此一份)。
# 本模块 import 期就会建 RotatingFileHandler 打开这个文件 —— 所以测试必须在
# **收集之前**(pytest_configure)改 DATA_DIR,否则真实审计日志会在 import 时被创建。
AUDIT_FILE = Path(DATA_DIR) / ".fc_audit.log"
_MAX_AUDIT_SIZE = 10 * 1024 * 1024  # 10 MB
_BACKUP_COUNT = 5

logger = logging.getLogger(__name__)


def _build_audit_logger() -> logging.Logger:
    """独立 logger + RotatingFileHandler，保留 5 份历史；格式化器只输出消息本体，
    业务层自行拼 JSON 行。"""
    audit_logger = logging.getLogger("fund_cockpit.audit")
    audit_logger.setLevel(logging.INFO)
    audit_logger.propagate = False
    # 重复 import 时避免重复挂 handler
    if not audit_logger.handlers:
        AUDIT_FILE.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            AUDIT_FILE,
            maxBytes=_MAX_AUDIT_SIZE,
            backupCount=_BACKUP_COUNT,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter("%(message)s"))
        audit_logger.addHandler(handler)
        # 文件存在时收紧权限；RotatingFileHandler 首次写入时创建的文件我们 best-effort 再 chmod 一次
        if AUDIT_FILE.exists():
            chmod_best_effort(AUDIT_FILE)
    return audit_logger


_audit_logger = _build_audit_logger()


def _client_ip(request):
    if request is None:
        return None
    return request.client.host if request.client else None


def audit(user, action, details=None, request=None, ok=True):
    try:
        # m26: 用 BJT 而非 OS 本地 TZ,跨 TZ 部署(海外 VPS / UTC 容器)时审计时间与
        # 用户看到的 UI 时间一致,事故复盘不需要再做时区换算
        record = {
            "ts": datetime.now(BJT).strftime("%Y-%m-%dT%H:%M:%S+08:00"),
            "user": user,
            "action": action,
            "ok": ok,
            "ip": _client_ip(request),
            "details": details or {},
        }
        _audit_logger.info(json.dumps(record, ensure_ascii=False, default=decimal_default))
        # 文件可能在轮转后重新创建，每次写入都 best-effort chmod 一次（开销极低）
        if AUDIT_FILE.exists():
            chmod_best_effort(AUDIT_FILE)
    except Exception as e:
        logger.warning("审计写入失败: %s", e)
