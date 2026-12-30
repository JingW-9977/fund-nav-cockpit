"""共享展示证据闸 `evidence_gate`(v1.13.0 首页「永不重建」阶段 A;方案 4.7「共享证据闸」)。

为什么要有它:展示账本 `display_evidence.json` 按**基金代码**共享,`scope`(账户)不是隔离键。任何一个写者
(首页发布、`/api/valuation`、`/internal/refresh` 预建、builder 子进程经 RPC)拿着**旧基底**算出的行去记证据,
都可能在别的写者已处理过更新官净之后,把旧 pending 写回展示账本(重新建槽),之后再被配对就会覆盖
`history` 里的正确样本。所以顺序控制必须按基金代码、对全部写者生效,且检查与记录在同一临界区内完成。

实现:`display_evidence.record_display_batch` 前面**唯一**的进程内包装,持进程级闸锁:
① **分片 `actual` 身份**:批内每个带 dict `actual` 的 code,先比调用方消费时的分片身份(`identities`,来自
   monitor 结果 `_cache_view.file_identities`)与此刻 stat 到的身份;身份变了才读该分片正文,按落盘口径
   (`same_persisted`,剥离内部窗口键)比对整个 `actual` —— 日期前进、同日净值 / 涨幅修订、`base_nav` 修订
   都算变化。香港互认份额另核行里带来的逐日结论(`_official_window`:更早净值日的涨跌幅、前值、是否已核实):
   它决定展示账本给哪一天留样、补配、收尾,最新净值与公开字段相同而更早某天不同的旧基底同样拒绝。
   对可能独立配对的美股冠军，再核实内部官净的披露间隔和标签结论。
   没给 `identities` 时直接比正文。盘上没有该 code 条目(维护删除 / 测试环境)时无从比对,不作拒绝理由;
   盘上**读不出来**(布局异常等)按不可验证拒绝(fail-closed)。
② **目标日已观测**:候选行会在账本里走 `_capture_action == "create"`(重新建槽)、而 `history[code]` 已有该
   目标日同策略版本的配对行 → 拒绝;候选行只是完成**既有**等待样本(`replace` / `close_snapshot`,即「官净早于
   收盘到达、收盘后补采再配对」)→ 放行。判定直接复用账本自己的 `_plan_batch` / `_capture_action`(只读,不改
   `_LAST_SEEN`),不另抄规则;闸没有自己的持久状态,重启后以磁盘账本为准。
③ **沿用值**：读不到记账台的基金额外核对缓存身份与同日已发布的展示记录。
   核对与记录在实际写账的进程内持同一组锁，新行情本身不能证明缓存里的冻结预测更新。
任一 code 失败 → 抛 `EvidenceGateRejected`(逐 code 原因),整份候选**不记**;调用方据此不发布(状态机)或只在
响应里标状态(`/api/valuation`)。冻结文件 `display_evidence.py` 一个字节不改。
"""
import logging
from collections.abc import Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime
from threading import RLock

from core import config, mutual_identity, quant_cache_store
from core.money import same_persisted, strict_decimal
from core.safe_num import safe_finite
from core.valuation.constants import _DISPLAY_POLICY_VERSION
from core.valuation import champion_model, display_evidence, official_window

logger = logging.getLogger(__name__)

_GATE_LOCK = RLock()

REASON_ACTUAL_CHANGED = "actual_changed"
REASON_DISK_UNREADABLE = "disk_unreadable"
REASON_TARGET_DAY_OBSERVED = "target_day_already_observed"


class EvidenceGateRejected(RuntimeError):
    """整份候选被闸拒绝;`reasons` = {code: 原因}。

    也接受单个消息串构造(`build_process.rebuild_exception` 跨进程按 `cls(message)` 重建,此时 `reasons` 为空)。
    """

    def __init__(self, reasons_or_message):
        if isinstance(reasons_or_message, Mapping):
            self.reasons = dict(reasons_or_message)
            detail = ", ".join(f"{code}={reason}" for code, reason in sorted(self.reasons.items()))
            super().__init__(f"展示证据闸拒绝整份候选: {detail}")
        else:
            self.reasons = {}
            super().__init__(str(reasons_or_message))


