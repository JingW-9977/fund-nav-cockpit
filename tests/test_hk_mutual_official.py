"""人民币互认份额：官方记录整理、分红判据、净值日规则、参照指数与今日收益。仅用虚构份额和离线响应。"""
from datetime import date
from decimal import Decimal
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from core import anchor_overrides, config, hk_mutual, mutual_identity
from core.data import FETCHER
from core.engine import official_fetch
from core.engine.monitor import LiveMonitorEngine
from core.user_store import UserStore
from core.valuation import nav_alignment, official_sanity, overseas_sessions, regions
from web import fund_ops
from web.schemas import FundCreatePayload, FundUpdatePayload
from web.services import api_service, fund_service

CNY = "968998"
SIBLING = "968997"
KEY = "9999999998"
TODAY = date(2025, 2, 28)
ENTRY = {"FCODE": CNY, "HKFCODE": KEY, "CURRENCY": "人民币", "SHORTNAME": "示例环球人民币对冲分派",
         "FULLNAME": "示例系列-环球股票基金", "JZRQ": "2025-01-08", "NAV": "1.2060"}
OTHER = {**ENTRY, "FCODE": SIBLING, "HKFCODE": "9999999997", "SHORTNAME": "示例环球人民币累算"}
D = Decimal


def reply(rows, total=None):
    return {"Code": "1", "Data": rows, "TotalCount": len(rows) if total is None else total}


def price_rows(prices, code=CNY, key=KEY):
    return [{"FCODE": code, "HKFCODE": key, "CURRENCY": "元", "PDATE": day, "NAV": nav}
            for day, nav in sorted(prices.items(), reverse=True)]


def sina(window):
    rows = [{"fbrq": day + " 00:00:00", "jjjz": nav, "ljjz": total} for day, (nav, total) in sorted(window.items())]
    return {"result": {"status": {"code": 0}, "data": {"total_num": len(rows), "data": rows}}}


def event(ex, amount, reg="", pay="", ident=None):
    return {"FCODE": CNY, "HKFCODE": KEY, "CURRENCY": "元", "EXDDATE": ex, "REGDATE": reg, "ISSDATE": pay,
            "BONUS": amount, "EID": ident or ex}


PRICES = {"2025-01-02": "1.2000", "2025-01-03": "1.2000", "2025-01-06": "1.1900", "2025-01-07": "1.2019",
          "2025-01-08": "1.2060"}
# 01-06 除息 0.0100：副源把分红记在登记日 01-03，累计净值从那天起比单价高 0.01。
SECONDARY = {"2025-01-02": ("1.2000", "1.2000"), "2025-01-03": ("1.2000", "1.2100"),
             "2025-01-06": ("1.1900", "1.2000"), "2025-01-07": ("1.2019", "1.2119"),
             "2025-01-08": ("1.2060", "1.2160")}


def window(values=SECONDARY):
    return {day: (D(nav), None if total is None else D(total)) for day, (nav, total) in values.items()}


