"""每晚任务的纯逻辑:读记录层的现状、安排配对与缺口登记、重学参数。不做网络与文件 IO。"""
from __future__ import annotations

from collections import OrderedDict
from datetime import date, timedelta

from core import trading_calendar
from core.mutual_identity import is_mutual
from core.candidate_lab import capture, contract, factors, pairing, training, universe

RECENT_BATCHES = 30
REVISION_LOOKBACK_DAYS = 40


class LedgerState:
    """记录层扫一遍得到的现状。只保留每晚任务要用的部分,不把全部历史留在内存里。"""

    def __init__(self):
        self.batch_dates = {}                  # 目标日 → 批次序号
        self.recent_batches = OrderedDict()    # 最近若干批次的正文(取行情用)
        self.pending = {}                      # (代码, 目标日) → 还没配对的预测记录
        self.paired_official = {}              # (代码, 目标日) → 配对时用的官方涨跌幅,修订后为新值或 None(近期)
        self.unconfirmed = set()               # 旧版只收到窗口数值的互认修订，重核后再恢复
        self.first_seen = {}                   # (代码, 净值日) → 首次见到的时间(近期)
        self.observed = {}                     # (代码, 净值日) → (最近一次观察到的涨跌幅或 None, 来源)(近期)
        self.snapshots = {}                    # 参数快照代次 → 登记的摘要
        self.gaps = set()
        self.evicted = None                    # 刚滚出 recent_batches 的那一批:(目标日, 报价不合格的因子)
        self.records = 0
        self.nav_seq = 0                      # 最近一条净值观察的账本序号
        self.legacy_nav = False
        self.unapplied = {}                   # 已追加、尚未随历史保存的互认观察


def scan(ledger, *, today: date, watch=frozenset(), observed_through=None) -> LedgerState:
    """扫一遍记录层。``watch`` 是此刻官方窗口里的 ``(代码, 净值日)``:这些日子今晚还要比,所以不管多旧,
    都要留着它们真正的最后一次观察、首见时间和配对时用的官方值。

    观察证据的保留范围 = 近期的 ∪ ``watch`` 里的 ∪ 扫完之后仍有预测在等的。范围是在**扫完之后**按最终
    状态裁的,不看回放到中途时某条预测是否还在等;留下来的一定是最后一次观察。
    """
    state = LedgerState()
    floor = (today - timedelta(days=REVISION_LOOKBACK_DAYS)).isoformat()
    for row in ledger.iter_records():
        state.records += 1
        kind, body = row["kind"], row["body"]
        if kind == "batch":
            day = body["target_date"]
            state.batch_dates[day] = row["seq"]
            state.recent_batches[day] = body
            while len(state.recent_batches) > RECENT_BATCHES:
                old_day, old_body = state.recent_batches.popitem(last=False)
                # 最早留下的那一批还要看它上一个交易日的报价合不合格(见 spans_more_than_a_day):正文不留,只留这一点
                state.evicted = (old_day, frozenset(
                    code for code, quote in (old_body.get("quotes") or {}).items()
                    if isinstance(quote, dict) and quote.get("problem")))
        elif kind == "fund_prediction":
            state.pending[(body["code"], body["date"])] = row
        elif kind in ("fund_pair", "fund_unpaired"):
            key = (body["code"], body["date"])
            state.pending.pop(key, None)
            if kind == "fund_pair":
                state.paired_official[key] = body["official"]
        elif kind == "pair_revision":
            key = (body["code"], body["date"])
            if key in state.paired_official:
                state.paired_official[key] = body["new"]
                if is_mutual(key[0]) and body["new"] is not None and body.get("label_source") != pairing.LABEL_PAIRED:
                    state.unconfirmed.add(key)
                else:
                    state.unconfirmed.discard(key)
        elif kind == "nav_obs":
            state.nav_seq = row["seq"]
            for code, day, rate, source, _old in body["rows"]:
                if observed_through is not None and state.nav_seq > observed_through and is_mutual(code):
                    state.unapplied[(code, day)] = (rate, source)
                state.first_seen.setdefault((code, day), row["ts"])
                state.observed[(code, day)] = (rate, source)
        elif kind == "snapshot":
            state.snapshots[body["generation"]] = body["digest"]
        elif kind == "gap":
            state.gaps.add(body["date"])

    # 撤回日已不在当前窗口的键中，同一窗口反复可见时，仍要记住内部撤回和最后一次修订。
    spans = {}
    for code, day in watch:
        if is_mutual(code):
            low, high = spans.get(code, (day, day))
            spans[code] = (min(low, day), max(high, day))

    def kept(key) -> bool:
        code, day = key
        return day >= floor or key in watch or (code in spans and spans[code][0] < day < spans[code][1])

    state.paired_official = {key: value for key, value in state.paired_official.items() if kept(key)}
    state.unconfirmed.intersection_update(state.paired_official)
    state.first_seen = {key: value for key, value in state.first_seen.items() if kept(key) or key in state.pending}
    state.observed = {key: value for key, value in state.observed.items() if kept(key) or key in state.pending}
    return state


