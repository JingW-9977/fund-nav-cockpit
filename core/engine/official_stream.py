'官净流影子(阶段 C v1.13.9 第一批 C2):按每只基金自己的到期时间抓官方净值,只在影子文件里记录。'
from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import threading
import time
from collections import Counter
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

from core import cache_schema, config, fund_sanitizer, hk_mutual, mutual_identity, nav_confirm_log, quant_cache_store
from core.data import FETCHER, is_simple_fund_code
from core.engine import official_fetch
from core.engine.official_mode import (BUILD_ROLE_ENV, MODE_ENV, MODE_OFF, MODE_SHADOW, MODE_WRITE,  # noqa: F401
                                      is_builder, mode)
from core.engine.monitor import LiveMonitorEngine, settle_wait_reason, settlement_inputs
from core.money import decimal_default
from core.timeutil import BJT, today_bjt
from core.valuation import evaluation, official_guard, official_window

logger = logging.getLogger(__name__)

RPS_ENV = "FC_OFFICIAL_STREAM_RPS"
# 与 web/services/build_process.py::ROLE_ENV 同名同值(core 不能 import web;测试钉住一致)。

DEFAULT_RPS = 2.0
# 写权模式:登记失败 / 写权不可用 / 步骤未完成时的重抓间隔(不按「抓取成功」等到下一个长 TTL)。
WRITE_RETRY_SECONDS = 60.0
MAX_RPS = 10.0
FETCH_WORKERS = 4
# 准入额度 = 抓取线程数:额度满时新任务不进池队列(不排队),本拍如实计 admission_full。
ADMISSION_LIMIT = FETCH_WORKERS
MIN_SLEEP_SECONDS = 1.0
MAX_SLEEP_SECONDS = 60.0
CODESET_REFRESH_SECONDS = 600.0
# 新增基金的轻量检查间隔:只加不删,没变的账户只付一次文件 stat。移除基金仍等上面的全量核对。
CODESET_ADD_SECONDS = 15.0
FULL_SCAN_SECONDS = 600.0
BACKOFF_BASE_SECONDS = 60.0
BACKOFF_MAX_SECONDS = 1800.0
PERSIST_MIN_INTERVAL_SECONDS = 60.0
# 落盘内容(决定 / 标记 / 前态)没变时不重写文件;只有抓取时刻、活动计数这类「软」信息变了,最多隔这么久写一次(v1.15.5)。
PERSIST_SOFT_INTERVAL_SECONDS = 900.0
SUMMARY_LOG_INTERVAL_SECONDS = 300.0
SETTLE_TOKEN_WAIT_SECONDS = 5.0
# 「已处理」标识的保留期:覆盖入账账本的事件保留窗口(nav_confirm_log._RETENTION_DAYS),外加 1 天余量。
HANDLED_RETENTION_SECONDS = (nav_confirm_log._RETENTION_DAYS + 1) * 86400.0
UNCONFIRMED_AFTER_SECONDS = 24 * 3600.0


MISSED_GRACE_SECONDS = 1800.0
DECISIONS_MAX = 3000
MATCH_RETENTION_SECONDS = 7 * 86400.0
MISMATCHES_MAX = 500
LATE_SAMPLES_MAX = 500
UNPREDICTED_MAX = 500
# 逐披露日汇总保留的天数(验收要求至少 10 个披露日;决定明细只够两天多,见 `_fold_days`)。
DAYS_MAX = 45
SEEN_DATES_MAX = 8
# 旧槽自动归类的证据:每个净值日最多记几版「之后看到的较新版本」;模式切换边界最多保留几条。
SLOT_LATER_MAX = 4
MODE_BOUNDARIES_MAX = 20
STALE_SLOT = "stale_slot"
# `_load_file` 带回的写权待办写者代次(只在装回时用,不落盘)。
_WRITE_MARKER_KEY = "_write_marker"
# 落后时长样本的口径版本:1 = v1.13.9(混入首次启动的基线样本),2 = v1.15.5(基线决定不计)。
LATE_SAMPLES_VERSION = 2
SCHEMA_VERSION = 1
SHADOW_FILE_NAME = "official_stream_shadow.json"

KINDS = ("actual", "ledger", "settle", "pair")
_OPEN = ("pending", "unconfirmed")
_ACTUAL_FIELDS = ("date", "nav", "rate", "base_nav", "base_date")
# 逐披露日汇总里每只基金一个 4 字符串,按 KINDS 顺序各一位。字符从轻到重(同一天同一类多条决定取最重的):
# `-` 无 / `s` 被取代 / `b` 首次看到时的基线核对 / `m` 对上 / `p` 待确认 / `c` 24 小时未确认 /
# `u` 盘上有、影子没预测(只用于配对)/ `k` 漏记 / `x` 不一致。
_DAY_RANK = "-sbmpcukx"
_DAY_OPEN = "-pc"
_STATUS_CHAR = {"pending": "p", "match": "m", "mismatch": "x", "missed": "k", "superseded": "s", "unconfirmed": "c"}
_KIND_POS = {kind: idx for idx, kind in enumerate(KINDS)}
# 写影子文件前比对内容时不算数的「软」计数:只反映抓了多少次、扫了多少轮,不代表核验状态有变化。
_SOFT_COUNTERS = frozenset({
    "fetch_attempts", "fetch_errors", "rps_limited", "admission_full", "scan_runs", "persist_writes", "persist_skips",
    "persist_errors", "unreadable_rows_skipped", "codeset_errors", "codeset_unreadable", "settle_nav_unavailable",
    "lag_fetches", "regress_ignored",
})
# 配对一个净值日后,盘上会留下痕迹的四张表(`evaluation.record_error_history` / `prune_orphaned_pending`)。
_PAIR_TRACE_TABLES = ("error_history", "multi_session_diag", "official_rate_rejected", "pending_orphan_diag",
                      evaluation.LABEL_VOIDED_KEY)

_FILE_LOCKS: dict[str, config._InterProcessRLock] = {}
_FILE_LOCKS_GUARD = threading.Lock()


def _file_lock(path: Path) -> config._InterProcessRLock:
    """影子文件的跨进程锁(同目录 `.lock`);同一路径复用同一实例(与 nav_confirm_log._log_lock 同款)。"""
    lock_path = path.with_name(path.name + ".lock")
    key = str(lock_path)
    with _FILE_LOCKS_GUARD:
        lock = _FILE_LOCKS.get(key)
        if lock is None:
            lock = config._InterProcessRLock(lock_path)
            _FILE_LOCKS[key] = lock
        return lock


# ── 开关 / 角色 ──────────────────────────────────────────────────────────────
_SHADOW_SESSION = None
_SHADOW_SESSION_GUARD = threading.Lock()


def _make_shadow_session():
    """影子出网专用会话(常规官净抓取 + gap 取价都用它):`max_retries=0`(共享 FETCHER 会话带 Retry(total=3),一次 get 最多
    4 次 HTTP,逐请求限速就失真了;final_consistency P2 起常规抓取也不再走共享会话),小连接池。照 `core.data._make_nav_history_session`
    的写法。"""
    import requests
    from requests.adapters import HTTPAdapter
    session = requests.Session()
    adapter = HTTPAdapter(pool_connections=2, pool_maxsize=4, max_retries=0)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def _shadow_session():
    """惰性建会话(import 本模块零副作用)。"""
    global _SHADOW_SESSION
    with _SHADOW_SESSION_GUARD:
        if _SHADOW_SESSION is None:
            _SHADOW_SESSION = _make_shadow_session()
        return _SHADOW_SESSION


def rps_limit() -> float:
    """令牌桶速率(req/s):缺省 2.0,上限 10;非数 / 非正回落缺省。"""
    raw = os.environ.get(RPS_ENV)
    if raw is None:
        return DEFAULT_RPS
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_RPS
    if not value > 0 or value != value:   # 非正 / NaN
        return DEFAULT_RPS
    return min(value, MAX_RPS)


def shadow_file_path() -> Path:
    """影子文件路径(每次现算:测试会改 `config.DATA_DIR`)。"""
    return Path(config.DATA_DIR) / SHADOW_FILE_NAME


# ── 规范化 / 比较(纯函数)────────────────────────────────────────────────────
def _jsonable(value):
    """深拷贝成纯 JSON 形态:Decimal → 定点字符串(与落盘同一 `decimal_default`)。"""
    return json.loads(json.dumps(value, default=decimal_default, ensure_ascii=False))


def _canon(value):
    """对账比较用规范形:数字(含数字串)按数值规范化,2.085 与 "2.0850" 相同;其余原样。"""
    if isinstance(value, Mapping):
        return {str(k): _canon(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canon(v) for v in value]
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float, Decimal)) or (
            isinstance(value, str) and value.strip() and value.strip().lstrip("-").replace(".", "", 1).isdigit()):
        try:
            number = Decimal(str(value).strip())
        except (InvalidOperation, ValueError):
            return value
        if number.is_finite():
            return format(number.normalize(), "f")
    return value


def _same(a, b) -> bool:
    return _canon(_jsonable(a)) == _canon(_jsonable(b))


def _sig(value) -> str:
    return hashlib.sha256(json.dumps(_canon(_jsonable(value)), sort_keys=True,
                                     ensure_ascii=False).encode("utf-8")).hexdigest()[:24]


def _actual_view(act) -> dict:
    return {key: (act.get(key) if isinstance(act, Mapping) else None) for key in _ACTUAL_FIELDS}


def _ymd(value) -> str:
    return official_window.compact_ymd(value) if isinstance(value, str) else ""


def _day_of(wall) -> str:
    """墙钟 → 北京日期 `YYYY-MM-DD`(逐披露日汇总的键);不是数 → 空串。"""
    if isinstance(wall, bool) or not isinstance(wall, (int, float)):
        return ""
    try:
        return datetime.fromtimestamp(wall, BJT).strftime("%Y-%m-%d")
    except (OverflowError, OSError, ValueError):
        return ""


def _mirror_wm(mirror):
    """账本镜像的水位:镜像「上次看到」的净值日 / 净值 / 涨幅。重启后据此从盘上账本还原镜像(见 `_rebuild_mirror`)。"""
    if not isinstance(mirror, Mapping) or not isinstance(mirror.get("last_seen_date"), str):
        return None
    return {"d": mirror.get("last_seen_date"), "n": mirror.get("last_seen_nav"), "r": mirror.get("last_seen_rate"),
            "basis": mirror.get("last_seen_basis")}


# 互认份额账本项的首见日：与 core.nav_confirm_log 账本项里的键同名。哪些日子可以入账由它决定，
# 影子一律取盘上主流程写下的那一个(见 `_decide_ledger`)，不另存自己的。
_MUTUAL_FLOOR_KEY = "mutual_floor"
# 决定重取间隔(`LiveMonitorEngine._official_ttl`)要看的 act 字段，随轮询节奏落盘。
_TTL_FLAG_KEYS = (mutual_identity.OFFICIAL_SOURCE_KEY, "nav_only", "rate", "rate_pending")


def _ttl_flags(raw, code) -> dict:
    """落盘的到期标记 → act 字段。旧文件没有这一项时，互认份额按「来源互认、涨幅待核」短周期处理：
    宁可多取一次，不能在待核期间按长周期睡一整天。普通基金照旧只还原净值日。"""
    if code is None or not hk_mutual.is_mutual(code):
        return {}
    if not isinstance(raw, Mapping):
        return {mutual_identity.OFFICIAL_SOURCE_KEY: mutual_identity.OFFICIAL_SOURCE, "rate": None}
    out = {}
    if raw.get(mutual_identity.OFFICIAL_SOURCE_KEY) == mutual_identity.OFFICIAL_SOURCE:
        out[mutual_identity.OFFICIAL_SOURCE_KEY] = mutual_identity.OFFICIAL_SOURCE
    if raw.get("nav_only") is True:
        out["nav_only"] = True
    if "rate" in raw:
        out["rate"] = official_window._rate(raw.get("rate"))
    if isinstance(raw.get("rate_pending"), str):
        out["rate_pending"] = raw["rate_pending"]
    if raw.get(official_fetch.DAYS_PENDING_KEY) is True:
        out[official_fetch.DAYS_PENDING_KEY] = True
    return out


def _dated(rows, day: str) -> bool:
    """表里有没有这个净值日(`YYYYMMDD`)的行。"""
    return isinstance(rows, list) and any(isinstance(r, Mapping) and _ymd(r.get("date")) == day for r in rows)


def _est4(value):
    """估值 → 与误差行 `est_raw` 同精度(四位小数)的数;不是有限数 → None。"""
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    return round(number, 4) if number == number and abs(number) != float("inf") else None


def _slot_version(slot, seq, at) -> dict:
    """待配对估值槽某一版的身份:整槽签名 + 估值 + 写入时刻(`updated_at`),以及影子在第几轮、什么时候看到它。"""
    updated = slot.get("updated_at") if isinstance(slot, Mapping) else None
    return {"sig": _sig(slot), "rate": _est4(slot.get("rate")) if isinstance(slot, Mapping) else None,
            "updated_at": updated if isinstance(updated, str) else None, "seq": seq, "at": at}


def _finite_official(value):
    """误差行的官方涨幅 → 有限数(Decimal,按数值比较);None / 布尔 / NaN / 无穷 / 不是数(含数字串)→ None。
    旧槽自动归类只认两边都是同一个有效数:缺值或认不出的官方值不能证明「官方涨幅相同」。"""
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


# 估值槽 `updated_at` 的写法(monitor 写 `%Y-%m-%d %H:%M`;带秒的旧写法也认)。
_SLOT_TIME_FORMATS = ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S")


def _slot_time(value):
    """槽的写入时刻 → datetime;不是串或认不出 → None。"""
    if not isinstance(value, str):
        return None
    for fmt in _SLOT_TIME_FORMATS:
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    return None


def _pass_no(value):
    """记下的轮次号 → 非负整数;缺失 / 布尔 / 不是整数 / 负数 → None。"""
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _slot_order(version):
    """槽版本的先后证据 →(轮次号, 写入时刻);任一缺失或认不出 → None(证据不足)。

    影子又看到过它用的那一版时(`reseen_seq`,见 `_track_slot_versions`),轮次号取较晚的那一轮 —— 较新的版本必须
    出现在影子最后一次看到它用的那一版之后;`reseen_seq` 在但认不出同样按证据不足处理。"""
    if not isinstance(version, Mapping):
        return None
    seq, at = _pass_no(version.get("seq")), _slot_time(version.get("updated_at"))
    if seq is None or at is None:
        return None
    if "reseen_seq" in version:
        reseen = _pass_no(version.get("reseen_seq"))
        if reseen is None:
            return None
        seq = max(seq, reseen)
    return seq, at


