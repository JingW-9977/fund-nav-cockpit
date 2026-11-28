"""v1.9.45 `FundDataFetcher.fetch_quotes_snapshot` 的直接回归(行情热流的取数底座)。

这一层要守四件事,前三件是「5s 节拍守得住」的前提,第四件是「热命中与 inline 等价」的前提:

1. **分批 + 到点收手**:行情代码按 50 个一批并发提交,deadline 一到不再等待在途任务;
2. **跨轮有界**:拿不到跨轮额度(`price_admission`)的批次立刻放弃并如实报不完整,额度随 future 真完成才归还;
3. **覆盖判据 = 真发起并收到响应**:上游对某 code 没数据仍算已覆盖(与 inline 同义),
   但没等到响应的 code 绝不算覆盖(否则会把「没问过」谎报成「上游没有」);
4. **取数口径与请求路径完全一致**(prices 共用同一份解析器)。

v1.16.0 起只有 prices 一条腿:盘中估值(GSZ)的提供者接缝、批量取数、线程池与 15 分钟补齐缓存都已删除。
全部不触网:打在 `_request_price_batch` 上,或直接喂假 session。
"""
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from core import data as data_module
from core.data import FETCHER, DataFetcher


@pytest.fixture
def pool():
    p = ThreadPoolExecutor(max_workers=4, thread_name_prefix="test-quote")
    yield p
    p.shutdown(wait=False, cancel_futures=True)


def _row(price=1.0):
    return {"price": price, "change_pct": 0.0, "date": "20260828", "time": "1030", "volume": 1.0}


class _Admission:
    """与 `quote_stream._Admission` 同协议的额度对象。"""

    def __init__(self, limit):
        self.limit, self.used, self._lock = limit, 0, threading.Lock()

    def try_acquire(self):
        with self._lock:
            if self.used >= self.limit:
                return False
            self.used += 1
            return True

    def release(self):
        with self._lock:
            self.used -= 1


class TestGszFetchChainIsGone:
    """v1.16.0:fundgz 2026-07 下线、v1.13.6 起提供者恒返回空;取数链整条删除,不留空壳。"""

    @pytest.mark.parametrize("name", ["_request_gsz", "get_gsz_batch", "get_gsz_batch_supplemental",
                                      "get_gsz_batch_result", "_backfill_gsz_from_cache", "_gsz_cache"])
    def test_fetcher_has_no_gsz_entry_points(self, name):
        assert not hasattr(DataFetcher(), name)

    @pytest.mark.parametrize("name", ["GSZ_FETCH_POOL", "GSZ_BATCH_POOL", "GSZ_PARTIAL_POOL",
                                      "GSZ_SUPPLEMENT_WAIT_SECONDS", "STREAM_GSZ_TIMEOUT", "STREAM_GSZ_MAX_INFLIGHT"])
    def test_module_has_no_gsz_pools_or_knobs(self, name):
        assert not hasattr(data_module, name)

    def test_snapshot_result_has_only_the_price_leg(self, pool, monkeypatch):
        monkeypatch.setattr(FETCHER, "_request_price_batch",
                            lambda codes, **_kw: ({c: _row() for c in codes}, True))
        res = FETCHER.fetch_quotes_snapshot(["sh000300"], executor=pool, deadline=time.monotonic() + 5.0)
        assert set(res) == {"prices", "covered_qt", "prices_complete"}


