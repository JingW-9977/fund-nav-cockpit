"""v1.14.3:改定投计划不影响还没补记的旧扣款(写入侧 dca_prev + 对账脚本逐段取计划)。

对账脚本每天凌晨才把前一天的扣款补记进来。此前改金额 / 频率后,还没补记的旧日期按新计划算;清除计划连游标一起删,
那几笔再也不会生成。现在改动当天及之前的扣款按改动前的计划记,新计划从次日起生效。
"""
import threading
from copy import deepcopy
from datetime import date
from types import SimpleNamespace

import pytest

from core.money import subscription_shares
from scripts import dca_reconcile as dca
from scripts.dca_reconcile import _FEE, _drop_prev_segments, compute_planned
from tests.test_dca_reconcile import _held_item, _qdii_item, nr
from web.decimal_utils import D
from web.services.fund_service import _apply_dca_change

TODAY = "2026-05-22"
OLD = {"amount": D("500.00"), "freq": "daily"}
NEW = {"amount": D("800.00"), "freq": "daily"}
BUY_ROW = {"type": "buy", "date": "2026-05-01", "shares": "1", "nav": "3"}


def _row(**over):
    row = {"code": "160213", "dca": dict(OLD), "dca_last": "2026-05-20"}
    row.update(over)
    return row


def _shares(amount, dwjz, fee=_FEE):
    return subscription_shares(D(str(amount)), fee, D(str(dwjz)))[2]


# ── 写入侧:fund_service._apply_dca_change ───────────────────────────────────

class TestApplyDcaChange:
    def test_edit_with_unreconciled_days_keeps_old_plan_until_today(self):
        row = _row()
        _apply_dca_change(row, dict(NEW), TODAY)
        assert row["dca"] == NEW and row["dca_last"] == "2026-05-20"
        assert row["dca_prev"] == [{"amount": D("500.00"), "freq": "daily", "until": TODAY}]

    def test_weekly_plan_keeps_its_day(self):
        row = _row(dca={"amount": D("500.00"), "freq": "weekly", "day": 3})
        _apply_dca_change(row, dict(NEW), TODAY)
        assert row["dca_prev"] == [{"amount": D("500.00"), "freq": "weekly", "day": 3, "until": TODAY}]

    def test_clear_with_unreconciled_days_keeps_cursor_and_old_plan(self):
        row = _row()
        _apply_dca_change(row, {}, TODAY)
        assert "dca" not in row and row["dca_last"] == "2026-05-20"
        assert row["dca_prev"] == [{"amount": D("500.00"), "freq": "daily", "until": TODAY}]

    @pytest.mark.parametrize("cursor", [TODAY, None, "not-a-date", "2026-06-01"])
    def test_nothing_to_preserve_behaves_as_before(self, cursor):
        # 游标已到今天 / 没有 / 读不出 / 在未来:没有待补的部分
        edited = _row(dca_last=cursor) if cursor is not None else {"code": "160213", "dca": dict(OLD)}
        before_cursor = edited.get("dca_last")
        _apply_dca_change(edited, dict(NEW), TODAY)
        assert edited["dca"] == NEW and "dca_prev" not in edited and edited.get("dca_last") == before_cursor   # 改:游标原样
        cleared = _row(dca_last=cursor) if cursor is not None else {"code": "160213", "dca": dict(OLD)}
        _apply_dca_change(cleared, {}, TODAY)
        assert not {"dca", "dca_last", "dca_prev"} & set(cleared)                                             # 清:全删

    def test_enable_without_old_plan_resets_stale_cursor(self):
        row = {"code": "160213", "dca_last": "2026-05-20"}
        _apply_dca_change(row, dict(NEW), TODAY)
        assert row == {"code": "160213", "dca": NEW}

    def test_reenable_while_old_plan_still_unreconciled_marks_the_gap(self):
        # 前天清除(旧计划记到 05-20),今天重新启用:05-21、05-22 这两天没有计划
        row = {"code": "160213", "dca_last": "2026-05-19",
               "dca_prev": [{"amount": D("500.00"), "freq": "daily", "until": "2026-05-20"}]}
        _apply_dca_change(row, dict(NEW), TODAY)
        assert row["dca"] == NEW and row["dca_last"] == "2026-05-19"
        assert row["dca_prev"] == [{"amount": D("500.00"), "freq": "daily", "until": "2026-05-20"}, {"until": TODAY}]

    def test_same_day_changes_record_only_the_plan_in_force_at_start_of_day(self):
        row = _row()
        _apply_dca_change(row, dict(NEW), TODAY)
        _apply_dca_change(row, {"amount": D("900.00"), "freq": "weekly", "day": 2}, TODAY)
        _apply_dca_change(row, {}, TODAY)
        _apply_dca_change(row, dict(NEW), TODAY)
        assert row["dca"] == NEW
        assert row["dca_prev"] == [{"amount": D("500.00"), "freq": "daily", "until": TODAY}]

    @pytest.mark.parametrize("same", [
        {"amount": D("500.00"), "freq": "daily"},
        {"amount": 500, "freq": "daily", "day": 3},          # daily 没有执行日,带了也算同一份
        {"amount": "500", "freq": "daily"},
    ])
    def test_resaving_identical_plan_changes_nothing(self, same):
        row = _row()
        before = deepcopy(row)
        _apply_dca_change(row, same, TODAY)
        assert row == before

    def test_weekly_day_text_and_number_are_the_same_plan(self):
        row = _row(dca={"amount": D("500.00"), "freq": "weekly", "day": "3"})
        before = deepcopy(row)
        _apply_dca_change(row, {"amount": D("500.00"), "freq": "weekly", "day": 3}, TODAY)
        assert row == before

    @pytest.mark.parametrize("broken", [{"amount": "坏值", "freq": "daily"}, {"amount": 500, "freq": "bogus"},
                                        {"amount": 500, "freq": "weekly", "day": "x"}, "not-a-dict",
                                        # fix_incremental P2:执行日越界 / 缺失的旧计划,对账脚本同样判非法
                                        {"amount": 500, "freq": "weekly", "day": 8}, {"amount": 500, "freq": "weekly"},
                                        {"amount": 500, "freq": "monthly", "day": 29}, {"amount": 500, "freq": "weekly", "day": 0},
                                        {"amount": 500, "freq": "weekly", "day": 1.5}, {"amount": 500, "freq": "weekly", "day": True}])
    def test_unusable_old_plan_is_not_recorded(self, broken):
        # 读不出的旧计划生成不了任何买入:不记成旧计划段(否则对账脚本会一直判非法、新计划也跟着停摆)
        row = _row(dca=broken)
        _apply_dca_change(row, dict(NEW), TODAY)
        assert row["dca"] == NEW and "dca_prev" not in row and row["dca_last"] == "2026-05-20"


