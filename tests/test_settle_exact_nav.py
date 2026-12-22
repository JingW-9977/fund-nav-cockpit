"""v1.14.3:补结算只认成交日当天的官方净值。

待结算买卖在「净值已越过成交日多日」时要另取成交日当天的净值。此前借用分红修正用的 `get_ljjz_at_date`:
成交日当天没有净值(这只基金的非估值日)时,它退到之后某天的净值,结算却仍记在原成交日名下。
现在 `get_settle_nav` 只给当天的净值,或「当天没有净值、其后最早的净值日是哪天」的官方证据;结算函数据此
顺延成交;定投预判照境内定投的规则 —— 顺延到的净值日已有买入就不记这一笔。取不到时保留重试、不换价。
"""
import json
from datetime import date
from decimal import Decimal

import pytest

from core.data import FETCHER, SettleNavError
from core.engine.monitor import LiveMonitorEngine
from core.money import D, subscription_shares
from core.pending_projection import BUY_ORIGIN_DCA_PREDICTION, PENDING_OVERDUE_DAYS, pending_stage_meta
from tests.test_engine_pending_buys import _act, _pending_buy

DAY = "2026-08-06"
NEXT = "2026-08-07"


class _Resp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.content = json.dumps(payload).encode("utf-8")
        self.headers = {}

    def json(self):
        return self._payload


def _rows(*pairs):
    return [{"FSRQ": day, "DWJZ": nav, "LJJZ": nav} for day, nav in pairs]


def _lsjz(rows, total="rows"):
    return {"Data": {"LSJZList": rows}, "TotalCount": len(rows) if total == "rows" else total}


class _Session:
    """精确日请求(startDate == endDate)给 exact,其后的窗口请求给 window;记录每次请求。"""

    def __init__(self, exact, window=None):
        self.exact, self.window = exact, window
        self.calls = []

    def get(self, url, params=None, headers=None, timeout=None, **kwargs):
        self.calls.append({**params, **kwargs})
        payload = self.exact if params["startDate"] == params["endDate"] else self.window
        if isinstance(payload, Exception):
            raise payload
        return payload if isinstance(payload, _Resp) else _Resp(payload)


@pytest.fixture
def fetch(monkeypatch):
    def run(exact, window=None, **kwargs):
        sess = _Session(exact, window)
        monkeypatch.setattr(FETCHER, "session", sess)
        return FETCHER.get_settle_nav("270023", DAY, **kwargs), sess
    return run


# ── FETCHER.get_settle_nav ──────────────────────────────────────────────────

