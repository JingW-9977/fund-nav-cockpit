"""定投计划的校验(v1.14.3):对账脚本(scripts/dca_reconcile.py)与写入侧(web/services/fund_service.py)共用一份。

写入侧在改动计划时要判断「改动前的计划能不能生成买入」:能,才把它记成旧计划段留给对账脚本补完。两边判据不一致时,
写入侧放行的旧计划(如 weekly 的 day=8)会被对账脚本判非法,这一行的定投就此停摆,新计划也跟着不执行。
"""
from core.money import parse_dca_amount

FREQS = ("daily", "weekly", "monthly")


def validate(dca):
    """校验一份定投计划 → ((amount, freq, day), None) 或 (None, 原因)。daily 没有执行日,day 恒为 None。

    ★ v1.9.23 codex R19-P1#2:金额此前走宽松 `D(str(...))` —— 非法值兜成 0,planned 恒空却仍推进游标,
    这段窗口的定投**永久漏补**且无任何告警。金额判据收成单一函数 parse_dca_amount(schema 写入 / cron 执行 /
    health 诊断三处共用,R21-P1#2 → R22-P2#1)—— Dirty / 解析不出 / 非正 / 超 1e9 / 量化后不足 0.01 全部非法。
    ★ v1.9.23 codex R20-P1#2:freq / day 也要全量校验 —— freq="bogus" / weekly day=8 / monthly day=32 在
    _ideal_dates 里静默产空计划,同样会推进游标。界与 web/schemas.py 的写入契约同源:freq ∈ {daily,weekly,monthly},
    weekly day 1~7,monthly day 1~28。
    R21-P2#1:day 严格整数 —— `int(1.5)` 静默截成 1、`int(True)` 是 1,都会把非法配置悄悄当合法执行;
    经 str 中转,非整数形态一律非法。"""
    if not isinstance(dca, dict):
        return None, "定投计划不是对象"
    raw_amount = dca.get("amount")
    amount, why = parse_dca_amount(raw_amount)
    if amount is None:
        return None, f"定投金额{why}({raw_amount!r})"
    freq = dca.get("freq")
    day = dca.get("day")
    if freq not in FREQS:
        return None, f"定投频率非法({freq!r})"
    if freq == "daily":
        return (amount, freq, None), None
    lo, hi = (1, 7) if freq == "weekly" else (1, 28)
    try:
        day_i = None if day is None else int(str(day).strip())
    except (TypeError, ValueError):
        day_i = None
    if day_i is None or not (lo <= day_i <= hi):
        return None, f"{freq} 计划执行日 day 非法或缺失({day!r},须 {lo}~{hi})"
    return (amount, freq, day_i), None