def test_write_side_and_reconcile_agree_on_which_plans_are_usable():
    """fix_incremental P2:把每周第 8 天改成合法日期后,非法的旧计划不得进 dca_prev —— 否则对账脚本一直判非法、新计划停摆。"""
    row = _held_item(history=[BUY_ROW], dca={"amount": 500, "freq": "weekly", "day": 8}, dca_last="2026-05-20")
    _apply_dca_change(row, {"amount": D("500.00"), "freq": "weekly", "day": 5}, TODAY)
    assert "dca_prev" not in row
    result = compute_planned(row, NAVS_FOR_FIX, today_str="2026-05-26")
    assert not result.get("invalid") and [b["date"] for b in result["planned"]] == ["2026-05-22"]      # 05-22 是周五


NAVS_FOR_FIX = nr(("2026-05-20", "3.0"), ("2026-05-21", "3.0"), ("2026-05-22", "3.0"), ("2026-05-25", "3.0"))


# ── 对账脚本:compute_planned 逐段取计划 ─────────────────────────────────────

NAVS = nr(("2026-05-20", "3.0"), ("2026-05-21", "3.0"), ("2026-05-22", "3.0"), ("2026-05-25", "3.0"))


def _domestic(**over):
    base = dict(history=[BUY_ROW], dca={"amount": 800, "freq": "daily"}, dca_last="2026-05-20",
                dca_prev=[{"amount": "500.00", "freq": "daily", "until": "2026-05-21"}])
    base.update(over)
    return _held_item(**base)


def _summary(result):
    return [(b["date"], b["amount"], b["shares"]) for b in result["planned"]]


