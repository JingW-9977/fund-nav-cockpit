#!/usr/bin/env python3
'中国 / 港股交易日历年度只读核验(离线工具:不接 cron、不进运行时、不写任何文件,只打 stdout)。'
from __future__ import annotations

import argparse
import calendar
import http.client
import json
import re
import sys
import time
import urllib.request
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.trading_calendar import (  # noqa: E402
    calendar_coverage,
    government_workday,
    is_trading_day,
    overlay_days_workday,
)
from core.valuation import overseas_sessions  # noqa: E402

EXIT_OK = 0
EXIT_DIFF = 1
EXIT_ERROR = 2
EXIT_INCOMPLETE = 3

SZSE_MONTH_URL = "https://www.szse.cn/api/report/exchange/onepersistenthour/monthList?month={year}-{month}"
_SZSE_HOST = "www.szse.cn"
_SZSE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (fund-cockpit calendar_audit)",
    "Referer": "https://www.szse.cn/aboutus/calendar/",
    "Accept": "application/json",
}
SZSE_TIMEOUT_SECONDS = 15
SZSE_MIN_INTERVAL_SECONDS = 0.8
_ISO_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class AuditError(Exception):
    """抓取、解析或格式校验失败(退出码 2)。"""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def fetch_szse_month(year: int, month: int) -> dict:
    """请求深交所某月交易日历原文(JSON)。单次请求、不重试、不跟随重定向。"""
    url = SZSE_MONTH_URL.format(year=year, month=month)
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname != _SZSE_HOST:
        raise AuditError(f"非白名单 URL,拒绝请求:{url}")
    req = urllib.request.Request(url, headers=_SZSE_HEADERS)
    # B310 抑制理由:上方已强制 https + 固定主机,URL 由常量模板与整数年月拼成,无注入面。
    try:
        with _NO_REDIRECT_OPENER.open(req, timeout=SZSE_TIMEOUT_SECONDS) as resp:  # nosec B310
            body = resp.read()
    except (OSError, http.client.HTTPException) as exc:
        raise AuditError(f"SZSE {year}-{month} 请求失败:{exc}") from exc
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise AuditError(f"SZSE {year}-{month} 返回不是合法 JSON") from exc


def szse_weekday_no(day: date) -> int:
    """深交所 zrxh 星期序号:周日=1、周一=2 …… 周六=7。"""
    return day.isoweekday() % 7 + 1


def parse_szse_month(payload, year: int, month: int) -> dict[date, bool] | None:
    """校验并解析一个月的 monthList;返回 {日期: 是否交易日},``data=[]`` 返回 None(尚未公布)。"""
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise AuditError(f"SZSE {year}-{month}: 顶层须为含 data 列表的对象")
    rows = payload["data"]
    if not rows:
        return None
    out: dict[date, bool] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise AuditError(f"SZSE {year}-{month}: 行须为对象:{row!r}")
        raw_day, flag, weekday_no = row.get("jyrq"), row.get("jybz"), row.get("zrxh")
        if not (isinstance(raw_day, str) and _ISO_DAY_RE.match(raw_day)):
            raise AuditError(f"SZSE {year}-{month}: jyrq 格式异常:{raw_day!r}")
        try:
            day = date.fromisoformat(raw_day)
        except ValueError as exc:
            raise AuditError(f"SZSE {year}-{month}: jyrq 非法日期:{raw_day!r}") from exc
        if (day.year, day.month) != (year, month):
            raise AuditError(f"SZSE {year}-{month}: {raw_day} 不在当月")
        if day in out:
            raise AuditError(f"SZSE {year}-{month}: {raw_day} 重复")
        if flag in ("0", "1"):
            is_open = flag == "1"
        elif type(flag) is int and flag in (0, 1):
            is_open = flag == 1
        else:
            raise AuditError(f"SZSE {year}-{month}: {raw_day} jybz 须为 \"0\"/\"1\":{flag!r}")
        if type(weekday_no) is not int or weekday_no != szse_weekday_no(day):
            raise AuditError(
                f"SZSE {year}-{month}: {raw_day} zrxh={weekday_no!r} 与星期不符(应为 {szse_weekday_no(day)},周日=1)"
            )
        out[day] = is_open
    days_in_month = calendar.monthrange(year, month)[1]
    if len(out) != days_in_month:
        raise AuditError(f"SZSE {year}-{month}: 应有 {days_in_month} 天,实得 {len(out)} 天")
    return out


def _ours_trading_day(day: date) -> bool | None:
    try:
        return is_trading_day(day)
    except NotImplementedError:
        return None


