"""人民币汇率中间价:两个官方来源的解析与核对。纯函数,不做网络与文件 IO。

基金合同的估值口径是「估值日人民银行或其授权机构公布的人民币汇率中间价」。主来源是中国外汇交易中心
(CFETS)的历史中间价接口,第二来源是国家外汇管理局(SAFE)的人民币汇率中间价查询页;两边都取到时
逐值核对,对不上这条汇率腿当天不可用。只取美元和港元两个币种:海外因子只有这两种计价货币。
"""
from __future__ import annotations

import html
import re
from datetime import date
from decimal import Decimal, InvalidOperation

CFETS_URL = "https://www.chinamoney.com.cn/ags/ms/cm-u-bk-ccpr/CcprHisNew"
CFETS_REFERER = "https://www.chinamoney.com.cn/chinese/bkccpr/"
SAFE_URL = "https://www.safe.gov.cn/AppStructured/hlw/RMBQuery.do"
CURRENCIES = ("USD", "HKD")
SOURCE_CFETS = "cfets"
CHECK_OK = "safe_ok"                    # 第二来源把用到的每个值都核到了,逐值一致
CHECK_PARTIAL = "safe_partial"          # 第二来源只核到一部分值:核到的都一致,没核到的按单来源
CHECK_UNAVAILABLE = "safe_unavailable"  # 第二来源没取到:单来源,照常可用并标注
CHECK_MISMATCH = "safe_mismatch"        # 两个来源对不上:不可用

_CFETS_LABELS = {"USD/CNY": "USD", "HKD/CNY": "HKD"}
# SAFE 的报价是「100 外币 = 多少人民币」。
_SAFE_COLUMNS = {"美元": "USD", "港元": "HKD"}
_SAFE_UNIT = Decimal("100")
CFETS_MAX_SPAN_DAYS = 100


def _decimal(value):
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() and number > 0 else None


def _iso(value) -> str:
    try:
        return date.fromisoformat(str(value or "").strip()).isoformat()
    except ValueError:
        return ""


def cfets_form(start: date, end: date) -> dict:
    """CFETS 历史中间价的查询表单;一次最多 ``CFETS_MAX_SPAN_DAYS`` 天(超过会分页)。"""
    if (end - start).days >= CFETS_MAX_SPAN_DAYS or end < start:
        raise ValueError("CFETS 查询区间不合法")
    return {"startDate": start.isoformat(), "endDate": end.isoformat(), "currency": "", "pageNum": "1", "pageSize": "100"}


def safe_form(start: date, end: date) -> dict:
    return {"startDate": start.isoformat(), "endDate": end.isoformat(), "queryYN": "true"}


def parse_cfets(payload) -> dict:
    """CFETS 响应 → ``{日期: {币种: Decimal(每 1 外币折人民币)}}``。结构不对抛 ValueError。"""
    if not isinstance(payload, dict):
        raise ValueError("CFETS 响应不是对象")
    head = payload.get("head")
    if not isinstance(head, dict) or str(head.get("rep_code", "")) != "200":
        raise ValueError("CFETS 响应码不是 200")
    data = payload.get("data")
    labels = data.get("head") if isinstance(data, dict) else None
    if not isinstance(labels, list) or not all(isinstance(label, str) for label in labels):
        raise ValueError("CFETS 缺币种表头")
    page_total = data.get("pageTotal", 1)
    if isinstance(page_total, int) and page_total > 1:
        raise ValueError("CFETS 结果超过一页")
    index = {labels.index(label): currency for label, currency in _CFETS_LABELS.items() if label in labels}
    if len(index) != len(_CFETS_LABELS):
        raise ValueError("CFETS 表头里没有美元或港元")
    records = payload.get("records")
    if not isinstance(records, list):
        raise ValueError("CFETS 缺记录")
    out = {}
    for record in records:
        values = record.get("values") if isinstance(record, dict) else None
        day = _iso(record.get("date")) if isinstance(record, dict) else ""
        if not day or not isinstance(values, list) or len(values) != len(labels):
            raise ValueError("CFETS 记录结构不对")
        if day in out:
            raise ValueError(f"CFETS 重复日期 {day}")
        row = {}
        for position, currency in index.items():
            number = _decimal(values[position])
            if number is not None:
                row[currency] = number
        if row:
            out[day] = row
    return out


