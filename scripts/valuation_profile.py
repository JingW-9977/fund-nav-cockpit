#!/usr/bin/env python3
'正式分类的刷新任务。'
from __future__ import annotations

import argparse
import json
import sys
import time
from collections import deque
from contextlib import ExitStack
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT, ROOT / "scripts"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import candidate_lab as base  # noqa: E402  (同目录的记账台入口:取数与读缓存的公共函数)
from core import config as core_config  # noqa: E402
from core.mutual_identity import is_mutual  # noqa: E402
from core.candidate_lab import overseas, universe  # noqa: E402
from core.candidate_lab.chainlog import format_ts, parse_ts  # noqa: E402
from core.candidate_lab.store import LabStore  # noqa: E402
from core.valuation import market_facts, profile, profile_store  # noqa: E402

EXIT_OK, EXIT_INPUT, EXIT_FORMAT = 0, 2, 3
BASE_URL = "https://fundmobapi.eastmoney.com/FundMApi/FundBaseTypeInformation.ashx"
ALLOCATION_URL = "https://fundmobapi.eastmoney.com/FundMNewApi/FundMNAssetAllocationNew"
DETAIL_URL = "https://fundmobapi.eastmoney.com/FundMNewApi/FundMNDetailInformation"
HOLDINGS_URL = "https://fundmobapi.eastmoney.com/FundMNewApi/FundMNInverstPosition"
REFERER = "https://fund.eastmoney.com/"
# 这些请求统一使用通用的客户端标识:带桌面浏览器内核串的标识会被资产配置接口回「网络繁忙」(2026-11-12 实测)。
_MOBILE_HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": REFERER}
_QUERY = {"deviceid": "Wap", "plat": "Wap", "product": "EFund", "version": "2.0.0"}
BASE_TTL_DAYS = 28
# 按最近净值日算,留出分批和失败重试的余量。分类本身仍按原来的 30 天判。
NAV_REFRESH_LEAD_DAYS = 4
ALLOCATION_TTL_DAYS = 100
DETAIL_TTL_DAYS = 100               # 产品档案(法定全称、管理人、跟踪标的)很少变
HOLDINGS_TTL_DAYS = 28              # 披露持仓每季一换,按月看一眼,新一期出来就能发现
DEFAULT_MAX_FUNDS = 120
REQUEST_SPACING_SECONDS = 0.5
# 是否每日披露:最近 20 个交易日里见到 15 天以上算每日;历史够长而只见到 6 天以内算不是每日;其余不知道。
NOT_DAILY_MAX_SEEN = 6
NOT_DAILY_MIN_HISTORY = 20
_BEIJING = timezone(timedelta(hours=8))


def _emit(summary: dict) -> None:
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))


def _mobile_json(session, url: str, code: str, what: str):
    """取移动端接口的 JSON。不跟随重定向,响应过大即断开;接口自己报错(``Success`` 为假或 ``ErrCode`` 非 0)抛 InputError。"""
    response = session.get(url, params={"FCODE": code, **_QUERY}, headers=_MOBILE_HEADERS, timeout=base._TIMEOUT,
                           allow_redirects=False, stream=True)
    try:
        if response.status_code != 200:
            raise base.InputError(f"HTTP {response.status_code}")
        chunks, total = [], 0
        for chunk in response.iter_content(chunk_size=base._CHUNK):
            total += len(chunk)
            if total > base._MAX_BYTES:
                raise base.InputError("响应过大")
            chunks.append(chunk)
    finally:
        response.close()
    payload = base._json(b"".join(chunks), what)
    if not isinstance(payload, dict):
        raise base.InputError(f"{what}返回的结构不对")
    if payload.get("Success") is False or payload.get("ErrCode") not in (None, 0, "0"):
        raise base.InputError(f"{what}报错(ErrCode={payload.get('ErrCode')})")
    return payload


def fetch_base(session, code: str) -> dict:
    """基本资料 → ``{ftype, sgzt, shzt, issue_end, latest_nav_date, short_name}``;对不上代码或没有正文抛 InputError。"""
    body = _mobile_json(session, BASE_URL, code, "基本资料接口").get("Datas")
    if not isinstance(body, dict) or body.get("FCODE") != code:
        raise base.InputError("基本资料接口没有返回这只基金")

    def text(key):
        value = body.get(key)
        return value.strip() if isinstance(value, str) else ""

    return {"ftype": text("FTYPE"), "sgzt": text("SGZT"), "shzt": text("SHZT"), "issue_end": text("ISSEDATE")[:10],
            "latest_nav_date": text("FSRQ")[:10], "short_name": text("SHORTNAME")}