@pytest.fixture()
def feed(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(hk_mutual, "_catalog_memory", None)
    monkeypatch.setattr(hk_mutual, "_catalog_retry", None)
    monkeypatch.setattr(hk_mutual, "_dividend_retry", {})
    payloads = {"MethodFundList": reply([ENTRY, OTHER]), "MethodJZ": reply(price_rows(PRICES)),
                "dividends": reply([event("2025-01-06", "0.0100", "2025-01-03", "2025-01-14")]),
                "secondary": sina(SECONDARY)}

    def get(url, *, params, **kwargs):
        result = Mock(status_code=200, content=b"{}")
        key = params.get("m", "secondary")
        if key == "MethodJZ" and params.get("action") == 3:
            key = "dividends"
        result.json.return_value = payloads[key]
        return result

    monkeypatch.setattr(FETCHER.session, "get", Mock(side_effect=get))
    monkeypatch.setattr(FETCHER.mutual_session, "get", FETCHER.session.get)
    return payloads


@pytest.fixture()
def store(feed):
    handle = UserStore("demo")
    handle.ensure_dirs()
    handle.save_funds([])
    return handle


def rates(rows):
    return {row["FSRQ"]: row["JZZZL"] for row in rows}


# ── 官方记录整理 ─────────────────────────────────────────────────────────────

def test_rows_add_back_verified_dividend_and_leave_cumulative_nav_empty():
    rows = hk_mutual.official_rows(PRICES, [("2025-01-06", "0.0100")], window())
    assert [row["FSRQ"] for row in rows] == sorted(PRICES, reverse=True)
    assert all(row["LJJZ"] == "" for row in rows)
    # 除息日：单价少 0.0100，含息涨幅为 0；无分红的日子核实后给空串。
    # 窗口第二早的 01-03 看不到更早的台阶，不给涨幅；最早的 01-02 只作基准。
    assert rates(rows) == {"2025-01-08": "0.3411", "2025-01-07": "1.0000", "2025-01-06": "0.0000",
                           "2025-01-03": "", "2025-01-02": ""}
    by_day = {row["FSRQ"]: row for row in rows}
    assert by_day["2025-01-06"]["FHFCZ"] == "0.0100" and by_day["2025-01-07"]["FHFCZ"] == ""
    assert "FHFCZ" not in by_day["2025-01-03"] and "FHFCZ" not in by_day["2025-01-02"]


@pytest.mark.parametrize("events, secondary, pending", [
    # 副源有台阶、主源分红表没有：登记日和下一个净值日都存疑。
    ([], SECONDARY, {"2025-01-03", "2025-01-06"}),
    # 主源取不到：无从判断有没有分红。
    (None, SECONDARY, {"2025-01-06", "2025-01-07", "2025-01-08"}),
    # 副源没有覆盖：主源单方面的分红记录也不算核实。
    ([("2025-01-06", "0.0100")], None, {"2025-01-06", "2025-01-07", "2025-01-08"}),
    # 主源记了分红、副源在场却没有对应台阶（或金额对不上）：那天存疑。
    ([("2025-01-06", "0.0100"), ("2025-01-08", "0.0200")], SECONDARY, {"2025-01-08"}),
    # 副源缺一天的累计净值：涉及它的两段都不给。
    ([("2025-01-06", "0.0100")], {**SECONDARY, "2025-01-07": ("1.2019", None)}, {"2025-01-07", "2025-01-08"}),
    # 副源某天单价对不上主源：涉及它的两段都不给。
    ([("2025-01-06", "0.0100")], {**SECONDARY, "2025-01-07": ("1.3000", "1.3100")}, {"2025-01-07", "2025-01-08"}),
])
def test_rows_withhold_rate_when_dividend_evidence_is_incomplete(events, secondary, pending):
    rows = hk_mutual.official_rows(PRICES, events, None if secondary is None else window(secondary))
    early = {"2025-01-02", "2025-01-03"}       # 最早两天本来就不给涨幅
    assert {day for day, rate in rates(rows).items() if rate == ""} - early == pending - early
    assert all(row["DWJZ"] == PRICES[row["FSRQ"]] for row in rows)


def test_rounding_flicker_is_noise_but_persistent_step_is_not():
    prices = {f"2025-01-{day:02d}": "1.0000" for day in (3, 6, 7, 8, 9, 10, 13)}
    flat = {day: ("1.0000", "1.0500") for day in prices}
    flicker = {**flat, "2025-01-08": ("1.0000", "1.0501")}
    assert "" not in list(rates(hk_mutual.official_rows(prices, [], window(flicker))).values())[:-2]
    step = {**flat, **{day: ("1.0000", "1.0501") for day in ("2025-01-08", "2025-01-09", "2025-01-10", "2025-01-13")}}
    unknown = {day for day, rate in rates(hk_mutual.official_rows(prices, [], window(step))).items() if rate == ""}
    # 解释不了的台阶：除息日可能在它之前（副源晚记）到次日（副源记在登记日）之间，整段存疑。
    assert unknown == {"2025-01-03", "2025-01-06", "2025-01-07", "2025-01-08", "2025-01-09"}
    by_day = {row["FSRQ"]: row for row in hk_mutual.official_rows(prices, [], window(step))}
    assert by_day["2025-01-08"]["PENDING"] == "dividend" and "PENDING" not in by_day["2025-01-10"]
    assert hk_mutual.official_rows(prices, None, window(flat))[0]["PENDING"] == "coverage"


def test_step_hidden_behind_missing_secondary_day_still_marks_ex_day():
    # 副源 01-07 缺累计净值，登记日的台阶正好藏在缺口里：01-08 除息日不能被判成「核实过没有分红」。
    prices = {"2025-01-02": "1.2", "2025-01-03": "1.2", "2025-01-06": "1.2", "2025-01-07": "1.2",
              "2025-01-08": "1.19", "2025-01-09": "1.19"}
    hidden = {"2025-01-02": ("1.2", "1.2"), "2025-01-03": ("1.2", "1.2"), "2025-01-06": ("1.2", "1.2"),
              "2025-01-07": ("1.2", None), "2025-01-08": ("1.19", "1.2"), "2025-01-09": ("1.19", "1.2")}
    unknown = rates(hk_mutual.official_rows(prices, [], window(hidden)))
    assert unknown["2025-01-08"] == "" and unknown["2025-01-09"] == ""
    # 主源补上这笔分红后两处对得上：次日恢复可用；除息日的前一天副源仍缺读数，只算证据没取全。
    rows = hk_mutual.official_rows(prices, [("2025-01-08", "0.0100")], window(hidden))
    fixed = {row["FSRQ"]: row for row in rows}
    assert fixed["2025-01-09"]["JZZZL"] == "0.0000"
    assert fixed["2025-01-08"]["JZZZL"] == "" and fixed["2025-01-08"]["PENDING"] == "coverage"


def test_parse_full_record_matches_ordinary_fund_shape():
    rows = hk_mutual.official_rows(PRICES, [("2025-01-06", "0.0100")], window())
    act, diag = official_fetch.parse_official_records(rows, today=TODAY, mutual=True)
    assert act["nav"] == D("1.2060") and act["base_nav"] == D("1.2019") and act["rate"] == 0.3411
    assert act["ljjz"] is None and "prev_ljjz" not in act and "nav_only" not in act
    assert act[mutual_identity.OFFICIAL_SOURCE_KEY] == mutual_identity.OFFICIAL_SOURCE
    assert not mutual_identity.price_only(CNY, act) and mutual_identity.verified_actual(CNY, act) is act
    assert official_sanity.check_label(act, "20250108", act["rate"]) is None
    # 除息日作为最新一天：每份官方日收益按含息涨幅算，不把除息的价差当亏损。
    ex_rows = [row for row in rows if row["FSRQ"] <= "2025-01-06"]
    ex_act, _ = official_fetch.parse_official_records(ex_rows, today=TODAY, mutual=True)
    assert ex_act[official_sanity.NAV_EVENT_KEY] is True and ex_act["rate"] == 0
    assert official_sanity.official_per_share_delta(ex_act) == 0
    assert ex_act["nav"] - ex_act["base_nav"] == D("-0.0100")


def test_unverified_latest_day_has_price_but_no_baseline():
    rows = hk_mutual.official_rows(PRICES, None, window())
    act, _ = official_fetch.parse_official_records(rows, today=TODAY, mutual=True)
    assert act["nav"] == D("1.2060") and act["rate"] is None
    assert "base_nav" not in act and "base_date" not in act
    assert official_sanity.official_per_share_delta(act) is None
    assert not mutual_identity.price_only(CNY, act)
    assert act["rate_pending"] == "coverage"
    disputed = hk_mutual.official_rows(PRICES, [], window())
    disputed = [row for row in disputed if row["FSRQ"] <= "2025-01-06"]
    assert official_fetch.parse_official_records(disputed, today=TODAY, mutual=True)[0]["rate_pending"] == "dividend"
    only, _ = official_fetch.parse_official_records(rows[:1], today=TODAY, mutual=True)
    assert only["nav_only"] is True and mutual_identity.price_only(CNY, only)
    # 没有来源标记的旧缓存不采信，普通基金不受影响。
    legacy = {key: value for key, value in act.items() if key != mutual_identity.OFFICIAL_SOURCE_KEY}
    assert mutual_identity.price_only(CNY, legacy) and not mutual_identity.price_only("990001", legacy)


def test_float_tail_in_upstream_price_is_restored_but_other_long_decimals_rejected(feed):
    assert mutual_identity._nav("0.95009999999999994") == "0.9501"
    assert mutual_identity._nav("1.5876999999999999") == "1.5877"
    assert mutual_identity._nav("12.300000000000001") == "12.3"
    assert mutual_identity._nav("1.2345") == "1.2345"
    for bad in ("0.95012345678912345", "0.00000000000000001", "1e-5", "-1.2", "0", "NaN"):
        with pytest.raises(ValueError):
            mutual_identity._nav(bad)
    # 历史里夹着一行浮点尾巴：整段历史照常可用，不因一行而全部拒收。
    feed["MethodJZ"] = reply(price_rows({**PRICES, "2025-01-02": "1.2000000000000002"}))
    prices, stale = hk_mutual.history(FETCHER.mutual_session, CNY)
    assert not stale and prices["2025-01-02"] == "1.2" and len(prices) == len(PRICES)


# ── 取数、落盘与重启 ─────────────────────────────────────────────────────────

def test_latest_records_survive_restart_and_shadow_reuses_evidence_with_one_request(feed, monkeypatch):
    rows = FETCHER.get_nav_raw(CNY)
    assert rates(rows)["2025-01-06"] == "0.0000" and rows[0]["DWJZ"] == "1.2060"
    session = FETCHER.mutual_session
    session.get.reset_mock()
    # 影子只访问主源一次，副源窗口和分红表读主轮落盘的结果，得到同一份记录。
    assert hk_mutual.shadow_latest(session, CNY, lambda: True) == rows
    assert [call.kwargs["params"].get("m") for call in session.get.call_args_list] == ["MethodJZ"]
    # 分红表六小时内不重取；换进程（清进程内状态）后仍读落盘结果。
    monkeypatch.setattr(hk_mutual, "_catalog_memory", None)
    feed["dividends"] = {}
    session.get.reset_mock()
    assert FETCHER.get_nav_raw(CNY) == rows
    assert not any(call.kwargs["params"].get("action") == 3 for call in session.get.call_args_list)
    # 副源快照过期后，影子按主流程落盘的已核实结论照常给涨幅，与主流程同一规则。
    monkeypatch.setattr(hk_mutual, "_SECONDARY_SHARED", 60)
    now = hk_mutual.time.time() + 61
    monkeypatch.setattr(hk_mutual.time, "time", lambda: now)
    stale = hk_mutual.shadow_latest(session, CNY, lambda: True)
    assert stale[0]["DWJZ"] == "1.2060" and rates(stale)["2025-01-08"] == "0.3411"
    # 连已核实结论也没有时才只剩单价可用。
    (config.DATA_DIR / "hk_mutual" / f"{CNY}.evidence.json").unlink()
    bare = hk_mutual.shadow_latest(session, CNY, lambda: True)
    assert bare[0]["DWJZ"] == "1.2060" and rates(bare)["2025-01-08"] == ""


def test_dividend_table_failure_expiry_and_withdrawal(feed, monkeypatch):
    session = FETCHER.mutual_session
    row = hk_mutual.catalog(session)[CNY]
    now = hk_mutual.time.time()
    monkeypatch.setattr(hk_mutual.time, "time", lambda: now)
    monkeypatch.setattr(hk_mutual.time, "monotonic", lambda: now)
    first = hk_mutual.dividends(session, row)
    assert first == [["2025-01-03", "2025-01-06", "2025-01-14", "0.0100"]]
    # 取数失败：保质期内沿用，超过三天后不再据此判断。
    feed["dividends"] = {}
    now += hk_mutual._DIVIDEND_TTL + 1
    assert hk_mutual.dividends(session, row) == first
    now += hk_mutual._DIVIDEND_MAX_AGE
    assert hk_mutual.dividends(session, row) is None
    assert hk_mutual.dividends(session, row, refresh=False) is None
    # 已核实的事件从上游消失：第一次只记待确认，隔一分钟第二次一致才撤回。
    now += 61
    feed["dividends"] = reply([event("2025-01-06", "0.0100")])
    assert hk_mutual.dividends(session, row) == [["", "2025-01-06", "", "0.0100"]]
    feed["dividends"] = reply([])
    now += hk_mutual._DIVIDEND_TTL + 1
    assert hk_mutual.dividends(session, row) == [["", "2025-01-06", "", "0.0100"]]
    now += 61
    assert hk_mutual.dividends(session, row) == []
    # 别的份额的分红不能记到这只份额上，明确标了外币的也不收；币种留空的同份额分红可以收。
    for bad in ({"FCODE": SIBLING}, {"CURRENCY": "美元"}):
        now += hk_mutual._DIVIDEND_TTL + 1
        feed["dividends"] = reply([{**event("2025-01-06", "0.0200"), **bad}])
        assert hk_mutual.dividends(session, row) == []
    now += hk_mutual._DIVIDEND_TTL + 1
    feed["dividends"] = reply([{**event("2025-01-06", "0.0200"), "CURRENCY": ""},
                               {**event("", "0.0300"), "EID": "no-ex-date"}])     # 缺除息日的行跳过，不拖累整张表
    assert hk_mutual.dividends(session, row) == [["", "2025-01-06", "", "0.0200"]]


def test_same_nav_verified_rate_is_not_downgraded_when_secondary_disappears(feed):
    engine = LiveMonitorEngine()
    verified = engine.get_actual_nav(CNY)
    assert verified["rate"] == 0.3411
    engine._nav_cache_ts[CNY] = 0
    feed["secondary"] = {}
    again = engine.get_actual_nav(CNY, cache={CNY: {"actual": verified}})
    # 副源暂缺：同一笔净值按落盘的已核实结论给出，涨幅、前值、每份分红都不变。
    for key in ("date", "nav", "rate", "base_nav", "base_date", "dividend"):
        assert again[key] == verified[key]
    assert again["mutual_asof"] >= verified["mutual_asof"]
    # 新净值日出现而判据不足时，照常给新净值，不拿旧涨幅顶替。
    feed["MethodJZ"] = reply(price_rows({**PRICES, "2025-01-09": "1.2100"}))
    engine._nav_cache_ts[CNY] = 0
    latest = engine.get_actual_nav(CNY, cache={CNY: {"actual": verified}})
    assert latest["date"] == "2025-01-09" and latest["rate"] is None and "base_nav" not in latest
    assert engine._official_ttl(latest) == engine._NAV_CACHE_TTL_STALE      # 待核实：短周期重取，影子共用
    assert engine._official_ttl({"date": "2025-01-09", "nav": "1", "rate": None}) == engine._nav_cache_ttl("2025-01-09")


def test_new_contradicting_evidence_downgrades_verified_rate(feed):
    engine = LiveMonitorEngine()
    verified = engine.get_actual_nav(CNY)
    assert verified["rate"] == 0.3411
    # 副源后来在最新一天补记了一个主源解释不了的台阶：不再沿用旧涨幅，照实退回待核。
    feed["secondary"] = sina({**SECONDARY, "2025-01-08": ("1.2060", "1.2260")})
    engine._nav_cache_ttl = lambda day: 0
    downgraded = engine.get_actual_nav(CNY, cache={CNY: {"actual": verified}})
    assert downgraded["rate"] is None and downgraded["rate_pending"] == "dividend"


def test_pending_rate_keeps_estimate_slot_for_later_pairing():
    pending = official_fetch.parse_official_records(
        hk_mutual.official_rows(PRICES, None, window()), today=TODAY, mutual=True)[0]
    slot = {"rate": 0.3, "nav_date": "20250108", "source": "拟合(海外)"}
    entry = {"pending_estimates": {"20250108": dict(slot)}}
    assert LiveMonitorEngine._record_error_history(entry, "20250108", None, "拟合(海外)", code=CNY, act=pending) is False
    # 净值已出、涨幅待核：不弹估值槽、不记「官方涨幅不可用」，核实后还能配上。
    assert entry == {"pending_estimates": {"20250108": slot}}


# ── 净值日规则 ───────────────────────────────────────────────────────────────

def test_dealing_days_skip_hong_kong_holidays():
    mode = nav_alignment.us_nav_day_mode(CNY)
    assert mode == nav_alignment.NAV_DAY_MODE_MUTUAL_SAME
    assert nav_alignment.us_nav_day_mode("990001") == nav_alignment.NAV_DAY_MODE_US_SAME
    # 2026-07-01 内地开市、香港放假：这天的场次顺延到 07-02，与次日场次累进同一个净值日。
    assert regions.is_mutual_dealing_day(date(2026, 7, 1)) is False
    assert nav_alignment.us_session_nav_date("20260701", mode) == "20260702"
    assert nav_alignment.us_session_nav_date("20260701", nav_alignment.NAV_DAY_MODE_US_SAME) == "20260701"
    assert overseas_sessions.multi_session_gate("20260702", mode) == "multi_session_target"
    assert overseas_sessions.multi_session_gate("20260702", nav_alignment.NAV_DAY_MODE_US_SAME) is None
    # 内地长假、两地都开市的平常日与普通海外基金一致。
    assert nav_alignment.us_session_nav_date("20261001", mode) == "20261008"
    assert nav_alignment.us_session_nav_date("20261224", mode) == "20261224"
    # 香港休市表没有覆盖的年份退回沪深日历，严格映射则明确未知。
    assert regions.is_mutual_dealing_day(date(2019, 7, 1)) is None
    assert regions.same_or_next_mutual_dealing_day_yyyymmdd("20190701") == "20190701"
    assert overseas_sessions.multi_session_gate("20190702", mode) == "session_calendar_unknown"


def test_mutual_same_day_rule_is_pinned_until_it_gets_a_contract_fingerprint():
    """同日规则对全部互认份额统一生效，没有进净值适用日的契约指纹（首批没有存量估值样本要迁）。

    改这条规则（换默认模式、改顺延口径、给某只份额单独配置）会让已经攒下的估值样本口径变掉，而指纹不变、
    不会触发迁移：先给它补契约指纹和迁移，再改这里钉住的取值。逐只份额是否适用这条规则，登记前用
    `scripts/mutual_anchor_probe.py` 的净值归属日证据核对。
    """
    mode = nav_alignment.NAV_DAY_MODE_MUTUAL_SAME
    assert mode == "mutual_same_day" and mode in nav_alignment.NAV_DAY_MODES
    # 不看逐只配置：任何互认代码都走这一条，指纹里也没有它们。
    assert {nav_alignment.us_nav_day_mode(code) for code in ("968000", CNY, "968999")} == {mode}
    payload = nav_alignment._us_nav_day_mode_contract_payload()
    assert not any(hk_mutual.is_mutual(code) for code in payload["funds"])
    assert not nav_alignment.has_explicit_us_nav_day_config(CNY)
    expected = {
        "20261209": "20261209",     # 两地都开市：当天
        "20261126": "20261126",     # 只有美股休市：仍是当天（没有新场次，不顺延）
        "20261212": "20261214",     # 周六 → 周一
        "20261225": "20261228",     # 香港放假、内地开市 → 下一个两地都开市的日子
        "20261019": "20261020",     # 香港重阳补假
        "20260403": "20260408",     # 香港耶稣受难节连内地清明
        "20261002": "20261008",     # 内地国庆长假、香港开市 → 节后首日
    }
    assert {day: nav_alignment.us_session_nav_date(day, mode) for day in expected} == expected


# ── 参照指数与估值 ───────────────────────────────────────────────────────────

@pytest.fixture()
def overrides(monkeypatch):
    table = {}
    monkeypatch.setattr(anchor_overrides, "load_overrides", lambda: dict(table))
    return table


def held(store, shares=10000, cost=1, code=CNY):
    fund_service.create_fund_entry(FundCreatePayload(code=code, shares=shares, cost=cost, created="2025-01-02"), store)
    return store.load_funds()


def test_strategy_only_from_registered_anchor_with_known_hedge(store, overrides):
    funds = [*held(store), *held(store, code=SIBLING)][-2:]
    engine = LiveMonitorEngine()
    cache = {}
    engine._init_strategies(funds, cache)
    assert not cache[CNY].get("strategy")           # 不按名称、注册地推断
    overrides[CNY] = {"anchor": "usNDX"}
    overrides[SIBLING] = {"anchor": "usNDX"}
    engine._init_strategies(funds, cache)
    assert cache[CNY]["strategy"] == {"algo_id": "INDEX", "anchor": "usNDX", "desc": cache[CNY]["strategy"]["desc"],
                                      "anchor_source": "manual", "fx_hedged": True}
    # 名称没写明对冲方式、登记里也没说：外币口径的指数不能用。
    assert not cache[SIBLING].get("strategy")
    overrides[SIBLING] = {"anchor": "usNDX", "fx_hedge": "unhedged"}
    engine._init_strategies(funds, cache)
    assert cache[SIBLING]["strategy"]["fx_hedged"] is False
    # 旧境内记录没有两地交易日约定，不接管已登记的有效参照。
    overrides[SIBLING] = {"anchor": "sh000300"}
    engine._init_strategies(funds, cache)
    assert cache[SIBLING]["strategy"]["anchor"] == "usNDX" and cache[SIBLING]["strategy"]["fx_hedged"] is False


def test_strategy_changes_clear_samples_but_incomplete_information_keeps_them(store, overrides, monkeypatch):
    funds = held(store)
    engine = LiveMonitorEngine()
    overrides[CNY] = {"anchor": "usNDX"}
    cache = {CNY: {"actual": {"date": "2025-01-08", "nav": D("1.2060"), "nav_only": True}}}
    engine._init_strategies(funds, cache)
    cache[CNY]["error_history"] = [{"date": "20250107", "diff": 0.1}]
    # 登记表读不出、目录暂时不可用：这一轮下不了结论，策略和已攒样本原样保留。
    overrides.clear()
    engine._init_strategies(funds, cache)
    overrides[CNY] = {"anchor": "usNDX"}
    monkeypatch.setattr(hk_mutual, "local_profile", lambda code: None)
    engine._init_strategies(funds, cache)
    assert cache[CNY]["strategy"]["anchor"] == "usNDX" and cache[CNY]["error_history"]
    # 换参照指数是非等价变更：旧样本清掉重攒。
    monkeypatch.undo()
    overrides[CNY] = {"anchor": "usINX", "fx_hedge": "hedged"}
    monkeypatch.setattr(anchor_overrides, "load_overrides", lambda: dict(overrides))
    engine._init_strategies(funds, cache)
    assert cache[CNY]["strategy"]["anchor"] == "usINX" and "error_history" not in cache[CNY]
    # 管理员撤销登记：摘掉策略，官方净值原样保留。
    cache[CNY]["actual"] = {"date": "2025-01-08", "nav": D("1.2060"), "nav_only": True}
    overrides[CNY] = {"anchor": "__restore_auto__", "restore_auto": True, "request_token": "t"}
    engine._init_strategies(funds, cache)
    assert "strategy" not in cache[CNY] and cache[CNY]["actual"]["nav"] == D("1.2060")


def test_hedged_share_ignores_exchange_rate_and_unhedged_share_uses_it(monkeypatch):
    engine = LiveMonitorEngine()
    prices = {"usNDX": {"date": "20250108", "time": "1605", "change_pct": 1.0, "volume": 1}}
    fx = Mock(return_value=(0.5, "USDCNH"))
    monkeypatch.setattr(engine, "_calc_fx_adjustment", fx)
    hedged = {"algo_id": "INDEX", "anchor": "usNDX", "fx_hedged": True}
    assert engine._model_inputs(hedged, prices, {}, True, "20250107", code=CNY) == (1.0, 0.0, None, None)
    fx.assert_not_called()
    unhedged = {**hedged, "fx_hedged": False}
    assert engine._model_inputs(unhedged, prices, {}, True, "20250107", code=CNY)[:3] == (1.5, 0.5, "USDCNH")


def anchored_cache(engine, funds, overrides, anchor="hkHSI", code=CNY):
    overrides[code] = {"anchor": anchor}
    cache = {code: {"actual": engine.get_actual_nav(code)}}
    engine._init_strategies(funds, cache)
    return cache


def test_cold_dashboard_retains_profile_cash_and_unchecked_debit(store, overrides, monkeypatch, tmp_path):
    """首次首页从磁盘恢复份额设置，持仓和关注列表共用未核扣款口径。"""
    from core import quant_cache_store

    monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "quant_engine_cache.json")
    funds = held(store)
    funds[0].update(cash_dividend="0", cash_dividend_date="2025-01-03")
    funds[0]["pending_buys"] = [{"buy_date": "2025-01-07", "buy_amount": "50", "fee_rate": "0",
                                 "src": "dca_prediction", "mutual_hk": KEY}]
    store.save_funds(funds)
    engine = LiveMonitorEngine()
    cache = anchored_cache(engine, funds, overrides)
    config.save_cache(cache)
    quant_cache_store._memo.clear()
    view = config.load_cache_view([CNY])
    row = engine._estimate_fund(funds[0], view, {}, {}, "20250108", set())
    from core.cache_view_capture import publish_cache_view
    from web import cache_state
    from web.services import monitor_service

    def run(funds, store=None):
        publish_cache_view(view)
        return [row], {}, [], {}

    monkeypatch.delitem(cache_state.MONITOR_RESULT_CACHE, store.username, raising=False)
    monkeypatch.setattr(monitor_service.monitor_engine, "run_monitor", run)
    page = api_service.get_dashboard_payload(store, _state_seed={})
    valuation = page["valuation"]["funds"][0]
    position = page["portfolio"]["positions"][0]
    watch = page["watchlist"]["funds"][0]
    assert valuation["mutual_profile"] == watch["mutual_profile"]
    assert valuation["mutual_profile"]["anchor"] == "hkHSI"
    assert position["mutual_cash"]["status"] == "receipt_pending"
    for item in (watch, position):
        assert item["mutual_unchecked_count"] == 1
        assert item["pending_buy_count"] == item["pending_buy_amount"] == 0


