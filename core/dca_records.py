"""定投自动记账的核对与更正(v1.15.3,11-10 审查 P2「有净值被视为实际扣款」)。

定投对账脚本只按「当天有官方净值」(境内)或「A 股交易日」(海外预判)记账,公布净值证明不了那天真的扣了款
(暂停申购、券商扣款失败、用户停了定投)。这里给每一笔定投自动记下的记录加两个人工动作:

- **核对无误**:与券商流水对过,标 `dca_checked`(核对日期)。没标的就是「待核对」。
- **撤销这笔**:那天实际没扣款时更正 ——
  · 还没结算的预判在途(`pending_buys` / `failed_pending_buys` 里 `src=dca_prediction`)直接删掉,份额与成本本来就没动;
  · 已经记进持仓的买入(`history` 里 `src` 是 `dca` 或 `dca_prediction`)只在它是这只基金**最新一笔已结算交易**、
    之后没有卖出(含在途 / 结算失败的卖出)时允许撤销:删掉这条流水,并把它当初加上的份额与成本减回去。
    之后已有别的交易时,金额已经和后面的交易摊在一起,不能精确倒推,拒绝并提示用「调整持仓」更正。

纯函数、零 IO;调用方持用户锁读改写 funds.json。撤销掉的日期(成交日与顺延前的原定扣款日)记进行级 `dca_voided`(只清理游标已越过且没有更早在途预判的日期),定投对账把它
当作已占用(`scripts/dca_reconcile.py::_occupied_dates`),不会因为游标还没越过(如同只基金另一笔入队失败、游标保留)
而把这天重新补记。收益日历已固化的日子不改写(固化账本的更正规则另议)。

撤销前**严格校验**(Review R1):相关容器不是列表、流水里有不是对象或日期读不出的条目、有旧单值在途卖出、费率 / 份额 /
净值 / 金额读不出或越界 —— 证明不了「之后没有卖出」或「减回的数可靠」,一律整体拒绝。
"""
from __future__ import annotations

from decimal import Decimal

from core import cost_order
from core.fund_sanitizer import rows_of
from core.funds_schema import container_entries
from core.money import contract_decimal, holding_total_cost, stored_decimal
from core.mutual_identity import is_mutual
from core.pending_projection import BUY_ORIGIN_DCA_PREDICTION
from core.timeutil import parse_ymd, today_bjt

DCA_HISTORY_SOURCES = frozenset({"dca", BUY_ORIGIN_DCA_PREDICTION})
CHECKED_KEY = "dca_checked"
VOIDED_KEY = "dca_voided"
_PENDING_FIELDS = ("pending_buys", "failed_pending_buys")
_STRICT_FIELDS = ("history", "pending_sells", "failed_pending", "pending_buys", "failed_pending_buys")


class DcaRecordError(ValueError):
    """这笔不能按要求处理;`status` 是建议的 HTTP 状态码。"""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def _day(value) -> str | None:
    parsed = parse_ymd(value)
    return parsed.isoformat() if parsed is not None else None


def _src(row):
    # 来源字段可能是任意 JSON 值(列表 / 对象不能拿去做集合判断):只认字符串
    src = row.get("src") if isinstance(row, dict) else None
    return src if isinstance(src, str) else None


def is_dca_history_row(row) -> bool:
    return isinstance(row, dict) and row.get("type") == "buy" and _src(row) in DCA_HISTORY_SOURCES


def is_dca_pending_row(row) -> bool:
    return isinstance(row, dict) and _src(row) == BUY_ORIGIN_DCA_PREDICTION


def dca_status(row) -> str | None:
    """交易记录投影用:定投自动记账的行给 `checked` / `unchecked`,其它行 None。"""
    if not (is_dca_history_row(row) or is_dca_pending_row(row)):
        return None
    return "checked" if isinstance(row.get(CHECKED_KEY), str) and row.get(CHECKED_KEY) else "unchecked"


def scheduled_day(item, row, field):
    """核对、撤销和防重认原定扣款日，缺日更正后的实际成交日可以与另一笔排期重合。"""
    if is_mutual(item.get("code")) and "mutual_original_date" in row:
        return _day(row["mutual_original_date"])
    return _day(row.get(field))


def _matches(item, day: str):
    """`[(容器字段, 条目)]`:这一天定投自动记下的全部记录(已结算流水 + 预判在途 / 失败归档)。"""
    out = [("history", row) for row in rows_of(item, "history")
           if is_dca_history_row(row) and scheduled_day(item, row, "date") == day]
    for field in _PENDING_FIELDS:
        out.extend((field, row) for row in rows_of(item, field)
                   if is_dca_pending_row(row) and scheduled_day(item, row, "buy_date") == day)
    return out


