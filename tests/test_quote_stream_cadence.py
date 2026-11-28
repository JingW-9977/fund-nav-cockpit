"""v1.9.45 行情热流的**固定网格时序证据**(review P1-1 / P3 的回归)。

初版的「每 5s 抓一次」只是句愿望:plan(要拿 `CACHE_LOCK`)、prices、黄金、FX 全
串在调度线程里,任何一段慢下来整条节拍就跟着漂,而且**跳过的整拍一次都不被计数**
(`skipped` 恒 0,于是 TODO 里「观察 skipped 是否长期非零」根本无法执行)。

本文件用三种慢法各压一遍,断言两件事:
  ① 网格不漂 —— 调度线程按 `origin + k*period` 继续走,慢的是轮次/旁路,不是节拍;
  ② 计数不撒谎 —— `attempts == dispatched + skipped`,吃不下的拍必须出现在 `skipped` 里。

全部不触网(打在 `FundDataFetcher` 的单请求方法上),时间尺度压到 50ms 一拍。
"""
import threading
import time


from core.config import CACHE_LOCK
from core.engine import quote_stream as qs

PERIOD = 0.05
DEADLINE = 0.04
RUN_SECONDS = 0.45
# 网格容差:单拍 50ms 的量级上,pytest / GC / 线程调度的抖动是实打实的,所以只断言
# 「没有出现数倍于节拍的空洞」——慢 plan / 慢 warm 一旦回到调度线程,空洞就是 6 拍起。
MAX_GAP_PERIODS = 4
MIN_COVERAGE = 0.6


def _fast_upstream(monkeypatch, price_hold: float = 0.0):
    def batch(_batch, *, session=None, timeout=None):
        if price_hold:
            time.sleep(price_hold)
        return {"sh000300": {"price": 1.0, "change_pct": 0.1}}, True

    monkeypatch.setattr(qs.FETCHER, "_request_price_batch", batch)


def _no_warm(monkeypatch):
    monkeypatch.setattr(qs, "warm_gold_prices", lambda *a, **k: False)
    monkeypatch.setattr(qs, "warm_fx_rates", lambda *a, **k: False)


def _no_seed(monkeypatch):
    monkeypatch.setattr(qs.QuoteStream, "_build_seed",
                        staticmethod(lambda: (frozenset(), frozenset(), False)))


def _instrument(stream):
    """记下每个网格点**真被走到**的时刻(调度线程视角)。"""
    marks: list[float] = []
    original = stream._on_grid_point

    def wrapped():
        marks.append(time.monotonic())
        original()

    stream._on_grid_point = wrapped
    return marks


def _new_stream(monkeypatch):
    stream = qs.QuoteStream(period_seconds=PERIOD, round_deadline=DEADLINE)
    stream.register_demand({"sh000300"}, {"270042"})
    return stream


def _run(stream, seconds: float = RUN_SECONDS):
    marks = _instrument(stream)
    assert stream.start() is True
    try:
        time.sleep(seconds)
    finally:
        stream.stop(timeout=2.0)
    return marks


def _assert_grid_held(marks, seconds: float = RUN_SECONDS):
    expected = seconds / PERIOD
    assert len(marks) >= expected * MIN_COVERAGE, \
        f"网格点被吃掉了:{seconds}s / {PERIOD}s 只走到 {len(marks)} 个"
    gaps = [b - a for a, b in zip(marks, marks[1:])]
    if gaps:
        assert max(gaps) < MAX_GAP_PERIODS * PERIOD, \
            f"节拍出现 {max(gaps):.3f}s 的空洞(> {MAX_GAP_PERIODS} 拍),调度线程被什么东西按住了"


def _assert_counters_are_honest(stream):
    stats = stream.stats()
    assert stats["attempts"] == stats["dispatched"] + stats["skipped"], \
        f"计数自相矛盾:{stats}"
    return stats