def test_estimate_changes_today_only_and_official_nav_replaces_it(store, feed, overrides, monkeypatch):
    from datetime import datetime
    from core.timeutil import BJT

    # 上一官净 1.2000；10,000 份、成本 10,000 元。
    start = {"2026-01-05": "1.1900", "2026-01-06": "1.1900", "2026-01-07": "1.2000"}
    feed["MethodJZ"] = reply(price_rows(start))
    feed["secondary"] = sina({day: (nav, nav) for day, nav in start.items()})
    feed["dividends"] = reply([])
    funds = held(store)
    engine = LiveMonitorEngine()
    cache = anchored_cache(engine, funds, overrides)
    monkeypatch.setattr("core.engine.monitor.today_bjt", lambda: date(2026, 1, 8))
    monkeypatch.setattr("core.engine.monitor._now_bjt", lambda: datetime(2026, 1, 8, 14, 30, tzinfo=BJT))
    quote = {"hkHSI": {"date": "20260108", "time": "1430", "change_pct": 1.0, "volume": 1}}
    row = engine._estimate_fund(funds[0], cache, quote, {}, "20260108", set())
    assert row["est_source"].startswith("拟合") and row["is_today_real"] and not row["no_estimate"]
    assert row["est_rate"] == 1.0 and row["est_nav"] == D("1.2120") and row["daily_est_pnl"] == 120
    assert row["market_val"] == 12000 and row["region"] == "MRF"
    monkeypatch.setattr(fund_ops, "now_bjt", lambda: datetime(2026, 1, 8, 14, 30, tzinfo=BJT))
    item = {**funds[0], "cash_dividend": "0", "cash_dividend_date": "2026-01-07"}
    info = fund_ops.normalize_fund(item, cache)
    # 估值不入账：持有收益只按官方净值 1.2000，仍是 +2,000 元。
    assert info["market_val"] == 12000 and info["pnl_rate"] == pytest.approx(20.0)
    assert info["nav_only"] is False and info["daily_ready"] is True and info["est_rate"] == pytest.approx(0.8403)
    # 同一净值日官方公布 1.2060：官方当日收益 +60 元，估算与官方相差 0.50 个百分点。
    feed["MethodJZ"] = reply(price_rows({**start, "2026-01-08": "1.2060"}))
    feed["secondary"] = sina({day: (nav, nav) for day, nav in {**start, "2026-01-08": "1.2060"}.items()})
    engine._nav_cache_ts[CNY] = 0
    cache[CNY]["actual"] = engine.get_actual_nav(CNY, cache=cache)
    act = cache[CNY]["actual"]
    assert act["rate"] == 0.5 and row["est_rate"] - act["rate"] == pytest.approx(0.5)
    confirmed = engine._estimate_fund(funds[0], cache, quote, {}, "20260108", set())
    assert confirmed["daily_actual_pnl"] == 60 and confirmed["market_val"] == 12060
    info = fund_ops.normalize_fund({**item, "cash_dividend_date": "2026-01-08"}, cache)
    assert info["pnl_rate"] == pytest.approx(20.6)       # 持有收益 +2,060 元，预估与确认不叠加


