"""官方净值的观察、预测的配对与对照基准。纯函数,不做网络与文件 IO。

两样东西分开:
- **合格配对标签**:生产配对链随配对落盘的 ``error_history.official``。普通基金已有日期不改写,
  所以它是「配对那一刻的官方值」;同一行的 ``est_display`` / ``diff_display`` 就是同期现行算法的
  冻结预测,直接复用、不重复建。
- **最新官方观察**:``actual`` 的官方多日窗口(经 ``official_window.window_from_actual`` 规范化)。
  窗口里的 ``None`` 表示这一天的官方值已经出现但不可用(同日记录冲突等),不能拿别的字段填回去。
  窗口没覆盖的日子就是「此刻没有观察」，不拿配对链的旧值冒充新观察。互认停跑后才看到已出窗的配对，
  单独标记观察来自配对链，保留真实首见时间。

互认标签可由主链核实后重算。冲突时先等，恢复后仍用同一份冻结预测参与比较。
"""
from __future__ import annotations

from datetime import date

from core.candidate_lab import contract, models, universe
from core.mutual_identity import actual_of, is_mutual
from core.valuation import champion_model, official_sanity, official_window

LABEL_PAIRED = "error_history"
LABEL_WINDOW = "official_window"
_EQ_TOL = 1e-9
# 行内最新净值与 ETF 前一日官方净值的容差(单位净值 4 位小数)。
BASE_CHECK_TOL = 5e-5
# 预测超过这么多个自然日还没配上合格标签,就不再算合格样本:此后配上的一律记诊断。
PENDING_EXPIRE_DAYS = 30
_BASELINE_FIELDS = ("est_display", "est_raw", "diff_display", "diff", "display_source", "source",
                    "display_status", "display_policy_version")


def iso_day(value) -> str:
    text = str(value or "").strip()
    if len(text) == 8 and text.isdigit():
        text = f"{text[:4]}-{text[4:6]}-{text[6:]}"
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return ""


def _entries(cache):
    for code, entry in (cache or {}).items():
        if str(code).startswith("_") or not isinstance(entry, dict):
            continue
        if is_mutual(code):
            if not universe.mutual_ready(code, entry) or not official_window.daily_conclusions(actual_of(entry, code)):
                continue
        yield str(code), entry


def paired_labels(cache: dict) -> dict:
    """估值缓存 → ``{代码: {净值日: 配对链落盘的官方涨跌幅}}``。同一天有两个不同的值就不算标签。"""
    out = {}
    for code, entry in _entries(cache):
        per, conflicts = {}, set()
        actual = actual_of(entry, code)
        facts = official_window.daily_conclusions(actual) if is_mutual(code) else None
        first = min(official_window.window_from_actual(actual)) if facts else ""
        history = entry.get("error_history")
        for row in history if isinstance(history, list) else ():
            if not isinstance(row, dict):
                continue
            day, rate = iso_day(row.get("date")), models.finite(row.get("official"))
            if not day or rate is None or day in conflicts:
                continue
            if facts is not None:
                compact = day.replace("-", "")
                detail = actual["mutual_days"].get(day)
                boundary = compact == first and isinstance(detail, dict) and detail.get("state") == "boundary"
                if compact >= first and not boundary:
                    verified = (facts.get(compact) or {}).get("rate")
                    if verified is None or abs(verified - rate) > _EQ_TOL:
                        continue  # 窗口内撤日、存疑或改价尚未重配时，旧标签不得抢先封口
                # 出窗后只认本份额已落盘的合格配对，不能把窗口滚动当作撤回。
            if day in per and abs(per[day] - rate) > _EQ_TOL:
                per.pop(day)
                conflicts.add(day)
            else:
                per[day] = rate
        if per:
            out[code] = per
    return out