def voided_days(item) -> tuple[set, bool]:
    """`(撤销过的日期集合, 字段是否合法)`。字段不存在 → (空, True);显式 null、不是列表、或列表里有读不出的日期
    → (能读出的部分, False) —— 调用方据此 fail-closed(对账整只跳过、撤销整体拒绝),不把读不懂的当成「没有」。"""
    if not isinstance(item, dict) or VOIDED_KEY not in item:
        return set(), True
    raw = item[VOIDED_KEY]
    if not isinstance(raw, list):
        return set(), False
    days = {_day(v) for v in raw}
    ok = None not in days
    days.discard(None)
    return days, ok


def excluded_days(item) -> tuple[set, bool]:
    """自动定投不能再次记入的日期。手工申购独立，不受这张表影响。"""
    days, ok = voided_days(item)
    accounted = item.get("dca_accounted", [])
    if not isinstance(accounted, list):
        return days, False
    for value in accounted:
        day = _day(value)
        if day is None:
            return days, False
        days.add(day)
    return days, ok


def _earliest_prediction(item):
    """失败归档也可能重新入队。日期或容器读不出时保留全部撤销证据。"""
    earliest = None
    for field in _PENDING_FIELDS:
        entries, ok = container_entries(item, field)
        if not ok:
            return ""
        for entry in entries:
            if not isinstance(entry, dict):
                return ""
            if is_dca_pending_row(entry):
                day = scheduled_day(item, entry, "buy_date")
                if day is None:
                    return ""
                earliest = min(earliest, day) if earliest else day
    return earliest


def _valid_cursor(item, today: str):
    """定投游标(与对账 `normalized_cursor` 同判据):读得出且不在未来才算有效;否则 None。"""
    raw = item.get("dca_last")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    cursor = _day(raw)
    return cursor if cursor is not None and cursor <= today else None


def _remember_voided(item, days, today: str) -> None:
    """定投游标只约束生成新记录。较早入队的预判仍可能顺延到被撤销的净值日。"""
    existing, _ok = voided_days(item)
    merged = existing | set(days)
    cursor = _valid_cursor(item, today)
    if cursor is not None:
        floor = _earliest_prediction(item)
        merged = {d for d in merged if d > cursor or (floor is not None and d >= floor)}
    item[VOIDED_KEY] = sorted(merged)


def mark_checked(item, day, today: str) -> int:
    """把这一天的定投记录标为已核对,返回标了几条;没有这一天的定投记录抛 404。"""
    target = _day(day)
    if target is None:
        raise DcaRecordError("日期格式不对", 400)
    rows = _matches(item, target)
    if not rows:
        raise DcaRecordError(f"{target} 没有定投自动记下的记录", 404)
    for _field, row in rows:
        row[CHECKED_KEY] = today
    return len(rows)


def _require_readable(item) -> list:
    """撤销已结算买入前的严格校验;返回原样的 history 条目。读不懂就拒绝,不把它当「没有」。"""
    for field in _STRICT_FIELDS:
        if not container_entries(item, field)[1]:
            raise DcaRecordError(f"{field} 不是列表(数据读不懂),不能自动撤销;请用「调整持仓」更正")
    if item.get("pending_sell") is not None:
        raise DcaRecordError("有旧格式的在途卖出,不能自动撤销;请用「调整持仓」更正")
    history = container_entries(item, "history")[0]
    for row in history:
        if not isinstance(row, dict) or _day(row.get("date")) is None:
            raise DcaRecordError("交易流水里有读不懂的条目或日期,不能自动撤销;请用「调整持仓」更正")
    return history


def _fee(raw):
    """费率严格解析:走 `stored_decimal(…, "fee_rate")`,能认出加载器把非法值兜成的 DirtyDecimal(0)(Review R2),
    布尔、非数字、非有限、超出 [0, 1] 都返回 None。"""
    if raw is None or isinstance(raw, bool):
        return None
    value, _why = stored_decimal(raw, "fee_rate")
    return value


_FEN = Decimal("0.01")
_HALF_SHARE = Decimal("0.005")


def _cost_added(row):
    """这笔买入当初加到总成本上的金额 → `(份额, 金额, 金额最多可能差多少)`;读不出时金额为 None。

    - `src=dca`(境内即时落账,buy_fund 按 `份额 × 净值 × (1 + 费率)` 加):同式精确,误差 0;
    - 有 `amount`(v1.15.3 起定投预判结算时记下的扣款总额,结算就是按它加的):精确,误差 0;
    - 旧的定投预判流水没记 `amount`:结算当初加的是扣款总额,而份额是「(扣款 − 申购费) ÷ 净值」四舍五入到 0.01 份、
      申购费四舍五入到分,按份额倒推最多差 `0.005 × 净值 × (1 + 费率) + 0.01`(Review R2:容差按实际舍入推出来)。"""
    shares, _why = stored_decimal(row.get("shares"), "shares")
    if shares is None or shares <= 0:
        return None, None, None
    if row.get("amount") is not None:
        amount, _why = stored_decimal(row.get("amount"), "amount")
        return shares, (amount if amount is not None and amount > 0 else None), Decimal("0")
    nav, _why = stored_decimal(row.get("nav"), "nav")
    fee = _fee(row.get("fee_rate"))
    if nav is None or nav <= 0 or fee is None:
        return shares, None, None
    added = shares * nav * (Decimal("1") + fee)
    slack = Decimal("0") if _src(row) == "dca" else _HALF_SHARE * nav * (Decimal("1") + fee) + _FEN
    return shares, added, slack


