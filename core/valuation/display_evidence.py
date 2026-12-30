"""用户最终展示估值的全局证据账本。

训练误差仍留在 ``quant_engine_cache.error_history``。本账本只记录 web 最终投影后的
展示值，按基金代码、目标净值日和展示策略版本去重，避免多账户重复计样。
"""
from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from datetime import datetime, timedelta
from pathlib import Path
from threading import RLock
from typing import Iterable

from core.config import DATA_DIR, save_json_file, state_file_lock
from core.safe_num import safe_finite
from core.money import strict_decimal
from core.timeutil import BJT, now_bjt
from core.valuation import champion_model, nav_alignment, official_sanity, official_window, session_schedule

DISPLAY_EVIDENCE_FILE = Path(DATA_DIR) / "display_evidence.json"
_MAX_HISTORY_PER_FUND = 30
_MAX_DIAGNOSTICS_PER_FUND = 30
_MAX_PENDING_DAYS_PER_FUND = 30
# 「多场不可比」诊断家族名；具体拦截原因(monitor 学习闸 learning_block)另存 ``block`` 字段。
# 改版前写入的旧行没有 ``block``，读侧按家族名归类，家族计数口径不变。
MULTI_SESSION_INCOMPARABLE = "multi_session_incomparable"
_MAX_BLOCK_LEN = 64
_MEM_LOCK = RLock()
_MEM = {"stamp": None, "data": None}
logger = logging.getLogger(__name__)


class DisplayEvidenceCorruptError(ValueError):
    """展示证据文件损坏；写路径必须 fail-closed，禁止按空账本覆盖。"""


def _day(value) -> str | None:
    if not isinstance(value, str):
        return None
    digits = "".join(ch for ch in value if ch.isdigit())[:8]
    if len(digits) != 8:
        return None
    try:
        datetime.strptime(digits, "%Y%m%d")
    except ValueError:
        return None
    return digits


def _empty() -> dict:
    return {"version": 1, "pending": {}, "history": {}, "diagnostics": {}}


def _validate_display_payload(payload: dict) -> None:
    """校验写侧会解引用的嵌套容器，并锁住各基金有界列表/日期槽。"""
    for code, days in payload["pending"].items():
        if not isinstance(code, str) or not isinstance(days, dict) \
                or len(days) > _MAX_PENDING_DAYS_PER_FUND:
            raise DisplayEvidenceCorruptError("展示证据 pending 基金层无效")
        for day, versions in days.items():
            if _day(day) is None or not isinstance(versions, dict):
                raise DisplayEvidenceCorruptError("展示证据 pending 日期层无效")
            for version, sample in versions.items():
                if not isinstance(version, str) or not isinstance(sample, dict):
                    raise DisplayEvidenceCorruptError("展示证据 pending 策略层无效")
                if "latest" in sample and not isinstance(sample["latest"], dict):
                    raise DisplayEvidenceCorruptError("展示证据 pending latest 无效")
                if sample.get("close_snapshot") is not None \
                        and not isinstance(sample.get("close_snapshot"), dict):
                    raise DisplayEvidenceCorruptError("展示证据 pending 收盘快照无效")
                if "conflicts" in sample and not isinstance(sample["conflicts"], list):
                    raise DisplayEvidenceCorruptError("展示证据 pending 冲突列表无效")
                if sample.get("official") is not None and not isinstance(sample.get("official"), dict):
                    raise DisplayEvidenceCorruptError("展示证据 pending 早到官净标记无效")
    for key, limit in (("history", _MAX_HISTORY_PER_FUND),
                       ("diagnostics", _MAX_DIAGNOSTICS_PER_FUND)):
        for code, rows in payload[key].items():
            if not isinstance(code, str) or not isinstance(rows, list) or len(rows) > limit \
                    or any(not isinstance(row, dict) for row in rows):
                raise DisplayEvidenceCorruptError(f"展示证据字段 {key} 嵌套结构无效")


def _file_stamp():
    try:
        stat = DISPLAY_EVIDENCE_FILE.stat()
        return str(DISPLAY_EVIDENCE_FILE.resolve()), stat.st_mtime_ns, stat.st_size
    except FileNotFoundError:
        return str(DISPLAY_EVIDENCE_FILE.resolve()), None, None