class TestDomesticSegments:
    def test_days_up_to_change_day_use_old_amount_later_days_use_new(self):
        r = compute_planned(_domestic(), NAVS, today_str="2026-05-26")
        assert _summary(r) == [("2026-05-21", D("500.00"), _shares(500, 3)),
                               ("2026-05-22", D("800.00"), _shares(800, 3)),
                               ("2026-05-25", D("800.00"), _shares(800, 3))]
        assert r["prev_done"] == "2026-05-21" and r["new_last"] == "2026-05-25"

    def test_without_dca_prev_result_is_unchanged(self):
        r = compute_planned(_domestic(dca_prev=None), NAVS, today_str="2026-05-26")
        assert [(d, a) for d, a, _s in _summary(r)] == [("2026-05-21", D("800.00")), ("2026-05-22", D("800.00")),
                                                        ("2026-05-25", D("800.00"))]
        assert r["prev_done"] is None

    def test_old_plan_segment_stays_until_nav_reaches_its_end(self):
        item = _domestic(dca_prev=[{"amount": "500.00", "freq": "daily", "until": "2026-05-22"}])
        first = compute_planned(item, NAVS[:2], today_str="2026-05-22")          # 净值只到 05-21
        assert _summary(first) == [("2026-05-21", D("500.00"), _shares(500, 3))]
        assert first["prev_done"] is None and first["new_last"] == "2026-05-21"
        item["dca_last"] = "2026-05-21"
        second = compute_planned(item, NAVS[1:], today_str="2026-05-26")
        assert [(d, a) for d, a, _s in _summary(second)] == [("2026-05-22", D("500.00")), ("2026-05-25", D("800.00"))]
        assert second["prev_done"] == "2026-05-22"

    def test_cleared_plan_still_records_days_up_to_clear_day_and_nothing_after(self):
        item = _domestic()
        del item["dca"]
        r = compute_planned(item, NAVS, today_str="2026-05-26")
        assert _summary(r) == [("2026-05-21", D("500.00"), _shares(500, 3))]
        assert r["prev_done"] == "2026-05-21" and r["new_last"] == "2026-05-25" and not r.get("invalid")

    def test_gap_between_clear_and_reenable_generates_nothing(self):
        item = _domestic(dca_prev=[{"amount": "500.00", "freq": "daily", "until": "2026-05-21"},
                                   {"until": "2026-05-22"}])
        r = compute_planned(item, NAVS, today_str="2026-05-26")
        assert [(d, a) for d, a, _s in _summary(r)] == [("2026-05-21", D("500.00")), ("2026-05-25", D("800.00"))]
        assert r["prev_done"] == "2026-05-22"

    def test_occurrence_shifted_past_change_day_belongs_to_the_new_plan(self):
        # 旧计划每周四(05-21),当天没有净值、顺延到 05-22 —— 已越过改动当天,这一期不按旧计划记
        navs = nr(("2026-05-20", "3.0"), ("2026-05-22", "3.0"), ("2026-05-25", "3.0"))
        item = _domestic(dca={"amount": 800, "freq": "weekly", "day": 1},          # 新计划每周一
                         dca_prev=[{"amount": "500.00", "freq": "weekly", "day": 4, "until": "2026-05-21"}])
        r = compute_planned(item, navs, today_str="2026-05-26")
        assert [(d, a) for d, a, _s in _summary(r)] == [("2026-05-25", D("800.00"))]

    def test_amount_only_change_on_a_weekend_keeps_the_deferred_occurrence(self):
        """fix_incremental P1(境内):每周六定投、周六只改金额,顺延到周一(下一个净值日)的那一期按新金额记。"""
        navs = nr(("2026-05-22", "3.0"), ("2026-05-25", "3.0"), ("2026-05-26", "3.0"))      # 05-23 周六、05-25 周一
        item = _domestic(dca={"amount": 800, "freq": "weekly", "day": 6}, dca_last="2026-05-22",
                         dca_prev=[{"amount": "500.00", "freq": "weekly", "day": 6, "until": "2026-05-23"}])
        r = compute_planned(item, navs, today_str="2026-05-27")
        assert _summary(r) == [("2026-05-25", D("800.00"), _shares(800, 3))]
        assert r["prev_done"] == "2026-05-23" and r["new_last"] == "2026-05-26"
        # 同样的排期、没有改动时本来也只有这一笔(金额不同):承接没有多造一期
        plain = compute_planned(_domestic(dca={"amount": 500, "freq": "weekly", "day": 6}, dca_last="2026-05-22",
                                          dca_prev=None), navs, today_str="2026-05-27")
        assert [d for d, _a, _s in _summary(plain)] == ["2026-05-25"]

    def test_occupied_days_are_still_skipped_inside_old_segment(self):
        item = _domestic(history=[BUY_ROW, {"type": "buy", "date": "2026-05-21", "shares": "1", "nav": "3"}])
        r = compute_planned(item, NAVS, today_str="2026-05-26")
        assert [d for d, _a, _s in _summary(r)] == ["2026-05-22", "2026-05-25"]

    @pytest.mark.parametrize("prev,expected", [
        ("oops", "不是列表"),
        ([1], "不是对象"),
        ([{"amount": "500", "freq": "daily", "until": "很久以前"}], "截止日无法解析"),
        ([{"amount": "500", "freq": "daily"}], "截止日无法解析"),
        ([{"until": "2026-05-22"}, {"until": "2026-05-21"}], "没有按先后排列"),
        ([{"amount": "坏值", "freq": "daily", "until": "2026-05-21"}], "旧计划的定投金额"),
        ([{"amount": "500", "freq": "weekly", "until": "2026-05-21"}], "旧计划的weekly 计划执行日"),
    ])
    def test_unreadable_old_segments_fail_closed(self, prev, expected):
        r = compute_planned(_domestic(dca_prev=prev), NAVS, today_str="2026-05-26")
        assert expected in r["invalid"] and r["planned"] == [] and r["new_last"] == "2026-05-20"

    def test_first_run_discards_leftover_segments(self):
        r = compute_planned(_domestic(dca_last=None), NAVS, today_str="2026-05-26")
        assert r["anchor_only"] is True and r["drop_prev"] is True and r["planned"] == []
        item = _domestic(dca_last=None)
        del item["dca"]
        r = compute_planned(item, NAVS, today_str="2026-05-26")
        assert r["anchor_only"] is False and r["drop_prev"] is True and r["planned"] == [] and not r.get("invalid")

    def test_row_without_any_plan_is_still_reported_invalid(self):
        item = _held_item(history=[BUY_ROW], dca_last="2026-05-20")
        del item["dca"]
        assert "定投金额" in compute_planned(item, NAVS, today_str="2026-05-26")["invalid"]


