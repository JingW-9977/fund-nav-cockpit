"""v1.9.44 第一批服务端可观测性契约(web/observability.py + 中间件 + monitor 阶段)。

覆盖七组不变量:
1. request ID:自生成格式 + 入站白名单(CRLF / 超长 / 太短 / 非 ASCII 一律弃用改自生成);
2. Server-Timing:阶段名 + `total` 恒在最后,响应 JSON 结构不受影响;
   **只承载真实耗时** —— 缓存年龄这类非耗时数值不占 dur 槽;
3. 数值元数据:同名取 max、槽位有界、非法输入丢弃、只进结构化日志;
4. 上下文传播:**async 中间件 set 的 contextvar,sync route(线程池)里拿到同一个对象**,
   写进去的阶段中间件读得到 —— 这是整套设施成立的前提,必须端到端验;
5. 分位数:p50/p95/p99 取值、有界(样本窗口 + series 数量)、多线程并发写不炸,
   route / cache_state / route×cache_state 三维都落样本;
6. 摘要节流:节流窗口内不计算快照、并发到期只算一次只出一条、无样本不消耗窗口;
7. 脱敏:结构化日志与分位数 key 只出规范化 route,不带 query string / path 参数值 / 用户名。

不触网、不写真实 data/(monitor 引擎 patch 掉)。
"""
import json
import logging
import threading
import time
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from web import cache_state, observability as obs
from web.auth import current_user_store, verify_session
from web.main import app
from web.observability import (
    LatencyRegistry,
    RequestObservation,
    bind_observation,
    current_observation,
    finish_observation,
    maybe_log_latency_summary,
    new_request_id,
    normalize_route,
    record_metric,
    record_stage,
    reset_observability_state,
    sanitize_request_id,
    unbind_observation,
)
from web.services import monitor_service as ms
from tests.store_helpers import FakeStore

# ── v1.10.18 T57:业务链 store 必传。本模块用内存 FakeStore,每个测试刷新一份。
STORE = FakeStore()


@pytest.fixture(autouse=True)
def _fresh_store():
    global STORE
    STORE = FakeStore()


@pytest.fixture(autouse=True)
def _clean_observability_state():
    reset_observability_state()
    cache_state.MONITOR_RESULT_CACHE.clear()
    yield
    reset_observability_state()
    cache_state.MONITOR_RESULT_CACHE.clear()


def _server_timing_parts(header):
    """`a;dur=1.0, b;dur=2.0` → {"a": 1.0, "b": 2.0}(顺序另取 _server_timing_names)。"""
    out = {}
    for item in (header or "").split(","):
        item = item.strip()
        if not item:
            continue
        name, _, dur = item.partition(";dur=")
        out[name] = float(dur)
    return out


def _server_timing_names(header):
    return [item.strip().partition(";")[0] for item in (header or "").split(",") if item.strip()]


class TestRequestId:
    """入站 request ID 是**外部输入**:只走白名单,不合规就弃用自生成,绝不截断后沿用。"""

    def test_generated_id_shape(self):
        rid = new_request_id()
        assert len(rid) == 16
        assert all(c in "0123456789abcdef" for c in rid)
        assert new_request_id() != rid          # 每次不同(secrets)

    @pytest.mark.parametrize("value", [
        "abc123def456",
        "a" * 64,
        "req-2026.08.27:01",
    ])
    def test_accepts_whitelisted(self, value):
        assert sanitize_request_id(value) == value

    @pytest.mark.parametrize("value", [
        None,
        123,
        "",
        "short",                       # < 8
        "a" * 65,                      # > 64
        "abc12345\r\nX-Injected: 1",   # CRLF 头注入
        "abc12345\n",
        "abc123 45678",                # 空格
        "会话令牌abcd1234",             # 非 ASCII
        "abc12345<script>",
        b"\xff\xfe\xff\xfe\xff\xfe\xff\xfe",
    ])
    def test_rejects_unsafe(self, value):
        assert sanitize_request_id(value) is None

    def test_bytes_ascii_accepted(self):
        assert sanitize_request_id(b"abc123def456") == "abc123def456"