def frozen_codes(state: LedgerState) -> set:
    """账本里已经冻结、还需要跟官方净值的基金:有预测在等的,和近期配过对的。

    配对与修订监测看这个范围,不看当前的参评名单 —— 基金采样之后被移出账户或换了归属,
    已经冻结的样本照样要配对、照样要盯修订。
    """
    return {code for code, _day in state.pending} | {code for code, _day in state.paired_official}


def spans_more_than_a_day(recent_batches, day: str, code: str, evicted=None) -> bool:
    """这个因子在 ``day`` 的收盘涨跌是不是可能跨了不止一天:上一个交易日的批次里它没有合格的收盘报价。

    行情里的涨跌是相对交易所口径的昨收算的;停牌后复牌的那一天,「昨收」是停牌前的收盘,涨跌是几天的累计,
    不能当成当天的。上一个交易日没有批次、或者那一批里没有这个因子,无从判断,不算。
    日线补历史时是同一条规则(上一行不是上一个交易日的日子不用)。

    ``evicted`` 是 ``LedgerState.evicted``:上一个交易日的那一批如果刚好滚出了 ``recent_batches``,
    它的报价合不合格从这里看——不能把「没载入」当成「没有这回事」。
    """
    try:
        prev_day = universe.trading_days_before(date.fromisoformat(day), 1)[0]
    except (ValueError, NotImplementedError, RuntimeError):
        return False
    if prev_day not in recent_batches and evicted is not None and evicted[0] == prev_day:
        return code in evicted[1]
    prev_quote = ((recent_batches.get(prev_day) or {}).get("quotes") or {}).get(code)
    return isinstance(prev_quote, dict) and bool(prev_quote.get("problem"))


def ingest_factor_history(state: LedgerState, history: dict) -> dict:
    """把最近批次里的收盘涨跌幅并进因子历史(已有的日期不覆盖)。

    上一个交易日没有合格收盘的因子,当天的涨跌不并入(见 ``spans_more_than_a_day``),留给日线去补。
    日线已经标成不能用的日子(值为空)同样不覆盖:否则那边拿掉的值会被这里并回来。
    """
    updated = {code: dict(rows) for code, rows in history.items()}
    for day, body in state.recent_batches.items():
        for code, quote in body["quotes"].items():
            if quote.get("problem") or spans_more_than_a_day(state.recent_batches, day, code, state.evicted):
                continue
            rate = capture.quote_rate(quote)
            if rate is not None:
                updated.setdefault(code, {}).setdefault(day, rate)
    return updated


def missing_capture_days(state: LedgerState, *, today: date, today_closed: bool, last_due=None) -> list[str]:
    """第一批采样之后、至今没有批次也没登记过缺口的交易日。

    ``last_due`` 是「采样窗口已经过去」的最后一个目标日;缺省按境内实例算(今天收盘后就是今天,否则昨天)。
    """
    if not state.batch_dates:
        return []
    cursor = date.fromisoformat(min(state.batch_dates))
    last = last_due if last_due is not None else (today if today_closed else today - timedelta(days=1))
    out = []
    while cursor <= last:
        day = cursor.isoformat()
        if trading_calendar.is_trading_day(cursor) and day not in state.batch_dates and day not in state.gaps:
            out.append(day)
        cursor += timedelta(days=1)
    return out


def iopv_checks_needed(state: LedgerState, paired: dict) -> list[tuple[str, str]]:
    """今晚要配对、且跟踪型用了参考净值的预测 → 需要做基期核对的 ``(锚, 目标日)``。"""
    needed = set()
    for (code, day), row in state.pending.items():
        if day not in (paired.get(code) or {}):
            continue
        body = row["body"]
        if body.get("anchor_input") == "iopv" and body.get("anchor"):
            needed.add((body["anchor"], day))
    return sorted(needed)