def identities_for(view, codes):
    """从 monitor 结果的 `_cache_view`(CacheSnapshot)取批内 code 的分片身份;视图缺失 / 无身份时返回 None。"""
    stamps = getattr(view, "file_identities", None)
    if not isinstance(stamps, Mapping) or not stamps:
        return None
    return {code: stamps[code] for code in codes if code in stamps}


def _disk_actuals(codes):
    """盘上各 code 当前 `actual`(原样,含内部窗口键,由调用方取公开形态或逐日结论);缓存不存在按全部缺失。
    读失败上抛给调用方判拒绝。"""
    if not codes:
        return {}
    try:
        data = quant_cache_store.read_cache_at(
            config.CACHE_FILE, tuple(codes), active_cache_file=config.CACHE_FILE,
        )
    except FileNotFoundError:
        return {}
    found = {}
    for code in codes:
        entry = data.get(code) if isinstance(data, Mapping) else None
        if isinstance(entry, Mapping) and isinstance(entry.get("actual"), Mapping):
            found[code] = entry["actual"]
        elif isinstance(data, Mapping) and code in data:
            found[code] = None  # 区分整条不存在与条目仍在但官净已不可用
    return found


def _same_daily_conclusions(code, carried, disk_actual) -> bool:
    """互认份额：行里带来的逐日结论是不是盘上这份官方记录整理出来的。普通基金不带、不核，恒为真。

    两边都按展示账本读取时的口径规范化后比（涨跌幅保留六位小数，前值按数值）。行里没带而盘上有、
    或盘上已不是完整官方记录而行里还带着，都算不同。
    """
    if not mutual_identity.is_mutual(code):
        return True

    def canon(raw):
        window = display_evidence._official_window({"_official_window": raw})
        if window is None:
            return None
        return {day: (None if item["rate"] is None else round(item["rate"], 6), strict_decimal(item["base_nav"]))
                for day, item in window.items()}

    expected = official_window.daily_conclusions(mutual_identity.verified_actual(code, disk_actual))
    return canon(carried) == canon(expected)


def _check_actual_identity(rows, identities, reasons):
    consumed, carried, us_labels = {}, {}, {}
    for row in rows:
        code = row.get("code")
        actual = row.get("actual")
        if isinstance(code, str) and code and isinstance(actual, Mapping) and code not in consumed:
            consumed[code] = actual
            carried[code] = row.get("_official_window")
            if "_us_display_label" in row:
                us_labels[code] = row["_us_display_label"]
    if not consumed:
        return
    suspects = list(consumed)
    if isinstance(identities, Mapping):
        known = [code for code in suspects if code in identities]
        if known:
            try:
                current = dict(config.cache_entry_file_identities(tuple(known)))
            except (OSError, ValueError, RuntimeError) as exc:
                logger.warning("展示证据闸读取分片身份失败,按不可验证拒绝: %s", type(exc).__name__)
                for code in known:
                    reasons[code] = REASON_DISK_UNREADABLE
                current = {}
                known = []
            # 身份未变 → actual 必然未变,免读正文;身份变了(可能只是别的账户写回估值槽)才比正文。
            suspects = [code for code in suspects
                        if code not in known or current.get(code) != identities[code]]
    if not suspects:
        return
    try:
        on_disk = _disk_actuals(suspects)
    except (OSError, ValueError, RuntimeError) as exc:
        logger.warning("展示证据闸读取分片正文失败,按不可验证拒绝: %s", type(exc).__name__)
        for code in suspects:
            reasons.setdefault(code, REASON_DISK_UNREADABLE)
        return
    for code in suspects:
        disk = on_disk.get(code)
        if disk is None:
            if code in on_disk and (code in us_labels or (mutual_identity.is_mutual(code) and carried[code] is not None)):
                reasons[code] = REASON_ACTUAL_CHANGED
            continue
        if not same_persisted(official_window.public_actual(consumed[code]), official_window.public_actual(disk)):
            reasons[code] = REASON_ACTUAL_CHANGED
        elif code in us_labels and us_labels[code] != display_evidence.us_display_label(code, disk):
            # 同日同涨幅仍可能修订前一披露日，旧结论不能给新一批官净放行。
            reasons[code] = REASON_ACTUAL_CHANGED
        elif not _same_daily_conclusions(code, carried[code], disk):
            reasons[code] = REASON_ACTUAL_CHANGED


