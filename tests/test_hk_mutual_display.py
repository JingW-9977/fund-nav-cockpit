"""互认份额官方涨跌幅待核期间的页面估值与展示误差样本。仅用虚构份额与离线数据。"""
import json
from datetime import date, datetime
from decimal import Decimal

import pytest

from core import config, hk_mutual, quant_cache_store
from core.engine import official_fetch
from core.timeutil import BJT
from core.valuation import display_evidence, evidence_gate, nav_alignment
from tests.test_overseas_cumulative_preview import rec, slot
from web.services import api_service

pytestmark = pytest.mark.usefixtures("overseas_calendar_coverage_2026")

CNY = "968998"
NAME = "示例环球股票人民币对冲分派"
D = Decimal
VERSION = "display-test-v1"
# 周一到周四四个净值日；12-09 副源累计净值多出 0.0100，主源分红表没有这一笔。
PRICES = {"2026-12-07": "1.2000", "2026-12-08": "1.2000", "2026-12-09": "1.1900", "2026-12-10": "1.2019"}
FLAT = {day: (nav, nav) for day, nav in PRICES.items()}
STEP = {**FLAT, "2026-12-09": ("1.1900", "1.2000"), "2026-12-10": ("1.2019", "1.2119")}
PAID = [("2026-12-09", "0.0100")]


def closed(day, rate):
    """美股某一场收盘后记下的估值槽，净值适用日规则按互认份额自己的。"""
    return slot({**rec(day, day, rate), "nav_day_mode": nav_alignment.us_nav_day_mode(CNY)})


def window(values):
    return {day: (D(nav), D(total)) for day, (nav, total) in values.items()}


def actual(events, secondary, until=None):
    """走真实的官方记录整理，得到与运行时同形的 actual。"""
    rows = hk_mutual.official_rows(PRICES, events, window(secondary))
    if until:
        rows = [row for row in rows if row["FSRQ"] <= until]
    act, _ = official_fetch.parse_official_records(rows, today=date(2026, 12, 19), mutual=True)
    return act


def cache_for(act, pending=None, **extra):
    entry = {"actual": act, "strategy": {"algo_id": "INDEX", "anchor": "usNDX", "anchor_source": "manual",
                                          "fx_hedged": True}, **extra}
    if pending is not None:
        entry["pending_estimates"] = pending
    return {CNY: entry}


def engine_row(act, **fields):
    """引擎本轮的行：公开 actual（不带内部窗口），其余字段按场景给。"""
    from core.valuation import official_window
    return {"code": CNY, "name": NAME, "region": "MRF", "anchor_code": "usNDX", "shares": "0",
            "actual": official_window.public_actual(act), **fields}


def echoed_row(act):
    """模型此刻没有可用行情（周末、重启后）：回显官方，涨幅又还空着。"""
    return engine_row(act, est_rate=0.0, est_rate_raw=0.0, est_nav=None, est_source="官方",
                      effective_date=act["date"].replace("-", ""), official_rate_unusable=True,
                      is_today_real=False)


def project(monkeypatch, row, cache, *, today, closed=None, inflight=None):
    monkeypatch.setattr(api_service, "today_bjt", lambda: date(int(today[:4]), int(today[4:6]), int(today[6:])))
    monkeypatch.setattr(nav_alignment, "last_closed_us_session", lambda _now=None: closed)
    monkeypatch.setattr(nav_alignment, "us_session_in_progress", lambda _now=None: inflight)
    funds = [{"code": CNY, "name": NAME, "shares": "0", "cost": "0"}]
    return api_service.project_valuation({"results": [row]}, cache, funds)


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", tmp_path / "display_evidence.json")
    monkeypatch.setattr(display_evidence, "_MEM", {"stamp": None, "data": None})
    monkeypatch.setattr(display_evidence, "_LAST_SEEN", {})
    clock = {"now": datetime(2026, 12, 10, 9, 0, tzinfo=BJT)}
    monkeypatch.setattr(display_evidence, "now_bjt", lambda: clock["now"])

    def record(captures, blocked, when=None):
        if when:
            clock["now"] = when
        display_evidence.record_display_batch(captures, display_policy_version=VERSION,
                                              incomparable_dates=blocked)
        return display_evidence.load_display_evidence()
    return record


