"""官方历史净值共享取数层(收益走势 / 收益日历共用,v1.12.12 从收益走势服务抽出)。

* 严格分页成功的官净按账户持久化到 ``.fc_returns_nav_cache.json``(文件名沿用 v1.11.1)：
  5 分钟内复用；到期后绕过进程缓存严格补抓最近 2 页，只在日期与旧缓存重叠时合并；覆盖页数
  不足、每 7 天全量校验或增量与旧缓存不相交时才严格深抓。部分响应与残缺序列不落盘。
* 历史官净请求统一走 :class:`core.data.NavHistoryPolicy`：专用 Session、连接/读取超时、有限
  重试与总预算；行情、估值等其他功能的取数不受影响。
* 两个消费方用同一套「相关基金」与页深(见 ``_relevant_funds`` / ``_holding_start``)，避免
  各自按活跃基金集合淘汰对方的缓存条目。
* ``allow_stale=True``(收益日历)在刷新失败时退回磁盘里已校验的旧官净并单列 ``stale_codes``：
  旧官净仍是官方事实，只是最后一笔之后的日子要按抓取失败未确认；收益走势保持旧契约，刷新
  失败即整只不可用。
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import math
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field as dataclass_field
from datetime import date
from pathlib import Path
from threading import Lock
from typing import Mapping, Sequence

from core import config as core_config, hk_mutual, mutual_history
from core.data import FETCHER, NavHistoryPolicy
from core.funds_schema import FundViews
from core.portfolio_returns import (
    PRECISION_UNAVAILABLE,
    SHARES_DUST,
    build_share_timeline,
    nav_series_from_total_return_rows,
)
from core.timeutil import parse_ymd
from core.user_store import require_store
from web.observability import stage

logger = logging.getLogger(__name__)

# 单次构建里历史官净网络取数的总预算(秒)。截止后不再发新请求，未完成的基金按失败处理：
# 严格调用方整只降级、残缺序列不缓存；已成功的基金照常落盘，下一轮只需补剩下的。
NAV_HISTORY_BUDGET_SECONDS = 60.0


def history_policy(*, budget_seconds: float | None = NAV_HISTORY_BUDGET_SECONDS) -> NavHistoryPolicy:
    """历史官净请求策略：专用 Session + 超时 + 以当前时刻起算的总预算。"""
    deadline = None if budget_seconds is None else time.monotonic() + budget_seconds
    return NavHistoryPolicy(deadline=deadline)


@dataclass
class OfficialNavFetch:
    records_by_code: dict[str, list[Mapping]] = dataclass_field(default_factory=dict)
    unavailable: list[str] = dataclass_field(default_factory=list)
    stale_codes: list[str] = dataclass_field(default_factory=list)


_NAV_DISK_CACHE_SCHEMA = "portfolio_returns_nav_v1"
_NAV_DISK_CACHE_TTL_SEC = 5 * 60
_NAV_DISK_FULL_REFRESH_SEC = 7 * 24 * 60 * 60
_NAV_DISK_INCREMENTAL_PAGES = 2
_NAV_DISK_MAX_RECORDS = 5000
_NAV_RECORD_FIELDS = ("FSRQ", "DWJZ", "JZZZL", "FHFCZ", "FHFCBZ")
# 官净缓存按完整文件身份保存已校验快照。内部快照不向调用方暴露；读取时只复制
# 本轮基金子集，避免把 6MB 级 parse/hash 成本换成同量级全表 deepcopy。
_NAV_DISK_MEMO_MAX_ENTRIES = 8
_NAV_DISK_MEMO: "OrderedDict[tuple, dict[str, dict]]" = OrderedDict()
_NAV_DISK_MEMO_LOCK = Lock()
_NAV_DISK_LOAD_LOCK = Lock()


def _stat_identity(path) -> tuple:
    """返回可识别原子替换与同尺寸覆写的文件身份。"""
    path = Path(path)
    try:
        stat = path.stat()
    except FileNotFoundError:
        return ("missing",)
    except OSError as exc:
        raise RuntimeError(f"收益缓存事实文件不可读:{path}") from exc
    return (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)


def _relevant_funds(funds: FundViews) -> FundViews:
    relevant = []
    for fund in funds or ():
        timeline = build_share_timeline(fund)
        if (
            timeline.precision == PRECISION_UNAVAILABLE
            or timeline.current_shares > SHARES_DUST
            or timeline.events
            or any(shares > SHARES_DUST for _day, shares in timeline.steps)
        ):
            relevant.append(fund)
    return relevant


def _slice_nav_records(
    records: Sequence[Mapping],
    *,
    start: date | None,
    end: date,
) -> list[Mapping]:
    """先裁原始记录、再构建复权序列，隔离共享大缓存的偶然扩容。"""

    dated: list[tuple[date, Mapping]] = []
    undated: list[Mapping] = []
    for record in records or ():
        if not isinstance(record, Mapping):
            continue
        parsed = parse_ymd(record.get("FSRQ"))
        if parsed is None:
            # 让复权构建器继续对带公司行动的坏日期 fail-closed，不能在裁剪层吞掉。
            undated.append(record)
        elif parsed <= end:
            dated.append((parsed, record))
    if start is None:
        return [*undated, *(record for _day, record in dated)]
    prior_days = [day for day, _record in dated if day < start]
    baseline = max(prior_days) if prior_days else None
    return [
        *undated,
        *(
            record
            for day, record in dated
            if day >= start or (baseline is not None and day == baseline)
        ),
    ]


def _holding_start(funds: Sequence[Mapping]) -> date | None:
    candidates = []
    for fund in funds:
        timeline = build_share_timeline(fund)
        candidates.extend(day for day, shares in timeline.steps if shares > SHARES_DUST)
        if not timeline.steps:
            created = parse_ymd(fund.get("created"))
            if created is not None:
                candidates.append(created)
    return min(candidates) if candidates else None


def _nav_max_pages(start: date | None, today: date) -> int:
    if start is None:
        return 250
    calendar_days = max(1, (today - start).days + 1)
    return min(250, max(2, math.ceil(calendar_days / 20) + 2))


def _returns_nav_cache_path(store) -> Path:
    return Path(require_store(store).root) / ".fc_returns_nav_cache.json"


def _normalize_cached_nav_records(records) -> list[dict] | None:
    """校验并收窄官净缓存字段；任何歧义都拒绝整只基金缓存。"""
    if not isinstance(records, list) or not records or len(records) > _NAV_DISK_MAX_RECORDS:
        return None
    normalized = []
    seen = set()
    for raw in records:
        if not isinstance(raw, Mapping):
            return None
        day = raw.get("FSRQ")
        if not isinstance(day, str) or parse_ymd(day) is None or day in seen:
            return None
        row = {}
        for field in _NAV_RECORD_FIELDS:
            value = raw.get(field)
            if (
                isinstance(value, bool)
                or value is not None and not isinstance(value, (str, int, float))
                or isinstance(value, float) and not math.isfinite(value)
            ):
                return None
            if field in raw:
                row[field] = value
        if "FSRQ" not in row:
            return None
        seen.add(day)
        normalized.append(row)
    normalized.sort(key=lambda item: item["FSRQ"], reverse=True)
    return normalized if FETCHER._build_total_return_series(normalized) else None


def _normalize_fetched_nav_records(records, *, max_pages) -> list[dict] | None:
    """把更深的进程缓存裁成与本次网络页预算相同的最新窗口后校验。"""
    rows = list(records or ())
    limit = min(_NAV_DISK_MAX_RECORDS, max_pages * 20)
    return _normalize_cached_nav_records(rows[:limit])


def _nav_cache_entry_digest(code, records, refreshed_at, full_refreshed_at, max_pages) -> str:
    payload = json.dumps(
        [code, records, refreshed_at, full_refreshed_at, max_pages],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return f"sha256:{hashlib.sha256(payload.encode()).hexdigest()}"


def _make_nav_cache_entry(code, records, refreshed_at, full_refreshed_at, max_pages):
    entry = {
        "records": records,
        "refreshed_at": refreshed_at,
        "full_refreshed_at": full_refreshed_at,
        "max_pages": max_pages,
    }
    entry["digest"] = _nav_cache_entry_digest(code, **entry)
    return entry


def _finite_cache_timestamp(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        converted = float(value)
    except (OverflowError, ValueError):
        return None
    return converted if math.isfinite(converted) else None


def _invalidate_returns_nav_cache_memo(path) -> None:
    """清除指定账户缓存路径的旧身份快照。"""
    path_key = str(Path(path).resolve())
    with _NAV_DISK_MEMO_LOCK:
        stale = [key for key in _NAV_DISK_MEMO if key[0] == path_key]
        for key in stale:
            _NAV_DISK_MEMO.pop(key, None)


def _register_returns_nav_cache_memo(
    path, entries: Mapping[str, Mapping], *, expected_identity=None,
) -> bool:
    """把刚成功落盘的已验证视图绑定到新的文件身份。"""
    path = Path(path)
    try:
        before = _stat_identity(path)
    except RuntimeError:
        _invalidate_returns_nav_cache_memo(path)
        return False
    if before == ("missing",) or (
        expected_identity is not None and before != expected_identity
    ):
        _invalidate_returns_nav_cache_memo(path)
        return False
    # 两个调用点都移交本地已验证字典；浅拷贝顶层即可，避免写后再复制整份 records。
    snapshot = dict(entries)
    try:
        after = _stat_identity(path)
    except RuntimeError:
        _invalidate_returns_nav_cache_memo(path)
        return False
    if before != after:
        return False
    path_key = str(path.resolve())
    memo_key = (path_key, after)
    with _NAV_DISK_MEMO_LOCK:
        stale = [key for key in _NAV_DISK_MEMO if key[0] == path_key and key != memo_key]
        for key in stale:
            _NAV_DISK_MEMO.pop(key, None)
        _NAV_DISK_MEMO[memo_key] = snapshot
        _NAV_DISK_MEMO.move_to_end(memo_key)
        while len(_NAV_DISK_MEMO) > _NAV_DISK_MEMO_MAX_ENTRIES:
            _NAV_DISK_MEMO.popitem(last=False)
    return True


def _reset_returns_nav_cache_memo() -> None:
    """测试与离线压测辅助：清空官净文件快照 memo。"""
    with _NAV_DISK_MEMO_LOCK:
        _NAV_DISK_MEMO.clear()


def _load_returns_nav_cache_snapshot_locked(store) -> dict[str, dict]:
    """按完整文件身份读取并校验一次官净缓存，返回内部只读快照。"""
    path = _returns_nav_cache_path(store)
    path_key = str(path.resolve())
    for _attempt in range(3):
        try:
            before = _stat_identity(path)
        except RuntimeError:
            _invalidate_returns_nav_cache_memo(path)
            return {}
        if before == ("missing",):
            _invalidate_returns_nav_cache_memo(path)
            return {}
        memo_key = (path_key, before)
        with _NAV_DISK_MEMO_LOCK:
            cached = _NAV_DISK_MEMO.get(memo_key)
            if cached is not None:
                _NAV_DISK_MEMO.move_to_end(memo_key)
                return cached
        try:
            raw = core_config.load_json_file(path, {})
        except (OSError, UnicodeError, ValueError, TypeError, RecursionError):
            raw = {}
        valid = {}
        if isinstance(raw, dict) and raw.get("schema") == _NAV_DISK_CACHE_SCHEMA:
            entries = raw.get("funds")
            if isinstance(entries, dict):
                for code, entry in entries.items():
                    if not isinstance(code, str) or not isinstance(entry, dict):
                        continue
                    records = _normalize_cached_nav_records(entry.get("records"))
                    refreshed_at = _finite_cache_timestamp(entry.get("refreshed_at"))
                    full_refreshed_at = _finite_cache_timestamp(entry.get("full_refreshed_at"))
                    max_pages = entry.get("max_pages")
                    digest = entry.get("digest")
                    if (
                        records is None
                        or refreshed_at is None
                        or full_refreshed_at is None
                        or isinstance(max_pages, bool)
                        or not isinstance(max_pages, int)
                        or not 1 <= max_pages <= 250
                        or not isinstance(digest, str)
                        or full_refreshed_at > refreshed_at
                    ):
                        continue
                    normalized_entry = _make_nav_cache_entry(
                        code, records, refreshed_at, full_refreshed_at, max_pages,
                    )
                    if digest == normalized_entry["digest"]:
                        valid[code] = normalized_entry
        try:
            after = _stat_identity(path)
        except RuntimeError:
            _invalidate_returns_nav_cache_memo(path)
            return {}
        if before != after:
            continue
        if not _register_returns_nav_cache_memo(
            path, valid, expected_identity=after,
        ):
            continue
        with _NAV_DISK_MEMO_LOCK:
            return _NAV_DISK_MEMO.get(memo_key, {})
    return {}


def _load_returns_nav_cache_snapshot(store) -> dict[str, dict]:
    """串行化 cache miss，避免并发首读重复 parse/hash 同一大文件。"""
    with _NAV_DISK_LOAD_LOCK:
        return _load_returns_nav_cache_snapshot_locked(store)


def _load_returns_nav_cache(store, codes=None) -> dict[str, dict]:
    """返回官净缓存独立视图；codes 给定时只复制本轮基金。"""
    snapshot = _load_returns_nav_cache_snapshot(store)
    selected = None if codes is None else {code for code in codes if isinstance(code, str)}
    loaded_at = time.time()
    return {
        code: copy.deepcopy(entry)
        for code, entry in snapshot.items()
        if (selected is None or code in selected)
        and entry["refreshed_at"] <= loaded_at
    }


def _merge_incremental_nav_records(cached, fresh, *, max_records) -> list[dict] | None:
    """完整的最近页与旧历史有重叠才合并，防错码/分页漂移制造断层。"""
    cached_rows = _normalize_cached_nav_records(cached)
    fresh_rows = _normalize_cached_nav_records(fresh)
    if cached_rows is None or fresh_rows is None:
        return None
    cached_days = {row["FSRQ"] for row in cached_rows}
    if not cached_days.intersection(row["FSRQ"] for row in fresh_rows):
        return None
    oldest_fresh = min(row["FSRQ"] for row in fresh_rows)
    # 最近两页是完整响应：边界内以新响应为准，也让上游删除/撤回的记录消失。
    by_day = {
        row["FSRQ"]: row for row in cached_rows
        if row["FSRQ"] < oldest_fresh
    }
    by_day.update({row["FSRQ"]: row for row in fresh_rows})
    merged = list(by_day.values())
    merged.sort(key=lambda item: item["FSRQ"], reverse=True)
    return merged[:min(_NAV_DISK_MAX_RECORDS, max_records)]


def _persist_returns_nav_cache(store, updates: Mapping[str, Mapping], active_codes) -> None:
    resolved = require_store(store)
    active = {code for code in active_codes if isinstance(code, str)}
    try:
        resolved.ensure_dirs()
        with resolved.lock:
            # 锁内按最新完整文件身份取本账户仍活跃基金；跨进程写入先 merge 再原子替换。
            current = _load_returns_nav_cache(resolved, active)
            for code, entry in updates.items():
                previous = current.get(code)
                if previous is None or entry["refreshed_at"] >= previous["refreshed_at"]:
                    current[code] = copy.deepcopy(dict(entry))
            current = {code: entry for code, entry in current.items() if code in active}
            path = _returns_nav_cache_path(resolved)
            core_config.save_json_file(
                path,
                {"schema": _NAV_DISK_CACHE_SCHEMA, "funds": current},
                mode=0o600,
            )
            # 已持久化视图与写后身份直接绑定，后续读取不再 parse/hash 整文件。
            _register_returns_nav_cache_memo(path, current)
    except OSError as exc:
        logger.warning("收益官净缓存写入失败(%s): %s", resolved.username, exc)


def fetch_official_nav_records(
    funds: FundViews,
    *,
    max_pages: int,
    require_complete: bool,
    store=None,
    policy: NavHistoryPolicy | None = None,
    allow_stale: bool = False,
    force_full_codes: Sequence[str] = (),
) -> OfficialNavFetch:
    """一次抓取最宽官净原始记录；各窗口仍必须先裁原始记录再复权。

    ``force_full_codes``：调用方已证实有历史缺口的基金，本轮跳过 TTL 与增量、直接严格深抓
    一次(定向重试；限频由调用方负责，不能每次开窗都触发)。

    ``funds`` 来自收益走势 / 收益日历的 FundTable 读取视图(v1.12.23 T11 第③组),code 恒可用。
    """
    result = OfficialNavFetch()
    if not funds:
        return result
    # 只有严格分页调用能证明响应完整；宽松调用永不读写这份持久缓存。
    cache_enabled = store is not None and require_complete
    active_codes = tuple(fund["code"] for fund in funds)
    disk_cache = _load_returns_nav_cache(store, active_codes) if cache_enabled else {}
    forced = {code for code in force_full_codes if isinstance(code, str)}
    now = time.time()
    updates = {}

    def get_nav_full(code, **kwargs):
        # 未传策略时保持旧调用形状(测试替身与历史调用方不认识 policy 参数)。
        if policy is not None:
            kwargs["policy"] = policy
        return FETCHER.get_nav_full(code, **kwargs)

    with stage("returns_nav_fetch"):
        def fetch_one(fund):
            code = fund["code"]
            if hk_mutual.is_mutual(code):
                # 互认只走带份额身份和逐日分红判据的历史。不能混用境内分页缓存。
                data = mutual_history.records(
                    FETCHER.mutual_session, code, start=_holding_start([fund]),
                    deadline=getattr(policy, "deadline", None),
                )
                return code, data, None, False
            cached = disk_cache.get(code)
            cache_covers = cached is not None and cached["max_pages"] >= max_pages
            cache_age = now - cached["refreshed_at"] if cached is not None else None
            if cache_covers and cache_age is not None and code not in forced \
                    and 0 <= cache_age < _NAV_DISK_CACHE_TTL_SEC:
                return code, list(cached["records"]), None, False

            full_age = now - cached["full_refreshed_at"] if cached is not None else None
            require_full = (
                code in forced
                or not cache_covers
                or full_age is None
                or full_age < 0
                or full_age >= _NAV_DISK_FULL_REFRESH_SEC
            )
            fetch_pages = max_pages if require_full else min(
                max_pages, _NAV_DISK_INCREMENTAL_PAGES,
            )

            def stale_or_empty():
                # 刷新失败：收益日历可退回已校验旧官净(只覆盖到它的最后一笔)，收益走势不可。
                if allow_stale and cache_covers:
                    return code, list(cached["records"]), None, True
                return code, [], None, False

            fetched = get_nav_full(
                code, max_pages=fetch_pages, require_complete=require_complete,
                cache_result=require_full,
                # 已有磁盘条目后的刷新必须取上游真值，不能把两层 300s TTL 串起来；
                # 仅无磁盘条目的首次冷构建允许复用进程内完整缓存。定向重试同样要取上游真值。
                skip_cache_read=cached is not None or code in forced,
            )
            normalized = _normalize_fetched_nav_records(
                fetched, max_pages=fetch_pages,
            )
            if normalized is None:
                return stale_or_empty()

            if require_full:
                records = normalized
                entry = _make_nav_cache_entry(
                    code, records, now, now, max_pages,
                )
                return code, records, entry, False

            merged = _merge_incremental_nav_records(
                cached["records"], normalized,
                max_records=cached["max_pages"] * 20,
            )
            if merged is None:
                # 最近页与旧历史不相交时不能拼接；改走一次严格深抓。
                try:
                    fetched = get_nav_full(
                        code, max_pages=max_pages, require_complete=require_complete,
                        skip_cache_read=True,
                    )
                except Exception:
                    return stale_or_empty()
                merged = _normalize_fetched_nav_records(fetched, max_pages=max_pages)
                if merged is None:
                    return stale_or_empty()
                full_refreshed_at = now
            else:
                full_refreshed_at = cached["full_refreshed_at"]
            entry = _make_nav_cache_entry(
                code,
                merged,
                now,
                full_refreshed_at,
                max(cached["max_pages"], max_pages),
            )
            return code, merged, entry, False

        with ThreadPoolExecutor(max_workers=min(4, len(funds)), thread_name_prefix="returns-fetch") as pool:
            futures = {pool.submit(fetch_one, fund): fund["code"] for fund in funds}
            for future in as_completed(futures):
                code = futures[future]
                try:
                    fetched_code, records, entry, stale = future.result()
                except Exception:  # noqa: BLE001
                    result.unavailable.append(code)
                    continue
                result.records_by_code[fetched_code] = records
                if not records:
                    result.unavailable.append(fetched_code)
                elif stale:
                    result.stale_codes.append(fetched_code)
                elif entry is not None:
                    updates[fetched_code] = entry
    if cache_enabled and updates:
        _persist_returns_nav_cache(
            store, updates, active_codes,
        )
    result.unavailable = sorted(set(result.unavailable))
    result.stale_codes = sorted(set(result.stale_codes))
    return result


def _fetch_nav_records(
    funds: FundViews, *, max_pages: int, require_complete: bool, store=None,
    policy: NavHistoryPolicy | None = None,
) -> tuple[dict[str, list[Mapping]], list[str]]:
    """收益走势旧契约：刷新失败即整只不可用，返回 (记录, 不可用代码)。"""
    fetched = fetch_official_nav_records(
        funds, max_pages=max_pages, require_complete=require_complete, store=store,
        policy=policy,
    )
    return fetched.records_by_code, fetched.unavailable


def _history_series(code, records, *, start, end):
    window = _slice_nav_records(records, start=start, end=end)
    rows = (mutual_history.total_return_series(window, code) if hk_mutual.is_mutual(code)
            else FETCHER._build_total_return_series(window))
    return nav_series_from_total_return_rows(rows)


def _nav_series_from_records_window(records_by_code, *, start: date | None, end: date):
    return {
        code: _history_series(code, records, start=start, end=end)
        for code, records in records_by_code.items()
    }