class TestGetSettleNav:
    def test_exact_day_needs_one_request(self, fetch):
        got, sess = fetch(_lsjz(_rows((DAY, "1.2345"))))
        assert got == (DAY, Decimal("1.2345")) and len(sess.calls) == 1

    def test_no_nav_that_day_returns_earliest_later_day(self, fetch):
        # 上游按日期降序返回;要的是窗口里最早的那天
        got, sess = fetch(_lsjz([]), _lsjz(_rows(("2026-08-11", "1.30"), ("2026-08-10", "1.29"), (NEXT, "1.28"))))
        assert got == (NEXT, Decimal("1.28")) and len(sess.calls) == 2
        window = sess.calls[1]
        assert window["startDate"] == DAY and window["endDate"] == "2026-08-20" and window["pageIndex"] == 1

    def test_day_shows_up_between_the_two_requests(self, fetch):
        got, _sess = fetch(_lsjz([]), _lsjz(_rows((NEXT, "1.28"), (DAY, "1.27"))))
        assert got == (DAY, Decimal("1.27"))

    @pytest.mark.parametrize("exact", [
        _lsjz([], total=None),                       # 没有行,却也没说 0 条
        _lsjz([], total="坏值"),
        _lsjz([], total=3),
        {"Data": None, "TotalCount": 0},             # 结构不对
        {"Data": {"LSJZList": "oops"}, "TotalCount": 0},
        {"Data": {"LSJZList": [1]}, "TotalCount": 1},
        ["not", "a", "dict"],
        _lsjz(_rows((NEXT, "1.28"))),                # 有行但不是这一天
        _lsjz(_rows((DAY, "1.27"), (DAY, "1.27"))),  # fix_incremental P2:精确日回了两行
        _lsjz(_rows((DAY, "1.27")), total=2),        # 行数与 TotalCount 对不上
        _lsjz(_rows((DAY, "1.27")), total=None),     # 没给 TotalCount
        _lsjz(_rows((DAY, "1.27")), total=1.5),      # TotalCount 不是整数:不得截成 1
        _lsjz(_rows((DAY, "1.27")), total=True),
        _lsjz([], total=0.5),                        # 不得截成 0 再当作「当天 0 条」
        _lsjz([], total="0.0"),
        _lsjz([], total=False),
        _lsjz(_rows((DAY, "0"))),                    # 当天的净值读不出 / 非正
        _lsjz(_rows((DAY, "--"))),
        _lsjz(_rows((DAY, "NaN"))),
        _Resp({}, status=503),
        ConnectionError("upstream down"),
    ])
    def test_unclear_exact_answer_is_none_without_looking_further(self, fetch, exact):
        got, sess = fetch(exact, _lsjz(_rows((NEXT, "1.28"))))
        assert got is None and len(sess.calls) == 1
        with pytest.raises(SettleNavError):           # 写权官净流要知道这是故障，不是还没披露
            fetch(exact, _lsjz(_rows((NEXT, "1.28"))), raise_errors=True)

    @pytest.mark.parametrize("window", [
        _lsjz([]),                                                    # 之后还没有净值
        _lsjz(_rows((NEXT, "1.28")), total=25),                       # 没取全
        _lsjz(_rows((NEXT, "1.28")), total=None),
        _lsjz(_rows((NEXT, "1.28")), total=1.5),                      # fix_incremental P2:不得截成 1
        _lsjz(_rows((NEXT, "1.28")), total="1.0"),
        _lsjz(_rows((NEXT, "1.28")), total=True),
        _lsjz(_rows((NEXT, "1.28"), (NEXT, "1.28")), total=2),        # 同一天两行:行数对得上也不算取全
        _lsjz(_rows(("2026-08-10", "1.29"), (NEXT, "1.28"), ("2026-08-10", "1.30")), total=3),
        _lsjz(_rows((NEXT, "1.28"), ("2026-09-30", "1.40"))),         # 日期落在窗口外
        _lsjz(_rows((NEXT, "1.28"), ("2026-08-05", "1.20"))),
        _lsjz(_rows((NEXT, "1.28"), ("20260810", "1.29"))),           # 日期格式不对
        _lsjz(_rows((NEXT, "1.28"), ("2026-08-10", ""))),             # 有一行净值读不出:不猜
        {"Data": {}, "TotalCount": 0},
        _Resp({}, status=502),
        TimeoutError("slow"),
    ])
    def test_unclear_window_answer_is_none(self, fetch, window):
        got, sess = fetch(_lsjz([]), window)
        assert got is None and len(sess.calls) == 2
        if isinstance(window, dict) and window["TotalCount"] == 0:
            assert fetch(_lsjz([]), window, raise_errors=True)[0] is None      # 确实还没有净值
        else:
            with pytest.raises(SettleNavError):
                fetch(_lsjz([]), window, raise_errors=True)

    def test_raise_errors_keeps_answers_and_local_throttle_unchanged(self, fetch):
        assert fetch(_lsjz(_rows((DAY, "1.2345"))), raise_errors=True)[0] == (DAY, Decimal("1.2345"))
        assert fetch(_lsjz([]), _lsjz(_rows((NEXT, "1.28"))), raise_errors=True)[0] == (NEXT, Decimal("1.28"))
        denied, sess = fetch(_lsjz([]), raise_errors=True, on_request=lambda: False)
        assert denied is None and sess.calls == []
        with pytest.raises(SettleNavError):
            fetch(_Resp({}, status=302), raise_errors=True, on_request=lambda: True)

    @pytest.mark.parametrize("total", [1, "1"])
    def test_total_count_may_be_an_integer_or_digit_string(self, fetch, total):
        assert fetch(_lsjz(_rows((DAY, "1.2345")), total=total))[0] == (DAY, Decimal("1.2345"))
        got, _sess = fetch(_lsjz([], total="0"), _lsjz(_rows((NEXT, "1.28")), total=total))
        assert got == (NEXT, Decimal("1.28"))

    @pytest.mark.parametrize("bad_day", ["20260806", "2026-8-6", "", None, 20260806])
    def test_malformed_date_sends_nothing(self, monkeypatch, bad_day):
        sess = _Session(_lsjz(_rows((DAY, "1.2345"))))
        monkeypatch.setattr(FETCHER, "session", sess)
        assert FETCHER.get_settle_nav("270023", bad_day) is None and sess.calls == []

    def test_on_request_gates_every_http_and_forbids_redirects(self, monkeypatch):
        sess = _Session(_lsjz([]), _lsjz(_rows((NEXT, "1.28"))))
        hooks = []
        got = FETCHER.get_settle_nav("270023", DAY, session=sess, on_request=lambda: hooks.append(1) or True)
        assert got == (NEXT, Decimal("1.28")) and len(hooks) == 2
        assert all(call["allow_redirects"] is False for call in sess.calls)

        answers = iter([True, False])
        sess = _Session(_lsjz([]), _lsjz(_rows((NEXT, "1.28"))))
        assert FETCHER.get_settle_nav("270023", DAY, session=sess, on_request=lambda: next(answers)) is None
        assert len(sess.calls) == 1                                   # 第二次被拒:不再发请求

        sess = _Session(_Resp({}, status=302))
        assert FETCHER.get_settle_nav("270023", DAY, session=sess, on_request=lambda: True) is None
        assert len(sess.calls) == 1