class TestObservationStages:
    def test_same_name_accumulates_with_count(self):
        o = RequestObservation("rid0123456789ab")
        o.add_stage("monitor_run", 10.0)
        o.add_stage("monitor_run", 5.0)
        assert o.stages_snapshot() == [("monitor_run", 15.0, 2)]

    @pytest.mark.parametrize("name", ["Bad-Name", "with space", "", None, "x" * 40, "1leading"])
    def test_rejects_invalid_stage_name(self, name):
        o = RequestObservation("rid0123456789ab")
        assert o.add_stage(name, 1.0) is False
        assert o.stages_snapshot() == []
        assert o.dropped == 1

    @pytest.mark.parametrize("value", [float("nan"), float("inf"), -1.0, "abc", None])
    def test_rejects_non_finite_duration(self, value):
        o = RequestObservation("rid0123456789ab")
        assert o.add_stage("monitor_run", value) is False
        assert o.stages_snapshot() == []

    def test_stage_count_is_bounded(self):
        o = RequestObservation("rid0123456789ab")
        for i in range(obs._MAX_STAGES + 8):
            o.add_stage(f"stage_{i}", 1.0)
        assert len(o.stages_snapshot()) == obs._MAX_STAGES
        assert o.dropped == 8
        # 日志保留完整阶段，响应头单独限制数量，total 仍在最后。
        assert len(_server_timing_names(o.server_timing(10))) == obs._MAX_SERVER_TIMING_STAGES + 1
        assert _server_timing_names(o.server_timing(10))[-1] == "total"

    def test_server_timing_puts_total_last(self):
        o = RequestObservation("rid0123456789ab")
        o.add_stage("monitor_run", 12.34)
        o.add_stage("daily_snapshot", 1.0)
        header = o.server_timing(30.0)
        assert _server_timing_names(header) == ["monitor_run", "daily_snapshot", "total"]
        assert _server_timing_parts(header) == {"monitor_run": 12.3, "daily_snapshot": 1.0, "total": 30.0}

    def test_server_timing_storage_details_do_not_evict_outer_stages(self):
        """细分先完成时，响应头仍保留晚到的外层诊断，日志顺序和内容不变。"""
        o = RequestObservation("rid0123456789ab")
        for i in range(72):
            o.add_stage(f"qcache_part_{i}", 1.0)
        o.add_stage("monitor_run", 12.0)
        o.add_stage("daily_snapshot", 1.0)
        o.add_stage("ledger_v3_load", 3.0)
        names = _server_timing_names(o.server_timing(30))
        assert names[:2] == ["monitor_run", "daily_snapshot"]
        assert names[2:-1] == [f"qcache_part_{i}" for i in range(70)]
        assert names[-1] == "total" and len(names) == 73
        stages = o.stages_snapshot()
        assert len(stages) == 75 and stages[0][0] == "qcache_part_0"
        assert stages[-1] == ("ledger_v3_load", 3.0, 1)
        assert o.dropped == 0

    def test_cache_state_is_terminal_outcome(self):
        """终局口径:跑过 run_monitor 才算 miss;等锁被别人刷好算 waited。"""
        o = RequestObservation("rid0123456789ab")
        assert o.cache_state() == "none"
        o.add_stage("monitor_cache_miss", 0.1)
        assert o.cache_state() == "miss"      # 兜底:未命中且没跑到 run_monitor
        o.add_stage("monitor_cache_hit", 0.1)
        assert o.cache_state() == "hit"
        o.add_stage("monitor_cache_waited", 0.1)
        assert o.cache_state() == "waited"    # 排过队 → 压过 hit / 兜底 miss
        o.add_stage("monitor_run", 0.1)
        assert o.cache_state() == "miss"      # 自己付了抓行情的钱 → 恒 miss

    def test_record_stage_without_request_is_noop(self):
        assert current_observation() is None
        assert record_stage("monitor_run", 1.0) is False   # cron / 脚本直调:静默 no-op


class TestObservationMetrics:
    """数值元数据通道:非耗时数值(缓存年龄)不占阶段槽、不进 Server-Timing、同名取 max。"""

    def test_same_name_takes_max_not_sum_or_latest(self):
        """口径:dashboard 一次请求两次读缓存,取 max = 本次响应依据数据的最大陈旧度。"""
        o = RequestObservation("rid0123456789ab")
        o.add_metric("monitor_cache_age_ms", 4200.0)
        o.add_metric("monitor_cache_age_ms", 900.0)     # 后写的更小 → 不能覆盖(不是 latest)
        assert o.metrics_snapshot() == [("monitor_cache_age_ms", 4200.0)]
        o.add_metric("monitor_cache_age_ms", 4800.0)
        assert o.metrics_snapshot() == [("monitor_cache_age_ms", 4800.0)]   # 也不是求和

    def test_metric_never_enters_server_timing(self):
        o = RequestObservation("rid0123456789ab")
        o.add_stage("monitor_cache_hit", 0.4)
        o.add_metric("monitor_cache_age_ms", 4200.0)
        header = o.server_timing(1.0)
        assert _server_timing_names(header) == ["monitor_cache_hit", "total"]
        assert "monitor_cache_age_ms" not in header
        assert "4200" not in header

    def test_metric_does_not_consume_stage_slots(self):
        o = RequestObservation("rid0123456789ab")
        for i in range(obs._MAX_METRICS):
            o.add_metric(f"metric_{i}", 1.0)
        assert o.add_stage("monitor_run", 1.0) is True
        assert len(o.stages_snapshot()) == 1
        assert len(o.metrics_snapshot()) == obs._MAX_METRICS

    def test_metric_count_is_bounded(self):
        o = RequestObservation("rid0123456789ab")
        for i in range(obs._MAX_METRICS + 5):
            o.add_metric(f"metric_{i}", 1.0)
        assert len(o.metrics_snapshot()) == obs._MAX_METRICS
        assert o.dropped == 5

    @pytest.mark.parametrize("name,value", [
        ("Bad-Name", 1.0), ("with space", 1.0), ("", 1.0), (None, 1.0), ("1leading", 1.0),
        ("cache_age", float("nan")), ("cache_age", float("inf")),
        ("cache_age", -1.0), ("cache_age", "abc"), ("cache_age", None),
    ])
    def test_rejects_invalid_metric(self, name, value):
        o = RequestObservation("rid0123456789ab")
        assert o.add_metric(name, value) is False
        assert o.metrics_snapshot() == []
        assert o.dropped == 1

    def test_record_metric_without_request_is_noop(self):
        assert current_observation() is None
        assert record_metric("monitor_cache_age_ms", 1.0) is False

    def test_metric_enters_structured_log(self, caplog):
        o = RequestObservation("rid0123456789ab", method="GET")
        o.add_stage("monitor_cache_hit", 0.4)
        o.add_metric("monitor_cache_age_ms", 4234.56)
        with caplog.at_level(logging.INFO, logger="fund_cockpit.obs"):
            finish_observation(o, "/api/dashboard", 200, 5.0)
        line = [r.getMessage() for r in caplog.records if r.getMessage().startswith("obs.request")][0]
        payload = json.loads(line.split(" ", 1)[1])
        assert payload["metrics"] == {"monitor_cache_age_ms": 4234.6}
        assert "monitor_cache_age_ms" not in payload["stages"]

    def test_log_omits_metrics_key_when_empty(self, caplog):
        o = RequestObservation("rid0123456789ab", method="GET")
        with caplog.at_level(logging.INFO, logger="fund_cockpit.obs"):
            finish_observation(o, "/login", 200, 5.0)
        line = [r.getMessage() for r in caplog.records if r.getMessage().startswith("obs.request")][0]
        assert "metrics" not in json.loads(line.split(" ", 1)[1])


