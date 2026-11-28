"""共享抓取池同池嵌套等待（审查 #19）。

池内任务若再向同一个池提交任务并等待结果，工位被这些等待者占满时内层任务永远排不上：
FC_FETCH_WORKERS=1 时一个外层任务就够，并发时同时等待的外层任务数 ≥ 工位数也一样，
整轮取数卡死且没有超时。扇出点(get_prices / get_nav_full)在池内改为就地顺序执行；
这里按单工位与并发两种场景验证不再自锁，池外调用仍并发扇出。全部不触网。
"""
import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from core import data as core_data
from core.data import DataFetcher, in_global_fetch_worker, new_global_fetch_pool
from core.engine import monitor as monitor_module
from core.engine.monitor import LiveMonitorEngine

_WAIT = 10  # 秒：正常应瞬时完成，等满即视为自锁
_CODES = [f"sh{600000 + i}" for i in range(120)]  # 3 批(50 + 50 + 20)


@pytest.fixture
def small_pool(monkeypatch):
    pools = []

    def make(workers):
        pool = new_global_fetch_pool(workers)
        pools.append(pool)
        monkeypatch.setattr(core_data, "GLOBAL_FETCH_POOL", pool)
        monkeypatch.setattr(monitor_module, "GLOBAL_FETCH_POOL", pool)
        return pool

    yield make
    for pool in pools:
        # 回归时外层会卡在等内层：取消排队任务让外层收到 CancelledError 退出，测试进程不挂死。
        pool.shutdown(wait=False, cancel_futures=True)


def _fake_batches(calls):
    def fake_batch(batch):
        calls.append((threading.current_thread().name, len(batch)))
        return {code: {"price": 1.0} for code in batch}, True
    return fake_batch


class TestWorkerMarker:
    def test_global_pool_workers_are_marked(self):
        assert core_data.GLOBAL_FETCH_POOL.submit(in_global_fetch_worker).result(timeout=_WAIT) is True

    def test_caller_thread_and_other_pools_are_not_marked(self):
        assert in_global_fetch_worker() is False
        with ThreadPoolExecutor(max_workers=1) as other:
            assert other.submit(in_global_fetch_worker).result(timeout=_WAIT) is False


class TestGetPrices:
    @pytest.mark.parametrize("workers", [1, 2])
    def test_all_workers_waiting_in_pool_do_not_self_deadlock(self, small_pool, monkeypatch, workers):
        pool = small_pool(workers)
        calls = []
        fetcher = DataFetcher()
        monkeypatch.setattr(fetcher, "_request_price_batch", _fake_batches(calls))
        # 工位全被外层 get_prices 占住：旧实现里每个外层都在等排不上的内层批次。
        outer = [pool.submit(fetcher.get_prices, list(_CODES)) for _ in range(workers)]
        for future in outer:
            assert set(future.result(timeout=_WAIT)) == set(_CODES)
        assert sorted(n for _, n in calls) == sorted([50, 50, 20] * workers)
        assert all(name.startswith("fetch") for name, _ in calls)

    def test_outside_pool_still_fans_out_to_workers(self, small_pool, monkeypatch):
        small_pool(4)
        calls = []
        fetcher = DataFetcher()
        monkeypatch.setattr(fetcher, "_request_price_batch", _fake_batches(calls))
        assert set(fetcher.get_prices(list(_CODES))) == set(_CODES)
        caller = threading.current_thread().name
        assert sorted(n for _, n in calls) == [20, 50, 50]
        assert all(name != caller and name.startswith("fetch") for name, _ in calls)


class _FakeResp:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200
        self.content = json.dumps(payload).encode("utf-8")
        self.text = json.dumps(payload, ensure_ascii=False)
        self.headers = {"Content-Length": str(len(self.content))}

    def json(self):
        return self._payload


