"""v1.9.45 行情热流的**代际隔离 / 跨轮准入 / 冷启动第一拍**回归(review 修复轮)。

四条都是「计数与结构」层面的正确性,不含任何估值 / 金额 / 份额语义:

1. **代际(P1-1)**:`stop()` 之后旧一代的在途任务即使继续收尾,也不得发布快照、
   不得推进 `seq`、不得改新一代的计数 / 游标 / 单飞标记、不得让新一代的 in-flight
   变成负数、更不得把已关的池重建出来。
2. **跨轮准入(P1-2)**:`ThreadPoolExecutor` 的工作队列本身**无界** —— 单轮 deadline
   只让本轮收手,被放弃的任务仍在池里,下一拍照常 submit。没有跨轮共享的非阻塞
   额度,轮数一多 `submitted = running + queued` 就无限增长。
3. **冷启动(P1-4)**:`start()` 之后的**第一个固定网格点**必须已经有完整计划并真发起
   prices,不能等到第二拍。
4. **提交线性化(P1-A / P1-B)**:代身份的「检查」与「写入」必须在同一把锁里 —— 旧代
   通过检查之后才切代,它回来提交时仍须被拒。这一条不是「切代后才调用函数」那种弱验证,
   而是把 barrier 精确设在**已通过检查、尚未提交**的那一刻。

全部不触网(打在 `FundDataFetcher` 的单请求方法上)。
"""
import threading
import time

import pytest

from core.config import MARKET_PROBES
from core.engine import quote_stream as qs


def _no_seed(monkeypatch):
    monkeypatch.setattr(qs.QuoteStream, "_build_seed",
                        staticmethod(lambda: (frozenset(), frozenset(), False)))


def _no_derived_warm(monkeypatch):
    monkeypatch.setattr(qs, "warm_gold_prices", lambda *a, **k: False)
    monkeypatch.setattr(qs, "warm_fx_rates", lambda *a, **k: False)