def run_cn(year: int, *, fetch=fetch_szse_month, sleep=time.sleep, out=print) -> int:
    """逐月对照深交所交易日历与 is_trading_day。"""
    out(f"== 中国交易日历 {year}:深交所 monthList vs core.trading_calendar.is_trading_day ==")
    out(f"   覆盖:{json.dumps(calendar_coverage(), ensure_ascii=False)}")
    diffs: list[tuple[str, date]] = []
    uncovered: list[date] = []
    unpublished: list[int] = []
    for month in range(1, 13):
        if month > 1:
            sleep(SZSE_MIN_INTERVAL_SECONDS)
        try:
            parsed = parse_szse_month(fetch(year, month), year, month)
        except AuditError as exc:
            out(f"✗ ERROR {exc}")
            return EXIT_ERROR
        if parsed is None:
            unpublished = list(range(month, 13))
            out(f"   {year}-{month:02d}: data=[](尚未公布);{year}-{month:02d}~{year}-12 不再请求")
            break
        month_diffs = 0
        for day in sorted(parsed):
            ours = _ours_trading_day(day)
            if ours is None:
                if day.weekday() < 5:
                    uncovered.append(day)
                continue
            if parsed[day] != ours:
                kind = "szse_closed_ours_open" if ours else "szse_open_ours_closed"
                diffs.append((kind, day))
                month_diffs += 1
        open_days = sum(parsed.values())
        out(f"   {year}-{month:02d}: 深交所交易日 {open_days} 天,差异 {month_diffs}")
    for kind, day in diffs:
        out(f"✗ {kind} {day.isoformat()}")
    if uncovered:
        out(f"⚠ ours_uncovered {len(uncovered)} 个工作日({uncovered[0].isoformat()} 起):中国日历上游与覆盖层都未覆盖")
    if unpublished:
        out(f"⚠ szse_unpublished 月份:{', '.join(f'{year}-{m:02d}' for m in unpublished)}")
    if diffs:
        out(
            f"结论:差异 {len(diffs)} 天 —— szse_closed_ours_open 多为交易所独有休市日,核对交易所休市公告后"
            "补 core/trading_calendar._EXCHANGE_ONLY_CLOSURES;其余核对覆盖层 / 上游数据。"
        )
        return EXIT_DIFF
    if uncovered or unpublished:
        out("结论:已比对的日子无差异,但结论不完整(尚未公布或未覆盖)。")
        return EXIT_INCOMPLETE
    out("结论:全年逐日一致。")
    return EXIT_OK


@dataclass(frozen=True)
class HolidayCnYear:
    year: int
    papers: tuple[str, ...]
    days: dict          # 日期 ISO -> isOffDay
    names: dict         # 日期 ISO -> 节日名


def load_holiday_cn(path) -> HolidayCnYear:
    """严格读取 holiday-cn 年度 JSON(https://github.com/NateScarlet/holiday-cn 的 <年>.json)。"""
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise AuditError(f"读取 holiday-cn 文件失败:{path}:{exc}") from exc
    if not isinstance(payload, dict):
        raise AuditError("holiday-cn: 顶层须为对象")
    year = payload.get("year")
    if type(year) is not int:
        raise AuditError(f"holiday-cn: year 须为 int:{year!r}")
    papers = payload.get("papers")
    if not isinstance(papers, list) or not all(isinstance(p, str) for p in papers):
        raise AuditError("holiday-cn: papers 须为字符串列表")
    rows = payload.get("days")
    if not isinstance(rows, list):
        raise AuditError("holiday-cn: days 须为列表")
    days: dict[str, bool] = {}
    names: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise AuditError(f"holiday-cn: days 项须为对象:{row!r}")
        raw_day, is_off, name = row.get("date"), row.get("isOffDay"), row.get("name")
        if not (isinstance(raw_day, str) and _ISO_DAY_RE.match(raw_day)):
            raise AuditError(f"holiday-cn: date 格式异常:{raw_day!r}")
        try:
            day = date.fromisoformat(raw_day)
        except ValueError as exc:
            raise AuditError(f"holiday-cn: date 非法:{raw_day!r}") from exc
        if day.year != year:
            raise AuditError(f"holiday-cn: {raw_day} 不在 {year} 年内")
        if not isinstance(is_off, bool):
            raise AuditError(f"holiday-cn: {raw_day} isOffDay 须为 bool")
        if raw_day in days:
            raise AuditError(f"holiday-cn: {raw_day} 重复")
        days[raw_day] = is_off
        names[raw_day] = name if isinstance(name, str) else ""
    return HolidayCnYear(year=year, papers=tuple(papers), days=days, names=names)


def overlay_entry_draft(data: HolidayCnYear) -> str:
    """生成 OVERLAY_YEARS 条目草稿(published 留占位,须按 gov.cn 通知落款日填写后才能通过校验)。"""
    source = data.papers[0] if data.papers else "https://www.gov.cn/<国务院办公厅通知原文>"
    lines = [
        f"    {data.year}: {{",
        f"        \"source\": {json.dumps(source)},  # 核对为国务院办公厅通知原文",
        "        \"published\": \"????-??-??\",  # 填通知落款日",
        "        \"complete\": True,",
        "        \"days\": {",
    ]
    for key in sorted(data.days):
        flag = "True" if data.days[key] else "False"
        note = data.names.get(key, "") + ("" if data.days[key] else " 调休补班")
        lines.append(f"            \"{key}\": {flag},  # {note.strip()}")
    lines += ["        },", "    },"]
    return "\n".join(lines)