def test_unregistered_share_shows_official_change_without_estimate(store, feed, monkeypatch):
    funds = held(store)
    engine = LiveMonitorEngine()
    cache = {CNY: {"actual": engine.get_actual_nav(CNY)}}
    engine._init_strategies(funds, cache)
    monkeypatch.setattr("core.engine.monitor.today_bjt", lambda: date(2025, 1, 9))
    quote = {"sh000300": {"date": "20250109", "time": "1430", "change_pct": 3.0, "volume": 1}}
    row = engine._estimate_fund(funds[0], cache, quote, {}, "20250109", set())
    # 不拿行情、零涨跌或旧净值冒充估值：只回显最近一次官方涨跌幅并说明原因。
    assert row["no_estimate"] and row["est_source"] == "官方" and not row["is_today_real"]
    assert row["est_rate"] == pytest.approx(0.3411) and row["est_nav"] == D("1.2060")
    assert "参照指数" in row["confidence_reason"] and "pending_estimates" not in cache[CNY]
    projected, captures, _ = api_service.project_valuation({"results": [row]}, cache, funds)
    assert projected[0]["nav_only"] is False and projected[0]["daily_ready"] is False and not captures
    assert projected[0]["est_rate"] == pytest.approx(0.3411)
    info = fund_ops.normalize_fund(funds[0], cache)
    assert info["est_rate"] == pytest.approx(0.3411) and info["nav"] == D("1.2060")
    assert info["nav_only"] is False and info["daily_ready"] is False