def _wait_until(predicate, timeout=5.0, interval=0.005):
    limit = time.monotonic() + timeout
    while time.monotonic() < limit:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class TestGenerationIsolation:
    """☠ P1-1:只给调度线程的 Event 分代是不够的 —— 轮次 / 旁路 / 池 / 发布位 / 计数 /
    游标全都得有代身份,否则 `stop()` 只是「让 scheduler 退出」,旧 round 一旦解冻就会
    穿越回来改新一代的账。"""

    def test_old_round_cannot_publish_or_corrupt_the_new_generation(self, monkeypatch):
        _no_seed(monkeypatch)
        _no_derived_warm(monkeypatch)
        entered = threading.Event()
        release = threading.Event()

        def blocking_batch(batch, *, session=None, timeout=None):
            entered.set()
            release.wait(10.0)
            return {"sh000300": {"price": "old"}}, True

        monkeypatch.setattr(qs.FETCHER, "_request_price_batch", blocking_batch)
        # 长周期 = 调度线程绝不自发跑;网格点全部由主线程手动触发,时序完全可控。
        # round_deadline 给足:旧轮次必须**真卡在 wait 里**跨过 stop / start。
        stream = qs.QuoteStream(period_seconds=3600.0, round_deadline=30.0)
        stream.register_demand({"sh000300"}, set())
        try:
            assert stream.start() is True
            old_gen = stream._generation
            stream._on_grid_point()
            assert entered.wait(5.0), "旧代 round 没能进入抓取"

            # scheduler 确认死亡(旧 round 仍卡在上游里)
            stream.stop(timeout=3.0)
            assert stream.is_running() is False
            assert stream._thread is None
            assert old_gen.pools == {}, "stop 必须把该代的池全部关掉并清空"

            # 新一代:同一条上游换成快速返回
            monkeypatch.setattr(qs.FETCHER, "_request_price_batch",
                                lambda b, **_kw: ({"sh000300": {"price": "new"}}, True))
            assert stream.start() is True
            new_gen = stream._generation
            assert new_gen is not old_gen
            assert new_gen.round_inflight == 0
            stream._on_grid_point()
            assert _wait_until(lambda: stream.stats()["published"] >= 1), \
                f"新一代没能发布:{stream.stats()}"
            new_seq = stream.current().seq
            assert stream.current().prices["sh000300"]["price"] == "new"

            # 放开旧代:它现在才拿到 "old" 这份行情并走完 _tick / _round_worker
            release.set()
            assert _wait_until(lambda: old_gen.round_inflight == 0), \
                "旧代 round 没有收尾,后续断言无意义"
            time.sleep(0.15)

            snapshot = stream.current()
            assert snapshot.prices["sh000300"]["price"] == "new", "旧代覆盖了新一代的快照"
            assert snapshot.seq == new_seq, "旧代推进了 seq"
            assert old_gen.counters.get("published") == 0, "旧代不得记发布"
            stats = stream.stats()
            assert stats["published"] == 1, "旧代收尾改了新一代的计数"
            assert stats["inflight"] == 0
            assert stats["inflight"] >= 0 and old_gen.round_inflight >= 0, \
                "in-flight 被减成负数"
            assert old_gen.pools == {}, "旧代把已关的池重建出来了"
            assert old_gen is not new_gen
        finally:
            release.set()
            stream.stop(timeout=3.0)

    def test_closed_generation_refuses_to_rebuild_pools(self, monkeypatch):
        """`stop()` 与 `_ensure_pool` 的竞争面:关代之后再要池必须直接拒绝,
        否则旧代会在 closing 之后把池(和它的线程)重新造出来。"""
        _no_seed(monkeypatch)
        _no_derived_warm(monkeypatch)
        stream = qs.QuoteStream(period_seconds=3600.0, round_deadline=5.0)
        assert stream.start() is True
        gen = stream._generation
        assert gen.pool("side", 2, "fc-quote-side") is not None
        stream.stop(timeout=3.0)
        assert gen.pools == {}
        for key, workers, name in (("round", 2, "fc-quote-round"),
                                   ("price", 4, "fc-quote-price"),
                                   ("fetch", 8, "fc-quote-fetch"),
                                   ("side", 2, "fc-quote-side")):
            with pytest.raises(RuntimeError):
                gen.pool(key, workers, name)
        assert gen.pools == {}
        # 关代之后连派发都进不去(不占额度、不建池)
        assert stream._dispatch_round(gen) is False
        assert gen.round_inflight == 0

    def test_closed_generation_cannot_publish(self, monkeypatch):
        """发布位的代身份校验(整链证据见上面那条,这里钉住最小单元)。"""
        _no_seed(monkeypatch)
        stream = qs.QuoteStream(period_seconds=3600.0, round_deadline=5.0)
        assert stream.start() is True
        old_gen = stream._generation
        assert stream._publish(prices={"sh000300": {"price": 1.0}}, qt_codes={"sh000300"}, fund_codes=set(),
                               cycle_ms=1.0, degraded=False, source="stream") is not None
        seq = stream.current().seq
        stream.stop(timeout=3.0)
        assert stream.start() is True
        try:
            prev = stream._bind_gen(old_gen)         # 模拟旧代 worker 现在才收尾
            try:
                assert stream._publish(prices={"sh000300": {"price": 9.9}}, qt_codes={"sh000300"}, fund_codes=set(),
                                       cycle_ms=1.0, degraded=False, source="stream") is None
            finally:
                stream._local.gen = prev
            assert stream.current().prices["sh000300"]["price"] == 1.0
            assert stream.current().seq == seq, "旧代不得推进 seq"
        finally:
            stream.stop(timeout=3.0)

    def test_old_side_worker_cannot_touch_the_new_generation(self, monkeypatch):
        """旁路(种子 / 预热)同一条代际机制:旧代 worker 的 finally 只清自己那份单飞标记,
        也不得把过期的种子写回新一代的计划。"""
        _no_derived_warm(monkeypatch)
        gate = threading.Event()
        state = {"block": False}
        entered = threading.Event()

        def seed():
            if state["block"]:
                entered.set()
                gate.wait(10.0)
                return frozenset({"OLD"}), frozenset(), False
            return frozenset({"NEW"}), frozenset(), False

        monkeypatch.setattr(qs.QuoteStream, "_build_seed", staticmethod(seed))
        monkeypatch.setattr(qs.FETCHER, "_request_price_batch",
                            lambda b, **_kw: ({"sh000300": {"price": 1.0}}, True))
        stream = qs.QuoteStream(period_seconds=3600.0, round_deadline=5.0)
        try:
            assert stream.start() is True                 # 启动种子:立即返回 NEW
            old_gen = stream._generation
            state["block"] = True
            stream._seed_ts = time.monotonic() - qs.SEED_REFRESH_SECONDS - 1
            stream._on_grid_point()                       # 旧代旁路进种子刷新并卡住
            assert entered.wait(5.0)
            assert old_gen.seed_inflight is True

            stream.stop(timeout=3.0)
            state["block"] = False
            assert stream.start() is True
            new_gen = stream._generation
            assert new_gen.seed_inflight is False, "新一代的单飞标记必须是自己的"
            assert stream._seed_qt == frozenset({"NEW"})

            gate.set()                                    # 旧代 worker 现在才收尾
            assert _wait_until(lambda: old_gen.seed_inflight is False)
            time.sleep(0.15)
            assert new_gen.seed_inflight is False, "旧代 finally 动了新一代的单飞标记"
            assert stream._seed_qt == frozenset({"NEW"}), "旧代把过期种子写回了新一代计划"
        finally:
            gate.set()
            stream.stop(timeout=3.0)

    def test_old_warm_worker_flag_is_generation_scoped(self, monkeypatch):
        _no_seed(monkeypatch)
        gate = threading.Event()
        entered = threading.Event()
        monkeypatch.setattr(qs, "warm_fx_rates", lambda *a, **k: False)
        monkeypatch.setattr(qs, "warm_gold_prices",
                            lambda *a, **k: (entered.set(), gate.wait(10.0))[1])
        monkeypatch.setattr(qs.FETCHER, "_request_price_batch",
                            lambda b, **_kw: ({"sh000300": {"price": 1.0}}, True))
        stream = qs.QuoteStream(period_seconds=3600.0, round_deadline=5.0)
        try:
            assert stream.start() is True
            old_gen = stream._generation
            stream._on_grid_point()
            assert entered.wait(5.0)
            assert old_gen.warm_inflight is True
            stream.stop(timeout=3.0)
            assert stream.start() is True
            new_gen = stream._generation
            assert new_gen.warm_inflight is False
            gate.set()
            assert _wait_until(lambda: old_gen.warm_inflight is False)
            time.sleep(0.1)
            assert new_gen.warm_inflight is False, "旧代 finally 动了新一代的预热单飞标记"
        finally:
            gate.set()
            stream.stop(timeout=3.0)