def _history_has(ledger, code, target, display_policy_version) -> bool:
    rows = (ledger.get("history") or {}).get(code)
    if not isinstance(rows, list):
        return False
    return any(
        isinstance(row, dict)
        and display_evidence._day(row.get("date")) == target
        and row.get("display_policy_version") == display_policy_version
        for row in rows
    )


def _check_target_day(rows, *, display_policy_version, scope, incomparable_dates, reasons):
    ledger = display_evidence.load_display_evidence()
    if ledger.get("corrupt"):
        return  # 账本损坏由 record_display_batch 自己拒绝(DisplayEvidenceCorruptError),闸不抢它的语义
    pending = ledger.get("pending") or {}
    plans = display_evidence._plan_batch(
        rows, display_policy_version=display_policy_version, scope=scope,
        now=display_evidence.now_bjt(), incomparable_dates=incomparable_dates or {},
    )
    for plan in plans:
        intent = plan["intent"]
        code = plan["code"]
        if intent is None or code in reasons:
            continue
        code_pending = pending.get(code)
        by_version = code_pending.get(intent["target"]) if isinstance(code_pending, dict) else None
        # v1.15.2:被记账台候选接管展示的行按它自己那一段的展示身份核
        policy = display_evidence._plan_policy(plan, display_policy_version)
        sample = by_version.get(policy) if isinstance(by_version, dict) else None
        action = display_evidence._capture_action(sample, intent)
        if action == "create" and _history_has(ledger, code, intent["target"], policy):
            reasons[code] = REASON_TARGET_DAY_OBSERVED


@dataclass(frozen=True)
class FallbackCheck:
    """只带读不到记账台的基金及其缓存身份，供实际写账的进程核对。"""

    identities: dict
    started_at: float | None

    @classmethod
    def from_monitor(cls, data, overlay_codes=()):
        if not isinstance(data, dict):
            return None
        inputs = data.get("_cycle_inputs")
        inputs = inputs if isinstance(inputs, dict) else {}
        summary = data.get("summary") or {}
        codes = set((inputs.get("cycle_state") or {}).get("champion_unreadable") or ())
        codes.update(summary.get("uncommitted_champion_unreadable") or ())
        codes.update(overlay_codes)
        if not codes:
            return None
        view = data.get("_cache_view")
        # 缺身份也保留该代码，写入前无法核实就拒绝；不把整个账户的缓存送进进程间通信。
        stamps = dict.fromkeys(codes)
        if summary.get("cache_persisted") is not False and isinstance(view, config.CacheSnapshot):
            for code in codes.intersection(view.scope_codes or ()):
                stamps[code] = view.file_identities.get(code)
        return cls(stamps, inputs.get("monitor_started_at"))


def _quote_order(revision):
    """热流序号会随重启归零,先比发布时间,同一时刻再比序号。旧证据和独立抓取可能没有版本。"""
    if not isinstance(revision, str):
        return None
    parts = revision.split(":")
    if len(parts) != 3 or parts[0] != "quote" or not parts[1].isascii() or not parts[1].isdecimal():
        return None
    wall = safe_finite(parts[2])
    return (wall, int(parts[1])) if wall is not None else None


def _captured_at(sample):
    """已落盘的展示时间，旧记录缺时间或时区时无法证明先后。"""
    value = sample.get("captured_at")
    if not isinstance(value, str):
        return None
    captured = datetime.fromisoformat(value)
    return captured.timestamp() if captured.tzinfo is not None else None