class TestBatchingAndCoverage:
    def test_splits_into_50_code_batches_and_covers_the_requested_set(self, pool, monkeypatch):
        qt = [f"sz{i:06d}" for i in range(120)]
        seen = []

        def batch(codes, *, session=None, timeout=None):
            seen.append(len(codes))
            return {c: _row() for c in codes}, True

        monkeypatch.setattr(FETCHER, "_request_price_batch", batch)
        res = FETCHER.fetch_quotes_snapshot(qt, executor=pool, deadline=time.monotonic() + 5.0)
        assert sorted(seen) == [20, 50, 50]
        assert res["covered_qt"] == frozenset(qt)
        assert res["prices_complete"] is True and len(res["prices"]) == 120

    def test_failed_batch_is_not_counted_as_covered(self, pool, monkeypatch):
        qt = [f"sz{i:06d}" for i in range(60)]
        first = sorted(qt)[:50]

        def batch(codes, *, session=None, timeout=None):
            if set(codes) == set(first):
                return {}, False                      # 这一批整批没回来
            return {c: _row() for c in codes}, True

        monkeypatch.setattr(FETCHER, "_request_price_batch", batch)
        res = FETCHER.fetch_quotes_snapshot(qt, executor=pool, deadline=time.monotonic() + 5.0)
        assert res["prices_complete"] is False
        assert res["covered_qt"] == frozenset(sorted(qt)[50:])
        assert not (res["covered_qt"] & frozenset(first)), "没回来的批次不得算已覆盖"

    def test_empty_upstream_rows_still_count_as_covered(self, pool, monkeypatch):
        """上游对这些代码一行都没给仍算已覆盖:按「返回了什么」判覆盖会让每个请求都退回 inline。"""
        monkeypatch.setattr(FETCHER, "_request_price_batch", lambda codes, **_kw: ({}, True))
        res = FETCHER.fetch_quotes_snapshot(["sh000300", "sh000905"], executor=pool,
                                            deadline=time.monotonic() + 5.0)
        assert res["prices"] == {} and res["prices_complete"] is True
        assert res["covered_qt"] == frozenset({"sh000300", "sh000905"})

    def test_batch_exception_only_marks_that_batch_incomplete(self, pool, monkeypatch):
        qt = [f"sz{i:06d}" for i in range(60)]
        first = sorted(qt)[:50]

        def batch(codes, *, session=None, timeout=None):
            if set(codes) == set(first):
                raise RuntimeError("upstream down")
            return {c: _row() for c in codes}, True

        monkeypatch.setattr(FETCHER, "_request_price_batch", batch)
        res = FETCHER.fetch_quotes_snapshot(qt, executor=pool, deadline=time.monotonic() + 5.0)
        assert res["prices_complete"] is False and res["covered_qt"] == frozenset(sorted(qt)[50:])

    def test_empty_request_issues_nothing(self, pool, monkeypatch):
        monkeypatch.setattr(FETCHER, "_request_price_batch",
                            lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("不该出网")))
        res = FETCHER.fetch_quotes_snapshot([], executor=pool, deadline=time.monotonic() + 1.0)
        assert res == {"prices": {}, "covered_qt": frozenset(), "prices_complete": True}

    def test_deadline_cuts_the_wait_and_reports_incomplete(self, pool, monkeypatch):
        release = threading.Event()

        def slow(codes, *, session=None, timeout=None):
            release.wait(2.0)
            return {c: _row() for c in codes}, True

        monkeypatch.setattr(FETCHER, "_request_price_batch", slow)
        started = time.monotonic()
        try:
            res = FETCHER.fetch_quotes_snapshot(["sh000300"], executor=pool, deadline=started + 0.05)
        finally:
            release.set()
        assert time.monotonic() - started < 1.0, "到点必须收手,不等慢上游"
        assert res == {"prices": {}, "covered_qt": frozenset(), "prices_complete": False}

    def test_batches_run_concurrently(self, pool, monkeypatch):
        barrier = threading.Barrier(3, timeout=2.0)

        def batch(codes, *, session=None, timeout=None):
            barrier.wait()                            # 三批同时在飞才能通过
            return {c: _row() for c in codes}, True

        monkeypatch.setattr(FETCHER, "_request_price_batch", batch)
        res = FETCHER.fetch_quotes_snapshot([f"sz{i:06d}" for i in range(120)], executor=pool,
                                            deadline=time.monotonic() + 5.0)
        assert res["prices_complete"] is True