class TestOvernightSegments:
    def test_days_up_to_change_day_use_old_amount(self):
        item = _qdii_item(dca={"amount": 300, "freq": "daily"},
                          dca_prev=[{"amount": "200.00", "freq": "daily", "until": "2026-07-28"}])
        r = compute_planned(item, [], today_str="2026-07-29")
        assert [(b["date"], b["amount"]) for b in r["pending"]] == [("2026-07-28", D("200.00")), ("2026-07-29", D("300.00"))]
        assert r["prev_done"] == "2026-07-28" and r["new_last"] == "2026-07-29"

    def test_weekend_change_waits_for_the_next_trading_day(self):
        # 游标停在周五 07-24,周六 07-25 改金额,周日 07-26 对账:周六、周日的计划日都还没等到交易日 ——
        # 游标不动、旧计划段不删;周一再跑,顺延到周一的那一笔按新金额记一次
        item = _qdii_item(dca={"amount": 300, "freq": "daily"}, dca_last="2026-07-24",
                          dca_prev=[{"amount": "200.00", "freq": "daily", "until": "2026-07-25"}])
        sunday = compute_planned(item, [], today_str="2026-07-26")
        assert sunday["pending"] == [] and sunday["new_last"] == "2026-07-24"
        assert not _drop_prev_segments(dict(item), sunday["prev_done"])
        monday = compute_planned(item, [], today_str="2026-07-27")
        assert [(b["date"], b["amount"]) for b in monday["pending"]] == [("2026-07-27", D("300.00"))]
        assert monday["prev_done"] == "2026-07-25" and monday["new_last"] == "2026-07-27"

    def test_amount_only_change_on_a_weekend_keeps_the_deferred_occurrence(self):
        """fix_incremental P1:每周六定投、周六只改金额 —— 原本顺延到周一的那一期不能消失,按新金额记。"""
        item = _qdii_item(dca={"amount": 300, "freq": "weekly", "day": 6}, dca_last="2026-07-24",
                          dca_prev=[{"amount": "200.00", "freq": "weekly", "day": 6, "until": "2026-07-25"}])
        sunday = compute_planned(item, [], today_str="2026-07-26")
        assert sunday["pending"] == [] and sunday["new_last"] == "2026-07-24"          # 还没等到周一:游标不越过周六
        assert not _drop_prev_segments(dict(item), sunday["prev_done"])
        monday = compute_planned(item, [], today_str="2026-07-27")
        assert [(b["date"], b["amount"]) for b in monday["pending"]] == [("2026-07-27", D("300.00"))]
        assert monday["prev_done"] == "2026-07-25" and monday["new_last"] == "2026-07-27"
        # 删掉旧段、游标推到周一之后:这一期不会再生成,下一期在下周
        item["dca_last"] = "2026-07-27"
        del item["dca_prev"]
        later = compute_planned(item, [], today_str="2026-07-31")
        assert later["pending"] == []

    def test_deferred_occurrence_is_dropped_when_plan_is_cleared_or_rescheduled(self):
        cleared = _qdii_item(dca_last="2026-07-24",
                             dca_prev=[{"amount": "200.00", "freq": "weekly", "day": 6, "until": "2026-07-25"}])
        del cleared["dca"]
        r = compute_planned(cleared, [], today_str="2026-07-27")
        assert r["pending"] == [] and r["prev_done"] == "2026-07-25"
        paused = _qdii_item(dca={"amount": 300, "freq": "weekly", "day": 6}, dca_last="2026-07-24",
                            dca_prev=[{"amount": "200.00", "freq": "weekly", "day": 6, "until": "2026-07-25"},
                                      {"until": "2026-07-26"}])
        assert compute_planned(paused, [], today_str="2026-07-28")["pending"] == []      # 中间清除过:不承接

    def test_cleared_plan_enqueues_only_up_to_clear_day(self):
        item = _qdii_item(dca_prev=[{"amount": "200.00", "freq": "daily", "until": "2026-07-28"}])
        del item["dca"]
        r = compute_planned(item, [], today_str="2026-07-30")
        assert [(b["date"], b["amount"]) for b in r["pending"]] == [("2026-07-28", D("200.00"))]
        assert r["prev_done"] == "2026-07-28" and r["new_last"] == "2026-07-28"

    def test_shift_does_not_cross_end_of_old_segment(self):
        # 旧计划每周六(07-25),顺延会落到周一 07-27 —— 已越过改动当天 07-25,不按旧计划记
        item = _qdii_item(dca={"amount": 300, "freq": "weekly", "day": 3}, dca_last="2026-07-24",
                          dca_prev=[{"amount": "200.00", "freq": "weekly", "day": 6, "until": "2026-07-25"}])
        r = compute_planned(item, [], today_str="2026-07-29")
        assert [(b["date"], b["amount"]) for b in r["pending"]] == [("2026-07-29", D("300.00"))]      # 新计划周三