# ── 页面估值 ────────────────────────────────────────────────────────────────

def test_closed_session_estimate_is_shown_while_official_rate_is_pending(monkeypatch):
    # 周四 12-10 的官方涨跌幅分红待核；周五美股已收盘，估值 +1.25% 已记下。周六打开页面。
    act = actual([], STEP)
    assert act["date"] == "2026-12-10" and act["rate"] is None and act["rate_pending"] == "dividend"
    cache = cache_for(act, {"20261211": closed("20261211", 1.25)})
    funds, captures, blocked = project(monkeypatch, echoed_row(act), cache, today="20261212", closed="20261211")
    row = funds[0]
    # 估值列显示周五的 +1.25%，不被周四那笔待核的官方涨跌幅抹成横线。
    assert (row["est_source"], row["effective_date"], row["est_rate"]) == ("拟合(海外)", "2026-12-11", 1.25)
    assert row["official_rate_unusable"] is False and row["official_pending"] == "dividend"
    # 待核不是「官方涨跌幅不可用」：周四的展示样本不能因此作废。
    assert blocked == {}
    assert captures and captures[0]["est_rate"] == 1.25


def test_mutual_export_uses_visible_closed_session_without_booking_it(monkeypatch):
    import csv
    import io
    from web import fund_ops
    from web.services import export_service

    act = actual([], STEP)
    cache = cache_for(act, {"20261211": closed("20261211", 1.25)})
    row = echoed_row(act)
    funds, *_ = project(monkeypatch, row, cache, today="20261212", closed="20261211")
    monkeypatch.setattr(fund_ops, "now_bjt", lambda: datetime(2026, 12, 12, 15, tzinfo=BJT))
    item = {"code": CNY, "name": NAME, "shares": "100", "total_cost": "100", "cost": "1", "created": "2026-12-07"}
    data = {"results": [row]}
    payload = fund_ops._build_positions_from_cache(cache, [item], data)
    position = payload["positions"][0]
    assert position["est_rate"] == funds[0]["est_rate"] == 1.25
    assert not position["is_today_real"] and position["pnl_method"] == "unavailable"
    monkeypatch.setattr(export_service, "get_monitor_result", lambda **_: data)
    monkeypatch.setattr(fund_ops, "build_positions_payload", lambda *_a, **_kw: payload)
    _, raw = export_service.export_positions_csv(object())
    saved, = list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))))
    assert D(saved["实时涨幅(%)"]) == D("1.25")
    assert saved["收益率(%)"] == "" and saved["今日真实"] == "否"


def test_pending_official_rate_without_estimate_still_shows_a_gap(monkeypatch):
    # 没有别的可展示数值时照旧留空，由页面写明「分红待核」。
    act = actual([], STEP)
    funds, _captures, blocked = project(monkeypatch, echoed_row(act), cache_for(act), today="20261211",
                                        closed="20261210")
    assert funds[0]["est_rate"] is None and funds[0]["est_source"] == "官方"
    assert funds[0]["official_pending"] == "dividend"
    assert blocked == {}