def fetch_detail(session, code: str) -> dict:
    """产品档案 → ``{full_name, company_id, index_code, index_name}``;对不上代码或没有正文抛 InputError。

    法定全称 + 管理人编号用来确认「同一组合的各份额」(各份额同属一只基金,全称相同),不靠名称去尾缀。
    """
    body = _mobile_json(session, DETAIL_URL, code, "产品档案接口").get("Datas")
    if not isinstance(body, dict) or body.get("FCODE") != code:
        raise base.InputError("产品档案接口没有返回这只基金")

    def text(key):
        value = body.get(key)
        value = value.strip() if isinstance(value, str) else ""
        return "" if value == "--" else value

    return {"full_name": text("FULLNAME"), "company_id": text("JJGSID"), "index_code": text("INDEXCODE"),
            "index_name": text("INDEXNAME")}


def fetch_holdings(session, code: str):
    """最近一期披露的持仓 → ``{date, fingerprint, stocks, funds, bonds, etf_code}``;接口正常但没有报告期返回 None。

    ``stocks`` / ``funds`` / ``bonds`` 是前十大的 ``[代码, 占净值比]``;``etf_code`` 是联接基金的目标 ETF(没有为空串);
    ``markets`` 是前十大股票在各交易所的只数 ``{cn, hk, us, other}``。
    """
    payload = _mobile_json(session, HOLDINGS_URL, code, "持仓接口")
    body, report = payload.get("Datas"), payload.get("Expansion")
    if not isinstance(body, dict):
        raise base.InputError("持仓接口返回的结构不对")
    if not isinstance(report, str) or len(report) < 10:
        return None

    def listed(key):
        """持仓明细必须是列表(空值与改动前一样当「没有」);非空的别的形状说明回包异常,记成这只基金取数失败,不写进资料。"""
        value = body.get(key)
        if not value:
            return []
        if not isinstance(value, list):
            raise base.InputError(f"持仓接口返回的 {key} 结构不对")
        return value

    def rows(key, code_key, pct_key):
        out = []
        for item in listed(key):
            if not isinstance(item, dict):
                continue
            ident = item.get(code_key)
            try:
                pct = float(item.get(pct_key))
            except (TypeError, ValueError):
                continue
            if isinstance(ident, str) and ident.strip() and pct == pct and abs(pct) != float("inf"):
                out.append([ident.strip(), round(pct, 2)])
        return out[:profile.HOLDINGS_TOP]

    stocks = rows("fundStocks", "GPDM", "JZBL")
    funds = rows("fundfofs", "TZJJDM", "ZJZBL")
    bonds = rows("fundboods", "ZQDM", "ZJZBL")
    etf = body.get("ETFCODE")
    # v1.16.0:前十大股票各在哪个交易所(官方市场证据,见 core/valuation/market_facts.py)。只是多记一项,
    # 不进持仓指纹:指纹仍只看报告期与代码、占比,老资料没有这一项也不算「持仓换了一版」。
    markets = market_facts.stock_markets(listed("fundStocks")[:profile.HOLDINGS_TOP])
    return {"date": report[:10], "fingerprint": profile.holdings_fingerprint(report, stocks, funds, bonds),
            "stocks": stocks, "funds": funds, "bonds": bonds, "markets": markets,
            "etf_code": etf.strip() if isinstance(etf, str) and etf.strip() not in ("", "--") else ""}


def merge_holdings(previous, latest, today) -> dict:
    """新取到的一期持仓并进已有的:指纹变了就记下上一版的指纹与发现变化的日子,没变就把这两项原样带着。"""
    out = dict(latest)
    if isinstance(previous, dict):
        before = previous.get("fingerprint")
        if isinstance(before, str) and before and before != latest["fingerprint"]:
            out.update(previous_fingerprint=before, changed_on=today.isoformat())
        else:
            for key in ("previous_fingerprint", "changed_on"):
                if isinstance(previous.get(key), str) and previous.get(key):
                    out[key] = previous[key]
    return out


