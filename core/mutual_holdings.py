"""人民币互认基金月度投资组合。报告期来自本份额的披露页，明细逐行核香港编号。"""
from __future__ import annotations

import logging
import re
from decimal import Decimal

import requests

from core import hk_mutual
from core.mutual_identity import _day, is_mutual

logger = logging.getLogger(__name__)
_PORTFOLIO = "https://overseas.1234567.com.cn/f10/FundTZZH/"
_PERIOD = re.compile(
    r"""<select\b[^>]*\bid\s*=\s*["']compareTargetSel["'][^>]*>(.*?)</select\s*>""", re.I | re.S,
)
_OPTION = re.compile(r"""<option\b[^>]*\bvalue\s*=\s*["']([0-9]{4}-[0-9]{2}-[0-9]{2})["']""", re.I)


def _last_period(session, code):
    res = session.get(_PORTFOLIO + code, headers=hk_mutual._HEADERS, timeout=5, allow_redirects=False)
    if res.status_code != 200 or len(res.content) > 1024 * 1024:
        raise ValueError("月度披露页不可用")
    select = _PERIOD.search(res.content.decode("utf-8", errors="replace"))
    options = _OPTION.findall(select.group(1)) if select else []
    if not options:
        raise ValueError("未找到持仓报告期")
    return _day(max(options))


def _monthly_batch(items, total, key, day):
    if len(items) != min(10, total) or not items:
        raise ValueError("持仓批次不完整")
    stocks = []
    names = set()
    for item in items:
        if not isinstance(item, dict) or item.get("HKFCODE") != key or item.get("ENDDATE") != day:
            raise ValueError("持仓与份额或报告期不符")
        name = item.get("ITEMNAME")
        pct = str(item.get("PCTNV", ""))
        if (not isinstance(name, str) or not name.strip() or len(name) > 160
                or re.search(r"[<>\x00-\x1f]", name) or not re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,12})?", pct)
                or not 0 < Decimal(pct) <= 100):
            continue
        name = name.strip()
        if name.casefold() in names:
            raise ValueError("持仓名称重复，无法确认证券身份")
        names.add(name.casefold())
        # 月报只有名称、权重，不能猜股票代码、交易所、日涨幅或较上月变动。
        stocks.append(dict(code="", name=name, industry="", position_pct=float(Decimal(pct)),
                           change=None, change_type="", newtexch="--", texch="--"))
    return dict(stocks=stocks, report_date=day, source_count=len(items), parsed_count=len(stocks),
                fetch_status="ok", exchange_meta_missing=True)


def monthly_holdings(session, code):
    """返回最近披露的前十项。响应不完整或身份不明时不回退到普通基金接口。"""
    if not is_mutual(code) or code != code.strip():
        return None
    try:
        row = hk_mutual.catalog(session).get(code)
        if not row:
            return None
        key = row["HKFCODE"]
        day = _last_period(session, code)
        items, total = hk_mutual._fetch(session, dict(m="MethodJJZH", action=1, hkfcode=key,
                                                     date=day, pageindex=0, pagesize=10))
        return _monthly_batch(items, total, key, day)
    except (requests.RequestException, ValueError, OSError, ArithmeticError, RuntimeError) as exc:
        logger.warning("互认份额 %s 月度持仓暂不可用 (%s)", code, type(exc).__name__)
        return None