class _Upstream:
    """5 页 lsjz(95 条，日期跨页唯一)，记录每次分页请求所在线程。"""

    def __init__(self):
        sizes = {1: 20, 2: 20, 3: 20, 4: 20, 5: 15}
        self.pages = {
            page: [{"FSRQ": f"2024-{page:02d}-{day:02d}", "DWJZ": "1.0000", "JZZZL": "0.1"}
                   for day in range(1, n + 1)]
            for page, n in sizes.items()
        }
        self.total = sum(sizes.values())
        self.requests = []
        self._lock = threading.Lock()

    def get(self, url, params=None, **kw):
        page = int((params or {}).get("pageIndex", 1))
        with self._lock:
            self.requests.append((page, threading.current_thread().name))
        payload = {"Data": {"LSJZList": self.pages[page]}}
        if page == 1:
            payload["TotalCount"] = self.total
        return _FakeResp(payload)


def _nav_fetcher():
    fetcher = DataFetcher()
    fetcher.session = _Upstream()
    return fetcher


class TestGetNavFull:
    def test_single_worker_pool_fetches_pages_in_place(self, small_pool):
        pool = small_pool(1)
        fetcher = _nav_fetcher()
        future = pool.submit(fetcher.get_nav_full, "000001", require_complete=True,
                             cache_result=False, skip_cache_read=True)
        records = future.result(timeout=_WAIT)
        assert len(records) == 95
        requests = fetcher.session.requests
        assert sorted(page for page, _ in requests) == [1, 2, 3, 4, 5]
        assert len({name for _, name in requests}) == 1  # 都在外层所在的唯一工位上就地完成

    def test_concurrent_outer_calls_exceeding_workers_complete(self, small_pool):
        pool = small_pool(2)
        fetchers = [_nav_fetcher() for _ in range(3)]
        futures = [pool.submit(f.get_nav_full, f"00000{i}", require_complete=True,
                               cache_result=False, skip_cache_read=True)
                   for i, f in enumerate(fetchers, 1)]
        assert [len(fut.result(timeout=_WAIT)) for fut in futures] == [95, 95, 95]

    def test_outside_pool_pages_still_run_on_workers(self, small_pool):
        small_pool(4)
        fetcher = _nav_fetcher()
        records = fetcher.get_nav_full("000001", require_complete=True,
                                       cache_result=False, skip_cache_read=True)
        assert len(records) == 95
        caller = threading.current_thread().name
        later_pages = [name for page, name in fetcher.session.requests if page > 1]
        assert later_pages and all(name != caller and name.startswith("fetch") for name in later_pages)


@pytest.fixture
def engine(monkeypatch):
    monkeypatch.setenv("FC_MODEL_SHADOW", "0")
    monkeypatch.setenv("FC_SHADOW_ANCHORS", "0")
    eng = LiveMonitorEngine()
    monkeypatch.setattr(eng, "_fetch_nav_worker", lambda code, cache=None: (code, None))
    monkeypatch.setattr(eng, "_submit_holding_fetches", lambda fund_list: None)
    monkeypatch.setattr(eng, "_collect_holding_results", lambda: {})
    monkeypatch.setattr(monitor_module.nav_confirm_log, "observe_batch", lambda acts: None)
    # 固定走热流未命中的 inline 路径，且不往全局热流垫快照。
    monkeypatch.setattr(monitor_module.quote_stream, "acquire_partial", lambda needed_qt, codes: None)
    monkeypatch.setattr(monitor_module.quote_stream, "note_inline_round", lambda *args: None)
    return eng


def test_monitor_round_completes_on_single_worker_pool(engine, small_pool, monkeypatch):
    """monitor 把 get_prices 投进共享池；单工位时旧实现在这里永久卡住。"""
    small_pool(1)
    calls = []
    monkeypatch.setattr(monitor_module.FETCHER, "_request_price_batch", _fake_batches(calls))
    monkeypatch.setattr(engine, "_collect_needed_qt_codes", lambda fund_list, cache: list(_CODES))
    funds = [{"code": f"0000{i:02d}", "name": f"基金{i}"} for i in range(1, 6)]
    out = {}

    def run():
        out["result"] = engine._fetch_all_data(funds, {})

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(_WAIT)
    assert not worker.is_alive(), "单工位共享池下 monitor 取数自锁"
    prices = out["result"]
    assert set(prices) == set(_CODES)
    assert sorted(n for _, n in calls) == [20, 50, 50]