def test_ordinary_fund_with_broken_official_rate_keeps_old_handling(monkeypatch):
    # 普通基金缺涨幅是上游记录坏了，仍按「官方涨跌幅不可用」留空并记诊断。
    act = {"date": "2026-12-10", "nav": "1.2019", "base_nav": "1.1900", "rate": None}
    row = {"code": "990001", "name": "示例沪深300指数", "region": "A", "actual": act, "est_rate": 0.0,
           "est_rate_raw": 0.0, "est_source": "官方", "effective_date": "20261210",
           "official_rate_unusable": True}
    monkeypatch.setattr(api_service, "today_bjt", lambda: date(2026, 12, 11))
    funds, _captures, blocked = api_service.project_valuation(
        {"results": [row]}, {"990001": {"actual": act}}, [{"code": "990001", "name": row["name"]}])
    assert funds[0]["est_rate"] is None and funds[0]["official_rate_unusable"] is True
    assert blocked == {"990001": {"20261210": "official_label_unusable"}}
    assert "_official_window" not in funds[0]


# ── 展示误差样本 ────────────────────────────────────────────────────────────

def shown(act, target, rate, pending=True):
    """页面当时展示的估值行（收盘后）。"""
    return engine_row(act, est_rate=rate, est_rate_raw=rate, est_source="拟合(海外)",
                      effective_date=target, is_today_real=False, _display_pending=pending)


def test_display_sample_waits_for_pending_rate_and_pairs_after_verification(monkeypatch, ledger):
    before = actual([], FLAT, until="2026-12-08")
    cache = cache_for(before, {"20261209": closed("20261209", 0.45)})
    _f, captures, blocked = project(monkeypatch, shown(before, "20261209", 0.45), cache, today="20261210",
                                    closed="20261209")
    state = ledger(captures, blocked)
    assert list(state["pending"][CNY]) == ["20261209"]
    # 12-09 净值公布，两处来源在分红上对不上：样本留着等核实，不记「官方涨跌幅不可用」。
    pending_act = actual([], STEP, until="2026-12-09")
    assert pending_act["rate"] is None
    cache = cache_for(pending_act, {"20261209": closed("20261209", 0.45)})
    _f, captures, blocked = project(monkeypatch, echoed_row(pending_act), cache, today="20261210",
                                    closed="20261209")
    state = ledger(captures, blocked, datetime(2026, 12, 10, 20, 0, tzinfo=BJT))
    assert list(state["pending"][CNY]) == ["20261209"] and CNY not in state["diagnostics"]
    # 五分钟后主源分红表补上这一笔：按含息涨幅配对。
    verified = actual(PAID, STEP, until="2026-12-09")
    assert verified["rate"] == pytest.approx(0.0)
    _f, captures, blocked = project(monkeypatch, engine_row(
        verified, est_rate=0.0, est_rate_raw=0.0, est_source="官方", effective_date="20261209"),
        cache_for(verified), today="20261210", closed="20261209")
    state = ledger(captures, blocked, datetime(2026, 12, 10, 20, 5, tzinfo=BJT))
    assert CNY not in state["pending"] and CNY not in state["diagnostics"]
    assert [(r["date"], r["estimate"], r["official"], r["diff"]) for r in state["history"][CNY]] == [
        ("2026-12-09", 0.45, 0.0, 0.45)]


def test_pending_day_survives_next_disclosure_and_is_backfilled(monkeypatch, ledger):
    before = actual([], FLAT, until="2026-12-08")
    cache = cache_for(before, {"20261209": closed("20261209", 0.45)})
    _f, captures, blocked = project(monkeypatch, shown(before, "20261209", 0.45), cache, today="20261210",
                                    closed="20261209")
    ledger(captures, blocked)
    # 12-10 净值先公布，12-09 仍分红待核（主源分红表常滞后数日）：12-09 的样本不能按「跳过」作废。
    later = actual([], STEP)
    assert later["date"] == "2026-12-10" and later["official_window"]["20261209"] is None
    _f, captures, blocked = project(monkeypatch, echoed_row(later), cache_for(later), today="20261211",
                                    closed="20261210")
    state = ledger(captures, blocked, datetime(2026, 12, 11, 20, 0, tzinfo=BJT))
    assert list(state["pending"][CNY]) == ["20261209"] and CNY not in state["diagnostics"]
    # 同一状态再来一轮不触发写盘。
    assert display_evidence.record_display_batch(captures, display_policy_version=VERSION,
                                                 incomparable_dates=blocked) is False
    # 分红核实后 12-09、12-10 都有了含息涨幅：12-09 按窗口里的涨幅补配，前值取当天的前一净值。
    done = actual(PAID, STEP)
    assert done["official_window"]["20261209"] == pytest.approx(0.0) and done["rate"] == pytest.approx(1.0)
    _f, captures, blocked = project(monkeypatch, engine_row(
        done, est_rate=1.0, est_rate_raw=1.0, est_source="官方", effective_date="20261210"),
        cache_for(done), today="20261211", closed="20261210")
    state = ledger(captures, blocked, datetime(2026, 12, 12, 9, 0, tzinfo=BJT))
    assert CNY not in state["pending"] and CNY not in state["diagnostics"]
    assert [(r["date"], r["estimate"], r["official"], r["official_base_nav"]) for r in state["history"][CNY]] == [
        ("2026-12-09", 0.45, 0.0, "1.2000")]


