"""T54(v1.10.17,拍板候选 ①):`get_ljjz_at_date` 30 天 fallback 受上游单页 20 条封顶影响时再取末页。

2026-09-15 只读坐实:带 startDate 的 lsjz 请求 pageSize=30 / 200 都只返 20 行、TotalCount=21,
窗口含 >20 个交易日时首页末条是**晚一个交易日**的净值(270023 08-01 窗取到 08-04 而非 08-03),
偏差进分红修正成本基线。修法:TotalCount > 首页行数 → 再取 pageIndex=ceil(TotalCount/20) 的最后一条
(多 1 次请求);末页失败 / 为空退回首页末条;精确日命中或 TotalCount ≤ 行数不多发请求。
"""
from decimal import Decimal

import pytest

from core.data import FETCHER, _lsjz_total_count


class _Resp:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200
        import json
        self.text = json.dumps(payload)
        self.content = self.text.encode("utf-8")
        self.headers = {}          # _safe_lsjz_json 读 Content-Length 门控

    def json(self):
        return self._payload


def _rows(dates):
    """按 eastmoney 口径降序返回;LJJZ 用日期尾数编码便于断言。"""
    return [{"FSRQ": d, "DWJZ": f"1.{d[-2:]}", "LJJZ": f"2.{d[-2:]}"} for d in dates]


def _lsjz(rows, total):
    return {"Data": {"LSJZList": rows}, "TotalCount": total}


class _Session:
    """按 (pageIndex, startDate==endDate) 派发响应,并记录请求。"""

    def __init__(self, exact, page1, page_last=None, last_exc=None):
        self.exact, self.page1, self.page_last, self.last_exc = exact, page1, page_last, last_exc
        self.calls = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append(dict(params))
        if params["startDate"] == params["endDate"]:
            return _Resp(self.exact)
        if params["pageIndex"] == 1:
            return _Resp(self.page1)
        if self.last_exc:
            raise self.last_exc
        return _Resp(self.page_last if self.page_last is not None else _lsjz([], 0))


@pytest.fixture
def session(monkeypatch):
    holder = {}

    def _install(sess):
        holder["s"] = sess
        monkeypatch.setattr(FETCHER, "session", sess)
        return sess
    return _install


def test_exact_date_hit_no_fallback(session):
    sess = session(_Session(exact=_lsjz(_rows(["2026-08-01"]), 1), page1=_lsjz([], 0)))
    assert FETCHER.get_ljjz_at_date("270023", "2026-08-01") == (Decimal("2.01"), Decimal("1.01"))
    assert len(sess.calls) == 1


def test_window_over_20_days_fetches_last_page_and_takes_earliest(session):
    # 首页 20 条:08-31 … 08-04(降序);TotalCount=21 → 末页 p2 只有 08-03(最接近 08-01)
    page1_dates = [f"2026-08-{d:02d}" for d in range(31, 3, -1)][:20]
    sess = session(_Session(
        exact=_lsjz([], 0),
        page1=_lsjz(_rows(page1_dates), 21),
        page_last=_lsjz(_rows(["2026-08-03"]), 21),
    ))
    assert FETCHER.get_ljjz_at_date("270023", "2026-08-01") == (Decimal("2.03"), Decimal("1.03"))
    assert [c["pageIndex"] for c in sess.calls] == [1, 1, 2]        # 精确日 / 首页 / 末页,共 3 次
    assert sess.calls[-1]["startDate"] == "2026-08-01" and sess.calls[-1]["endDate"] == "2026-08-31"


def test_total_within_first_page_does_not_refetch(session):
    dates = [f"2026-08-{d:02d}" for d in range(20, 3, -1)]          # 17 条,TotalCount=17
    sess = session(_Session(exact=_lsjz([], 0), page1=_lsjz(_rows(dates), 17)))
    assert FETCHER.get_ljjz_at_date("270023", "2026-08-01") == (Decimal("2.04"), Decimal("1.04"))
    assert len(sess.calls) == 2


@pytest.mark.parametrize("total", [None, "abc", -1])
def test_unknown_total_count_keeps_first_page_tail(session, total):
    dates = [f"2026-08-{d:02d}" for d in range(31, 3, -1)][:20]
    payload = _lsjz(_rows(dates), total)
    if total is None:
        payload.pop("TotalCount")
    sess = session(_Session(exact=_lsjz([], 0), page1=payload))
    # 首页 20 条 = 08-31…08-12,总数未知 → 沿用首页末条 08-12(旧行为)
    assert FETCHER.get_ljjz_at_date("270023", "2026-08-01") == (Decimal("2.12"), Decimal("1.12"))
    assert len(sess.calls) == 2


def test_last_page_failure_or_empty_falls_back_to_first_page_tail(session):
    dates = [f"2026-08-{d:02d}" for d in range(31, 3, -1)][:20]
    sess = session(_Session(exact=_lsjz([], 0), page1=_lsjz(_rows(dates), 21), last_exc=RuntimeError("boom")))
    # 末页异常 → 退回首页末条 08-12(精度损失一天,不丢数据)
    assert FETCHER.get_ljjz_at_date("270023", "2026-08-01") == (Decimal("2.12"), Decimal("1.12"))
    assert [c["pageIndex"] for c in sess.calls] == [1, 1, 2]
    sess = session(_Session(exact=_lsjz([], 0), page1=_lsjz(_rows(dates), 21), page_last=_lsjz([], 21)))
    assert FETCHER.get_ljjz_at_date("270023", "2026-08-01") == (Decimal("2.12"), Decimal("1.12"))


def test_lsjz_total_count_helper():
    assert _lsjz_total_count({"TotalCount": "21"}) == 21
    assert _lsjz_total_count({"TotalCount": 0}) == 0
    assert _lsjz_total_count({"TotalCount": -3}) is None
    assert _lsjz_total_count({"TotalCount": "x"}) is None
    assert _lsjz_total_count({}) is None
    assert _lsjz_total_count(None) is None