def _base_evidence_current(evidence, started_at, unreadable_codes):
    ledger = display_evidence.load_display_evidence()
    if ledger.get("corrupt"):
        return False
    rows = (row for row in evidence.get("capture_rows") or () if row.get("code") in unreadable_codes)
    plans = display_evidence._plan_batch(
        rows, display_policy_version=_DISPLAY_POLICY_VERSION,
        scope=evidence.get("scope") or "", now=display_evidence.now_bjt(),
        incomparable_dates=evidence.get("incomparable_dates") or {},
    )
    for plan in plans:
        intent = plan["intent"]
        if intent is None:
            continue
        incoming = intent["sample"]
        order = _quote_order(incoming["revision"])
        samples = ledger["pending"].get(plan["code"], {}).get(intent["target"], {})
        own_policy = plan["policy"]
        own_latest = (samples.get(own_policy) or {}).get("latest") or {}
        same_value = (own_latest.get("estimate"), own_latest.get("source")) == (incoming["estimate"], incoming["source"])
        # 用盘上同一候选、同值、同来源的那笔作证。新底稿的计算时间不能证明沿用值更晚。
        confirmed_at = None
        if len(samples) > 1 and same_value and champion_model.is_champion_identity(own_policy):
            confirmed_at = _captured_at(own_latest)
        for policy, sample in samples.items():
            latest = sample.get("latest") or {}
            prior = _quote_order(latest.get("revision"))
            # 同值的新行情不会重写账本;当前进程仍记得它的版本。
            seen = display_evidence._LAST_SEEN.get(plan["code"], {}).get((intent["target"], policy), {})
            seen_order = _quote_order(seen.get("revision"))
            if seen_order is not None and (prior is None or seen_order > prior):
                prior = seen_order
            if prior is not None and order is not None and prior > order:
                return False
            if not latest:
                continue
            if policy == own_policy and same_value:
                continue
            # 普通盘中记录须早于本遍开始。候选或收盘记录只允许与已核实的较晚候选并存；
            # 两个身份分开记账。同秒、缺时间、改同一候选的值或退回现行算法都不能这样放行。
            protected = champion_model.is_champion_identity(policy) or latest.get("after_close")
            cutoff = confirmed_at if protected else started_at
            captured = _captured_at(latest)
            if cutoff is None or captured is None:
                return False
            last_update = max(captured, prior[0]) if prior is not None else captured
            if last_update >= int(cutoff):
                return False
    return True


@contextmanager
def guard_base_fallback(fallback, evidence):
    """仅复核读不到记账台的基金；持锁直到记账完成，首页发布时还覆盖页面换值。"""
    with _GATE_LOCK, ExitStack() as locks:
        try:
            current = locks.enter_context(config.guard_cache_identities(fallback.identities))
            if current:
                # 和记账写入保持同一加锁顺序,让其它进程也不能在核对与写回之间插入较新的样本。
                locks.enter_context(display_evidence._BATCH_LOCK)
                locks.enter_context(config.state_file_lock(display_evidence.DISPLAY_EVIDENCE_FILE))
                current = _base_evidence_current(evidence or {}, fallback.started_at, fallback.identities)
        except (OSError, KeyError, ValueError, TypeError, OverflowError, RuntimeError) as exc:
            logger.warning("底稿展示证据无法核实: %s", type(exc).__name__)
            current = False
        yield current


def check(rows, *, identities=None, display_policy_version=None, scope="", incomparable_dates=None) -> dict:
    """只读校验,返回 {code: 原因};空 dict = 放行。调用方须在 `_GATE_LOCK` 内调用以保证与记录同临界区。"""
    reasons = {}
    _check_actual_identity(rows, identities, reasons)
    if isinstance(display_policy_version, str) and display_policy_version:
        _check_target_day(
            rows, display_policy_version=display_policy_version, scope=scope or "",
            incomparable_dates=incomparable_dates, reasons=reasons,
        )
    return reasons


def record_display_batch(rows, *, identities=None, fallback=None, **kwargs):
    """全部证据写者的唯一入口:校验 → 放行则原样转交 `display_evidence.record_display_batch` 并返回其结果;
    任一 code 失败抛 `EvidenceGateRejected`,不记任何一行。`kwargs` 与账本函数相同
    (`display_policy_version` / `incomparable_dates` / `scope`)。"""
    prepared = [row for row in rows if isinstance(row, dict)]
    guard = _GATE_LOCK if fallback is None else guard_base_fallback(fallback, {"capture_rows": prepared, **kwargs})
    with guard as current:
        if fallback is not None and not current:
            raise EvidenceGateRejected(dict.fromkeys(fallback.identities, "stale_fallback"))
        reasons = check(
            prepared, identities=identities,
            display_policy_version=kwargs.get("display_policy_version"),
            scope=kwargs.get("scope") or "",
            incomparable_dates=kwargs.get("incomparable_dates"),
        )
        if reasons:
            raise EvidenceGateRejected(reasons)
        return display_evidence.record_display_batch(prepared, **kwargs)