@pytest.mark.parametrize("sale", [0, 4000, 10000])
def test_latest_pending_dividend_with_old_snapshot_is_missing_in_rows_and_summaries(store, monkeypatch, sale):
    from datetime import datetime
    from core import disclosure_timing
    from core.timeutil import BJT

    day = "2026-07-22"
    now = datetime(2026, 7, 22, 18, 30, tzinfo=BJT)
    monkeypatch.setattr(fund_ops, "now_bjt", lambda: now)
    monkeypatch.setattr(disclosure_timing, "mode", lambda: "auto")
    monkeypatch.setattr(disclosure_timing, "read_profiles", lambda codes, d: {
        code: {"lag": 0, "status": "identified", "sample_count": 12} for code in codes})
    prices = {"2026-07-17": "1.00", "2026-07-20": "1.00", "2026-07-21": "1.00", day: "0.99"}
    rows = hk_mutual.official_rows(prices, [(day, "0.01")], window({d: (v, v) for d, v in prices.items()}))
    act = official_fetch.parse_official_records(rows, today=now.date(), mutual=True)[0]
    assert act["rate_pending"] == "dividend" and act["rate"] is None
    strategy = {"anchor": "hkHSI", "algo_id": "INDEX", "fx_hedged": True, "anchor_source": "manual"}
    snapshot = {"date": "20260722", "est_nav": "1.012", "est_rate": 1.2, "daily_est_pnl": "120"}
    cache = {CNY: {"actual": act, "strategy": strategy, "intraday_pnl_snapshot": snapshot}}
    fund = {"code": CNY, "name": "示例人民币", "shares": 10000 - sale, "cost": 1, "total_cost": 10000 - sale,
            "created": "2026-07-20", "cash_dividend": "0", "cash_dividend_date": "2026-07-21"}
    if sale:
        fund["pending_sells"] = [{"sell_date": day, "sell_shares": sale, "allocated_cost": sale}]
    row = {"code": CNY, "name": fund["name"], "official_rate_unusable": True, "is_today_real": False,
           "est_rate": 0, "est_source": "官方"}
    monitor = {"results": [row], "_nav_log_view": {}}
    page = api_service.portfolio_from_positions(fund_ops._build_positions_from_cache(cache, [fund], monitor))
    pos, summary = page["positions"][0], page["summary"]
    assert pos["booking_preview"]["reason"] == "official_pending"
    assert pos["booking_preview"]["amount"] is summary["booking_preview"]["amount"] is None
    assert pos["preview_daily_pnl"] is pos["estimated_daily_pnl"] is pos["official_daily_pnl"] is None
    assert summary["preview_daily_pnl"] is summary["estimated_daily_pnl"] is None
    assert summary["total_rate"] is None
    assert pos["daily_ready"] is True and pos["official_pending"] == "dividend"
    if sale < 10000:
        assert pos["pnl_method"] == "unavailable" and pos["preview_kind"] == "missing"
        assert summary["preview_missing_count"] == 1
    if sale:
        return

    # 下一日有独立实时行情，按除息后已公布的 0.99 元估算，昨日待核不阻断今天；
    # 入账日这边仍等昨日核实，持有收益也不将今日估算或公告分红计入。
    monkeypatch.setattr(fund_ops, "now_bjt", lambda: datetime(2026, 7, 23, 14, 15, tzinfo=BJT))
    monkeypatch.setattr(disclosure_timing, "read_profiles", lambda codes, d: {
        CNY: {"lag": 1, "status": "identified", "sample_count": 12}})
    live = {"code": CNY, "name": fund["name"], "is_today_real": True, "est_rate": 1, "est_source": "拟合"}
    next_day = fund_ops._build_positions_from_cache(cache, [fund], {"results": [live], "_nav_log_view": {}})
    position = next_day["positions"][0]
    assert position["preview_nav_date"] == "2026-07-23"
    assert position["preview_daily_pnl"] == next_day["preview_daily_pnl"] == 99
    assert position["booking_preview"]["reason"] == "official_pending"
    assert next_day["booking_preview"]["amount"] is next_day["total_rate"] is None
    assert position["pnl_method"] == "unavailable"
    live.pop("est_rate")
    incomplete = fund_ops._build_positions_from_cache(cache, [fund], {"results": [live], "_nav_log_view": {}})
    assert incomplete["preview_daily_pnl"] is None