# ── 结算:顺延 / 定投预判照境内规则 / 保留重试 ───────────────────────────────

def _gap_act():
    # 最新净值 01-15、其前一个净值日 01-12:成交日 01-10 属于「多日 gap」,要另取当天净值
    return _act("2024-01-15", base_date="2024-01-12", base_nav="2.0000", nav="2.1000")


def _buy_item(code, entry):
    return {"code": code, "name": "测试基金", "shares": D("100"), "cost": D("1.5"), "total_cost": D("150"),
            "pending_buys": [entry]}


class TestSettleBuys:
    def test_gap_with_nav_on_the_day_settles_on_that_day(self):
        item = _buy_item("B1", _pending_buy("2024-01-10"))
        msgs, dirty = LiveMonitorEngine()._settle_pending_buys(
            [item], {"B1": {"actual": _gap_act()}}, exact_navs={("B1", "20240110"): ("20240110", D("1.9"))})
        row = item["history"][0]
        assert (row["date"], row["nav"]) == ("2024-01-10", D("1.9000")) and "applied_date" not in row
        assert len(msgs) == 1 and dirty and "pending_buys" not in item

    def test_bare_nav_value_is_taken_as_that_day(self):
        item = _buy_item("B2", _pending_buy("2024-01-10"))
        LiveMonitorEngine()._settle_pending_buys(
            [item], {"B2": {"actual": _gap_act()}}, exact_navs={("B2", "20240110"): D("1.9")})
        assert item["history"][0]["date"] == "2024-01-10" and "applied_date" not in item["history"][0]

    def test_manual_buy_on_a_day_without_nav_moves_to_next_nav_day(self):
        item = _buy_item("B3", _pending_buy("2024-01-10", amount="1000.00", fee_rate="0.001"))
        msgs, dirty = LiveMonitorEngine()._settle_pending_buys(
            [item], {"B3": {"actual": _gap_act()}}, exact_navs={("B3", "20240110"): ("20240111", D("1.9"))})
        row = item["history"][0]
        # 净值与日期配套入账;原定成交日另记
        assert (row["date"], row["applied_date"], row["nav"], row["src"]) == (
            "2024-01-11", "2024-01-10", D("1.9000"), "pending")
        assert row["shares"] == subscription_shares(D("1000.00"), D("0.001"), D("1.9"))[2]
        assert item["shares"] == D("100") + row["shares"] and "pending_buys" not in item
        assert dirty and "顺延到 2024-01-11" in msgs[0]


    def test_weekly_dca_prediction_on_a_day_without_nav_moves_to_next_nav_day(self):
        item = _buy_item("B4", _pending_buy("2024-01-10", src=BUY_ORIGIN_DCA_PREDICTION))
        dropped = []
        msgs, dirty = LiveMonitorEngine()._settle_pending_buys(
            [item], {"B4": {"actual": _gap_act()}}, exact_navs={("B4", "20240110"): ("20240111", D("1.9"))},
            dropped=dropped)
        row = item["history"][0]
        assert (row["date"], row["applied_date"], row["src"]) == ("2024-01-11", "2024-01-10", BUY_ORIGIN_DCA_PREDICTION)
        assert dirty and len(msgs) == 1 and dropped == [] and "pending_buys" not in item
        assert "failed_pending_buys" not in item

    def test_daily_dca_prediction_on_a_day_without_nav_is_not_recorded(self):
        # 日定投:01-10 休市那天的预判 + 01-11 自己的预判。01-11 的照常结算,01-10 的不再另记一笔
        holiday = _pending_buy("2024-01-10", src=BUY_ORIGIN_DCA_PREDICTION)
        next_day = _pending_buy("2024-01-11", src=BUY_ORIGIN_DCA_PREDICTION)
        item = {**_buy_item("B4b", holiday), "pending_buys": [holiday, next_day]}
        dropped = []
        msgs, dirty = LiveMonitorEngine()._settle_pending_buys(
            [item], {"B4b": {"actual": _gap_act()}},
            exact_navs={("B4b", "20240110"): ("20240111", D("1.9")), ("B4b", "20240111"): ("20240111", D("1.9"))},
            dropped=dropped)
        assert [(h["date"], h.get("applied_date")) for h in item["history"]] == [("2024-01-11", None)]
        assert dropped == [holiday] and dirty and len(msgs) == 1
        assert "pending_buys" not in item and "failed_pending_buys" not in item
        assert item["shares"] == D("100") + item["history"][0]["shares"]                 # 只加了一笔的份额

    @pytest.mark.parametrize("occupied", [
        {"history": [{"type": "buy", "date": "2024-01-11", "shares": "1", "nav": "1.9"}]},      # 那天已有流水买入
        {"history": [{"type": "buy", "date": "20240111", "shares": "1", "nav": "1.9"}]},        # 旧格式日期同样算
        {"failed_pending_buys": [{"buy_date": "2024-01-11", "buy_amount": "100"}]},             # 那天有归档的申购
    ])
    def test_dca_prediction_is_not_recorded_when_next_nav_day_already_has_a_buy(self, occupied):
        entry = _pending_buy("2024-01-10", src=BUY_ORIGIN_DCA_PREDICTION)
        item = {**_buy_item("B4c", entry), **occupied}
        before_history = list(item.get("history", []))
        dropped = []
        msgs, dirty = LiveMonitorEngine()._settle_pending_buys(
            [item], {"B4c": {"actual": _gap_act()}}, exact_navs={("B4c", "20240110"): ("20240111", D("1.9"))},
            dropped=dropped)
        assert msgs == [] and dirty is True and dropped == [entry]
        assert item.get("history", []) == before_history and item["shares"] == D("100") and "pending_buys" not in item

    def test_a_sell_or_unrelated_day_does_not_block_the_deferred_prediction(self):
        item = {**_buy_item("B4d", _pending_buy("2024-01-10", src=BUY_ORIGIN_DCA_PREDICTION)),
                "history": [{"type": "sell", "date": "2024-01-11", "shares": "1", "nav": "1.9"},
                            {"type": "buy", "date": "2024-01-12", "shares": "1", "nav": "1.9"}]}
        LiveMonitorEngine()._settle_pending_buys(
            [item], {"B4d": {"actual": _gap_act()}}, exact_navs={("B4d", "20240110"): ("20240111", D("1.9"))})
        assert [(h["type"], h["date"]) for h in item["history"]][-1] == ("buy", "2024-01-11")

    # fix_incremental 第二轮 P1:别的在途申购按「会落在哪天」算,不看它写着哪天,也不看谁排在前面
    @pytest.mark.parametrize("prediction_first", [True, False])
    def test_prediction_and_manual_buy_deferred_to_the_same_day_do_not_depend_on_queue_order(self, prediction_first):
        prediction = _pending_buy("2024-01-10", amount="200.00", src=BUY_ORIGIN_DCA_PREDICTION)
        manual = _pending_buy("2024-01-09", amount="1000.00")
        queue = [prediction, manual] if prediction_first else [manual, prediction]
        item = {**_buy_item("Q1", prediction), "pending_buys": queue}
        dropped = []
        LiveMonitorEngine()._settle_pending_buys(
            [item], {"Q1": {"actual": _gap_act()}}, dropped=dropped,
            exact_navs={("Q1", "20240110"): ("20240111", D("1.9")), ("Q1", "20240109"): ("20240111", D("1.9"))})
        # 手工那笔顺延到 01-11;定投预判那天已有申购,不再另记
        assert [(h["date"], h["applied_date"], h["src"]) for h in item["history"]] == [("2024-01-11", "2024-01-09", "pending")]
        assert dropped == [prediction] and "pending_buys" not in item


    @pytest.mark.parametrize("earlier_first", [True, False])
    def test_two_predictions_deferred_to_the_same_day_keep_the_later_one_in_any_order(self, earlier_first):
        earlier = _pending_buy("2024-01-09", amount="200.00", src=BUY_ORIGIN_DCA_PREDICTION)
        later = _pending_buy("2024-01-10", amount="300.00", src=BUY_ORIGIN_DCA_PREDICTION)
        queue = [earlier, later] if earlier_first else [later, earlier]
        item = {**_buy_item("Q2", earlier), "pending_buys": queue}
        dropped = []
        LiveMonitorEngine()._settle_pending_buys(
            [item], {"Q2": {"actual": _gap_act()}}, dropped=dropped,
            exact_navs={("Q2", "20240109"): ("20240111", D("1.9")), ("Q2", "20240110"): ("20240111", D("1.9"))})
        assert [(h["date"], h["applied_date"]) for h in item["history"]] == [("2024-01-11", "2024-01-10")]
        assert item["history"][0]["shares"] == subscription_shares(D("300.00"), D("0"), D("1.9"))[2]
        assert dropped == [earlier]

    @pytest.mark.parametrize("small_first", [True, False])
    def test_same_day_predictions_with_different_amounts_do_not_depend_on_queue_order(self, small_first):
        # 扣款日、录入时刻都相同、金额不同的两笔预判(正常不会出现):留哪笔看金额,不看谁排在前面
        small = _pending_buy("2024-01-10", amount="200.00", src=BUY_ORIGIN_DCA_PREDICTION)
        large = _pending_buy("2024-01-10", amount="300.00", src=BUY_ORIGIN_DCA_PREDICTION)
        queue = [small, large] if small_first else [large, small]
        item = {**_buy_item("Q2b", small), "pending_buys": queue}
        dropped = []
        LiveMonitorEngine()._settle_pending_buys(
            [item], {"Q2b": {"actual": _gap_act()}}, dropped=dropped,
            exact_navs={("Q2b", "20240110"): ("20240111", D("1.9"))})
        assert [h["shares"] for h in item["history"]] == [subscription_shares(D("300.00"), D("0"), D("1.9"))[2]]
        assert len(dropped) == 1 and dropped[0] is small

    @pytest.mark.parametrize("prediction_first", [True, False])
    def test_prediction_yields_to_the_days_own_entry_in_any_order(self, prediction_first):
        holiday = _pending_buy("2024-01-10", src=BUY_ORIGIN_DCA_PREDICTION)
        own = _pending_buy("2024-01-11", src=BUY_ORIGIN_DCA_PREDICTION)
        queue = [holiday, own] if prediction_first else [own, holiday]
        item = {**_buy_item("Q3", holiday), "pending_buys": queue}
        dropped = []
        LiveMonitorEngine()._settle_pending_buys(
            [item], {"Q3": {"actual": _gap_act()}}, dropped=dropped,
            exact_navs={("Q3", "20240110"): ("20240111", D("1.9")), ("Q3", "20240111"): ("20240111", D("1.9"))})
        assert [(h["date"], h.get("applied_date")) for h in item["history"]] == [("2024-01-11", None)]
        assert dropped == [holiday]

    def test_entry_still_waiting_for_its_own_day_counts_by_the_day_it_names(self):
        # 另一笔申购写着 01-11,但它的结算价本轮没取到(仍在等):按它写着的那天算占用,预判不另记
        holiday = _pending_buy("2024-01-10", src=BUY_ORIGIN_DCA_PREDICTION)
        waiting = _pending_buy("2024-01-11")
        item = {**_buy_item("Q4", holiday), "pending_buys": [holiday, waiting]}
        dropped = []
        LiveMonitorEngine()._settle_pending_buys(
            [item], {"Q4": {"actual": _gap_act()}}, dropped=dropped,
            exact_navs={("Q4", "20240110"): ("20240111", D("1.9"))})
        assert "history" not in item and dropped == [holiday] and item["pending_buys"] == [waiting]

    # fix_incremental 第三轮(跨轮缺价):别的在途申购这一轮取不到价时,不能当作「落在它写着的那天」——
    #   预判这一轮先记了,那一笔下一轮取到价落在同一天,两笔都落账
    @pytest.mark.parametrize("manual_lands", ["20240111", "20240109"])
    def test_prediction_waits_while_an_earlier_buy_has_no_price_yet(self, manual_lands):
        prediction = _pending_buy("2024-01-10", amount="200.00", src=BUY_ORIGIN_DCA_PREDICTION)
        manual = _pending_buy("2024-01-09", amount="1000.00")
        item = {**_buy_item("X1", prediction), "pending_buys": [prediction, manual]}
        cache, dropped = {"X1": {"actual": _gap_act()}}, []
        own_price = {("X1", "20240110"): ("20240111", D("1.9"))}
        msgs, dirty = LiveMonitorEngine()._settle_pending_buys([item], cache, dropped=dropped, exact_navs=own_price)
        # 第一轮:手工那笔没取到价,可能也落在 01-11 —— 预判不记、不撤、不计失败
        assert msgs == [] and dirty is False and dropped == [] and "history" not in item
        assert item["pending_buys"] == [prediction, manual] and "retry_count" not in prediction
        LiveMonitorEngine()._settle_pending_buys(
            [item], cache, dropped=dropped, exact_navs={**own_price, ("X1", "20240109"): (manual_lands, D("1.9"))})
        booked = [(h["date"], h.get("applied_date"), h["src"]) for h in item["history"]]
        if manual_lands == "20240111":       # 手工那笔也顺延到 01-11:那天已有申购,预判不记
            assert booked == [("2024-01-11", "2024-01-09", "pending")] and dropped == [prediction]
        else:                                # 手工那笔落在自己那天:预判顺延到 01-11 记一笔
            assert sorted(booked) == [("2024-01-09", None, "pending"),
                                      ("2024-01-11", "2024-01-10", BUY_ORIGIN_DCA_PREDICTION)] and dropped == []
        assert "pending_buys" not in item

    def test_unpriced_buy_named_between_the_two_days_is_known_to_land_there(self):
        # 预判 01-09 → 01-11;手工申购写着 01-10、这一轮没取到价:01-09 到 01-11 之间没有净值日,它一定落在 01-11
        prediction = _pending_buy("2024-01-09", src=BUY_ORIGIN_DCA_PREDICTION)
        manual = _pending_buy("2024-01-10", amount="1000.00")
        item = {**_buy_item("X2", prediction), "pending_buys": [prediction, manual]}
        dropped = []
        LiveMonitorEngine()._settle_pending_buys(
            [item], {"X2": {"actual": _gap_act()}}, dropped=dropped,
            exact_navs={("X2", "20240109"): ("20240111", D("1.9"))})
        assert "history" not in item and dropped == [prediction] and item["pending_buys"] == [manual]

    def test_unpriced_buy_named_after_the_landing_day_does_not_hold_the_prediction(self):
        prediction = _pending_buy("2024-01-10", src=BUY_ORIGIN_DCA_PREDICTION)
        later = _pending_buy("2024-01-13", amount="1000.00")          # 01-13 的价这一轮没取到,但它落不到 01-11
        item = {**_buy_item("X3", prediction), "pending_buys": [later, prediction]}
        dropped = []
        LiveMonitorEngine()._settle_pending_buys(
            [item], {"X3": {"actual": _gap_act()}}, dropped=dropped,
            exact_navs={("X3", "20240110"): ("20240111", D("1.9"))})
        assert [(h["date"], h["applied_date"]) for h in item["history"]] == [("2024-01-11", "2024-01-10")]
        assert dropped == [] and item["pending_buys"] == [later]

    @pytest.mark.parametrize("priced_first", ["later", "earlier"])
    @pytest.mark.parametrize("later_first", [True, False])
    def test_two_predictions_priced_in_different_rounds_end_up_as_if_priced_together(self, priced_first, later_first):
        earlier = _pending_buy("2024-01-09", amount="200.00", src=BUY_ORIGIN_DCA_PREDICTION)
        later = _pending_buy("2024-01-10", amount="300.00", src=BUY_ORIGIN_DCA_PREDICTION)
        queue = [later, earlier] if later_first else [earlier, later]
        item = {**_buy_item("X4", earlier), "pending_buys": queue}
        cache, dropped = {"X4": {"actual": _gap_act()}}, []
        both = {("X4", "20240109"): ("20240111", D("1.9")), ("X4", "20240110"): ("20240111", D("1.9"))}
        first_day = "20240110" if priced_first == "later" else "20240109"
        LiveMonitorEngine()._settle_pending_buys(
            [item], cache, dropped=dropped, exact_navs={("X4", first_day): both[("X4", first_day)]})
        if priced_first == "later":          # 较早那笔没取到价:它就算也落在 01-11 也排在前面,较晚这笔照记
            assert [h["applied_date"] for h in item["history"]] == ["2024-01-10"] and item["pending_buys"] == [earlier]
        else:                                # 较晚那笔没取到价,但一定落在 01-11、排在后面:较早这笔现在就撤
            assert "history" not in item and dropped == [earlier] and item["pending_buys"] == [later]
        LiveMonitorEngine()._settle_pending_buys([item], cache, dropped=dropped, exact_navs=both)
        # 与两笔同一轮取到价时的结果相同:留扣款日最晚的一笔
        assert [(h["date"], h["applied_date"]) for h in item["history"]] == [("2024-01-11", "2024-01-10")]
        assert item["history"][0]["shares"] == subscription_shares(D("300.00"), D("0"), D("1.9"))[2]
        assert dropped == [earlier] and "pending_buys" not in item

    def test_manual_buy_is_moved_even_when_next_nav_day_already_has_a_buy(self):
        # 手工录入的申购是用户自己下的单,不套「同日已有买入就不记」
        item = {**_buy_item("B4e", _pending_buy("2024-01-10")),
                "history": [{"type": "buy", "date": "2024-01-11", "shares": "1", "nav": "1.9"}]}
        LiveMonitorEngine()._settle_pending_buys(
            [item], {"B4e": {"actual": _gap_act()}}, exact_navs={("B4e", "20240110"): ("20240111", D("1.9"))})
        assert [(h["date"], h.get("applied_date")) for h in item["history"]] == [("2024-01-11", None), ("2024-01-11", "2024-01-10")]

    def test_dca_prediction_with_nav_on_the_day_settles_normally(self):
        item = _buy_item("B5", _pending_buy("2024-01-10", src=BUY_ORIGIN_DCA_PREDICTION))
        LiveMonitorEngine()._settle_pending_buys(
            [item], {"B5": {"actual": _gap_act()}}, exact_navs={("B5", "20240110"): ("20240110", D("1.9"))})
        row = item["history"][0]
        assert (row["date"], row["src"]) == ("2024-01-10", BUY_ORIGIN_DCA_PREDICTION) and "failed_pending_buys" not in item

    @pytest.mark.parametrize("exact", [
        None, {},                                            # 没取到
        {("B6", "20240110"): ("20240109", D("1.9"))},        # 净值日早于成交日:不可能,当作没取到
        {("B6", "20240110"): ("2024-01-11", D("1.9"))},      # 日期形态不对
        {("B6", "20240110"): (None, D("1.9"))},
    ])
    def test_unknown_price_keeps_waiting_without_counting_a_failure(self, exact):
        entry = _pending_buy("2024-01-10")
        item = _buy_item("B6", entry)
        msgs, dirty = LiveMonitorEngine()._settle_pending_buys([item], {"B6": {"actual": _gap_act()}}, exact_navs=exact)
        assert msgs == [] and dirty is False
        assert item["pending_buys"] == [entry] and "retry_count" not in entry and "history" not in item