def test_backfilled_day_respects_learning_gate_diagnosis(monkeypatch, ledger):
    before = actual([], FLAT, until="2026-12-08")
    cache = cache_for(before, {"20261209": closed("20261209", 0.45)})
    _f, captures, blocked = project(monkeypatch, shown(before, "20261209", 0.45), cache, today="20261210",
                                    closed="20261209")
    ledger(captures, blocked)
    # 训练侧对 12-09 记了多场不可比：补配时同样只记诊断，不进展示误差。
    done = actual(PAID, STEP)
    cache = cache_for(done, multi_session_diag=[{"date": "2026-12-09", "block": "official_nav_gap"}])
    _f, captures, blocked = project(monkeypatch, engine_row(
        done, est_rate=1.0, est_rate_raw=1.0, est_source="官方", effective_date="20261210"),
        cache, today="20261211", closed="20261210")
    state = ledger(captures, blocked, datetime(2026, 12, 12, 9, 0, tzinfo=BJT))
    assert CNY not in state["pending"] and CNY not in state["history"]
    assert [(r["date"], r["reason"], r["block"]) for r in state["diagnostics"][CNY]] == [
        ("20261209", "multi_session_incomparable", "official_nav_gap")]


def test_day_missing_from_official_list_is_still_dropped_as_skipped(monkeypatch, ledger):
    # 官方列表里根本没有的净值日（份额当天没有披露）照旧按跳过收尾，不无限期留着。
    before = actual([], FLAT, until="2026-12-08")
    _f, captures, blocked = project(monkeypatch, shown(before, "20261209", 0.45), cache_for(
        before, {"20261209": closed("20261209", 0.45)}), today="20261210", closed="20261209")
    ledger(captures, blocked)
    rows = [row for row in hk_mutual.official_rows(PRICES, [], window(FLAT)) if row["FSRQ"] != "2026-12-09"]
    skipped, _ = official_fetch.parse_official_records(rows, today=date(2026, 12, 19), mutual=True)
    assert "20261209" not in skipped["official_window"]
    _f, captures, blocked = project(monkeypatch, engine_row(
        skipped, est_rate=skipped["rate"], est_rate_raw=skipped["rate"], est_source="官方",
        effective_date="20261210"), cache_for(skipped), today="20261211", closed="20261210")
    state = ledger(captures, blocked, datetime(2026, 12, 12, 9, 0, tzinfo=BJT))
    assert CNY not in state["pending"]
    assert [(r["date"], r["reason"]) for r in state["diagnostics"][CNY]] == [("20261209", "official_skipped_pending")]