def fetch_allocation(session, code: str):
    """最近一期季报的资产配置 → ``{date, stock, bond, fund}``;接口正常但这只基金还没有季报返回 None。"""
    rows = _mobile_json(session, ALLOCATION_URL, code, "资产配置接口").get("Datas")
    if not isinstance(rows, list):
        raise base.InputError("资产配置接口返回的结构不对")
    if not rows or not isinstance(rows[0], dict):
        return None
    row = rows[0]

    def number(key):
        try:
            return float(row.get(key))
        except (TypeError, ValueError):
            return None

    day = row.get("FSRQ")
    if not isinstance(day, str) or len(day) < 10:
        return None
    return {"date": day[:10], "stock": number("GP"), "bond": number("ZQ"), "fund": number("JJ")}


def _nav_histories(data_dir: Path, cache: dict | None = None) -> dict:
    """互认改登记后只认当前实例。新实例没有历史时保留缺口，避免旧实例影响每日披露判定。"""
    merged = {}
    stores = {"cn": LabStore(data_dir), **{
        name: LabStore(data_dir, lab.store_name) for name, lab in overseas.LABS.items()
    }}
    for market, store in stores.items():
        if store.nav_history_path.exists():
            for code, rows in store.load_nav_history().items():
                if is_mutual(code):
                    if cache is None:
                        cache = base._load_cache(data_dir)
                    if universe.profile(code, "", cache.get(code))["session_family"] != market:
                        continue
                merged.setdefault(code, rows)
    return merged


def daily_disclosure(nav_rows, today) -> bool | None:
    rows = nav_rows if isinstance(nav_rows, dict) else {}
    try:
        recent = universe.trading_days_before(today, universe.DAILY_LOOKBACK_DAYS)
    except NotImplementedError:
        return None
    seen = sum(1 for day in recent if day in rows)
    if seen >= universe.DAILY_MIN_DAYS:
        return True
    if len(rows) >= NOT_DAILY_MIN_HISTORY and seen <= NOT_DAILY_MAX_SEEN:
        return False
    return None


def disclosure_lag(tables: dict, code: str, facts=None, name: str = ""):
    """更新档位(``core/disclosure_timing.py``)给这只基金定出的时滞:0 / 1 / 2;没定出来、读不出都返回 None。

    ``tables`` 是 ``disclosure_timing.offline_tables(data_dir, today)`` 的结果(入账账本与看一眼记录,各只读一次);
    ``facts`` 里的正式类型、官方简称、跟踪指数只在加基金时没记下正式类型时用作起步档。不改任何状态。
    """
    from core import disclosure_timing
    facts = facts if isinstance(facts, dict) else {}
    names = " ".join(value for value in (name, facts.get("short_name"), facts.get("index_name"))
                     if isinstance(value, str))
    try:
        lag = disclosure_timing.offline_lag(tables, code, ftype=facts.get("ftype"), names=names)
    except (ValueError, TypeError, KeyError, AttributeError, NotImplementedError):
        return None
    return None if isinstance(lag, bool) or lag not in (0, 1, 2) else lag


def local_facts(code: str, name: str, entry, nav_rows, today) -> dict:
    """本机已有的事实:名称、市场归属、有没有对口的锚、是否每日披露。"""
    prof = universe.profile(code, name, entry)
    strategy = entry.get("strategy") if isinstance(entry, dict) and isinstance(entry.get("strategy"), dict) else {}
    anchor = strategy.get("anchor")
    return {
        "name": name,
        "session_family": prof["session_family"],
        "fixed_income_available": any(spec.family == "fixed_income" for spec in universe.applicable(prof)),
        "has_anchor": bool(isinstance(anchor, str) and core_config.is_valid_anchor(anchor)
                           and strategy.get("algo_id") != "BOND"),
        "daily_disclosure": daily_disclosure(nav_rows, today),
    }


def _age_days(stamp: str, now: datetime):
    if not stamp:
        return None
    try:
        return (now - parse_ts(stamp)).total_seconds() / 86400.0
    except ValueError:
        return None


# 四类资料各有各的有效期,各取各的:(名字, 记取数时间的键, 有效期天数)
SOURCES = (("base", "fetched_at", BASE_TTL_DAYS), ("allocation", "allocation_fetched_at", ALLOCATION_TTL_DAYS),
           ("detail", "detail_fetched_at", DETAIL_TTL_DAYS),
           ("holdings", "holdings_fetched_at", HOLDINGS_TTL_DAYS))


def _check_nav(row: dict) -> bool:
    """已取过净值日字段才做额外检查。清盘或终止的仍按正常周期复核。"""
    return ("latest_nav_date" in (row.get("facts") or {})
            and (row.get("result") or {}).get("decision") != profile.DECISION_NONE)


