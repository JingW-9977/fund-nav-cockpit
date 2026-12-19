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
_EMPTY_REFRESH_TTL = 86400  # 已有分派明细但重查为空，次日再核；网络异常仍走短退避。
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


def _cached_payments(snap, identity, now):
    """只沿用同份额、同年度的已核记录，重取预约不能延长有效期。"""
    values = snap.get("payments")
    if (not all(snap.get(k) == v for k, v in identity.items())
            or not isinstance(values, dict) or not 0 <= now - snap["ts"] < 2 * _TTL):
        return None
    if not values:
        return {}
    if not re.fullmatch(r"[0-9]{1,12}", str(snap.get("report"))):
        return None
    try:
        checked = {hk._day(day): hk._amount(amount) for day, amount in values.items()}
        if all(date.fromisoformat(day).year == identity["year"] and Decimal(value) > 0
               for day, value in checked.items()):
            return checked
    except (ValueError, ArithmeticError, TypeError):
        pass
    return None


def payments(session, row, year, deadline, progress):
    """七天后尝试刷新。失败保留原记录，最多再沿用七天，换份额或超期继续待核。"""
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
            same = all(snap.get(k) == v for k, v in identity.items())
            cached = _cached_payments(snap, identity, now)
            if cached is not None and now - snap["ts"] < _TTL:
                return cached
            empty_ts = snap.get("empty_ts")
            if (same and isinstance(empty_ts, (int, float)) and snap["ts"] <= empty_ts
                    and 0 <= now - empty_ts < _EMPTY_REFRESH_TTL):
                return cached or {}
            attempt = snap.get("attempt_ts", snap["ts"] if snap.get("failed") else None)
            if same and isinstance(attempt, (int, float)) and 0 <= now - attempt < hk._RETRY_SECONDS:
                return cached or {}
            if time.monotonic() >= deadline or progress["reports"] >= 2:
                progress["remaining"] += 1
                return cached or {}
            progress["reports"] += 1
            # 预约和成功时间分开。网络调用在锁外，进程异常退出也保留上次已核的分派明细。
            reservation = snap if same else {**identity, "ts": 0}
            config.save_json_file(path, {**reservation, "attempt_ts": now}, mode=0o600)
        try:
            report, values = _fetch(session, row, year, deadline)
        except (*hk._ERRORS, KeyError, AttributeError, TypeError):
            logger.warning("互认走势年报取数失败 %s %s", code, year)
            # 取数期间其它进程可能已重试成功，只回读当前仍可用的同份额记录。
            return _cached_payments(hk._snapshot(path), identity, time.time()) or {}
        with config.state_file_lock(path):
            latest = hk._snapshot(path)
            if latest.get("attempt_ts") != now or not all(latest.get(k) == v for k, v in identity.items()):
                return _cached_payments(latest, identity, time.time()) or {}
            if not values and latest.get("payments"):
                # 空响应只更新复查时间，不能冲掉旧明细，也不能延长旧证据的有效期。
                checked_at = time.time()
                latest.pop("attempt_ts")
                config.save_json_file(path, {**latest, "empty_ts": checked_at}, mode=0o600)
                return _cached_payments(latest, identity, checked_at) or {}
            config.save_json_file(path, {**identity, "ts": now, "report": report, "payments": values}, mode=0o600)
        return values
    except (OSError, ValueError, RuntimeError):
        logger.warning("互认走势年报缓存暂不可用 %s %s", code, year)
        return {}
