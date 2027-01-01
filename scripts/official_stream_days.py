#!/usr/bin/env python3
"""只读:按披露日汇总官净流影子的对账结果(读 `data/official_stream_shadow.json` 里 v1.15.5 起有的 `days`)。

路线图 C 的验收要按披露日逐基金核「影子有没有预测、对上没有」。决定明细上限 3000 条只够两天多,所以影子在淘汰决定
之前把每个披露日每只基金的结果记进 `days`(保留 45 天)。本脚本把它读出来:每个披露日一行各类结果的只数,下面列出
不是「对上」的基金,最后给出最近连续没有例外的披露日数。只有当天至少有一只基金的**新净值**被核验并对上(净值那一位
是「对上」),才算一个披露日。当天只有旧订单结算对上、只有旧响应活动、只有首次看到基金时的基线核对、或什么结果都没有
的日子不计入、也不打断连续天数(这样的日子再多也不会把验收进度撑起来);结算对上的只数单独列出。

`days[披露日]["codes"][基金代码]` 是 4 个字符,依次是 净值 / 入账 / 结算 / 配对:
`-` 无  `s` 被取代  `b` 首次看到时的基线核对  `m` 对上  `p` 待确认  `c` 24 小时未确认
`u` 盘上有、影子没预测(配对)  `k` 漏记  `x` 不一致。

配对旧槽自动归类(大哥拍板的口径):配对不一致里,同一基金、同一净值日、两边官方涨幅相同、只有估值不同,且有记下的
证据证明影子用的估值槽比正式流程配对时用的那一版旧的,影子把它另记为「配对旧槽」。原始例外数与原始连续天数照旧
(这类不一致仍算例外);另外给出每天自动归类了几条(`days[披露日]["stale_slot"]`)、扣除它们之后的例外数和连续天数
(扣除后的标记在 `days[披露日]["codes_adj"]`,只列与原始标记不同的基金)。扣除后的口径只看扣除后的标记:例外、待确认
名单和是否有新净值被核验都从扣除后的标记单独重算,不沿用原始口径的名单 —— 原始标记里被「不一致」盖住的待确认项,
扣除后会重新露出来(例如原始 `m--x`、扣除后 `m--p`),那一天扣除后仍不算通过。

模式切换边界(`mode_boundaries`):写权模式运行过之后影子重新取了基线,连续天数(原始与扣除后)都不跨边界累计,
从最近一次边界的 `from_day` 起算。

只读契约:默认只读影子文件。指定 --ledger 时另读正式净值账本，增加冲销明细，不改变验收统计。
不 import 应用模块、不写文件；不输出账户和持仓。
退出码:0 = 已输出;2 = 文件读不了,或文件里没有逐日汇总(v1.15.5 之前写的)。
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from decimal import Decimal, InvalidOperation
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KINDS = (("actual", "净值"), ("ledger", "入账"), ("settle", "结算"), ("pair", "配对"))
CHARS = {"-": "无", "s": "被取代", "b": "基线", "m": "对上", "p": "待确认", "c": "未确认",
         "u": "无预测", "k": "漏记", "x": "不一致"}
OPEN = "p"
BAD = "cukx"
ACTUAL_POS = [key for key, _name in KINDS].index("actual")
SETTLE_POS = [key for key, _name in KINDS].index("settle")


def summarize(data: dict, last: int) -> list[dict]:
    """→ [{day, funds, verified, settled, kinds: {名: {结果: 只数}}, open: [...], bad: [...], late, lag, regress,
    exceptions, stale_slot, bad_adjusted, exceptions_adjusted, open_adjusted, verified_adjusted}],
    按披露日升序。`verified` = 当天新净值被核验并对上的基金只数(净值那一位是「对上」;入账、配对跟着新净值走,
    结算是旧订单的事,都不能单独证明当天有新披露);`settled` = 当天结算对上的基金只数,单独统计。
    `exceptions` = 原始例外项数(即 `bad` 的条数);`stale_slot` = 当天自动归类成「配对旧槽」的配对不一致条数;
    `bad_adjusted` / `exceptions_adjusted` / `open_adjusted` / `verified_adjusted` = 扣除这类不一致之后的例外、待确认项
    与新净值核验只数,只从扣除后的标记重算(见 `_adjusted_view`),不沿用原始口径的名单。"""
    days = data.get("days")
    if not isinstance(days, dict):
        return []
    out = []
    for day in sorted(days)[-last:] if last > 0 else sorted(days):
        bucket = days[day] if isinstance(days[day], dict) else {}
        codes = bucket.get("codes") if isinstance(bucket.get("codes"), dict) else {}
        adjusted = bucket.get("codes_adj") if isinstance(bucket.get("codes_adj"), dict) else {}
        kinds = {name: Counter() for _key, name in KINDS}
        open_items, bad_items = [], []
        verified = settled = 0
        for code in sorted(codes):
            marks = codes[code]
            if not isinstance(marks, str) or len(marks) != len(KINDS):
                continue
            verified += marks[ACTUAL_POS] == "m"
            settled += marks[SETTLE_POS] == "m"
            for (_key, name), char in zip(KINDS, marks):
                if char == "-" or char not in CHARS:
                    continue
                kinds[name][CHARS[char]] += 1
                if char in OPEN:
                    open_items.append(f"{code} {name}:{CHARS[char]}")
                elif char in BAD:
                    bad_items.append(f"{code} {name}:{CHARS[char]}")
        bad_adjusted, open_adjusted, verified_adjusted = _adjusted_view(codes, adjusted)
        late = bucket.get("late") if isinstance(bucket.get("late"), list) and len(bucket.get("late")) == 3 else None
        out.append({"day": day, "funds": len(codes), "verified": verified, "settled": settled,
                    "kinds": {name: dict(c) for name, c in kinds.items() if c},
                    "open": open_items, "bad": bad_items,
                    "late": ({"n": late[0], "avg_s": round(late[1] / late[0], 1) if late[0] else 0.0, "max_s": late[2]}
                             if late else None),
                    "lag": int(bucket.get("lag") or 0), "regress": int(bucket.get("regress") or 0),
                    "exceptions": len(bad_items), "stale_slot": _count(bucket.get("stale_slot")),
                    "bad_adjusted": bad_adjusted, "exceptions_adjusted": len(bad_adjusted),
                    "open_adjusted": open_adjusted, "verified_adjusted": verified_adjusted})
    return out


def _adjusted_view(codes: dict, adjusted: dict) -> tuple[list[str], list[str], int]:
    """扣除配对旧槽之后的口径 →(例外, 待确认, 新净值被核验的基金只数),全部只从扣除后的标记逐位重算。

    每只基金的扣除后标记 = `codes_adj` 里认得出的那一份,没有(或认不出)时才用原始标记。原始标记里一位「不一致」会盖住
    同一位之后的「待确认」(只升不降);扣除后那一位换成「被取代」,之后的待确认就照实记在扣除后的标记里(原始 `m--x`、
    扣除后 `m--p`)—— 所以待确认名单不能沿用原始口径的。"""
    bad, pending, verified = [], [], 0
    for code in sorted(set(codes) | set(adjusted)):
        marks = adjusted.get(code)
        if not isinstance(marks, str) or len(marks) != len(KINDS):
            marks = codes.get(code)
        if not isinstance(marks, str) or len(marks) != len(KINDS):
            continue
        verified += marks[ACTUAL_POS] == "m"
        for (_key, name), char in zip(KINDS, marks):
            if char not in CHARS:
                continue
            if char in OPEN:
                pending.append(f"{code} {name}:{CHARS[char]}")
            elif char in BAD:
                bad.append(f"{code} {name}:{CHARS[char]}")
    return bad, pending, verified


def _count(value) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def boundaries(data: dict) -> list[dict]:
    """影子文件里记下的模式切换边界(按时间先后),只留认得出起算日的。"""
    raw = data.get("mode_boundaries")
    return [b for b in raw if isinstance(b, dict) and isinstance(b.get("from_day"), str) and len(b["from_day"]) == 10] \
        if isinstance(raw, list) else []


def streak_since(data: dict) -> str:
    """连续天数从哪天起算:最近一次模式切换边界的 `from_day`;没有边界 → 空串(不限)。"""
    found = boundaries(data)
    return max(b["from_day"] for b in found) if found else ""


def clean_streak(rows: list[dict], *, adjusted: bool = False, since: str = "") -> int:
    """从最近一天往前数,连续没有例外(未确认 / 无预测 / 漏记 / 不一致)且没有待确认项的披露日数。
    当天没有任何新净值被核验并对上(`verified` 为 0)的日子不是披露日:不计入,也不打断。
    `adjusted` = 扣除自动归类成「配对旧槽」的不一致之后再数:例外、待确认与核验只数全用扣除后的那一套
    (`bad_adjusted` / `open_adjusted` / `verified_adjusted`),不与原始口径混用;
    `since` = 模式切换边界的起算日,更早的日子不数(不跨边界累计)。"""
    bad_key, open_key, verified_key = (("bad_adjusted", "open_adjusted", "verified_adjusted") if adjusted
                                       else ("bad", "open", "verified"))
    streak = 0
    for row in reversed(rows):
        if since and row["day"] < since:
            break
        if row[bad_key] or row[open_key]:
            break
        if row[verified_key] > 0:
            streak += 1
    return streak


def render(rows: list[dict], data: dict) -> str:
    lines = []
    since = streak_since(data)
    for row in rows:
        parts = [f"{row['day']}  基金 {row['funds']}"]
        if not row["verified"]:
            parts.append("没有新净值被核验,不计入披露日" + (f"(结算对上 {row['settled']} 只)" if row["settled"] else ""))
        for name, counts in row["kinds"].items():
            parts.append(name + " " + " ".join(f"{label} {n}" for label, n in sorted(counts.items())))
        if row["late"]:
            parts.append(f"影子晚于正式流程 {row['late']['n']} 条(平均 {row['late']['avg_s']} 秒,最长 {row['late']['max_s']} 秒)")
        if row["lag"] or row["regress"]:
            parts.append(f"拿到旧净值 {row['lag']} 次,上游回退 {row['regress']} 次")
        if row["stale_slot"]:
            parts.append(f"配对旧槽自动归类 {row['stale_slot']} 条")
        lines.append(" | ".join(parts))
        for label, items in (("例外", row["bad"]), ("待确认", row["open"])):
            if items:
                lines.append(f"    {label}({len(items)}): " + ";".join(items[:40]) + (" …" if len(items) > 40 else ""))
        for label, key, raw_key in (("例外", "bad_adjusted", "bad"), ("待确认", "open_adjusted", "open")):
            items = row[key]
            if items != row[raw_key]:
                lines.append(f"    扣除配对旧槽后{label}({len(items)})" + (": " + ";".join(items[:40]) if items else "")
                             + (" …" if len(items) > 40 else ""))
    disclosure_days = sum(1 for row in rows if row["verified"])
    lines.append(f"最近连续没有例外、也没有待确认项的披露日:{clean_streak(rows, since=since)} 个"
                 f"(共列出 {len(rows)} 天,其中有新净值被核验的 {disclosure_days} 天)")
    lines.append(f"例外合计 {sum(row['exceptions'] for row in rows)} 项,其中配对旧槽自动归类 "
                 f"{sum(row['stale_slot'] for row in rows)} 条;扣除后例外 {sum(row['exceptions_adjusted'] for row in rows)} 项,"
                 f"扣除后最近连续披露日:{clean_streak(rows, adjusted=True, since=since)} 个")
    for item in boundaries(data)[-5:]:
        lines.append(f"模式切换边界 {item.get('day')}(原因 {item.get('reason')},写者代次 {item.get('writer_gen')}),"
                     f"连续披露日从 {item['from_day']} 起重新累计")
    unpredicted = [u for u in data.get("unpredicted") or [] if isinstance(u, dict)]
    if unpredicted:
        lines.append(f"配对无预测明细(最近 {min(len(unpredicted), 20)} / {len(unpredicted)} 条):")
        for item in unpredicted[-20:]:
            lines.append(f"    {item.get('code')} 净值日 {item.get('date')} 原因 {item.get('reason')}")
    return "\n".join(lines)


def _withdrawal(event):
    return (event.get("revision_of") == event.get("nav_date") and isinstance(event.get("replaces"), dict)
            and "nav" not in event and "base_nav" not in event)


def _shadow_events(data):
    """同一决定可同时出现在明细、长期例外和冲销摘录，按决定编号只算一次。"""
    records = {}
    for bucket in data["days"].values():
        if isinstance(bucket, dict) and isinstance(bucket.get("retractions"), dict):
            records.update(bucket["retractions"])
    for group in ("decisions", "mismatches"):
        for d in data.get(group) or []:
            if isinstance(d, dict) and d.get("kind") == "ledger" and d.get("events"):
                records[str(d["id"])] = d
    by_code = {}
    for key in sorted(records, key=int):
        d = records[key]
        by_code.setdefault(d["code"], []).extend(d["events"])
    return by_code


def _event_fields(event):
    source = event["replaces"] if _withdrawal(event) else event
    return {"nav_date": event["nav_date"], "booked_date": event.get("booked_date"),
            "gap_from": event.get("gap_from"), "revision_of": event.get("revision_of"),
            **{key: source.get(key) for key in ("nav", "base_nav", "rate", "rate_basis")}}


def _outcome(left, right):
    if not left or not right or len(left) != len(right):
        return "缺对应记录"
    cross_day = False
    for a, b in zip(left, right):
        for field in a:
            if field == "booked_date":
                if not a[field] or not b[field]:
                    return "缺入账日"
                cross_day |= a[field] != b[field]
            elif field in ("nav", "base_nav", "rate") and a[field] is not None and b[field] is not None:
                if Decimal(str(a[field])) != Decimal(str(b[field])):
                    return "内容不同"
            elif a[field] != b[field]:
                return "内容不同"
    return "入账跨日" if cross_day else "一致"


def retraction_details(data, ledger, days):
    """分列各笔事实。最终净值日取冲销后同批的下一笔，另一侧无同日记录就留缺。"""
    shadow = _shadow_events(data)
    funds = ledger["funds"]
    rows = []
    for code in sorted(set(funds) | set(shadow)):
        streams = {"shadow": shadow.get(code, []), "official": funds.get(code, {}).get("events", [])}
        targets = {e["nav_date"] for events in streams.values() for e in events
                   if _withdrawal(e) and e.get("booked_date") in days}
        for day in sorted(targets):
            # 后续净值也可能再被冲销。沿两侧已见到的关联继续找，不能把撤回的中间价当最终值。
            following = {day}
            for current in sorted({e["nav_date"] for events in streams.values() for e in events
                                   if _withdrawal(e)}):
                if current not in following:
                    continue
                following.remove(current)
                for events in streams.values():
                    for i, e in enumerate(events):
                        if e["nav_date"] != current or not _withdrawal(e):
                            continue
                        for after in events[i + 1:]:
                            if after.get("booked_date") != e.get("booked_date"):
                                break
                            if after["nav_date"] > current and after.get("nav") is not None:
                                following.add(after["nav_date"])
                                break
            row = {"code": code, "nav_date": day}
            for name, events in streams.items():
                same = [e for e in events if e["nav_date"] == day]
                row[name] = {
                    "original": [_event_fields(e) for e in same if not _withdrawal(e)],
                    "withdrawal": [_event_fields(e) for e in same if _withdrawal(e)],
                    "final": [_event_fields(e) for e in events if e["nav_date"] in following
                              and not _withdrawal(e)],
                }
            row["comparison"] = {k: _outcome(row["shadow"][k], row["official"][k]) for k in row["shadow"]}
            rows.append(row)
    return rows


def render_retractions(details):
    def describe(events):
        return "、".join(f"{e['nav_date']} 净值 {e['nav']} 入账 {e['booked_date']}" for e in events) or "缺记录"
    lines = ["冲销明细（仅供复核，不改变例外统计；缺记录也可能是明细已裁剪）"]
    for row in details:
        lines.append(f"{row['code']} 净值日 {row['nav_date']}")
        for key, label in (("original", "原笔"), ("withdrawal", "冲销"), ("final", "最终入账")):
            lines.append(f"  {label} | 影子 {describe(row['shadow'][key])} | 正式 {describe(row['official'][key])}"
                         f" | {row['comparison'][key]}")
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="只读:按披露日汇总官净流影子的对账结果")
    parser.add_argument("--file", default=str(ROOT / "data" / "official_stream_shadow.json"), help="影子文件路径")
    parser.add_argument("--last", type=int, default=14, help="只看最近多少个披露日(0 = 全部,默认 14)")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--ledger", type=Path, help="只读正式净值账本，按基金和净值日列出冲销对账明细")
    args = parser.parse_args(argv)
    try:
        data = json.loads(Path(args.file).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"影子文件读不了: {exc}", file=sys.stderr)
        return 2
    if not isinstance(data, dict) or not isinstance(data.get("days"), dict):
        print("文件里没有逐披露日汇总(v1.15.5 之前写的影子文件)", file=sys.stderr)
        return 2
    rows = summarize(data, args.last)
    details = None
    if args.ledger is not None:
        try:
            ledger = json.loads(args.ledger.read_text(encoding="utf-8"))
            details = retraction_details(data, ledger, {row["day"] for row in rows})
        except (OSError, ValueError, TypeError, KeyError, AttributeError, InvalidOperation) as exc:
            print(f"冲销明细无法核对 ({type(exc).__name__})", file=sys.stderr)
            return 2
    if args.json:
        since = streak_since(data)
        print(json.dumps({
            **({"retractions": details} if details is not None else {}),
            "days": rows, "clean_streak": clean_streak(rows, since=since),
            "clean_streak_adjusted": clean_streak(rows, adjusted=True, since=since),
            "exceptions_total": sum(row["exceptions"] for row in rows),
            "stale_slot_total": sum(row["stale_slot"] for row in rows),
            "exceptions_adjusted_total": sum(row["exceptions_adjusted"] for row in rows),
            "streak_since": since, "mode_boundaries": boundaries(data),
        }, ensure_ascii=False))
    else:
        print(render(rows, data))
        if details is not None:
            print(render_retractions(details))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