# ── 执行链:补完一段删一段 ───────────────────────────────────────────────────

class TestDropPrevSegments:
    def test_drops_finished_segments_only(self):
        row = {"dca": dict(NEW), "dca_last": "2026-05-22",
               "dca_prev": [{"until": "2026-05-21"}, {"until": "2026-05-22"}, {"until": "2026-05-25"}]}
        assert _drop_prev_segments(row, "2026-05-22") is True
        assert row["dca_prev"] == [{"until": "2026-05-25"}] and row["dca_last"] == "2026-05-22"
        assert _drop_prev_segments(row, "2026-05-22") is False
        assert _drop_prev_segments(row, None) is False

    def test_last_segment_gone_and_no_plan_ends_the_cursor(self):
        row = {"dca_last": "2026-05-22", "dca_prev": [{"amount": "500", "freq": "daily", "until": "2026-05-21"}]}
        assert _drop_prev_segments(row, "2026-05-21") is True
        assert row == {}

    def test_last_segment_gone_with_plan_keeps_the_cursor(self):
        row = {"dca": dict(NEW), "dca_last": "2026-05-22", "dca_prev": [{"until": "2026-05-21"}]}
        assert _drop_prev_segments(row, "2026-05-21") is True
        assert row == {"dca": NEW, "dca_last": "2026-05-22"}

    def test_drop_all(self):
        row = {"dca_prev": "oops"}
        assert _drop_prev_segments(row, None, drop_all=True) is True and row == {}
        assert _drop_prev_segments({}, "2026-05-21") is False