class TestSettleSells:
    def _item(self, code):
        return {"code": code, "name": "测试基金", "shares": D("50"), "cost": D("1.5"), "total_cost": D("75"),
                "pending_sells": [{"sell_date": "2024-01-10", "sell_shares": "100", "old_cost": "1.5",
                                   "fee_rate": "0.005", "fee_basis": "explicit", "is_clear": False}]}

    def test_sell_on_a_day_without_nav_moves_to_next_nav_day(self):
        item = self._item("S1")
        msgs, dirty = LiveMonitorEngine()._settle_pending_sells(
            [item], {"S1": {"actual": _gap_act()}}, exact_navs={("S1", "20240110"): ("20240111", D("1.9"))})
        row = item["history"][0]
        assert (row["date"], row["applied_date"], row["nav"]) == ("2024-01-11", "2024-01-10", D("1.9000"))
        assert row["fee_rate"] == D("0.005") and row["fee_basis"] == "explicit"          # 费率仍是下单时锁定的
        assert row["pnl"] == (D("100") * D("1.9") * (D("1") - D("0.005")) - D("150")).quantize(D("0.01"))
        assert dirty and "pending_sells" not in item and "顺延到 2024-01-11" in msgs[0]

    def test_sell_with_nav_on_the_day_is_unchanged(self):
        item = self._item("S2")
        LiveMonitorEngine()._settle_pending_sells(
            [item], {"S2": {"actual": _gap_act()}}, exact_navs={("S2", "20240110"): ("20240110", D("1.9"))})
        assert item["history"][0]["date"] == "2024-01-10" and "applied_date" not in item["history"][0]

    def test_unknown_price_keeps_waiting(self):
        item = self._item("S3")
        msgs, dirty = LiveMonitorEngine()._settle_pending_sells([item], {"S3": {"actual": _gap_act()}}, exact_navs={})
        assert msgs == [] and dirty is False and len(item["pending_sells"]) == 1 and "history" not in item