def plan(state: LedgerState, *, paired: dict, latest: dict, baselines: dict, new_rows: list, now_ts: str,
         today: date, today_closed: bool, etf_prev_nav: dict, last_due=None, gap_reason=None,
         exclusions=None) -> list:
    """今晚要追加的记录(不含参数快照登记):净值观察、配对、修订、过期、缺口。

    ``paired`` 是配对链的合格标签,``latest`` 是最新官方观察(``pairing.latest_official``,只含官方窗口),两者都不按
    当前参评名单过滤;``new_rows`` 是 ``pairing.observe`` 给出的新观察与修订;``etf_prev_nav`` 是
    ``{(锚, 目标日): ETF 前一交易日的官方单位净值 | None}``。

    后三个参数给海外实例用,境内不传:``last_due`` 见 ``missing_capture_days``;``gap_reason(目标日)`` 给出
    缺口的原因(缺省一律是没采到);``exclusions`` 是 ``{(代码, 目标日): {候选: 排除原因}}``,配对时带进记录。
    """
    extra = exclusions if isinstance(exclusions, dict) else {}
    entries = []
    first_seen, observed = dict(state.first_seen), dict(state.observed)
    # 记账台停跑期间已由主链完成配对、如今滚出窗口的净值日。首次看到的是这笔配对，
    # 如实记本次时间与来源，不回填一个更早的「首见」。已有撤回/存疑观察时旧标签不能自行恢复。
    new_rows = list(new_rows)
    for code, day in sorted(state.pending):
        if not is_mutual(code) or (code, day) in observed:
            continue
        label = (paired.get(code) or {}).get(day)
        days = latest.get(code) or {}
        if label is not None and days and day < min(days):
            new_rows.append([code, day, label, pairing.LABEL_PAIRED, None])
    if new_rows:
        entries.append(("nav_obs", {"schema": contract.RECORD_SCHEMA, "rows": new_rows}))
        for code, day, rate, source, _old in new_rows:
            first_seen.setdefault((code, day), now_ts)
            observed[(code, day)] = (rate, source)

    def pair(row, official, source, current, is_expired):
        body = row["body"]
        key = (body["code"], body["date"])
        quote = (state.recent_batches.get(body["date"]) or {}).get("quotes", {}).get(body.get("anchor"))
        check = pairing.base_check(body.get("anchor_input"), quote,
                                   etf_prev_nav.get((body.get("anchor"), body["date"])))
        return ("fund_pair", pairing.build_pair(
            row, official=official, label_source=source, current=current, first_seen=first_seen.get(key, ""),
            baseline=baselines.get(body["code"], {}).get(body["date"]), check=check, expired=is_expired,
            exclusions=extra.get(key),
        ))

    for key in sorted(state.pending):
        code, day = key
        row = state.pending[key]
        is_expired = pairing.expired(day, today)
        label = (paired.get(code) or {}).get(day)
        current = (latest.get(code) or {}).get(day)             # (涨跌幅 | None, 来源) 或此刻没有观察
        if is_mutual(code) and label is not None:
            reference = current if current is not None else observed.get(key)
            if reference is not None and (reference[0] is None or abs(reference[0] - label) > 1e-9):
                label = None  # 主链和最新观察不一致时继续等，不提前记成永久诊断
        if label is not None:
            # 合格标签到了就配。拿来比的是最新的官方观察:此刻窗口里有就用窗口的,这一天已滚出窗口就用
            # 账本里最后一次记下的观察(可能是修订后的值,也可能是「不可用」);从没观察过才无从比较。
            # 对不上、或配对已过期限,由 build_pair 记成诊断。
            reference = current if current is not None else observed.get(key)
            entries.append(pair(row, label, pairing.LABEL_PAIRED, label if reference is None else reference[0],
                                is_expired))
            continue
        if not is_expired:
            continue                                            # 合格标签还没出现:接着等
        # 过了期限仍没有合格标签:有过官方值就按诊断配对(先看此刻的观察,再看账本里记过的观察),
        # 什么都没有才登记为没有官方值。
        seen = current if current is not None and current[0] is not None else observed.get(key)
        if seen is not None and seen[0] is not None:
            entries.append(pair(row, seen[0], seen[1], seen[0], True))
        else:
            unusable = (current is not None and current[0] is None) or (key in observed and observed[key][0] is None)
            entries.append(("fund_unpaired", {
                "schema": contract.RECORD_SCHEMA, "code": code, "date": day, "prediction_seq": row["seq"],
                "reason": "official_unusable" if unusable else "no_official_label",
            }))

    for key in sorted(state.paired_official):
        code, day = key
        current = (latest.get(code) or {}).get(day)
        if current is None and is_mutual(code):
            observations = latest.get(code) or {}
            if observations and min(observations) < day < max(observations):
                current = (None, pairing.LABEL_WINDOW)
        if current is None:
            continue                                            # 此刻没有这一天的观察,无从比较
        old, new = state.paired_official[key], current[0]
        evidence = {"label_source": current[1]}
        if is_mutual(code) and new is not None:
            # 先隔离。只有主链配对与当前观察吻合且本次登记可核对，才重新参评。
            label = (paired.get(code) or {}).get(day)
            baseline = (baselines.get(code) or {}).get(day) or {}
            registration = baseline.get("mutual_registration")
            if label is None or abs(new - label) > 1e-9 or not registration:
                if old is not None and abs(old - new) <= 1e-9:
                    continue  # 旧主链行自然滚出误差表，已有配对仍有效
                new = None
            else:
                evidence = {"label_source": pairing.LABEL_PAIRED, "mutual_registration": registration}
        if (key in state.unconfirmed or (old is None) != (new is None)
                or (old is not None and abs(new - old) > 1e-9)):
            entries.append(("pair_revision", {
                "schema": contract.RECORD_SCHEMA, "code": code, "date": day,
                "old": old, "new": new, **evidence,
            }))

    for day in missing_capture_days(state, today=today, today_closed=today_closed, last_due=last_due):
        reason = gap_reason(day) if gap_reason is not None else "no_capture_batch"
        entries.append(("gap", {"schema": contract.RECORD_SCHEMA, "date": day, "reason": reason}))
    return entries