def _nav_deadline(row: dict, now: datetime) -> int | None:
    """距有效期最后一天的自然日数。空日期或坏日期不能算成刚过期一天。"""
    if not _check_nav(row):
        return None
    today = now.astimezone(_BEIJING).date()
    try:
        latest = date.fromisoformat(str(row["facts"]["latest_nav_date"]).strip()[:10])
    except ValueError:
        return None
    return profile.STALE_NAV_DAYS - (today - latest).days


def due_sources(row, now: datetime) -> list[str]:
    """这只基金哪几类资料到期了(从没取过也算到期)。"""
    row = row if isinstance(row, dict) else {}
    out = []
    for name, key, ttl in SOURCES:
        age = _age_days(row.get(key, ""), now)
        if age is None or age >= ttl:
            out.append(name)
        elif name == "base" and _check_nav(row):
            remaining = _nav_deadline(row, now)
            # 可能刚取到的仍是旧净值。同一天多次分批不能让它重复占名额。
            if ((remaining is None or remaining <= NAV_REFRESH_LEAD_DAYS)
                    and parse_ts(row[key]).astimezone(_BEIJING).date() < now.astimezone(_BEIJING).date()):
                out.append(name)
    return out


def _retry_order(rows: list, today: date) -> list:
    """按代码排好的重试名单每天前进一位。名额只决定截取长度,不影响起点或次序。"""
    if len(rows) < 2:
        return rows
    start = today.toordinal() % len(rows)
    rotated = rows[start:] + rows[:start]
    # 先隔一个取一个,名单固定且每天有至少一半名额(向上取整)时两天就能覆盖。
    # 每组先取首项,再逐层平分间隔,让少量名额也分散在整组,避免连续多天只取相邻代码。
    result = []
    for group in (rotated[::2], rotated[1::2]):
        result.append(group[0])
        gaps = deque([(0, len(group))])
        while gaps:
            left, right = gaps.popleft()
            if right - left > 1:
                mid = (left + right) // 2
                result.append(group[mid])
                gaps.extend(((left, mid), (mid, right)))
    return result


def _refresh_plan(names: dict, funds: dict, now: datetime, limit: int) -> tuple[list[str], dict]:
    """临期最先,刚过期的优先恢复。长期停更、坏日期和之前未取成的来源用剩余名额轮转。"""
    groups = {name: [] for name in ("expiring", "expired", "initial", "routine", "retry")}
    expired_total = never_fetched = 0
    for code in names:
        row = funds.get(code) or {}
        # 总数看本轮取数前的全部在跟踪基金。当天取到旧净值的仍过期,但不重复入队。
        deadline = _nav_deadline(row, now)
        expired_total += int(deadline is not None and deadline < 0)
        never_fetched += int(_age_days(row.get("fetched_at", ""), now) is None)
        pending = due_sources(row, now)
        if not pending:
            continue
        ages = [(_age_days(row.get(key, ""), now), ttl) for name, key, ttl in SOURCES if name in pending]
        missing = any(age is None for age, _ in ages)
        oldest = max((age for age, _ in ages if age is not None), default=0.0)
        # 某来源过了正常周期又拖了一个净值有效期,也不靠时间越来越旧抢占例行名额。
        long_overdue = any(age is not None and age > ttl + profile.STALE_NAV_DAYS for age, ttl in ages)
        remaining = deadline if "base" in pending else None
        bad_date = "base" in pending and _check_nav(row) and remaining is None
        missing_before = missing and bool(row) and ("base" in pending or bool(row.get("classified_on")))
        if remaining is not None and 0 <= remaining <= NAV_REFRESH_LEAD_DAYS:
            groups["expiring"].append((remaining, code))
        elif remaining is not None and -profile.STALE_NAV_DAYS <= remaining < 0:
            groups["expired"].append((-remaining, code))
        elif bad_date or long_overdue or missing_before or (remaining is not None and remaining < 0):
            groups["retry"].append((0, code))
        elif missing:
            groups["initial"].append((-oldest, code))
        else:
            groups["routine"].append((-oldest, code))

    order, counts = [], {}
    for name, rows in groups.items():
        rows.sort()
        if name == "retry":
            rows = _retry_order(rows, now.astimezone(_BEIJING).date())
        picked = min(len(rows), max(0, limit - len(order)))
        order.extend(code for _, code in rows)
        counts[name] = {"due": len(rows), "picked": picked, "deferred": len(rows) - picked}
    return order, {"by_priority": counts, "expired_total": expired_total, "never_fetched": never_fetched}