class TestGridSurvivesSlowDependencies:
    def test_slow_plan_refresh_does_not_shift_the_grid(self, monkeypatch):
        """种子刷新要拿 `CACHE_LOCK`(`run_monitor` 整段持有它)—— 初版把它放在调度
        线程里,一次估值就能把整条节拍按住。"""
        _fast_upstream(monkeypatch)
        _no_warm(monkeypatch)
        monkeypatch.setattr(
            qs.QuoteStream, "_build_seed",
            staticmethod(lambda: (time.sleep(0.3), (frozenset(), frozenset(), False))[1]))
        stream = _new_stream(monkeypatch)
        marks = _run(stream)
        _assert_grid_held(marks)
        stats = _assert_counters_are_honest(stream)
        assert stats["dispatched"] >= RUN_SECONDS / PERIOD * MIN_COVERAGE

    def test_cadence_never_waits_on_the_cache_lock(self, monkeypatch):
        """直接压真锁:主线程独占 `CACHE_LOCK` 0.3s,调度线程必须照常走网格。"""
        _fast_upstream(monkeypatch)
        _no_warm(monkeypatch)

        def _seed_under_cache_lock():
            with CACHE_LOCK:
                time.sleep(0.3)
            return frozenset(), frozenset(), False

        monkeypatch.setattr(qs.QuoteStream, "_build_seed", staticmethod(_seed_under_cache_lock))
        stream = _new_stream(monkeypatch)
        marks = _instrument(stream)
        holder_done = threading.Event()

        def hold_lock():
            with CACHE_LOCK:
                time.sleep(0.3)
            holder_done.set()

        assert stream.start() is True
        t = threading.Thread(target=hold_lock)
        t.start()
        try:
            time.sleep(RUN_SECONDS)
        finally:
            stream.stop(timeout=2.0)
            t.join(timeout=2.0)
        assert holder_done.is_set()
        _assert_grid_held(marks)
        _assert_counters_are_honest(stream)

    def test_slow_derived_warm_does_not_shift_the_grid(self, monkeypatch):
        """汇率主备源和黄金上游都可能超时，预热必须在旁路线程单飞。"""
        _fast_upstream(monkeypatch)
        _no_seed(monkeypatch)
        monkeypatch.setattr(qs, "warm_gold_prices", lambda *a, **k: time.sleep(0.3))
        monkeypatch.setattr(qs, "warm_fx_rates", lambda *a, **k: time.sleep(0.3))
        stream = _new_stream(monkeypatch)
        stream.note_fx_needed(True)
        marks = _run(stream)
        _assert_grid_held(marks)
        stats = _assert_counters_are_honest(stream)
        assert stats["dispatched"] >= RUN_SECONDS / PERIOD * MIN_COVERAGE

    def test_slow_fetch_is_cut_by_the_deadline_instead_of_shifting_the_grid(self, monkeypatch):
        """review 的原始复现:period=.05 而单轮上游要 .12 —— 旧实现真实 starts 只有 3 次、
        间隔 .15。现在单轮被 deadline 砍在 40ms,网格照走,慢上游如实体现为 `failures`
        (拿不到 prices 就**不发布**,绝不拿空结果冒充新鲜)。"""
        _fast_upstream(monkeypatch, price_hold=0.12)
        _no_seed(monkeypatch)
        _no_warm(monkeypatch)
        stream = _new_stream(monkeypatch)
        marks = _run(stream)
        _assert_grid_held(marks)
        stats = _assert_counters_are_honest(stream)
        assert stats["dispatched"] >= RUN_SECONDS / PERIOD * MIN_COVERAGE
        assert stats["failures"] > 0, f"慢上游必须如实计失败:{stats}"
        assert stats["published"] == 0, "没拿到 prices 就不该有任何发布"
        assert stats["last_cycle_ms"] <= DEADLINE * 1000 * 1.6, \
            f"单轮没有被 deadline 砍住:{stats['last_cycle_ms']}ms"

    def test_exhausted_overlap_budget_is_reported_as_skipped(self, monkeypatch):
        """review 的 `reported_skipped=0`:轮次本身跑满 .12s(超过节拍)时,重叠额度会被
        占满 —— 那些拍必须**真进 `skipped`**,不能像旧实现那样被重算网格点静默吞掉。"""
        _no_seed(monkeypatch)
        _no_warm(monkeypatch)
        stream = qs.QuoteStream(period_seconds=PERIOD, round_deadline=DEADLINE)
        stream.register_demand({"sh000300"}, set())
        stream._tick = lambda: time.sleep(0.12)
        marks = _run(stream)
        _assert_grid_held(marks)
        stats = _assert_counters_are_honest(stream)
        assert stats["skipped"] > 0, f"重叠额度满却报 skipped=0:{stats}"
        assert stats["dispatched"] > 0

    def test_no_backlog_catch_up_after_a_long_stall(self, monkeypatch):
        """落后于网格时只跳到下一个未来网格点,**不补积压**;错过的拍进 `overruns`。"""
        _fast_upstream(monkeypatch)
        _no_seed(monkeypatch)
        _no_warm(monkeypatch)
        stream = qs.QuoteStream(period_seconds=PERIOD, round_deadline=DEADLINE)
        stream.register_demand({"sh000300"}, set())
        stalled = {"done": False}
        original = stream._on_grid_point
        marks: list[float] = []

        def wrapped():
            marks.append(time.monotonic())
            if not stalled["done"]:
                stalled["done"] = True
                time.sleep(0.25)                  # 调度线程自己被按住 5 拍
            original()

        stream._on_grid_point = wrapped
        assert stream.start() is True
        try:
            time.sleep(RUN_SECONDS)
        finally:
            stream.stop(timeout=2.0)
        stats = stream.stats()
        assert stats["overruns"] >= 3, f"错过的整拍必须如实计入 overruns:{stats}"
        gaps = [b - a for a, b in zip(marks, marks[1:])]
        # 补积压的表现是「停顿结束后连着几次零间隔的补跑」——这里必须看不到。
        assert sum(1 for g in gaps if g < PERIOD * 0.5) == 0, f"出现了补积压:{gaps}"


