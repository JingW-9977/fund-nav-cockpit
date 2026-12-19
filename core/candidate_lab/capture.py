"""收盘采样:把当轮行情和参数快照变成一批冻结的预测记录。纯函数,不做网络与文件 IO。

一次采样 = 一条批次记录(合同身份、全部行情、参数快照身份) + 每只基金一条预测记录。
预测可以由批次里的行情、所用的参数快照和 models.py 的纯函数原样重算出来。
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from core.candidate_lab import contract, factors, models, universe
from core.candidate_lab.chainlog import format_ts, parse_ts
from core.safe_num import strict_finite
from core.valuation import anchor_iopv

_BEIJING = timezone(timedelta(hours=8))
_QT_BATCH = 50
_QT_URL = "https://qt.gtimg.cn/q="
_FUND_TYPES = frozenset({"ETF", "LOF"})
_INDEX_TYPE = "ZS"


def qt_urls(codes) -> list[str]:
    ordered = sorted(set(codes))
    return [_QT_URL + ",".join(ordered[i:i + _QT_BATCH]) for i in range(0, len(ordered), _QT_BATCH)]


def parse_qt_line(line: str):
    """解一行腾讯 qt 行情 → ``(代码, 报价)``;解不出可用价格返回 None。

    共有字段(price / change_pct / date / time / volume / iopv / ref_nav)与主服务的
    ``core.data._parse_price_line`` 同口径,有测试逐字段比对;这里另取昨收与证券类型。
    不直接 import ``core.data``:那会把 pandas 带进收盘时段的采样进程。
    """
    parts = line.split("~")
    if len(parts) <= 32:
        return None
    match = re.search(r"v_(.*?)=", line)
    if not match:
        return None
    code = match.group(1)
    stamp = re.sub(r"\D", "", parts[30]) if parts[30] else ""
    try:
        price = float(parts[3])
        change_pct = float(parts[32])
    except (ValueError, IndexError):
        return None
    quote = {
        "price": price,
        "change_pct": change_pct,
        "date": stamp[:8] if len(stamp) >= 8 else "",
        "time": stamp[8:12] if len(stamp) >= 12 else "",
        "volume": models.finite(parts[6]),
        "prev_close": models.finite(parts[4]),
        "sec_type": parts[61].strip() if len(parts) > 61 else "",
    }
    if code.startswith(("sh", "sz")) and len(parts) > 81 and quote["sec_type"] in _FUND_TYPES:
        iopv, ref_nav = models.finite(parts[78]), models.finite(parts[81])
        if iopv is not None and iopv > 0:
            quote["iopv"] = iopv
        if ref_nav is not None and ref_nav > 0:
            quote["ref_nav"] = ref_nav
    return code, quote


def parse_qt_text(text: str) -> dict:
    quotes = {}
    for line in str(text or "").strip().split("\n"):
        parsed = parse_qt_line(line)
        if parsed is not None:
            quotes[parsed[0]] = parsed[1]
    return quotes


def quote_rate(quote: dict):
    """涨跌幅(百分点):优先用现价 / 昨收算到 4 位小数,昨收不可用时退回行情自带的两位小数涨跌幅。"""
    price, prev = models.finite(quote.get("price")), models.finite(quote.get("prev_close"))
    if price is not None and prev is not None and price > 0 and prev > 0:
        return round((price / prev - 1.0) * 100.0, contract.RATE_DIGITS)
    return models.finite(quote.get("change_pct"))


def close_quote_problem(quote, target_compact: str) -> str:
    """这条报价能不能当作目标日的收盘价;能用返回空串,否则返回原因。"""
    if not isinstance(quote, dict):
        return "no_quote"
    price = models.finite(quote.get("price"))
    if price is None or price <= 0:
        return "no_price"
    if quote.get("date") != target_compact:
        return "stale_date"
    if not quote.get("time") or quote["time"] < contract.CLOSE_QUOTE_MIN_HHMM:
        return "before_close"
    volume = quote.get("volume")
    if volume is not None and volume <= 0:
        return "dead_quote"
    if quote_rate(quote) is None:
        return "no_rate"
    return ""


def anchor_input(quote: dict):
    """跟踪型的锚取数优先级:指数行情 → ETF 参考净值 → ETF 成交价 → ``(来源, 涨跌幅)``。

    参考净值的算法与现有影子同一份(``anchor_iopv.quote_iopv_fields``):IOPV / 行内最新净值 − 1。
    行内最新净值是不是 ETF 前一日的官方净值,采样时核不了,由每晚任务事后核对(基期核对)。
    """
    sec_type = quote.get("sec_type")
    if sec_type in _FUND_TYPES:
        fields = anchor_iopv.quote_iopv_fields(quote)
        if fields is not None:
            return "iopv", fields["rate"]
        return "price", quote_rate(quote)
    if isinstance(sec_type, str) and sec_type.startswith(_INDEX_TYPE):
        return "index", quote_rate(quote)
    return "price", quote_rate(quote)


ETF_BASIS_GUARD = "etf_reference_basis_v1"
# 单独的价差可能来自折溢价或涨跌停；同时看到交易所昨收下调才隔离参考净值。
_ETF_MIN_ADJUSTMENT_PP = Decimal("0.5")
_ETF_MAX_GAP_THRESHOLD_PP = Decimal("1.0")


def etf_closes(batch: dict) -> dict:
    """压缩已提交的境内收盘批次，只保留当日可核验的 ETF 成交收盘价。"""
    quotes = batch.get("quotes")
    if not isinstance(quotes, dict) or not isinstance(batch.get("target_date"), str):
        return {}
    day = batch["target_date"].replace("-", "")
    closes = {}
    for code, q in quotes.items():
        if (not isinstance(q, dict) or q.get("sec_type") != "ETF" or q.get("problem")
                or not isinstance(q.get("time"), str) or not re.fullmatch(r"15[0-2][0-9]", q["time"])
                or strict_finite(q.get("price")) is None or close_quote_problem(q, day)):
            continue
        volume = strict_finite(q.get("volume"))
        if volume is not None and volume > 0:
            closes[code] = q["price"]
    return closes


def etf_gap(quote, reference_rate, *, adjustment_pp: Decimal = _ETF_MIN_ADJUSTMENT_PP) -> bool:
    """偏离需超过昨收下调幅度的一半，门槛最高 1 个百分点。读盘前按最小下调幅度预筛。"""
    if not isinstance(quote, dict) or quote.get("sec_type") != "ETF":
        return False
    pct = strict_finite(quote.get("change_pct"))
    rate = strict_finite(reference_rate)
    threshold = min(adjustment_pp / 2, _ETF_MAX_GAP_THRESHOLD_PP)
    return (pct is not None and rate is not None
            and Decimal(str(pct)) - Decimal(str(rate)) > threshold)


def etf_basis_risk(quote, reference_rate, previous_close) -> bool:
    """昨收下调 + 参考净值明显偏低。只决定是否回退，不推算分红，也不修改预测。"""
    if not isinstance(quote, dict):
        return False
    raw = (previous_close, quote.get("prev_close"))
    if any(strict_finite(v) is None or v <= 0 for v in raw):
        return False
    close, base = (Decimal(str(v)) for v in raw)
    # 小于半个百分点的昨收变化不足以解释大幅偏离；大比例折算也不当作普通现金除息。
    adjustment = (close - base) * 100 / close
    return (_ETF_MIN_ADJUSTMENT_PP <= adjustment <= Decimal("20")
            and etf_gap(quote, reference_rate, adjustment_pp=adjustment))


def etf_guarded(prediction: dict) -> bool:
    """展示和配对都只认采样时的同一份标记；旧批次不倒推。"""
    facts = prediction.get("facts")
    return (prediction.get("anchor_input") == "iopv" and isinstance(facts, dict)
            and facts.get("etf_guard") == ETF_BASIS_GUARD)


def in_capture_window(now: datetime) -> bool:
    hhmm = now.astimezone(_BEIJING).strftime("%H%M")
    return contract.CAPTURE_WINDOW_START_HHMM <= hhmm < contract.CAPTURE_WINDOW_END_HHMM


def snapshot_status(snapshot, note: str, target: date, now: datetime, registered: dict, *,
                    candidates_digest=None, check_cutoff: bool = True) -> dict:
    """参数快照能不能用于目标日的预测。

    要求:代次与摘要在记录层里登记过(``registered``:代次 → 摘要)、学它时的候选定义与现在一致、
    训练截止日早于目标日、生成于本次采样之前、且不能太旧。``candidates_digest`` 是现在的候选定义摘要,
    缺省取境内实例的;海外实例传自己的。``check_cutoff=False`` 时不按整份快照的训练截止日判
    (海外实例改为逐只基金核对各自训练窗口的最后一天,见 ``overseas._predict``)。
    """
    expected = contract.candidates_digest() if candidates_digest is None else candidates_digest
    if snapshot is None:
        return {"usable": False, "reason": f"no_snapshot:{note}", "generation": 0}
    status = {
        "generation": snapshot["generation"],
        "digest": snapshot["digest"],
        "train_cutoff": snapshot["train_cutoff"],
        "created_at": snapshot["created_at"],
        "source": note,
    }
    created = parse_ts(snapshot["created_at"])
    created_day = created.astimezone(_BEIJING).date().isoformat()
    recent = universe.trading_days_before(target, contract.SNAPSHOT_MAX_AGE_TRADING_DAYS)
    if registered.get(snapshot["generation"]) != snapshot["digest"]:
        status.update(usable=False, reason="snapshot_not_registered")
    elif snapshot.get("candidates_digest") != expected:
        # 候选定义(公式版本或因子清单)在这份参数学出来之后变过:等重新训练。
        status.update(usable=False, reason="snapshot_contract_mismatch")
    elif check_cutoff and snapshot["train_cutoff"] >= target.isoformat():
        status.update(usable=False, reason="train_cutoff_not_before_target")
    elif created >= now:
        status.update(usable=False, reason="snapshot_not_before_capture")
    elif created_day < recent[-1]:
        status.update(usable=False, reason="snapshot_stale")
    else:
        status.update(usable=True, reason="")
    return status


def _predict(spec, rates, anchor, anchor_rate, params):
    """单个候选的预测 → ``(涨跌幅 | None, 跳过原因)``。

    跟踪型和组合型的参数是对着某一个锚学出来的:基金换了锚,旧参数不能再用,要等重新训练。
    """
    if spec.name == "lab_track_unit":
        rate = models.predict_tracking(1.0, anchor_rate)
        return rate, "" if rate is not None else "anchor_unavailable"
    if params is None:
        return None, "no_params"
    if params.get("formula_version") != spec.formula_version:
        return None, "params_version_mismatch"
    if spec.applies == "anchored" and params.get("anchor") != anchor:
        return None, "params_anchor_mismatch"
    if spec.family == "tracking":
        rate = models.predict_tracking(params.get("beta"), anchor_rate)
        return rate, "" if rate is not None else "anchor_unavailable"
    if spec.family == "combination":
        rate, missing = models.predict_weighted(params.get("weights"), rates, leg_weight=contract.COMBO_LEG_WEIGHT)
    else:
        rate, missing = models.predict_weighted(
            params.get("weights"), rates, intercept=params.get("intercept"), leg_weight=contract.FI_LEG_WEIGHT,
        )
    if missing:
        return None, "missing_leg:" + ",".join(missing)
    return rate, "" if rate is not None else "bad_params"


def predict_fund(*, anchor: str, candidates, quotes: dict, problems: dict, rates: dict, snap: dict, fund_params):
    """一只基金当轮的全部预测 → ``(锚取数来源, 锚涨跌幅, preds, skipped)``。

    采样和按记录重算(``recompute``)都走这一个函数,保证记下来的预测能原样重放。
    """
    source, anchor_rate = "", None
    if anchor:
        problem = problems.get(anchor, "no_quote")
        if not problem:
            source, anchor_rate = anchor_input(quotes[anchor])
        else:
            source = f"invalid:{problem}"
    params = fund_params if isinstance(fund_params, dict) else {}
    preds, skipped = {}, {}
    for name in candidates:
        spec = contract.CANDIDATE_BY_NAME[name]
        if spec.needs_params and not snap["usable"]:
            skipped[name] = snap["reason"]
            continue
        rate, why = _predict(spec, rates, anchor, anchor_rate, params.get(name))
        if rate is None:
            skipped[name] = why
        else:
            preds[name] = rate
    return source, anchor_rate, preds, skipped


def recompute(batch: dict, fund: dict, snapshot_funds) -> dict:
    """按记录重算预测四个字段。带前收证据的新批次另核 ETF 隔离标记，旧批次不倒推。

    ``snapshot_funds`` 是该批次所用参数快照的 ``funds``(批次当时没有可用快照就传 ``{}``)。
    """
    quotes = {code: {key: value for key, value in quote.items() if key != "problem"}
              for code, quote in batch["quotes"].items()}
    problems = {code: quote.get("problem", "") for code, quote in batch["quotes"].items()}
    rates = {code: quote_rate(quote) for code, quote in quotes.items() if not problems[code]}
    candidates = [spec.name for spec in contract.CANDIDATES
                  if spec.name in fund["preds"] or spec.name in fund["skipped"]]
    funds = snapshot_funds if isinstance(snapshot_funds, dict) else {}
    source, anchor_rate, preds, skipped = predict_fund(
        anchor=fund["anchor"], candidates=candidates, quotes=quotes, problems=problems, rates=rates,
        snap=batch["params"], fund_params=funds.get(fund["code"]),
    )
    result = {"anchor_input": source, "anchor_rate": anchor_rate, "preds": preds, "skipped": skipped}
    if "etf_prior" in batch:
        facts = dict(fund["facts"])
        facts.pop("etf_guard", None)
        prior = batch["etf_prior"]
        anchor = fund["anchor"]
        # 相邻交易日已在采样时核过。重放只用冻结证据，避免日历更新改变历史判断。
        if (source == "iopv" and prior["date"] < fund["date"]
                and etf_basis_risk(quotes[anchor], anchor_rate, prior["closes"].get(anchor))):
            facts["etf_guard"] = ETF_BASIS_GUARD
        result["facts"] = facts
    return result


def valid_quote_count(quotes: dict, codes, target: date) -> int:
    """``codes`` 里有多少个拿到了目标日的合格收盘报价。"""
    compact = target.strftime("%Y%m%d")
    return sum(1 for code in codes if not close_quote_problem(quotes.get(code), compact))


def required_codes(profiles: dict) -> list[str]:
    """本轮要取行情的代码:全部因子 + 各基金的锚。"""
    codes = set(factors.all_factor_codes())
    codes.update(prof["anchor"] for prof in profiles.values() if prof["anchor"])
    return sorted(codes)


def build_batch(*, target: date, now: datetime, profiles: dict, nav_history: dict, quotes: dict,
                snapshot, snapshot_note: str, registered_snapshots: dict, known_official: dict,
                fetch_meta: dict, previous_batch=None) -> list:
    """组装一次采样要追加的全部记录:``[("batch", …), ("fund_prediction", …), …]``。

    ``profiles`` 只含适用候选非空的基金;``registered_snapshots`` 是记录层里登记过的参数快照
    (代次 → 摘要);``known_official`` 是采样开始时已经见到官方净值的日期(代码 → 日期集合),
    目标日已在其中的基金只记诊断。
    """
    target_iso, target_compact = target.isoformat(), target.strftime("%Y%m%d")
    snap = snapshot_status(snapshot, snapshot_note, target, now, registered_snapshots)
    snap_funds = snapshot["funds"] if snap["usable"] else {}
    problems = {code: close_quote_problem(quote, target_compact) for code, quote in quotes.items()}
    rates = {code: quote_rate(quote) for code, quote in quotes.items() if not problems[code]}

    prior_day = universe.trading_days_before(target, 1)[0]
    prior = {}
    if (isinstance(previous_batch, dict) and previous_batch.get("target_date") == prior_day
            and previous_batch.get("contract_digest") == contract.contract_digest()):
        prior = etf_closes(previous_batch)

    fund_rows, eligible = [], 0
    for code in sorted(profiles):
        prof = profiles[code]
        facts, reasons = universe.admission(prof, nav_history.get(code), target)
        if target_iso in known_official.get(code, ()):
            reasons.append("official_already_known")
        anchor = prof["anchor"]
        source, anchor_rate, preds, skipped = predict_fund(
            anchor=anchor, candidates=[spec.name for spec in universe.applicable(prof)], quotes=quotes,
            problems=problems, rates=rates, snap=snap, fund_params=snap_funds.get(code),
        )
        # 先冻结证据，配对阶段不可根据事后的误差大小决定是否排除。
        if source == "iopv" and etf_basis_risk(quotes[anchor], anchor_rate, prior.get(anchor)):
            facts["etf_guard"] = ETF_BASIS_GUARD
        status = "eligible" if not reasons else "diagnostic"
        eligible += status == "eligible" and bool(preds)
        fund_rows.append(("fund_prediction", {
            "schema": contract.RECORD_SCHEMA,
            "code": code,
            "date": target_iso,
            "anchor": anchor,
            "anchor_input": source,
            "anchor_rate": anchor_rate,
            "status": status,
            "reasons": reasons,
            "facts": facts,
            "generation": snap["generation"] if snap["usable"] else 0,
            "preds": preds,
            "skipped": skipped,
        }))

    batch = ("batch", {
        "schema": contract.RECORD_SCHEMA,
        "target_date": target_iso,
        "session": f"{contract.SESSION_FAMILY}:{target_iso}",
        "capture_phase": contract.CAPTURE_PHASE,
        "captured_at": format_ts(now),
        "contract": contract.contract_summary(),
        "contract_digest": contract.contract_digest(),
        "quote_source": contract.QUOTE_SOURCE,
        "single_source": True,
        "fetch": fetch_meta,
        "etf_prior": {"date": prior_day, "closes": prior},
        "quotes": {code: {**quotes[code], "problem": problems[code]} for code in sorted(quotes)},
        "params": snap,
        "funds": len(fund_rows),
        "eligible_funds": eligible,
    })
    return [batch, *fund_rows]