def run_holiday_cn(path, *, emit_overlay: bool = False, out=print) -> int:
    """holiday-cn 年度 JSON vs 政府工作日(上游或覆盖层)逐日比对。"""
    try:
        data = load_holiday_cn(path)
    except AuditError as exc:
        out(f"✗ ERROR {exc}")
        return EXIT_ERROR
    coverage = calendar_coverage()
    source = "上游 chinese_calendar" if data.year <= coverage["upstream_max"] else (
        "覆盖层" if data.year in coverage["overlay_years"] else "未覆盖"
    )
    out(f"== holiday-cn {data.year}({len(data.days)} 条,papers={list(data.papers)})vs 政府工作日({source}) ==")
    if not data.days:
        out("⚠ holiday-cn 该年 days 为空:国务院通知尚未发布或尚未收录。")
        return EXIT_INCOMPLETE
    diffs: list[tuple[date, bool, bool]] = []
    uncovered = 0
    day = date(data.year, 1, 1)
    while day.year == data.year:
        theirs = overlay_days_workday(data.days, day)
        try:
            ours = government_workday(day)
        except NotImplementedError:
            uncovered += 1
        else:
            if ours != theirs:
                diffs.append((day, theirs, ours))
        day += timedelta(days=1)
    for day, theirs, ours in diffs:
        out(f"✗ {day.isoformat()} holiday-cn 工作日={theirs} 我们={ours}")
    if emit_overlay:
        out("-- OVERLAY_YEARS 条目草稿(粘贴到 core/cn_calendar_overlay.py,填 published 后跑测试)--")
        out(overlay_entry_draft(data))
    if diffs:
        out(f"结论:差异 {len(diffs)} 天。")
        return EXIT_DIFF
    if uncovered:
        out(f"结论:我们未覆盖 {data.year}(上游与覆盖层都没有),无法比对。")
        return EXIT_INCOMPLETE
    out("结论:全年逐日一致。")
    return EXIT_OK


def run_hk_gate(year: int, *, out=print) -> int:
    """逐个 A 股交易日对照现行港股学习闸与港股精确场次审计。"""
    out(f"== 港股学习闸 {year}:hk_multi_session_gate(现行)vs hk_session_audit(精确场次) ==")
    rows = []
    unknown: list[str] = []
    uncovered = 0
    looser: list[str] = []
    day = date(year, 1, 1)
    while day.year == year:
        ours = _ours_trading_day(day)
        if ours is None:
            if day.weekday() < 5:
                uncovered += 1
        elif ours:
            ymd = day.strftime("%Y%m%d")
            audit = overseas_sessions.hk_session_audit(ymd)
            gate, verdict = audit["current_gate"], audit["verdict"]
            if verdict in (overseas_sessions.HK_AUDIT_CN_UNKNOWN, overseas_sessions.HK_AUDIT_HK_UNKNOWN):
                unknown.append(f"{ymd}:{verdict}")
            else:
                exact_multi = verdict == overseas_sessions.HK_AUDIT_MULTI
                if exact_multi and gate != overseas_sessions.HK_AUDIT_MULTI:
                    looser.append(ymd)
                if exact_multi != (gate == overseas_sessions.HK_AUDIT_MULTI) or verdict == overseas_sessions.HK_AUDIT_ZERO:
                    rows.append((ymd, gate, verdict, audit["hk_sessions"]))
        day += timedelta(days=1)
    for ymd, gate, verdict, sessions in rows:
        out(f"   {ymd}  现行={gate}  精确={verdict}  港股场次={sessions}")
    out(f"   结论不同 {len(rows)} 天;无法判定 {len(unknown)} 天;中国日历未覆盖工作日 {uncovered} 天")
    for item in unknown[:10]:
        out(f"   ⚠ {item}")
    if looser:
        out(f"✗ 精确判多场但现行闸未拦:{', '.join(looser)}")
        return EXIT_DIFF
    if unknown or uncovered:
        return EXIT_INCOMPLETE
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="中国 / 港股交易日历年度只读核验(不写文件、不接 cron)。")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--cn", type=int, metavar="YEAR", help="深交所 monthList 逐月对照 is_trading_day")
    mode.add_argument("--holiday-cn", metavar="FILE", help="本地 holiday-cn 年度 JSON 对照政府工作日")
    mode.add_argument("--hk-gate", type=int, metavar="YEAR", help="现行港股学习闸 vs 港股精确场次(离线)")
    parser.add_argument("--emit-overlay", action="store_true",
                        help="配合 --holiday-cn:打印 OVERLAY_YEARS 条目草稿")
    args = parser.parse_args(argv)
    if args.emit_overlay and not args.holiday_cn:
        parser.error("--emit-overlay 只能与 --holiday-cn 一起用")
    if args.cn is not None:
        return run_cn(args.cn)
    if args.holiday_cn:
        return run_holiday_cn(args.holiday_cn, emit_overlay=args.emit_overlay)
    return run_hk_gate(args.hk_gate)


if __name__ == "__main__":
    raise SystemExit(main())