def _load_strict() -> dict:
    if not DISPLAY_EVIDENCE_FILE.exists():
        return _empty()
    try:
        payload = json.loads(DISPLAY_EVIDENCE_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DisplayEvidenceCorruptError("展示证据文件不可读") from exc
    if not isinstance(payload, dict) or payload.get("version") != 1:
        raise DisplayEvidenceCorruptError("展示证据文件结构或版本无效")
    for key in ("pending", "history", "diagnostics"):
        if not isinstance(payload.get(key, {}), dict):
            raise DisplayEvidenceCorruptError(f"展示证据字段 {key} 无效")
        payload.setdefault(key, {})
    _validate_display_payload(payload)
    return payload


def load_display_evidence() -> dict:
    """只读加载并按文件戳复用；损坏时返回带状态的空视图，绝不写回。"""
    stamp = _file_stamp()
    with _MEM_LOCK:
        if _MEM["data"] is not None and _MEM["stamp"] == stamp:
            try:
                _validate_display_payload(_MEM["data"])
            except DisplayEvidenceCorruptError:
                logger.error("展示证据账本内存视图损坏，读侧按缺样返回")
                return {**_empty(), "corrupt": True}
            return _MEM["data"]
    try:
        payload = _load_strict()
    except DisplayEvidenceCorruptError:
        logger.error("展示证据账本损坏，读侧按缺样返回，写侧将拒绝覆盖")
        return {**_empty(), "corrupt": True}
    with _MEM_LOCK:
        _MEM.update({"stamp": stamp, "data": payload})
    return payload


def _remember(payload):
    with _MEM_LOCK:
        _MEM.update({"stamp": _file_stamp(), "data": payload})


def _append_diag(ledger, code, row):
    table = ledger.setdefault("diagnostics", {})
    rows = table.get(code)
    if not isinstance(rows, list):
        rows = []
    identity = (row.get("date"), row.get("display_policy_version"), row.get("reason"))
    rows = [old for old in rows if not (
        isinstance(old, dict)
        and (old.get("date"), old.get("display_policy_version"), old.get("reason")) == identity
    )]
    rows.append(row)
    table[code] = rows[-_MAX_DIAGNOSTICS_PER_FUND:]


def _block_label(value) -> str | None:
    """诊断 ``block`` 只收非空短字符串；其余按缺省处理(读侧归入家族名)。"""
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value[:_MAX_BLOCK_LEN] if value else None


def _revision(row) -> str:
    """同一行情/投影版本的稳定身份；只用于判定跨账户同快照冲突，不作为落盘条件。"""
    value = row.get("_display_revision")
    return value.strip() if isinstance(value, str) and value.strip() else ""


# 各市场收盘后等待行情落定的缓冲：A 股 15:00 收盘集合竞价即定价；港股收盘后还有
# 10 分钟收市竞价，指数最终值在其后才稳定。
_CLOSE_SETTLE_MINUTES = {"cn": 2, "hk": 10}


def _display_market(row) -> str:
    """展示值随哪个市场变动。

    港股/美股指数锚按对应市场；A 股锚、场内 ETF 代理锚与均值都随 A 股交易时段
    定格，按 A 股处理。
    """
    anchor = row.get("anchor_code")
    if isinstance(anchor, str):
        prefix = anchor.strip().lower()[:2]
        if prefix in ("hk", "us"):
            return prefix
    return "cn"


def _display_after_close(row, market, target, now) -> bool:
    """这次展示是否发生在其所属市场该净值日收盘之后。

    美股的目标净值日与交易场次映射由海外分场投影负责，是否仍在交易由其「盘中」
    标签给出；A 股与港股按交易所公布的收盘时刻加落定缓冲判断，早收盘日沿用
    `session_schedule` 的公布表，未收录日期保守按常规收盘。
    """
    if market == "us":
        return "盘中" not in (row.get("est_source") or "")
    return _market_closed(market, target, now)


def _market_closed(market, target, now) -> bool:
    """A 股 / 港股的目标净值日是否已收盘(交易所公布收盘时刻 + 落定缓冲)。"""
    hhmm = session_schedule.session_close_hhmm(market, target)
    try:
        close_at = datetime(int(target[:4]), int(target[4:6]), int(target[6:8]),
                            int(hhmm[:2]), int(hhmm[2:4]), tzinfo=BJT)
    except (TypeError, ValueError):
        return False
    return now >= close_at + timedelta(minutes=_CLOSE_SETTLE_MINUTES.get(market, 0))


def _close_passed(sample, target, now) -> bool:
    """待配对样本所属市场在目标日是否已收盘；美股由展示标签判断、旧样本无市场信息，均无收盘可等。"""
    latest = sample.get("latest") if isinstance(sample.get("latest"), dict) else {}
    market = latest.get("market")
    if market not in _CLOSE_SETTLE_MINUTES:
        return True
    return _market_closed(market, target, now)


def row_market_closed(row, target, now) -> bool | None:
    """展示行所属市场(A 股 / 港股)在目标净值日是否已收盘(含落定缓冲)，与 close_snapshot 同一口径。

    供当日收益「盘中实时 / 盘中锁定」标签复用(``web.services.daily_pnl_service``)。美股锚的
    收盘由海外分场投影判断，不走这里；美股锚或缺带时区的时钟时返回 None，由调用方保持原语义。
    """
    market = _display_market(row if isinstance(row, dict) else {})
    if market not in _CLOSE_SETTLE_MINUTES or not isinstance(now, datetime) or now.tzinfo is None:
        return None
    return _market_closed(market, target, now)


# 进程内「同一身份最近一次见到的采集」。跨账户冲突只在同一行情快照内成立；热流序号每 5 秒
# 推进，若为比对序号而每轮落盘，展示数值没变也会整表重写账本。序号因此只放内存，账本只在
# 展示数值/来源、收盘快照、冲突或官净配对真正变化时写盘。常规部署为单 worker，内存即进程
# 真相；进程重启后由首轮采集重新建立，不影响已落盘的 latest。
_LAST_SEEN: dict[str, dict[tuple[str, str], dict]] = {}
_LAST_SEEN_MAX_CODES = 4096
_BATCH_LOCK = RLock()


def _capture_intent(row, *, scope, now, official_day):
    """本行可记录的最终展示值；官方回显/缺值/训练侧无待配对槽时返回 None。

    目标日已出官净的非官方展示(``on_official_day``)只供「官净早于收盘到达、仍在等收盘后
    展示」的样本补采，不会新建待配对，也不接收盘前值，见 `_capture_action`。
    """
    # 休市占位零仍可能带上个交易日的日期。只跳过采集，迟到的官方净值仍要配对。
    if row.get("market_closed_today"):
        return None
    estimate = safe_finite(row.get("est_rate"))
    target = _day(row.get("effective_date"))
    source = row.get("est_source")
    if estimate is None or not target or source == "官方":
        return None
    # v1.15.2:标签是记账台候选的展示,必须带着它那一段的展示身份;身份不明的不记(不能落到全局版本那一段里)。
    if champion_model.is_champion_source(source) and not champion_model.is_champion_identity(
            row.get("_display_identity")):
        return None
    on_official_day = target == official_day
    # 训练侧在官净到达时即弹出该日槽位，官净日补采以账本自己的等待样本为准。
    if row.get("_display_pending") is False and not on_official_day:
        return None
    market = _display_market(row)
    detail = row.get("est_accumulation")
    # 官净到达时待配槽可能已弹出，须在看到合格单场预测时留证。旧样本缺证据不推断。
    independent = (
        market == "us" and champion_model.is_champion_source(source)
        and champion_model.is_champion_identity(row.get("_display_identity"))
        and isinstance(detail, dict) and _day(detail.get("target_nav_date")) == target
        and detail.get("complete") is True and detail.get("session_count") == 1
        and detail.get("includes_inflight") is False and detail.get("reference") is False
    )
    return {
        "target": target,
        "on_official_day": on_official_day,
        "conflict": None,
        "sample": {
            "estimate": round(estimate, 4),
            "source": source or "",
            "captured_at": now.isoformat(timespec="seconds"),
            "revision": _revision(row),
            "scope": scope,
            "market": market,
            "after_close": _display_after_close(row, market, target, now),
            **({"independent_us_display": True} if independent else {}),
        },
    }


def _row_policy(row, default):
    """这一行展示值记在哪个展示身份下。

    被候选记账台的候选接管展示的行(v1.15.2 的展示开关),用它自己那一段的身份——身份跟着值的来源走,
    由 web 投影层带过来(``_display_identity``:引擎本轮的值用引擎给的,海外回显的值用它所取的那个槽的章),
    且行的来源标签确是记账台候选的;其余一律用批次的全局版本。
    """
    identity = row.get("_display_identity")
    if champion_model.is_champion_identity(identity) and champion_model.is_champion_source(row.get("est_source")):
        return identity
    return default


def _plan_policy(plan, default):
    return plan.get("policy") or default


def _settle_versions(code_pending, plan, default):
    """官净日要结算的展示身份:批次的全局版本,加上账本里这一天还在等的各段候选身份。

    采集那天展示的是候选、官净到达时开关已经变了(关掉、换了候选),那一天的样本仍要按它自己的身份配对,
    不能因为今天的行不再带这个身份就一直挂着。
    """
    versions = [default]
    by_version = code_pending.get(plan["official_day"]) if plan["official_day"] else None
    if isinstance(by_version, dict):
        versions.extend(sorted(
            version for version in by_version
            if version != default and champion_model.is_champion_identity(version)
        ))
    return versions


def _detect_conflict(code, intent, display_policy_version):
    """同一行情快照、不同账户、展示值不同 → 冲突；比对基准取该快照首个账户的值。"""
    sample = intent["sample"]
    revision = sample["revision"]
    if not revision:
        return None
    seen = (_LAST_SEEN.get(code) or {}).get((intent["target"], display_policy_version))
    if not seen or seen.get("revision") != revision or seen.get("scope") == sample["scope"]:
        return None
    if (seen.get("estimate"), seen.get("source")) == (sample["estimate"], sample["source"]):
        return None
    return {
        "revision": revision,
        "first_scope": seen.get("scope") or "",
        "other_scope": sample["scope"],
    }


def _remember_seen(plans, display_policy_version):
    """批次处理完再更新内存基准；已结算日期的身份随之释放，按基金代码分组、总量封顶。"""
    for plan in plans:
        code = plan["code"]
        per_code = _LAST_SEEN.get(code)
        official_day = plan["official_day"]
        policy = _plan_policy(plan, display_policy_version)
        if per_code and official_day:
            for key in [key for key in per_code
                        if key[0] <= official_day and (
                            key[1] in (display_policy_version, policy)
                            or champion_model.is_champion_identity(key[1]))]:
                per_code.pop(key, None)
        intent = plan["intent"]
        if intent is not None:
            key = (intent["target"], policy)
            sample = intent["sample"]
            seen = (per_code or {}).get(key)
            if not sample["revision"]:
                if per_code:
                    per_code.pop(key, None)
            elif not (seen and seen.get("revision") == sample["revision"]
                      and seen.get("scope") != sample["scope"]):
                per_code = _LAST_SEEN.setdefault(code, {})
                per_code[key] = {
                    "revision": sample["revision"], "scope": sample["scope"],
                    "estimate": sample["estimate"], "source": sample["source"],
                }
        if code in _LAST_SEEN and not _LAST_SEEN[code]:
            _LAST_SEEN.pop(code, None)
    overflow = len(_LAST_SEEN) - _LAST_SEEN_MAX_CODES
    if overflow > 0:
        for code in list(_LAST_SEEN)[:overflow]:
            _LAST_SEEN.pop(code, None)


def us_display_label(code, actual):
    """用内部官净核验美股单场展示的标签。向证据写者只传日期和结论，不传官净窗口。"""
    day = official_window.compact_ymd(actual.get("date"))
    rate = actual.get("rate")
    mode = nav_alignment.us_nav_day_mode(code)
    verdict = official_window.learning_block_for_date(actual, day, us_nav_day_mode=mode)
    if not day or official_sanity.check_label(actual, day, rate):
        verdict = "official_label_rejected"
    elif official_window.OFFICIAL_WINDOW_KEY in actual:
        # 有窗口时，目标日缺失、冲突或涨幅不符都不能退回使用顶层涨幅。
        window = actual[official_window.OFFICIAL_WINDOW_KEY]
        if not isinstance(window, Mapping) or official_window.window_from_actual(actual).get(day) != safe_finite(rate):
            verdict = verdict or "official_label_rejected"
    return {"day": day, "verdict": verdict or "ok"}


def _plan_batch(rows, *, display_policy_version, scope, now, incomparable_dates):
    plans = []
    for row in rows:
        code = row.get("code")
        if not isinstance(code, str) or not code:
            continue
        actual = row.get("actual") if isinstance(row.get("actual"), dict) else {}
        official_day = _day(actual.get("date"))
        blocked = incomparable_dates.get(code, {})
        block_detail = None
        if not official_day:
            block_reason = None
        elif isinstance(blocked, dict):
            block_reason = blocked.get(official_day)
            # 值可为原因字符串，或 {"reason": 家族, "block": 具体拦截原因}。
            if isinstance(block_reason, dict):
                block_detail = _block_label(block_reason.get("block"))
                block_reason = block_reason.get("reason")
            if not isinstance(block_reason, str) or not block_reason:
                block_reason = None
                block_detail = None
        else:
            block_reason = MULTI_SESSION_INCOMPARABLE if official_day in blocked else None
        label = row.get("_us_display_label")
        if (block_reason == MULTI_SESSION_INCOMPARABLE and block_detail == "fx_neutral_reference"
                and isinstance(label, dict) and label.get("day") == official_day
                and label.get("verdict") in ("official_nav_gap", "official_nav_gap_unknown")):
            block_detail = label["verdict"]
        intent = _capture_intent(row, scope=scope, now=now, official_day=official_day)
        policy = _row_policy(row, display_policy_version)
        if intent is not None:
            intent["conflict"] = _detect_conflict(code, intent, policy)
        plans.append({
            "code": code, "policy": policy, "actual": actual, "official_day": official_day,
            "official_rate": safe_finite(actual.get("rate")), "block_reason": block_reason,
            "block_detail": block_detail, "intent": intent,
            "us_label_ok": label == {"day": official_day, "verdict": "ok"},
            "window": _official_window(row), "blocked": blocked,
        })
    return plans


def _official_window(row):
    """调用方带来的逐日官方结论 {YYYYMMDD: {"rate": 涨跌幅或 None, "base_nav": 前值或 None}}；没带返回 None。

    只有涨跌幅逐日核实、可能迟到的基金（香港互认份额）才带。带了以后，比最新官净日更早的待配对样本
    不再一律按跳日收尾：那一天净值已出、涨跌幅还在核实的留着等；已经核实的按那一天的涨跌幅补配；
    官方列表里没有的日子照旧按跳日处理。结构不合法的条目逐条丢弃。
    """
    raw = row.get("_official_window")
    if not isinstance(raw, dict):
        return None
    window = {}
    for day, item in raw.items():
        if _day(day) != day or not isinstance(item, dict):
            continue
        rate = item.get("rate")
        base_nav = strict_decimal(item.get("base_nav"))
        window[day] = {
            "rate": None if rate is None or isinstance(rate, bool) else safe_finite(rate),
            "base_nav": str(base_nav) if base_nav is not None and base_nav > 0 else None,
        }
    return window


def _past_plan(plan, day):
    """把逐日结论里更早的某个净值日整理成与最新官净日同形的结算依据；这一天不在结论里返回 None。"""
    window = plan.get("window")
    item = window.get(day) if isinstance(window, dict) else None
    if item is None:
        return None
    blocked = plan.get("blocked")
    reason = blocked.get(day) if isinstance(blocked, dict) else (
        MULTI_SESSION_INCOMPARABLE if day in (blocked or ()) else None)
    detail = None
    if isinstance(reason, dict):
        detail = _block_label(reason.get("block"))
        reason = reason.get("reason")
    if not isinstance(reason, str) or not reason:
        reason, detail = None, None
    return {
        "code": plan["code"], "actual": {"base_nav": item["base_nav"]}, "official_day": day,
        "official_rate": item["rate"], "block_reason": reason, "block_detail": detail,
    }


def _awaiting_verification(plan, day) -> bool:
    """更早的这个净值日净值已出、涨跌幅还在核实，也没有已知的不可比原因：样本留着等核实。"""
    past = _past_plan(plan, day)
    return past is not None and past["official_rate"] is None and not past["block_reason"]


def _conflicts_obsolete(conflicts, revision) -> bool:
    """冲突只属于它自己的行情快照；出现新快照或无快照身份的采集即作废，不能永久挡住配对。"""
    return not revision or all(
        not isinstance(item, dict) or item.get("revision") != revision for item in conflicts
    )


def _capture_action(sample, intent):
    """与已落盘样本相比，这次采集需要的写入；None 表示账本内容不会变化。"""
    if intent["on_official_day"] and not (
            _awaiting_close(sample) and intent["sample"]["after_close"]):
        return None
    if not isinstance(sample, dict) or not isinstance(sample.get("latest"), dict):
        return "create"
    latest = sample["latest"]
    conflicts = sample.get("conflicts") if isinstance(sample.get("conflicts"), list) else []
    new = intent["sample"]
    if intent["conflict"] is not None:
        return None if intent["conflict"] in conflicts else "conflict"
    if latest.get("independent_us_display") != new.get("independent_us_display"):
        return "replace"
    if (latest.get("estimate"), latest.get("source")) != (new["estimate"], new["source"]):
        return "replace"
    # 收盘后首次看到同一展示值：标记为收盘后版本，配对才会采信它。
    if new["after_close"] and latest.get("after_close") is not True:
        return "replace"
    if new["after_close"] and not isinstance(sample.get("close_snapshot"), dict):
        return "close_snapshot"
    if conflicts and _conflicts_obsolete(conflicts, new["revision"]):
        return "clear_conflicts"
    return None


def _apply_capture(by_version, display_policy_version, intent, action):
    new = dict(intent["sample"])
    if action == "create":
        by_version[display_policy_version] = {
            "latest": new,
            "close_snapshot": dict(new) if new["after_close"] else None,
            "conflicts": [],
        }
        return
    sample = by_version[display_policy_version]
    conflicts = sample.get("conflicts") if isinstance(sample.get("conflicts"), list) else []
    if action == "conflict":
        sample["conflicts"] = (conflicts + [intent["conflict"]])[-5:]
        return
    if action == "replace":
        sample["latest"] = new
    if conflicts and _conflicts_obsolete(conflicts, new["revision"]):
        sample["conflicts"] = []
    # 收盘快照 = 所属市场收盘后的首次展示；此后展示再变只更新 latest。
    if new["after_close"] and not isinstance(sample.get("close_snapshot"), dict):
        sample["close_snapshot"] = dict(new)


def _pairing_sample(code_pending, plan, display_policy_version):
    """官净日的待配对样本；只有官方涨幅可用或已知不可比时才结算。"""
    official_day = plan["official_day"]
    by_version = code_pending.get(official_day)
    sample = by_version.get(display_policy_version) if isinstance(by_version, dict) else None
    if isinstance(sample, dict) and (plan["official_rate"] is not None or plan["block_reason"]):
        return sample
    return None


def _awaiting_close(sample) -> bool:
    """官净早于所属市场收盘到达、仍在等收盘后展示的待配对样本。"""
    return isinstance(sample, dict) and isinstance(sample.get("official"), dict)


def _official_marker(plan) -> dict:
    base_nav = strict_decimal(plan["actual"].get("base_nav"))
    return {
        "date": plan["official_day"],
        "rate": round(plan["official_rate"], 4),
        "base_nav": str(base_nav) if base_nav is not None and base_nav > 0 else None,
    }


def _defer_until_close(sample, plan, now) -> bool:
    """最后一次展示仍在收盘前、而所属市场尚未收盘：官净属于早到，保留待配对等收盘后展示。"""
    return (_pairing_block(sample, plan["block_reason"]) == "display_pre_close"
            and not _close_passed(sample, plan["official_day"], now))


def _official_work(code_pending, plan, display_policy_version, now) -> bool:
    official_day = plan["official_day"]
    if not official_day:
        return False
    deferred = False
    for version in _settle_versions(code_pending, plan, display_policy_version):
        sample = _pairing_sample(code_pending, plan, version)
        if sample is None:
            continue
        if not _defer_until_close(sample, plan, now):
            return True
        if sample.get("official") != _official_marker(plan):
            return True
        deferred = True
    past = any(isinstance(day, str) and day < official_day and not _awaiting_verification(plan, day)
               for day in code_pending)
    if deferred:
        # 最新一天还在等收盘后展示。带逐日结论的行里更早的日子刚核实时照样要写（结算时本来就会补配），
        # 不拖到最新一天收盘或下一次别的写入；没带的行（普通基金）沿用原口径。
        return past and plan.get("window") is not None
    return past


def _needs_write(ledger, plans, display_policy_version, now) -> bool:
    """与 `_apply_plans` 同一判据的只读预判；为假时整批不取锁、不重读、不写盘。"""
    pending = ledger.get("pending") or {}
    for plan in plans:
        code_pending = pending.get(plan["code"])
        if not isinstance(code_pending, dict):
            code_pending = {}
        if _official_work(code_pending, plan, display_policy_version, now):
            return True
        intent = plan["intent"]
        if intent is None:
            continue
        by_version = code_pending.get(intent["target"])
        policy = _plan_policy(plan, display_policy_version)
        sample = by_version.get(policy) if isinstance(by_version, dict) else None
        if _capture_action(sample, intent) is not None:
            return True
    return False


def _pairing_block(sample, block_reason):
    if block_reason:
        return block_reason
    if sample.get("conflicts"):
        return "account_projection_conflict"
    latest = sample.get("latest") if isinstance(sample.get("latest"), dict) else sample
    # 最后一次展示仍在所属市场收盘前(例如港股锚只有 15:05 盘中采集)，不能冒充最终展示
    # 与官净配对。缺该字段的是改版前旧样本，维持旧口径照常配对。
    if latest.get("after_close") is False:
        return "display_pre_close"
    return None


def _settle_official(ledger, code, code_pending, plan, display_policy_version, now) -> bool:
    official_day = plan["official_day"]
    changed = False
    for version in _settle_versions(code_pending, plan, display_policy_version):
        changed = _settle_version(ledger, code, code_pending, plan, version, now) or changed
    # 官净日期已经越过的孤儿槽不会再有可比标签，及时清理并留下可观察原因；早到官净仍在等
    # 收盘后展示的样本被越过时，按收盘前展示收尾，而不是记作跳日。
    for skipped_day in [day for day in code_pending
                        if isinstance(day, str) and day < official_day]:
        past = _past_plan(plan, skipped_day)
        if past is not None:
            if past["official_rate"] is None and not past["block_reason"]:
                continue        # 净值已出、涨跌幅还在核实：留着，核实后的那一轮再配
            for version in _settle_versions(code_pending, past, display_policy_version):
                changed = _settle_version(ledger, code, code_pending, past, version, now) or changed
            if skipped_day not in code_pending:
                continue        # 这一天的样本都已按当天的涨跌幅配对或记了诊断
        skipped = code_pending.pop(skipped_day, None)
        skipped_sample = skipped.get(display_policy_version) if isinstance(skipped, dict) else None
        awaiting = _awaiting_close(skipped_sample) or (isinstance(skipped, dict) and any(
            _awaiting_close(sample) for version, sample in skipped.items()
            if champion_model.is_champion_identity(version)
        ))
        _append_diag(ledger, code, {
            "date": skipped_day,
            "display_policy_version": display_policy_version,
            "reason": "display_pre_close" if awaiting else "official_skipped_pending",
        })
        changed = True
    return changed


def _display_block(sample, plan, policy):
    """仅对已核实的人民币候选展示解除原拟合缺汇率限制，保留收盘、冲突和官净校验。"""
    block = plan["block_reason"]
    if (block != MULTI_SESSION_INCOMPARABLE or plan.get("block_detail") != "fx_neutral_reference"
            or not champion_model.is_champion_identity(policy) or "+lab.us." not in policy):
        return block
    latest = sample.get("latest")
    if (not isinstance(latest, dict) or latest.get("independent_us_display") is not True
            or latest.get("after_close") is not True or not champion_model.is_champion_source(latest.get("source"))):
        return block
    # 这里的 actual 已供页面展示，不能用它推断内部窗口有无披露缺口。
    # 缺少同日核验结论（含旧批次）时保留原拦截。
    return None if plan.get("us_label_ok") is True else block


def _settle_version(ledger, code, code_pending, plan, display_policy_version, now) -> bool:
    """官净日里某一个展示身份的待配对样本:配对、记诊断或继续等收盘后展示。"""
    history = ledger.setdefault("history", {})
    official_day = plan["official_day"]
    changed = False
    sample = _pairing_sample(code_pending, plan, display_policy_version)
    if sample is not None and _defer_until_close(sample, plan, now):
        # 官净早于所属市场收盘到达：保留待配对并记住官净，收盘后首次非官方展示到来时再配；
        # 收盘后仍只有收盘前展示(展示已切官方)则在收盘后的批次按 display_pre_close 收尾。
        marker = _official_marker(plan)
        if sample.get("official") != marker:
            sample["official"] = marker
            changed = True
        sample = None
    if sample is not None:
        reason = _pairing_block(sample, _display_block(sample, plan, display_policy_version))
        if reason:
            diag_row = {
                "date": official_day,
                "display_policy_version": display_policy_version,
                "reason": reason,
            }
            # 具体拦截原因只跟随调用方给出的不可比原因落盘；冲突/收盘前等账本内判定不带。
            if reason == plan["block_reason"] and plan.get("block_detail"):
                diag_row["block"] = plan["block_detail"]
            latest = sample.get("latest") if isinstance(sample.get("latest"), dict) else sample
            diag_row["estimate"] = safe_finite(latest.get("estimate"))
            diag_row["official"] = safe_finite(plan.get("official_rate"))
            _append_diag(ledger, code, diag_row)
        else:
            actual = plan["actual"]
            official_rate = plan["official_rate"]
            latest = sample.get("latest") if isinstance(sample.get("latest"), dict) else sample
            estimate = safe_finite(latest.get("estimate"))
            diff = safe_finite(estimate - official_rate) if estimate is not None else None
            if diff is not None:
                rows_out = history.get(code)
                if not isinstance(rows_out, list):
                    rows_out = []
                rows_out = [old for old in rows_out if not (
                    isinstance(old, dict)
                    and _day(old.get("date")) == official_day
                    and old.get("display_policy_version") == display_policy_version
                )]
                base_nav = strict_decimal(actual.get("base_nav"))
                close_snapshot = sample.get("close_snapshot")
                paired_row = {
                    "date": f"{official_day[:4]}-{official_day[4:6]}-{official_day[6:]}",
                    "estimate": round(estimate, 4),
                    "official": round(official_rate, 4),
                    "diff": round(diff, 4),
                    "source": latest.get("source") or "",
                    "display_policy_version": display_policy_version,
                    "captured_at": latest.get("captured_at"),
                    "official_base_nav": (
                        str(base_nav) if base_nav is not None and base_nav > 0 else None
                    ),
                    "close_estimate": safe_finite(close_snapshot.get("estimate"))
                    if isinstance(close_snapshot, dict) else None,
                }
                rows_out.append(paired_row)
                rows_out.sort(key=lambda item: _day(item.get("date")) or "")
                history[code] = rows_out[-_MAX_HISTORY_PER_FUND:]
        by_version = code_pending[official_day]
        by_version.pop(display_policy_version, None)
        if not by_version:
            code_pending.pop(official_day, None)
        changed = True
    return changed


def _apply_intent(ledger, code, code_pending, intent, display_policy_version) -> bool:
    by_version = code_pending.get(intent["target"])
    if not isinstance(by_version, dict):
        by_version = {}
    changed = False
    action = _capture_action(by_version.get(display_policy_version), intent)
    if action is not None:
        _apply_capture(by_version, display_policy_version, intent, action)
        code_pending[intent["target"]] = by_version
        changed = True
    # pending 同样按目标净值日有界；淘汰最老日期，不碰 history。
    if len(code_pending) > _MAX_PENDING_DAYS_PER_FUND:
        for stale_day in sorted(code_pending)[:-_MAX_PENDING_DAYS_PER_FUND]:
            code_pending.pop(stale_day, None)
            _append_diag(ledger, code, {
                "date": stale_day,
                "display_policy_version": display_policy_version,
                "reason": "pending_capacity_evicted",
            })
            changed = True
    return changed


def _apply_plans(ledger, plans, display_policy_version, now) -> bool:
    pending = ledger.setdefault("pending", {})
    ledger.setdefault("history", {})
    changed = False
    for plan in plans:
        code = plan["code"]
        code_pending = pending.get(code)
        if not isinstance(code_pending, dict):
            code_pending = {}
        intent = plan["intent"]
        # 采集记在这一行自己的展示身份下(被记账台候选接管的行不是全局版本);结算按全局版本
        # 加这一天还在等的各段候选身份逐个做。
        policy = _plan_policy(plan, display_policy_version)
        # 官净日的收盘后补采必须先落到 latest，结算才会用它配对；其余采集在结算之后处理。
        if intent is not None and intent["on_official_day"]:
            changed = _apply_intent(ledger, code, code_pending, intent, policy) or changed
        if plan["official_day"]:
            changed = _settle_official(ledger, code, code_pending, plan, display_policy_version, now) or changed
        if intent is not None and not intent["on_official_day"]:
            changed = _apply_intent(ledger, code, code_pending, intent, policy) or changed
        if code_pending:
            pending[code] = code_pending
        else:
            pending.pop(code, None)
    return changed


def record_display_batch(rows: Iterable[dict], *, display_policy_version: str,
                         incomparable_dates: dict[str, set[str] | dict[str, str | dict]] | None = None,
                         scope: str = "") -> bool:
    """批量记录最终展示值并配对已到达的官净；一次请求至多原子写盘一次。

    ``display_policy_version`` 是这一批的全局展示策略版本;被候选记账台的候选接管展示的行带
    ``_display_identity``,按它自己那一段的身份记(v1.15.2,逐代码的展示身份)。

    ``rows`` 必须是 ``get_valuation_payload`` 完成 echo 覆盖后的投影。官方行只负责
    结算此前 pending；模型/均值行在展示值变化时更新同一身份的 latest，因此官净最终
    配到的是替换前最后一次真正展示的值。行情序号单独推进而展示值不变时不写盘；
    所属市场收盘后首次采集会把 latest 标为收盘后版本并留作收盘快照，官净只与收盘后
    版本配对。

    ``incomparable_dates`` 按基金给出不可配对的官净日(YYYYMMDD)：值为原因字符串，或
    ``{"reason": 原因, "block": 具体拦截原因}``(诊断行另存 ``block``)；旧调用传日期集合时
    按 ``multi_session_incomparable`` 处理。
    """
    prepared = [row for row in rows if isinstance(row, dict)]
    if not prepared:
        return False
    with _BATCH_LOCK:
        now = now_bjt()
        cached = load_display_evidence()
        if cached.get("corrupt"):
            raise DisplayEvidenceCorruptError("展示证据账本损坏")
        plans = _plan_batch(
            prepared, display_policy_version=display_policy_version, scope=scope,
            now=now, incomparable_dates=incomparable_dates or {},
        )
        changed = False
        if _needs_write(cached, plans, display_policy_version, now):
            with state_file_lock(DISPLAY_EVIDENCE_FILE):
                try:
                    ledger = _load_strict()
                except DisplayEvidenceCorruptError:
                    logger.error("展示证据账本损坏，拒绝覆盖；需人工恢复或隔离原文件")
                    raise
                changed = _apply_plans(ledger, plans, display_policy_version, now)
                if changed:
                    save_json_file(DISPLAY_EVIDENCE_FILE, ledger, mode=0o600)
                    _remember(ledger)
        _remember_seen(plans, display_policy_version)
    return changed


def _reader_versions(code, display_policy_version, identities, *, with_default):
    """查询某只基金时认哪些展示身份。

    ``identities`` 给出被候选接管的基金各自生效的身份(v1.15.2);没给或没有这只基金,就是全局版本。
    误差样本只取生效身份那一段;隔离原因两段都看(候选算不出、回退到现行算法的日子记在全局版本下)。
    """
    identity = identities.get(code) if isinstance(identities, dict) else None
    if not isinstance(identity, str) or not identity or identity == display_policy_version:
        return (display_policy_version,)
    return (identity, display_policy_version) if with_default else (identity,)


def display_histories(*, display_policy_version: str, identities=None) -> dict[str, list[dict]]:
    """一次读盘投影全部基金，供系统级汇总避免逐基金重复 IO。"""
    ledger = load_display_evidence()
    table = ledger.get("history")
    if not isinstance(table, dict):
        return {}
    return {
        code: [row for row in rows if isinstance(row, dict)
               and row.get("display_policy_version") in _reader_versions(
                   code, display_policy_version, identities, with_default=False)]
        for code, rows in table.items()
        if isinstance(code, str) and isinstance(rows, list)
    }


def display_diagnostics(*, display_policy_version: str, identities=None) -> dict[str, dict[str, int]]:
    """按基金汇总当前展示策略的隔离原因，供 API 明确展示不可比/冲突/容量淘汰。"""
    ledger = load_display_evidence()
    table = ledger.get("diagnostics")
    if not isinstance(table, dict):
        return {}
    result = {}
    for code, rows in table.items():
        counts = {}
        versions = _reader_versions(code, display_policy_version, identities, with_default=True)
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or row.get("display_policy_version") not in versions:
                continue
            reason = row.get("reason")
            if isinstance(reason, str) and reason:
                counts[reason] = counts.get(reason, 0) + 1
        if counts:
            result[code] = counts
    return result



def display_diagnostic_rows(*, display_policy_version: str, identities=None) -> dict[str, list[dict]]:
    """按基金投影带日期的展示隔离记录；不把诊断行并入可比误差样本。"""
    table = load_display_evidence().get("diagnostics")
    if not isinstance(table, dict):
        return {}
    return {
        code: [
            {"date": row.get("date"), "reason": row.get("reason"), "block": row.get("block"),
             "estimate": row.get("estimate"), "official": row.get("official")}
            for row in rows if isinstance(row, dict)
            and row.get("display_policy_version") in _reader_versions(
                code, display_policy_version, identities, with_default=True)
        ]
        for code, rows in table.items()
        if isinstance(code, str) and isinstance(rows, list)
    }


def display_incomparable_blocks(*, display_policy_version: str, identities=None) -> dict[str, dict[str, int]]:
    """按基金汇总当前策略「多场不可比」诊断的具体拦截原因(``block``)。

    只统计 ``reason == multi_session_incomparable`` 的行；改版前无 ``block`` 的旧行归入家族名
    ``multi_session_incomparable``。因此每只基金各 block 计数之和恒等于
    ``display_diagnostics`` 中该基金的 ``multi_session_incomparable`` 计数。
    """
    ledger = load_display_evidence()
    table = ledger.get("diagnostics")
    if not isinstance(table, dict):
        return {}
    result = {}
    for code, rows in table.items():
        counts = {}
        versions = _reader_versions(code, display_policy_version, identities, with_default=True)
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or row.get("display_policy_version") not in versions \
                    or row.get("reason") != MULTI_SESSION_INCOMPARABLE:
                continue
            block = _block_label(row.get("block")) or MULTI_SESSION_INCOMPARABLE
            counts[block] = counts.get(block, 0) + 1
        if counts:
            result[code] = counts
    return result
