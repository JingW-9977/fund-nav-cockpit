"""冠军管理的判定逻辑(v1.15.2,统一估值系统分支三;合同见 docs/VALUATION_BRANCH3.md 第 5 节)。

每周一批,按分支一冻结的最小评价协议(``core/candidate_lab/eval_protocol_v1.json``)判定每只基金换不换冠军。
本模块全部是纯函数:输入「各记账台实例的记录 + 上一批之后的冠军状态 + 评价日」,输出这一批的全部检验、
决定和新的状态。读写文件、开关、定时执行在 ``scripts/valuation_champion.py``。

协议里会改变结果的算法(窗口统计、四道晋升闸、单侧配对 t 检验、Benjamini–Hochberg、同一只基金多个过关时选谁)
一律调用参考实现 ``core/candidate_lab/scoring.py``,这里不另写一份。本模块只做协议交给执行方的那些事:
组批、重试计数、冷却、切换与回退。

**名词**

- 冠军:一只基金现在该用的算法。空串表示现行算法(主服务里的那一套),否则是记账台候选的名字。
- 挑战者:这一批里拿来和冠军比的算法。冠军是现行算法时,挑战者是各个记账台候选;冠军是记账台候选时,
  挑战者是「上一任冠军」(这就是回退检验,只用切换之后的共同样本)和其它候选。
- 比较口径:挑战者的误差对冠军的误差。现行算法的误差是配对记录里对照的 ``diff_display``
  (被接管的日子是它本来要展示的值);记账台候选的误差是它冻结预测的原始误差。

本模块 import 记账台的参考实现(其中 t 检验用 scipy),只在进程外的每周任务里用,主服务不 import。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from core.candidate_lab import contract, pairing, scoring
from core.mutual_identity import is_mutual
from core.valuation import profile, registry

BASELINE = ""                      # 现行算法在冠军状态里的名字
ACTION_PROMOTE = "promote"
ACTION_ROLLBACK = "rollback"
_TRACKING_EXTENSION_FROM = date(2026, 12, 23)
_FUND_KEYS = ("lab", "champion", "previous", "since", "cooldown_until", "retired", "tries")


@dataclass(frozen=True)
class Sample:
    """一只基金一个净值日的合格配对样本。"""
    day: str                       # 净值日 YYYY-MM-DD
    errors: dict                   # 候选名 → 原始误差(被排除的候选不在里面)
    baseline: float                # 现行算法当天的展示误差
    official: float | None = None  # 当天的官方涨跌幅(漂移检测用来看波动是否放大;判定不用)


def empty_fund(lab: str) -> dict:
    return {"lab": lab, "champion": BASELINE, "previous": BASELINE, "since": "", "cooldown_until": "",
            "retired": {}, "tries": {}}


def samples_from_records(records, *, before_ts: str, mutual_registrations=None) -> dict[str, list[Sample]]:
    """记账台记录 → ``{代码: [合格配对样本,按净值日升序]}``。

    只收评价日之前记下的配对(``ts < before_ts``)。按协议排除:诊断样本、标签被修订过的样本
    和被排除的候选（只排除该候选的当日误差）。互认份额同次登记下重核通过的可恢复。
    """
    pairs, revised, registrations = {}, {}, {}
    for row in records:
        if row["ts"] >= before_ts:
            continue
        kind, body = row["kind"], row["body"]
        if kind == "fund_pair":
            key = (body["code"], body["date"])
            baseline = body.get("baseline")
            if is_mutual(body["code"]):
                registration = baseline.get("mutual_registration") if isinstance(baseline, dict) else None
                if not registration or (mutual_registrations is not None
                                        and mutual_registrations.get(body["code"]) != registration):
                    continue
                registrations[key] = registration
            value = _finite(baseline.get("diff_display")) if isinstance(baseline, dict) else None
            if body.get("status") != "eligible" or value is None:
                pairs.pop(key, None)
                continue
            excluded = body.get("excluded") or {}
            errors = {name: float(err) for name, err in (body.get("errors") or {}).items()
                      if name not in excluded and _finite(err) is not None}
            pairs[key] = Sample(body["date"], errors, value, _finite(body.get("official")))
        elif kind == "pair_revision":
            revised[(body["code"], body["date"])] = body
    out: dict[str, list[Sample]] = {}
    for key, sample in sorted(pairs.items()):
        code = key[0]
        if key in revised:
            revision = revised[key]
            label = _finite(revision.get("new"))
            if (key not in registrations or revision.get("mutual_registration") != registrations[key]
                    or revision.get("label_source") != pairing.LABEL_PAIRED
                    or label is None or sample.official is None):
                continue
            # 互认只恢复同次登记下已重核的合格样本。以原配对为基准修正双方误差，
            # 不重新预测，也不逐次叠加修订造成舍入误差。
            delta = sample.official - label
            errors = {name: round(err + delta, contract.RATE_DIGITS) for name, err in sample.errors.items()}
            sample = Sample(sample.day, errors, round(sample.baseline + delta, contract.RATE_DIGITS), label)
        out.setdefault(code, []).append(sample)
    return out


def _finite(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def _error(sample: Sample, name: str):
    return sample.baseline if name == BASELINE else sample.errors.get(name)


def common_errors(samples, challenger: str, champion: str, *, after: str = "", swap_days=frozenset()):
    """两个算法都有误差的净值日 → ``(净值日列表, 挑战者误差, 冠军误差)``,按净值日升序;``after`` 之后的才要。

    ``swap_days`` 只给离线的误报率试验用(评价协议 ``false_promotion_trial.equal_skill``):落在这些日子上的样本,
    这一对里挑战者与冠军的误差对调。正式的每周任务不传它。
    """
    days, cand, base = [], [], []
    for sample in samples:
        if after and sample.day <= after:
            continue
        a, b = _error(sample, challenger), _error(sample, champion)
        if a is None or b is None:
            continue
        if sample.day in swap_days:
            a, b = b, a
        days.append(sample.day)
        cand.append(a)
        base.append(b)
    return days, cand, base


def shift_trading_days(day: date, count: int, is_trading_day) -> date:
    """``day`` 之后第 ``count`` 个 A 股交易日(``count`` 为负则往前数)。日历未覆盖时由 ``is_trading_day`` 抛错。"""
    step = 1 if count >= 0 else -1
    cursor, left, guard = day, abs(count), 0
    while left:
        cursor += timedelta(days=step)
        guard += 1
        if guard > abs(count) * 4 + 60:
            raise RuntimeError("交易日推算超出范围")
        if is_trading_day(cursor):
            left -= 1
    return cursor


def first_trading_day_of_week(day: date, is_trading_day) -> date | None:
    """``day`` 所在自然周(周一到周日)的第一个 A 股交易日;整周休市返回 None。"""
    monday = day - timedelta(days=day.weekday())
    for offset in range(7):
        candidate = monday + timedelta(days=offset)
        if is_trading_day(candidate):
            return candidate
    return None


def _candidate_order(lab: str) -> dict:
    return {item.name: index for index, item in enumerate(registry.lab_candidates(lab))}


def _attempts_in_window(tries, as_of: date, window_start: str) -> list[str]:
    return sorted(day for day in tries if window_start <= day < as_of.isoformat())


def _challengers(state: dict, samples, order: dict) -> list[tuple[str, str, str]]:
    """这只基金这一批的挑战者 → ``[(名字, 种类, 只用这一天之后的样本)]``。"""
    champion = state["champion"]
    seen = {name for sample in samples for name in sample.errors}
    names = [name for name in order if name in seen and name != champion]
    if champion == BASELINE:
        return [(name, ACTION_PROMOTE, "") for name in names]
    previous = state["previous"]
    out = [(previous, ACTION_ROLLBACK, state["since"])]
    out.extend((name, ACTION_PROMOTE, "") for name in names if name != previous)
    return out


def _fund_tests(code: str, lab: str, state: dict, samples, *, as_of: date, protocol: dict, is_trading_day,
                families, allowed_family, overseas_tracking=False, floor: str = "", swap_days=frozenset()
                ) -> tuple[list[dict], list[dict]]:
    """一只基金这一批做了哪些检验、哪些没做及原因 → ``(tests, skipped)``。"""
    today = as_of.isoformat()
    retry = protocol["batch_control"]["retry"]
    window_cfg = protocol["scoring_window"]
    order = _candidate_order(lab)
    family = {item.name: item.family for item in registry.lab_candidates(lab)}
    tests, skipped = [], []
    if state["cooldown_until"] and today <= state["cooldown_until"]:
        return tests, [{"code": code, "challenger": "*", "reason": "cooldown"}]
    window_start = shift_trading_days(as_of, -(60 - 1), is_trading_day).isoformat()
    # 建仓期(方案 4.1):建仓期内的样本不计入晋升资格——``floor`` 之前的净值日一律不用;还在建仓期内的基金不晋升。
    floor_after = (date.fromisoformat(floor) - timedelta(days=1)).isoformat() if floor else ""
    for name, kind, after in _challengers(state, samples, order):
        extension = (kind == ACTION_PROMOTE and overseas_tracking
                     and profile.tracking_extension(code, lab, name, family.get(name), allowed_family))
        eligibility = {"tracking_extension_from": _TRACKING_EXTENSION_FROM.isoformat()} if extension else {}

        def skip(reason, **extra):
            skipped.append({"code": code, "challenger": name, "kind": kind, "reason": reason, **eligibility, **extra})

        if kind == ACTION_PROMOTE and floor and today < floor:
            skip("build_up", until=floor)
            continue
        after = max(after, floor_after)
        if kind == ACTION_PROMOTE and allowed_family is not None:
            # 正式分类说这只基金该用哪一类算法,就只晋升那一类的候选;没分出类的(待核、不估、还没取资料)不晋升。
            if not allowed_family:
                skip("profile_pending")
                continue
            if extension:
                after = max(after, (_TRACKING_EXTENSION_FROM - timedelta(days=1)).isoformat())
            elif family.get(name) != allowed_family:
                skip("family_not_allowed", allowed=allowed_family)
                continue
        if kind == ACTION_PROMOTE and families is not None and family.get(name) not in families:
            skip("family_switched_off")
            continue
        barred = state["retired"].get(name)
        if barred and today <= barred:
            skip("barred_after_rollback", until=barred)
            continue
        days, cand, base = common_errors(samples, name, state["champion"], after=after, swap_days=swap_days)
        if len(days) < protocol["promotion"]["min_samples"]:
            skip("not_enough_samples", n=len(days))
            continue
        latest = date.fromisoformat(days[-1])
        if (as_of - latest).days > window_cfg["stale_max_lag_days"]:
            skip("stale", latest=days[-1])
            continue
        attempts = _attempts_in_window(state["tries"].get(name, ()), as_of, window_start)
        if len(attempts) >= retry["max_attempts_per_60_trading_days"]:
            skip("retry_budget_used", attempts=attempts)
            continue
        if attempts:
            fresh = sum(1 for day in days if day >= attempts[-1])
            if fresh < retry["min_new_samples_between_attempts"]:
                skip("too_few_new_samples", new_samples=fresh, last_attempt=attempts[-1])
                continue
        stats = scoring.metrics(cand, base)
        p_value = scoring.paired_p_value(cand, base)
        attempt = len(attempts) + 1
        tests.append({
            "code": code, "lab": lab, "challenger": name, "champion": state["champion"], "kind": kind,
            "window": [days[-stats["n"]], days[-1]], "attempt": attempt,
            "stats": stats, **eligibility,
            "gates": scoring.promotion_gates(stats),
            "p_value": p_value, "adjusted_p": scoring.adjusted_p_value(p_value, attempt),
        })
    return tests, skipped


def _valid_floor(value) -> str:
    if not isinstance(value, str) or len(value) != 10:
        return ""
    try:
        return value if date.fromisoformat(value).isoformat() == value else ""
    except ValueError:
        return ""


def _winner(passing: list[dict], order: dict):
    """这只基金过了全部闸的检验里选谁:回退检验与晋升检验放在一起,按协议的同一条规则排。"""
    if not passing:
        return None
    by_name = {test["challenger"]: test["stats"] for test in passing}
    ranks = {**order, BASELINE: -1}
    for name in by_name:
        ranks.setdefault(name, -1)                      # 上一任冠军若已不在候选全集里,排最前
    name = scoring.pick_winner(by_name, order=ranks)
    return next(test for test in passing if test["challenger"] == name)


def evaluate_batch(*, as_of: date, samples_by_lab: dict, funds: dict, is_trading_day, families=None,
                   allowed_families: dict | None = None, sample_floors: dict | None = None,
                   overseas_tracking=frozenset(), protocol: dict | None = None, swap_days=frozenset()) -> dict:
    """做一批 → ``{"tests", "skipped", "decisions", "funds_after", "duplicate_codes"}``。

    - ``samples_by_lab``:``{实例: {代码: [Sample]}}``;同一个代码出现在两个实例里,只认排在前面的实例并报告。
    - ``funds``:上一批之后的冠军状态(``{代码: 状态}``);不在里面的基金就是「冠军是现行算法、从没换过」。
    - ``families``:允许晋升的算法类别(None = 全部)。回退检验不受它限制。
    - ``allowed_families``:正式分类的结果(``{代码: 允许晋升的候选类别}``,空串 = 待核 / 不估)。给了它,
      不在里面的基金一律当作待核、不晋升;None 表示不按分类限制(只给测试与离线试验用)。回退检验不受它限制。

    - ``overseas_tracking``:当前版本正式分类中的海外跟踪型代码。只在港、美实例额外允许扩展组合晋升。
    - ``sample_floors``:``{代码: 建仓期结束后的第一天}``(正式分类给的)。这一天之前的样本不计入任何检验;
      还没到这一天的基金不晋升(回退检验照做)。不在里面的基金不受限制。

    - ``swap_days``:只给离线的误报率试验用,见 ``common_errors``;正式的每周任务不传。

    ``funds_after`` 只含这一批里状态有变化的基金(换了冠军,或记了参评次数),调用方把它并进状态。
    """
    protocol = contract.load_protocol() if protocol is None else protocol
    cadence, rollback = protocol["cadence"], protocol["rollback"]
    today = as_of.isoformat()
    tests, skipped, duplicate, per_fund = [], [], [], {}
    seen_codes = set()
    for lab in registry.LAB_NAMES:
        for code in sorted(samples_by_lab.get(lab) or {}):
            if code in seen_codes:
                duplicate.append({"code": code, "lab": lab})
                continue
            seen_codes.add(code)
            state = funds.get(code) or empty_fund(lab)
            if state["lab"] != lab:
                skipped.append({"code": code, "challenger": "*", "reason": "lab_changed",
                                "state_lab": state["lab"], "lab": lab})
                continue
            fund_tests, fund_skipped = _fund_tests(
                code, lab, state, samples_by_lab[lab][code], as_of=as_of, protocol=protocol,
                is_trading_day=is_trading_day, families=families,
                allowed_family=None if allowed_families is None else allowed_families.get(code, ""),
                overseas_tracking=code in overseas_tracking,
                floor=_valid_floor((sample_floors or {}).get(code)), swap_days=swap_days)
            skipped.extend(fund_skipped)
            if fund_tests:
                per_fund[code] = (lab, state, fund_tests)
                tests.extend(fund_tests)

    passed = scoring.benjamini_hochberg([test["adjusted_p"] for test in tests]) if tests else []
    for test, ok in zip(tests, passed):
        test["batch_passed"] = bool(ok)

    decisions, funds_after = [], {}
    cooldown_until = shift_trading_days(as_of, cadence["cooldown_trading_days_after_switch"], is_trading_day)
    barred_until = shift_trading_days(as_of, rollback["bar_trading_days_after_rollback"], is_trading_day)
    for code, (lab, state, fund_tests) in per_fund.items():
        after = {key: (dict(state[key]) if isinstance(state[key], dict) else state[key]) for key in _FUND_KEYS}
        after["tries"] = {name: list(days) for name, days in state["tries"].items()}
        for test in fund_tests:
            after["tries"].setdefault(test["challenger"], []).append(today)
        winner = _winner([test for test in fund_tests if test["gates"]["passed"] and test["batch_passed"]],
                         _candidate_order(lab))
        if winner is not None:
            old = state["champion"]
            after.update(champion=winner["challenger"], since=today, cooldown_until=cooldown_until.isoformat())
            if winner["kind"] == ACTION_ROLLBACK:
                after["previous"] = BASELINE
                after["retired"][old] = barred_until.isoformat()
            else:
                after["previous"] = old
            decisions.append({
                "code": code, "lab": lab, "action": winner["kind"], "from": old, "to": winner["challenger"],
                "gain_pp": winner["stats"]["gain_pp"], "adjusted_p": winner["adjusted_p"],
                "cooldown_until": after["cooldown_until"],
            })
        funds_after[code] = after
    return {"tests": tests, "skipped": skipped, "decisions": decisions, "funds_after": funds_after,
            "duplicate_codes": duplicate}


def replay(batches, *, track_funds: dict | None = None) -> dict:
    """把历次批次的 ``funds_after`` 依次并起来 → 最新的冠军状态。状态是记录的投影,记录才是事实。"""
    funds = {code: state for code, state in (track_funds or {}).items()}
    for body in batches:
        for code, state in (body.get("funds_after") or {}).items():
            funds[code] = state
    return funds