def test_prefetch_asks_for_the_trade_day_and_keeps_the_nav_day(monkeypatch):
    calls = []
    monkeypatch.setattr(FETCHER, "get_settle_nav",
                        lambda code, day: (calls.append((code, day)), ("2024-01-11", D("1.9")))[1])
    item = _buy_item("P1", _pending_buy("2024-01-10"))
    out = LiveMonitorEngine()._prefetch_settle_navs([item], {"P1": {"actual": _gap_act()}})
    assert calls == [("P1", "2024-01-10")] and out == {("P1", "20240110"): ("20240111", D("1.9"))}


def test_prefetch_then_settle_never_books_a_later_nav_under_the_trade_day(monkeypatch):
    """整条链:成交日当天没有净值时,history 里不会出现「原成交日 + 之后那天的净值」这种组合。"""
    monkeypatch.setattr(FETCHER, "get_settle_nav", lambda code, day: ("2024-01-11", D("1.9")))
    engine = LiveMonitorEngine()
    item = _buy_item("P2", _pending_buy("2024-01-10"))
    cache = {"P2": {"actual": _gap_act()}}
    engine._settle_pending_buys([item], cache, engine._prefetch_settle_navs([item], cache))
    assert [(h["date"], h["nav"]) for h in item["history"]] == [("2024-01-11", D("1.9000"))]


