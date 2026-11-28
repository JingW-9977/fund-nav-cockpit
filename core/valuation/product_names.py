"""权威产品名(v1.15.3,11-10 审查 P2):把「用户在自己持仓里写的展示名」和「判断产品身份用的名字」分开。

用户可以随手改基金名称,而名称参与隔夜身份判断(`core.valuation.overnight_identity.classify`):共享估值缓存的学习闸、
海外记账台的取样、定投走「预判入在途」还是「事后镜像」都看它。一个账户改名就可能让全体账户共享的误差样本多写或少写。

权威名取正式分类资料 `data/valuation_profile.json` 里天天基金基本资料的官方简称(`facts.short_name`,
由 `scripts/valuation_profile.py` 定期刷新)。没有这只基金的资料、文件不存在或读不懂时,退回调用方给的名字
(与改动前完全一样)。按文件身份(mtime + 大小)缓存,不每次重读。
"""
from __future__ import annotations

import logging
from pathlib import Path
from threading import Lock

from core import config

logger = logging.getLogger(__name__)

_LOCK = Lock()
_CACHE: dict = {"key": None, "names": {}, "purchase": {}}


def _profile_path() -> Path:
    # 按当前 DATA_DIR 动态取(测试改 DATA_DIR 时跟着走)。
    return Path(config.DATA_DIR) / "valuation_profile.json"


def _load_names() -> dict:
    path = _profile_path()
    try:
        stat = path.stat()
    except OSError:
        with _LOCK:   # 文件没了:清掉上一份缓存,别让旧资料继续生效
            _CACHE.update(key=None, names={}, purchase={})
        return {}
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    with _LOCK:
        if _CACHE["key"] == key:
            return _CACHE["names"]
    from core.valuation import profile_store   # 延迟导入:profile_store 依赖 config,避免 import 环
    try:
        funds = profile_store.parse(profile_store.read_payload(path))
    except (profile_store.ProfileFormatError, OSError, ValueError) as exc:
        logger.warning("正式分类资料读不懂,产品身份退回展示名: %s", type(exc).__name__)
        funds = {}
    names, purchase = {}, {}
    for code, row in funds.items():
        facts = row.get("facts") if isinstance(row, dict) else None
        short = facts.get("short_name") if isinstance(facts, dict) else None
        if isinstance(short, str) and short.strip():
            names[code] = short.strip()
        status = facts.get("sgzt") if isinstance(facts, dict) else None
        if isinstance(status, str) and status.strip():
            purchase[code] = status.strip()
    with _LOCK:
        _CACHE["key"] = key
        _CACHE["names"] = names
        _CACHE["purchase"] = purchase
    return names


def purchase_status(code) -> str | None:
    """正式资料里的申购状态(天天基金 SGZT,如「开放申购」「暂停申购」「限大额」);没有资料时 None。
    资料按 28 天周期刷新,可能滞后,只用来提醒核对,不用来自动跳过记账。"""
    if not isinstance(code, str) or not code:
        return None
    _load_names()
    with _LOCK:
        return _CACHE["purchase"].get(code)


def official_name(code) -> str | None:
    """官方简称;没有资料时 None。"""
    if not isinstance(code, str) or not code:
        return None
    return _load_names().get(code)


def identity_name(code, display_name):
    """判断产品身份用的名字:有官方简称用官方简称,否则用调用方给的展示名。"""
    return official_name(code) or display_name