def test_daily_total_includes_ready_share_and_explains_excluded_one(store, feed, overrides, monkeypatch):
    from datetime import datetime
    from core.timeutil import BJT

    days = {"2026-07-17": "0.9900", "2026-07-20": "0.9900", "2026-07-21": "1.0000"}
    feed["MethodJZ"] = reply(price_rows(days))
    feed["secondary"] = sina({day: (nav, nav) for day, nav in days.items()})
    feed["dividends"] = reply([])
    monkeypatch.setattr(fund_ops, "now_bjt", lambda: datetime(2026, 7, 22, 14, 15, tzinfo=BJT))
    funds = held(store)
    ordinary = {"code": "000001", "name": "示例普通", "shares": 90000, "cost": 1, "total_cost": 90000,
                "created": "2025-01-02"}
    engine = LiveMonitorEngine()
    plain = {"actual": {"date": "2026-07-21", "nav": "1", "base_nav": "0.99", "rate": 1}}
    results = [{"code": "000001", "name": "示例普通", "is_today_real": True, "est_nav": "1.01", "est_rate": 1},
               {"code": CNY, "name": "示例", "is_today_real": True, "est_nav": "1.012", "est_rate": 1.2}]
    # 对照组：参照指数没有登记，互认份额不进金额也不进分母。
    cache = {CNY: {"actual": engine.get_actual_nav(CNY)}, "000001": plain}
    control = api_service.portfolio_from_positions(
        fund_ops._build_positions_from_cache(cache, [*funds, ordinary], {"results": results}))["summary"]
    assert control["daily_cost"] == 90000 and control["total_cost"] == 100000
    assert control["preview_daily_pnl"] == 900 and control["preview_daily_pnl_pct"] == 1
    # 参与组：同一日期同一口径合计 +1,020 元、1.02%。
    cache = {**anchored_cache(engine, funds, overrides), "000001": plain}
    mixed = fund_ops._build_positions_from_cache(cache, [*funds, ordinary], {"results": results})
    summary = api_service.portfolio_from_positions(mixed)["summary"]
    assert summary["daily_cost"] == summary["total_cost"] == 100000
    assert summary["preview_daily_pnl"] == 1020 and summary["preview_daily_pnl_pct"] == pytest.approx(1.02)
    assert summary["preview_missing_count"] == summary["daily_pnl_missing_count"] == 0
    by_code = {pos["code"]: pos for pos in mixed["positions"]}
    assert by_code[CNY]["daily_ready"] is True and by_code[CNY]["estimated_daily_pnl"] == 120
    assert "daily_ready" not in by_code["000001"]


