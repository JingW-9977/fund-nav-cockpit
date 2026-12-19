"""记账台候选的展示接入(v1.15.2,统一估值系统分支三;合同见 docs/VALUATION_BRANCH3.md 第 3.2 节)。

打开了展示开关的基金,页面估值的**展示值**改由候选记账台的候选给出;训练口径(``est_source``、待配对槽的
``rate`` / ``source`` / ``candidates``、三候选误差表)仍是现行算法的。做法照搬「可转债三指数」展示先例
(``convertible_mix``):本模块只回答三件事——

1. 这只基金现在该用哪个候选(``choice_for``:开关 + 冠军状态);
2. 用本轮行情算出它的涨跌幅(``live_rate``),或者说明为什么算不出(调用方沿用现行算法);
3. 随展示值固化的来源证据(``display_model``)以及按它筛出的展示误差(``display_residuals``)。

**同一批纯函数**:预测走 ``core.candidate_lab.capture.predict_fund``,参数取自记账台发布的参数快照。
记账台模块在函数里按需 import——本模块被估值内核的公共模块引用,而记账台合同又引用证据账本。

**与记账口径的差别**(合同 3.2):页面是盘中实时的,记账是收盘截面冻结的;主服务不使用昨收计算因子涨跌,仍用
行情自带的两位小数涨跌幅;展示不核参数快照是否在记录层登记过。冠军的资格只看记录层里的合格样本。

**三个实例两种取法**:境内实例(``cn``)盘中用本轮实时行情现算(``live_rate``)。港股、美股截面(``hk`` / ``us``)
的候选用的是日线口径的场次事实(上一场收盘到这一场收盘,带公司行动核对与汇率中间价),盘中算不了;
它们取记账台收盘后冻结进记录层的那条预测(``frozen_rate``)——展示值与记账的预测是同一个数,
采样之前(盘中)沿用现行算法。统一入口 ``display_value``。

**境内实例收盘采样窗口结束之后也取冻结的预测**:跟踪型候选的锚是场内 ETF 时,用的是参考净值 ÷ 行情行里的
「最新已公布单位净值」。这个净值盘中是前一日的,当晚 ETF 公布当天净值后会换成当天的(各只时点不同),此后再现算
就退化成接近 0。所以现算只做到目标净值日的收盘采样窗口结束(``contract.CAPTURE_WINDOW_END_HHMM``,
``live_closed``)为止;之后展示值与港股、美股一样取记录层里那条预测——它在记录层里不会变,哪一遍、哪个进程、
在哪一份缓存副本上重算,读到的都是同一个数,主服务自己不保存「收盘值」。这一批里没有这只基金这个候选的合格预测
(只记诊断、候选被跳过、采样时基金的锚不是现在这个)就沿用现行算法,不现算、也不降级。记账台当天没采成
(窗口结束以后最近一批还是更早的净值日):沿用现行算法(``REASON_LIVE_CLOSED``)。净值恒定型不靠行情,始终走现算
那条路。

**换班的时刻是固定的,不跟着批次落盘的时刻走**:批次什么时候落盘是记账台那个进程的事。跟着它换班,主服务就得
回答「这一遍算的时候批次还没落盘、存盘的时候已经落了怎么办」——怎么核对都留有先算后落的缝。固定在窗口结束换:
记账台取完行情时还在窗口里才会写这一批(``scripts/candidate_lab.py`` 的 ``cmd_capture``),定时任务的三次又都排在
窗口结束前十分钟以上(``scripts/candidate-lab.cron``),窗口结束时这一天的批次早已落定,换班之后读到的不会再变。
窗口结束之前一律现算。ETF 参考净值异常时只查本地相邻收盘证据，不提前使用冻结预测。
读不全时仅采用主备链头都确认的批次，否则沿用同一候选的有效展示章，没有章时回退现行算法。
正常接管仍沿用原展示身份，回退日按实际展示来源记账。
收盘后、净值基期更换前的现算值也可与官方净值配对。批次万一在窗口结束之后
才落盘(记账台自己的异常),下一遍读到就换上。

**一遍估值是一个整体**:主估值函数每一遍给一个时刻(这一遍开始的那一刻)和一个空的备忘表
(``display_value`` 的 ``now`` 与 ``batches``)。这一遍里各只基金都按这个时刻判断换没换班,最近一批采样、参数快照
各只读一次——估值途中钟走过了窗口结束的时刻、或者记录有了追加,这一遍照旧,下一遍才整遍换过去。

**读不到记录不等于没采**(``batch_state`` 的 ``BATCH_UNKNOWN``):读盘或核对出错、段文件没列全、读过的尾部里
找不到批次而记录比读过的还长,都不能说明这个净值日采没采——只有一直读到了第一条记录都没有批次才算「没有」。
说不准时不现算,也不让现行算法的值盖到槽上:槽里上一遍替这个候选盖下的章原样沿用(``held_display``),没有这样
的章才沿用现行算法。见过更晚的净值日足以排除旧日。要使用此前读到的同日预测,当前链头和备用链头必须一致,
且都指向该批次的摘要。
没有摘要的旧账本照常读正文;正文不可读且无法核实最近批次时,境内、港股和美股都只沿用权威槽。查不到链头文件时要核过
记录层确实是空的才算「还没有记录」——段文件或另存的链头还在,就是链头不见了,同样说不准。
参数快照同理:只记住读准的(当前这一代,或者确实还没有),退回上一代、读不出来、查不到文件状态都只管这一遍。
最近一批已经是更晚的净值日(``BATCH_LATER``,这一天的净值迟迟没出)时与港股、美股一样沿用现行算法:
这里只认最近一批。

**沿用槽里的章只在权威缓存上作数**:槽里的章新不新,取决于这一遍是在哪一份缓存上算的。完整周期读的是盘上的
缓存、提交时核版本,沿用的就是最新的那一章。首页状态机是在基底的副本上重算的,副本可能比盘上的旧(别的账户、
别的周期已经把冻结的预测写进了缓存和展示证据)——读得到记录时不要紧(取的是记录里的数,不看副本),读不到时
沿用的就是旧副本里的章,会被当成新的展示证据发出去。所以主估值函数把「这一遍读不到记录」的基金记下来
(``ledger_unreadable``),首页状态机见到就整拍不出候选,留给完整周期。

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
LIVE_LABS = ("cn",)                 # 用本轮实时行情现算;收盘采样窗口结束之后取记账台冻结的预测
FROZEN_LABS = ("hk", "us")          # 只取记账台收盘后冻结进记录层的预测
DISPLAY_LABS = LIVE_LABS + FROZEN_LABS
# 缺腿时依次试的跟踪型候选(带系数的在前,系数 1 的对照垫底)
_TRACKING_FALLBACK = {"cn": ("lab_track_beta", "lab_track_unit")}
# 境内实例过了目标净值日的收盘采样窗口、记账台又没有采下这一天:不再现算,沿用现行算法
REASON_LIVE_CLOSED = "live_window_closed"
# 读不到记账台的记录、槽里又没有可沿用的章:这一遍沿用现行算法
REASON_LEDGER_UNKNOWN = "ledger_unknown"
# 沿用槽里上一遍替这个候选盖下的章(读不到记录的那一遍);展示的仍是记账台候选
REASON_HELD = "held:ledger_unknown"
# ``batch_state`` 的结论:采过这个净值日 / 确实还没采 / 最近一批已是更晚的净值日 / 说不准(这一次没读成)
BATCH_CAPTURED, BATCH_ABSENT, BATCH_LATER, BATCH_UNKNOWN = "captured", "absent", "later", "unknown"
_BEIJING = timezone(timedelta(hours=8))
# 找最近一批采样时读记录尾部的字节数:先读小的,读过的尾部里没有批次而记录比它长,再逐级加大
_FROZEN_TAIL_STEPS = (4 * 1024 * 1024, 16 * 1024 * 1024, 64 * 1024 * 1024)
_FROZEN: dict = {}                      # 最近一次读完的结果(按链头的时间戳)与最近一次读准的那一批
_FROZEN_FAILED: dict = {}               # 最近一次读失败(只为同一种失败不重复记日志)
# 参数快照读准了的两种说明:读到了当前这一代 / 确实还没有快照。别的(退回上一代、读不出来)都不当成结论记住
_SNAPSHOT_SETTLED = ("current", "missing")
# 港股、美股截面读不到记录、也无法核实最近一批时 ``frozen_rate`` 给的原因的开头
_UNREADABLE_BATCH = "no_frozen_batch:unreadable"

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
    """文件的时间戳;文件不存在返回 None。别的读盘错误照常抛出——查不到状态不等于文件不存在。"""
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return (stat.st_mtime_ns, stat.st_size, stat.st_ino)


def load_snapshot(lab: str, batches=None):
    """只读加载该实例当前的参数快照 → ``(snapshot | None, 说明)``,按 ``current.json`` 的时间戳缓存。

    只记住读准了的结果(``_SNAPSHOT_SETTLED``)。当前这一代读不出而退回上一代(``fallback_previous``)、整个读不出
    (``unreadable``)都不记住:记账台把一时的读盘出错与内容损坏报成同一种说明,记住的话一次读盘失败就会让这个
    进程直到快照换代之前都用着上一代、或者按「没有快照」算。查不到 ``current.json`` 的状态同样是读不出——
    不拿它去对缓存里「还没有快照」那一条。``batches`` 是调用方给的一遍一份的备忘表
    (``display_value``):给了就这一遍只读一次,说不准的结果也只管这一遍,下一遍重读。
    """
    if batches is None:
        return _load_snapshot(lab)
    memo = ("snapshot", lab)
    if memo not in batches:
        batches[memo] = _load_snapshot(lab)
    return batches[memo]


def _load_snapshot(lab: str):
    store = _store(lab)
    key = (lab, str(store.params_dir))
    with _LOCK:
        try:
            stamp = _stamp(store.params_dir / "current.json")
            cached = _SNAPSHOTS.get(key)
            if cached is not None and cached[0] == stamp:
                return cached[1], cached[2]
            snapshot, note = store.load_snapshot()
        except Exception as exc:                     # 记账台文件的任何异常都不该打断页面估值
            logger.error("记账台参数快照读取失败(%s:%s),沿用现行算法", lab, type(exc).__name__)
            return None, f"unreadable:{type(exc).__name__}"
        if note in _SNAPSHOT_SETTLED:
            _SNAPSHOTS[key] = (stamp, snapshot, note)
        else:
            _SNAPSHOTS.pop(key, None)                # 说不准的结果不记住,下一次调用重读(读的是两个小文件)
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
    """主服务行情 → 记账台预测函数认的报价形状。昨收仅用于核验，因子涨幅仍用行情自带的两位小数。"""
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


def _wall_clock(now: datetime) -> tuple[str, str]:
    """北京时间的(日期, 时分);没带时区的时刻按北京时间读。"""
    local = now.replace(tzinfo=_BEIJING) if now.tzinfo is None else now.astimezone(_BEIJING)
    return local.strftime("%Y%m%d"), local.strftime("%H%M")


def live_closed(target_compact: str, now: datetime) -> bool:
    """境内实例对 ``target_compact`` 这个净值日是不是已经过了能现算的时候:目标日当天的收盘采样窗口结束之后
    (含之后的任何一天)。只看北京时间的墙钟,时刻与记账台境内采样同一份。这也是换成冻结预测的时刻
    (``display_value``,见模块说明「换班的时刻是固定的」)。"""
    from core.candidate_lab import contract
    return _wall_clock(now) >= (target_compact, contract.CAPTURE_WINDOW_END_HHMM)


def _live_etf_guard(anchor, prices, target, reference_rate, batches) -> str:
    """仅在 ETF 参考净值偏低时查本地相邻收盘记录。返回回退原因，空串表示通过。"""
    from core.candidate_lab import capture, universe
    quote = prices.get(anchor)
    if not isinstance(quote, dict) or "etf_prev_close" not in quote:
        return ""
    q = {**quote, "sec_type": "ETF", "prev_close": quote["etf_prev_close"]}
    if not capture.etf_gap(q, reference_rate):
        return ""
    try:
        prev = universe.trading_days_before(target, 1)[0]
    except (NotImplementedError, ValueError, OverflowError, RuntimeError):
        return ""
    # 核验昨收可用已确认的前日批次。不能用仅供排除旧目标、未经当前链头确认的 known。
    batch, note, _known = _round_read("cn", batches)
    if batch is None:
        return REASON_LEDGER_UNKNOWN if note.startswith("unreadable") else ""
    if batch["target_date"] == prev:
        closes = batch.get("etf_closes")
    elif batch["target_date"] == target.isoformat():
        # 当日采样后仍用原来的前一日收盘价，不能把本轮收盘当成昨收。
        prior = batch.get("etf_prior")
        closes = prior.get("closes") if isinstance(prior, dict) and prior.get("date") == prev else None
    else:
        return ""
    if isinstance(closes, dict) and capture.etf_basis_risk(q, reference_rate, closes.get(anchor)):
        return capture.ETF_BASIS_GUARD
    return ""


def live_rate(code, choice: Choice, *, anchor, prices, target_compact: str, now: datetime, quote_is_live,
              batches=None):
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
    snapshot, note = load_snapshot(choice.lab, batches)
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
        if spec.family == "tracking" and _source == "iopv":
            guard = _live_etf_guard(anchor, prices, target, _anchor_rate, batches)
            if guard:
                return None, guard, None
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
            if _source == "iopv":
                guard = _live_etf_guard(anchor, prices, target, _anchor_rate, batches)
                if guard:
                    return None, guard, None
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


def _scan_tail(ledger, budget: int, expected: str):
    """读记录尾部 ``budget`` 字节 → ``(结果, 读到的最早一条的序号)``。结果是最近一批采样与 ``"ok"``,或
    ``(None, 说明)``;这一段里没遇到批次记录时结果为 None。一条都没读到时序号为 None。"""
    funds, first_seq = {}, None
    for row in ledger.tail_records(budget):
        kind, body, first_seq = row["kind"], row["body"], row["seq"]
        if kind == "fund_prediction":
            code = body.get("code")
            if isinstance(code, str):
                funds.setdefault(code, body)
        elif kind == "batch":
            if body.get("contract_digest") != expected:
                return (None, "contract_mismatch"), first_seq      # 这一批是按别的候选定义记的:不拿来展示
            target = body.get("target_date")
            if not isinstance(target, str):
                return (None, "bad_batch"), first_seq
            evidence = {}
            if body.get("session") == f"cn:{target}":
                from core.candidate_lab import capture
                evidence = {"etf_closes": capture.etf_closes(body), "etf_prior": body.get("etf_prior")}
            return ({
                **evidence,
                "target_date": target, "seq": row["seq"], "hash": row["hash"], "captured_at": body.get("captured_at"),
                "funds": {code: item for code, item in funds.items() if item.get("date") == target},
            }, "ok"), first_seq
    return None, first_seq


def _read_latest_batch(lab: str, ledger):
    """记录层里最近一批采样 → ``({"target_date", "seq", "captured_at", "funds": {代码: 预测正文}}, "ok")``
    或 ``(None, 说明)``。一次采样是「一条批次记录 + 各基金的预测」连着追加的,从后往前读到批次记录为止。

    先读尾部一小段;这一段里没有批次、最早读到的又不是第一条记录(一批采样加上它后面追加的记录超出了这一段),
    或者一条都没读到(最新一条记录比这一段还长),逐级加大再读。只有一直读到了第一条记录都没有批次,才是
    ``no_batch``(确实没有)——不靠列目录、量文件大小来判断读没读全:目录一时列不出来,量到的就是 0。
    最大的一段也没读到第一条:说明是 ``unreadable:tail_exhausted``,那不是「没有批次」,是说不准(与读失败同样
    对待;它只跟记录的内容有关,所以照常按链头记住,记录有追加才重读)。段文件没列全、链头读的时候不见了,
    记录层自己会报错(``tail_records``),那是读失败,不记住。
    """
    expected = _contract_digest(lab)
    for budget in _FROZEN_TAIL_STEPS:
        found, first_seq = _scan_tail(ledger, budget, expected)
        if found is not None:
            return found
        if first_seq == 1:
            return None, "no_batch"                    # 一直读到了第一条记录:确实没有批次
    return None, "unreadable:tail_exhausted"


def latest_batch(lab: str):
    """只读取该实例最近一批采样(``_read_latest_batch``)→ ``(批次 | None, 说明)``,按链头文件的时间戳缓存。

    只核读到的那一段记录(每条的校验值、相邻衔接、最新一条对链头),不重算整条校验链——那要读完整条记录,
    热路径不做;完整核对在记账台自己的任务里。任何异常都不外泄:说明以 ``unreadable:`` 开头,批次为 None。
    读失败的结果**不记住**,下一次调用重读(同一种失败只记一条日志)——记账台的读取函数把读盘出错与内容损坏
    报成同一种异常,分不出哪种只是一时的;记住的话,一次读盘失败就会让这个进程直到记录再有追加之前都读不到
    这一批。调用方一遍只读一次(``display_value`` 的 ``batches``),重读的开销以遍计。
    """
    batch, note, _known = _load_batch(lab)
    return (None if note.startswith("unreadable") else batch), note


def _confirmed_batch(ledger, known):
    """尾部读不全时,须由当前主链头及其副本共同确认记住的批次仍是最近一批。旧格式走权威槽。"""
    if known is None:
        return None
    try:
        head = ledger.read_head()
        if head and head.get("batch_hash") == known["hash"] and ledger.read_mirror() == head:
            return known
    except (OSError, RuntimeError, ValueError):
        pass
    return None


def _load_batch(lab: str):
    """``latest_batch`` 的本体,多返回一项:这个进程最近一次**读准**时的那一批(读准 = 说明不以 ``unreadable``
    开头;读准了没有可用的批次、或者从没读准过为 None)。这一次说不准(读失败、尾部读满也没读全)时才用得上它。"""
    store = _store(lab)
    ledger = store.ledger()
    key = (lab, str(store.root))
    with _LOCK:
        cached = _FROZEN.get(key)
        known = cached[3] if cached is not None else None
        try:
            stamp = _stamp(ledger.head_path)
            if stamp is not None and cached is not None and cached[0] == stamp:
                batch, note = cached[1:3]
            else:
                if stamp is None:
                    # 即使上遍是空账本,期间也可能新增段文件或备用链头。
                    ledger.assert_empty()
                    batch, note = None, "no_ledger"
                else:
                    batch, note = _read_latest_batch(lab, ledger)
                if note.startswith("unreadable"):
                    logger.error("记账台记录读过的尾部里没有找到最近一批采样(%s:%s),按「说不准」处理,记录有追加再读", lab, note)
                else:
                    known = batch
                _FROZEN[key] = (stamp, batch, note, known)
            _FROZEN_FAILED.pop(key, None)
        except Exception as exc:                     # 记账台文件的任何异常都不该打断页面估值
            kind = type(exc).__name__
            if _FROZEN_FAILED.get(key) != kind:
                _FROZEN_FAILED[key] = kind
                logger.error("记账台记录读取失败(%s:%s),这一遍按「说不准」处理,下一遍重读", lab, kind)
            batch, note = None, f"unreadable:{kind}"
        if note.startswith("unreadable"):
            batch = _confirmed_batch(ledger, known)
        return batch, note, known


def _round_read(lab: str, batches):
    """整轮共用同一份读取结果，供前收核验和冻结预测分别选择日期。无备忘表时每次现读。"""
    if batches is None:
        return _load_batch(lab)
    if lab not in batches:
        batches[lab] = _load_batch(lab)
    return batches[lab]


def _round_batch(lab: str, target: str, batches):
    """冻结预测在读不全时只接受已确认的目标日批次，已知更晚的批次仅作排除依据。"""
    batch, note, known = _round_read(lab, batches)
    if note.startswith("unreadable"):
        if known is not None and known["target_date"] > target:
            return known, note  # 已见过的较晚净值日足以排除旧目标,无需重读。
        if batch is None or batch["target_date"] != target:
            return None, note
    return batch, note


def batch_state(lab: str, target_compact, batches=None):
    """记账台这个实例有没有采下 ``target_compact`` 这个净值日 → ``(结论, 那一批 | None)``。

    - ``BATCH_CAPTURED``:最近一批采的就是这一天;尾部不可读时,仅在链头摘要确认仍为同一批后使用已读的正文。
    - ``BATCH_ABSENT``:读成了,最近一批是更早的净值日(或者还没有任何批次、那一批不是按现行合同记的)——
      这一天确实还没采。
    - ``BATCH_LATER``:最近一批已经是更晚的净值日(这一次说不准、而这个进程此前读准过更晚的一批也算:
      记录只追加,最近一批的净值日只会往后走)。这里只认最近一批,这一天的那一批不再取用。
    - ``BATCH_UNKNOWN``:这一次没读成、或者读过的尾部不够长,说不准。
    """
    if not isinstance(target_compact, str) or len(target_compact) != 8 or not target_compact.isdigit():
        return BATCH_ABSENT, None
    target = f"{target_compact[:4]}-{target_compact[4:6]}-{target_compact[6:]}"
    batch, note = _round_batch(lab, target, batches)
    if batch is None and note.startswith("unreadable"):
        return BATCH_UNKNOWN, None
    if batch is None or batch["target_date"] < target:
        return BATCH_ABSENT, None
    if batch["target_date"] == target:
        return BATCH_CAPTURED, batch
    return BATCH_LATER, None


def captured(lab: str, target_compact, batches=None) -> bool:
    """记账台这个实例最近一批采样采的是不是 ``target_compact`` 这个净值日(见 ``batch_state``)。"""
    return batch_state(lab, target_compact, batches)[0] == BATCH_CAPTURED


def held_display(slot, choice: Choice, policy_version: str, *, anchor):
    """待配对槽里上一轮替**此刻这个选择**盖下的记账台候选章 → ``(涨跌幅, REASON_HELD, display_model)`` 或 None。

    只在读不到记账台记录的那一轮用(``display_value``):那一轮说不准采没采,不现算,也不让现行算法的值把已经
    盖下的冻结预测换掉。只认:身份 / 来源证据 / 标签成组成立、身份里的全局版本是当前版本;来源证据与此刻的选择
    是同一段展示(同实例、同候选、同公式版本、同一段开关——缺腿降级盖下的跟踪型候选的章不算);来源标签正是
    来源证据那个候选的标签(境内实例不展示海外来源,标签不带海外后缀;港股、美股截面的基金,现行算法的来源带
    海外后缀时标签也带,两种都认);展示值是有限的数。
    槽必须来自权威缓存:在旧副本上沿用的是旧章(见模块说明「沿用槽里的章只在权威缓存上作数」)。
    境内外沿用都要求与盖章时的锚相同。旧槽没有锚时等待可核对的记录。
    """
    if not isinstance(slot, dict) or not champion_model.current_takeover(slot, policy_version):
        return None
    if not isinstance(anchor, str) or not anchor or slot.get("display_anchor") != anchor:
        return None
    model = slot["display_model"]
    if not champion_model.same_stream(model, display_model(choice, 0)):
        return None
    labels = [champion_model.source_for_model(model, "")]
    if choice.lab in FROZEN_LABS:
        labels.append(champion_model.source_for_model(model, OVERSEAS_SUFFIX))
    if slot.get("display_source") not in labels:
        return None
    raw = slot.get("display_rate")
    rate = None if isinstance(raw, bool) or not isinstance(raw, (int, float)) else safe_finite(raw)
    if rate is None:
        return None
    return rate, REASON_HELD, dict(model)


def frozen_rate(code, choice: Choice, *, target_compact: str, anchor=None, batches=None, mutual_strategy=None):
    """取记账台收盘后冻结的那条预测 → ``(涨跌幅 | None, 原因, display_model | None)``。港股、美股截面的候选只有
    这一条路;境内实例的候选在收盘采样窗口结束之后取的是同一条预测(``display_value``)。

    只认最近一批采样,且它的目标净值日正是现行算法本轮的目标日、这只基金那条预测是合格的(不是只记诊断的);
    其余情形(盘中还没采样、多场净值日没有预测、候选当天被跳过)都沿用现行算法。这一次读不到记录
    时,已知更晚的批次仍排除旧日;使用同日批次前要核链头确认它仍为最近一批。
    各市场都要核对(``_frozen_prediction``):对着锚算的候选,采样时基金的锚必须就是 ``anchor``(现在的锚);
    不需要训练参数的候选,来源证据的参数代次记 0,与现算一致。
    """
    if choice.lab not in DISPLAY_LABS:
        return None, "lab_not_frozen", None
    spec = registry.lab_candidate(choice.lab, choice.candidate)
    if spec is None or spec.formula_version != choice.formula_version:
        return None, "candidate_not_registered", None
    if not isinstance(target_compact, str) or len(target_compact) != 8 or not target_compact.isdigit():
        return None, "bad_target_date", None
    target_iso = f"{target_compact[:4]}-{target_compact[4:6]}-{target_compact[6:]}"
    batch, note = _round_batch(choice.lab, target_iso, batches)
    if batch is None:
        return None, f"no_frozen_batch:{note}", None
    if batch["target_date"] != target_iso:
        return None, "frozen_batch_other_day", None
    return _frozen_prediction(code, choice, batch, anchor, mutual_strategy=mutual_strategy)


def _frozen_prediction(code, choice: Choice, batch: dict, anchor, *, mutual_strategy=None):
    """一批采样里这只基金这个候选的预测 → ``(涨跌幅 | None, 原因, display_model | None)``。"""
    row = batch["funds"].get(code)
    if not isinstance(row, dict):
        return None, "no_frozen_prediction", None
    if row.get("status") != "eligible":
        return None, "frozen_prediction_diagnostic", None
    if mutual_strategy is not None:
        facts = row.get("facts")
        expected = {"anchor": anchor, "hedged": mutual_strategy.get("fx_hedged"),
                    "started": mutual_strategy.get("started", "")}
        if not isinstance(facts, dict) or facts.get("mutual_registration") != expected:
            return None, "frozen_registration_mismatch", None
        if choice.lab in FROZEN_LABS and facts.get("fx_hedged") is not expected["hedged"]:
            return None, "frozen_hedge_mismatch", None
    needs_params = True
    if choice.lab in LIVE_LABS:
        from core.candidate_lab import contract
        spec = contract.CANDIDATE_BY_NAME.get(choice.candidate)
        if spec is None:
            return None, "candidate_not_registered", None
        # 跟踪型和组合型的预测是对着采样时基金的那个锚算的:基金换了锚,这条预测说的就不是现在这只基金的估法了
        # (现算时同样不用对着旧锚学出来的参数,见 capture._predict 的 params_anchor_mismatch)。
        if spec.applies == "anchored" and (not isinstance(anchor, str) or row.get("anchor") != anchor):
            return None, "frozen_anchor_mismatch", None
        if spec.family == "tracking":
            from core.candidate_lab import capture
            if capture.etf_guarded(row):
                return None, capture.ETF_BASIS_GUARD, None
        needs_params = spec.needs_params
    elif not isinstance(anchor, str) or not anchor or row.get("anchor") != anchor:
        return None, "frozen_anchor_mismatch", None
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
    return rate, "", display_model(choice, generation if needs_params else 0)


def display_value(code, choice: Choice, *, anchor, prices, target_compact: str, now: datetime, quote_is_live,
                  overseas_source: bool, slot=None, policy_version: str = "", batches=None, mutual_strategy=None):
    """所选候选本轮的展示值 → ``(涨跌幅 | None, 原因, display_model | None)``,主估值函数只调这一个入口。

    涨跌幅不是 None 而原因以 ``degraded:`` 开头 = 缺腿降级到了跟踪型候选(``display_model`` 是实际展示的那个);
    原因是 ``REASON_HELD`` = 这一遍读不到记账台的记录,沿用槽里上一遍替这个候选盖下的章。
    ``now`` 是这一遍估值开始的时刻、``batches`` 是这一遍的备忘表(见模块说明「一遍估值是一个整体」;不给
    ``batches`` 就每次现读);``slot`` 是目标净值日现有的待配对槽、``policy_version`` 是全局展示策略版本
    (只在读不到记录时用)。

    境内实例:净值恒定型、以及目标日的收盘采样窗口结束之前 → 现算，ETF 异常时另核前收。窗口结束之后看记账台有没有采下
    这一天(``batch_state``):采过 → 取冻结的预测(没有合格预测就返回 None,不现算);确实没采 → None 与
    ``REASON_LIVE_CLOSED``;最近一批已是更晚的净值日 → None 与 ``frozen_batch_other_day``;
    说不准 → 沿用槽里的章,没有就返回 None 与 ``REASON_LEDGER_UNKNOWN``。
    港股、美股截面:取冻结的预测(``frozen_rate``);读不到记录、也无法核实最近一批时同样沿用槽里的章,
    没有就原样返回 ``frozen_rate`` 的原因。读不到记录的这几种结果见 ``ledger_unreadable``。
    """
    from core.mutual_identity import is_mutual
    if is_mutual(code):
        from core.hk_mutual import strategy_ready
        from core.valuation import mutual_sessions
        if (not strategy_ready(mutual_strategy) or mutual_strategy.get("anchor") != anchor
                or mutual_strategy.get("mutual_family") != choice.family):
            return None, "mutual_policy_mismatch", None
        market = anchor[:2] if anchor.startswith(("us", "hk")) else "cn"
        gate_market = "mean" if anchor == mutual_sessions.MEAN else market
        if market != choice.lab or mutual_sessions.learning_gate(target_compact, gate_market):
            return None, "mutual_session_mismatch", None
    if choice.lab in LIVE_LABS:
        if overseas_source:
            return None, "overseas_source_not_supported", None
        dated = isinstance(target_compact, str) and len(target_compact) == 8 and target_compact.isdigit()
        if choice.family != "constant" and dated and live_closed(target_compact, now):
            state, batch = batch_state(choice.lab, target_compact, batches)
            if state == BATCH_CAPTURED:
                return _frozen_prediction(code, choice, batch, anchor, mutual_strategy=mutual_strategy)
            if state == BATCH_LATER:
                return None, "frozen_batch_other_day", None
            if state == BATCH_UNKNOWN:
                held = held_display(slot, choice, policy_version, anchor=anchor)
                return held if held is not None else (None, REASON_LEDGER_UNKNOWN, None)
            # 确实没采:落到现算那条路上,它核过候选与日期之后给出 REASON_LIVE_CLOSED
        shown = live_rate(code, choice, anchor=anchor, prices=prices, target_compact=target_compact,
                          now=now, quote_is_live=quote_is_live, batches=batches)
        if shown[1] == REASON_LEDGER_UNKNOWN:
            return held_display(slot, choice, policy_version, anchor=anchor) or shown
        return shown
    if choice.lab in FROZEN_LABS:
        shown = frozen_rate(code, choice, target_compact=target_compact, anchor=anchor, batches=batches,
                            **({"mutual_strategy": mutual_strategy} if mutual_strategy is not None else {}))
        if shown[0] is None and shown[1].startswith(_UNREADABLE_BATCH):
            held = held_display(slot, choice, policy_version, anchor=anchor)
            if held is not None:
                return held
        return shown
    return None, "lab_not_supported", None


def ledger_unreadable(reason) -> bool:
    """``display_value`` 给的原因是不是「这一遍读不到记账台的记录」:沿用了槽里的章,或者没有章可沿用而沿用了
    现行算法。这一遍的结果只在权威缓存上作数(见模块说明);已从当前链头确认批次的结果不在此列。"""
    return isinstance(reason, str) and (
        reason in (REASON_HELD, REASON_LEDGER_UNKNOWN) or reason.startswith(_UNREADABLE_BATCH))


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