class MemoryStore:
    """内存持仓,锁序与 UserStore 一致。"""

    username = "isolated"

    def __init__(self, row):
        self.rows = [deepcopy(row)]
        self.lock = threading.RLock()

    def load_funds(self):
        return deepcopy(self.rows)

    def save_funds(self, rows):
        self.rows = deepcopy(rows)


@pytest.fixture
def execute(monkeypatch, tmp_path):
    monkeypatch.setattr(dca.config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(dca.config, "CACHE_FILE", tmp_path / "quant_engine_cache.json")
    monkeypatch.setattr(dca, "_effective_anchors", lambda items: {})
    clock = {"today": date(2026, 7, 30), "navs": []}
    monkeypatch.setattr(dca, "today_bjt", lambda: clock["today"])
    monkeypatch.setattr(dca, "_fetch_nav_records", lambda code, start, end: [
        {"date": d, "dwjz": D("2")} for d in clock["navs"] if (not start or d >= start) and d <= end])

    def run(store, today, navs):
        clock["today"], clock["navs"] = today, navs
        return dca._process_user(store, SimpleNamespace(execute=True, code=None, user=None))

    return run


def _dca_buys(store):
    return [(h["date"], h["shares"]) for h in store.rows[0]["history"] if h.get("src") == "dca"]


def test_change_then_clear_end_to_end(execute):
    row = {"code": "000001", "name": "沪深300指数", "shares": D("100"), "cost": D("3"), "total_cost": D("300"),
           "created": "2024-01-01",
           "history": [{"type": "buy", "date": "2024-01-01", "shares": D("100"), "nav": D("3"), "fee_rate": D("0")}],
           "dca": {"amount": D("500.00"), "freq": "daily"}, "dca_last": "2026-07-27"}
    store = MemoryStore(row)
    fee = D(str(dca.purchase_fee.default_buy_fee("000001")["fee_rate"]))

    # 07-28 白天把金额从 500 改成 800:07-28 当天的扣款还没补记
    _apply_dca_change(store.rows[0], {"amount": D("800.00"), "freq": "daily"}, "2026-07-28")
    assert execute(store, date(2026, 7, 30), ["2026-07-27", "2026-07-28", "2026-07-29"]) == 0
    assert _dca_buys(store) == [("2026-07-28", _shares(500, 2, fee)), ("2026-07-29", _shares(800, 2, fee))]
    assert "dca_prev" not in store.rows[0] and store.rows[0]["dca_last"] == "2026-07-29"

    # 07-30 清除计划:07-30 当天的扣款仍按 800 补记,补完后这一行不再有定投字段
    _apply_dca_change(store.rows[0], {}, "2026-07-30")
    assert "dca" not in store.rows[0] and store.rows[0]["dca_last"] == "2026-07-29"
    assert execute(store, date(2026, 7, 31), ["2026-07-29", "2026-07-30"]) == 0
    assert _dca_buys(store)[-1] == ("2026-07-30", _shares(800, 2, fee)) and len(_dca_buys(store)) == 3
    assert not {"dca", "dca_last", "dca_prev"} & set(store.rows[0])

    # 之后再跑:这一行已经不在定投名单里
    assert execute(store, date(2026, 8, 3), ["2026-07-30", "2026-07-31", "2026-08-03"]) == 0
    assert len(_dca_buys(store)) == 3


@pytest.mark.parametrize("name", ["示例分派", "示例纳斯达克"])
def test_mutual_skipped_before_fetch_without_failing_other_plans(execute, monkeypatch, capsys, name):
    row = {"code": "000001", "name": "示例指数", "shares": D("100"), "cost": D("3"), "total_cost": D("300"),
           "created": "2024-01-01", "dca": {"amount": D("500.00"), "freq": "daily"}, "dca_last": "2026-07-27"}
    store = MemoryStore(row)
    old = {**row, "code": "968998", "name": name}
    store.rows.append(deepcopy(old))
    fetch = dca._fetch_nav_records

    def checked(code, *args, **kwargs):
        assert code == "000001"
        return fetch(code, *args, **kwargs)

    monkeypatch.setattr(dca, "_fetch_nav_records", checked)
    assert execute(store, date(2026, 7, 29), ["2026-07-27", "2026-07-28"]) == 0
    assert _dca_buys(store)[0][0] == "2026-07-28"
    assert store.rows[1] == old and "保留计划" in capsys.readouterr().out