def due_order(names: dict, funds: dict, now: datetime) -> list[str]:
    """默认批量下的完整顺序,包含本批名额以外的基金。"""
    return _refresh_plan(names, funds, now, DEFAULT_MAX_FUNDS)[0]


def _io_error(operation: str, exc: OSError) -> base.InputError:
    """保留出错环节和系统错误号,不输出路径或远程响应正文。"""
    return base.InputError(f"{operation}失败: {type(exc).__name__} errno={exc.errno} {exc.strerror or ''}")


def cmd_refresh(args, *, clock=lambda: datetime.now(timezone.utc), session=None, sleep=time.sleep) -> int:
    """定时检查和手工补取共用一把锁。后到的进程先重读成功时间,试运行不建锁文件。"""
    with ExitStack() as stack:
        if args.execute:
            try:
                stack.enter_context(core_config.state_file_lock(args.data_dir / "valuation_profile.json"))
            except OSError as exc:
                raise _io_error("分类资料加锁", exc) from exc
            except RuntimeError as exc:
                # 严格文件锁只包装底层加锁异常,程序自身的错误仍保留原始调用栈。
                if type(exc) is not RuntimeError or not isinstance(exc.__cause__, OSError):
                    raise
                raise _io_error("分类资料加锁", exc.__cause__) from exc
        return _refresh(args, clock=clock, session=session, sleep=sleep)


def _refresh(args, *, clock, session, sleep) -> int:
    now = clock()
    today = now.astimezone(_BEIJING).date()
    data_dir = args.data_dir
    path = data_dir / "valuation_profile.json"
    payload = profile_store.read_payload(path)
    cache = base._load_cache(data_dir)
    names = {code: name for code, name in universe.fund_names(data_dir).items()
             if universe.mutual_ready(code, cache.get(code))}
    histories = _nav_histories(data_dir, cache)
    funds = {code: dict(row) for code, row in payload["funds"].items() if code in names}
    limit = max(0, args.max)
    # 互认份额不查境内产品档案，只有管理员对该份额登记过的候选类别才能晋升。
    due, stats = _refresh_plan({c: n for c, n in names.items() if not is_mutual(c)}, funds, now, limit)
    picked = due[:limit]
    summary = {"command": "refresh", "execute": bool(args.execute), "funds": len(names), "due": len(due),
               "picked": len(picked), "deferred": len(due) - len(picked), **stats}
    fetched, failed = [], {}
    if args.execute and not args.no_network and picked:
        session = session or base._session()
        requests_made = 0
        for code in picked:
            row = funds.setdefault(code, {"name": names[code], "facts": {}, "fetched_at": "",
                                          "allocation_fetched_at": "", "detail_fetched_at": "",
                                          "holdings_fetched_at": "",
                                          "classified_on": "", "result": {}})
            facts = dict(row.get("facts") or {})
            ok = True
            # 只取到期的那一类;哪一类取成了就只更新哪一类的时间,另一类失败不连累它,也不重取还新鲜的。
            for source in due_sources(row, now):
                try:
                    if requests_made:
                        sleep(REQUEST_SPACING_SECONDS)
                    requests_made += 1
                    if source == "base":
                        facts.update(fetch_base(session, code))
                        row["fetched_at"] = format_ts(now)
                    elif source == "detail":
                        facts.update(fetch_detail(session, code))
                        row["detail_fetched_at"] = format_ts(now)
                    elif source == "holdings":
                        holdings = fetch_holdings(session, code)
                        if holdings is not None:
                            facts["holdings"] = merge_holdings(facts.get("holdings"), holdings, today)
                        row["holdings_fetched_at"] = format_ts(now)
                    else:
                        allocation = fetch_allocation(session, code)
                        if allocation is not None:
                            facts["allocation"] = allocation
                        row["allocation_fetched_at"] = format_ts(now)
                except (base.InputError, base.requests.RequestException) as exc:
                    ok = False
                    failed[code] = f"{source}: " + (type(exc).__name__ if not str(exc) else str(exc)[:80])
            if ok:
                fetched.append(code)
            row["facts"] = facts
        summary["requests"] = requests_made
    decisions = {}
    from core import disclosure_timing
    lag_tables = disclosure_timing.offline_tables(data_dir, today)
    for code in sorted(names):
        if is_mutual(code):
            entry = cache[code]
            strategy = entry["strategy"]
            act = entry["actual"]
            last = base.pairing.iso_day(act.get("date"))
            facts = {**local_facts(code, names[code], entry, histories.get(code), today),
                     "latest_nav_date": last, "mutual_family": strategy.get("mutual_family"),
                     "mutual_anchor": strategy.get("anchor"), "fx_hedged": strategy.get("fx_hedged")}
            decision = facts["mutual_family"]
            if (decision not in profile.CANDIDATE_FAMILIES or not last
                    or not 0 <= (today - date.fromisoformat(last)).days <= profile.STALE_NAV_DAYS
                    or facts["daily_disclosure"] is not True):
                decision = profile.DECISION_PENDING
            dims = {**profile.dimensions(facts, today), "currency": "CNY", "fx_hedged": facts["fx_hedged"]}
            result = {"decision": decision, "step": 2, "reasons": ["mutual_registration"],
                      "dims": dims, "rules": profile.RULES_VERSION}
            funds[code] = {"name": names[code], "facts": facts, "result": result, "classified_on": today.isoformat(),
                           "fetched_at": "", "allocation_fetched_at": ""}
            decisions[decision] = decisions.get(decision, 0) + 1
            continue
        row = funds.get(code)
        if row is None:
            continue                                        # 还没取过正式资料的基金不进文件,读的时候就是待核
        fetched_facts = row.get("facts") or {}
        facts = {**fetched_facts,
                 **local_facts(code, names[code], cache.get(code), histories.get(code), today),
                 "disclosure_lag": disclosure_lag(lag_tables, code, fetched_facts, names[code])}
        row.update(name=names[code], facts=facts, classified_on=today.isoformat(),
                   result=profile.classify(facts, today))
        decisions[row["result"]["decision"]] = decisions.get(row["result"]["decision"], 0) + 1
    keys = {}
    for code, row in funds.items():
        key = profile.share_key(row.get("facts"))
        if key:
            keys.setdefault(key, []).append(code)
    summary.update(fetched=len(fetched), failed=failed, classified=len(funds), decisions=decisions,
                   unprofiled=len(names) - len(funds),
                   share_groups=sum(1 for codes in keys.values() if len(codes) > 1),
                   holdings_changed=sorted(
                       code for code, row in funds.items()
                       if isinstance((row.get("facts") or {}).get("holdings"), dict)
                       and row["facts"]["holdings"].get("changed_on") == today.isoformat()))
    if not args.execute:
        _emit({**summary, "result": "dry_run", "would_fetch": picked[:20]})
        return EXIT_OK
    try:
        # 仅单价份额不参与刷新或统计，已累积的资料保留原样。
        funds.update({k: v for k, v in payload["funds"].items() if is_mutual(k) and k not in funds})
        profile_store.write_payload({"schema": profile_store.SCHEMA, "updated_at": format_ts(now),
                                     "rules": profile.RULES_VERSION, "funds": funds}, path)
    except OSError as exc:
        raise _io_error("分类资料保存", exc) from exc
    _emit({**summary, "result": "written"})
    return EXIT_OK