def test_pending_days_resume_after_restart(monkeypatch, ledger):
    # 待核期间服务重启：账本从盘上续接，核实后照常补配。
    before = actual([], FLAT, until="2026-12-08")
    _f, captures, blocked = project(monkeypatch, shown(before, "20261209", 0.45), cache_for(
        before, {"20261209": closed("20261209", 0.45)}), today="20261210", closed="20261209")
    ledger(captures, blocked)
    later = actual([], STEP)
    _f, captures, blocked = project(monkeypatch, echoed_row(later), cache_for(later), today="20261211",
                                    closed="20261210")
    ledger(captures, blocked, datetime(2026, 12, 11, 20, 0, tzinfo=BJT))
    monkeypatch.setattr(display_evidence, "_MEM", {"stamp": None, "data": None})
    monkeypatch.setattr(display_evidence, "_LAST_SEEN", {})
    done = actual(PAID, STEP)
    _f, captures, blocked = project(monkeypatch, engine_row(
        done, est_rate=1.0, est_rate_raw=1.0, est_source="官方", effective_date="20261210"),
        cache_for(done), today="20261211", closed="20261210")
    state = ledger(captures, blocked, datetime(2026, 12, 12, 9, 0, tzinfo=BJT))
    assert [(r["date"], r["official"]) for r in state["history"][CNY]] == [("2026-12-09", 0.0)]


def test_ordinary_overseas_estimate_is_not_blanked_but_bad_label_stays_blocked(monkeypatch):
    # 普通海外基金同一处投影：周四的官方涨跌幅与净值对不上（引擎判不可用），周五收盘估值已记下。
    code, name = "990002", "示例纳斯达克100指数(QDII)A"
    mode = nav_alignment.us_nav_day_mode(code)
    act = {"date": "2026-12-10", "nav": "1.2019", "base_nav": "1.1900", "rate": 9.99}
    entry = {"actual": act, "strategy": {"algo_id": "INDEX", "anchor": "usIXIC"},
             "pending_estimates": {"20261211": slot({**rec("20261211", "20261211", 1.25), "nav_day_mode": mode})}}
    row = {"code": code, "name": name, "region": "US", "anchor_code": "usIXIC", "shares": "0", "actual": act,
           "est_rate": 0.0, "est_rate_raw": 0.0, "est_source": "官方", "effective_date": "20261210",
           "official_rate_unusable": True, "is_today_real": False}
    monkeypatch.setattr(api_service, "today_bjt", lambda: date(2026, 12, 12))
    monkeypatch.setattr(nav_alignment, "last_closed_us_session", lambda _now=None: "20261211")
    monkeypatch.setattr(nav_alignment, "us_session_in_progress", lambda _now=None: None)
    funds, captures, blocked = api_service.project_valuation(
        {"results": [row]}, {code: entry}, [{"code": code, "name": name}])
    # 页面展示的是周五的估值；周四那笔坏涨跌幅仍不能作展示误差的标签。
    assert (funds[0]["est_source"], funds[0]["effective_date"], funds[0]["est_rate"]) == (
        "拟合(海外)", "2026-12-11", 1.25)
    assert funds[0]["official_rate_unusable"] is False
    assert blocked == {code: {"20261210": "official_label_unusable"}}
    assert "_official_window" not in captures[0]


# ── 共享证据闸：旧基底带来的逐日结论不能写进展示账本 ─────────────────────────────

@pytest.fixture
def gated(ledger, monkeypatch):
    """经共享证据闸写展示账本；``disk["actual"]`` 是盘上这只份额当前的官方记录（写盘再读回的形态）。"""
    disk = {}
    monkeypatch.setattr(quant_cache_store, "read_cache_at", lambda path, codes=None, *, active_cache_file=None: {
        code: {"actual": json.loads(json.dumps(disk["actual"], default=str))} for code in (codes or ()) if code == CNY})
    monkeypatch.setattr(config, "cache_entry_file_identities", lambda codes: tuple((code, "new") for code in codes))

    def record(captures, blocked, *, identities=None):
        evidence_gate.record_display_batch(captures, display_policy_version=VERSION, incomparable_dates=blocked,
                                           identities=identities)
        return display_evidence.load_display_evidence()
    return disk, record