class TestCommitLinearization:
    """☠ P1-A / P1-B:代身份「检查 → 写入」之间只要能插进一次 stop + start,旧代就会
    把自己那份过期结果提交到**新一代**的位置上。

    上面 `TestGenerationIsolation` 那几条都是「切代之后**才调用**」——它们只能证明入口
    检查有效,证明不了「已经通过检查、停在提交前」这条真正的交错。这里把 barrier 直接
    打在内部 commit helper 之前:旧代必然是**先通过 guard、后跨过切代**才提交,于是
    「只在函数入口检查一次」的写法确定失败,而 guard+commit 同锁的写法稳定通过。
    """

    def test_old_publish_that_passed_precheck_cannot_commit_after_generation_switch(self, monkeypatch):
        """P1-A:旧代 publish 停在提交前 → stop + start + 新代发布 → 旧代才提交。

        坏实现的真实输出是 `{final_price: old, seq: 2, generation: 2}`:更新的序号配
        更旧的行情。修好之后旧代必须返回 None,快照与 `seq` 一个字节都不许动。
        """
        _no_seed(monkeypatch)
        _no_derived_warm(monkeypatch)
        parked = threading.Event()
        release = threading.Event()
        state = {"park": True}
        real_commit = qs.QuoteStream._commit_publish

        def commit(self, gen, payload, *, only_if_empty=False):
            if state["park"]:                        # 只拦旧代那一次
                state["park"] = False
                parked.set()
                release.wait(10.0)
            return real_commit(self, gen, payload, only_if_empty=only_if_empty)

        monkeypatch.setattr(qs.QuoteStream, "_commit_publish", commit)
        stream = qs.QuoteStream(period_seconds=3600.0, round_deadline=5.0)
        outcome = {}

        def old_publisher():
            stream._bind_gen(old_gen)                # 模拟旧代轮次线程
            outcome["result"] = stream._publish(
                prices={"sh000300": {"price": "old"}}, qt_codes={"sh000300"}, fund_codes=set(),
                cycle_ms=1.0, degraded=False, source="stream")

        thread = None
        try:
            assert stream.start() is True
            old_gen = stream._generation
            thread = threading.Thread(target=old_publisher, name="old-publisher", daemon=True)
            thread.start()
            assert parked.wait(5.0), "旧代 publish 没能停在「已过检查、未提交」那一刻"

            # 旧代仍卡在提交前:此刻切代,新一代先发布
            stream.stop(timeout=3.0)
            assert stream.start() is True
            new_gen = stream._generation
            assert new_gen is not old_gen
            new = stream._publish(prices={"sh000300": {"price": "new"}}, qt_codes={"sh000300"}, fund_codes=set(),
                                  cycle_ms=1.0, degraded=False, source="stream")
            assert new is not None, "新一代自己都没发布成功,后续断言无意义"

            release.set()                            # 旧代现在才提交
            thread.join(10.0)
            assert thread.is_alive() is False
            assert outcome["result"] is None, "旧代在切代之后仍然提交了发布"
            snapshot = stream.current()
            assert snapshot.prices["sh000300"]["price"] == "new", "旧代覆盖了新一代的快照"
            assert snapshot.seq == new.seq, "旧代推进了 seq"
            assert old_gen.counters.get("published") == 0
        finally:
            release.set()
            if thread is not None:
                thread.join(5.0)
            stream.stop(timeout=3.0)

    def test_old_seed_worker_that_passed_guard_cannot_commit_after_generation_switch(self, monkeypatch):
        """P1-B:旧代种子 worker 停在提交前 → stop + start 写入 NEW → 旧代才提交。

        坏实现的真实输出是 `{final_seed: [OLD], generation: 2, seed_ts_is_fresh: True}`:
        过期计划被写回,还顺手刷新了新鲜度,于是它能被当成新鲜计划驻留 60s(`SEED_REFRESH_SECONDS`)。
        """
        _no_derived_warm(monkeypatch)
        parked = threading.Event()
        release = threading.Event()
        state = {"park": False, "plan": (frozenset({"OLD"}), frozenset(), False)}
        committed = []
        real_commit = qs.QuoteStream._commit_seed

        monkeypatch.setattr(qs.QuoteStream, "_build_seed", staticmethod(lambda: state["plan"]))

        def commit(self, gen, plan, *, ts):
            if state["park"]:                        # 只拦旧代那一次
                state["park"] = False
                parked.set()
                release.wait(10.0)
            result = real_commit(self, gen, plan, ts=ts)
            committed.append(result)
            return result

        monkeypatch.setattr(qs.QuoteStream, "_commit_seed", commit)
        stream = qs.QuoteStream(period_seconds=3600.0, round_deadline=5.0)
        thread = None
        try:
            assert stream.start() is True             # 启动种子:OLD(不拦)
            old_gen = stream._generation
            assert stream._seed_qt == frozenset({"OLD"})

            state["park"] = True
            thread = threading.Thread(target=lambda: stream._seed_worker(old_gen),
                                      name="old-seed", daemon=True)
            thread.start()
            assert parked.wait(5.0), "旧代种子没能停在「已过 guard、未提交」那一刻"

            # 旧代仍卡在提交前:此刻切代,新一代的 start 备种写入 NEW
            state["plan"] = (frozenset({"NEW"}), frozenset(), False)
            stream.stop(timeout=3.0)
            assert stream.start() is True
            assert stream._generation is not old_gen
            assert stream._seed_qt == frozenset({"NEW"})
            fresh_ts = stream._seed_ts

            release.set()                            # 旧代现在才提交
            thread.join(10.0)
            assert thread.is_alive() is False
            assert committed[-1] is False, "旧代在切代之后仍然提交了种子计划"
            assert stream._seed_qt == frozenset({"NEW"}), "旧代把过期计划写回了新一代"
            assert stream._seed_ts == fresh_ts, "旧代刷新了新鲜度,过期计划会被当新鲜的用"
        finally:
            release.set()
            if thread is not None:
                thread.join(5.0)
            stream.stop(timeout=3.0)