def void(item, day, today: str | None = None) -> dict:
    """撤销这一天定投自动记下的记录(见模块说明)。返回 `{"kind", "removed", "shares", "cost"}`。

    在途预判与已结算流水同一天同时存在时一并处理;任何一条不满足条件都整体拒绝,不做半截。"""
    target = _day(day)
    if target is None:
        raise DcaRecordError("日期格式不对", 400)
    rows = _matches(item, target)
    if not rows:
        raise DcaRecordError(f"{target} 没有定投自动记下的记录", 404)
    settled = [row for field, row in rows if field == "history"]
    pending = [(field, row) for field, row in rows if field != "history"]
    if cost_order.review_invalid(item):
        raise DcaRecordError("成本核对记录异常，不能自动撤销")
    # 撤销记录本身读不懂(显式 null / 不是列表 / 有坏日期)时,任何修改之前整体拒绝(Review R2),不覆盖它
    if not voided_days(item)[1]:
        raise DcaRecordError("撤销记录 dca_voided 读不懂,不能自动撤销;需先人工修好该字段")
    # 要记下的日子:成交日,以及顺延结算的原定扣款日(Review R2:游标可能停在原定日之前,只记成交日会把原定日重新补回)
    void_days = {target}
    for row in settled:
        raw_applied = row.get("applied_date")
        if raw_applied in (None, ""):
            continue
        applied = _day(raw_applied)
        if applied is None:
            # Review R3:有顺延标记却读不出原定扣款日,记不全撤销日期 → 对账可能把原定日补回,整体拒绝
            raise DcaRecordError("这笔流水的原定扣款日读不懂,不能自动撤销;请用「调整持仓」更正")
        void_days.add(applied)
    shares_back = Decimal("0")
    cost_back = Decimal("0")
    slack = Decimal("0")
    if settled:
        history = _require_readable(item)
        # 成本顺序依据实际成交日，原排期只负责定位记录及防止重复扣款。
        trade_day = min(_day(row["date"]) for row in settled)
        if (any(not isinstance(entry, dict) for field in ("pending_sells", "failed_pending")
                for entry in container_entries(item, field)[0])
                or not cost_order.may_reverse(item, history, settled, trade_day)):
            raise DcaRecordError("这笔之后或同一天还有别的交易、已有卖出或成本待核对，不能直接撤销；请用「调整持仓」更正")
        for row in settled:
            shares, added, row_slack = _cost_added(row)
            if shares is None or added is None:
                raise DcaRecordError("这笔流水的份额、净值、费率或金额读不懂,不能自动倒推;请用「调整持仓」更正")
            shares_back += shares
            cost_back += added
            slack += row_slack
        current_shares, why = stored_decimal(item.get("shares"), "holding_shares")
        total_cost, total_why = holding_total_cost(item)
        if current_shares is None or total_cost is None:
            raise DcaRecordError(f"当前持仓份额或总成本{why or total_why},不能自动倒推;请用「调整持仓」更正")
        new_shares = current_shares - shares_back
        new_total = total_cost - cost_back
        # 减到零份额时剩下的成本只能是倒推的舍入差:精确路径(境内即时落账 / 记了扣款金额)只容总成本自身的
        # 量化误差(1 分),旧流水按实际舍入推出的上限(见 _cost_added);超过就说明之后手动改过持仓,拒绝。
        zero_tolerance = slack + _FEN
        if new_shares < 0 or (new_shares == 0 and abs(new_total) > zero_tolerance) \
                or (new_shares > 0 and new_total <= 0):
            raise DcaRecordError("倒推后的份额或成本对不上(之后可能手动调整过持仓),请用「调整持仓」更正")
        if new_shares == 0:
            new_total = Decimal("0")
        new_total_q, why = contract_decimal(new_total, "total_cost", preserve_nonzero=True)
        new_cost_q, cost_why = contract_decimal(
            new_total / new_shares if new_shares > 0 else Decimal("0"), "cost")
        if new_total_q is None or new_cost_q is None:
            raise DcaRecordError(f"倒推后的成本{why or cost_why},请用「调整持仓」更正")
        item["shares"] = new_shares
        item["total_cost"] = new_total_q
        item["cost"] = new_cost_q
        item["history"] = [row for row in item["history"] if not any(row is s for s in settled)]
    for field, row in pending:
        item[field] = [r for r in item[field] if r is not row]
    _remember_voided(item, void_days, today or today_bjt().isoformat())
    kind = "settled" if settled and not pending else "pending" if pending and not settled else "both"
    return {"kind": kind, "removed": len(rows), "shares": shares_back, "cost": cost_back}