def waiting_sample(monkeypatch, ledger):
    before = actual([], FLAT, until="2026-12-08")
    _f, captures, blocked = project(monkeypatch, shown(before, "20261209", 0.45), cache_for(
        before, {"20261209": closed("20261209", 0.45)}), today="20261210", closed="20261209")
    ledger(captures, blocked)


def verified_batch(monkeypatch):
    done = actual(PAID, STEP)
    _f, captures, blocked = project(monkeypatch, engine_row(
        done, est_rate=1.0, est_rate_raw=1.0, est_source="官方", effective_date="20261210"),
        cache_for(done), today="20261211", closed="20261210")
    return done, captures, blocked


@pytest.mark.parametrize("stale", ["missing_day", "old_rate", "not_carried", "pending_again"])
def test_gate_rejects_stale_daily_conclusions_then_pairs_from_current_ones(monkeypatch, ledger, gated, stale):
    disk, record = gated
    waiting_sample(monkeypatch, ledger)
    disk["actual"], captures, blocked = verified_batch(monkeypatch)
    # 另一个进程手里的旧基底：最新净值和公开字段都与盘上相同，只有更早的 12-09 不一样。
    old = json.loads(json.dumps(captures, default=str))
    if stale == "missing_day":
        old[0]["_official_window"].pop("20261209")
    elif stale == "old_rate":
        old[0]["_official_window"]["20261209"]["rate"] = 2.0
    elif stale == "not_carried":
        old[0].pop("_official_window")
    else:
        old[0]["_official_window"]["20261209"]["rate"] = None
    with pytest.raises(evidence_gate.EvidenceGateRejected) as rejected:
        record(old, blocked, identities={CNY: "old"})
    assert rejected.value.reasons == {CNY: evidence_gate.REASON_ACTUAL_CHANGED}
    state = display_evidence.load_display_evidence()
    assert list(state["pending"][CNY]) == ["20261209"] and CNY not in state["history"]
    assert CNY not in state["diagnostics"]
    # 盘上这一份（经进程间转发后也一样）照常补配，官方涨跌幅是核实后的 0%。
    state = record(json.loads(json.dumps(captures, default=str)), blocked, identities={CNY: "old"})
    assert [(r["date"], r["official"]) for r in state["history"][CNY]] == [("2026-12-09", 0.0)]
    assert CNY not in state["pending"] and CNY not in state["diagnostics"]


def test_gate_skips_the_comparison_when_shard_identity_is_unchanged(monkeypatch, ledger, gated):
    disk, record = gated
    waiting_sample(monkeypatch, ledger)
    disk["actual"], captures, blocked = verified_batch(monkeypatch)
    monkeypatch.setattr(quant_cache_store, "read_cache_at", lambda *a, **k: pytest.fail("身份没变不该读正文"))
    state = record(captures, blocked, identities={CNY: "new"})
    assert [(r["date"], r["official"]) for r in state["history"][CNY]] == [("2026-12-09", 0.0)]


def test_gate_leaves_ordinary_funds_on_the_old_criterion(monkeypatch, ledger):
    # 普通基金的行即使带着同名字段也不核：只比公开的官方记录。
    act = {"date": "2026-12-10", "nav": "1.2019", "base_nav": "1.1900", "rate": 1.0, "base_date": "2026-12-09"}
    monkeypatch.setattr(quant_cache_store, "read_cache_at", lambda path, codes=None, *, active_cache_file=None: {
        "990001": {"actual": dict(act, official_window={"20261209": 0.5, "20261210": 1.0})}})
    row = {"code": "990001", "actual": act, "est_rate": 1.0, "est_source": "官方", "effective_date": "20261210",
           "_official_window": {"20261209": {"rate": 9.0, "base_nav": "1.0"}}}
    assert evidence_gate.check([row], display_policy_version=VERSION) == {}


