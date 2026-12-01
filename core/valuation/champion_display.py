"""记账台候选的展示接入(v1.15.2,统一估值系统分支三;合同见 docs/VALUATION_BRANCH3.md 第 3.2 节)。

打开了展示开关的基金,页面估值的**展示值**改由候选记账台的候选给出;训练口径(``est_source``、待配对槽的
``rate`` / ``source`` / ``candidates``、三候选误差表)仍是现行算法的。做法照搬「可转债三指数」展示先例
(``convertible_mix``):本模块只回答三件事——

1. 这只基金现在该用哪个候选(``choice_for``:开关 + 冠军状态);
2. 用本轮行情算出它的涨跌幅(``live_rate``),或者说明为什么算不出(调用方沿用现行算法);
3. 随展示值固化的来源证据(``display_model``)以及按它筛出的展示误差(``display_residuals``)。

**同一批纯函数**:预测走 ``core.candidate_lab.capture.predict_fund``,参数取自记账台发布的参数快照。
记账台模块在函数里按需 import——本模块被估值内核的公共模块引用,而记账台合同又引用证据账本。

**与记账口径的差别**(合同 3.2):页面是盘中实时的,记账是收盘截面冻结的;主服务行情没有昨收,因子涨跌用
行情自带的两位小数涨跌幅;展示不核参数快照是否在记录层登记过。冠军的资格只看记录层里的合格样本。

**三个实例两种取法**:境内实例(``cn``)盘中用本轮实时行情现算(``live_rate``)。港股、美股截面(``hk`` / ``us``)
的候选用的是日线口径的场次事实(上一场收盘到这一场收盘,带公司行动核对与汇率中间价),盘中算不了;
它们取记账台收盘后冻结进记录层的那条预测(``frozen_rate``)——展示值与记账的预测是同一个数,
采样之前(盘中)沿用现行算法。统一入口 ``display_value``。

**境内实例收盘采样之后也取冻结的预测**:跟踪型候选的锚是场内 ETF 时,用的是参考净值 ÷ 行情行里的「最新已公布
单位净值」。这个净值盘中是前一日的,当晚 ETF 公布当天净值后会换成当天的(各只时点不同),此后再现算就退化成
接近 0。所以现算只做到记账台采下这个净值日的收盘截面为止:最近一批采样的目标净值日就是本轮的目标日(``captured``)
之后,展示值与港股、美股一样取记录层里那条预测——它在记录层里不会变,哪一轮、哪个进程、在哪一份缓存副本上
重算,读到的都是同一个数,主服务自己不保存「收盘值」。这一批里没有这只基金这个候选的合格预测(只记诊断、
候选被跳过)就沿用现行算法,不现算、也不降级。记账台当天没采成:现算到收盘采样窗口结束
(``contract.CAPTURE_WINDOW_END_HHMM``,过了这个时刻当天不会再采),之后沿用现行算法(``REASON_LIVE_CLOSED``)。
净值恒定型不靠行情,始终走现算那条路。

**缺腿降级**(方案第 5 节、8.1):所选候选有权重的因子缺行情时不临时改权重,直接降到同一实例的跟踪型候选;
跟踪型也给不出才沿用现行算法。降级那一轮的来源证据、展示身份、标签都是实际展示的跟踪型候选的。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from threading import RLock

from core.config import DATA_DIR
from core.safe_num import safe_finite
from core.valuation import champion_model, display_switch, registry
from core.valuation.champion_model import (  # noqa: F401  (主估值函数与测试按本模块的名字用)
    BAND_SOURCE, BASE_SLOT_KEYS, DISPLAY_BASES, LABEL_BY_FAMILY, OVERSEAS_SUFFIX,
    display_identity, display_model_ok, display_residual_mae, display_residuals, is_champion_identity,
    is_champion_source, same_stream, source_for_model,
)

logger = logging.getLogger(__name__)

# 来源标签、display_model 的校验与展示误差的筛选在 champion_model(不触运行时配置的那一半)。
LIVE_LABS = ("cn",)                 # 盘中用本轮实时行情现算;记账台采下收盘截面之后取冻结的预测
FROZEN_LABS = ("hk", "us")          # 只取记账台收盘后冻结进记录层的预测
DISPLAY_LABS = LIVE_LABS + FROZEN_LABS
# 缺腿时依次试的跟踪型候选(带系数的在前,系数 1 的对照垫底)
_TRACKING_FALLBACK = {"cn": ("lab_track_beta", "lab_track_unit")}
# 境内实例过了目标净值日的收盘采样窗口、记账台又没有采下这一天:不再现算,沿用现行算法
REASON_LIVE_CLOSED = "live_window_closed"
_BEIJING = timezone(timedelta(hours=8))
_FROZEN_TAIL_BYTES = 4 * 1024 * 1024    # 找最近一批采样时最多读记录文件尾部这么多字节
_FROZEN: dict = {}
_FROZEN_FAILED: dict = {}               # 最近一次读盘失败(只为同一种失败不重复记日志)

_LOCK = RLock()
_SNAPSHOTS: dict = {}


@dataclass(frozen=True)
class Choice:
    """一只基金此刻的展示候选。"""
    lab: str
    candidate: str
    family: str
    formula_version: str
    segment: int
    mode: str


def champion_for(code):
    """冠军管理给这只基金定的冠军 → ``(实例, 候选名)`` 或 None。冠军状态由第四批的每周任务发布。"""
    from core.valuation import champion_state
    return champion_state.display_champion(code)


def choice_for(code, *, switch_path: Path | None = None) -> Choice | None:
    """开关打开且能定出一个已登记的候选 → ``Choice``;否则 None(沿用现行算法)。"""
    return choice_from_entry(code, display_switch.active_for(code, switch_path))


def choice_from_entry(code, entry) -> Choice | None:
    """同 ``choice_for``,开关条目由调用方给(主估值函数每轮只读一次开关文件)。"""
    if entry is None or not entry.active:
        return None
    if entry.mode == display_switch.MODE_PIN:
        lab, name = entry.lab, entry.candidate
    else:
        picked = champion_for(code)
        if picked is None:
            return None
        lab, name = picked
    spec = registry.lab_candidate(lab, name) if lab in registry.LAB_NAMES else None
    if spec is None or spec.family not in LABEL_BY_FAMILY:
        return None
    return Choice(lab, name, spec.family, spec.formula_version, entry.segment, entry.mode)


def effective_identity(code, policy_version: str, *, entry=None, switch_path: Path | None = None) -> str:
    """这只基金此刻生效的展示身份:开关打开且定得出候选 → 那一段的候选身份;否则全局展示策略版本。

    查询(质量、误差历史)按它取这只基金「现在这套展示」的样本。开关开着但某一轮候选算不出、
    回退到现行算法的那些日子,记在全局版本那一段里,不混进候选身份的统计。
    """
    choice = choice_from_entry(code, entry) if entry is not None else choice_for(code, switch_path=switch_path)
    if choice is None or choice.lab not in DISPLAY_LABS:
        return policy_version
    return champion_model.display_identity(policy_version, display_model(choice, 0))


def effective_identities(policy_version: str, *, switch_path: Path | None = None) -> dict[str, str]:
    """打开着开关且定得出候选的基金 → 各自的候选身份;其余基金不在返回里(它们用全局版本)。"""
    out = {}
    for code, entry in display_switch.active_entries(switch_path).items():
        identity = effective_identity(code, policy_version, entry=entry)
        if identity != policy_version:
            out[code] = identity
    return out


def display_source(choice: Choice, est_source: str) -> str:
    return champion_model.source_label(choice.family, est_source)


def _store(lab: str):
    from core.candidate_lab.store import LabStore
    if lab == "cn":
        return LabStore(DATA_DIR)
    from core.candidate_lab import overseas
    return LabStore(DATA_DIR, overseas.LABS[lab].store_name)


def _stamp(path: Path):
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size, stat.st_ino)


def load_snapshot(lab: str):
    """只读加载该实例当前的参数快照 → ``(snapshot | None, 说明)``,按 ``current.json`` 的时间戳缓存。"""
    store = _store(lab)
    key = (lab, str(store.params_dir))
    stamp = _stamp(store.params_dir / "current.json")
    with _LOCK:
        cached = _SNAPSHOTS.get(key)
        if cached is not None and cached[0] == stamp:
            return cached[1], cached[2]
        try:
            snapshot, note = store.load_snapshot()
        except Exception as exc:                     # 记账台文件的任何异常都不该打断页面估值
            logger.error("记账台参数快照读取失败(%s:%s),沿用现行算法", lab, type(exc).__name__)
            snapshot, note = None, f"unreadable:{type(exc).__name__}"
        _SNAPSHOTS[key] = (stamp, snapshot, note)
        return snapshot, note


def reset_cache() -> None:
    with _LOCK:
        _SNAPSHOTS.clear()
        _FROZEN.clear()
        _FROZEN_FAILED.clear()


def _fund_params(snapshot, code, name):
    funds = snapshot.get("funds") if isinstance(snapshot, dict) else None
    fund = funds.get(code) if isinstance(funds, dict) else None
    return fund if isinstance(fund, dict) else None, (fund or {}).get(name) if isinstance(fund, dict) else None


def needed_codes(code, anchor, *, switch_path: Path | None = None, choice: Choice | None = None) -> set[str]:
    """打开开关的基金本轮要订的行情:锚 + 所选候选参数里权重够大的因子。算不出就返回空集。"""
    if choice is None:
        choice = choice_for(code, switch_path=switch_path)
    if choice is None or choice.lab not in LIVE_LABS:
        return set()
    snapshot, _note = load_snapshot(choice.lab)
    fund, _params = _fund_params(snapshot, code, choice.candidate)
    return _legs(anchor, fund, choice)


def _legs(anchor, fund, choice: Choice) -> set[str]:
    """这个候选本轮用得到的行情:锚 + 参数里权重达到「缺腿」门槛的因子(更小的权重预测时本来就不用)。"""
    from core.candidate_lab import contract
    out = {anchor} if isinstance(anchor, str) and anchor else set()
    params = fund.get(choice.candidate) if isinstance(fund, dict) else None
    weights = params.get("weights") if isinstance(params, dict) else None
    if isinstance(weights, dict):
        floor = contract.FI_LEG_WEIGHT if choice.family == "fixed_income" else contract.COMBO_LEG_WEIGHT
        for leg, weight in weights.items():
            value = safe_finite(weight)
            if isinstance(leg, str) and value is not None and value >= floor and value > 0:
                out.add(leg)
    return out


def _live_problem(quote, target_compact: str, quote_is_live) -> str:
    """这条主服务行情能不能当作目标日的实时输入;能用返回空串。"""
    if not isinstance(quote, dict):
        return "no_quote"
    price = safe_finite(quote.get("price"))
    if price is None or price <= 0:
        return "no_price"
    if quote.get("date") != target_compact:
        return "stale_date"
    if not quote_is_live(quote):
        return "dead_quote"
    if safe_finite(quote.get("change_pct")) is None:
        return "no_rate"
    return ""


def _lab_quote(quote: dict) -> dict:
    """主服务行情 → 记账台预测函数认的报价形状。没有昨收,涨跌幅退回行情自带的两位小数。"""
    shaped = {
        "price": quote.get("price"), "change_pct": quote.get("change_pct"), "date": quote.get("date"),
        "time": quote.get("time"), "volume": quote.get("volume"), "prev_close": None, "sec_type": "",
    }
    if "iopv" in quote or "ref_nav" in quote:        # 主服务只给 A 股 ETF / LOF 行带这两个键
        shaped["sec_type"] = "ETF"
        for key in ("iopv", "ref_nav"):
            if key in quote:
                shaped[key] = quote[key]
    return shaped


def live_closed(target_compact: str, now: datetime) -> bool:
    """境内实例对 ``target_compact`` 这个净值日是不是已经过了能现算的时候:目标日当天的收盘采样窗口结束之后
    (含之后的任何一天)。只看北京时间的墙钟,时刻与记账台境内采样同一份;没带时区的时刻按北京时间读。"""
    from core.candidate_lab import contract
    local = now.replace(tzinfo=_BEIJING) if now.tzinfo is None else now.astimezone(_BEIJING)
    return (local.strftime("%Y%m%d"), local.strftime("%H%M")) >= (target_compact, contract.CAPTURE_WINDOW_END_HHMM)


def live_rate(code, choice: Choice, *, anchor, prices, target_compact: str, now: datetime, quote_is_live):
    """用本轮行情算所选候选的涨跌幅 → ``(涨跌幅 | None, 原因, display_model | None)``。

    任何一环不满足都返回 None 与原因,调用方沿用现行算法;不临时改权重。唯一的例外是组合型缺腿(``missing_leg*``):
    降到同一实例的跟踪型候选(``_TRACKING_FALLBACK``),原因以 ``degraded:`` 开头,来源证据是实际展示的那个候选。
    过了目标净值日的收盘采样窗口不再现算(``REASON_LIVE_CLOSED``,见模块说明;净值恒定型不靠行情,不受此限)。
    """
    if choice.lab not in LIVE_LABS:
        return None, "lab_not_live", None
    from core.candidate_lab import capture, contract
    spec = contract.CANDIDATE_BY_NAME.get(choice.candidate)
    if spec is None or spec.formula_version != choice.formula_version:
        return None, "candidate_not_registered", None
    if not isinstance(target_compact, str) or len(target_compact) != 8 or not target_compact.isdigit():
        return None, "bad_target_date", None
    try:
        target = date(int(target_compact[:4]), int(target_compact[4:6]), int(target_compact[6:8]))
    except ValueError:
        return None, "bad_target_date", None
    if spec.family == "constant":
        # 净值恒定型(摊余成本法货币基金):单位净值不动,不需要行情也不需要参数。
        from core.candidate_lab import models
        return models.predict_constant(), "", display_model(choice, 0)
    if live_closed(target_compact, now):
        return None, REASON_LIVE_CLOSED, None
    snapshot, note = load_snapshot(choice.lab)
    if snapshot is None:
        return None, f"no_snapshot:{note}", None
    try:
        status = capture.snapshot_status(
            snapshot, note, target, now, {snapshot["generation"]: snapshot["digest"]},
        )
    except Exception as exc:                         # 快照字段不合预期:当作不可用,不打断估值
        return None, f"snapshot_unreadable:{type(exc).__name__}", None
    if spec.needs_params and not status["usable"]:
        return None, status["reason"], None
    fund, _params = _fund_params(snapshot, code, choice.candidate)
    if spec.needs_params and fund is None:
        return None, "no_params", None
    if not isinstance(prices, dict):
        return None, "no_quotes", None
    wanted = _legs(anchor, fund, choice)
    problems = {leg: _live_problem(prices.get(leg), target_compact, quote_is_live) for leg in wanted}
    quotes = {leg: _lab_quote(prices[leg]) for leg in wanted if not problems[leg]}
    rates = {leg: capture.quote_rate(quote) for leg, quote in quotes.items()}
    _source, _anchor_rate, preds, skipped = capture.predict_fund(
        anchor=anchor if isinstance(anchor, str) else "", candidates=[choice.candidate], quotes=quotes,
        problems=problems, rates=rates, snap=status, fund_params=fund,
    )
    rate = safe_finite(preds.get(choice.candidate))
    if rate is not None:
        generation = snapshot["generation"] if spec.needs_params else 0
        return rate, "", display_model(choice, generation)
    reason = skipped.get(choice.candidate) or "no_prediction"
    if not reason.startswith("missing_leg") or spec.family != "combination":
        return None, reason, None
    # 缺腿降级:不临时改权重,降到同一实例的跟踪型候选(它只要锚的行情);跟踪型也给不出才沿用现行算法。
    # 只对组合型做:它的权重是以这只基金的锚为起点学的,锚就是它的跟踪目标。固收型的基金没有对口的锚
    # (缓存里那个锚只是兜底值),缺腿时直接沿用现行算法。
    for name in _TRACKING_FALLBACK.get(choice.lab, ()):
        fallback = contract.CANDIDATE_BY_NAME.get(name)
        if fallback is None or (fallback.needs_params and not status["usable"]):
            continue
        _source, _anchor_rate, more, _skipped = capture.predict_fund(
            anchor=anchor if isinstance(anchor, str) else "", candidates=[name], quotes=quotes,
            problems=problems, rates=rates, snap=status, fund_params=fund,
        )
        value = safe_finite(more.get(name))
        if value is not None:
            degraded = Choice(choice.lab, name, fallback.family, fallback.formula_version,
                              choice.segment, choice.mode)
            generation = snapshot["generation"] if fallback.needs_params else 0
            return value, f"degraded:{name}:{reason}", display_model(degraded, generation)
    return None, reason, None


def _contract_digest(lab: str) -> str:
    """这个实例现在的记账合同摘要(境内实例与港股、美股截面各有各的合同)。"""
    if lab in LIVE_LABS:
        from core.candidate_lab import contract
        return contract.contract_digest()
    from core.candidate_lab import overseas
    return overseas.contract_digest(overseas.LABS[lab])


def _read_latest_batch(lab: str, ledger):
    """记录层里最近一批采样 → ``({"target_date", "seq", "captured_at", "funds": {代码: 预测正文}}, "ok")``
    或 ``(None, 说明)``。一次采样是「一条批次记录 + 各基金的预测」连着追加的,从后往前读到批次记录为止。"""
    expected = _contract_digest(lab)
    funds = {}
    for row in ledger.tail_records(_FROZEN_TAIL_BYTES):
        kind, body = row["kind"], row["body"]
        if kind == "fund_prediction":
            code = body.get("code")
            if isinstance(code, str):
                funds.setdefault(code, body)
        elif kind == "batch":
            if body.get("contract_digest") != expected:
                return None, "contract_mismatch"       # 这一批是按别的候选定义记的:不拿来展示
            target = body.get("target_date")
            if not isinstance(target, str):
                return None, "bad_batch"
            return {
                "target_date": target, "seq": row["seq"], "captured_at": body.get("captured_at"),
                "funds": {code: item for code, item in funds.items() if item.get("date") == target},
            }, "ok"
    return None, "no_batch"


def latest_batch(lab: str):
    """只读取该实例最近一批采样(``_read_latest_batch``),按链头文件的时间戳缓存。

    只核读到的那一段记录(每条的校验值、相邻衔接、最新一条对链头),不重算整条校验链——那要读完整条记录,
    热路径不做;完整核对在记账台自己的任务里。任何异常都当作「没有」,沿用现行算法。
    读盘出错(``OSError``)可能只是一时的:这一次当作没有,不按链头的时间戳记住,下一次调用重读——
    否则一次读盘失败会让这个进程直到记录再有追加之前都读不到这一批。
    """
    store = _store(lab)
    ledger = store.ledger()
    key = (lab, str(store.root))
    stamp = _stamp(ledger.head_path)
    with _LOCK:
        cached = _FROZEN.get(key)
        if cached is not None and cached[0] == stamp:
            return cached[1], cached[2]
        try:
            batch, note = _read_latest_batch(lab, ledger) if stamp is not None else (None, "no_ledger")
        except OSError as exc:                       # 读盘出错:不记住,下一次调用重读;同一种失败只记一条日志
            if _FROZEN_FAILED.get(key) != (stamp, type(exc).__name__):
                _FROZEN_FAILED[key] = (stamp, type(exc).__name__)
                logger.error("记账台记录读盘出错(%s:%s),本次沿用现行算法,下次调用重读", lab, type(exc).__name__)
            return None, f"unreadable:{type(exc).__name__}"
        except Exception as exc:                     # 记账台文件的任何异常都不该打断页面估值
            logger.error("记账台记录读取失败(%s:%s),沿用现行算法", lab, type(exc).__name__)
            batch, note = None, f"unreadable:{type(exc).__name__}"
        _FROZEN[key] = (stamp, batch, note)
        return batch, note


def captured(lab: str, target_compact) -> bool:
    """记账台这个实例最近一批采样采的是不是 ``target_compact`` 这个净值日(读不到记录、记录不是按现行合同记的 = 不是)。"""
    if not isinstance(target_compact, str) or len(target_compact) != 8 or not target_compact.isdigit():
        return False
    batch, _note = latest_batch(lab)
    return batch is not None and batch["target_date"] == f"{target_compact[:4]}-{target_compact[4:6]}-{target_compact[6:]}"


def frozen_rate(code, choice: Choice, *, target_compact: str):
    """取记账台收盘后冻结的那条预测 → ``(涨跌幅 | None, 原因, display_model | None)``。港股、美股截面的候选只有
    这一条路;境内实例的候选在记账台采下收盘截面之后走它(``display_value``)。

    只认最近一批采样,且它的目标净值日正是现行算法本轮的目标日、这只基金那条预测是合格的(不是只记诊断的);
    其余情形(盘中还没采样、多场净值日没有预测、候选当天被跳过)都沿用现行算法。
    """
    if choice.lab not in DISPLAY_LABS:
        return None, "lab_not_frozen", None
    spec = registry.lab_candidate(choice.lab, choice.candidate)
    if spec is None or spec.formula_version != choice.formula_version:
        return None, "candidate_not_registered", None
    if not isinstance(target_compact, str) or len(target_compact) != 8 or not target_compact.isdigit():
        return None, "bad_target_date", None
    target_iso = f"{target_compact[:4]}-{target_compact[4:6]}-{target_compact[6:]}"
    batch, note = latest_batch(choice.lab)
    if batch is None:
        return None, f"no_frozen_batch:{note}", None
    if batch["target_date"] != target_iso:
        return None, "frozen_batch_other_day", None
    row = batch["funds"].get(code)
    if not isinstance(row, dict):
        return None, "no_frozen_prediction", None
    if row.get("status") != "eligible":
        return None, "frozen_prediction_diagnostic", None
    preds = row.get("preds") if isinstance(row.get("preds"), dict) else {}
    value = preds.get(choice.candidate)
    rate = None if isinstance(value, bool) else safe_finite(value)
    if rate is None:
        skipped = row.get("skipped") if isinstance(row.get("skipped"), dict) else {}
        why = skipped.get(choice.candidate)
        return None, why if isinstance(why, str) and why else "no_prediction", None
    generation = row.get("generation")
    if isinstance(generation, bool) or not isinstance(generation, int) or generation < 0:
        return None, "bad_frozen_prediction", None
    return rate, "", display_model(choice, generation)


def display_value(code, choice: Choice, *, anchor, prices, target_compact: str, now: datetime, quote_is_live,
                  overseas_source: bool):
    """所选候选本轮的展示值 → ``(涨跌幅 | None, 原因, display_model | None)``,主估值函数只调这一个入口。

    涨跌幅不是 None 而原因以 ``degraded:`` 开头 = 缺腿降级到了跟踪型候选(``display_model`` 是实际展示的那个)。
    境内实例:记账台已经采下目标净值日的收盘截面 → 取冻结的预测(没有合格预测就返回 None,不现算);
    还没采 → 现算,过了收盘采样窗口返回 None 与 ``REASON_LIVE_CLOSED``。净值恒定型始终现算。
    """
    if choice.lab in LIVE_LABS:
        if overseas_source:
            return None, "overseas_source_not_supported", None
        if choice.family != "constant" and captured(choice.lab, target_compact):
            return frozen_rate(code, choice, target_compact=target_compact)
        return live_rate(code, choice, anchor=anchor, prices=prices, target_compact=target_compact,
                         now=now, quote_is_live=quote_is_live)
    if choice.lab in FROZEN_LABS:
        return frozen_rate(code, choice, target_compact=target_compact)
    return None, "lab_not_supported", None


def kept_base_display(slot, policy_version: str):
    """待配对槽现有的展示章里,「现行算法本来要展示的值」→ ``(涨跌幅, 标签)`` 或 None。

    章是记账台候选的(身份、来源证据、标签对得上)→ 它当时一起留下的那一份;章是现行算法的(全局版本、
    标签不是候选的)→ 那一章本身;其余(半组、对不上、没有章)→ None。
    """
    if not isinstance(slot, dict):
        return None
    version, source = slot.get("display_policy_version"), slot.get("display_source")
    if champion_model.is_champion_identity(version) or champion_model.is_champion_source(source):
        if not champion_model.slot_identity_ok(slot, policy_version):
            return None
        rate_key, source_key = BASE_SLOT_KEYS
    elif version == policy_version:
        rate_key, source_key = "display_rate", "display_source"
    else:
        return None
    raw, label = slot.get(rate_key), slot.get(source_key)
    rate = None if isinstance(raw, bool) else safe_finite(raw)
    if rate is None or not isinstance(label, str) or not label or champion_model.is_champion_source(label):
        return None
    return rate, label


def display_model(choice: Choice, generation: int) -> dict:
    """展示槽 / 误差表随展示值固化的最小来源证据。"""
    return champion_model.build(lab=choice.lab, candidate=choice.candidate,
                                formula_version=choice.formula_version, generation=generation,
                                segment=choice.segment)