def parse_safe(text: str) -> dict:
    """SAFE 查询页 → ``{日期: {币种: Decimal(每 1 外币折人民币)}}``。页面结构不对抛 ValueError。"""
    start = str(text or "").find('id="InfoTable"')
    if start < 0:
        raise ValueError("SAFE 页面缺汇率表")
    end = text.find("</table>", start)
    segment = text[start:end if end > start else len(text)]
    table = []
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", segment, re.S):
        cells = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S)
        cleaned = [html.unescape(re.sub(r"<[^>]+>", "", re.sub(r"<!--.*?-->", "", cell, flags=re.S))).strip()
                   for cell in cells]
        if cleaned:
            table.append(cleaned)
    header = next((row for row in table if row and row[0] == "日期"), None)
    if header is None:
        raise ValueError("SAFE 汇率表缺表头")
    columns = {position: _SAFE_COLUMNS[name] for position, name in enumerate(header) if name in _SAFE_COLUMNS}
    if len(columns) != len(_SAFE_COLUMNS):
        raise ValueError("SAFE 表头里没有美元或港元")
    out = {}
    for cells in table:
        day = _iso(cells[0]) if cells else ""
        if not day or len(cells) != len(header):
            continue
        if day in out:
            raise ValueError(f"SAFE 重复日期 {day}")
        row = {}
        for position, currency in columns.items():
            number = _decimal(cells[position])
            if number is not None:
                row[currency] = number / _SAFE_UNIT
        if row:
            out[day] = row
    return out


def leg(cfets: dict, safe, prev_day: str, day: str) -> dict:
    """组一条汇率腿 → ``{日期, 上一净值日, 来源, rates, checked, 核对结果, compared}``。

    ``cfets`` 是主来源解析结果;``safe`` 是第二来源解析结果(没取到传 None)。每个币种分别判:
    主来源缺任何一天 → ``rates[币种] = {"problem": "mid_missing"}``;第二来源有值而与主来源不一致 →
    ``{"problem": "mid_mismatch"}``;否则 ``{"prev", "cur"}``,数值以字符串保存,原样进记录、可重放。
    ``checked[币种] = {"prev": …, "cur": …}`` 逐个值记第二来源核得怎样:``ok`` / ``mismatch`` /
    ``missing``(第二来源没有这个值)。总的核对结果只有每个用到的值都核到且一致才是 ``safe_ok``;
    核到一部分是 ``safe_partial``,一个都没核到是 ``safe_unavailable``,有对不上的是 ``safe_mismatch``。
    """
    out = {"date": day, "prev_date": prev_day, "source": SOURCE_CFETS, "rates": {}, "checked": {}}
    compared, missing, mismatched = 0, 0, False
    for currency in CURRENCIES:
        prev, cur = (cfets.get(prev_day) or {}).get(currency), (cfets.get(day) or {}).get(currency)
        if prev is None or cur is None:
            out["rates"][currency] = {"problem": "mid_missing"}
            continue
        marks = {}
        for label, when, value in (("prev", prev_day, prev), ("cur", day, cur)):
            other = (safe.get(when) or {}).get(currency) if isinstance(safe, dict) else None
            if other is None:
                marks[label] = "missing"
                missing += 1
            else:
                compared += 1
                marks[label] = "ok" if other == value else "mismatch"
        out["checked"][currency] = marks
        if "mismatch" in marks.values():
            mismatched = True
            out["rates"][currency] = {"problem": "mid_mismatch"}
        else:
            out["rates"][currency] = {"prev": str(prev), "cur": str(cur)}
    if mismatched:
        out["check"] = CHECK_MISMATCH
    elif not compared:
        out["check"] = CHECK_UNAVAILABLE
    elif missing:
        out["check"] = CHECK_PARTIAL
    else:
        out["check"] = CHECK_OK
    out["compared"] = compared
    return out


def change_pct(fx_leg, currency: str):
    """这条汇率腿上某个币种的涨跌(%):净值日中间价 / 上一净值日中间价 − 1。不可用返回 None。"""
    rates = fx_leg.get("rates") if isinstance(fx_leg, dict) else None
    row = rates.get(currency) if isinstance(rates, dict) else None
    if not isinstance(row, dict) or row.get("problem"):
        return None
    prev, cur = _decimal(row.get("prev")), _decimal(row.get("cur"))
    if prev is None or cur is None:
        return None
    return float((cur / prev - 1) * 100)