class TestNormalizeRoute:
    def test_prefers_route_template(self):
        class _R:
            path = "/api/portfolio/history"
        assert normalize_route({"route": _R(), "path": "/api/portfolio/history"}) == "/api/portfolio/history"

    def test_static_mounts_collapse_by_prefix(self):
        assert normalize_route({"path": "/assets/index-abc123.js"}) == "/assets/*"
        assert normalize_route({"path": "/static/login.html"}) == "/static/*"

    def test_unmatched_never_echoes_path(self):
        assert normalize_route({"path": "/whatever/../%00"}) == "unmatched"
        assert normalize_route(None) == "unmatched"

    def test_rejects_route_object_with_hostile_path(self):
        class _R:
            path = "/api/x\r\nX-Injected: 1"
        assert normalize_route({"route": _R(), "path": "/api/x"}) == "unmatched"


class TestStaticRouteLabelSurvivesFinish:
    """★ 第三批 review P2:`normalize_route` 折叠出的静态标签必须能过消费侧校验。

    生产侧折叠成 `/assets/*` / `/static/*`,消费侧(`finish_observation`)却拿
    `_ROUTE_RE` 复校 —— 而 `*` 不在那张字符集里,于是静态请求被**二次降级**成
    `unmatched`,连带日志级别从 DEBUG 变回 INFO。两侧现在共用 `is_safe_route`。
    """

    @staticmethod
    def _obs_lines(caplog):
        return [r for r in caplog.records if r.getMessage().startswith("obs.request")]

    @pytest.mark.parametrize("label", ["/assets/*", "/static/*"])
    def test_static_label_kept_and_logged_at_debug(self, caplog, label):
        o = RequestObservation("rid0123456789ab", method="GET")
        with caplog.at_level(logging.DEBUG, logger="fund_cockpit.obs"):
            finish_observation(o, label, 200, 5.0)
        record = self._obs_lines(caplog)[0]
        payload = json.loads(record.getMessage().split(" ", 1)[1])
        assert payload["route"] == label          # 没被降成 unmatched
        assert record.levelno == logging.DEBUG    # 静态请求不占 INFO
        assert f"route:{label}" in obs.latency_registry.snapshot()

    def test_only_the_two_literal_labels_are_whitelisted(self, caplog):
        """`*` 只对那两个闭集标签放行,不是「带星号就放行」。"""
        assert obs.is_safe_route("/assets/*") is True
        assert obs.is_safe_route("/static/*") is True
        for hostile in ("/assets/*/../secret", "/api/funds/*?token=SECRET", "*", None, b"/static/*"):
            assert obs.is_safe_route(hostile) is False
        o = RequestObservation("rid0123456789ab", method="GET")
        with caplog.at_level(logging.DEBUG, logger="fund_cockpit.obs"):
            finish_observation(o, "/api/funds/*?token=SECRET", 200, 5.0)
        record = self._obs_lines(caplog)[0]
        payload = json.loads(record.getMessage().split(" ", 1)[1])
        assert payload["route"] == "unmatched"
        assert "SECRET" not in record.getMessage()
        assert record.levelno == logging.INFO      # 非静态标签仍是业务级别

    def test_real_static_request_logs_folded_label_without_filename(self, caplog):
        """真实 TestClient 打静态挂载:落地日志 route = `/static/*`、级别 DEBUG、不带文件名。"""
        with caplog.at_level(logging.DEBUG, logger="fund_cockpit.obs"):
            with TestClient(app) as client:
                resp = client.get("/static/login.html")
        assert resp.status_code == 200
        lines = self._obs_lines(caplog)
        assert lines, "静态请求没有落结构化日志"
        record = lines[-1]
        payload = json.loads(record.getMessage().split(" ", 1)[1])
        assert payload["route"] == "/static/*"
        assert record.levelno == logging.DEBUG
        assert "login.html" not in record.getMessage()   # 文件名不进日志