class TestCrossRoundAdmission:
    """☠ P1-2:单轮 deadline 只约束**本次调用**,跨轮完全不设防。
    底层任务永久阻塞时,`submitted = running + queued` 必须停在固定硬上限,不随轮数增长;
    拿不到额度的那一轮如实上报 incomplete / failure,**不在 worker 里等信号量**、
    也不把等待中的任务塞进无界队列(cancel 排队 future 并不会把它从队列里物理移除,
    所以 cancel 不能当边界)。"""

    ROUNDS = 12

    def _blocking(self, release):
        def fn(*_a, **_kw):
            release.wait(20.0)
            return {}, True
        return fn

    def test_price_submissions_stay_capped_across_deadline_overruns(self, monkeypatch):
        _no_seed(monkeypatch)
        _no_derived_warm(monkeypatch)
        release = threading.Event()
        started = {"n": 0}
        lock = threading.Lock()

        def blocking_batch(batch, *, session=None, timeout=None):
            with lock:
                started["n"] += 1
            release.wait(20.0)
            return {c: {"price": 1.0} for c in batch}, True

        monkeypatch.setattr(qs.FETCHER, "_request_price_batch", blocking_batch)
        stream = qs.QuoteStream(period_seconds=3600.0, round_deadline=0.05)
        stream.register_demand({"sh000300"}, set())
        try:
            mid = None
            for i in range(self.ROUNDS):
                stream._tick()
                if i == self.ROUNDS - 4:            # 额度早已打满,再跑 3 轮不该有任何增长
                    mid = stream._generation.pools["price"]._work_queue.qsize()
            gen = stream._generation
            queued = gen.pools["price"]._work_queue.qsize()
            submitted = gen.price_admission.in_use()
            assert submitted == qs.PRICE_MAX_SUBMITTED, \
                f"跨轮准入没有生效,submitted={submitted}"
            assert submitted <= qs.PRICE_MAX_SUBMITTED
            assert queued == mid, f"队列随轮数增长:第 7 轮 {mid} → 第 12 轮 {queued}"
            assert queued == qs.PRICE_MAX_SUBMITTED - qs.PRICE_WORKERS
            assert started["n"] == qs.PRICE_WORKERS, \
                f"真正跑起来的任务只应占满工位:{started['n']}"
            # 拿不到额度的那些轮:如实上报,不发布、不伪造新鲜度
            assert stream.stats()["failures"] == self.ROUNDS
            assert stream.stats()["published"] == 0
            assert stream.current() is None

            # 放开后必须能恢复抓取
            release.set()
            assert _wait_until(lambda: gen.price_admission.in_use() == 0), \
                f"future 完成后没有归还额度:{gen.price_admission.in_use()}"
            stream._tick()
            assert stream.stats()["published"] == 1, "额度归还后没能恢复发布"
        finally:
            release.set()
            stream.stop(timeout=3.0)

    def test_new_generation_starts_with_a_full_budget(self, monkeypatch):
        """旧代永久阻塞的任务占着旧代的额度;重启后的新一代必须从满额开工。"""
        _no_seed(monkeypatch)
        _no_derived_warm(monkeypatch)
        release = threading.Event()
        monkeypatch.setattr(qs.FETCHER, "_request_price_batch",
                            self._blocking(release))
        stream = qs.QuoteStream(period_seconds=3600.0, round_deadline=0.05)
        stream.register_demand({"sh000300"}, set())
        try:
            assert stream.start() is True
            old_gen = stream._generation
            for _ in range(qs.PRICE_MAX_SUBMITTED + 2):
                stream._tick()
            assert old_gen.price_admission.in_use() == qs.PRICE_MAX_SUBMITTED
            stream.stop(timeout=3.0)
            # 关代会 `cancel_futures` 掉排队中的那些:取消也算「任务终结」,额度必须归还,
            # 只剩真正卡在上游的 running 那几个还占着(钉住「取消 → release」这条)。
            assert _wait_until(
                lambda: old_gen.price_admission.in_use() == qs.PRICE_WORKERS), \
                f"取消排队 future 后没有归还额度:{old_gen.price_admission.in_use()}"
            assert stream.start() is True
            new_gen = stream._generation
            assert new_gen.price_admission.in_use() == 0
        finally:
            release.set()
            stream.stop(timeout=3.0)