class TestCrossRoundAdmission:
    def test_batches_beyond_the_budget_are_dropped_not_queued(self, pool, monkeypatch):
        seen = []

        def batch(codes, *, session=None, timeout=None):
            seen.append(len(codes))
            time.sleep(0.05)                          # 提交第三批时前两批还占着额度
            return {c: _row() for c in codes}, True

        monkeypatch.setattr(FETCHER, "_request_price_batch", batch)
        admission = _Admission(2)
        res = FETCHER.fetch_quotes_snapshot([f"sz{i:06d}" for i in range(150)], executor=pool,
                                            deadline=time.monotonic() + 5.0, price_admission=admission)
        assert len(seen) == 2, "额度只有两个:第三批立刻放弃,不排队"
        assert res["prices_complete"] is False and len(res["covered_qt"]) == 100
        deadline = time.monotonic() + 2.0
        while admission.used and time.monotonic() < deadline:
            time.sleep(0.01)
        assert admission.used == 0, "future 完成后额度必须归还"

    def test_budget_follows_the_abandoned_task_until_it_really_finishes(self, pool, monkeypatch):
        release = threading.Event()

        def slow(codes, *, session=None, timeout=None):
            release.wait(2.0)
            return {c: _row() for c in codes}, True

        monkeypatch.setattr(FETCHER, "_request_price_batch", slow)
        admission = _Admission(4)
        try:
            FETCHER.fetch_quotes_snapshot(["sh000300"], executor=pool, deadline=time.monotonic() + 0.05,
                                          price_admission=admission)
            assert admission.used == 1, "被 deadline 放弃的任务还占着工位,额度不能提前归还"
        finally:
            release.set()
        deadline = time.monotonic() + 2.0
        while admission.used and time.monotonic() < deadline:
            time.sleep(0.01)
        assert admission.used == 0

    def test_shutdown_executor_degrades_instead_of_raising(self, monkeypatch):
        """stop() 与在途轮次竞争时,池已 shutdown 不得让整轮抛出去,拿到的额度也要还。"""
        dead = ThreadPoolExecutor(max_workers=1)
        dead.shutdown(wait=True)
        monkeypatch.setattr(FETCHER, "_request_price_batch",
                            lambda c, **_kw: ({x: _row() for x in c}, True))
        admission = _Admission(4)
        res = FETCHER.fetch_quotes_snapshot(["sh000300"], executor=dead, deadline=time.monotonic() + 1.0,
                                            price_admission=admission)
        assert res["prices"] == {} and res["prices_complete"] is False
        assert res["covered_qt"] == frozenset() and admission.used == 0


class TestParityWithTheRequestPath:
    def test_parsing_shares_one_source_of_truth(self, pool, monkeypatch):
        """同一份上游数据:热流通道与 `get_prices` 必须逐字段相同;热流用调用方给的专用会话。"""
        # qt.gtimg 行格式:[0] 前缀+市场位、[3] 现价、[6] 成交量、[30] 时间戳、[32] 涨跌幅
        fields = ['v_sh000300="1', "沪深300", "000300", "3800.00", "3780.00", "0", "123456"]
        fields += [""] * 23                      # 7..29
        fields += ["20260828103000", "", "0.53", ""]   # 30..33(末位承接收尾的 ";)
        price_text = "~".join(fields) + '";'
        sessions = []

        class _Resp:
            def __init__(self, text):
                self.text = text

        def fake_get(url, **_kw):
            return _Resp(price_text)

        monkeypatch.setattr(FETCHER.session, "get", fake_get)
        inline_prices = FETCHER.get_prices(["sh000300"])

        class _Session:
            @staticmethod
            def get(url, **kw):
                sessions.append("stream")
                return fake_get(url, **kw)

        res = FETCHER.fetch_quotes_snapshot(["sh000300"], executor=pool, deadline=time.monotonic() + 5.0,
                                            session=_Session())
        assert res["prices"] == inline_prices
        # 两边都空的话这条断言是空转 —— 钉住真取到了
        assert inline_prices["sh000300"] == {"price": 3800.0, "change_pct": 0.53,
                                             "date": "20260828", "time": "1030", "volume": 123456.0}
        assert sessions == ["stream"], "热流必须走调用方给的专用 0-retry 会话"