class TestLatencyRegistry:
    def test_percentiles_nearest_rank(self):
        reg = LatencyRegistry()
        for i in range(1, 101):
            reg.observe("route:/api/dashboard", float(i))
        stats = reg.percentiles("route:/api/dashboard")
        assert stats == {"n": 100, "p50": 50.0, "p95": 95.0, "p99": 99.0}

    def test_single_sample(self):
        reg = LatencyRegistry()
        reg.observe("route:/x", 7.0)
        assert reg.percentiles("route:/x") == {"n": 1, "p50": 7.0, "p95": 7.0, "p99": 7.0}

    def test_unknown_key_returns_none(self):
        assert LatencyRegistry().percentiles("route:/nope") is None

    def test_sample_window_is_bounded_and_keeps_recent(self):
        reg = LatencyRegistry(window=4)
        for i in range(1, 11):
            reg.observe("route:/x", float(i))
        stats = reg.percentiles("route:/x")
        assert stats["n"] == 4
        assert stats["p50"] == 8.0 and stats["p99"] == 10.0     # 只剩最近 4 条 7/8/9/10

    def test_series_count_is_bounded(self):
        reg = LatencyRegistry(max_series=8)
        for i in range(50):
            reg.observe(f"route:/r{i}", 1.0)
        assert len(reg.snapshot()) == 8
        assert reg.dropped_series == 42

    def test_rejects_bad_input(self):
        reg = LatencyRegistry()
        assert reg.observe("", 1.0) is False
        assert reg.observe(None, 1.0) is False
        assert reg.observe("k", float("nan")) is False
        assert reg.observe("k", -1.0) is False
        assert reg.snapshot() == {}

    def test_concurrent_observe_is_thread_safe(self):
        reg = LatencyRegistry(window=512)
        threads = [threading.Thread(target=lambda: [reg.observe("route:/x", 1.0) for _ in range(200)])
                   for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        stats = reg.percentiles("route:/x")
        assert stats["n"] == 512            # 8*200=1600 条写入,窗口封顶 512,无异常无丢锁
        assert stats["p50"] == 1.0


class TestThrottledSummary:
    def test_no_samples_does_not_consume_window(self, monkeypatch):
        monkeypatch.setattr(obs, "_SUMMARY_INTERVAL_S", 0.0)
        assert maybe_log_latency_summary() is False

    def test_emits_then_throttles_until_interval(self, monkeypatch, caplog):
        obs.latency_registry.observe("route:/api/dashboard", 12.0)
        monkeypatch.setattr(obs, "_SUMMARY_INTERVAL_S", 0.0)
        with caplog.at_level(logging.INFO, logger="fund_cockpit.obs"):
            assert maybe_log_latency_summary() is True
            monkeypatch.setattr(obs, "_SUMMARY_INTERVAL_S", 600.0)
            assert maybe_log_latency_summary() is False        # 节流窗口内不再输出
            # 时间推进到窗口之外(用注入的 now,不 sleep)
            assert maybe_log_latency_summary(now=time.monotonic() + 601) is True
        emitted = [r for r in caplog.records if r.getMessage().startswith("obs.latency")]
        assert len(emitted) == 2
        payload = json.loads(emitted[0].getMessage().split(" ", 1)[1])
        assert payload["series"]["route:/api/dashboard"]["n"] == 1

    def test_throttled_window_never_computes_snapshot(self, monkeypatch):
        """★ codex round-1 P2:节流窗口内**一次 snapshot 都不算**。

        `snapshot()` 要给每条 series 的整窗排序,而本函数挂在每个请求的收尾路径上。
        老实现「先 snapshot 再判节流」把这份排序开销加在了每个请求头上(实测填满
        32×512 样本后 1000 次节流调用约 351ms)。这里直接数 `snapshot` 被调用几次。
        """
        obs.latency_registry.observe("route:/api/dashboard", 12.0)
        calls = {"n": 0}
        real_snapshot = obs.latency_registry.snapshot

        def counting_snapshot():
            calls["n"] += 1
            return real_snapshot()

        monkeypatch.setattr(obs.latency_registry, "snapshot", counting_snapshot)
        monkeypatch.setattr(obs, "_SUMMARY_INTERVAL_S", 0.0)
        assert maybe_log_latency_summary() is True         # 第一次到期:算一次
        assert calls["n"] == 1
        monkeypatch.setattr(obs, "_SUMMARY_INTERVAL_S", 600.0)
        for _ in range(200):
            assert maybe_log_latency_summary() is False    # 节流窗口内
        assert calls["n"] == 1, "节流窗口内不应再调用 snapshot"

    def test_concurrent_expiry_computes_and_emits_once(self, monkeypatch, caplog):
        """并发到期:只有一个调用算快照 / 出日志,其余落回节流分支。"""
        obs.latency_registry.observe("route:/api/dashboard", 12.0)
        calls = {"n": 0}
        real_snapshot = obs.latency_registry.snapshot
        lock = threading.Lock()

        def slow_snapshot():
            with lock:
                calls["n"] += 1
            time.sleep(0.02)          # 放大窗口,让其它线程真的并发撞进来
            return real_snapshot()

        monkeypatch.setattr(obs.latency_registry, "snapshot", slow_snapshot)
        monkeypatch.setattr(obs, "_SUMMARY_INTERVAL_S", 600.0)
        stamp = time.monotonic() + 601        # 所有线程用同一个「已到期」时刻
        barrier = threading.Barrier(8)
        results = []

        def worker():
            barrier.wait()
            results.append(maybe_log_latency_summary(now=stamp))

        with caplog.at_level(logging.INFO, logger="fund_cockpit.obs"):
            threads = [threading.Thread(target=worker) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        assert sum(1 for r in results if r) == 1, f"应只有一个调用输出:{results}"
        assert calls["n"] == 1, "并发到期不应重复计算快照"
        emitted = [r for r in caplog.records if r.getMessage().startswith("obs.latency")]
        assert len(emitted) == 1

    def test_empty_snapshot_returns_the_window(self, monkeypatch):
        """抢到窗口但没样本 → 归还水位,下一次仍能输出(旧语义保留)。"""
        monkeypatch.setattr(obs, "_SUMMARY_INTERVAL_S", 600.0)
        stamp = time.monotonic() + 601
        assert maybe_log_latency_summary(now=stamp) is False     # 无样本,不消耗窗口
        obs.latency_registry.observe("route:/api/dashboard", 12.0)
        assert maybe_log_latency_summary(now=stamp) is True      # 同一时刻仍可输出


class TestFinishObservation:
    def test_records_all_three_dimensions(self):
        o = RequestObservation("rid0123456789ab", method="GET")
        o.add_stage("monitor_cache_miss", 1.0)
        assert finish_observation(o, "/api/dashboard", 200, 42.0) == "miss"
        snap = obs.latency_registry.snapshot()
        assert snap["route:/api/dashboard"]["p50"] == 42.0
        assert snap["cache_state:miss"]["p50"] == 42.0
        assert snap["route_cache:/api/dashboard|miss"]["p50"] == 42.0

    def test_joint_series_separates_cache_states_per_route(self):
        """★ codex round-1 P2:route 与 cache_state 分开汇总看不出 dashboard 在各态的 p95。"""
        def _finish(route, stage_name, ms):
            o = RequestObservation("rid0123456789ab", method="GET")
            o.add_stage(stage_name, 0.1)
            finish_observation(o, route, 200, ms)

        for ms_val in (10.0, 12.0, 14.0):
            _finish("/api/dashboard", "monitor_cache_hit", ms_val)
        for ms_val in (900.0, 1100.0):
            _finish("/api/dashboard", "monitor_run", ms_val)          # miss
        _finish("/api/valuation", "monitor_cache_hit", 5.0)
        snap = obs.latency_registry.snapshot()
        # 分维:dashboard 的 hit / miss 各自可读,不再被对方摊平
        assert snap["route_cache:/api/dashboard|hit"] == {"n": 3, "p50": 12.0, "p95": 14.0, "p99": 14.0}
        assert snap["route_cache:/api/dashboard|miss"]["n"] == 2
        assert snap["route_cache:/api/dashboard|miss"]["p95"] == 1100.0
        # 另一路由的 hit 不混进来(旧的 cache_state:hit 会把两者合并)
        assert snap["route_cache:/api/valuation|hit"]["n"] == 1
        assert snap["cache_state:hit"]["n"] == 4
        assert snap["route:/api/dashboard"]["n"] == 5

    def test_joint_series_key_carries_no_path_params(self):
        """联合 key 只含**路由模板**:敌意 route 先被清成 unmatched,再拼 cache_state。"""
        o = RequestObservation("rid0123456789ab", method="GET")
        o.add_stage("monitor_cache_hit", 0.1)
        finish_observation(o, "/api/funds/017730/history?token=SECRET", 200, 3.0)
        snap = obs.latency_registry.snapshot()
        assert "route_cache:unmatched|hit" in snap
        assert not [k for k in snap if "017730" in k or "SECRET" in k]

    def test_no_monitor_touch_skips_cache_state_series(self):
        o = RequestObservation("rid0123456789ab", method="GET")
        finish_observation(o, "/login", 200, 3.0)
        snap = obs.latency_registry.snapshot()
        assert "route:/login" in snap
        assert not [k for k in snap if k.startswith("cache_state:")]
        assert not [k for k in snap if k.startswith("route_cache:")]

    def test_series_cap_fits_three_dimensions_and_stays_a_hard_cap(self):
        """加了联合维之后 `_MAX_SERIES` 仍够用、且仍是硬顶(不是被抬成无界)。"""
        from web.main import app as _app
        # route 维标签数 = 应用路由模板数 + `/assets/*` + `/static/*` + `unmatched`
        route_labels = len({getattr(r, "path", "") for r in _app.routes}) + 3
        # 现实上界:碰 monitor 的读端点保守按 20 条算,联合维 ≤ 3 × 20
        realistic = route_labels + 3 + 3 * 20
        assert obs._MAX_SERIES >= realistic, f"上限 {obs._MAX_SERIES} 小于现实需要 {realistic}"
        # 仍是硬顶:超出即整条丢弃并计数
        reg = LatencyRegistry(max_series=obs._MAX_SERIES)
        for i in range(obs._MAX_SERIES + 7):
            reg.observe(f"route:/r{i}", 1.0)
        assert len(reg.snapshot()) == obs._MAX_SERIES
        assert reg.dropped_series == 7

    def test_dropped_key_counts_both_channels_and_is_named_generically(self, caplog):
        """丢弃计数横跨 stage + metric 两条通道,日志键名不能只提 stage。"""
        o = RequestObservation("rid0123456789ab", method="GET")
        assert o.add_stage("Bad-Stage", 1.0) is False       # 阶段侧丢 1
        assert o.add_metric("Bad-Metric", 1.0) is False     # 元数据侧丢 1
        assert o.dropped == 2
        with caplog.at_level(logging.INFO, logger="fund_cockpit.obs"):
            finish_observation(o, "/api/dashboard", 200, 5.0)
        line = [r.getMessage() for r in caplog.records if r.getMessage().startswith("obs.request")][0]
        payload = json.loads(line.split(" ", 1)[1])
        assert payload["dropped_observations"] == 2
        assert "dropped_stages" not in payload              # 旧的错误语义名不得残留

    def test_dropped_key_absent_when_nothing_dropped(self, caplog):
        o = RequestObservation("rid0123456789ab", method="GET")
        o.add_stage("monitor_cache_hit", 0.4)
        with caplog.at_level(logging.INFO, logger="fund_cockpit.obs"):
            finish_observation(o, "/api/dashboard", 200, 5.0)
        line = [r.getMessage() for r in caplog.records if r.getMessage().startswith("obs.request")][0]
        assert "dropped_observations" not in json.loads(line.split(" ", 1)[1])

    def test_hostile_route_and_status_are_sanitized(self, caplog):
        o = RequestObservation("rid0123456789ab", method="GET")
        with caplog.at_level(logging.INFO, logger="fund_cockpit.obs"):
            finish_observation(o, "/api/x\r\nX-Injected: 1", "not-a-status", 5.0)
        line = [r.getMessage() for r in caplog.records if r.getMessage().startswith("obs.request")][0]
        payload = json.loads(line.split(" ", 1)[1])
        assert payload["route"] == "unmatched"
        assert payload["status"] == 0
        assert "X-Injected" not in line


class TestContextPropagation:
    """★ async 中间件 → sync route(线程池)的 contextvar 传播 —— 整套设施的地基。

    FastAPI 的 `def`(非 async)路由在 anyio 工作线程里跑;anyio 用 `copy_context()`
    拷贝上下文,拿到的是**同一个** observation 实例(拷引用),所以线程里 `record_stage`
    的写入对中间件可见。反向不成立(线程里 set contextvar 不回传),故状态一律挂对象上。
    """

    @staticmethod
    def _app():
        from web.main import RequestObservabilityMiddleware
        sub = FastAPI()
        seen = {}

        @sub.get("/sync-stage")
        def _sync():                        # noqa: ANN202 — 测试用局部路由
            seen["thread"] = threading.current_thread().name
            seen["obs"] = current_observation()
            record_stage("sync_stage", 5.0)
            return {"ok": True}

        @sub.get("/async-stage")
        async def _async():                 # noqa: ANN202
            seen["obs"] = current_observation()
            record_stage("async_stage", 7.0)
            return {"ok": True}

        sub.add_middleware(RequestObservabilityMiddleware)
        return sub, seen

    def test_sync_route_shares_middleware_observation(self):
        sub, seen = self._app()
        with TestClient(sub) as client:
            r = client.get("/sync-stage")
        assert r.status_code == 200
        # sync route 确实跑在工作线程(不是事件循环线程)——否则这条传播根本没被验到
        assert seen["thread"] != threading.main_thread().name
        assert seen["obs"] is not None
        assert seen["obs"].request_id == r.headers["X-Request-ID"]
        # 线程里写的阶段出现在中间件生成的响应头里 = 同一个对象
        assert _server_timing_parts(r.headers["Server-Timing"])["sync_stage"] == 5.0

    def test_async_route_shares_middleware_observation(self):
        sub, seen = self._app()
        with TestClient(sub) as client:
            r = client.get("/async-stage")
        assert seen["obs"].request_id == r.headers["X-Request-ID"]
        assert _server_timing_parts(r.headers["Server-Timing"])["async_stage"] == 7.0

    def test_context_is_cleared_between_requests(self):
        sub, _seen = self._app()
        with TestClient(sub) as client:
            first = client.get("/sync-stage").headers["X-Request-ID"]
            second = client.get("/sync-stage").headers["X-Request-ID"]
        assert first != second
        assert current_observation() is None


class TestMonitorStages:
    """monitor 三态缓存 + refresh_lock_wait / monitor_run / daily_snapshot / positions_build。"""

    @staticmethod
    def _patch_engine(monkeypatch, counters, delay=0.0):
        def fake_run(fund_list, store=None):
            counters["run"] += 1
            if delay:
                time.sleep(delay)
            return [], {}, [], {}

        monkeypatch.setattr(ms.monitor_engine, "run_monitor", fake_run)
        monkeypatch.setattr(ms, "record_daily_snapshot",
                            lambda d, store=None: counters.__setitem__("snap", counters["snap"] + 1))
        monkeypatch.setattr(STORE, "load_funds",
                            lambda: [{"code": "X", "shares": Decimal("100"), "cost": Decimal("1")}])

    def test_miss_then_hit_stage_names(self, monkeypatch):
        self._patch_engine(monkeypatch, {"run": 0, "snap": 0})
        first = RequestObservation("rid0123456789ab")
        token = bind_observation(first)
        try:
            ms.get_monitor_result(store=STORE)
        finally:
            unbind_observation(token)
        names = [n for n, _v, _c in first.stages_snapshot()]
        # 同名阶段累加不占新槽:快速路径 + 锁内 double-check 两次未命中记成一条 count=2。
        # v1.9.44 第二批:funds.json 读 + 净化提成 funds_view_load,排在最前
        # (get_monitor_result 的第一件事就是它)。
        assert names == ["funds_view_load", "monitor_cache_miss", "refresh_lock_wait",
                         "monitor_run", "daily_snapshot"]
        assert dict((n, c) for n, _v, c in first.stages_snapshot())["monitor_cache_miss"] == 2
        assert first.cache_state() == "miss"

        second = RequestObservation("rid0123456789cd")
        token = bind_observation(second)
        try:
            ms.get_monitor_result(store=STORE)
        finally:
            unbind_observation(token)
        names = [n for n, _v, _c in second.stages_snapshot()]
        # 缓存年龄不是耗时,不占阶段槽(codex round-1 P2)——只剩真实耗时阶段。
        # 命中路径同样要先读 funds 才能算 cache key,所以 funds_view_load 照样在最前。
        assert names == ["funds_view_load", "monitor_cache_hit"]
        assert second.cache_state() == "hit"
        assert [n for n, _v in second.metrics_snapshot()] == ["monitor_cache_age_ms"]

    def test_waited_state_when_blocked_on_refresh_lock(self, monkeypatch):
        """第二个并发请求自己没抓行情,是等锁期间被前一位刷好的 → waited(不是 hit / miss)。"""
        counters = {"run": 0, "snap": 0}
        self._patch_engine(monkeypatch, counters, delay=0.25)
        results = {}

        def worker(key):
            o = RequestObservation(f"rid{key}0123456789")
            token = bind_observation(o)          # 新线程 context 是空的,必须显式绑
            try:
                ms.get_monitor_result(store=STORE)
            finally:
                unbind_observation(token)
            results[key] = o

        t1 = threading.Thread(target=worker, args=("aa",))
        t2 = threading.Thread(target=worker, args=("bb",))
        t1.start()
        time.sleep(0.05)          # 确保 t2 落在 t1 的 run_monitor 窗口内
        t2.start()
        t1.join()
        t2.join()
        assert counters["run"] == 1                       # single-flight 只抓一次
        states = sorted(o.cache_state() for o in results.values())
        assert states == ["miss", "waited"]
        waiter = [o for o in results.values() if o.cache_state() == "waited"][0]
        stage_names = [n for n, _v, _c in waiter.stages_snapshot()]
        assert "refresh_lock_wait" in stage_names
        wait_ms = dict((n, v) for n, v, _c in waiter.stages_snapshot())["refresh_lock_wait"]
        assert wait_ms > 50      # 真的在锁上等过(run_monitor 睡了 250ms)

    def test_positions_build_stage(self, monkeypatch):
        self._patch_engine(monkeypatch, {"run": 0, "snap": 0})
        monkeypatch.setattr(ms, "build_positions_payload", lambda data, store=None: {"positions": []})
        o = RequestObservation("rid0123456789ab")
        token = bind_observation(o)
        try:
            ms.get_positions_result(store=STORE)          # 冷:走 get_monitor_result
            ms.get_positions_result(store=STORE)          # 热:直接读槽
        finally:
            unbind_observation(token)
        names = [n for n, _v, _c in o.stages_snapshot()]
        assert "positions_build" in names
        assert dict((n, c) for n, _v, c in o.stages_snapshot())["positions_build"] == 2
        assert "monitor_cache_hit" in names


class TestApiObservabilityHeaders:
    """真 HTTP 路由级:X-Request-ID / Server-Timing / dashboard 四段阶段 / 日志脱敏。"""

    @classmethod
    def setup_class(cls):
        app.dependency_overrides[verify_session] = lambda: "test-user"
        app.dependency_overrides[current_user_store] = lambda: STORE
        cls.client = TestClient(app)

    @classmethod
    def teardown_class(cls):
        app.dependency_overrides.pop(verify_session, None)
        app.dependency_overrides.pop(current_user_store, None)

    @pytest.fixture(autouse=True)
    def _stub_monitor(self, monkeypatch):
        monkeypatch.setattr(ms.monitor_engine, "run_monitor",
                            lambda fund_list, store=None: ([], {}, [], {}))
        monkeypatch.setattr(ms, "record_daily_snapshot", lambda d, store=None: None)
        monkeypatch.setattr(STORE, "load_funds", lambda: [])

    def test_generates_request_id_when_absent(self):
        r = self.client.get("/api/dashboard")
        assert r.status_code == 200
        rid = r.headers["X-Request-ID"]
        assert len(rid) == 16 and all(c in "0123456789abcdef" for c in rid)

    def test_echoes_valid_inbound_request_id(self):
        r = self.client.get("/api/dashboard", headers={"X-Request-ID": "trace-abc-123"})
        assert r.headers["X-Request-ID"] == "trace-abc-123"

    @pytest.mark.parametrize("bad", ["short", "x" * 200, "trace abc 123"])
    def test_replaces_unsafe_inbound_request_id(self, bad):
        r = self.client.get("/api/dashboard", headers={"X-Request-ID": bad})
        assert r.headers["X-Request-ID"] != bad
        assert len(r.headers["X-Request-ID"]) == 16

    def test_dashboard_server_timing_stages(self):
        r = self.client.get("/api/dashboard")
        parts = _server_timing_parts(r.headers["Server-Timing"])
        for name in ("dashboard_valuation", "dashboard_portfolio", "dashboard_watchlist",
                     "dashboard_aggregate", "monitor_run", "positions_build", "total"):
            assert name in parts, f"缺阶段 {name}: {r.headers['Server-Timing']}"
        assert _server_timing_names(r.headers["Server-Timing"])[-1] == "total"
        assert parts["total"] >= parts["dashboard_valuation"]
        # Server-Timing 只承载真实耗时:缓存年龄不得以任何名字占 dur 槽
        assert not [n for n in parts if "cache_age" in n]

    def test_cache_age_is_logged_as_metric_not_timing_stage(self, caplog):
        """命中缓存的请求:年龄进日志 metrics,不进 Server-Timing;且不虚增 total。"""
        self.client.get("/api/dashboard")                 # 第一次冷跑,把槽填上
        with caplog.at_level(logging.INFO, logger="fund_cockpit.obs"):
            r = self.client.get("/api/dashboard")         # 第二次命中 5s TTL
        parts = _server_timing_parts(r.headers["Server-Timing"])
        assert "monitor_cache_hit" in parts
        assert not [n for n in parts if "cache_age" in n]
        line = [rec.getMessage() for rec in caplog.records
                if rec.getMessage().startswith("obs.request")][-1]
        payload = json.loads(line.split(" ", 1)[1])
        assert "monitor_cache_age_ms" in payload["metrics"]
        assert payload["cache_state"] == "hit"
        assert "monitor_cache_age_ms" not in payload["stages"]

    def test_joint_route_cache_series_from_real_requests(self):
        for _ in range(2):
            self.client.get("/api/valuation")
        snap = obs.latency_registry.snapshot()
        joint = [k for k in snap if k.startswith("route_cache:/api/valuation|")]
        assert joint, f"缺 route×cache_state 联合序列:{sorted(snap)}"
        assert sum(snap[k]["n"] for k in joint) == 2

    def test_response_json_structure_is_the_documented_closed_set(self):
        """v1.9.44 后精确追加 `snapshot` 与 `display_evidence_status`:
        前者是原始行情身份，后者是展示证据 best-effort 持久化结果（docs/API.md §4.5.1）。
        除此之外仍是闭集 —— 多出任何别的键都要在这里被拦下。"""
        r = self.client.get("/api/valuation")
        body = r.json()
        assert set(body) == {
            "funds", "market_times", "cached", "server_elapsed_ms", "snapshot",
            "display_evidence_status",
        }
        assert isinstance(body["server_elapsed_ms"], (int, float))
        assert body["snapshot"] is None or set(body["snapshot"]) == {
            "as_of", "age_ms", "seq", "source", "stale", "degraded"}
        assert set(body["display_evidence_status"]) == {"persisted", "reason"}
        assert isinstance(body["display_evidence_status"]["persisted"], bool)
        assert body["display_evidence_status"]["reason"] in {None, "evidence_write_failed"}

    def test_log_line_has_route_not_query_or_params(self, caplog):
        with caplog.at_level(logging.INFO, logger="fund_cockpit.obs"):
            self.client.get("/api/portfolio/history?days=365&earnings=1&token=SECRET-VALUE")
        lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("obs.request")]
        assert lines, "没有产出请求日志"
        line = lines[-1]
        payload = json.loads(line.split(" ", 1)[1])
        assert payload["route"] == "/api/portfolio/history"
        assert payload["status"] == 200
        assert payload["method"] == "GET"
        assert isinstance(payload["duration_ms"], float)
        # 脱敏:query string / 敏感值 / 用户名一律不进日志
        assert "SECRET-VALUE" not in line
        assert "days=365" not in line
        assert "test-user" not in line

    def test_percentiles_accumulate_per_route(self):
        for _ in range(3):
            self.client.get("/api/valuation")
        snap = obs.latency_registry.snapshot()
        assert snap["route:/api/valuation"]["n"] == 3
        assert set(snap["route:/api/valuation"]) == {"n", "p50", "p95", "p99"}
        assert any(k.startswith("cache_state:") for k in snap)
