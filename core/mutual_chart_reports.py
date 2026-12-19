"""只补互认走势图的分派事实，不写实时证据、持有收益或收益账本。

只认目录全名、份额代码、年报及分派类别均能对上的人民币每份税前分派与除息日。
不把登记日、派发日、税后金额或四舍五入的累计净值差反推成现金分红。
"""
from __future__ import annotations

import logging
import re
import time
from datetime import date
from decimal import Decimal

from core import config, hk_mutual as hk

logger = logging.getLogger(__name__)
_LIST = "https://stock.finance.sina.com.cn/fundInfo/api/openapi.php/CaihuiFundInfoService.getFinfo"
_REPORT = "https://vip.stock.finance.sina.com.cn/fund/go.php/vAkFundInfo_JJGKXX/q/{}.phtml"
_TTL = 7 * 86400
# 同一年度报告可能包含多种币种、对冲类别、同一类别的上年数据。只接受明确标出的整行。
_PAYMENT = re.compile(
    r"-离岸人民币([0-9]{1,6}(?:\.[0-9]{1,10})?)/基金份额,计[0-9,.]+基金份额,于除息日"
    r"([0-9]{4})年([0-9]{1,2})月([0-9]{1,2})日[0-9,.]*"
)


def _compact(text):
    return "".join(text.split()).translate(str.maketrans("（），－", "(),-"))


def _parse(text, code, name, year):
    """仅支持可唯一定位的分派历史表。不同格式或表格不完整时宁可继续待核。"""
    title = re.search(r"<title>([^<]+)</title>", text)
    if not title:
        return {}
    share = re.search(r"(?<![A-Za-z])([A-Z]人民币(?:\((?:非)?对冲\))?分派)\(" + re.escape(code) + r"\)_",
                      _compact(title[1]))
    if not share:
        return {}
    lines = [_compact(line) for line in re.split(r"<br\s*/?>", text)]
    headings = [i for i, line in enumerate(lines) if line == "分派历史"]
    if len(headings) != 1:
        return {}
    lines = lines[headings[0] + 1:]
    if not lines or not re.match(re.escape(_compact(name)) + rf"(?:截至|在){year}(?:年|和)", lines[0]):
        return {}
    found = {}
    for i, heading in enumerate(lines):
        if heading not in (share[1], "普通" + share[1]):
            continue
        for line in lines[i + 1:]:
            if not line.startswith("-离岸人民币"):
                break
            match = _PAYMENT.fullmatch(line)
            if not match:
                return {}
            amount, y, m, d = match.groups()
            if int(y) != year:
                continue
            day = date(year, int(m), int(d)).isoformat()
            if day in found or Decimal(amount) <= 0:
                return {}
            found[day] = hk._amount(amount)
    return found


def _fetch(session, row, year, deadline):
    # 只使用固定 HTTPS 地址；公告列表仅提供数字编号，绝不跳转到正文里的链接。
    code, name = row["FCODE"], row["FULLNAME"]
    response = session.get(
        _LIST, params={"symbol": code, "type": 0, "page": 1, "num": 40,
                       "datefrom": f"{year + 1}-01-01", "dateto": f"{year + 1}-12-31"},
        headers=hk._HEADERS, timeout=3, allow_redirects=False,
    )
    if response.status_code != 200 or len(response.content) > 256 * 1024:
        raise ValueError("公告目录不可用")
    result = response.json()["result"]
    page = result["data"]
    status = result["status"]["code"]
    if (isinstance(status, bool) or status not in (0, "0") or not isinstance(page["data"], list)
            or str(len(page["data"])) != str(page["total_num"])):
        raise ValueError("公告目录不完整")
    titles = {_compact(name) + sep + str(year) + "年度报告" for sep in ("", "-")}
    matches = [str(item["id"]) for item in page["data"] if item.get("gglx") == "基金年度报告"
               and _compact(item["title"]) in titles]
    if len(matches) != 1 or not re.fullmatch(r"[0-9]{1,12}", matches[0]):
        return None, {}
    if time.monotonic() >= deadline:
        raise ValueError("本批时间不足")
    response = session.get(_REPORT.format(matches[0]), headers=hk._HEADERS, timeout=3, allow_redirects=False)
    if response.status_code != 200 or len(response.content) > 2 * 1024 * 1024:
        raise ValueError("年报不可用")
    text = response.content.decode("gb18030")
    if not any(_compact(title) in titles for title in re.findall(r"<td>([^<>]+)</td>", text)):
        return None, {}
    return matches[0], _parse(text, code, name, year)


def payments(session, row, year, deadline, progress):
    """按份额和年度复用已核记录，失败短暂退避。只保存日期、金额、公告编号和身份。"""
    name = row.get("FULLNAME")
    if not isinstance(name, str) or not name.strip() or year >= hk.today_bjt().year:
        return {}
    code = row["FCODE"]
    path = config.DATA_DIR / "hk_mutual" / f"{code}.chart-report.{year}.json"
    identity = dict(code=code, key=row["HKFCODE"], name=name, year=year)
    try:
        with config.state_file_lock(path):
            snap = hk._snapshot(path)
            now = time.time()
            if all(snap.get(k) == v for k, v in identity.items()):
                if snap.get("failed") and now - snap["ts"] < hk._RETRY_SECONDS:
                    return {}
                if now - snap["ts"] < _TTL and isinstance(snap.get("payments"), dict):
                    if not snap["payments"]:
                        return {}
                    if re.fullmatch(r"[0-9]{1,12}", str(snap.get("report"))):
                        return {hk._day(day): hk._amount(amount) for day, amount in snap["payments"].items()
                                if date.fromisoformat(day).year == year and Decimal(amount) > 0}
            if time.monotonic() >= deadline or progress["reports"] >= 2:
                progress["remaining"] += 1
                return {}
            progress["reports"] += 1
            # 只锁年度分片的预约与提交，外部取数期间其它请求直接保留断点。
            config.save_json_file(path, {**identity, "ts": now, "failed": True}, mode=0o600)
        report, values = _fetch(session, row, year, deadline)
        with config.state_file_lock(path):
            latest = hk._snapshot(path)
            if latest.get("ts") != now or latest.get("key") != row["HKFCODE"]:
                return {}
            config.save_json_file(path, {**identity, "ts": now, "report": report, "payments": values}, mode=0o600)
        return values
    except (*hk._ERRORS, KeyError, AttributeError, TypeError):
        logger.warning("互认走势年报核验暂不可用 %s %s", code, year)
        return {}