def _percentile(values, pct) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    rank = max(1, int(-(-pct * len(ordered) // 100)))   # nearest-rank
    return round(float(ordered[min(rank, len(ordered)) - 1]), 1)


_PENDING_CONTAINERS = (
    # (容器字段, 类型, 日期键, 数量键):pending 条目字段见 web/fund_ops.py(卖出 sell_shares / 买入 buy_amount,
    # 两者都带 submitted_at 录入时刻;老条目可能没有)。legacy 单值 `pending_sell` 与卖出同形。
    (fund_sanitizer.FIELD_PENDING_SELLS, "sell", "sell_date", "sell_shares"),
    (fund_sanitizer.FIELD_PENDING_BUYS, "buy", "buy_date", "buy_amount"),
)
_LEGACY_SELL = "pending_sell"


def _pending_id(kind: str, entry, date_key: str, qty_key: str) -> str:
    """一笔待结算项的逐笔身份:类型 + 规范日期 + 数量(按数值规范化)+ 录入时刻。
    完全相同(连 submitted_at 都没有且同日同量)的两笔无法区分,按同一身份计数处理。"""
    day = _ymd(entry.get(date_key)) or str(entry.get(date_key))
    qty = _canon(_jsonable(entry.get(qty_key)))
    return f"{kind}|{day}|{qty}|{entry.get('submitted_at') or ''}"


def _pending_items(row) -> list:
    """一行的待结算项 `[(身份, 容器字段, 条目)]`,顺序 = 结算处理顺序(卖出队列 → legacy 单值 → 买入队列);
    容器非 list 视作无(与结算侧 fail-closed 同口径)。"""
    items = []
    if not isinstance(row, Mapping):
        return items
    for container, kind, date_key, qty_key in _PENDING_CONTAINERS:
        entries, ok = fund_sanitizer.container_entries(row, container)
        for entry in entries if ok else ():
            if isinstance(entry, Mapping):
                items.append((_pending_id(kind, entry, date_key, qty_key), container, entry))
        if container == fund_sanitizer.FIELD_PENDING_SELLS:
            legacy = row.get(_LEGACY_SELL)
            if isinstance(legacy, Mapping):
                items.append((_pending_id("sell", legacy, "sell_date", "sell_shares"), _LEGACY_SELL, legacy))
    return items


def _pending_ids(row) -> Counter:
    return Counter(pid for pid, _container, _entry in _pending_items(row))


def _pid_kind_day(pid: str) -> tuple:
    kind, day, _rest = pid.split("|", 2)
    return kind, day


def _pid_qty(pid: str) -> str:
    """逐笔身份里的数量(规范化后的字符串)。"""
    parts = pid.split("|", 3)
    return parts[2] if len(parts) > 2 else ""


def _row_qty(row, kind: str):
    """流水行里与待结算项「数量」可比的那个数(规范化成字符串):卖出 = 份额;买入 = `amount`
    (只有定投预判结算出的流水带),没有则 None。"""
    raw = row.get("shares") if kind == "sell" else row.get("amount")
    return None if raw is None else str(_canon(_jsonable(raw)))


def _history_key(row) -> tuple:
    """history 行用于对账的键:(类型, 规范日期, 净值, 份额)(数值按规范化比较)。"""
    return (row.get("type"), _ymd(row.get("date")), _canon(_jsonable(row.get("nav"))),
            _canon(_jsonable(row.get("shares"))))


_VOLATILE_PENDING_KEYS = ("retry_count", "last_error")


def _entry_sig(entry) -> str:
    """待结算条目的内容签名(去掉结算重试会改写的 retry_count / last_error),用于判断「哪一笔消失了」。"""
    return _sig({k: v for k, v in entry.items() if k not in _VOLATILE_PENDING_KEYS})


def _vanished_entries(prev, current) -> dict:
    """上次盘上行 → 本次盘上行之间**新消失**的待结算条目:`{pid: [(容器, 条目), ...]}`。
    同身份按数量:消失笔数 = 上次笔数 − 本次笔数;先挑内容在本次找不到的条目,不够再按顺序补。"""
    if prev is None:
        return {}
    cur_items = _pending_items(current) if current is not None else []
    cur_n = Counter(pid for pid, _c, _e in cur_items)
    cur_sigs = Counter((pid, _entry_sig(e)) for pid, _c, e in cur_items)
    by_pid: dict[str, list] = {}
    for pid, container, entry in _pending_items(prev):
        by_pid.setdefault(pid, []).append((container, entry))
    out = {}
    for pid, entries in by_pid.items():
        n = len(entries) - cur_n[pid]
        if n <= 0:
            continue
        pool = Counter(cur_sigs)
        unmatched, matched = [], []
        for container, entry in entries:
            key = (pid, _entry_sig(entry))
            if pool[key] > 0:
                pool[key] -= 1
                matched.append((container, entry))
            else:
                unmatched.append((container, entry))
        out[pid] = (unmatched + matched)[:n]
    return out


def _row_template(current, snapshot):
    """干跑底行:有当前行用当前行;行已不在盘上时用上次快照、清空待结算容器(只留结构与持仓字段)。"""
    if current is not None:
        return copy.deepcopy(current)
    if snapshot is None:
        return None
    row = copy.deepcopy(snapshot)
    for container, _k, _d, _q in _PENDING_CONTAINERS:
        if isinstance(row.get(container), list):
            row[container] = []
    row.pop(_LEGACY_SELL, None)
    return row


def _with_restored(template, restored: dict):
    """把补回项(已消失、影子尚未预测;元素为 (容器, 条目, since))按原容器追加到底行的深拷贝上。"""
    row = copy.deepcopy(template)
    for _pid, entries in sorted(restored.items()):
        for container, entry, _since in entries:
            if container == _LEGACY_SELL:
                if not isinstance(row.get(_LEGACY_SELL), Mapping):
                    row[_LEGACY_SELL] = copy.deepcopy(entry)
                continue
            target = row.get(container)
            if target is None:
                target = row[container] = []
            if isinstance(target, list):
                target.append(copy.deepcopy(entry))
    return row


def _hkey_str(key) -> str:
    return json.dumps(list(key), ensure_ascii=False)


# 结算顺延最远落到成交日之后这么多个自然日(= core.data._SETTLE_NEXT_WINDOW_DAYS)。
_SETTLE_DEFER_WINDOW_DAYS = 14


def _defer_window_end(day: str) -> str:
    try:
        return (datetime.strptime(day, "%Y%m%d") + timedelta(days=_SETTLE_DEFER_WINDOW_DAYS)).strftime("%Y%m%d")
    except (TypeError, ValueError):
        return day


def _settle_baseline(row, pid: str, now_wall: float, seq: int = 0) -> dict:
    """某笔待结算项**首次在盘上当前行见到时**的流水基线:同型 history 行按 `_history_key` 计数(`full`)、成交日当天的
    总数(`day`)与逐日总数(`days`)。
    对账时同键流水按盘上出现顺序编序号,基线占前 `full[键]` 个序号(磁盘流水只追加;删改由 `_detect_history_edits` 整体隔离)。
    v1.14.3:成交日当天没有净值时结算会顺延,流水记在其后最早的净值日名下。基线因此覆盖 [成交日, 成交日 + 14 天]:
    此前只数成交日当天,顺延日上早已存在的同键流水会被当成这次结算出来的那条。"""
    kind, day = _pid_kind_day(pid)
    last = _defer_window_end(day)
    qty = _pid_qty(pid)
    full, count, days, same_qty = Counter(), 0, Counter(), 0
    for h in _history_list(row):
        if not isinstance(h, Mapping) or h.get("type") != kind:
            continue
        h_day = _ymd(h.get("date"))
        if h_day == day:
            count += 1
        if h_day and day <= h_day <= last:
            full[_hkey_str(_history_key(h))] += 1
            days[h_day] += 1
            if _row_qty(h, kind) == qty:
                same_qty += 1
    # `qty`(v1.15.5)= 窗口内数量与这笔相同的同型流水数,供「预测不写流水」的决定核正式流程有没有多写一条(`_vanish_extra`)。
    return {"full": dict(full), "day": count, "days": dict(days), "at": now_wall, "seq": seq, "qty": same_qty}


def _baseline_day_count(baseline, pid: str, hist) -> int:
    """基线里「这条预测流水所在日」的同型流水数:就是成交日时取 `day`,顺延到别的日子取 `days` 里那一天的数。"""
    hist_day = _ymd(hist.get("date")) if isinstance(hist, Mapping) else ""
    if hist_day == _pid_kind_day(pid)[1]:
        return int(baseline["day"])
    days = baseline.get("days")
    return int(days.get(hist_day, 0)) if isinstance(days, Mapping) else 0


def _pid_of(container: str, entry) -> str:
    for name, kind, date_key, qty_key in _PENDING_CONTAINERS:
        if name == container:
            return _pending_id(kind, entry, date_key, qty_key)
    return _pending_id("sell", entry, "sell_date", "sell_shares")


def _history_list(row) -> list:
    history = row.get("history") if isinstance(row, Mapping) else None
    return history if isinstance(history, list) else []


class _ShadowEngine(LiveMonitorEngine):
    """只用于干跑的引擎子类:`_official_reject_logged` 改成本类私有,干跑配对的告警去重不污染周期引擎
    (父类该表是类级共享状态,影子先撞见会让周期那条 WARNING 被吞)。`_nav_cache` 从不被读写。"""

    _official_reject_logged: dict = {}


# ── 运行态 ──────────────────────────────────────────────────────────────────
class _TokenBucket:
    """令牌桶(容量 = max(1, rate)):`try_take` 非阻塞,拿不到即返回 False。"""

    def __init__(self, rate: float, now: float):
        self.rate = rate
        self.capacity = max(1.0, rate)
        self.tokens = self.capacity
        self.last = now
        self._lock = threading.Lock()

    def try_take(self, now: float) -> bool:
        with self._lock:
            if now > self.last:
                self.tokens = min(self.capacity, self.tokens + (now - self.last) * self.rate)
                self.last = now
            if self.tokens >= 1.0:
                self.tokens -= 1.0
                return True
            return False


class _Admission:
    """跨轮非阻塞准入额度(同 quote_stream._Admission):只 try,不等。"""

    def __init__(self, limit: int):
        self.limit = limit
        self._used = 0
        self._lock = threading.Lock()

    def try_acquire(self) -> bool:
        with self._lock:
            if self._used >= self.limit:
                return False
            self._used += 1
            return True

    def release(self) -> None:
        with self._lock:
            if self._used > 0:
                self._used -= 1

    def in_use(self) -> int:
        with self._lock:
            return self._used


class _Generation:
    """一代的 Event / 池 / 额度 / 单飞标记。关代后绝不再建池。"""

    def __init__(self, index: int):
        self.index = index
        self.stop_event = threading.Event()
        self.closed = False
        self.admission = _Admission(ADMISSION_LIMIT)
        self.side_inflight: set[str] = set()
        self._pools: dict[str, ThreadPoolExecutor] = {}
        self._pool_lock = threading.Lock()

    def pool(self, key: str, workers: int, name: str) -> ThreadPoolExecutor:
        with self._pool_lock:
            if self.closed:
                raise RuntimeError("官净流该代已关闭")
            pool = self._pools.get(key)
            if pool is None:
                pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix=name)
                self._pools[key] = pool
            return pool

    def shutdown_pools(self) -> None:
        with self._pool_lock:
            pools = list(self._pools.values())
            self._pools.clear()
        for pool in pools:
            pool.shutdown(wait=False, cancel_futures=True)


@dataclass
class _CodeState:
    """单只基金的调度与对账状态(只在 `OfficialStream._lock` 内读写)。"""

    act: dict | None = None                  # 最近一次抓到的 act(只用来算下次到期;重启后还原净值日与到期标记)
    rate_reference: dict | None = None       # 已确认涨幅的完整净值身份；重启后需与盘上数据核对
    fetched_m: float | None = None
    retry_m: float | None = None
    rate_deadline_m: float | None = None     # 只在内存记住正在等待的涨幅期限
    backoff_s: float = 0.0
    inflight: bool = False
    last: dict | None = None                 # 影子「会写下」的最新 act 五字段 + seen_at(落盘;净值日不倒退)
    seen_dates: set = field(default_factory=set)        # 影子见过的净值日(落盘,只留最近几个)
    # 已见净值日从哪天起是完整的(落盘 `seen_from`,v1.15.6):比它早的日期「见没见过」无从得知。"" = 从头完整
    # (本进程新建的基金,或落盘时一个都没裁过);None 只在装回过程中出现(文件里没有这一项,由 `_install` 收尾时定)。
    seen_known_from: str | None = ""
    last_fetch_wall: float = 0.0             # 最近一次抓取成功的墙钟(落盘:重启后按它续上原来的轮询节奏)
    ledger_mirror: dict | None = None
    mirror_ready: bool = False
    mirror_wm: dict | None = None            # 账本镜像水位(落盘;重启后据此从盘上账本还原镜像)
    accepted_ledger: dict = field(default_factory=dict)  # 事件签名 → 墙钟:漏记 / 不一致后按盘上接受进镜像的事件(落盘)
    pair_slots: dict = field(default_factory=dict)    # 净值日 → 上次抓取时盘上的待配对估值槽(pair 前态;落盘)
    pair_orphans: dict = field(default_factory=dict)  # 净值日 → 墙钟:正式流程已弹掉、影子还没决定的槽从何时起留着(落盘)
    # 净值日 → {"sig": 前态那一版的签名, "seq"/"at": 最近一次在盘上看到这一版的轮次 / 墙钟, "later": [之后在盘上看到的较新版本]}
    # (落盘,软信息)。只用来证明「影子手里那一版比正式流程配对时用的那一版旧」(见 `_stale_slot_check`),不参与任何预测。
    pair_slot_seen: dict = field(default_factory=dict)
    missed_days: dict = field(default_factory=dict)   # 已判 actual 漏记的净值日 → 墙钟(落盘;之后影子看到该日记「追上」)
    row_snapshots: dict = field(default_factory=dict)   # owner → 上次盘上行(settle 消失检测与底行模板;有待结算 / 补回项的落盘)
    settle_restored: dict = field(default_factory=dict)  # "owner|逐笔身份" → [(容器, 条目, since)] 已消失、尚未预测的补回项(24 h 过期;落盘)
    settle_active: dict = field(default_factory=dict)    # "owner|逐笔身份" → 队列里已预测且尚未消失的笔数(落盘)
    # 「已处理」标识(落盘,不随决策淘汰丢失):值 = 登记墙钟,超过保留期且盘上已不见才剪。
    handled_ledger: dict = field(default_factory=dict)  # 事件签名 → 墙钟
    handled_settle: dict = field(default_factory=dict)  # "owner|逐笔身份" → [登记墙钟](长度 = 已预测笔数)
    settle_baselines: dict = field(default_factory=dict)  # "owner|逐笔身份" → 首次见到时的流水基线(落盘)
    settle_claims: dict = field(default_factory=dict)     # "owner|history_key" → [{"o": 被认领的同键流水序号, "at": 墙钟, "seq": 轮次}](落盘)
    history_seen: dict = field(default_factory=dict)      # owner → {流水内容签名: 笔数}(有待结算项 / 未结案结算决策时跟踪,落盘)
    min_pending: dict = field(default_factory=dict)       # "owner|逐笔身份" → 两次抓取之间扫描看到的最少笔数(识别先消失又出现的同身份新单;落盘)
    pair_decided: dict = field(default_factory=dict)    # 净值日 YYYYMMDD → 墙钟
    # 以下对账基线与「已看到 / 已判定」登记 v1.15.5 起全部落盘:重启后不再把盘上现状当成新基线照单全收,
    # 重启前看到、还没判定的差异重启后接着判(见 `_state_extra` / `_install_extra`)。
    baseline_done: bool = False
    # 互认份额：影子上次做账本干跑时盘上还没有主流程写下的首见日(落盘)。扫描看到首见日出现时立即重取一次，
    # 不等长周期到期：主流程建基线用的可能是比影子手里更早的净值日，同一天稍后它就会记下影子已经见过的那一天。
    baseline_wait: bool = False
    base_actual_dates: set = field(default_factory=set)
    base_ledger_sigs: set = field(default_factory=set)
    base_history_dates: set = field(default_factory=set)
    prev_pending: dict = field(default_factory=dict)      # owner → Counter(逐笔身份)(上次盘上)
    gone_pending: Counter = field(default_factory=Counter)  # "owner|逐笔身份" → 累计消失笔数
    settle_missed: Counter = field(default_factory=Counter)  # "owner|逐笔身份" → 已判 missed 笔数
    noticed: dict = field(default_factory=dict)           # 盘上「影子未预测」项 → 首次看到墙钟
    reported: set = field(default_factory=set)            # 已计 missed / unpredicted 的项


@dataclass
class _DiskView:
    """一次对账读到的盘上状态(全部是拷贝)。"""

    entry: dict | None = None                  # 正式流程会读到的缓存 entry(过期字段已剔,干跑用);没有 / 全剔空 = None
    entry_ts: float | None = None              # 盘上官方净值的写入时间戳(没有则取分片文件修改时间)
    ledger: dict | None = None
    rows: dict = field(default_factory=dict)   # owner → 该 code 行(深拷贝)
    unreadable: set = field(default_factory=set)       # 本轮读取不稳定而没读到的 owner(不是账户消失)
    actual: Mapping | None = None              # 盘上的官方净值,原样(过了有效期也在,对账用;v1.15.6)
    actual_fresh: bool = False                 # 上面那份在正式流程眼里是否还在有效期内


class OfficialStream:
    """官净流影子。`start()` / `stop()` 幂等,线程 daemon。时钟 / 抓取 / 今天可注入(测试用)。"""

    def __init__(self, *, fetch_raw=None, wall=time.time, mono=time.monotonic, today=None,
                 path_fn=shadow_file_path, writer_factory=None):
        self._fetch_raw_fn = fetch_raw
        # 写权模式(W1 / W3):写入流水线 `official_writer.OfficialWriter`;影子模式下为 None。
        self._writer_factory = writer_factory
        self._writer = None
        self._writer_failure: str | None = None     # 最近一次写权启动失败的原因(供运维核对)
        self._wall = wall
        self._mono = mono
        self._today_fn = today
        self._path_fn = path_fn
        self._lock = threading.Lock()          # 生命周期 + 全部运行态;区间内无 IO(stop / 写影子文件 / 调度 / stats 从不等文件锁)
        # 读盘串行锁(Review R15 / R16):喂状态的读盘(抓取的串行读、全量扫描逐 code、代码集合刷新、启动读代码集合)从「读盘」
        # 到「进 _lock 把状态改完」全程持有它,两次喂状态的读盘不可能交错,所以没有「哪次读到的更新」要判。锁序固定
        # _disk_lock → _lock,反向绝不出现;stop() / _persist / _tick / stats 只取 _lock,不会被这把锁里的文件 IO(CACHE_LOCK /
        # state_file_lock / 旧 schema 迁移时的 store.lock)拖住。锁外为取价看盘的那一眼不取它。
        self._disk_lock = threading.Lock()
        # 生命周期 + 写影子文件的互斥边界(可重入):start() 读入→装回→起线程、stop() 关代→最终写盘全程持有,
        # _persist 取它之后才核本代是否有效再写 —— 已关闭的一代绝不可能在新一代读入之后再写回旧计数。
        # 调度线程从不取它(stop() 持锁 join 调度线程不会死锁)。
        self._persist_lock = threading.RLock()
        # 资金表只读 memo:funds.json 路径 → (文件身份, FundTable)。身份不变只付一次 stat,变了才重载。
        self._tables_lock = threading.Lock()    # 叶子锁,区间内无 IO
        self._tables_memo: dict[str, tuple] = {}
        self._thread: threading.Thread | None = None
        self._generation = _Generation(0)
        self._reset_state()

    # ── 状态 ──────────────────────────────────────────────────────────
    def _reset_state(self) -> None:
        self._engine_obj: _ShadowEngine | None = None
        self._codes: dict[str, _CodeState] = {}
        self._write_first_seen: dict[str, tuple] = {}  # 仅本代重试共享首次观测时刻
        self._decisions: list[dict] = []
        self._mismatches: list[dict] = []
        self._late: list[float] = []
        self._counters: dict[str, int] = {}
        self._warned: set = set()
        self._next_id = 1
        self._dirty = False
        self._loaded = False
        self._generation_started_at = None
        self._last_codeset_m = None
        self._last_codeset_add_m = None
        self._last_scan_m = None
        self._last_persist_m = None
        self._last_summary_m = None
        self._last_fetch_ms = 0.0
        self._bucket = _TokenBucket(rps_limit(), self._mono())
        # 对账「轮次号」:每次读盘对账(抓取 / 全量扫描)在串行读盘后、锁内处理前 +1,落盘续增。基线与认领都记轮次号,
        # 「认领轮次 > 基线轮次」才算基线之后的认领(同一轮里认领的行必在那轮的盘上快照里 = 在基线里)。
        self._pass_seq = 0
        self._owner_codes: dict[str, set] = {}   # owner → 最近一次成功读取的持仓代码集合
        # v1.15.5:盘上有、影子没预测的配对明细(原先只有计数);逐披露日汇总(披露日 → 每只基金四类各一位 + 当日计数)。
        self._unpredicted: list[dict] = []
        self._days: dict[str, dict] = {}
        # 模式切换边界(写权模式运行过之后再以影子模式启动):已见过的写权待办写者代次、已记下的边界、
        # 本段第一条决定的序号(更早的决定不再为本段的漏记 / 无预测作证,见 `_apply_mode_boundary`)。
        self._write_gen = 0
        self._boundaries: list[dict] = []
        self._segment_floor = 0
        self._written_sig = None                 # 上次写进文件的「硬」内容摘要(内容没变就不重写)
        self._last_write_m = None
        self._scan_ms = 0.0                      # 最近一轮全量扫描耗时
        self._disk_wait_ms_max = 0.0             # 抓取等读盘串行锁的最长一次(本次启动以来)

    def _count(self, key: str, n: int = 1) -> None:
        self._counters[key] = self._counters.get(key, 0) + n

    def _engine(self) -> _ShadowEngine:
        if self._engine_obj is None:
            self._engine_obj = _ShadowEngine()
        return self._engine_obj

    def _fetch_raw(self, code, gen: _Generation | None = None):
        if self._fetch_raw_fn is not None:
            return self._fetch_raw_fn(code)
        if self._writer is not None and hk_mutual.is_mutual(code):
            # 写权模式:周期不再取官净,互认份额改走正式取数(目录、副源窗口、分红与核实证据都在这里刷新,
            # 会话与周期相同);停机即不发。逐请求限速:调度已扣第一枚令牌,之后每个请求各等一枚。
            # 披露时刻观测与周期原路径一致补记。
            from core import disclosure_timing
            started = time.time()
            calls = {"n": 0}

            def on_request():
                if gen is not None and gen.stop_event.is_set():
                    return False
                calls["n"] += 1
                if calls["n"] == 1 or gen is None:
                    return True
                return self._wait_token(gen)

            rows = FETCHER.get_nav_raw(code, page_size=3, on_request=on_request)
            if rows:
                disclosure_timing.observe(code, rows, started)
            return rows
        if hk_mutual.is_mutual(code):
            # 仅用已核验的本地目录，不补抓目录或副源；缺目录等主轮刷新。
            return hk_mutual.shadow_latest(_shadow_session(), code,
                                           lambda: gen is None or not gen.stop_event.is_set())
        # 专用会话:不自动重试、不跟随跳转 → 一次抓取恰好一次 HTTP = 调度已扣的那一枚令牌(final_consistency P2);停机即不发。
        return FETCHER.get_nav_raw(code, page_size=3, session=_shadow_session(),
                                   on_request=lambda: gen is None or not gen.stop_event.is_set())

    def _today(self) -> str:
        if self._today_fn is not None:
            return self._today_fn()
        return today_bjt().strftime("%Y-%m-%d")

    def _today_date(self):
        try:
            return datetime.strptime(self._today(), "%Y-%m-%d").date()
        except (TypeError, ValueError):
            return today_bjt()

    def _live(self, gen: _Generation) -> bool:
        """调用方须持 `_lock`:本代是否仍是现任且未关。"""
        return gen is self._generation and not gen.closed

    def _is_regress(self, st: _CodeState, act) -> bool:
        """调用方持 `_lock`:这次响应的净值日是否比影子已记下的还早(上游回退)。判据与正式流程写回前的日期守卫
        (`official_guard.decide`,来源 = 网络)完全相同:已记下的那份基础有效且候选日期更早 → 不采用。"""
        return not official_guard.decide(st.last, act, from_network=True, today=self._today_date()).accept

    def _day_bump(self, wall, key: str, n: int = 1) -> None:
        """调用方持 `_lock`:逐披露日汇总里某一天的计数 +n。"""
        day = _day_of(wall)
        if day:
            bucket = self._days.setdefault(day, {})
            bucket[key] = int(bucket.get(key) or 0) + n

    def _day_mark(self, wall, code: str, kind: str, char: str, *, fold: bool = False, adj: str | None = None) -> None:
        """调用方持 `_lock`:把某披露日某基金某一类的结果记成 `char`。直接登记(`fold=False`)只升不降;
        按现存决定汇总(`fold=True`)时,原先是「未结案」的位直接换成现状,已结案的位仍只升不降。

        `adj`:扣除自动归类(配对旧槽)之后这一位该记什么(缺省 = 与 `char` 相同)。两者第一次不同时,当天这只基金
        另起一份「扣除后」的标记 `codes_adj[code]`(从原始标记抄起),之后两份按同一规则各记各的;原始标记不受影响。"""
        day = _day_of(wall) if not isinstance(wall, str) else wall
        if not day or kind not in _KIND_POS or char not in _DAY_RANK:
            return
        if adj is None or adj not in _DAY_RANK:
            adj = char
        bucket = self._days.setdefault(day, {})
        codes = bucket.setdefault("codes", {})
        adjusted = bucket.get("codes_adj") if isinstance(bucket.get("codes_adj"), dict) else None
        if adj != char and (adjusted is None or code not in adjusted):
            if adjusted is None:
                adjusted = bucket["codes_adj"] = {}
            cur = codes.get(code)
            adjusted[code] = cur if isinstance(cur, str) and len(cur) == len(KINDS) else "-" * len(KINDS)
        for marks, value in ((codes, char), (adjusted, adj)):
            if marks is None or (marks is adjusted and code not in marks):
                continue
            cur = marks.get(code)
            if not isinstance(cur, str) or len(cur) != len(KINDS):
                cur = "-" * len(KINDS)
            pos = _KIND_POS[kind]
            old = cur[pos] if cur[pos] in _DAY_RANK else "-"
            if fold and old in _DAY_OPEN:
                new = value
            else:
                new = value if _DAY_RANK.index(value) > _DAY_RANK.index(old) else old
            if new != cur[pos]:
                marks[code] = cur[:pos] + new + cur[pos + 1:]

    def _note_caught_up(self, code: str, st: _CodeState, date_key: str, now_wall: float) -> None:
        """调用方持 `_lock`:此前判过 actual 漏记的净值日,影子现在看到了 —— 记一次「追上」并在那条漏记上注明时刻
        (漏记计数只增不减,追上另计 `missed_caught_up_actual`)。"""
        if date_key not in st.missed_days:
            return
        del st.missed_days[date_key]
        self._count("missed_caught_up_actual")
        self._dirty = True
        for item in (*self._decisions, *self._mismatches):
            if (item.get("kind") == "actual" and item.get("code") == code and item.get("status") == "missed"
                    and _ymd(item.get("date")) == date_key and "caught_up_at" not in item):
                item["caught_up_at"] = now_wall

    # ── 生命周期 ──────────────────────────────────────────────────────
    def start(self) -> bool:
        """起调度线程。关闭 / builder / 已在跑 → False。`"shadow"` 下先同步读一次影子文件与代码集合。

        `"1"`(写权):先在持久待办里登记为唯一写者(读不出来或登记失败 → 报告不可用并返回 False,
        不会退回影子去抢写);影子文件保留供审计,不装回。抓到可用官净交给写入流水线,定时做到期结算与续期。"""
        current = mode()
        if current not in (MODE_SHADOW, MODE_WRITE) or is_builder():
            return False
        with self._persist_lock:
            if current == MODE_WRITE:
                with self._lock:
                    if self._thread is not None and self._thread.is_alive():
                        return False
                writer = self._make_writer()
                if not writer.start():
                    self._writer_failure = writer.stats().get("unavailable") or "start_failed"
                    logger.error("官净流写权未启动:%s", self._writer_failure)
                    return False
                self._writer_failure = None
                self._writer = writer
                if not self._start_locked():
                    writer.stop()
                    self._writer = None
                    return False
                return True
            self._writer = None
            return self._start_locked()

    def write_state(self) -> dict:
        """写权状态的无锁读数(只读属性,不取任何锁、不做 IO;供 /readyz 探活)。

        `available`:写权已登记且没有因代次被取代、待办读不出等原因停写。`unavailable`:原因码(启动失败或运行中停写)。
        `backlog`(写者在时):最近一拍的结算积压计数,只有数目和时刻,不带账户与基金代码。
        `round_done_at`(写者在时):定时工作上一次完整做完的时刻(启动时从登记那刻算起);执行线程卡在锁上、抛异常或
        根本没被调度时它都停着不动,由探活自己判断过了多久。"""
        writer = self._writer
        if writer is None:
            return {"available": False, "unavailable": self._writer_failure}
        reason = getattr(writer, "_unavailable", None)
        available = bool(getattr(writer, "_gen", None) is not None and reason is None)
        return {"available": available, "unavailable": reason, "backlog": dict(getattr(writer, "_backlog", None) or {}),
                "round_done_at": getattr(writer, "_round_done_at", None)}

    def _make_writer(self):
        if self._writer_factory is not None:
            return self._writer_factory(self)
        from core.engine.official_writer import OfficialWriter

        def before_request():
            with self._lock:
                gen = self._generation
                if self._writer is not writer or not self._live(gen):
                    return False
            return self._wait_token(gen)

        writer = OfficialWriter(before_request=before_request)
        return writer

    def _write_one(self, gen, writer, code: str, act: dict, observed_wall: float) -> None:
        """写权:把一份可用官净交给写入流水线。首次观测时刻按「同一笔入账依据」记住,登记失败或步骤失败后的重抓
        沿用它归日(等锁、重试都不推迟)。登记失败、写权不可用或步骤未完成都在 `WRITE_RETRY_SECONDS` 后短间隔重抓,
        不按「抓取成功」等到下一个长 TTL。"""
        from core.engine.official_write_journal import facts_sig
        from core.engine.official_writer import booking_identity
        sig = facts_sig(booking_identity(act))
        with self._lock:
            if not self._live(gen) or writer is not self._writer:
                return
            first = self._write_first_seen.get(code)
            observed = first[1] if first is not None and first[0] == sig else observed_wall
            self._write_first_seen[code] = (sig, observed)
            owners = sorted(owner for owner, codes in self._owner_codes.items() if code in codes)
        # 只调用抓取这一代的实例。换代后旧实例的围栏仍然有效。
        try:
            status = writer.handle(code, act, owners=owners, observed_at=observed).get("status")
        except Exception:  # noqa: BLE001 — 登记前 / 原子保存异常也要短重试，不能让线程池悄悄吞掉
            status = "register_error"
            logger.exception("官净流登记失败 %s，%.0f 秒后重抓", code, WRITE_RETRY_SECONDS)
        with self._lock:
            if not self._live(gen) or writer is not self._writer:
                return
            if status in ("written", "unchanged", "repaired", "rejected", "invalid"):
                self._write_first_seen.pop(code, None)
                return
            if status == "unavailable":
                logger.error("官净流写权不可用,%s 的官净未登记,%.0f 秒后重抓", code, WRITE_RETRY_SECONDS)
            st = self._codes.get(code)
            if st is not None:
                st.retry_m = self._mono() + WRITE_RETRY_SECONDS
                self._count("write_retry")

    def _start_locked(self) -> bool:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._thread = None
            gen = _Generation(self._generation.index + 1)
            self._generation = gen
            self._reset_state()
        # 写权模式不装回影子状态(影子的补回项、待配槽、旧预测与镜像水位一律不导入写权),调度从空开始。
        loaded = self._load_file() if self._writer is None else {}
        codes_exc = None
        with self._disk_lock:                      # 启动读代码集合与紧接着的 _apply_codes 在同一次串行读盘期间(见 _disk_lock 注释)
            try:
                by_owner, failed = self._collect_codes()
            except Exception as exc:  # noqa: BLE001 — 启动不被资金文件读失败拖挂,下一拍旁路重试
                codes_exc = exc
                by_owner, failed = None, set()
            with self._lock:
                if not self._live(gen):
                    gen.shutdown_pools()
                    return False
                try:
                    self._install(loaded)
                except Exception as exc:  # noqa: BLE001 — 影子文件内容异常:从空开始,不拖挂启动
                    logger.warning("官净流影子文件内容无法装回,从空开始: %s", exc)
                    self._reset_state()
                self._generation_started_at = self._wall()
                if by_owner is None:
                    self._count("codeset_errors")
                else:
                    codes, removable = self._merge_owner_codes(by_owner, failed)
                    self._apply_codes(codes, allow_remove=removable)
                    self._last_codeset_m = self._mono()
                    if failed:
                        self._count("codeset_unreadable", len(failed))
                        self._last_codeset_m -= CODESET_REFRESH_SECONDS - 60.0   # 启动时有账户读取失败:60 s 后就重算代码集合
                self._last_scan_m = self._mono()
                self._loaded = True
                thread = threading.Thread(target=self._run, args=(gen,), name="fc-official-stream", daemon=True)
                self._thread = thread
                thread.start()
        if codes_exc is not None:
            logger.warning("官净流影子启动时读取持仓代码失败,稍后重试: %s", codes_exc)
        return True

    def stop(self, timeout: float = 5.0) -> None:
        """先关代(锁内置 closed)、关池,再 join;最后写一次影子文件。join 超时保留线程引用并拒绝重启。
        全程持 `_persist_lock`:旁路里正在写盘的旧代先写完,之后的任何非 final 写入都会看到已关代而放弃。"""
        with self._persist_lock:
            self._stop_locked(timeout)

    def _stop_locked(self, timeout: float) -> None:
        with self._lock:
            thread = self._thread
            gen = self._generation
            gen.closed = True
            gen.stop_event.set()
            loaded = self._loaded
        gen.shutdown_pools()
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        if loaded:
            self._persist(gen, final=True)
        writer, self._writer = self._writer, None
        if writer is not None:
            writer.stop()
        if thread is not None and thread.is_alive():
            logger.warning("官净流影子线程未在 %.1fs 内退出(daemon);保留线程引用,拒绝重启", timeout)
            return
        with self._lock:
            if self._thread is thread:
                self._thread = None

    def is_running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    # ── 调度(零 IO)──────────────────────────────────────────────────
    def _run(self, gen: _Generation) -> None:
        while not gen.stop_event.is_set():
            try:
                wait = self._tick(gen)
            except Exception:  # noqa: BLE001 — 调度线程不能死
                logger.exception("官净流影子调度异常,1s 后重试")
                wait = MIN_SLEEP_SECONDS
            gen.stop_event.wait(wait)

    def _due_m(self, st: _CodeState) -> float:
        """本 code 的到期 monotonic 时刻;TTL 每拍现算(15:00 一过,手里的上一交易日净值即转短 TTL)。"""
        if st.retry_m is not None:
            return st.retry_m
        if st.act is None or st.fetched_m is None:
            return float("-inf")
        return st.fetched_m + self._engine()._official_ttl(st.act)

    def _tick(self, gen: _Generation) -> float:
        """一拍:旁路维护 → 派发到期抓取 → 返回睡多久(1~15 s)。全程无文件 / 网络 IO。"""
        now = self._mono()
        to_submit = []
        limited = False
        with self._lock:
            if not self._live(gen):
                return MAX_SLEEP_SECONDS
            side = []
            if self._last_codeset_m is None or now - self._last_codeset_m >= CODESET_REFRESH_SECONDS:
                side.append("codeset")
            elif self._last_codeset_add_m is None or now - self._last_codeset_add_m >= CODESET_ADD_SECONDS:
                side.append("codeset_add")
            if self._writer is not None:
                # 写权模式:没有影子对账与影子文件;旁路改做续做、到期结算与续期(`OfficialWriter.tick` 自带节流)。
                side.append("write")
            else:
                if self._last_scan_m is None or now - self._last_scan_m >= FULL_SCAN_SECONDS:
                    side.append("scan")
                if self._dirty and (self._last_persist_m is None
                                    or now - self._last_persist_m >= PERSIST_MIN_INTERVAL_SECONDS):
                    side.append("persist")
            due_at = {code: self._due_m(st) for code, st in self._codes.items() if not st.inflight}
            due = sorted((when, code) for code, when in due_at.items() if when <= now)
            for _due, code in due:
                if not gen.admission.try_acquire():
                    self._count("admission_full")
                    limited = True
                    break
                if not self._bucket.try_take(now):
                    gen.admission.release()
                    self._count("rps_limited")
                    limited = True
                    break
                self._codes[code].inflight = True
                to_submit.append(code)
            summary_due = (self._last_summary_m is None
                           or now - self._last_summary_m >= SUMMARY_LOG_INTERVAL_SECONDS)
            if summary_due:
                self._last_summary_m = now
        for job in side:
            self._submit_side(gen, job)
        for code in to_submit:
            try:
                gen.pool("fetch", FETCH_WORKERS, "fc-official-fetch").submit(self._fetch_task, gen, code)
            except RuntimeError:
                gen.admission.release()
                with self._lock:
                    st = self._codes.get(code)
                    if st is not None:
                        st.inflight = False
        if summary_due:
            logger.info("official_stream.shadow %s", self.stats())
        with self._lock:
            if limited:
                return MIN_SLEEP_SECONDS
            pending = [self._due_m(st) for st in self._codes.values() if not st.inflight]
        # 睡过头就赶不上下一次新增检查，也不能及时派发刚加进来的基金。
        limit = min(MAX_SLEEP_SECONDS, CODESET_ADD_SECONDS)
        if not pending:
            return limit
        return max(MIN_SLEEP_SECONDS, min(limit, min(pending) - now))

    def _submit_side(self, gen: _Generation, job: str) -> None:
        with self._lock:
            if not self._live(gen) or job in gen.side_inflight:
                return
            gen.side_inflight.add(job)
            if job in ("codeset", "codeset_add"):
                self._last_codeset_add_m = self._mono()
                if job == "codeset":             # 轻量检查不推后全量核对，否则已删除的基金会一直抓
                    self._last_codeset_m = self._last_codeset_add_m
            elif job == "scan":
                self._last_scan_m = self._mono()
        try:
            # 结算旁路会逐笔联网取精确净值，单独一条线程，不让新增基金检查排在它后面。
            key = "write" if job == "write" else "side"
            gen.pool(key, 1, f"fc-official-{key}").submit(self._side_task, gen, job)
        except RuntimeError:
            with self._lock:
                gen.side_inflight.discard(job)

    def _side_task(self, gen: _Generation, job: str) -> None:
        try:
            if job == "codeset":
                self._refresh_codes(gen)
            elif job == "codeset_add":
                self._refresh_codes(gen, add_only=True)
            elif job == "scan":
                self._full_scan(gen)
            elif job == "persist":
                self._persist(gen)
            elif job == "write":
                with self._lock:
                    writer = self._writer if self._live(gen) else None
                    codes = list(self._codes)
                if writer is not None:
                    writer.tick(codes)  # 持仓暂时读不出时也要续做待办
        except Exception:  # noqa: BLE001 — 旁路失败不影响调度,下个周期再来
            logger.exception("官净流影子旁路任务 %s 异常", job)
        finally:
            with self._lock:
                gen.side_inflight.discard(job)

    # ── 代码集合 ──────────────────────────────────────────────────────
    def _iter_tables(self, failed=None) -> list:
        """全部 owner 的 `(username, FundTable | None)`;延迟导入:import 本模块零副作用。

        喂状态的调用(抓取的串行读、全量扫描、代码集合刷新)都在调用方持读盘串行锁 `_disk_lock` 时进来(`_lock` 外),读到
        什么就随即进 `_lock` 处理完,两次读盘不可能交错,所以没有「哪次读到的更新」要判:不取顺序号、不比任何时间戳
        (Review R15 / R16 后的串行化模型)。本函数自己只取叶子锁 `_tables_lock`。按 `store.funds_file` 的文件身份(`config._funds_file_identity`:dev/ino/mtime_ns/ctime_ns/size)
        memo:身份不变直接复用上次的表,变了才 `load_funds_table()`;读前 / 读后身份必须一致,返回的内容才真正对应那一刻的
        文件(Review R9 P1-2),不一致重读最多 3 次。仍不稳定、表损坏(status 非 ok)、单账户读取抛异常(权限等)都记入
        `failed`(调用方据此区分「读取失败」与「账户消失」),其它账户照常。funds.json 不存在 = 该账户没有持仓:要求两次观察
        之间目录身份一致且文件仍不存在(Review R13 P1-1),否则同样记入 `failed`;返回 `(username, None)`。
        表与行只读:调用方要改必须先深拷贝。
        """
        from core.user_store import iter_user_stores
        out = []
        live = set()
        for store in iter_user_stores():
            try:
                before = config._funds_file_identity(store.funds_file)   # 只把 FileNotFoundError 当「不存在」;其它异常走 except
                if before is None:
                    dir_before = config._funds_file_identity(store.funds_file.parent)
                    still_missing = config._funds_file_identity(store.funds_file) is None
                    dir_after = config._funds_file_identity(store.funds_file.parent)
                    if dir_before is None or dir_after != dir_before or not still_missing:
                        if failed is not None:
                            failed.add(store.username)
                        continue
                    out.append((store.username, None))
                    continue
                key = str(store.funds_file)
                live.add(key)
                with self._tables_lock:
                    cached = self._tables_memo.get(key)
                table = cached[1] if cached is not None and cached[0] == before else None
                if table is None:
                    for _attempt in range(3):
                        before = config._funds_file_identity(store.funds_file)
                        if before is None:
                            break                            # 刚被删:本轮按读取失败处理,下次再走缺文件分支
                        loaded = store.load_funds_table()
                        if config._funds_file_identity(store.funds_file) == before:
                            table = loaded
                            with self._tables_lock:
                                self._tables_memo[key] = (before, table)
                            break
                    if table is None:
                        with self._tables_lock:
                            self._tables_memo.pop(key, None)
                        if failed is not None:
                            failed.add(store.username)
                        continue
                if table.status != config.FUNDS_STATUS_OK:
                    if failed is not None:
                        failed.add(store.username)   # 文件身份稳定但内容读不出来(损坏):同样是不可读,不是账户消失(R11 P1-3)
                    continue
            except Exception as exc:  # noqa: BLE001 — 单账户读取异常(权限 / IO)只冻结该账户,不拖住其它账户(R12 P2-3)
                logger.debug("官净流影子读取 %s 持仓失败: %s", store.username, exc)
                if failed is not None:
                    failed.add(store.username)
                continue
            out.append((store.username, table))
        with self._tables_lock:
            for key in [k for k in self._tables_memo if k not in live]:
                del self._tables_memo[key]
        return out

    def _collect_codes(self):
        """调用方持 `_disk_lock`(`_lock` 外)。返回 ({owner: 该 owner 本轮读到的持仓代码集合}, 本轮读取失败的 owner 集合)。"""
        failed = set()
        by_owner = {}
        for owner, table in self._iter_tables(failed):
            codes = set()
            by_owner[owner] = codes
            if table is None:
                continue                       # 没有 funds.json:该账户当前没有持仓
            for row in fund_sanitizer.addressable_rows(table.rows):
                code = row.get("code")
                if is_simple_fund_code(code):
                    codes.add(code)
        return by_owner, failed

    def _merge_owner_codes(self, by_owner, failed):
        """调用方持 `_lock`,且 `by_owner` 来自本次仍持有的 `_disk_lock` 期间的 `_collect_codes`(读到即处理,没有晚到的旧结果)。
        按账户保留「最近一次成功读取」的代码集合 —— 读取失败的账户沿用上次,账户目录消失(既不在本轮结果也不在失败集合里)
        才移除;返回 (全部账户的并集, 能否按并集删基金)。失败账户从未成功读过(如重启后首次读取就失败)时不知道它持有什么,
        本轮只增不删(Review R11 P2-6)。"""
        for owner, codes in by_owner.items():
            self._owner_codes[owner] = set(codes)
        for owner in [o for o in self._owner_codes if o not in by_owner and o not in failed]:
            del self._owner_codes[owner]
        union = set().union(*self._owner_codes.values()) if self._owner_codes else set()
        return union, all(o in self._owner_codes for o in failed)
    def _apply_codes(self, codes, allow_remove=True) -> None:
        """调用方持 `_lock`:新 code 立即到期;消失的 code 停止调度(决策与对账记录保留)。读取失败的账户由
        `_merge_owner_codes` 沿用其上次的代码集合;它从未成功读过时不知道持有什么,`allow_remove=False` 只增不删
        (Review R10 P1-2 / R11 P2-6)。"""
        for code in codes:
            if code not in self._codes:
                self._codes[code] = _CodeState()
        if not allow_remove:
            return
        for code in [c for c in self._codes if c not in codes]:
            if not self._codes[code].inflight:
                del self._codes[code]
    def _refresh_codes(self, gen: _Generation, *, add_only: bool = False) -> None:
        """旁路:持 `_disk_lock` 读全部账户的持仓代码,随即进 `_lock` 合并 / 应用(读盘串行化,见 `_disk_lock` 注释)。

        `add_only`(每 15 秒的轻量检查):新基金立即到期,走原来的抓取额度与限速;不移除任何基金,删掉又马上加回的
        沿用原来的轮询与退避节奏。各账户持有哪些代码照常更新,写后通知随之包含新账户。"""
        with self._lock:
            if not self._live(gen):
                return
        exc_seen = None
        with self._disk_lock:
            try:
                by_owner, failed = self._collect_codes()
            except Exception as exc:  # noqa: BLE001
                exc_seen = exc
                by_owner, failed = None, set()
            with self._lock:
                if not self._live(gen):
                    return
                if by_owner is None:
                    self._count("codeset_errors")
                else:
                    if failed and not add_only:  # 计数口径仍是「每次全量核对」，不因检查变密而虚增
                        self._count("codeset_unreadable", len(failed))
                    codes, removable = self._merge_owner_codes(by_owner, failed)
                    self._apply_codes(codes, allow_remove=removable and not add_only)
        if exc_seen is not None:
            logger.log(logging.DEBUG if add_only else logging.WARNING, "官净流影子刷新持仓代码失败,沿用旧集合: %s", exc_seen)

    def _fetch_task(self, gen: _Generation, code: str) -> None:
        started_m = self._mono()
        started_wall = self._wall()
        act = None
        try:
            try:
                act, _diag = official_fetch.parse_official_records(
                    self._fetch_raw(code, gen), today=self._today_date(), mutual=hk_mutual.is_mutual(code),
                )
            except Exception as exc:  # noqa: BLE001 — 上游任何异常都按失败退避
                logger.debug("官净流影子抓取失败 %s: %s", code, exc)
                act = None
            elapsed_ms = (self._mono() - started_m) * 1000.0
            if act is None:
                self._commit_failure(gen, code, elapsed_ms)
                return
            self._handle_success(gen, code, act, started_wall, elapsed_ms)
        finally:
            gen.admission.release()
            with self._lock:
                st = self._codes.get(code)
                if st is not None and gen is self._generation:
                    st.inflight = False

    def _commit_failure(self, gen: _Generation, code: str, elapsed_ms: float) -> None:
        with self._lock:
            if not self._live(gen):
                return
            self._count("fetch_attempts")
            self._count("fetch_errors")
            self._last_fetch_ms = elapsed_ms
            st = self._codes.get(code)
            if st is None:
                return
            now_m = self._mono()
            if st.rate_deadline_m is not None:
                st.retry_m = official_fetch.rate_retry_at(st.rate_deadline_m, now_m)
            else:
                st.backoff_s = (BACKOFF_BASE_SECONDS if st.backoff_s <= 0
                                else min(BACKOFF_MAX_SECONDS, st.backoff_s * 2))
                st.retry_m = now_m + st.backoff_s
            self._dirty = True

    def _handle_success(self, gen: _Generation, code: str, act: dict, started_wall: float,
                        elapsed_ms: float) -> None:
        now_wall = self._wall()
        with self._lock:
            if not self._live(gen):
                return
            self._count("fetch_attempts")
            self._last_fetch_ms = elapsed_ms
            st = self._codes.get(code)
            if st is None:
                return
            now_m = self._mono()
            regress = self._is_regress(st, act)
            deadline = None if regress else self._engine()._rate_pending_deadline(code, act, now_m)
            deferred = deadline is not None and now_m < deadline
            st.rate_deadline_m = deadline if deferred else None
            st.retry_m = official_fetch.rate_retry_at(deadline, now_m) if deferred else None
            st.backoff_s = 0.0
            if not deferred:
                if deadline is not None and official_fetch.same_nav_with_rate(st.rate_reference, act):
                    act = {**act, "rate": st.rate_reference["rate"]}
                if not regress:
                    st.rate_reference = act if act.get("rate") is not None else None
                st.act = act
                st.fetched_m = now_m
                st.last_fetch_wall = now_wall
            view = _actual_view(act)
            date_key = _ymd(act.get("date"))
            # 上游回退(这次响应的净值日比影子已记下的还早,v1.15.5):整次响应不采用 —— 不记决定、不动任何前态,
            # 只按它的净值日继续短间隔轮询(上面的 `st.act`),等上游恢复。原先会记一条旧净值日的决定并把 `last` 退回去。
            if regress:
                self._count("regress_ignored")
                self._day_bump(now_wall, "regress")
            elif not deferred:
                if date_key:
                    st.seen_dates.add(date_key)
                    self._note_caught_up(code, st, date_key, now_wall)
                changed = st.last is None or not _same({k: st.last.get(k) for k in _ACTUAL_FIELDS}, view)
                if changed:
                    decision = {"kind": "actual", "code": code, **_jsonable(view), "seen_at": now_wall}
                    if st.last is None:
                        # 影子第一次看到这只基金:这条只是拿盘上现有净值做一次基线核对,不是新披露,不计落后时长。
                        decision["baseline"] = True
                    st.last = {**_jsonable(view), "seen_at": now_wall}
                    self._supersede_open(code, "actual", view.get("date"), now_wall)
                    self._add_decision(decision)
            self._dirty = True
            # 结算 gap 取价要出网,只能在锁外做;它只需要知道「哪些待结算项要取哪天的价」,用此刻的快照 / 补回项即可
            prev_rows = dict(st.row_snapshots)
            restored_in = {k: list(v) for k, v in st.settle_restored.items()}
            active_in = dict(st.settle_active)
            writer = self._writer
        if writer is not None:
            # 写权模式:上游回退与涨跌幅待补都不写(下一拍按短间隔重抓);其余交给写入流水线,锁外执行。
            if not (regress or deferred):
                self._write_one(gen, writer, code, act, now_wall)
            return
        if regress or deferred:
            self._reconcile_only(gen, code, now_wall, remember_inputs=deferred, observed_act=act)
            return
        # 两把锁外:只为「要给哪些待结算项取价」看一眼盘面(这一眼读到的东西不进任何状态),再出网取价(逐请求限速)。
        navs = None
        try:
            peek = self._read_disk(code)
            navs = self._prefetch_gap_navs(gen, code, act, peek, prev_rows, restored_in, active_in, now_wall)
        except Exception as exc:  # noqa: BLE001 — 取价失败只影响本次结算干跑(本轮不判结算漏预测),不连累其它项
            with self._lock:
                if self._live(gen):
                    self._count("decision_errors")
            logger.warning("官净流影子 navs 干跑异常 %s: %s", code, exc)
        # 串行读盘(持 _disk_lock,_lock 外)→ 锁内账本 / 结算 / 配对干跑 → 对账一气做完:与扫描、代码集合刷新对同一状态的改动
        # 天然串行,不存在「晚返回的旧盘面」(见 _disk_lock 注释)。三项干跑都是纯计算、零网络。
        waited_from = time.monotonic()
        with self._disk_lock:
            waited_ms = (time.monotonic() - waited_from) * 1000.0
            try:
                disk = self._read_disk(code)
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    if self._live(gen):
                        self._count("decision_errors")
                logger.warning("官净流影子读盘失败 %s: %s", code, exc)
                return
            with self._lock:
                if not self._live(gen):
                    return
                st = self._codes.get(code)
                if st is None:
                    return
                self._disk_wait_ms_max = max(self._disk_wait_ms_max, waited_ms)
                self._pass_seq += 1
                seq = self._pass_seq
                excluded = self._excluded_owners(disk)
                self._discard_early_removals(st, disk, act)
                disk_act = disk.actual
                disk_day = _ymd(disk_act.get("date")) if isinstance(disk_act, Mapping) else ""
                if disk_day and date_key and date_key < disk_day:
                    # 盘上已是更新的净值日,影子这次拿到的还是旧的:只计数。漏记要等宽限期过后仍没追上才判(见 MISSED_GRACE_SECONDS)。
                    self._count("lag_fetches")
                    self._day_bump(now_wall, "lag")
                try:
                    ledger = self._decide_ledger(code, act, disk, st)
                except Exception as exc:  # noqa: BLE001 — 单项干跑失败不连累其它项
                    ledger = None
                    self._count("decision_errors")
                    logger.warning("官净流影子 ledger 干跑异常 %s: %s", code, exc)
                if ledger is not None:
                    st.mirror_ready = True
                    st.ledger_mirror = ledger["mirror"]
                    st.mirror_wm = _mirror_wm(st.ledger_mirror)
                    st.baseline_wait = hk_mutual.is_mutual(code) and not self._has_baseline(disk)
                    # 已登记过的事件不再出第二条决定(镜像按盘上重新对齐、或重启后从盘上还原时,会把还没被正式流程写下的
                    # 那条预测再算出来一遍;它的决定还在等对账)。
                    fresh = [event for event in ledger["events"] if _sig(event) not in st.handled_ledger]
                    if fresh:
                        for event in fresh:
                            st.handled_ledger.setdefault(_sig(event), now_wall)
                        self._add_decision({"kind": "ledger", "code": code, "date": fresh[-1].get("nav_date"),
                                            "events": fresh, "seen_at": now_wall})
                # settle_blind:本轮没有结算预测机会的项(`owner|pid` = 该项缺价;`owner|` = 该账户干跑异常;None = 全部:取价阶段
                # 整体失败,navs=None),它们的结算漏预测本轮不判(Review R16 P1 / R18 P1-2),由 _decide_settle 报回。取价阶段
                # 整体失败时记账照常落地、干跑按「没有补到价」进行(Review R19 P1:本轮新看到的订单不能丢)。
                try:
                    settle_blind = self._decide_settle(code, act, disk, st, seq, navs, excluded, now_wall)
                except Exception as exc:  # noqa: BLE001 — 结算干跑失败不连累对账
                    settle_blind = None
                    self._count("decision_errors")
                    logger.warning("官净流影子 settle 干跑异常 %s: %s", code, exc)
                try:
                    pair = self._decide_pair(code, act, disk, st, now_wall)
                except Exception as exc:  # noqa: BLE001
                    pair = None
                    self._count("decision_errors")
                    logger.warning("官净流影子 pair 干跑异常 %s: %s", code, exc)
                if pair is not None:
                    st.pair_slots = pair["slots"]
                    st.pair_orphans = pair["orphans"]
                    if pair["expired"]:
                        self._count("pair_slots_expired", pair["expired"])
                    if pair["decision"] is not None:
                        for day in pair["decided"]:
                            st.pair_decided.setdefault(day, now_wall)
                        self._add_decision({"kind": "pair", "code": code, **pair["decision"], "seen_at": now_wall})
                self._reconcile_code(code, st, disk, now_wall, fetch_started=started_wall, seq=seq, excluded=excluded,
                                     settle_blind=settle_blind, shadow_act=act)

    def _reconcile_only(self, gen: _Generation, code: str, now_wall: float, *, remember_inputs=False, observed_act=None) -> None:
        """这次抓取没有带来可用的新信息(上游回退或涨跌幅待补)时,只做一次与全量扫描同样的只读对账:推进未结案决定、登记盘上新出现的项,
        不判漏记(没有新的预测机会)。"""
        with self._disk_lock:
            try:
                disk = self._read_disk(code)
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    if self._live(gen):
                        self._count("decision_errors")
                logger.warning("官净流影子读盘失败 %s: %s", code, exc)
                return
            with self._lock:
                if not self._live(gen):
                    return
                st = self._codes.get(code)
                if st is not None:
                    excluded = self._excluded_owners(disk)
                    self._discard_early_removals(st, disk, observed_act)
                    if remember_inputs:
                        # 重启只还原了 last 的五字段。盘上同笔、同涨幅才能取其完整前态核对累计净值 / 分红。
                        if (st.rate_reference is None and st.last and st.last.get("rate") is not None
                                and isinstance(disk.actual, dict) and _same(_actual_view(st.last), _actual_view(disk.actual))):
                            st.rate_reference = disk.actual
                        # 在等待补齐时，正式流程可能先入账、弹槽、结算。留下实际读到的前态供下次干跑。
                        if not st.mirror_ready:
                            st.ledger_mirror = self._rebuild_mirror(code, disk.ledger, st)
                            st.mirror_wm = _mirror_wm(st.ledger_mirror)
                            st.mirror_ready = True
                        slots = (disk.entry or {}).get("pending_estimates")
                        if isinstance(slots, dict):
                            st.pair_slots.update(copy.deepcopy(slots))
                        self._decide_settle(code, None, disk, st, self._pass_seq + 1, {}, excluded, now_wall)
                    self._reconcile_code(code, st, disk, now_wall, excluded=excluded)

    def _read_disk(self, code: str) -> _DiskView:
        '只读 API 取盘上状态,全部深拷贝:缓存 entry、账本项、各 owner 的该 code 行。'
        view = config.load_cache_raw_view((code,))
        raw_entry = view.get(code)
        entry = copy.deepcopy(dict(raw_entry)) if isinstance(raw_entry, Mapping) else None
        entry_ts = None
        actual, actual_fresh = None, False
        if entry is not None:
            now_wall = self._wall()
            raw_act = hk_mutual.verified_actual(code, entry.get("actual"))
            if isinstance(raw_act, Mapping):
                actual = raw_act
                actual_fresh = not cache_schema.field_expired(entry, cache_schema.ACTUAL, now_wall)
            ts = entry.get("actual_ts")
            if isinstance(ts, (int, float)) and not isinstance(ts, bool):
                entry_ts = float(ts)
            else:
                try:
                    entry_ts = quant_cache_store.entry_path(config.CACHE_FILE, code).stat().st_mtime
                except (OSError, ValueError):
                    entry_ts = None
            # 剔的只是 entry 这个字典里的键;上面取出的 `actual` 是独立对象,不受影响。
            cache_schema.clean_expired_entry(entry, now_wall)
            if not entry or entry.keys() == {"expired_actual"}:  # 仅日期下限，没有可干跑的估值输入
                entry = None
        ledger_view = nav_confirm_log.load_log_view((code,))
        funds = ledger_view.get("funds") if isinstance(ledger_view, dict) else None
        ledger = funds.get(code) if isinstance(funds, dict) else None
        unreadable = set()
        rows = {}
        for owner, table in self._iter_tables(unreadable):
            if table is None:
                continue
            for row in table.writable:
                if isinstance(row, Mapping) and row.get("code") == code:
                    rows[owner] = copy.deepcopy(row)
                    break
        return _DiskView(entry=entry, entry_ts=entry_ts, ledger=ledger if isinstance(ledger, dict) else None,
                         rows=rows, unreadable=unreadable, actual=actual, actual_fresh=actual_fresh)
    def _rebuild_mirror(self, code, ledger, st: _CodeState):
        """调用方持 `_lock`:影子还没有内存镜像时(启动后首次抓取)给出它的前态(只读 `st`)。

        影子以前建过镜像(有落盘水位 `mirror_wm`)→ 从盘上账本还原:只留影子「已知」的事件(基线里的、自己预测过的、
        分叉后按盘上接受的),补上自己预测了、正式流程还没写下的,再把「上次看到」换回水位。停机前后正式流程先写下的事件
        不在其中,影子接着照常预测、照常对账(原先重启后直接拿盘上账本当镜像,这些事件就再也不会被预测,也不记漏记)。
        从没建过(新基金,或 v1.15.5 之前写的影子文件)→ 按盘上初始化,与原行为相同。"""
        base = copy.deepcopy(ledger) if isinstance(ledger, dict) else None
        wm = st.mirror_wm
        if not isinstance(wm, Mapping) or not isinstance(wm.get("d"), str):
            return base
        known = st.base_ledger_sigs | set(st.handled_ledger) | set(st.accepted_ledger)
        disk_events = [e for e in (base or {}).get("events") or [] if isinstance(e, Mapping)]
        on_disk = {_sig(e) for e in disk_events}
        events = [e for e in disk_events if _sig(e) in known]
        for d in self._decisions:
            if d["code"] == code and d["kind"] == "ledger" and d["status"] in _OPEN:
                events.extend(copy.deepcopy(e) for e in d.get("events") or []
                              if isinstance(e, Mapping) and _sig(e) not in on_disk)
        mirror = dict(base or {})
        mirror.update({"last_seen_date": wm.get("d"), "last_seen_nav": wm.get("n"),
                       "last_seen_rate": wm.get("r"), "events": events})
        # 盘上的证据整理时间属于主流程写下的最新结论，不属于退回水位后的镜像。留着的话，影子这次拿到的记录只要
        # 整理得比它早一点(锁外先抓、锁内后读盘，或时钟轻微回拨)就会被当成旧证据整笔跳过，停机期间主流程写下的
        # 事件再也预测不出来。镜像从这次干跑起记影子自己的。
        mirror.pop(mutual_identity.MUTUAL_ASOF_KEY, None)
        if wm.get("basis"):
            mirror["last_seen_basis"] = wm["basis"]
        else:
            mirror.pop("last_seen_basis", None)
        return mirror

    @staticmethod
    def _has_baseline(disk: _DiskView) -> bool:
        """盘上的账本项有没有主流程写下的互认份额首见日。"""
        floor = disk.ledger.get(_MUTUAL_FLOOR_KEY) if isinstance(disk.ledger, Mapping) else None
        return isinstance(floor, str) and bool(_ymd(floor))

    def _wake_on_baseline(self, st: _CodeState, disk: _DiskView) -> None:
        """调用方持 `_lock`:影子在等主流程的首见日、这次读盘看到它出现了 → 立即重取一次。

        影子比主流程先看到这只份额时不出预测，手里的净值又已是最新，按长周期要睡一整天。主流程建基线用的若是更早的
        净值日，同一天稍后就会把影子已经见过的那一天记下；影子隔天才重取，同一笔的入账日就对不上。
        盘上一直没有首见日的份额不受影响，不会因此多取。"""
        # 扫描只安排重取。干跑读到基线并成功后才清等待标记，避免在途失败或重启吞掉唤醒。
        if st.baseline_wait and self._has_baseline(disk) and not st.inflight and st.retry_m is None:
            st.retry_m = self._mono()
            self._dirty = True

    def _decide_ledger(self, code, act, disk: _DiskView, st: _CodeState):
        """影子私有账本镜像上调 `plan_events`(只读 `st`);还没有镜像时先由 `_rebuild_mirror` 给出前态。"""
        mirror = copy.deepcopy(st.ledger_mirror) if st.mirror_ready else self._rebuild_mirror(code, disk.ledger, st)
        if hk_mutual.is_mutual(code) and isinstance(mirror, dict):
            # 互认份额哪些日子可以入账，由主流程首次看到它那天(首见日)决定。影子比主流程先看到、或升级后两边各自
            # 首次建基线时，两个首见日可能不同，影子就会预测出主流程永远不会记的日子。首见日因此一律取盘上的：
            # 盘上还没有时镜像也不留，这一次按首见只记基线、不出预测；互认份额是逐日对账，晚一次不会丢事件。
            floor = disk.ledger.get(_MUTUAL_FLOOR_KEY) if isinstance(disk.ledger, Mapping) else None
            if isinstance(floor, str) and _ymd(floor):
                mirror[_MUTUAL_FLOOR_KEY] = floor
            else:
                mirror.pop(_MUTUAL_FLOOR_KEY, None)
        today = self._today()
        funds_view = {code: mirror} if isinstance(mirror, dict) else {}
        plan = nav_confirm_log.plan_events(funds_view, {code: act}, today)
        new_mirror = plan.baseline.get(code, mirror)
        if isinstance(new_mirror, dict):
            pruned = {code: new_mirror}
            nav_confirm_log._prune(pruned, today)
            new_mirror = pruned[code]
        events = _jsonable(plan.events_by_code.get(code, []))
        return {"mirror": copy.deepcopy(new_mirror), "events": events,
                "date": events[-1].get("nav_date") if events else None}

    def _wait_token(self, gen: _Generation) -> bool:
        """抓取 worker 里等一枚令牌(最多 `SETTLE_TOKEN_WAIT_SECONDS`,停机即放弃)。不持任何锁。"""
        deadline = time.monotonic() + SETTLE_TOKEN_WAIT_SECONDS
        while True:
            with self._lock:
                bucket = self._bucket if self._live(gen) else None
            if bucket is None:
                return False
            if bucket.try_take(self._mono()):
                return True
            if time.monotonic() >= deadline or gen.stop_event.wait(0.05):
                return False

    def _gap_navs(self, gen, engine, row_copy, cache_copy):
        """多日 gap 的精确结算净值:专用无重试会话,`get_settle_nav` 的**每次 HTTP 之前**先核未停机并扣 1 枚
        令牌(`on_request`),同步调用、不进 `GLOBAL_FETCH_POOL`。入表口径与 `_prefetch_settle_navs` 相同
        (v1.14.3:取到的 `(净值日, dwjz)` 存 `(净值日 YYYYMMDD, dwjz)`,取不到不入表)。返回 `(exact, missing)`:`missing` = **没取到净值的结算日**
        (YYYYMMDD 数字,与逐笔身份里的日期同格式)集合,空集 = 齐全(Review R17 P1-1 / R18 P1-2)—— 拿不到令牌 / 停机就停止继续
        取价(计 `rps_limited`,余下的结算日全部记缺);接口无数据或抛异常则跳过该项继续取其余(计 `settle_nav_unavailable`)。
        缺价的项由结算函数按「精确净值未取到、保留重试」处理,这几笔本轮不判结算漏预测(Review R11 P2-5 / R16 P1)。"""
        exact = {}
        missing = set()
        needed = list(engine._settle_navs_needed([row_copy], cache_copy).items())
        for idx, ((code, sd), settle_date) in enumerate(needed):
            if gen.stop_event.is_set():
                missing.update(k[1] for k, _d in needed[idx:])
                return exact, missing
            denied = []

            def on_request():
                ok = not gen.stop_event.is_set() and self._wait_token(gen)
                if not ok:
                    denied.append(True)
                return ok

            try:
                res = FETCHER.get_settle_nav(code, settle_date, session=_shadow_session(), on_request=on_request)
            except Exception as exc:  # noqa: BLE001 — 与 _prefetch_settle_navs 同口径:取不到保留重试
                logger.debug("官净流影子结算取价失败 %s %s: %s", code, settle_date, exc)
                res = None
            if denied:
                missing.update(k[1] for k, _d in needed[idx:])
                with self._lock:
                    if self._live(gen):
                        self._count("rps_limited")
                return exact, missing
            if res:
                exact[(code, sd)] = (str(res[0]).replace("-", ""), res[1])
            else:
                missing.add(sd)
                with self._lock:
                    if self._live(gen):
                        self._count("settle_nav_unavailable")
        return exact, missing

    def _excluded_owners(self, disk: _DiskView) -> set:
        """调用方持 `_lock`。本轮读取不稳定而没读到的 owner(Review R10 P1-2)一律不看:不记账、不对账、不隔离、不判 missed、
        不剪状态;读盘串行化后不再有「盘面过期」这一类(Review R15)。"""
        excluded = set(disk.unreadable)
        if excluded:
            self._count("unreadable_rows_skipped", len(excluded))
        return excluded

    def _prefetch_gap_navs(self, gen, code, act, disk: _DiskView, prev_rows, restored_in, active_in=None,
                           now_wall=None) -> dict:
        """锁外:按「当前行(锁外看的那一眼 `disk`,只用来决定取什么价)+ 未过期补回项 + 上次盘上已消失项」算出每个 owner
        需要的多日 gap 精确结算净值并出网取价
        (逐请求限速)。该 owner 没有超出 active 的项(没有新东西要干跑)就不出网(Review R11 P2-5)。
        返回 {owner: (exact, missing)}:missing = 没取到净值的结算日(YYYYMMDD)集合,空集 = 齐全。"""
        engine = self._engine()
        active_in = active_in or {}
        now_wall = self._wall() if now_wall is None else now_wall
        navs = {}
        owners = set(disk.rows) | set(prev_rows) | {k.split("|", 1)[0] for k in restored_in}
        for owner in sorted(owners):
            template = _row_template(disk.rows.get(owner), prev_rows.get(owner))
            if template is None:
                continue
            prefix = f"{owner}|"
            restored = {k[len(prefix):]: [x for x in v if now_wall - x[2] < UNCONFIRMED_AFTER_SECONDS]
                        for k, v in restored_in.items() if k.startswith(prefix)}
            # 上次盘上有、这次没有的项可能在锁内记账时被补回(周期先结算 / 撤单),它们的 gap 取价也要先备好
            for pid, entries in _vanished_entries(prev_rows.get(owner), disk.rows.get(owner)).items():
                restored.setdefault(pid, []).extend((c, e, 0.0) for c, e in entries)
            base = _with_restored(template, restored)
            counts = _pending_ids(base)
            if all(n <= int(active_in.get(prefix + pid, 0)) for pid, n in counts.items()):
                continue                      # 全部都已预测、仍挂着:没有新东西要干跑,不出网
            # 只为尚未预测的那些项取价:每个身份先跳过前 active 笔(已预测、仍挂着),它们不该再抢额度(R12 P2-2)
            row_copy = copy.deepcopy(base)
            skip = Counter({pid: int(active_in.get(prefix + pid, 0)) for pid in counts})
            for container, kind, date_key, qty_key in _PENDING_CONTAINERS:
                entries, ok = fund_sanitizer.container_entries(row_copy, container)
                if not ok or not isinstance(row_copy.get(container), list):
                    continue
                kept = []
                for e in entries:
                    pid = _pending_id(kind, e, date_key, qty_key) if isinstance(e, Mapping) else None
                    if pid is not None and skip[pid] > 0:
                        skip[pid] -= 1
                        continue
                    kept.append(e)
                row_copy[container] = kept
            legacy = row_copy.get(_LEGACY_SELL)
            if isinstance(legacy, Mapping):
                pid = _pending_id("sell", legacy, "sell_date", "sell_shares")
                if skip[pid] > 0:
                    skip[pid] -= 1
                    row_copy.pop(_LEGACY_SELL, None)
            entry = copy.deepcopy(disk.entry) if disk.entry is not None else {}
            entry["actual"] = copy.deepcopy(act)
            navs[owner] = self._gap_navs(gen, engine, row_copy, {code: entry})
        return navs

    def _discard_early_removals(self, st: _CodeState, disk: _DiskView, observed_act=None) -> None:
        """第一次看到订单在结算窗前消失时，同步扣掉漏记和补回所用的两份前态。
        扫描可能先于抓取看到撤单；改过的前态照原格式落盘，隔夜或重启也不会复活。
        已有补回项保留首次观察的结论，仍按原时限续接。"""
        today = _ymd(self._today())
        nav_day = max((_ymd(act.get("date")) for act in (disk.actual, st.last, observed_act)
                       if isinstance(act, Mapping)), default="")
        for owner in (st.prev_pending.keys() | st.row_snapshots.keys()) - disk.unreadable:
            previous = st.prev_pending.get(owner, Counter())
            snapshot = st.row_snapshots.get(owner)
            if not previous and not snapshot:
                continue
            current = disk.rows.get(owner)
            counts = _pending_ids(current)
            missing = (previous | _pending_ids(snapshot)) - counts
            early = {}
            for pid in missing:
                kind, _, rest = pid.partition("|")
                day = _ymd(rest.partition("|")[0])
                if kind not in ("buy", "sell") or not day:
                    continue
                wait = settle_wait_reason(today, day, nav_day)
                if wait == "nav_day":
                    # 正式流程可先写成交流水、后写官净缓存。盘上已有当日成交证据时不能判作撤单。
                    if any(row.get("type") == kind and _ymd(row.get("applied_date") or row.get("date")) == day
                           for row in _history_list(current) if isinstance(row, Mapping)):
                        continue
                if wait:
                    early[pid] = counts[pid]
            if not early:
                continue
            for pid, remaining in early.items():
                if previous[pid] > remaining:
                    previous[pid] = remaining
            # 同身份可能有多笔，只去掉内容确实消失的那些，保留仍挂着的原单。
            gone = _vanished_entries(snapshot, current)
            removed = {id(entry) for pid in early for _, entry in gone.get(pid, ())}
            if removed:
                # 锁外预取可能仍持有旧快照，换新行而不原地改容器。
                snapshot = dict(snapshot)
                for container, *_ in _PENDING_CONTAINERS:
                    queue = snapshot.get(container)
                    if isinstance(queue, list):
                        snapshot[container] = [entry for entry in queue if id(entry) not in removed]
                if id(snapshot.get(_LEGACY_SELL)) in removed:
                    snapshot.pop(_LEGACY_SELL)
                st.row_snapshots[owner] = snapshot
            self._dirty = True

    def _decide_settle(self, code, act, disk: _DiskView, st: _CodeState, seq: int, navs: dict, excluded,
                       now_wall: float) -> set:
        """调用方持 `_lock`,直接在 `st` 上记账(Review R10)。每个 owner 行**两段提交**(Review R17 P1-2 / R18 P1-1):
        ① **记账**(消失 / 已预测 / 补回 / active / 基线 / 最少笔数 / 前态快照)只依赖盘面与上次状态,先在局部算完、**无条件写回**
        —— 记的是「这轮看到了什么」:新出现的订单进快照、新消失的订单进补回项,干跑成不成都不丢,下次抓取还能补预测;
        ② **干跑**(纯计算)在「当前行 + 补回项」的深拷贝上依次结算卖出 + 买入(gap 取价已在锁外完成,见 navs),成功才写回它的
        产出(决策 / handled / 预测后调整的补回项与 active);中途抛异常则该账户本轮只有记账落地、整户进 blind、其它账户照常。
        只对**真正结算出 history 行**、且超出 active(队列里已预测、尚未消失的笔数)的部分出决策。

        记账:某身份新消失 v 笔 → 先抵扣 active(consumed = min(v, active)),剩下 v − consumed 笔是「影子没预测到就消失了」
        → 进补回项;active 再按盘上笔数封顶。每条决策带:`pid`、本次新决策内的序号 `seq`、`pending_after`(该笔结算后盘上应剩的
        同身份笔数)、首次见到该身份时的流水基线 `base_first` / `base_day`(重试不推进基线;对账按同键流水的出现序号动态认领,
        基线占前 base_first 个序号)。
        返回本轮**没有预测机会的项**:`owner|pid`(该项要的结算日净值没取到,按项不按账户,Review R18 P1-2)与 `owner|`
        (该账户记账 / 干跑异常,整户);它们的结算漏预测本轮不判(Review R16 P1 / R17 P1)。`navs is None`(锁外预读 / 取价
        阶段整体失败)时记账照常落地、干跑按「一个价都没补到」进行(不需要取价的项照常预测),返回 None = 整轮不判(Review R19 P1)。"""
        engine = self._engine()
        excluded = set(excluded or ())
        blind_all = navs is None
        navs = navs or {}
        blind = set()
        owners = (set(disk.rows) | set(st.row_snapshots) | {k.split("|", 1)[0] for k in st.settle_restored}) - excluded
        for owner in sorted(owners):
            try:
                acct = self._settle_accounting(st, disk, owner, now_wall, seq)
            except Exception as exc:  # noqa: BLE001 — 记账是纯字典运算,异常只可能来自畸形行:该账户本轮不动、整户不判
                blind.add(f"{owner}|")
                self._count("decision_errors")
                logger.warning("官净流影子 settle 记账异常 %s %s(本账户状态保留、本轮不判漏预测): %s", code, owner, exc)
                continue
            self._commit_settle_accounting(st, owner, acct)
            if act is None:                    # 涨跌幅待补期间只记订单前态，不用半成品试算结算
                continue
            try:
                outcome = self._settle_dry_run(engine, code, act, disk, st, seq, navs, now_wall, owner, acct)
            except Exception as exc:  # noqa: BLE001 — 干跑异常:记账已落地(新单 / 消失都记下了),整户本轮不判、下次重算
                blind.add(f"{owner}|")
                self._count("decision_errors")
                logger.warning("官净流影子 settle 干跑异常 %s %s(记账已落地、本轮不判漏预测): %s", code, owner, exc)
                continue
            blind.update(f"{owner}|{pid}" for pid in outcome["blind_pids"])
            self._commit_settle_outcome(st, owner, outcome, now_wall)
        return None if blind_all else blind

    def _settle_accounting(self, st: _CodeState, disk: _DiskView, owner: str, now_wall: float, seq: int) -> dict:
        """只读 `st`、不写:算出该 owner 本轮的记账结果(见 `_decide_settle` ①)。"""
        prefix = f"{owner}|"
        current = disk.rows.get(owner)
        prev = st.row_snapshots.get(owner)
        template = _row_template(current, prev)
        cur_n = _pending_ids(current) if current is not None else Counter()
        prev_n = _pending_ids(prev) if prev is not None else Counter()
        vanished = _vanished_entries(prev, current)
        pids = set(cur_n) | set(vanished) | {k[len(prefix):] for k in st.settle_restored if k.startswith(prefix)}
        restored = {}
        active = {}
        refreshed = set()
        expired = 0
        for pid in pids:
            key = prefix + pid
            act_n = int(st.settle_active.get(key, 0))
            gone = vanished.get(pid, [])
            # 两次抓取之间「先消失、又出现同身份新单」的笔数 = 上次盘上笔数 − 扫描看到的最少笔数 − 能按内容识别的消失笔数
            # (Review R8 P2-5):这部分先抵扣 active(内容不可识别,不补回;其结算由 missed 差额口径兜底)。
            low = st.min_pending.get(key)
            extra = max(0, prev_n[pid] - (prev_n[pid] if low is None else min(low, prev_n[pid])) - len(gone))
            consumed_extra = min(extra, act_n)
            act_n -= consumed_extra
            consumed = min(len(gone), act_n)
            act_n = min(act_n - consumed, cur_n[pid])
            if cur_n[pid] > max(0, prev_n[pid] - len(gone) - extra) and key in st.settle_baselines:
                refreshed.add(key)           # 新出现的同身份订单:旧基线作废,按当前流水重建
            # 补回项带 since(首次进补回项的墙钟);满 24 h 仍没被预测到的丢掉(撤单 / 行被删的残留,
            # 该身份的 missed 已在 _detect_unpredicted 按差额判过),免得每次抓取都白干跑一次。
            kept = list(st.settle_restored.get(key, [])) + [(c, e, now_wall) for c, e in gone[consumed:]]
            fresh = [x for x in kept if now_wall - x[2] < UNCONFIRMED_AFTER_SECONDS]
            expired += len(kept) - len(fresh)
            if fresh:
                restored[pid] = fresh
            active[pid] = act_n
        baselines = {}
        if current is not None:
            for pid in cur_n:
                key = prefix + pid
                if key in refreshed or key not in st.settle_baselines:
                    baselines[key] = _settle_baseline(current, pid, now_wall, seq)
        min_pending = {prefix + pid: cur_n[pid] for pid in set(cur_n) | set(prev_n)}   # 本次抓取已记账:最少笔数从当前盘上重新起算
        snapshot = None
        if template is not None:
            snapshot = template if current is None else copy.deepcopy(current)
        return {"template": template, "cur_n": cur_n, "restored": restored, "active": active, "expired": expired,
                "baselines": baselines, "min_pending": min_pending, "snapshot": snapshot}

    @staticmethod
    def _replace_prefix(mapping: dict, prefix: str, values: dict) -> None:
        """把 `mapping` 里带 `prefix` 的键整体换成 `values`(键 = prefix + pid)。"""
        for k in [k for k in mapping if k.startswith(prefix)]:
            del mapping[k]
        for pid, value in values.items():
            mapping[prefix + pid] = value

    def _commit_settle_accounting(self, st: _CodeState, owner: str, acct: dict) -> None:
        """调用方持 `_lock`:记账结果一次性写回(该 owner 的前缀键整体替换;补回项 / active 先按记账值落地,干跑成功后再调整)。"""
        prefix = f"{owner}|"
        if acct["expired"]:
            self._count("settle_restored_expired", acct["expired"])
        st.settle_baselines.update(acct["baselines"])
        st.min_pending.update(acct["min_pending"])
        if acct["snapshot"] is not None:
            st.row_snapshots[owner] = acct["snapshot"]
        else:
            st.row_snapshots.pop(owner, None)
        self._replace_prefix(st.settle_restored, prefix, acct["restored"])
        self._replace_prefix(st.settle_active, prefix, {pid: n for pid, n in acct["active"].items() if n > 0})

    def _settle_dry_run(self, engine, code, act, disk: _DiskView, st: _CodeState, seq: int, navs: dict,
                        now_wall: float, owner: str, acct: dict) -> dict:
        """只读 `st`、不写:在「当前行 + 补回项」的深拷贝上干跑结算,算出决策与预测后的补回项 / active(见 `_decide_settle` ②)。
        `blind_pids` = 要取结算日净值而本轮没取到的项(没有预测机会,保留重试)。"""
        prefix = f"{owner}|"
        template = acct["template"]
        restored = {pid: list(v) for pid, v in acct["restored"].items()}
        active = dict(acct["active"])
        cur_n = acct["cur_n"]
        outcome = {"handled": Counter(), "decisions": [], "restored": restored, "active": active, "blind_pids": set()}
        if template is None:
            return outcome
        base = _with_restored(template, restored)
        counts = _pending_ids(base)
        if not any(n > active.get(pid, 0) for pid, n in counts.items()):
            return outcome                       # 全部都已预测、仍挂着:没有新东西要干跑
        exact, missing = navs.get(owner, ({}, ()))
        missing = set(missing or ())
        outcome["blind_pids"] = {pid for pid in counts if _pid_kind_day(pid)[1] in missing}   # 缺价的项保留重试,其余照常干跑
        if isinstance(st.ledger_mirror, dict):
            disk = replace(disk, ledger=st.ledger_mirror)
        remaining, by_pid, vanished = self._dry_run_settle(engine, code, act, disk, base, exact or {})
        for pid in [*by_pid, *(p for p in vanished if p not in by_pid)]:
            key = prefix + pid
            a = active.get(pid, 0)
            # 这个身份本轮干跑的结果:结算出的流水在前,「不落流水就离开在途队列」的(归档 / 撤掉的定投预判)在后,记 None
            outcomes = [*by_pid.get(pid, ()), *([None] * vanished.get(pid, 0))]
            new = outcomes[a:]
            baseline = st.settle_baselines.get(key) or _settle_baseline(template, pid, now_wall, seq)
            for k, hist in enumerate(new):
                pending_after = remaining[pid] + (len(outcomes) - 1 - (a + k))
                if hist is None:
                    # v1.14.3:预测「这一笔离开在途队列、不写流水」。此前干跑知道它会归档却不登记,周期照做之后被判成
                    # 「在途消失、影子没预测」(missed)。对账时只核它确实离开了在途队列。
                    kind, day = _pid_kind_day(pid)
                    entry = {"type": kind, "date": f"{day[:4]}-{day[4:6]}-{day[6:]}" if len(day) == 8 else day,
                             "pid": pid, "seq": k, "vanish": True, "pending_after": pending_after}
                    if isinstance(baseline.get("qty"), int) and not isinstance(baseline.get("qty"), bool):
                        entry["base_qty"] = int(baseline["qty"])
                        entry["base_seq"] = int(baseline.get("seq") or 0)
                else:
                    hk = _hkey_str(_history_key(hist))
                    entry = {
                        **hist, "pid": pid, "seq": k,
                        "pending_after": pending_after,
                        "base_first": int(baseline["full"].get(hk, 0)),
                        "base_day": _baseline_day_count(baseline, pid, hist),
                        "base_at": float(baseline.get("at") or 0),
                        "base_seq": int(baseline.get("seq") or 0),
                    }
                # 同一只基金同一时刻只有一个抓取(inflight 保证),决策已按 active 去重;累计 handled_settle 只用于 missed 差额与剪除
                outcome["handled"][key] += 1
                outcome["decisions"].append({"kind": "settle", "code": code, "owner": owner,
                                             "date": entry.get("date"), "entries": [entry], "seen_at": now_wall})
            predicted = a + len(new)
            on_disk = min(predicted, cur_n[pid])
            drop = predicted - on_disk          # 被预测到的补回项(已不在盘上)出账
            if drop and pid in restored:
                restored[pid] = restored[pid][drop:]
                if not restored[pid]:
                    del restored[pid]
            active[pid] = on_disk
        return outcome

    def _commit_settle_outcome(self, st: _CodeState, owner: str, outcome: dict, now_wall: float) -> None:
        """调用方持 `_lock`:干跑产出一次性写回(决策按算出的顺序登记,补回项 / active 换成预测后的值)。"""
        prefix = f"{owner}|"
        for key, n in outcome["handled"].items():
            st.handled_settle.setdefault(key, []).extend([now_wall] * n)
        for decision in outcome["decisions"]:
            self._add_decision(decision)
        self._replace_prefix(st.settle_restored, prefix, outcome["restored"])
        self._replace_prefix(st.settle_active, prefix, {pid: n for pid, n in outcome["active"].items() if n > 0})

    def _dry_run_settle(self, engine, code, act, disk: _DiskView, base, exact):
        """在 `base` 的深拷贝上干跑:卖出 → 买入结算(gap 精确净值 `exact` 已在锁外取好,这里零网络)。
        返回 (干跑后剩余笔数 Counter, {pid: [按处理顺序结算出的 history 行]}, 不落流水就离开在途队列的笔数 Counter)。
        最后一项 = 归档进 failed_pending*(重试超限 / 条目不是对象)的,加上被撤掉的定投预判(v1.14.3:扣款日当天没有净值、
        顺延日已有买入)。"""
        row_copy = copy.deepcopy(base)
        entry = copy.deepcopy(disk.entry) if disk.entry is not None else {}
        entry["actual"] = copy.deepcopy(act)
        cache_copy = {code: entry}
        items = _pending_items(row_copy)
        before_hist = len(_history_list(row_copy))
        failed_before = {c: len(row_copy.get(c)) if isinstance(row_copy.get(c), list) else 0
                         for c in ("failed_pending", "failed_pending_buys")}
        dropped = []
        ledger = disk.ledger or {}
        index = {code: (ledger.get("last_seen_date"), nav_confirm_log.withdrawn_days(ledger))}
        rows, exact, _ = settlement_inputs([row_copy], cache_copy, exact, index)
        engine._settle_pending_sells(rows, cache_copy, exact)
        engine._settle_pending_buys(rows, cache_copy, exact, dropped=dropped)
        added = _jsonable(_history_list(row_copy)[before_hist:])
        remaining = _pending_ids(row_copy)
        # 「不落流水就离开在途队列」按条目本身认(结算把在途条目原件移进归档队列 / 撤掉的列表),不按归档内容重新算身份:
        # 条目不是对象时归档进去的是一条说明(没有日期、数量),按内容算出的身份会与在途队列里同样缺这些字段的对象条目
        # 撞在一起 —— 那一笔明明还在途,却被登记成 vanish。
        tracked = {id(entry): pid for pid, _container, entry in items}
        vanished = Counter()
        for container in ("failed_pending", "failed_pending_buys"):
            rows = row_copy.get(container)
            for e in (rows[failed_before[container]:] if isinstance(rows, list) else ()):
                if id(e) in tracked:
                    vanished[tracked[id(e)]] += 1
        for e in dropped:
            if id(e) in tracked:
                vanished[tracked[id(e)]] += 1
        if not added and not vanished:
            return remaining, {}, vanished
        left, gone = Counter(remaining), Counter(vanished)
        settled = {"sell": [], "buy": []}
        for pid, _container, _entry in items:
            if left[pid] > 0:
                left[pid] -= 1
            elif gone[pid] > 0:
                gone[pid] -= 1
            else:
                settled[_pid_kind_day(pid)[0]].append(pid)
        by_pid: dict[str, list] = {}
        for kind in ("sell", "buy"):
            rows = [h for h in added if isinstance(h, Mapping) and h.get("type") == kind]
            for pid, hist in zip(settled[kind], rows):
                by_pid.setdefault(pid, []).append(hist)
        return remaining, by_pid, vanished
    def _decide_pair(self, code, act, disk: _DiskView, st: _CodeState, now_wall: float):
        """缓存 entry 深拷贝上:prune → act 日配对 → 窗口逐日补配,输出新增 history 行与弹出的槽(只读 `st`,调用方写回)。

        前态(v1.15.5 起只记「待配对估值槽」,不再留整份 entry):`st.pair_slots` 是上次抓取时盘上的槽。某个槽盘上已经
        没有、影子也还没决定过(正式流程先配对弹掉了)时,把它补回这次的深拷贝,并抹掉盘上那一天已经写下的结果行,干跑就
        回到了正式流程配对之前的样子。补回的槽一直留到影子自己对那一天做出决定为止(最多 24 h),影子这次拿到的还是
        旧净值也不丢 —— 原先整份快照每次抓取都换成当前盘面,旧净值的那一次就把它冲掉了,之后再也出不了这一天的配对预测。
        盘上没有留下那一天任何结果痕迹的消失(换锚清槽等)不补回:那不是配对,没有东西可预测。"""
        act_day = _ymd(act.get("date"))
        backfill = official_window.pairable_rates(act)
        current = disk.entry or {}
        cur_pending = current.get("pending_estimates") if isinstance(current.get("pending_estimates"), dict) else {}
        restore, orphans, expired = {}, {}, 0
        for day, slot in st.pair_slots.items():
            if day in cur_pending or day in st.pair_decided or not isinstance(slot, Mapping):
                continue
            since = st.pair_orphans.get(day, now_wall)
            if now_wall - since >= UNCONFIRMED_AFTER_SECONDS:
                expired += 1                 # 24 h 仍没轮到影子决定:不再留(那一天的配对行由 _detect_unpredicted 记无预测)
                continue
            if not any(_dated(current.get(table), day) for table in _PAIR_TRACE_TABLES):
                continue
            restore[day] = slot
            orphans[day] = since
        entry_copy = copy.deepcopy(current) if current else {}
        if restore:
            for table in _PAIR_TRACE_TABLES:
                rows = entry_copy.get(table)
                if isinstance(rows, list):
                    entry_copy[table] = [r for r in rows
                                         if not (isinstance(r, Mapping) and _ymd(r.get("date")) in restore)]
            pending = entry_copy.get("pending_estimates")
            entry_copy["pending_estimates"] = {**(pending if isinstance(pending, dict) else {}),
                                               **copy.deepcopy(restore)}
        before_pending = set(entry_copy.get("pending_estimates") or {}) \
            if isinstance(entry_copy.get("pending_estimates"), dict) else set()
        # 干跑用到的每个槽这一版的身份(配对时周期入口可能剥掉槽里的影子键,所以在配对之前取)。
        versions = {day: _slot_version(slot, self._pass_seq, now_wall)
                    for day, slot in entry_copy["pending_estimates"].items() if isinstance(slot, Mapping)} \
            if before_pending else {}
        before_dates = {row.get("date") for row in entry_copy.get("error_history") or []
                        if isinstance(row, Mapping)}
        act_copy = copy.deepcopy(act)
        name = next((row.get("name") for row in disk.rows.values() if row.get("name")), None)
        evaluation.prune_orphaned_pending(entry_copy, act_copy)
        # 与周期同一顺序：互认份额先按本次证据让被推翻的旧标签退出，再配对。
        _ShadowEngine._relabel_mutual_samples(entry_copy, act_copy, code, name)
        if act_day:
            _ShadowEngine._record_error_history(entry_copy, act_day, act_copy.get("rate"), "official_stream",
                                                code=code, name=name, act=act_copy)
        pending_now = entry_copy.get("pending_estimates")
        if backfill and isinstance(pending_now, dict):
            for day in sorted(backfill):
                if day == act_day or day not in pending_now:
                    continue
                _ShadowEngine._record_error_history(entry_copy, day, backfill[day], "official_stream",
                                                    code=code, name=name, act=act_copy)
        after_pending = set(entry_copy.get("pending_estimates") or {}) \
            if isinstance(entry_copy.get("pending_estimates"), dict) else set()
        rows = [row for row in entry_copy.get("error_history") or []
                if isinstance(row, Mapping) and row.get("date") not in before_dates]
        popped = sorted(before_pending - after_pending)
        decided = {_ymd(row.get("date")) for row in rows} | set(popped)
        decision = None
        if decided - set(st.pair_decided):
            decision = {"date": act_day, "rows": _jsonable(rows), "popped": popped}
            evidence = self._slot_evidence(st, rows, versions, restore)
            if evidence:
                decision["slot_evidence"] = evidence
        # 新的槽记忆:盘上现有的槽(按最新内容)+ 这次补回、影子仍没决定的槽。
        slots = {day: _jsonable(slot) for day, slot in cur_pending.items() if isinstance(slot, Mapping)}
        kept = {}
        for day, slot in restore.items():
            if day not in decided:
                slots[day] = slot
                kept[day] = orphans[day]
        return {"slots": slots, "orphans": kept, "decision": decision, "decided": decided, "expired": expired}

    @staticmethod
    def _slot_evidence(st: _CodeState, rows, versions: dict, restore: dict) -> dict:
        """调用方持 `_lock`(只读 `st`):配对决定里每个出了结果行的净值日,影子用的是哪一版槽、之后又在盘上看到过哪些较新的版本。

        - 槽取自这次读到的盘面(`from=disk`):用的就是此刻盘上的那一版,`seq` / `at` = 这一轮;较新的版本由之后的对账补记
          (`_track_slot_versions`)。
        - 槽取自上次抓取时的前态(`from=memory`,正式流程已先配对弹掉):`seq` / `at` = 影子最后一次在盘上看到这一版的轮次,
          较新的版本是那之后的扫描在盘上看到的(`st.pair_slot_seen`)。前态与记下的那一版对不上、或没有记录(旧文件)时
          只记用了哪一版,没有较新版本可作证据。"""
        out = {}
        for row in rows:
            day = _ymd(row.get("date")) if isinstance(row, Mapping) else ""
            version = versions.get(day)
            if not day or version is None:
                continue
            used = dict(version)
            later = []
            if day in restore:
                used["from"] = "memory"
                seen = st.pair_slot_seen.get(day)
                if isinstance(seen, Mapping) and seen.get("sig") == used["sig"]:
                    used["seq"], used["at"] = seen.get("seq"), seen.get("at")
                    later = copy.deepcopy([v for v in seen.get("later") or [] if isinstance(v, Mapping)])
                else:
                    used["seq"] = used["at"] = None
            else:
                used["from"] = "disk"
            out[day] = {"used": used, "later": later}
        return out

    # ── 决策簿(调用方持 `_lock`)──────────────────────────────────────
    def _add_decision(self, decision: dict) -> None:
        if self._writer is not None:
            return                                # 写权模式没有影子对账,不攒决定
        decision = {"id": self._next_id, "status": "pending", **decision}
        decision.setdefault("day", _day_of(decision.get("seen_at")) or _day_of(self._wall()))
        self._next_id += 1
        self._decisions.append(decision)
        if decision["kind"] == "ledger":
            # 决定列表很快就会裁剪。仅在冲销时把相关入账决定摘进已有逐日档，不改变判定和计数。
            days = {e["nav_date"] for e in decision.get("events", [])
                    if "replaces" in e and "nav" not in e and e.get("nav_date")}
            if days:
                bucket = self._days.setdefault(decision["day"], {})
                if not isinstance(bucket.get("retractions"), dict):
                    bucket["retractions"] = {}
                for prior in self._decisions:
                    if (prior.get("kind") == "ledger" and prior.get("code") == decision["code"]
                            and any(e.get("nav_date") in days for e in prior.get("events") or [])):
                        bucket["retractions"][str(prior["id"])] = {
                            "code": prior["code"], "events": prior["events"]}
        self._count(f"decisions_{decision['kind']}")
        self._dirty = True

    def _supersede_open(self, code, kind, date, now_wall) -> None:
        """同 code 同日的旧 actual 决策被影子自己的新观测取代(上游同日修订):旧的转 superseded。"""
        for d in self._decisions:
            if d["kind"] == kind and d["code"] == code and d["status"] == "pending" and _same(d.get("date"), date):
                self._resolve(d, "superseded", now_wall, reason="shadow_revised")

    def _resolve(self, decision: dict, status: str, now_wall: float, *, reason=None, disk=None,
                 force: bool = False) -> None:
        """单向推进:pending → 任一终态;unconfirmed 只能再转 match(`force` 用于整体隔离:unconfirmed 也可转 mismatch)。"""
        current = decision["status"]
        if current == status:
            return
        if current not in _OPEN or (current == "unconfirmed" and status != "match" and not force):
            return
        decision["status"] = status
        decision["resolved_at"] = now_wall
        if reason:
            decision["reason"] = reason
        kind = decision["kind"]
        self._count(f"{status}_{kind}")
        self._dirty = True
        if status in ("mismatch", "missed"):
            detail = {**_jsonable(decision), "disk": _jsonable(disk)}
            self._mismatches.append(detail)
            if len(self._mismatches) > MISMATCHES_MAX:
                del self._mismatches[: len(self._mismatches) - MISMATCHES_MAX]
            key = (decision.get("code"), kind, str(decision.get("date")))
            if key not in self._warned:
                self._warned.add(key)
                logger.warning("官净流影子对账 %s:%s %s 净值日 %s(%s)", status, kind,
                               decision.get("code"), decision.get("date"), reason or "")

    def _record_missed(self, code, kind, date, now_wall, disk, reason) -> None:
        decision = {"id": self._next_id, "status": "pending", "kind": kind, "code": code,
                    "date": date, "seen_at": None, "day": _day_of(now_wall)}
        self._next_id += 1
        self._decisions.append(decision)
        self._resolve(decision, "missed", now_wall, reason=reason, disk=disk)

    # ── 对账(调用方持 `_lock`;disk 是本次持 `_disk_lock` 读到的拷贝)──────
    def _reconcile_code(self, code, st: _CodeState, disk: _DiskView, now_wall: float, *,
                        fetch_started=None, seq=None, excluded=None, settle_blind=(), shadow_act=None) -> None:
        """核本 code 全部未确认决策;`fetch_started` 非 None(抓取后对账)时才判 missed / unpredicted:
        盘上「影子未预测」项必须在这次抓取开始之前、至少 `MISSED_GRACE_SECONDS` 就已被看到,影子才算有过足够的机会
        (v1.15.5:原先只要求「抓取开始前看到过」,上游一次旧响应就会被判成漏记)。`settle_blind` = 本轮没有结算预测机会的项
        (`owner|pid` 按项、`owner|` 整户;None = 全部),它们的结算漏预测本轮不判、只登记首见(Review R16 P1 / R18 P1-2)。
        `shadow_act` = 这次抓到的 act(抓取后对账才有),只用来给「配对无预测」的明细分原因。"""
        if seq is None:
            self._pass_seq += 1
            seq = self._pass_seq
        # 读取不稳定的 owner 本轮一律不看(不对账、不记消失、不隔离、不判 missed、不剪状态);抓取路径已算好并传入 excluded
        if excluded is None:
            excluded = self._excluded_owners(disk)
        disk_act = disk.actual if isinstance(disk.actual, Mapping) else None
        disk_events = (disk.ledger or {}).get("events")
        disk_events = [e for e in disk_events if isinstance(e, Mapping)] if isinstance(disk_events, list) else []
        history = [r for r in (disk.entry or {}).get("error_history") or [] if isinstance(r, Mapping)]
        if not st.baseline_done:
            st.baseline_done = True
            if disk_act is not None and _ymd(disk_act.get("date")):
                st.base_actual_dates.add(_ymd(disk_act.get("date")))
            st.base_ledger_sigs = {_sig(e) for e in disk_events}
            st.base_history_dates = {_ymd(r.get("date")) for r in history}
        for owner, row in disk.rows.items():
            for pid in _pending_ids(row):
                st.settle_baselines.setdefault(f"{owner}|{pid}", _settle_baseline(row, pid, now_wall, seq))
        self._detect_history_edits(code, st, disk, now_wall, seq)
        open_claims = {f"{d.get('owner')}|{_hkey_str(_history_key(d['entries'][0]))}"
                       for d in self._decisions
                       if d["code"] == code and d["kind"] == "settle" and d["status"] in _OPEN and d.get("entries")}
        self._prune_handled(st, disk, disk_events, history, now_wall, open_claims, excluded)
        self._observe_pair_slots(st, disk, now_wall, seq)
        resync = False
        for d in self._decisions:
            if d["code"] != code or d["status"] not in _OPEN:
                continue
            kind = d["kind"]
            if kind == "settle" and str(d.get("owner")) in excluded:
                continue                     # 本轮没看该 owner 的盘面:不对账,也不按 24 h 推进成 unconfirmed(R11 P1-1)
            if kind == "actual":
                self._reconcile_actual(d, disk_act, disk.entry_ts, disk.actual_fresh, now_wall)
            elif kind == "ledger":
                self._reconcile_ledger(d, disk_events, now_wall)
                resync = resync or d["status"] == "mismatch"
            elif kind == "settle":
                self._reconcile_settle(d, disk.rows.get(d.get("owner")), st, now_wall, seq)
            elif kind == "pair":
                self._reconcile_pair(d, disk.entry or {}, history, now_wall, seq=seq if disk.entry is not None else None)
            if d["status"] == "pending" and d.get("seen_at") is not None \
                    and now_wall - d["seen_at"] >= UNCONFIRMED_AFTER_SECONDS:
                self._resolve(d, "unconfirmed", now_wall)
        resync = self._detect_unpredicted(code, st, disk, disk_act, disk_events, history,
                                          now_wall, fetch_started, excluded, settle_blind, shadow_act) or resync
        if resync:
            # 镜像与盘上分叉(mismatch / missed)后按盘上重新对齐,免得之后每笔都跟着错。按盘上接受的事件另记一份
            # (落盘):重启后从盘上还原镜像时,它们算影子「已知」,不会被当成没预测过的新事件再算一遍。
            st.ledger_mirror = copy.deepcopy(disk.ledger)
            st.mirror_ready = True
            st.mirror_wm = _mirror_wm(st.ledger_mirror)
            for event in disk_events:
                sig = _sig(event)
                if sig not in st.handled_ledger and sig not in st.base_ledger_sigs:
                    st.accepted_ledger.setdefault(sig, now_wall)
            self._count("ledger_resync")

    def _detect_history_edits(self, code, st: _CodeState, disk: _DiskView, now_wall: float, seq: int = 0) -> None:
        """流水只允许追加(重排不算):某 owner 以前见过的流水内容不见了(删行 / 改字段)→ 该 owner 本基金的结算对账整体隔离。
        只在该 owner 有待结算项或有未结案结算决策时跟踪(`history_seen`,落盘),其余时候不记、不判。"""
        for owner, row in disk.rows.items():
            seen = Counter(_sig(h) for h in _history_list(row) if isinstance(h, Mapping))
            prev = st.history_seen.get(owner)
            if prev is not None and (Counter(prev) - seen):
                self._isolate_settle(code, owner, st, row, now_wall, seq)
            tracked = bool(_pending_ids(row)) or any(
                d["kind"] == "settle" and d["code"] == code and d.get("owner") == owner and d["status"] in _OPEN
                for d in self._decisions)
            if tracked:
                st.history_seen[owner] = dict(seen)
            else:
                st.history_seen.pop(owner, None)
                # 没有待结算项也没有未结案决策:该 owner 的认领一并作废(Review R9 P2-5)。停止跟踪期间的删改不再检测,
                # 旧序号无法校验;之后新决策的基线会覆盖当时全部流水,不需要旧认领来排除。
                for k in [k for k in st.settle_claims if k.startswith(f"{owner}|")]:
                    del st.settle_claims[k]

    def _isolate_settle(self, code, owner, st: _CodeState, row, now_wall: float, seq: int = 0) -> None:
        """历史流水被改过(Review R7):该 owner 本基金全部未结案结算决策(含 unconfirmed)判 mismatch(history_edited),
        认领全部作废、补回项清空、待结算项基线按当前流水重建;之后的决策从新基线重新对账。"""
        for d in self._decisions:
            if d["kind"] == "settle" and d["code"] == code and d.get("owner") == owner and d["status"] in _OPEN:
                self._resolve(d, "mismatch", now_wall, reason="history_edited", force=True,
                              disk={"history_tail": _history_list(row)[-5:]})
        prefix = f"{owner}|"
        for k in [k for k in st.settle_claims if k.startswith(prefix)]:
            del st.settle_claims[k]
        for k in [k for k in st.settle_restored if k.startswith(prefix)]:
            del st.settle_restored[k]
        # 隔离前的前态快照 / 已消失项的旧基线 / 已预测计数全部作废(Review R8 P2-4):隔离前撤掉的订单不再被补回,
        # 仍挂着的订单按当前流水重建基线、之后重新预测。
        st.row_snapshots.pop(owner, None)
        current_keys = {f"{owner}|{pid}" for pid in _pending_ids(row)}
        st.settle_baselines = {k: b for k, b in st.settle_baselines.items()
                               if not k.startswith(prefix) or k in current_keys}
        # 仍挂着且已预测的笔数会被重新预测:累计预测数只减掉「现在还挂在盘上」的那部分(active 可能还含已结算但尚未在
        # 抓取时抵扣的笔数,那些预测记录必须保留,否则其消失会被误判 missed;Review R9 P2-4 / R10 P2-4)
        cur = _pending_ids(row)
        for k in [k for k in st.settle_active if k.startswith(prefix)]:
            still = min(int(st.settle_active[k]), cur[k[len(prefix):]])
            walls = st.handled_settle.get(k)
            if walls and still:
                keep = max(0, len(walls) - still)
                if keep:
                    st.handled_settle[k] = walls[:keep]
                else:
                    st.handled_settle.pop(k, None)
            del st.settle_active[k]
        for k in [k for k in st.min_pending if k.startswith(prefix)]:
            del st.min_pending[k]
        for pid in _pending_ids(row):
            st.settle_baselines[f"{owner}|{pid}"] = _settle_baseline(row, pid, now_wall, seq)
        self._count("isolated_settle")
        self._dirty = True
        logger.warning("官净流影子对账隔离:%s 的 %s 历史流水被改过(删行 / 改字段),未结案结算决策按 mismatch 隔离、认领作废",
                       owner, code)

    @staticmethod
    def _prune_handled(st: _CodeState, disk, disk_events, history, now_wall, open_claims=(), excluded_owners=()) -> None:
        """「已处理」标识超过保留期(账本窗口 45 天 + 1)且盘上已不再出现时才剪,保证决策被淘汰后仍不误判 missed。
        `excluded_owners`(本轮读取不稳定而被剔除的 owner)的结算状态一律视为存活、本轮不剪(Review R9 P1-3 / R10)。"""
        excluded_owners = set(excluded_owners)
        frozen = lambda k: k.split("|", 1)[0] in excluded_owners  # noqa: E731
        floor = now_wall - HANDLED_RETENTION_SECONDS
        on_disk = {_sig(e) for e in disk_events}
        st.handled_ledger = {k: t for k, t in st.handled_ledger.items() if t >= floor or k in on_disk}
        st.accepted_ledger = {k: t for k, t in st.accepted_ledger.items() if t >= floor or k in on_disk}
        st.missed_days = {k: t for k, t in st.missed_days.items() if t >= floor}
        days = {_ymd(r.get("date")) for r in history}
        # 互认份额被作废的样本只是暂时移出学习表，那几天仍算盘上有配对痕迹：标识不剪，之后重配放回不当成未预测。
        voided = (disk.entry or {}).get(evaluation.LABEL_VOIDED_KEY) if disk is not None else None
        days |= {_ymd(v.get("date")) for v in voided if isinstance(v, Mapping)} if isinstance(voided, list) else set()
        st.pair_decided = {k: t for k, t in st.pair_decided.items() if t >= floor or k in days}
        # 对账基线与「已看到 / 已判定」登记 v1.15.5 起落盘,只留盘上还在的那部分(否则只增不减)。盘上视图这次没读到
        # (账本项 / 缓存 entry 为 None)时一律不剪:读不到不等于没有,剪掉会把仍在盘上的旧写入当成没预测过。
        disk_act = disk.actual
        disk_day = _ymd(disk_act.get("date")) if isinstance(disk_act, Mapping) else ""
        ledger_seen, entry_seen = disk.ledger is not None, disk.entry is not None
        if ledger_seen:
            st.base_ledger_sigs = {s for s in st.base_ledger_sigs if s in on_disk}
        if entry_seen:
            st.base_history_dates = {d for d in st.base_history_dates if d in days}
        if disk_day:
            st.base_actual_dates = {d for d in st.base_actual_dates if d >= disk_day}

        def alive(key) -> bool:
            kind = key[0]
            if kind == "actual":
                return not disk_day or key[1] >= disk_day
            if kind == "ledger":
                return not ledger_seen or key[1] in on_disk
            if kind == "pair":
                return not entry_seen or key[1] in days
            return kind == "settle" and key[1] in st.gone_pending

        def settled(key) -> bool:
            """「看到还没判」的项后来有了着落(影子见到了那一天 / 预测了那条事件 / 对那一天的配对做了决定):不用再记。
            已判过的(`reported`)不在此列 —— 它在盘上期间每次对账都会被重新登记,删了只会让落盘内容来回变。"""
            kind = key[0]
            if kind == "actual":
                return key[1] in st.seen_dates
            if kind == "ledger":
                return key[1] in st.handled_ledger
            return kind == "pair" and key[1] in st.pair_decided

        st.reported = {k for k in st.reported if alive(k)}
        st.noticed = {k: t for k, t in st.noticed.items() if alive(k) and (k in st.reported or not settled(k))}
        live = {f"{owner}|{pid}" for owner, row in disk.rows.items() for pid in _pending_ids(row)}
        snap_live = {f"{owner}|{pid}" for owner, row in st.row_snapshots.items() for pid in _pending_ids(row)}
        kept = {}
        for k, walls in st.handled_settle.items():
            walls = list(walls) if (k in live or frozen(k)) else [t for t in walls if t >= floor]
            if walls:
                kept[k] = walls
        for k in set(st.handled_settle) - set(kept):
            st.gone_pending.pop(k, None)     # 标识剪掉后消失计数也一并清,免得之后被当成未预测
            st.settle_missed.pop(k, None)
        st.handled_settle = kept
        # 从没被预测过、差额已全部判过漏记、盘上与补回项里都不再有的身份:消失计数不再留(v1.15.5 起这些计数落盘)。
        for k in [k for k in st.gone_pending
                  if k not in kept and k not in live and k not in snap_live and k not in st.settle_restored
                  and not frozen(k) and st.gone_pending[k] <= st.settle_missed[k]]:
            st.gone_pending.pop(k, None)
            st.settle_missed.pop(k, None)
        # 基线只服务「还可能出决策」的待结算项(盘上 / 上次盘上行 / 补回项里的);身份一旦退出就立刻丢弃,
        # 同身份的新订单以后按当时的流水重建基线(Review R8 P2-5)。决策自带 base_first,不依赖这里。
        st.settle_baselines = {k: b for k, b in st.settle_baselines.items()
                               if k in live or k in snap_live or k in st.settle_restored or frozen(k)}
        # active 只能由抓取时的记账(消失 → 抵扣)推进:上次盘上行(row_snapshots)里还挂着的身份不能在全量扫描里
        # 先删掉,否则下次抓取会把它当成「未预测就消失」补回再预测一次(Review R4 P1-1)。
        st.settle_active = {k: n for k, n in st.settle_active.items() if (k in live or k in snap_live or frozen(k)) and n > 0}
        st.min_pending = {k: n for k, n in st.min_pending.items() if k in live or k in snap_live or frozen(k)}
        claims = {}
        for k, items in st.settle_claims.items():
            items = [c for c in items if isinstance(c, Mapping)]
            if k not in open_claims and not frozen(k):
                items = [c for c in items if float(c.get("at") or 0) >= floor]
            if items:
                claims[k] = items
        st.settle_claims = claims

    def _reconcile_actual(self, d, disk_act, disk_ts, disk_fresh, now_wall) -> None:
        if disk_act is None:
            return
        disk_day, day = _ymd(disk_act.get("date")), _ymd(d.get("date"))
        if not disk_day or not day:
            return
        if disk_day == day:
            if _same(_actual_view(disk_act), {k: d.get(k) for k in _ACTUAL_FIELDS}):
                self._resolve(d, "match", now_wall)
                if d.get("baseline"):
                    # 首次看到这只基金时的基线核对:盘上那份净值早就在了,「晚了多久」没有意义,不进落后时长
                    # (v1.15.5:原先首次启动的 437 条基线样本全部算作落后,p95 长期停在约 2484 秒)。
                    self._count("baseline_actual")
                elif disk_ts is not None and d.get("seen_at") is not None and disk_ts < d["seen_at"]:
                    late = round(d["seen_at"] - disk_ts, 1)
                    self._count("late_actual")
                    self._late.append(late)
                    if len(self._late) > LATE_SAMPLES_MAX:
                        del self._late[: len(self._late) - LATE_SAMPLES_MAX]
                    bucket = self._days.setdefault(d.get("day") or _day_of(d["seen_at"]), {})
                    stat = bucket.get("late")
                    if not (isinstance(stat, list) and len(stat) == 3):
                        stat = [0, 0.0, 0.0]
                    bucket["late"] = [int(stat[0]) + 1, round(float(stat[1]) + late, 1), max(float(stat[2]), late)]
            elif disk_fresh and d.get("seen_at") is not None \
                    and now_wall - d["seen_at"] >= UNCONFIRMED_AFTER_SECONDS:


                self._resolve(d, "mismatch", now_wall, reason="same_date_differs", disk=_actual_view(disk_act))
        elif disk_day > day:
            self._resolve(d, "superseded", now_wall, reason="disk_moved_past")

    @staticmethod
    def _event_identity(event) -> tuple:
        return (event.get("nav_date"), event.get("revision_of"), event.get("gap_from") or None,
                "replaces" in event, event.get("nav") is None)

    def _reconcile_ledger(self, d, disk_events, now_wall) -> None:
        matched = mismatched = 0
        for event in d.get("events") or []:
            ident = self._event_identity(event)
            same_ident = [e for e in disk_events if self._event_identity(e) == ident]
            wanted = _sig(event)
            if any(_sig(e) == wanted for e in same_ident):
                matched += 1
            elif same_ident:
                mismatched += 1
        total = len(d.get("events") or [])
        if mismatched:
            self._resolve(d, "mismatch", now_wall, reason="event_fields_differ",
                          disk=[e for e in disk_events if e.get("nav_date") == d.get("date")])
        elif total and matched == total:
            self._resolve(d, "match", now_wall)

    def _reconcile_settle(self, d, row, st: _CodeState, now_wall, seq: int = 0) -> None:
        """一笔一个决策,名额按**同键流水的出现序号**在对账时动态认领(只被真正匹配的决策占用):

        - 盘上该身份剩余笔数 > `pending_after` → 仍挂着,继续等;
        - 同键 history 行按盘上出现顺序编序号 0..n−1;候选 = 序号 ≥ 首见基线 `base_first` 且未被该键认领(`settle_claims`
          存序号,落盘)的序号。基线内的序号永远不参与;流水被删 / 改字段由 `_detect_history_edits` 整体隔离(Review R7 / R8);
        - 候选数 > 同 owner 同键、更早创建、仍未结案的决策数 → match,认领排在它们之后的那条(同一轮后面的决策
          随即看不到这条,一条流水只认一次);
        - 否则:还有更早的未结案决策在排队 → 继续等;没有 → mismatch(mismatch / missed 不占名额,自然释放)。"""
        if row is None:
            return
        entry = (d.get("entries") or [None])[0]
        if not isinstance(entry, Mapping):
            return
        pending = _pending_ids(row)
        pid = entry.get("pid")
        if pid is None or pending[pid] > int(entry.get("pending_after") or 0):
            return                       # 仍挂着(同身份剩余笔数没降到预期):继续等(24 h 后转 unconfirmed)
        if entry.get("vanish"):
            # 预测的是「离开在途队列、不写流水」:已经离开。v1.15.5 起再核正式流程没有为它多写一条流水。
            extra = self._vanish_extra(d, entry, row, st)
            if extra is None:
                return                   # 同账户还有别的结算决定没结案,多出来的流水可能是它的:等它先认领
            if extra > 0:
                self._resolve(d, "mismatch", now_wall, reason="vanish_but_history_written",
                              disk={"pending": sorted(pending), "history_tail": _history_list(row)[-5:]})
            else:
                self._resolve(d, "match", now_wall)
            return
        history = _history_list(row)
        key = _history_key(entry)
        claim_key = f"{d.get('owner')}|{_hkey_str(key)}"
        claims = st.settle_claims.setdefault(claim_key, [])
        claimed = {c.get("o") for c in claims if isinstance(c, Mapping)}
        base_first = int(entry.get("base_first") or 0)
        earlier_open = sum(
            1 for x in self._decisions
            if x is not d and x["kind"] == "settle" and x["code"] == d["code"] and x.get("owner") == d.get("owner")
            and x["status"] in _OPEN and x["id"] < d["id"] and x.get("entries")
            and _history_key(x["entries"][0]) == key)
        # 同键流水按盘上出现顺序编序号(磁盘流水只追加;删改由 _detect_history_edits 整体隔离)。首见基线占前 base_first 个
        # 序号,已认领的序号不再参与;认领得再晚也只占自己基线之后最早的空位,与基线里的行不会重复扣(Review R8 P1-2)。
        n_key = sum(1 for h in history if isinstance(h, Mapping) and _history_key(h) == key)
        eligible = [o for o in range(base_first, n_key) if o not in claimed]
        if len(eligible) > earlier_open:
            self._resolve(d, "match", now_wall)
            claims.append({"o": eligible[earlier_open], "at": now_wall, "seq": seq})   # 排在更早未结案决策之后的那条
            return
        if not claims:
            st.settle_claims.pop(claim_key, None)
        if earlier_open:
            return                       # 名额被更早的未结案决策排着:等它们先结案
        day_rows = sum(1 for h in history if isinstance(h, Mapping)
                       and h.get("type") == key[0] and _ymd(h.get("date")) == key[1])
        reason = ("settle_differs" if day_rows - int(entry.get("base_day") or 0) - len(claims) > 0
                  else "pending_gone_without_history")
        self._resolve(d, "mismatch", now_wall, reason=reason,
                      disk={"pending": sorted(pending), "history_tail": history[-5:]})

    def _vanish_extra(self, d, entry, row, st: _CodeState):
        """「离开在途队列、不写流水」的预测,正式流程有没有反而多写了一条流水。返回多出的条数(0 = 没有);
        None = 现在还判不了(同账户同类型还有别的结算决定没结案,多出来的那条可能是它的)。

        只认「成交日到顺延窗口内、同类型、数量与这笔相同」的流水(卖出比份额,买入比 `amount`;没有 `amount` 的买入流水
        比不了,不算);首见基线里已有的(决定带的 `base_qty`)不算;基线之后被别的结算决定认领的,只有认领到的**那一行本身**
        也是这类同日同量流水时才扣掉(Review P1:原先买入只按类型与日期扣,一笔别的金额的正常买入就能把多写的那条抵掉)。
        决定没带 `base_qty`
        (v1.15.5 之前留下的决定 / 基线)时不核,按原口径只看是否离开。用户在这段时间手工补录一笔同日同量的交易也会被算进来
        —— 窗口很短(从首次见到这笔在途到它被撤掉后的下一次对账),按 mismatch 报出来人工看。"""
        base_qty = entry.get("base_qty")
        pid = entry.get("pid")
        if isinstance(base_qty, bool) or not isinstance(base_qty, int) or not isinstance(pid, str):
            return 0
        kind, day = _pid_kind_day(pid)
        qty = _pid_qty(pid)
        last = _defer_window_end(day)
        base_seq = int(entry.get("base_seq") or 0)

        def in_window(h_day) -> bool:
            return bool(h_day) and day <= h_day <= last

        def same_qty(h) -> bool:
            return (isinstance(h, Mapping) and h.get("type") == kind and in_window(_ymd(h.get("date")))
                    and _row_qty(h, kind) == qty)

        history = [h for h in _history_list(row) if isinstance(h, Mapping)]
        now_qty = sum(1 for h in history if same_qty(h))
        if now_qty <= base_qty:
            return 0
        # 认领记的是「同键流水的出现序号」(`_reconcile_settle`):按序号找回被认领的那一行,只有它本身是同日同量流水才扣。
        by_key: dict[str, list] = {}
        for h in history:
            by_key.setdefault(_hkey_str(_history_key(h)), []).append(h)
        prefix = f"{d.get('owner')}|"
        claimed = 0
        for claim_key, items in st.settle_claims.items():
            if not claim_key.startswith(prefix):
                continue
            rows = by_key.get(claim_key[len(prefix):], ())
            for c in items:
                if not isinstance(c, Mapping) or int(c.get("seq") or 0) <= base_seq:
                    continue
                order = c.get("o")
                if (isinstance(order, int) and not isinstance(order, bool) and 0 <= order < len(rows)
                        and same_qty(rows[order])):
                    claimed += 1
        extra = now_qty - base_qty - claimed
        if extra <= 0:
            return 0
        # 同账户还有没结案的结算决定、预测的正是这样一条同日同量流水:多出来的那条可能是它的,等它先认领。
        # 预测的是别的数量 / 没有可比数量的决定认领不到这类流水,不用等。
        waiting = any(x is not d and x["kind"] == "settle" and x["code"] == d["code"] and x.get("owner") == d.get("owner")
                      and x["status"] in _OPEN and x.get("entries") and not x["entries"][0].get("vanish")
                      and same_qty(x["entries"][0]) for x in self._decisions)
        return None if waiting else extra

    @staticmethod
    def _relabeled_from(row, disk_row, voided) -> bool:
        """互认份额：盘上这一天的标签是不是影子预测的那一笔之后才被更正或作废的。

        影子按当时已核实的涨幅预测了配对，对账之前主流程又因为分红证据迟到把同一行改成了新标签(旧标签记在
        ``label_history``)，或整行移进了 ``label_voided``。预测的那一笔确实写过，只是后来被更正：算对上。"""
        want = {k: row.get(k) for k in ("est_raw", "official")}
        if isinstance(disk_row, Mapping):
            trail = disk_row.get("label_history")
            return any(isinstance(old, Mapping)
                       and _same({"est_raw": disk_row.get("est_raw"), "official": old.get("official")}, want)
                       for old in (trail if isinstance(trail, list) else ()))
        day = _ymd(row.get("date"))
        for item in voided:
            old = item.get("row") if isinstance(item, Mapping) else None
            if not isinstance(old, Mapping) or item.get("table") != "error_history" or _ymd(old.get("date")) != day:
                continue
            trail = old.get("label_history")
            labels = [old.get("official"), *(h.get("official") for h in (trail if isinstance(trail, list) else ())
                                             if isinstance(h, Mapping))]
            if any(_same({"est_raw": old.get("est_raw"), "official": label}, want) for label in labels):
                return True
        return False

    def _reconcile_pair(self, d, entry, history, now_wall, seq=None) -> None:
        """`seq` = 本轮轮次号(本轮读到了缓存 entry 才给):顺带记下决定里还没配对的那几天盘上的槽有没有换成较新的版本
        (`_track_slot_versions`)。判不一致时再看能否自动归类成「配对旧槽」(`_stale_slot_check`);归类只加标注与另计数,
        状态、原始计数与明细照旧。"""
        by_date = {_ymd(r.get("date")): r for r in history}
        pending = entry.get("pending_estimates") if isinstance(entry.get("pending_estimates"), dict) else {}
        mutual = hk_mutual.is_mutual(d.get("code"))
        voided = entry.get(evaluation.LABEL_VOIDED_KEY) if mutual else None
        voided = voided if isinstance(voided, list) else []
        matched = mismatched = waiting = popped_differs = 0
        differs = []
        row_dates = set()
        for row in d.get("rows") or []:
            day = _ymd(row.get("date"))
            row_dates.add(day)
            disk_row = by_date.get(day)
            if disk_row is None:
                if mutual and self._relabeled_from(row, None, voided):
                    matched += 1
                else:
                    waiting += 1
            elif _same({k: disk_row.get(k) for k in ("est_raw", "official")},
                       {k: row.get(k) for k in ("est_raw", "official")}):
                matched += 1
            elif mutual and self._relabeled_from(row, disk_row, voided):
                matched += 1
            else:
                mismatched += 1
                differs.append((row, disk_row))
        if seq is not None:
            self._track_slot_versions(d, pending, by_date, now_wall, seq)
        # 互认份额：主流程写过标签、之后因分红存疑把整行移进了作废记录的日子。表里看不到这一行，但它确实写过。
        voided_days = {_ymd(item["row"].get("date")) for item in voided
                       if isinstance(item, Mapping) and item.get("table") == "error_history"
                       and isinstance(item.get("row"), Mapping)}
        for day in d.get("popped") or []:
            if day in row_dates:
                continue
            if day in by_date or day in voided_days:
                mismatched += 1          # 影子判「弹槽不入表」,周期却写了标签(含写过之后又作废的)
                popped_differs += 1
            elif day in pending:
                waiting += 1
            else:
                matched += 1
        if mismatched:
            stale = None
            if d["status"] == "pending":         # 只有这一次会真的转成不一致(见 `_resolve`)
                stale, skip = self._stale_slot_check(d, differs, popped_differs, waiting)
                if stale:
                    d["auto_class"] = STALE_SLOT
                    d["stale_slot"] = _jsonable(stale)
                else:
                    d["auto_class_skip"] = skip
            self._resolve(d, "mismatch", now_wall, reason="pair_differs",
                          disk=[by_date.get(_ymd(r.get("date"))) for r in d.get("rows") or []])
            if stale:
                # 原始计数(mismatch_pair)与不一致明细照旧;自动归类另计 `stale_slot_pair`(是 mismatch_pair 的一部分,不另加),
                # 逐披露日汇总另记一份「扣除后」的标记(见 `_fold_days`)。
                self._count(f"{STALE_SLOT}_pair")
                bucket = self._days.setdefault(d.get("day") or _day_of(now_wall), {})
                bucket[STALE_SLOT] = int(bucket.get(STALE_SLOT) or 0) + 1
        elif not waiting and (matched or d.get("popped")):
            self._resolve(d, "match", now_wall)
            if d["status"] == "match":
                d.pop("slot_evidence", None)     # 对上了就用不着槽版本证据,不让它占着影子文件

    def _observe_pair_slots(self, st: _CodeState, disk: _DiskView, now_wall: float, seq: int) -> None:
        """调用方持 `_lock`:对照前态 `st.pair_slots`(上次抓取时盘上的槽)记下这次在盘上看到的槽版本(`st.pair_slot_seen`)。

        盘上仍是前态那一版 → 记下最近一次看到它的轮次,之前记的较新版本作废(槽又回到了那一版);盘上已换成别的版本 →
        按看到的先后追加(同一版不重复记,最多 `SLOT_LATER_MAX` 个)。盘上已没有这一天的槽(正式流程已配对弹掉)→ 原样留着,
        影子下次抓取用前态补回时据此作证。只记不判,不影响任何预测与对账。这次没读到缓存 entry 时不动。"""
        if disk.entry is None:
            return
        pending = disk.entry.get("pending_estimates") if isinstance(disk.entry.get("pending_estimates"), dict) else {}
        seen = {}
        for day, mem in st.pair_slots.items():
            if not isinstance(mem, Mapping):
                continue
            mem_sig = _sig(mem)
            rec = st.pair_slot_seen.get(day)
            if not isinstance(rec, dict) or rec.get("sig") != mem_sig:
                rec = {"sig": mem_sig, "seq": None, "at": None, "later": []}
            slot = pending.get(day)
            if isinstance(slot, Mapping):
                version = _slot_version(slot, seq, now_wall)
                if version["sig"] == mem_sig:
                    rec = {"sig": mem_sig, "seq": seq, "at": now_wall, "later": []}
                elif not rec["later"] or rec["later"][-1].get("sig") != version["sig"]:
                    rec = {**rec, "later": [*rec["later"], version][-SLOT_LATER_MAX:]}
            seen[day] = rec
        st.pair_slot_seen = seen

    def _track_slot_versions(self, d, pending, by_date, now_wall, seq) -> None:
        """调用方持 `_lock`:未结案的配对决定里,盘上还没有结果行、槽还挂着的那几天(槽取自当时盘面 `from=disk` 的就是这种),
        这次盘上的槽若已换成别的版本就记进 `later`(同一版不重复记,最多 `SLOT_LATER_MAX` 个);又看到影子用的那一版时
        清空 `later` 并注明再次看到的轮次 —— `later` 里永远只有「影子最后一次看到它用的那一版之后」出现的版本。"""
        evidence = d.get("slot_evidence")
        if not isinstance(evidence, dict):
            return
        for day, item in evidence.items():
            used = item.get("used") if isinstance(item, dict) else None
            slot = pending.get(day)
            if day in by_date or not isinstance(used, dict) or not isinstance(slot, Mapping):
                continue
            version = _slot_version(slot, seq, now_wall)
            later = item.get("later") if isinstance(item.get("later"), list) else []
            if version["sig"] == used.get("sig"):
                if later:
                    item["later"] = []
                    used["reseen_seq"], used["reseen_at"] = seq, now_wall
                    self._dirty = True
            elif not later or not isinstance(later[-1], Mapping) or later[-1].get("sig") != version["sig"]:
                item["later"] = [*later, version][-SLOT_LATER_MAX:]
                self._dirty = True

    @staticmethod
    def _stale_slot_check(d, differs, popped_differs, waiting):
        """配对不一致能否自动归类成「配对旧槽」(大哥拍板的口径,全部满足才归类):→ (逐行证据, None) 或 (None, 不归类的原因)。

        对不上的每一行都必须是:同一基金(决定本身)、同一净值日、两边用的官方涨幅是同一个有效数、只有估值不同(两边都有
        估值),且有记下的证据证明影子用的那一版槽比正式流程配对时用的那一版旧 —— 影子最后一次看到它用的那一版之后,又在
        盘上(那一天还没配对时)看到过一个较新的版本,正式流程写下的估值正是那一版的估值。先后只认记下的证据:较新的那一版
        必须是在更晚的一轮看到的(轮次号严格更大),槽的写入时刻(`updated_at`)也不能倒退;轮次号或写入时刻缺失、认不出的
        版本不算证据(`_slot_order`)。不按任务结束时刻推断先后。

        不归类的原因:`popped_differs` 弹槽结果不同 / `rows_waiting` 还有行没配对 / `date_differs` 净值日不同 /
        `official_invalid` 有一边官方涨幅为空或不是有效数 / `official_differs` 官方涨幅被修订 / `estimate_missing` 有一边估值
        为空 / `estimate_same` 估值相同 / `no_slot_evidence` 没有槽版本证据 / `used_slot_differs` 记下的那一版不是影子预测
        用的 / `no_later_version` 没看到过较新的版本 / `used_order_missing` 用的那一版缺先后证据 / `later_order_missing`
        估值对得上的较新版本缺先后证据 / `later_version_differs` 较新的版本估值对不上或先后不成立。"""
        if popped_differs:
            return None, "popped_differs"
        if waiting:
            return None, "rows_waiting"
        evidence = d.get("slot_evidence") if isinstance(d.get("slot_evidence"), dict) else {}
        out = []
        for row, disk_row in differs:
            day = _ymd(row.get("date"))
            if not day or _ymd(disk_row.get("date")) != day:
                return None, "date_differs"
            off_shadow, off_disk = _finite_official(row.get("official")), _finite_official(disk_row.get("official"))
            if off_shadow is None or off_disk is None:
                return None, "official_invalid"
            if off_shadow != off_disk:
                return None, "official_differs"
            est_shadow, est_disk = _est4(row.get("est_raw")), _est4(disk_row.get("est_raw"))
            if est_shadow is None or est_disk is None:
                return None, "estimate_missing"
            if est_shadow == est_disk:
                return None, "estimate_same"
            item = evidence.get(day) if isinstance(evidence.get(day), dict) else {}
            used = item.get("used") if isinstance(item.get("used"), dict) else None
            if used is None:
                return None, "no_slot_evidence"
            if _est4(used.get("rate")) != est_shadow:
                return None, "used_slot_differs"
            later = [v for v in item.get("later") or [] if isinstance(v, Mapping)]
            if not later:
                return None, "no_later_version"
            used_order = _slot_order(used)
            if used_order is None:
                return None, "used_order_missing"
            paired, unordered = None, False
            for version in reversed(later):
                if version.get("sig") == used.get("sig") or _est4(version.get("rate")) != est_disk:
                    continue
                order = _slot_order(version)
                if order is None:
                    unordered = True             # 估值对得上,但先后证据缺失 / 认不出:不算证据
                    continue
                if order[0] <= used_order[0] or order[1] < used_order[1]:
                    continue                     # 不是在更晚的一轮看到的,或写入时刻倒退
                paired = version
                break
            if paired is None:
                return None, "later_order_missing" if unordered else "later_version_differs"
            out.append({"date": day, "official_shadow": row.get("official"), "official_disk": disk_row.get("official"),
                        "est_shadow": row.get("est_raw"), "est_disk": disk_row.get("est_raw"),
                        "used": dict(used), "paired": dict(paired)})
        if not out:
            return None, "no_row_differs"
        return out, None

    def _noticed_before(self, st: _CodeState, key, now_wall, fetch_started) -> bool:
        """登记首次看到的时刻;这次抓取开始时它已被看到满 `MISSED_GRACE_SECONDS`、且还没判过,才返回 True。"""
        first = st.noticed.setdefault(key, now_wall)
        return (fetch_started is not None and first + MISSED_GRACE_SECONDS <= fetch_started
                and key not in st.reported)

    def _detect_unpredicted(self, code, st, disk, disk_act, disk_events, history, now_wall,
                            fetch_started, excluded=(), settle_blind=(), shadow_act=None) -> bool:
        """盘上出现、影子从未预测的写入:actual / ledger / settle → missed;pair → 计 `pair_unpredicted` 并留一条明细。
        都要等宽限期(`MISSED_GRACE_SECONDS`)过后的抓取仍没预测到才判。返回是否需要把账本镜像按盘上重新对齐(出现 ledger missed)。"""
        resync = False
        if disk_act is not None:
            day = _ymd(disk_act.get("date"))
            # 盘上的净值日落在影子「记不得」的那一段(v1.15.6):已见净值日落盘只留最近 SEEN_DATES_MAX 个,被裁掉的那些
            # 重启后就不在了,比 `seen_known_from` 早的日期见没见过已经无从得知 —— 不登记、不判。盘上的官方净值现在放多久
            # 都读得到,正式流程很久没刷新某只基金、影子又重启过时,那一天会被当成「从没见过」。只按「确实裁过 / 文件本来
            # 就没记全」来认(Review 首轮 P2):记忆完整时,比影子见过的日期都早的那一天就是没见过(影子抓取一直失败、
            # 恢复后直接跳到了更新的净值日),照旧登记、过宽限期仍没见到就判。
            # 已登记的线索不受此限(增量复审 P2):`noticed` / `reported` 里有这一天,说明登记时影子确知自己没见过
            # (那时它不在「记不得」的那一段),之后若见到了登记会被 `_prune_handled` 消掉。重启前登记、落盘时起点又
            # 前移到它之后的,重启后接着等宽限期、接着判;原先会被当成无从得知,线索留在文件里却再也不判。
            key = ("actual", day)
            unknowable = (bool(st.seen_known_from) and day < st.seen_known_from
                          and key not in st.noticed and key not in st.reported)
            if day and not unknowable and day not in st.seen_dates and day not in st.base_actual_dates:
                if self._noticed_before(st, key, now_wall, fetch_started):
                    st.reported.add(key)
                    st.missed_days[day] = now_wall
                    self._record_missed(code, "actual", disk_act.get("date"), now_wall,
                                        _actual_view(disk_act), "disk_date_never_seen")
        # 模式切换边界之前的决定不为本段作证(见 `_apply_mode_boundary`)。
        predicted = {_sig(e) for d in self._decisions if d["code"] == code and d["kind"] == "ledger" and self._in_segment(d)
                     for e in d.get("events") or []} | set(st.handled_ledger)
        for event in disk_events:
            sig = _sig(event)
            if sig in st.base_ledger_sigs or sig in predicted:
                continue
            key = ("ledger", sig)
            if self._noticed_before(st, key, now_wall, fetch_started):
                st.reported.add(key)
                self._record_missed(code, "ledger", event.get("nav_date"), now_wall, event, "disk_event_unpredicted")
                resync = True
        # settle:pending 消失是一次性的,按逐笔身份**累计消失笔数**;超出「已预测笔数 + 已判 missed 笔数」的差额
        # 在影子有过机会之后判 missed(同身份多笔分不清哪一笔对应哪一笔,但数量不会被合并)。
        for owner, previous in st.prev_pending.items():
            row = disk.rows.get(owner)
            if row is None:
                continue
            for pid, n in (previous - _pending_ids(row)).items():
                st.gone_pending[f"{owner}|{pid}"] += n
        st.prev_pending = {**{o: c for o, c in st.prev_pending.items() if o not in disk.rows},
                           **{owner: _pending_ids(row) for owner, row in disk.rows.items()}}
        for owner, row in disk.rows.items():                 # 两次抓取之间的最少笔数(供下次抓取识别同身份新单)
            counts = _pending_ids(row)
            prefix = f"{owner}|"
            for k in [k for k in st.min_pending if k.startswith(prefix)]:
                st.min_pending[k] = min(st.min_pending[k], counts[k[len(prefix):]])
            for pid, n in counts.items():
                st.min_pending.setdefault(f"{owner}|{pid}", n)
        excluded = set(excluded or ())
        blind_all = settle_blind is None
        blind = set() if blind_all else set(settle_blind)
        for item, gone in sorted(st.gone_pending.items()):
            owner = item.split("|", 1)[0]
            if owner in excluded:
                continue                     # 本轮没看该 owner 的盘面,不能按「有机会却没预测」判 missed(Review R10 P1-3)
            extra = gone - len(st.handled_settle.get(item, ())) - st.settle_missed[item]
            if extra <= 0:
                continue
            key = ("settle", item, gone)
            if blind_all or item in blind or f"{owner}|" in blind:
                st.noticed.setdefault(key, now_wall)   # 本轮没有预测机会(取价失败 / 该项缺价 / 整户干跑异常):只登记首见,不判(R16 P1 / R18)
                continue
            if self._noticed_before(st, key, now_wall, fetch_started):
                st.reported.add(key)
                st.settle_missed[item] += extra
                owner, pid = item.split("|", 1)
                for _ in range(extra):
                    self._record_missed(code, "settle", _pid_kind_day(pid)[1], now_wall,
                                        {"owner": owner, "pending_gone": pid}, "pending_gone_unpredicted")
        pair_predicted = {_ymd(r.get("date")) for d in self._decisions
                          if d["code"] == code and d["kind"] == "pair" and self._in_segment(d)
                          for r in d.get("rows") or []} | set(st.pair_decided)
        covered = set()
        if isinstance(shadow_act, Mapping):
            covered = ({_ymd(shadow_act.get("date"))} | set(official_window.pairable_rates(shadow_act))) - {""}
        for row in history:
            day = _ymd(row.get("date"))
            if not day or day in st.base_history_dates or day in pair_predicted:
                continue
            key = ("pair", day)
            first = st.noticed.get(key)
            if self._noticed_before(st, key, now_wall, fetch_started):
                st.reported.add(key)
                self._count("pair_unpredicted")
                self._dirty = True
                # 明细(v1.15.5,原先只有计数):影子的净值已覆盖这一天却没出预测 = 手里没有那一天的估值槽
                # (`no_slot`);还没覆盖到 = 宽限期过了影子仍没追上(`lag_timeout`)。
                self._unpredicted.append({
                    "kind": "pair", "code": code, "date": day, "noticed_at": first, "judged_at": now_wall,
                    "reason": "no_slot" if day in covered else "lag_timeout",
                    "disk": _jsonable({k: row.get(k) for k in ("date", "est_raw", "official")}),
                })
                if len(self._unpredicted) > UNPREDICTED_MAX:
                    del self._unpredicted[: len(self._unpredicted) - UNPREDICTED_MAX]
                self._day_mark(now_wall, code, "pair", "u")
        return resync

    def _full_scan(self, gen: _Generation) -> None:
        """每 600 s 全量只读扫描:推进未确认决策(含 24 h → unconfirmed),登记盘上新出现的未预测项。
        逐 code 持 `_disk_lock` 读盘(`_lock` 外)、随即进 `_lock` 对账(读盘串行化);code 之间两把锁都放开,抓取结果可以插进来。"""
        started = time.monotonic()
        with self._lock:
            if not self._live(gen):
                return
            codes = sorted(self._codes)
        for code in codes:
            if gen.stop_event.is_set():
                return
            with self._disk_lock:
                try:
                    disk = self._read_disk(code)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("官净流影子全量扫描读盘失败 %s: %s", code, exc)
                    continue
                with self._lock:
                    if not self._live(gen):
                        return
                    st = self._codes.get(code)
                    if st is None:
                        continue
                    self._pass_seq += 1
                    seq = self._pass_seq      # 本 code 这一轮对账的轮次号(基线 / 认领的同轮判定用)
                    self._discard_early_removals(st, disk)
                    self._wake_on_baseline(st, disk)
                    self._reconcile_code(code, st, disk, self._wall(), seq=seq)
        with self._lock:
            if self._live(gen):
                self._count("scan_runs")
                self._scan_ms = (time.monotonic() - started) * 1000.0

    # ── 持久化 ────────────────────────────────────────────────────────
    def _fold_days(self) -> None:
        """调用方持 `_lock`:把现存决定汇进逐披露日汇总(每只基金四类各一位,同一天同一类多条取最重的)。
        在淘汰决定之前做,所以明细只够两天多也不影响:每个披露日每只基金「有没有预测、对上没有」保留 `DAYS_MAX` 天。"""
        live, live_adj = {}, {}
        for d in self._decisions:
            day = d.get("day") or _day_of(d.get("seen_at")) or _day_of(d.get("resolved_at"))
            kind = d.get("kind")
            if not day or kind not in _KIND_POS:
                continue
            char = "b" if d["status"] == "match" and d.get("baseline") else _STATUS_CHAR.get(d["status"], "p")
            if d.get("boundary_was") == "unconfirmed":
                char = "c"                   # 切换边界前已 24 小时未确认的:边界收口不改写它当天的结果
            # 扣除后的标记:自动归类成「配对旧槽」的不一致按「被取代」记(不是例外,也不是对上),其余与原始标记相同。
            adj = "s" if char == "x" and d.get("auto_class") == STALE_SLOT else char
            key = (day, d["code"], kind)
            if _DAY_RANK.index(char) > _DAY_RANK.index(live.get(key, "-")):
                live[key] = char
            if _DAY_RANK.index(adj) > _DAY_RANK.index(live_adj.get(key, "-")):
                live_adj[key] = adj
        for (day, code, kind), char in live.items():
            self._day_mark(day, code, kind, char, fold=True, adj=live_adj.get((day, code, kind), char))
        for day in sorted(self._days)[:-DAYS_MAX]:
            del self._days[day]

    def _compact(self, now_wall: float) -> None:
        """调用方持 `_lock`:match 且 >7 天的决策淘汰;仍超 3000 再按旧到新淘汰已结案项(未结案最后才动)。"""
        floor = now_wall - MATCH_RETENTION_SECONDS
        self._decisions = [d for d in self._decisions
                           if not (d["status"] == "match" and (d.get("resolved_at") or d.get("seen_at") or 0) < floor)]
        overflow = len(self._decisions) - DECISIONS_MAX
        if overflow > 0:
            closed = [i for i, d in enumerate(self._decisions) if d["status"] not in _OPEN][:overflow]
            drop = set(closed)
            if len(drop) < overflow:
                drop.update([i for i in range(len(self._decisions)) if i not in drop][: overflow - len(drop)])
            self._decisions = [d for i, d in enumerate(self._decisions) if i not in drop]

    def _snapshot(self, now_wall: float) -> dict:
        now_m = self._mono()
        codes = {}
        for code, st in self._codes.items():
            due = self._due_m(st)
            codes[code] = {
                "next_due_wall": round(now_wall + (due - now_m), 3) if due != float("-inf") else now_wall,
                "backoff_s": st.backoff_s,
                "last": st.last,
                "handled_ledger": st.handled_ledger,
                "handled_settle": st.handled_settle,
                "settle_baselines": st.settle_baselines,
                "settle_claims": st.settle_claims,
                "settle_active": st.settle_active,
                "history_seen": st.history_seen,
                "pair_decided": st.pair_decided,
                **self._state_extra(st),
            }
        return _jsonable({
            "schema": SCHEMA_VERSION,
            "generation_started_at": self._generation_started_at,
            "pass_seq": self._pass_seq,
            "counters": dict(self._counters),
            "codes": codes,
            "decisions": self._decisions,
            "mismatches": self._mismatches,
            "late_seconds": self._late,
            "late_v": LATE_SAMPLES_VERSION,
            "next_id": self._next_id,
            "unpredicted": self._unpredicted,
            "days": self._days,
            # 模式切换边界(只在见过写权模式之后才有;从没切过的文件与原先逐字相同)。
            **({"write_gen": self._write_gen} if self._write_gen else {}),
            **({"mode_boundaries": self._boundaries} if self._boundaries else {}),
        })

    @staticmethod
    def _state_extra(st: _CodeState) -> dict:
        """调用方持 `_lock`:v1.15.5 起随影子文件落盘的那部分状态(只出非空项,集合排序后出)。重启后由 `_install_extra`
        装回,新进程接着旧进程的对账往下做:对账基线不重建、看到还没判的差异接着判、前态(账本水位 / 估值槽 /
        有待结算项的行)接着用、轮询节奏接着走。字段都是可选的:旧版本读到会忽略,新版本读旧文件按「没有」处理。"""
        out = {}
        if st.last_fetch_wall and isinstance(st.act, Mapping) and isinstance(st.act.get("date"), str):
            out["fetched_wall"] = st.last_fetch_wall
            out["act_date"] = st.act.get("date")
            # 下次到期还取决于来源与涨幅是否待核（互认份额待核时按短周期），只记净值日的话重启后会拉长到长周期。
            # 普通基金的间隔只看净值日，不落这一项，落盘内容与原先逐字相同。
            if (st.act.get(mutual_identity.OFFICIAL_SOURCE_KEY) == mutual_identity.OFFICIAL_SOURCE
                    or st.act.get("nav_only") is True):
                out["act_flags"] = {key: st.act[key] for key in _TTL_FLAG_KEYS if key in st.act}
                if official_fetch.days_pending(st.act):
                    # 逐日事实不落盘，只留「窗口里还有待核的日子」这一个结论，重启后照样按短周期取。
                    out["act_flags"][official_fetch.DAYS_PENDING_KEY] = True
        dates = sorted(st.seen_dates)
        kept = dates[-SEEN_DATES_MAX:]
        if kept:
            out["seen_dates"] = kept
        # `seen_from`(v1.15.6):已见净值日从哪天起是完整的。这次落盘裁掉了更早的日期 → 起点前移到留下的最早一天
        # (内存里它们还在,所以只改落盘值、不动 `st`);"" = 从头完整。有已见净值日就写这一项(哪怕是 ""):
        # 没有这一项的文件是 v1.15.5 及之前写的,装回时按「比文件里记得的都早的无从得知」处理。
        known_from = st.seen_known_from or ""
        if len(dates) > len(kept):
            known_from = max(known_from, kept[0])
        if kept or known_from:
            out["seen_from"] = known_from
        if st.baseline_wait:
            out["baseline_wait"] = True
        if st.baseline_done:
            out["baseline"] = {"actual": sorted(st.base_actual_dates), "ledger": sorted(st.base_ledger_sigs),
                               "history": sorted(st.base_history_dates)}
        if st.noticed:
            out["noticed"] = [[*key, wall] for key, wall in st.noticed.items()]
        if st.reported:
            out["reported"] = sorted((list(key) for key in st.reported), key=lambda item: json.dumps(item))
        if st.mirror_wm:
            out["mirror_wm"] = st.mirror_wm
        for name in ("accepted_ledger", "pair_slots", "pair_orphans", "missed_days", "min_pending", "pair_slot_seen"):
            value = getattr(st, name)
            if value:
                out[name] = dict(value)
        owners = {k.split("|", 1)[0] for k in st.settle_restored}
        rows = {owner: row for owner, row in st.row_snapshots.items() if owner in owners or _pending_ids(row)}
        if rows:
            out["row_snapshots"] = rows
        if st.settle_restored:
            out["settle_restored"] = {k: [[c, e, since] for c, e, since in v] for k, v in st.settle_restored.items()}
        prev = {owner: dict(counts) for owner, counts in st.prev_pending.items() if counts}
        if prev:
            out["prev_pending"] = prev
        for name in ("gone_pending", "settle_missed"):
            value = {k: n for k, n in getattr(st, name).items() if n}
            if value:
                out[name] = value
        return out

    @staticmethod
    def _hard_sig(payload: dict) -> str:
        """影子文件「硬」内容的摘要:决定、标记、基线、前态。抓取时刻 / 下次到期 / 轮次号 / 活动计数 / 估值槽的具体数值
        这类「软」信息不算 —— 只有它们变了时不值得每分钟把整个文件重写一遍(见 `_persist`)。"""
        hard = {k: v for k, v in payload.items() if k not in ("codes", "counters", "pass_seq", "generation_started_at")}
        hard["counters"] = {k: v for k, v in (payload.get("counters") or {}).items() if k not in _SOFT_COUNTERS}
        codes = {}
        for code, row in (payload.get("codes") or {}).items():
            slim = {k: v for k, v in row.items() if k not in ("next_due_wall", "fetched_wall", "pair_slots", "pair_slot_seen")}
            if row.get("pair_slots"):
                slim["pair_slot_days"] = sorted(row["pair_slots"])
            codes[code] = slim
        hard["codes"] = codes
        return hashlib.sha256(json.dumps(hard, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()

    def _persist(self, gen: _Generation, *, final: bool = False) -> bool:
        """原子写影子文件(自带跨进程锁)。非 final 写入在本代关闭后一律放弃。"""
        path = self._path_fn()
        if self._writer is not None:
            return False                      # 写权模式不写影子文件(原件保留供审计)
        with self._persist_lock:
            with self._lock:
                if not self._loaded or (not final and not self._live(gen)):
                    return False
                if final and gen is not self._generation:
                    return False
                now_wall = self._wall()
                self._fold_days()
                self._compact(now_wall)
                payload = self._snapshot(now_wall)
                now_m = self._mono()
                self._last_persist_m = now_m
                self._dirty = False
                written_sig, last_write_m = self._written_sig, self._last_write_m
            # 内容没变就不写(v1.15.5):原先每次抓取成功都算「有改动」,整个文件约每分钟重写一次、一天上千次。
            # 现在只有决定 / 标记 / 前态真的变了才写;只是抓取时刻、活动计数变了的,最多隔 PERSIST_SOFT_INTERVAL_SECONDS 写一次。
            # 停机时(final)一律写。
            sig = self._hard_sig(payload)
            if (not final and sig == written_sig and last_write_m is not None
                    and now_m - last_write_m < PERSIST_SOFT_INTERVAL_SECONDS):
                with self._lock:
                    if gen is self._generation:
                        self._count("persist_skips")
                return False
            try:
                with _file_lock(path):
                    config.save_json_file(path, payload)
            except Exception as exc:  # noqa: BLE001 — 影子文件写失败只计数,不影响任何主路径
                with self._lock:
                    if gen is self._generation:
                        self._count("persist_errors")
                        self._dirty = True
                logger.warning("官净流影子文件写入失败: %s", exc)
                return False
            with self._lock:
                if gen is self._generation:
                    self._count("persist_writes")
                    self._written_sig = sig
                    self._last_write_m = now_m
            return True

    def _load_file(self) -> dict:
        """读影子文件(`_read_file`)。影子模式下另带回写权待办里的写者代次(`_read_write_marker`,只读),
        装回时据此判断上次运行之后有没有经过写权模式(`_apply_mode_boundary`)。"""
        data = self._read_file()
        if mode() == MODE_SHADOW:
            data[_WRITE_MARKER_KEY] = self._read_write_marker()
        return data

    def _read_write_marker(self) -> dict:
        """只读写权待办(`official_write_journal`,与影子文件同目录)的写者代次:不取它的锁、不写任何文件(待办是原子写的,
        直接读到的就是某一次完整的提交)。只带回代次这一个边界标记,待办里的其它内容一律不进影子状态。
        → `{"state": "ok", "gen": 代次}`(从没登记过写者 = 0)/ `{"state": "missing"}` / `{"state": "unreadable"}`。"""
        from core.engine import official_write_journal as journal
        path = self._path_fn().with_name(journal.FILE_NAME)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"state": "missing"}
        except (OSError, ValueError) as exc:
            logger.warning("官净流影子读不出写权待办 %s,按模式切换边界未知处理(重新取基线): %s", path.name, exc)
            return {"state": "unreadable"}
        writer = raw.get("writer") if isinstance(raw, dict) else None
        gen = writer.get("gen") if isinstance(writer, dict) else None
        if (not isinstance(raw, dict) or raw.get("schema") != journal.SCHEMA
                or (writer is not None and (isinstance(gen, bool) or not isinstance(gen, int) or gen < 0))):
            logger.warning("官净流影子读到的写权待办 %s 结构不认识,按模式切换边界未知处理(重新取基线)", path.name)
            return {"state": "unreadable"}
        return {"state": "ok", "gen": gen if writer is not None else 0}

    def _read_file(self) -> dict:
        """读影子文件;不存在 → 空;损坏 → 改名 `.corrupt-<ts>` 备份后从空开始并 WARNING。"""
        path = self._path_fn()
        if not path.exists():
            return {}
        try:
            with _file_lock(path):
                with path.open("r", encoding="utf-8") as stream:
                    data = json.load(stream)
            if not isinstance(data, dict) or data.get("schema") != SCHEMA_VERSION:
                raise ValueError(f"结构不认识(schema={data.get('schema') if isinstance(data, dict) else type(data).__name__})")
            return data
        except (OSError, ValueError) as exc:
            backup = path.with_name(f"{path.name}.corrupt-{datetime.now().strftime('%Y%m%d%H%M%S')}")
            try:
                os.replace(path, backup)
            except OSError:
                backup = None
            logger.warning("官净流影子文件损坏,已备份为 %s 并从空开始: %s", backup, exc)
            return {}

    def _install(self, data: dict) -> None:
        """调用方持 `_lock`:把读到的影子文件装回内存(计数续增、决策续对账、上次 act 免重复记)。"""
        now_wall, now_m = self._wall(), self._mono()
        counters = data.get("counters")
        if isinstance(counters, dict):
            self._counters = {k: int(v) for k, v in counters.items()
                              if isinstance(v, int) and not isinstance(v, bool) and v >= 0}
        decisions = data.get("decisions")
        if isinstance(decisions, list):
            self._decisions = [d for d in decisions if isinstance(d, dict) and d.get("kind") in KINDS
                               and isinstance(d.get("status"), str)]
        mismatches = data.get("mismatches")
        if isinstance(mismatches, list):
            self._mismatches = [m for m in mismatches if isinstance(m, dict)][-MISMATCHES_MAX:]
        late = data.get("late_seconds")
        # 落后时长样本只接着用同一口径的(v1.15.5 之前的样本混有首次启动的基线核对,不再沿用;`late_actual` 计数照旧续增)。
        if isinstance(late, list) and data.get("late_v") == LATE_SAMPLES_VERSION:
            self._late = [float(x) for x in late if isinstance(x, (int, float)) and not isinstance(x, bool)]
        unpredicted = data.get("unpredicted")
        if isinstance(unpredicted, list):
            self._unpredicted = [u for u in unpredicted if isinstance(u, dict)][-UNPREDICTED_MAX:]
        days = data.get("days")
        if isinstance(days, dict):
            self._days = {str(day): dict(bucket) for day, bucket in days.items()
                          if isinstance(bucket, dict) and len(str(day)) == 10}
            for bucket in self._days.values():
                for name in ("codes", "codes_adj"):
                    if not isinstance(bucket.get(name), dict):
                        bucket.pop(name, None)
                    else:
                        bucket[name] = {key: v for key, v in bucket[name].items()
                                        if isinstance(v, str) and len(v) == len(KINDS)}
        pass_seq = data.get("pass_seq")
        if isinstance(pass_seq, int) and not isinstance(pass_seq, bool) and pass_seq > self._pass_seq:
            self._pass_seq = pass_seq
        next_id = data.get("next_id")
        ids = [d.get("id") for d in self._decisions if isinstance(d.get("id"), int)]
        self._next_id = max([next_id if isinstance(next_id, int) else 1] + [i + 1 for i in ids])
        codes = data.get("codes")
        if isinstance(codes, dict):
            for code, raw in codes.items():
                if not is_simple_fund_code(code) or not isinstance(raw, dict):
                    continue
                st = _CodeState()
                last = raw.get("last")
                if isinstance(last, dict):
                    st.last = last
                    if _ymd(last.get("date")):
                        st.seen_dates.add(_ymd(last.get("date")))
                for name in ("handled_ledger", "pair_decided"):
                    marks = raw.get(name)
                    if isinstance(marks, dict):
                        setattr(st, name, {str(k): float(v) for k, v in marks.items()
                                           if isinstance(v, (int, float)) and not isinstance(v, bool)})
                marks = raw.get("handled_settle")
                if isinstance(marks, dict):
                    st.handled_settle = {
                        str(k): [float(t) for t in v if isinstance(t, (int, float)) and not isinstance(t, bool)]
                        for k, v in marks.items() if isinstance(v, list)}
                baselines = raw.get("settle_baselines")
                if isinstance(baselines, dict):
                    st.settle_baselines = {
                        str(k): {"full": {str(h): int(n) for h, n in b["full"].items() if isinstance(n, int)},
                                 "day": int(b.get("day") or 0),
                                 "days": ({str(h): int(n) for h, n in b["days"].items() if isinstance(n, int)}
                                          if isinstance(b.get("days"), dict) else {}),
                                 "at": float(b.get("at") or 0), "seq": int(b.get("seq") or 0),
                                 **({"qty": int(b["qty"])} if isinstance(b.get("qty"), int)
                                    and not isinstance(b.get("qty"), bool) else {})}
                        for k, b in baselines.items() if isinstance(b, dict) and isinstance(b.get("full"), dict)}
                claims = raw.get("settle_claims")
                if isinstance(claims, dict):
                    st.settle_claims = {
                        str(k): [{"o": int(c["o"]), "at": float(c.get("at") or 0), "seq": int(c.get("seq") or 0)} for c in v
                                 if isinstance(c, dict) and isinstance(c.get("o"), int) and not isinstance(c.get("o"), bool)]
                        for k, v in claims.items() if isinstance(v, list)}
                seen = raw.get("history_seen")
                if isinstance(seen, dict):
                    st.history_seen = {str(o): {str(h): int(n) for h, n in v.items()
                                               if isinstance(n, int) and not isinstance(n, bool)}
                                       for o, v in seen.items() if isinstance(v, dict)}
                active = raw.get("settle_active")
                if isinstance(active, dict):
                    st.settle_active = {str(k): int(n) for k, n in active.items()
                                        if isinstance(n, int) and not isinstance(n, bool) and n > 0}
                backoff = raw.get("backoff_s")
                if isinstance(backoff, (int, float)) and not isinstance(backoff, bool) and backoff >= 0:
                    st.backoff_s = min(float(backoff), BACKOFF_MAX_SECONDS)
                try:
                    self._install_extra(st, raw, now_wall, now_m, code)
                except Exception as exc:  # noqa: BLE001 — 单只基金的续接状态读不回来:只它按新基金从头建基线,不连累其它基金
                    logger.warning("官净流影子 %s 的续接状态无法装回,按首次看到处理: %s", code, exc)
                    fresh = _CodeState()
                    for name in ("last", "seen_dates", "handled_ledger", "pair_decided", "handled_settle",
                                 "settle_baselines", "settle_claims", "history_seen", "settle_active", "backoff_s"):
                        setattr(fresh, name, getattr(st, name))
                    fresh.seen_known_from = None     # 续接状态读不回来:完整起点也按「文件里没有」处理
                    st = fresh
                    self._count("install_errors")
                self._codes[code] = st
        for d in self._decisions:
            if d.get("kind") == "actual" and d.get("code") in self._codes and _ymd(d.get("date")):
                self._codes[d["code"]].seen_dates.add(_ymd(d.get("date")))
        # 文件里没有 `seen_from` 的基金(v1.15.5 及之前写的:已见净值日 v1.15.5 才开始落盘,更早见过的没留下):
        # 完整起点取装回后记得的最早一天 —— 比它早的日期见没见过无从得知;一个都不记得的按从头完整。
        for st in self._codes.values():
            if st.seen_known_from is None:
                st.seen_known_from = min(st.seen_dates) if st.seen_dates else ""
        self._apply_mode_boundary(data, now_wall)

    def _apply_mode_boundary(self, data: dict, now_wall: float) -> None:
        """调用方持 `_lock`(`_install` 收尾):模式切换边界。

        写权模式(`FC_OFFICIAL_STREAM=1`)运行期间,官方净值、入账、结算、配对由官净流自己写。之后再以影子模式启动时,
        切换前影子手里的预测和前态不能拿来核这段时间写下的结果。启动时比对写权待办的写者代次与影子文件里记下的代次:
        - 代次变大(其间有过写权模式)、变小(待办被重置)、原先见过待办现在没有了、或待办读不出来(边界未知)→ 在这里切一刀:
          切换前还没结案的决定一律收口成「被取代」(原因 `mode_boundary`,不是例外;已 24 小时未确认的,当天的结果照旧),
          每只基金的对账状态全部重置 —— 下次抓取按首次看到这只基金处理,从盘上重新取基线(净值那条记为基线核对);
          决定、明细、计数与逐日汇总原样保留。记一条边界:时刻、写者代次、原因、本段第一条决定的序号(更早的决定不再为
          本段的漏记 / 无预测作证,见 `_in_segment`)、从哪天起重新累计连续披露日(边界当天切换前已有结果则从次日起)。
        - 影子文件本来就是空的(新装 / 损坏重建):没有可切的,只记下代次。
        - 没有 `_load_file` 带回的标记(非影子模式,或直接装回):只装回已记下的边界,不判。
        只认写者代次这一个标记,待办里的其它内容一律不进影子状态。"""
        raw_gen = data.get("write_gen")
        prev = raw_gen if isinstance(raw_gen, int) and not isinstance(raw_gen, bool) and raw_gen > 0 else 0
        loaded = data.get("mode_boundaries")
        self._boundaries = [b for b in loaded if isinstance(b, dict)][-MODE_BOUNDARIES_MAX:] if isinstance(loaded, list) else []
        self._write_gen = prev
        floors = [b["first_id"] for b in self._boundaries
                  if isinstance(b.get("first_id"), int) and not isinstance(b.get("first_id"), bool)]
        self._segment_floor = max(floors) if floors else 0
        marker = data.get(_WRITE_MARKER_KEY)
        if not isinstance(marker, dict):
            return
        state, gen = marker.get("state"), marker.get("gen")
        if state == "ok" and isinstance(gen, int) and not isinstance(gen, bool):
            reason = "write_period" if gen > prev else ("journal_reset" if gen < prev else None)
            new_gen = gen
        elif state == "missing":
            reason, new_gen = ("journal_missing" if prev else None), 0
        else:
            reason, new_gen = "journal_unreadable", prev
        if new_gen != self._write_gen:
            self._write_gen = new_gen
            self._dirty = True
        if reason is None or not (self._decisions or self._days or data.get("codes")):
            return
        day = _day_of(now_wall)
        from_day = day
        if day and day in self._days:
            from_day = (datetime.strptime(day, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
        first_id = self._next_id
        closed = 0
        for d in self._decisions:
            if d.get("status") not in _OPEN:
                continue
            if d["status"] == "unconfirmed":
                d["boundary_was"] = "unconfirmed"
            self._resolve(d, "superseded", now_wall, reason="mode_boundary", force=True)
            closed += 1
        for code in list(self._codes):
            self._codes[code] = _CodeState()
        self._boundaries = [*self._boundaries, {
            "at": now_wall, "day": day, "from_day": from_day, "reason": reason,
            "writer_gen": gen if state == "ok" else None, "prev_gen": prev or None,
            "first_id": first_id, "closed": closed,
        }][-MODE_BOUNDARIES_MAX:]
        self._segment_floor = first_id
        self._count("mode_boundaries")
        if closed:
            self._count("mode_boundary_closed", closed)
        self._dirty = True
        logger.warning("官净流影子:模式切换边界(%s,写者代次 %s → %s),收口切换前未结案的决定 %d 条,各基金从盘上重新取基线",
                       reason, prev or None, gen if state == "ok" else "未知", closed)

    def _in_segment(self, d) -> bool:
        """决定是否属于当前这一段(最近一次模式切换边界之后记下的);从没切过 → 都属于。"""
        if not self._segment_floor:
            return True
        ident = d.get("id")
        return isinstance(ident, int) and not isinstance(ident, bool) and ident >= self._segment_floor

    @staticmethod
    def _install_extra(st: _CodeState, raw: dict, now_wall: float, now_m: float, code: str | None = None) -> None:
        """把 `_state_extra` 落盘的那部分装回(见该函数说明)。金额字段按资金表加载的同一套规则还原成 Decimal。"""
        def num(value) -> bool:
            return isinstance(value, (int, float)) and not isinstance(value, bool)

        def marks(name) -> dict:
            value = raw.get(name)
            return {str(k): float(v) for k, v in value.items() if num(v)} if isinstance(value, dict) else {}

        def counts(value) -> Counter:
            return Counter({str(k): int(v) for k, v in value.items()
                            if isinstance(v, int) and not isinstance(v, bool) and v > 0}) \
                if isinstance(value, dict) else Counter()

        # 轮询节奏:还原「上次抓到的净值日 + 抓取时刻」,到期时间仍由 _due_m 每拍按当时的规则现算(15:00 一过照样转短间隔);
        # 原先重启后全部基金立即重抓一遍。失败退避中的基金沿用落盘的下次重试时刻。
        fetched_wall, act_date = raw.get("fetched_wall"), raw.get("act_date")
        if num(fetched_wall) and isinstance(act_date, str) and _ymd(act_date):
            st.act = {"date": act_date, **_ttl_flags(raw.get("act_flags"), code)}
            st.last_fetch_wall = float(fetched_wall)
            st.fetched_m = now_m - max(0.0, now_wall - float(fetched_wall))
            next_due = raw.get("next_due_wall")
            if st.backoff_s > 0 and num(next_due):
                st.retry_m = now_m + min(max(0.0, float(next_due) - now_wall), BACKOFF_MAX_SECONDS)
        seen = raw.get("seen_dates")
        if isinstance(seen, list):
            st.seen_dates.update(d for d in seen if isinstance(d, str) and _ymd(d) == d)
        known_from = raw.get("seen_from")
        st.seen_known_from = known_from if isinstance(known_from, str) and (not known_from or _ymd(known_from) == known_from) \
            else None                        # None = 文件里没有(或读不懂):由 `_install` 收尾时按旧文件处理
        st.baseline_wait = hk_mutual.is_mutual(code) and raw.get("baseline_wait") is True
        if (st.baseline_wait and st.retry_m is None and num(raw.get("next_due_wall"))
                and raw["next_due_wall"] <= now_wall):
            st.retry_m = now_m
        base = raw.get("baseline")
        if isinstance(base, dict):
            st.baseline_done = True
            for name, key in (("base_actual_dates", "actual"), ("base_ledger_sigs", "ledger"),
                              ("base_history_dates", "history")):
                values = base.get(key)
                setattr(st, name, {v for v in values if isinstance(v, str)} if isinstance(values, list) else set())
        noticed = raw.get("noticed")
        if isinstance(noticed, list):
            for item in noticed:
                if isinstance(item, list) and len(item) >= 3 and isinstance(item[0], str) and num(item[-1]):
                    st.noticed[tuple(item[:-1])] = float(item[-1])
        reported = raw.get("reported")
        if isinstance(reported, list):
            st.reported = {tuple(item) for item in reported
                           if isinstance(item, list) and len(item) >= 2 and isinstance(item[0], str)}
        wm = raw.get("mirror_wm")
        if isinstance(wm, dict) and isinstance(wm.get("d"), str):
            st.mirror_wm = {"d": wm.get("d"), "n": wm.get("n"), "r": wm.get("r")}
            # 旧文件缺字段仍为未知；同日涨幅暂缺时保留原有不借旧涨幅的判据。
            if wm.get("basis") in ("nav", "event"):
                st.mirror_wm["basis"] = wm["basis"]
        st.accepted_ledger = marks("accepted_ledger")
        st.pair_orphans = marks("pair_orphans")
        st.missed_days = marks("missed_days")
        slots = raw.get("pair_slots")
        if isinstance(slots, dict):
            st.pair_slots = {str(day): slot for day, slot in slots.items() if isinstance(slot, dict)}
        slot_seen = raw.get("pair_slot_seen")
        if isinstance(slot_seen, dict):
            st.pair_slot_seen = {
                str(day): {"sig": rec["sig"], "seq": rec.get("seq") if num(rec.get("seq")) else None,
                           "at": rec.get("at") if num(rec.get("at")) else None,
                           "later": [v for v in rec.get("later") or [] if isinstance(v, dict)][-SLOT_LATER_MAX:]}
                for day, rec in slot_seen.items() if isinstance(rec, dict) and isinstance(rec.get("sig"), str)}
        rows = raw.get("row_snapshots")
        if isinstance(rows, dict):
            st.row_snapshots = {str(owner): config._decimalize_fund_record(row)
                                for owner, row in rows.items() if isinstance(row, dict)}
        restored = raw.get("settle_restored")
        if isinstance(restored, dict):
            for key, items in restored.items():
                kept = []
                for item in items if isinstance(items, list) else ():
                    if not (isinstance(item, list) and len(item) == 3 and isinstance(item[0], str)
                            and isinstance(item[1], dict) and num(item[2])):
                        continue
                    container, entry, since = item
                    wrapper = {container: entry if container == _LEGACY_SELL else [entry]}
                    config._decimalize_fund_record(wrapper)
                    kept.append((container, entry, float(since)))
                if kept:
                    st.settle_restored[str(key)] = kept
        prev = raw.get("prev_pending")
        if isinstance(prev, dict):
            st.prev_pending = {str(owner): counts(value) for owner, value in prev.items() if isinstance(value, dict)}
        st.gone_pending = counts(raw.get("gone_pending"))
        st.settle_missed = counts(raw.get("settle_missed"))
        low = raw.get("min_pending")
        if isinstance(low, dict):
            st.min_pending = {str(k): int(v) for k, v in low.items()
                              if isinstance(v, int) and not isinstance(v, bool) and v >= 0}

    def days(self) -> dict:
        """逐披露日汇总的只读副本(先把现存决定汇进去)。键 = 披露日(北京日期);`codes` 里每只基金一个 4 字符串,
        按 actual / ledger / settle / pair 各一位,字符含义见 `_DAY_RANK`。"""
        with self._lock:
            self._fold_days()
            return copy.deepcopy(self._days)

    # ── 诊断 ──────────────────────────────────────────────────────────
    def stats(self) -> dict:
        """只出计数(零值不出,`running` / `generation` 恒出)。不含金额 / 用户信息。"""
        with self._lock:
            now = self._mono()
            gauges = {
                "codes": len(self._codes),
                "due_now": sum(1 for st in self._codes.values() if not st.inflight and self._due_m(st) <= now),
                "backoff_codes": sum(1 for st in self._codes.values() if st.backoff_s > 0),
                "last_fetch_ms": round(self._last_fetch_ms, 1),
                "scan_ms": round(self._scan_ms, 1),
                "disk_wait_ms_max": round(self._disk_wait_ms_max, 1),
                "pair_orphans": sum(len(st.pair_orphans) for st in self._codes.values()),
                "late_seconds_p50": _percentile(self._late, 50),
                "late_seconds_p95": _percentile(self._late, 95),
                "late_seconds_max": round(max(self._late), 1) if self._late else 0.0,
            }
            counters = dict(self._counters)
            generation = self._generation.index
        out = {"running": self.is_running(), "generation": generation, "mode": mode()}
        for key, value in {**gauges, **counters}.items():
            if value:
                out[key] = value
        writer = self._writer
        if writer is not None:
            out["writer"] = {k: v for k, v in writer.stats().items() if v}
        elif self._writer_failure:
            out["unavailable"] = self._writer_failure
        return out


STREAM = OfficialStream()


def start() -> bool:
    return STREAM.start()


def stop(timeout: float = 5.0) -> None:
    STREAM.stop(timeout=timeout)


def stats() -> dict:
    return STREAM.stats()