def test_earlier_day_is_paired_while_latest_day_still_waits_for_market_close(ledger):
    # 港股指数作参照的份额：12-10 的官方净值在港股收盘前就到了，那一天的展示样本还在等收盘后的展示。
    def hk_row(day, **fields):
        return {"code": CNY, "name": NAME, "anchor_code": "hkHSI", "effective_date": day, **fields}

    def official(window):
        act = {"date": "2026-12-10", "nav": "1.2019", "base_nav": "1.1900", "rate": 1.0}
        return hk_row("20261210", actual=act, est_rate=1.0, est_source="官方", _official_window=window)

    base = {"date": "2026-12-08", "nav": "1.2000", "base_nav": "1.2000", "rate": 0.0}
    ledger([hk_row("20261209", actual=base, est_rate=0.45, est_source="拟合", _display_pending=True)], {},
           datetime(2026, 12, 9, 16, 30, tzinfo=BJT))
    ledger([hk_row("20261210", actual=base, est_rate=0.3, est_source="拟合", _display_pending=True)], {},
           datetime(2026, 12, 10, 11, 0, tzinfo=BJT))
    waiting = {"20261209": {"rate": None, "base_nav": "1.2000"}, "20261210": {"rate": 1.0, "base_nav": "1.1900"}}
    state = ledger([official(waiting)], {}, datetime(2026, 12, 10, 14, 0, tzinfo=BJT))
    assert sorted(state["pending"][CNY]) == ["20261209", "20261210"]
    assert state["pending"][CNY]["20261210"][VERSION]["official"]["rate"] == 1.0
    # 12-09 核实了：不等 12-10 收盘，这一轮就补配；12-10 继续等收盘后的展示。
    verified = {**waiting, "20261209": {"rate": 0.0, "base_nav": "1.2000"}}
    assert display_evidence.record_display_batch([official(verified)], display_policy_version=VERSION) is True
    state = display_evidence.load_display_evidence()
    assert [(r["date"], r["estimate"], r["official"]) for r in state["history"][CNY]] == [("2026-12-09", 0.45, 0.0)]
    assert list(state["pending"][CNY]) == ["20261210"]
    # 同一状态再来一轮不写盘；没带逐日结论的行（普通基金）这种时候照旧不写。
    assert display_evidence.record_display_batch([official(verified)], display_policy_version=VERSION) is False


@pytest.mark.parametrize("entry", [{}, {"strategy": {}}, {"actual": None}, {"actual": []}])
def test_gate_rejects_missing_official_block_in_existing_shard(monkeypatch, ledger, gated, entry):
    _disk, record = gated
    waiting_sample(monkeypatch, ledger)
    _done, captures, blocked = verified_batch(monkeypatch)
    monkeypatch.setattr(quant_cache_store, "read_cache_at", lambda *a, **k: {CNY: entry})
    with pytest.raises(evidence_gate.EvidenceGateRejected):
        record(captures, blocked, identities={CNY: "old"})
    state = display_evidence.load_display_evidence()
    assert list(state["pending"][CNY]) == ["20261209"] and not state["diagnostics"]
    # 整条记录不存在仍遵守原有无从核对的规则。
    monkeypatch.setattr(quant_cache_store, "read_cache_at", lambda *a, **k: {})
    assert evidence_gate.check(captures) == {}


def test_gate_compares_base_nav_numerically(monkeypatch, ledger, gated):
    disk, record = gated
    waiting_sample(monkeypatch, ledger)
    disk["actual"], captures, blocked = verified_batch(monkeypatch)
    captures[0]["_official_window"]["20261209"]["base_nav"] = "1.2"
    state = record(captures, blocked, identities={CNY: "old"})
    assert state["history"][CNY][0]["official"] == 0.0
    captures[0]["_official_window"]["20261209"]["base_nav"] = "1.2001"
    with pytest.raises(evidence_gate.EvidenceGateRejected):
        record(captures, blocked, identities={CNY: "old"})