def latest_official(cache: dict) -> dict:
    """最新官方观察 → ``{代码: {净值日: (涨跌幅 | None, 来源)}}``,只取官方多日窗口。

    ``None`` 表示这一天已出现但不可用。窗口没覆盖的日子不出现在结果里。
    """
    out = {}
    for code, entry in _entries(cache):
        per = {}
        actual = actual_of(entry, code)
        latest = official_window.compact_ymd(actual.get("date")) if isinstance(actual, dict) else ""
        # 最新日核对净值差。滚入历史后，仅隔离同日同值的拒绝记录，允许上游更正。
        rejected = entry.get("official_rate_rejected")
        invalid = {
            (row.get("date"), models.finite(row.get("official")))
            for row in (rejected if isinstance(rejected, list) else ())
            if isinstance(row, dict) and isinstance(row.get("date"), str)
            and row.get("rule") in (official_sanity.RULE_NAV_INCONSISTENT,)
        }
        facts = official_window.daily_conclusions(actual) if is_mutual(code) else None
        for compact, rate in official_window.window_from_actual(actual).items():
            if facts is not None:
                detail = actual["mutual_days"].get(iso_day(compact))
                if isinstance(detail, dict) and detail.get("state") == "boundary":
                    continue  # 最早日因前值滚出窗口而不能重算，不代表已配过的标签被撤回
                rate = (facts.get(compact) or {}).get("rate")
            if compact == latest:
                if official_sanity.check_label(actual, compact, rate) in official_sanity.PROVABLY_INVALID:
                    rate = None
            elif (compact, rate) in invalid:
                rate = None
            day = iso_day(compact)
            if day:
                per[day] = (rate, LABEL_WINDOW)
        if per:
            out[code] = per
    return out


def _baseline_row(row: dict) -> dict:
    """误差表的一行 → 对照要用的字段。对照始终是**现行算法**当天的展示值。

    这只基金的页面展示被记账台候选接管的日子(分支三的展示开关),行里的 ``est_display`` / ``diff_display``
    是候选的;现行算法那天本来要展示的值另存在 ``est_display_base`` / ``diff_display_base`` /
    ``display_source_base``。这种行把对照换回现行算法的三项并标 ``display_taken_over``;
    接管了却没留下现行算法的值的,不给 ``diff_display``,样本按没有对照记诊断。
    """
    base = {key: row[key] for key in _BASELINE_FIELDS if key in row}
    # 展示身份、来源标签、来源证据任一项表明接管过,就按接管处理(来源证据缺损、公式版本已不被认可时,
    # 行里可能只剩身份和标签):候选自己的展示误差绝不能充当现行算法的对照。
    if not champion_model.claims_takeover(row):
        return base
    base["display_taken_over"] = True
    for key in ("est_display", "diff_display", "display_source"):
        base.pop(key, None)
    base_source = row.get("display_source_base")
    if (
        models.finite(row.get("diff_display_base")) is not None
        and isinstance(base_source, str) and base_source
        and not champion_model.is_champion_source(base_source)
    ):
        base["est_display"] = row.get("est_display_base")
        base["diff_display"] = row["diff_display_base"]
        base["display_source"] = row.get("display_source_base", "")
    return base


def baselines(cache: dict) -> dict:
    """估值缓存 → ``{代码: {净值日: 现行算法当日的配对行(只取对照要用的字段)}}``。"""
    out = {}
    for code, entry in _entries(cache):
        per, dropped = {}, set()
        history = entry.get("error_history")
        for row in history if isinstance(history, list) else ():
            if not isinstance(row, dict):
                continue
            day = iso_day(row.get("date"))
            if not day or day in dropped:
                continue
            if day in per:
                per.pop(day)
                dropped.add(day)
                continue
            per[day] = {**_baseline_row(row), **universe.registration(code, entry)}
        if per:
            out[code] = per
    return out


def _same_observation(last, rate) -> bool:
    if last is None:
        return False
    if last[0] is None or rate is None:
        return last[0] is None and rate is None
    return abs(last[0] - rate) <= _EQ_TOL


def observe(latest: dict, nav_history: dict, codes, observed: dict) -> tuple[list, dict]:
    """把最新官方观察并进净值历史 → ``(新观察与修订的行, 更新后的历史)``。只处理 ``codes`` 里的基金。

    行 = ``[代码, 净值日, 涨跌幅或 None, 来源, 旧值或 None]``。记不记一行,看的是账本里上一次对这个
    净值日的观察(``observed``:``(代码, 净值日) → (涨跌幅或 None, 来源)``),不是训练历史里有没有这个值:
    第一次见到就记(哪怕是「已出现但不可用」),与上次观察不同也记。旧值是上次观察到的值;从没观察过时,
    训练历史里已有一个不同的值(回填来的)就把它当旧值。

    训练历史始终跟最新官方值走:不可用的日子拿掉。
    """
    updated = {code: dict(rows) for code, rows in nav_history.items()}
    rows = []
    for code in sorted(set(codes) & set(latest)):
        series = updated.setdefault(code, {})
        if is_mutual(code) and latest[code]:
            # 先回放留存的观察，覆盖账本追加后、历史保存前崩溃，且重启时该日已经出窗的情况。
            days = latest[code]
            first, last = min(days), max(days)
            for (fund, day), (value, _source) in observed.items():
                if fund != code or day in days:
                    continue
                if value is None:
                    series.pop(day, None)
                else:
                    series[day] = value
            for missing in sorted(set(series).difference(days)):
                if first < missing < last:
                    previous = observed.get((code, missing))
                    old = series.pop(missing, None)
                    # 观察已追加、训练历史尚未保存时崩溃，重跑只修历史，不能重复追加撤回。
                    if not _same_observation(previous, None):
                        rows.append([code, missing, None, LABEL_WINDOW, previous[0] if previous else old])
        for day in sorted(latest[code]):
            rate, source = latest[code][day]
            last = observed.get((code, day))
            known = models.finite(series.get(day))
            if not _same_observation(last, rate):
                if last is not None:
                    old = last[0]
                elif known is not None and (rate is None or abs(known - rate) > _EQ_TOL):
                    old = known
                else:
                    old = None
                rows.append([code, day, rate, source, old])
            if rate is None:
                series.pop(day, None)
            else:
                series[day] = rate
        if not series:
            updated.pop(code)
    return rows, updated


