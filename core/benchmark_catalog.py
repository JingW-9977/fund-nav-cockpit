"""基金业绩图使用的中证全收益指数目录与纯函数选择器。

这里的身份链是 ``F10 跟踪标的 -> 已解析的 domestic qt 锚 -> 中证全收益指数``。
目录只收已由中证指数官网衍生指数接口核验过的高频指数；未命中的代码可由
``DataFetcher.resolve_csi_total_return_index`` 查询同一官方接口补充。任何无法唯一确认的
情况都返回 ``None``，调用方隐藏基准，不回退到沪深300或价格指数。
"""

from __future__ import annotations

import re


_DOMESTIC_QT_RE = re.compile(r"^(?:sh|sz)(\d{6})$")
_CSI_INDEX_CODE_RE = re.compile(r"^[A-Z0-9]{6,20}$")

# 腾讯 smartbox 可能把同一跨市场指数解析成深市镜像代码；中证官网衍生指数接口使用
# 000xxx 主代码。只列已核验的镜像对，不能把所有 399xxx 机械改成 000xxx。
_CSI_PRICE_CODE_MIRRORS = {
    "399300": "000300",
    "399832": "000832",
    "399852": "000852",
    "399905": "000905",
    "399922": "000922",
}

# 由中证指数官网 get-derivative-index 逐项核验。名称保留官网中文简称；历史接口成功后
# UI 使用其 indexNameCnAll，目录名称只作为请求失败前的内部候选元数据。
_KNOWN_CSI_TOTAL_RETURN = {
    "000300": {"code": "H00300", "name": "300收益"},
    "000688": {"code": "000688CNY01", "name": "科创50(全)"},
    "000832": {"code": "000832CNY030", "name": "中证转债(全)"},
    "000852": {"code": "H00852", "name": "中证1000全收益"},
    "000905": {"code": "H00905", "name": "500收益"},
    "000922": {"code": "H00922", "name": "中红收益"},
    "000991": {"code": "H00991", "name": "全指医药全收益"},
    "399986": {"code": "H20180", "name": "银行指数全收益"},
}

_FOREIGN_CURRENCY_MARKERS = (
    "USD", "HKD", "EUR", "GBP", "AUD", "CAD", "SGD", "SEK", "JPY", "CNH",
    "美元", "港元",
)


def csi_price_code_from_qt(qt_code: object) -> str | None:
    """合法 domestic qt 代码转中证官网价格指数代码；非法输入 fail closed。"""
    if not isinstance(qt_code, str):
        return None
    match = _DOMESTIC_QT_RE.fullmatch(qt_code)
    if match is None:
        return None
    raw = match.group(1)
    return _CSI_PRICE_CODE_MIRRORS.get(raw, raw)


def known_csi_total_return_index(qt_code: object) -> dict | None:
    """返回已核验目录项的副本，防调用方改写模块级真源。"""
    price_code = csi_price_code_from_qt(qt_code)
    item = _KNOWN_CSI_TOTAL_RETURN.get(price_code or "")
    return dict(item) if item is not None else None


def _is_cny_total_return_name(name: str) -> bool:
    upper = name.upper().replace("（", "(").replace("）", ")")
    if "净收益" in name or "(净)" in name:
        return False
    if any(marker in upper for marker in _FOREIGN_CURRENCY_MARKERS):
        return False
    return "全收益" in name or "(全)" in name or name.endswith("收益")


def select_csi_total_return_index(price_code: object, derivatives: object) -> dict | None:
    """从中证官网衍生指数响应选择人民币全收益指数。

    官方接口以 ``price_code`` 建立衍生关系，因此名称只负责排除价格、净收益和外币版本。
    若存在标准 ``H + 原代码后五位`` 项优先；否则仅在候选唯一时放行，多个非标准候选
    不猜测，返回 ``None``。
    """
    if not isinstance(price_code, str) or not re.fullmatch(r"\d{6}", price_code):
        return None
    if not isinstance(derivatives, list):
        return None

    candidates: list[dict[str, str]] = []
    seen: set[str] = set()
    for row in derivatives:
        if not isinstance(row, dict):
            continue
        code = row.get("indexCode")
        name = row.get("indexNameCn")
        if not isinstance(code, str) or not _CSI_INDEX_CODE_RE.fullmatch(code):
            continue
        if not isinstance(name, str):
            continue
        name = name.strip()
        if not name or not _is_cny_total_return_name(name) or code in seen:
            continue
        seen.add(code)
        candidates.append({"code": code, "name": name})

    preferred_code = f"H{price_code[1:]}"
    preferred = [item for item in candidates if item["code"] == preferred_code]
    if len(preferred) == 1:
        return preferred[0]
    if len(candidates) == 1:
        return candidates[0]
    return None


def is_valid_csi_index_code(value: object) -> bool:
    """中证历史接口 indexCode 入参白名单（固定 host + 严格字符集）。"""
    return isinstance(value, str) and _CSI_INDEX_CODE_RE.fullmatch(value) is not None