# ── 在途阶段文案 ───────────────────────────────────────────────────────────

class TestStageMeta:
    def test_long_wait_is_called_out_but_stage_stays_waiting(self):
        today = date(2026, 8, 6 + PENDING_OVERDUE_DAYS)
        meta = pending_stage_meta({"buy_date": DAY}, DAY, today=today)
        assert meta["stage"] == "waiting_nav" and meta["stage_label"] == f"等待官方净值已 {PENDING_OVERDUE_DAYS} 天"
        assert "核对成交日期" in meta["next_action"] and "仍会自动结算" in meta["next_action"]

    @pytest.mark.parametrize("today", [date(2026, 8, 6 + PENDING_OVERDUE_DAYS - 1), date(2026, 8, 1), None])
    def test_normal_wait_keeps_the_usual_wording(self, today):
        meta = pending_stage_meta({"buy_date": DAY}, DAY, today=today)
        assert (meta["stage"], meta["stage_label"]) == ("waiting_nav", "等待官方净值")

    def test_unreadable_trade_day_keeps_the_usual_wording(self):
        assert pending_stage_meta({}, "坏日期", today=date(2027, 1, 1))["stage_label"] == "等待官方净值"

    def test_retrying_entry_is_not_relabelled(self):
        meta = pending_stage_meta({"retry_count": 2}, DAY, today=date(2027, 1, 1))
        assert (meta["stage"], meta["stage_label"]) == ("retrying", "等待系统重试")

    def test_failed_entries_keep_the_usual_wording(self):
        meta = pending_stage_meta({"last_error": "x"}, DAY, failed=True, today=date(2026, 8, 20))
        assert (meta["stage_label"], meta["next_action"]) == ("自动结算失败", "核对官方净值与交易日期")