def train(profiles: dict, nav_history: dict, factor_history: dict, previous) -> dict:
    """重学全部基金的参数 → 参数快照的正文(不含代次与摘要)。

    ``previous`` 是上一份快照(没有传 None),只影响组合型:公式版本和锚都没变时,训练窗口相同就
    原样沿用上一份的结果(参数或拒发),窗口变了才重新拟合并以上一份的权重为基准限制变动。
    """
    prev_funds = previous["funds"] if isinstance(previous, dict) else {}
    prev_rejected = previous.get("rejected") if isinstance(previous, dict) else None
    prev_rejected = prev_rejected if isinstance(prev_rejected, dict) else {}
    funds, rejected, cutoff = {}, {}, ""
    for code in sorted(profiles):
        prof = profiles[code]
        nav = universe.training_nav(prof, nav_history.get(code) or {})
        if nav:
            cutoff = max(cutoff, max(nav))
        prior = training.tracking_prior(prof["name"])
        out = {}
        for spec in universe.applicable(prof):
            if not spec.needs_params:
                continue
            if spec.family == "tracking":
                params = training.fit_tracking(nav, factor_history.get(prof["anchor"]), prior=prior)
                if params is not None:
                    params["anchor"] = prof["anchor"]
            elif spec.family == "combination":
                before = (prev_funds.get(code) or {}).get(spec.name) or (prev_rejected.get(code) or {}).get(spec.name) or {}
                same = (
                    before.get("formula_version") == spec.formula_version
                    and before.get("anchor") == prof["anchor"]
                )
                params = training.fit_combination(
                    nav, factor_history, factors.pool(spec.pool), anchor=prof["anchor"], prior=prior,
                    previous=before if same else None,
                )
            else:
                params = training.fit_fixed_income(
                    nav, factor_history, factors.pool(spec.pool), intercept_mode=spec.intercept,
                )
            if params is not None and "rejected" in params:
                # 四个上限不能同时满足:这一晚不发这个候选的参数。拒发记录连同训练窗口留在快照里,
                # 同一个窗口再训练(同一晚重跑)保持拒发。
                params["formula_version"] = spec.formula_version
                rejected.setdefault(code, {})[spec.name] = params
            elif params is not None:
                params["formula_version"] = spec.formula_version
                out[spec.name] = params
        if out:
            funds[code] = out
    return {
        "train_cutoff": cutoff,
        "funds": funds,
        "rejected": rejected,
        "inputs": {
            "nav_history_digest": contract.digest(nav_history),
            "factor_history_digest": contract.digest(factor_history),
            "profiles": len(profiles),
            "trained_funds": len(funds),
        },
    }