class TestCounterSemantics:
    def test_failures_are_cumulative_while_consecutive_resets(self, monkeypatch):
        """P3:初版 `_failures` 是生命周期累计,日志却写「连续」,而且成功从不归零。"""
        _no_seed(monkeypatch)
        _no_warm(monkeypatch)
        stream = qs.QuoteStream(period_seconds=PERIOD, round_deadline=5.0)
        stream.register_demand({"sh000300"}, set())
        monkeypatch.setattr(qs.FETCHER, "_request_price_batch",
                            lambda _b, **_kw: ({}, False))
        stream._tick()
        stream._tick()
        assert stream.stats()["failures"] == 2
        assert stream.stats()["consecutive_failures"] == 2
        monkeypatch.setattr(qs.FETCHER, "_request_price_batch",
                            lambda _b, **_kw: ({"sh000300": {"price": 1.0}}, True))
        stream._tick()
        stats = stream.stats()
        assert stats["failures"] == 2, "累计失败不得被成功抹掉"
        assert stats["consecutive_failures"] == 0
        assert stats["published"] == 1
        stream.stop(timeout=2.0)

    def test_published_counts_publications_not_attempts(self, monkeypatch):
        _no_seed(monkeypatch)
        _no_warm(monkeypatch)
        stream = qs.QuoteStream(period_seconds=PERIOD, round_deadline=5.0)
        stream.register_demand({"sh000300"}, set())
        _fast_upstream(monkeypatch)
        stream._on_grid_point()
        stream._on_grid_point()
        time.sleep(0.2)
        stats = stream.stats()
        assert stats["attempts"] == 2
        assert stats["published"] == 2
        assert stats["last_cycle_ms"] >= 0
        stream.stop(timeout=2.0)

    def test_empty_plan_is_counted_separately_from_failure(self, monkeypatch):
        _no_seed(monkeypatch)
        _no_warm(monkeypatch)
        stream = qs.QuoteStream(period_seconds=PERIOD, round_deadline=5.0)
        stream._tick()
        stats = stream.stats()
        assert stats["empty_plan"] == 1
        assert stats["failures"] == 0 and stats["published"] == 0
        stream.stop(timeout=2.0)