def test_settlement_window_ends_today(monkeypatch, fetch):
    monkeypatch.setattr("core.data.today_bjt", lambda: date(2026, 8, 7))
    got, sess = fetch(_lsjz([]), _lsjz(_rows(("2026-08-08", "1.25"))))
    assert got is None and sess.calls[-1]["endDate"] == NEXT
    sess = _Session(_lsjz(_rows(("2026-08-08", "1.25"))))
    got = FETCHER.get_settle_nav("990881", "2026-08-08", session=sess)
    assert got is None and not sess.calls


@pytest.mark.parametrize("latest,landing", [("2026-08-08", "20260807"), ("2026-08-07", "20260808")])
def test_future_quote_or_landing_keeps_both_queues(monkeypatch, latest, landing):
    monkeypatch.setattr("core.engine.monitor.today_bjt", lambda: date(2026, 8, 7))
    item = _buy_item("990881", _pending_buy(DAY))
    item["pending_sells"] = [{"sell_date": DAY, "sell_shares": "1", "old_cost": "1.5", "fee_rate": "0"}]
    cache = {"990881": {"actual": _act(latest, base_date="2026-08-05")}}
    prices = {("990881", "20260806"): (landing, D("1.25"))}
    engine = LiveMonitorEngine()
    assert engine._settle_pending_buys([item], cache, exact_navs=prices) == ([], False)
    assert engine._settle_pending_sells([item], cache, exact_navs=prices) == ([], False)
    assert "history" not in item and item["pending_buys"] and item["pending_sells"]
