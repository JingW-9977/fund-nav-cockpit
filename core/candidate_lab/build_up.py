"""建仓期内的净值不进训练(v1.15.2,统一估值系统分支三;方案 4.1,合同 6.5)。

方案:建仓期内学到的系数和权重只在建仓期内用,转为正常后重新起算。记账台的做法:

- 训练看到的净值历史把「建仓期结束之前」的日子拿掉(``masked_nav``),落盘的净值历史不改;
- 上一份参数若是用含建仓期的窗口学出来的(它的训练窗口第一天早于建仓期结束日),不拿来当今晚的起点
  (``clean_previous``)——否则组合型会从建仓期的权重接着一步步挪。

建仓期结束日来自正式分类(``data/valuation_profile.json`` 里的募集结束日 + 90 个自然日),由脚本读出来传进来;
分类文件不存在、读不懂时什么都不遮,与没有这个功能时完全相同。成立很久的基金,被遮掉的日子早已滚出训练窗口,
没有任何影响。候选的公式版本、训练窗口长度、合同摘要都不变,已经记下的预测与配对不改写。
"""
from __future__ import annotations


def _floor(floors, code) -> str:
    value = floors.get(code) if isinstance(floors, dict) else None
    return value if isinstance(value, str) and len(value) == 10 else ""


def masked_nav(nav_history: dict, floors) -> dict:
    """训练用的净值历史:每只基金建仓期结束之前的日子拿掉。没有可遮的就原样返回传入的对象。"""
    out, changed = {}, False
    for code, rows in nav_history.items():
        floor = _floor(floors, code)
        if floor and isinstance(rows, dict) and any(day < floor for day in rows):
            out[code] = {day: rate for day, rate in rows.items() if day >= floor}
            changed = True
        else:
            out[code] = rows
    return out if changed else nav_history


def _stale(entry, floor: str) -> bool:
    first = entry.get("first") if isinstance(entry, dict) else None
    return isinstance(first, str) and first < floor


def clean_previous(previous, floors):
    """上一份快照里,训练窗口含建仓期数据的那些参数(与拒发记录)不当今晚的起点。没有要去掉的就原样返回。"""
    if not isinstance(previous, dict) or not isinstance(floors, dict) or not floors:
        return previous
    out, changed = dict(previous), False
    for key in ("funds", "rejected"):
        table = previous.get(key)
        if not isinstance(table, dict):
            continue
        cleaned = {}
        for code, entries in table.items():
            floor = _floor(floors, code)
            if floor and isinstance(entries, dict) and any(_stale(item, floor) for item in entries.values()):
                entries = {name: item for name, item in entries.items() if not _stale(item, floor)}
                changed = True
            cleaned[code] = entries
        out[key] = cleaned
    return out if changed else previous


def summary(nav_history: dict, floors) -> dict:
    """这一晚遮掉了多少:``{"funds": 有日子被遮掉的基金数, "rows": 被遮掉的净值日数}``。"""
    funds = rows = 0
    for code, series in nav_history.items():
        floor = _floor(floors, code)
        if not floor or not isinstance(series, dict):
            continue
        hidden = sum(1 for day in series if day < floor)
        funds += hidden > 0
        rows += hidden
    return {"funds": funds, "rows": rows}