# ── 登记入口 ─────────────────────────────────────────────────────────────────

def test_reregister_keeps_compatible_family_unless_explicitly_cleared(store):
    funds = held(store)
    engine = LiveMonitorEngine()
    cache = {}

    def register(anchor, **kwargs):
        fund_service.update_fund_entry(CNY, FundUpdatePayload(anchor=anchor, **kwargs), allow_anchor=True, store=store)
        overrides = anchor_overrides.load_overrides()
        engine._init_mutual_strategy(CNY, funds[0], cache, overrides)
        assert cache[CNY]["strategy"].get("mutual_family") == overrides[CNY].get("family")
        return overrides[CNY].get("family")

    assert register("usNDX", anchor_family="tracking") == "tracking"
    assert register("usNDX") == "tracking"
    assert register("sh000300") == "tracking"
    assert register("sh000300", anchor_family=None) is None
    assert register("mutual_mean", anchor_family="fixed_income") == "fixed_income"
    assert register("mutual_mean") == "fixed_income"
    assert register("sh000300") is None


def test_admin_registers_anchor_and_must_state_hedge_when_name_is_silent(store, monkeypatch):
    saved = {}
    monkeypatch.setattr(anchor_overrides, "set_override", lambda code, entry, **kw: saved.__setitem__(code, entry))
    held(store)
    held(store, code=SIBLING)
    with pytest.raises(HTTPException) as denied:
        fund_service.update_fund_entry(CNY, FundUpdatePayload(anchor="usNDX"), store=store)
    assert denied.value.status_code == 403
    fund_service.update_fund_entry(CNY, FundUpdatePayload(anchor="usNDX"), allow_anchor=True, store=store)
    assert saved[CNY] == {"anchor": "usNDX"}                  # 名称写明对冲，运行时按目录判断
    with pytest.raises(HTTPException, match="对冲"):
        fund_service.update_fund_entry(SIBLING, FundUpdatePayload(anchor="usNDX"), allow_anchor=True, store=store)
    fund_service.update_fund_entry(SIBLING, FundUpdatePayload(anchor="usNDX", anchor_fx_hedge="unhedged"),
                                   allow_anchor=True, store=store)
    assert saved[SIBLING] == {"anchor": "usNDX", "fx_hedge": "unhedged"}
    with pytest.raises(HTTPException, match="汇率"):
        fund_service.update_fund_entry(SIBLING, FundUpdatePayload(anchor="sh000300", anchor_fx_hedge="hedged"),
                                       allow_anchor=True, store=store)
    assert saved[SIBLING] == {"anchor": "usNDX", "fx_hedge": "unhedged"}
    fund_service.update_fund_entry(SIBLING, FundUpdatePayload(anchor="sh000300"), allow_anchor=True, store=store)
    assert saved[SIBLING] == {"anchor": "sh000300", "mutual_alignment": "joint"}
    fund_service.update_fund_entry(SIBLING, FundUpdatePayload(anchor="mutual_mean"), allow_anchor=True, store=store)
    assert saved[SIBLING] == {"anchor": "mutual_mean", "mutual_alignment": "joint"}
    with pytest.raises(HTTPException, match="固收"):
        fund_service.update_fund_entry(SIBLING, FundUpdatePayload(anchor="mutual_mean", anchor_family="tracking"),
                                       allow_anchor=True, store=store)
    fund_service.update_fund_entry(SIBLING, FundUpdatePayload(anchor="mutual_mean", anchor_family="fixed_income"),
                                   allow_anchor=True, store=store)
    assert saved[SIBLING]["family"] == "fixed_income"
    with pytest.raises(HTTPException) as denied:
        fund_service.update_fund_entry(SIBLING, FundUpdatePayload(anchor_family="combination"), store=store)
    assert denied.value.status_code == 403
    fund_service.update_fund_entry(SIBLING, FundUpdatePayload(anchor=""), allow_anchor=True, store=store)
    assert saved[SIBLING]["restore_auto"] is True
    with pytest.raises(HTTPException, match="定投"):
        fund_service.update_fund_entry(CNY, FundUpdatePayload(dca={"freq": "daily", "amount": 1}), store=store)