def base_check(anchor_input: str, quote, etf_prev_nav) -> str:
    """参考净值的基期核对:行内最新净值是否等于 ETF 前一日的官方单位净值。"""
    if anchor_input != "iopv":
        return "not_applicable"
    ref = models.finite(quote.get("ref_nav")) if isinstance(quote, dict) else None
    official = models.finite(etf_prev_nav)
    if ref is None or official is None:
        return "unavailable"
    return "ok" if abs(ref - official) <= BASE_CHECK_TOL else "mismatch"


def build_pair(prediction: dict, *, official: float, label_source: str, current, first_seen: str,
               baseline, check: str, expired: bool, exclusions=None) -> dict:
    """一条逐基金预测记录 + 官方值 → 配对记录的正文。

    ``prediction`` 是记录层里的整条 ``fund_prediction``(含 seq / ts / body);``official`` 与
    ``label_source`` 是配对用的官方值及其来源;``current`` 是此刻最新的官方观察(涨跌幅或 None,
    没有观察传 ``official`` 本身);``first_seen`` 是本系统首次见到这个净值的时间;``expired`` 表示
    配对发生在期限之后;``exclusions`` 是调用方另外给的 ``{候选: 排除原因}``(例如它用到的因子在采样之后才
    出现公司行动),这些候选的误差照记、但不算可用。
    """
    body = prediction["body"]
    reasons = list(body.get("reasons") or [])
    if body.get("status") != "eligible" and not reasons:
        reasons.append("prediction_diagnostic")
    if label_source != LABEL_PAIRED:
        reasons.append("label_not_from_pairing_chain")
    if current is None or abs(current - official) > _EQ_TOL:
        reasons.append("label_revised")
    if expired:
        reasons.append("paired_after_expiry")
    base = None
    if isinstance(baseline, dict) and models.finite(baseline.get("diff_display")) is not None:
        base = dict(baseline)
        if is_mutual(body["code"]):
            registration = (body.get("facts") or {}).get("mutual_registration")
            if not registration or registration != base.get("mutual_registration"):
                reasons.append("mutual_registration_changed")
    else:
        reasons.append("no_baseline")
    if not first_seen:
        reasons.append("official_first_seen_unknown")       # 这个净值从没经过净值观察(官方窗口里没见过)
    elif first_seen <= prediction["ts"]:
        reasons.append("official_seen_before_freeze")
    errors, excluded = {}, {}
    for name, rate in sorted((body.get("preds") or {}).items()):
        value = models.finite(rate)
        if value is None:
            excluded[name] = "bad_rate"
            continue
        errors[name] = round(value - official, contract.RATE_DIGITS)
        spec = contract.CANDIDATE_BY_NAME.get(name)
        if spec is not None and spec.family == "tracking" and check in ("mismatch", "unavailable"):
            excluded[name] = f"base_check_{check}"
        if isinstance(exclusions, dict) and name in exclusions:
            excluded[name] = str(exclusions[name])
    return {
        "schema": contract.RECORD_SCHEMA,
        "code": body["code"],
        "date": body["date"],
        "prediction_seq": prediction["seq"],
        "frozen_at": prediction["ts"],
        "status": "eligible" if not reasons else "diagnostic",
        "reasons": reasons,
        "official": official,
        "label_source": label_source,
        "official_first_seen": first_seen,
        "baseline": base,
        "base_check": check,
        "errors": errors,
        "excluded": excluded,
    }


def expired(prediction_date: str, today: date) -> bool:
    day = iso_day(prediction_date)
    return bool(day) and (today - date.fromisoformat(day)).days > PENDING_EXPIRE_DAYS