def cmd_status(args) -> int:
    payload = profile_store.read_payload(args.data_dir / "valuation_profile.json")
    decisions = {}
    for row in payload["funds"].values():
        key = row["result"]["decision"]
        decisions[key] = decisions.get(key, 0) + 1
    _emit({"command": "status", "updated_at": payload["updated_at"], "rules": payload["rules"],
           "funds": len(payload["funds"]), "decisions": decisions})
    return EXIT_OK


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data")
    sub = parser.add_subparsers(dest="command", required=True)
    refresh = sub.add_parser("refresh", help="取正式资料并重新分类")
    refresh.add_argument("--execute", action="store_true", help="真正联网并写入;缺省只试运行")
    refresh.add_argument("--max", type=int, default=DEFAULT_MAX_FUNDS, help="这次最多取多少只基金")
    refresh.add_argument("--no-network", action="store_true", help="不取正式资料,只用已有事实重新分类")
    sub.add_parser("status", help="只读汇总")
    args = parser.parse_args(argv)
    try:
        with market_facts.use_data_dir(args.data_dir):     # 官方市场证据跟着 --data-dir 走
            return cmd_refresh(args) if args.command == "refresh" else cmd_status(args)
    except base.InputError as exc:
        print(f"valuation_profile: 输入不可用,没有写入: {exc}", file=sys.stderr)
        return EXIT_INPUT
    except profile_store.ProfileFormatError as exc:
        print(f"valuation_profile: 分类文件读不懂,没有写入: {exc}", file=sys.stderr)
        return EXIT_FORMAT


if __name__ == "__main__":
    raise SystemExit(main())