class TestColdStartFirstGridPoint:
    '☠ P1-4:`start()` 只起 scheduler,种子与本轮抓取在**同一个**网格点上被同时派发 ——。'

    PERIOD = 0.2

    def _capture_fetches(self, monkeypatch):
        seen = {"at": [], "qt": set()}
        lock = threading.Lock()

        def batch(codes, *, session=None, timeout=None):
            with lock:
                seen["at"].append(time.monotonic())
                seen["qt"].update(codes)
            return {c: {"price": 1.0} for c in codes}, True

        monkeypatch.setattr(qs.FETCHER, "_request_price_batch", batch)
        return seen

    # 种子读盘/等 `CACHE_LOCK` 的模拟延迟。它就是 review 复现里的那个「稍微挡一下」:
    # 只要种子还在与本轮抓取抢同一个网格点,这点延迟就足以让第一拍读到空计划。
    SEED_DELAY = 0.15

    def _owner_seed(self, monkeypatch, *, with_holdings):
        import core.user_store as us

        stores = []
        if with_holdings:
            store = us.UserStore("coldstart")
            store.ensure_dirs()
            store.funds_file.write_text(
                '{"funds": [{"code": "270042", "shares": "1", "cost": "1"}]}',
                encoding="utf-8")
            stores.append(store)
        monkeypatch.setattr(us, "iter_user_stores", lambda: stores)
        monkeypatch.setattr(
            qs, "load_cache_readonly",
            lambda: {"270042": {"strategy": {"algo_id": "FIT", "anchor": "usIXIC"}}})
        real_build = qs.QuoteStream._build_seed

        def slow_build():
            time.sleep(self.SEED_DELAY)
            return real_build()

        monkeypatch.setattr(qs.QuoteStream, "_build_seed", staticmethod(slow_build))

    def _run_one_period(self, stream, seen):
        """返回「服务进入 running」到「第一次真实抓取」的间隔。

        基准取 `start()` **返回之后** —— 启动阶段准备种子是一次性的本地读,
        要守的是「running 之后第一个固定网格点就真抓」。
        """
        assert stream.start() is True
        started = time.monotonic()
        # 计划必须在**进入 running 的那一刻**就已就绪,而不是靠第一拍上抢赢种子线程
        plan_qt, _plan_codes = stream._plan()
        assert set(MARKET_PROBES.values()) <= set(plan_qt), \
            f"running 之后计划仍不完整:{sorted(plan_qt)}"
        try:
            _wait_until(lambda: bool(seen["at"]), timeout=self.PERIOD * 1.5)
        finally:
            stream.stop(timeout=3.0)
        assert seen["at"], "第一个网格点一次行情抓取都没发起"
        return seen["at"][0] - started

    def test_first_real_fetch_lands_on_the_first_period_without_any_demand(self, monkeypatch):
        """没有任何 `register_demand`(冷启动、没人开页面)时也必须成立。"""
        _no_derived_warm(monkeypatch)
        self._owner_seed(monkeypatch, with_holdings=True)
        seen = self._capture_fetches(monkeypatch)
        stream = qs.QuoteStream(period_seconds=self.PERIOD, round_deadline=0.15)
        gap = self._run_one_period(stream, seen)
        assert gap < self.PERIOD * 1.5, \
            f"首次真实抓取落在 {gap:.3f}s(第 {round(gap / self.PERIOD, 1)} 拍),不是第一拍"
        assert stream.stats()["empty_plan"] == 0, \
            f"第一拍读到了空计划:{stream.stats()}"
        assert "usIXIC" in seen["qt"], "owner 持仓的锚没有进第一拍计划"
        assert set(MARKET_PROBES.values()) <= seen["qt"]

    def test_no_holdings_still_plans_at_least_the_market_probes(self, monkeypatch):
        _no_derived_warm(monkeypatch)
        self._owner_seed(monkeypatch, with_holdings=False)
        seen = self._capture_fetches(monkeypatch)
        stream = qs.QuoteStream(period_seconds=self.PERIOD, round_deadline=0.15)
        gap = self._run_one_period(stream, seen)
        assert gap < self.PERIOD * 1.5
        assert stream.stats()["empty_plan"] == 0
        assert set(MARKET_PROBES.values()) <= seen["qt"]

    def test_seed_failure_is_honest_and_recoverable(self, monkeypatch):
        """种子构建失败不得把 `dispatched` 当成「已抓」:退回大盘探针引导计划照常真抓,
        计一笔 `seed_failures`,并在下一拍立刻重试直到成功。"""
        _no_derived_warm(monkeypatch)
        calls = {"n": 0}
        recovered = frozenset(set(MARKET_PROBES.values()) | {"sh000905"})

        def flaky_seed():
            calls["n"] += 1
            time.sleep(self.SEED_DELAY)
            if calls["n"] == 1:
                raise RuntimeError("cache 读坏了")
            return recovered, frozenset(), False

        monkeypatch.setattr(qs.QuoteStream, "_build_seed", staticmethod(flaky_seed))
        seen = self._capture_fetches(monkeypatch)
        stream = qs.QuoteStream(period_seconds=self.PERIOD, round_deadline=0.15)
        assert stream.start() is True
        started = time.monotonic()
        try:
            assert _wait_until(lambda: bool(seen["at"]), timeout=self.PERIOD * 1.5), \
                "种子失败让第一拍空转了"
            gap = seen["at"][0] - started
            assert _wait_until(lambda: "sh000905" in stream._seed_qt, timeout=2.0), \
                "种子失败后没有重试 / 重试成功后计划没有恢复"
        finally:
            stream.stop(timeout=3.0)
        assert gap < self.PERIOD * 1.5, "种子失败也不该让第一拍空转"
        assert stream.stats()["empty_plan"] == 0
        assert stream.stats()["seed_failures"] == 1
        assert set(MARKET_PROBES.values()) <= seen["qt"], "失败时至少要有大盘探针计划"
        assert calls["n"] >= 2

    def test_start_prepares_the_seed_without_touching_the_quote_network(self, monkeypatch):
        """短生命周期(`with TestClient(app)`)进出仍不得触发任何行情网络。"""
        _no_derived_warm(monkeypatch)

        def forbidden(*_a, **_kw):
            raise AssertionError("start() 阶段不得发起任何行情 HTTP")

        monkeypatch.setattr(qs.QuoteStream, "_build_seed",
                            staticmethod(lambda: (frozenset({"sh000300"}), frozenset(), False)))
        monkeypatch.setattr(qs.FETCHER, "_request_price_batch", forbidden)
        stream = qs.QuoteStream(period_seconds=3600.0)
        assert stream.start() is True
        stream.stop(timeout=3.0)
        assert stream.stats()["attempts"] == 0
        assert stream._seed_qt == frozenset({"sh000300"})
