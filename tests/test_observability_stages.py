"""v1.9.44 第二批:core 阶段 sink / 阶段名有界性 / dashboard 已坐实去重。

三组不变量:
1. **阶段名静态有界** —— 全库 `stage(...)` / `record_stage(...)` 的第一个实参必须是字面量
   字符串、符合 `_STAGE_NAME_RE`、清单总数不超过 `_MAX_STAGES`;`Server-Timing` 头即便被
   撑满也有硬界。顺带守 `web → core` 单向依赖。
2. **core 侧计时 sink** —— 无 sink 零影响、sink 抛异常被吞、作用域退出即解绑,
   且 `monitor_service` 确实在 `run_monitor` 调用范围把它接到了请求观测上。
3. **dashboard 去重** —— 一次首屏只取一次 monitor / 一次 funds 视图 / 一次 cache 快照,
   而 valuation / portfolio / watchlist 三个独立端点的默认行为与 JSON shape 一字不变
   (尤其 pending 金额与 summary)。

不触网、不写真实 data/(monitor 引擎与三处取数全部 patch 掉)。
"""
import ast
import inspect
import pathlib
import time
from decimal import Decimal

import pytest

from core import stage_timing
from web import cache_state, observability as obs
from web.observability import (
    RequestObservation,
    bind_observation,
    reset_observability_state,
    unbind_observation,
)
from web.services import api_service as api_svc
from web.services import monitor_service as ms
from tests.store_helpers import FakeStore

# ── v1.10.18 T57:业务链 store 必传。本模块用内存 FakeStore,每个测试刷新一份。
STORE = FakeStore()


@pytest.fixture(autouse=True)
def _fresh_store():
    global STORE
    STORE = FakeStore()


_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_STAGE_CALLERS = {"stage", "record_stage"}


@pytest.fixture(autouse=True)
def _clean_state():
    reset_observability_state()
    cache_state.MONITOR_RESULT_CACHE.clear()
    cache_state.READ_CACHE.clear()
    yield
    reset_observability_state()
    cache_state.MONITOR_RESULT_CACHE.clear()
    cache_state.READ_CACHE.clear()


# 观测设施**自身**的转发点:`stage()` 内部 `record_stage(name, ...)` 的 `name` 是形参,
# 不是阶段名字面量。只豁免这两个定义文件,业务侧一律必须写死。
_SINK_DEFINITION_FILES = {"core/stage_timing.py", "web/observability.py"}


def _iter_stage_call_args():
    """扫 core/ 与 web/ 里所有 `stage(...)` / `record_stage(...)` 的第一个实参。

    产出 (相对路径, 行号, ast 节点)。这是「阶段名必须静态」的**唯一判据来源** ——
    只要有人写成 f-string 或变量,下面的测试立刻红,不用等 prod 把有界槽位吃光才发现。
    """
    for pkg in ("core", "web"):
        for path in sorted((_REPO_ROOT / pkg).rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call) or not node.args:
                    continue
                func = node.func
                name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
                if name not in _STAGE_CALLERS:
                    continue
                rel = path.relative_to(_REPO_ROOT).as_posix()
                for keyword in node.keywords:
                    if keyword.arg == "cpu_name":
                        yield rel, node.lineno, keyword.value
                arg = node.args[0]
                if rel in _SINK_DEFINITION_FILES and isinstance(arg, ast.Name):
                    continue          # 设施内部转发形参,不是阶段名
                # `record_stage(A if cond else B, ...)`:两支都是字面量时按两个阶段名收。
                if isinstance(arg, ast.IfExp):
                    yield rel, node.lineno, arg.body
                    yield rel, node.lineno, arg.orelse
                    continue
                yield rel, node.lineno, arg


class TestStageNameInventory:
    """阶段名必须静态、有界、符合白名单，并受 4KB 响应头上限约束。"""

    def test_all_stage_names_are_string_literals(self):
        dynamic = [
            f"{rel}:{lineno}"
            for rel, lineno, arg in _iter_stage_call_args()
            if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str))
        ]
        assert not dynamic, f"阶段名必须是字面量常量(禁 f-string / 变量 / 拼接):{dynamic}"

    def test_inventory_matches_whitelist_and_fits_max_stages(self):
        names = {arg.value for _rel, _ln, arg in _iter_stage_call_args()
                 if isinstance(arg, ast.Constant) and isinstance(arg.value, str)}
        bad = sorted(n for n in names if not obs._STAGE_NAME_RE.fullmatch(n))
        assert not bad, f"阶段名不符合 _STAGE_NAME_RE:{bad}"
        # 单请求能记到的阶段数上界 = 全库静态清单大小:同名累加不占新槽,全基金估值
        # 循环用同名 `monitor_estimate`,持仓再多也只占 1 个槽 —— 所以这条断言等价于
        # 「任何请求都不会因槽位不足丢阶段」。
        assert len(names) <= obs._MAX_STAGES, (
            f"静态阶段清单 {len(names)} 个,超过 _MAX_STAGES={obs._MAX_STAGES}:{sorted(names)}")
        # 非存储阶段优先进入响应头，静态数量也要单独受头部容量约束。
        primary = {name for name in names if not name.startswith(("qcache_", "ledger_v3_"))}
        assert len(primary) <= obs._MAX_SERVER_TIMING_STAGES, (
            f"非存储阶段 {len(primary)} 个,超过响应头容量 "
            f"{obs._MAX_SERVER_TIMING_STAGES}:{sorted(primary)}")

    def test_metric_names_are_static_and_fit_max_metrics(self):
        """v1.12.53:数值元数据同样只许字面量；静态清单不超过单请求槽位 `_MAX_METRICS`(超出会被静默丢弃)。"""
        names, dynamic = set(), []
        for pkg in ("core", "web"):
            for path in sorted((_REPO_ROOT / pkg).rglob("*.py")):
                if "__pycache__" in path.parts:
                    continue
                rel = path.relative_to(_REPO_ROOT).as_posix()
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                for node in ast.walk(tree):
                    if not isinstance(node, ast.Call) or not node.args:
                        continue
                    func = node.func
                    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
                    if name not in {"record_metric", "add_metric"}:
                        continue
                    arg = node.args[0]
                    if rel in _SINK_DEFINITION_FILES and isinstance(arg, ast.Name):
                        continue          # 设施内部转发形参
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        names.add(arg.value)
                    else:
                        dynamic.append(f"{rel}:{node.lineno}")
        assert not dynamic, f"数值元数据名必须是字面量常量:{dynamic}"
        bad = sorted(n for n in names if not obs._STAGE_NAME_RE.fullmatch(n))
        assert not bad, f"数值元数据名不符合 _STAGE_NAME_RE:{bad}"
        assert len(names) <= obs._MAX_METRICS, (
            f"静态数值元数据 {len(names)} 个,超过 _MAX_METRICS={obs._MAX_METRICS}:{sorted(names)}")

    def test_core_monitor_main_chain_stages_present(self):
        """monitor 主链每一段都要有名字 —— 漏一段就等于长尾里留了一块黑区。"""
        src = (_REPO_ROOT / "core/engine/monitor.py").read_text(encoding="utf-8")
        for name in ("monitor_cache_load", "monitor_strategy_init", "monitor_anchor_refresh",
                     "monitor_fetch_data", "monitor_nav_wait", "monitor_price_wait",
                     "monitor_settle_pending", "monitor_market_times",
                     "monitor_gold", "monitor_bond_avg", "monitor_prepare_save", "monitor_fx",
                     "monitor_estimate", "monitor_cache_save", "monitor_user_cache_save",
                     "monitor_summary", "monitor_ledger_flush"):
            assert f'stage_timing.stage("{name}")' in src, f"monitor 主链缺阶段 {name}"
        # 全局 CACHE_LOCK 的等待不能用 `with stage(...)` 包(那会把锁范围也包进去),
        # 只能在拿到锁之后 record 一次 —— 单独守它,别哪天被"统一成 with"改掉。
        assert '"monitor_cache_lock_wait"' in src, "monitor 主链缺 CACHE_LOCK 等待阶段"
        assert 'stage_timing.stage("monitor_cache_lock_wait")' not in src
        # v1.9.45:行情热流命中 / 未命中必须各成一段 —— 「这条请求到底自己出没出网」
        # 是本批最关键的可观测断言,不能只靠 monitor_price_wait 有没有出现来反推。
        for name in ("quote_stream_hit", "quote_stream_partial", "quote_stream_miss"):
            assert f'stage_timing.record_stage("{name}"' in src, f"monitor 主链缺阶段 {name}"

    def test_monitor_cache_size_is_a_metric_not_a_fake_timing_stage(self, tmp_path, monkeypatch):
        cache_file = tmp_path / "quant_engine_cache.json"
        cache_file.write_bytes(b"x" * 4096)
        monkeypatch.setattr(ms.core_config, "CACHE_FILE", cache_file)
        observation = obs.start_observation(method="GET")
        token = bind_observation(observation)
        try:
            ms._record_monitor_cache_size()
        finally:
            unbind_observation(token)

        assert dict(observation.metrics_snapshot()) == {"monitor_cache_file_bytes": 4096.0}
        assert observation.stages_snapshot() == []

    def test_core_never_imports_web(self):
        """依赖方向单向 `web → core`:core 侧计时设施不得反向 import web。"""
        offenders = []
        for path in sorted((_REPO_ROOT / "core").rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    mods = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom):
                    mods = [node.module or ""]
                else:
                    continue
                if any(m == "web" or m.startswith("web.") for m in mods):
                    offenders.append(f"{path.relative_to(_REPO_ROOT).as_posix()}:{node.lineno}")
        assert not offenders, f"core 反向 import web:{offenders}"

    def test_server_timing_header_size_is_bounded(self):
        """撑满 `_MAX_STAGES` × 最长合法阶段名 × 大耗时,响应头仍在 4KB 内。"""
        o = RequestObservation("rid0123456789ab")
        for i in range(obs._MAX_STAGES + 20):
            o.add_stage(f"s{i:0>3}" + "x" * 28, 9_999_999.987)   # 4 + 28 = 32 字符 = 白名单上限
        assert len(o.stages_snapshot()) == obs._MAX_STAGES        # 硬顶生效
        assert o.dropped == 20
        assert max(len(n) for n, _v, _c in o.stages_snapshot()) == 32
        header = o.server_timing(12_345.6)
        assert len(header) < 4096, len(header)
        assert header.endswith("total;dur=12345.6")


class TestCoreStageSink:
    """`core/stage_timing`:无 sink 零影响、sink 异常被吞、作用域退出即解绑。"""

    def test_no_sink_is_noop(self):
        assert stage_timing.current_stage_sink() is None
        assert stage_timing.record_stage("monitor_fx", 1.0) is False
        with stage_timing.stage("monitor_fx"):
            pass          # 不抛、不记录

    def test_sink_receives_name_and_duration(self):
        seen = []
        with stage_timing.stage_sink(lambda n, ms_: seen.append((n, ms_))):
            with stage_timing.stage("monitor_fx"):
                time.sleep(0.01)
        assert len(seen) == 1
        assert seen[0][0] == "monitor_fx"
        assert seen[0][1] >= 5
        assert stage_timing.current_stage_sink() is None

    def test_sink_exception_never_breaks_caller(self):
        def boom(_name, _ms):
            raise RuntimeError("sink 炸了")

        with stage_timing.stage_sink(boom):
            assert stage_timing.record_stage("monitor_fx", 1.0) is False
            with stage_timing.stage("monitor_estimate"):
                pass          # 估值主链不受影响

    def test_stage_records_on_exception_path(self):
        seen = []
        with stage_timing.stage_sink(lambda n, _ms: seen.append(n)):
            with pytest.raises(ValueError):
                with stage_timing.stage("monitor_fx"):
                    raise ValueError("上游挂了")
        assert seen == ["monitor_fx"]

    def test_non_callable_sink_is_ignored(self):
        with stage_timing.stage_sink("not-callable"):
            assert stage_timing.record_stage("monitor_fx", 1.0) is False

    def test_monitor_service_binds_sink_around_run_monitor(self, monkeypatch):
        """端到端接线:core 侧 `stage_timing.stage` → web 侧 RequestObservation。"""
        def fake_run(fund_list, store=None):
            with stage_timing.stage("monitor_fetch_data"):
                pass
            for _ in range(3):
                with stage_timing.stage("monitor_estimate"):
                    pass
            return [], {}, [], {}

        monkeypatch.setattr(ms.monitor_engine, "run_monitor", fake_run)
        monkeypatch.setattr(ms, "record_daily_snapshot", lambda d, store=None: None)
        monkeypatch.setattr(STORE, "load_funds", lambda: [])
        o = RequestObservation("rid0123456789ab")
        token = bind_observation(o)
        try:
            ms.get_monitor_result(store=STORE)
        finally:
            unbind_observation(token)
        counts = dict((n, c) for n, _v, c in o.stages_snapshot())
        assert "monitor_fetch_data" in counts
        assert counts["monitor_estimate"] == 3     # 同名累加 + 次数,不是 3 个动态阶段
        assert "funds_view_load" in counts
        assert stage_timing.current_stage_sink() is None   # sink 不泄漏到下一个请求

    def test_sink_explicit_false_propagates(self):
        """sink 显式 False 原样传播;None / True 都算记下了。"""
        with stage_timing.stage_sink(lambda _n, _ms: False):
            assert stage_timing.record_stage("monitor_fx", 1.0) is False
        with stage_timing.stage_sink(lambda _n, _ms: None):
            assert stage_timing.record_stage("monitor_fx", 1.0) is True
        with stage_timing.stage_sink(lambda _n, _ms: True):
            assert stage_timing.record_stage("monitor_fx", 1.0) is True

    def test_sink_noop_without_http_request(self, monkeypatch):
        """cron / 脚本路径(无 observation)时阶段记录落空,返回值不受影响。

        sink 被调用了,但 web 侧没有当前请求 → `web.observability.record_stage` 返回
        False → core 侧把这个显式 False 原样传出来。「调用没抛」不等于「记下了」。
        """
        seen = []

        def fake_run(fund_list, store=None):
            seen.append((stage_timing.record_stage("monitor_fx", 1.0),
                         obs.current_observation(),
                         obs.record_stage("monitor_fx", 1.0)))
            return [], {}, [], {}

        monkeypatch.setattr(ms.monitor_engine, "run_monitor", fake_run)
        monkeypatch.setattr(ms, "record_daily_snapshot", lambda d, store=None: None)
        monkeypatch.setattr(STORE, "load_funds", lambda: [])
        data = ms.get_monitor_result(store=STORE)
        assert len(seen) == 1
        sink_ok, observation, web_recorded = seen[0]
        assert sink_ok is False         # sink 说「没记上」,core 侧原样传播
        assert observation is None      # 因为压根没有 HTTP 请求
        assert web_recorded is False    # web 侧什么都没记
        assert data["cached"] is False


class TestDashboardDeduplication:
    """dashboard 只取一次 monitor / funds / cache,子 payload 与独立端点契约一致。"""

    @staticmethod
    def _install(monkeypatch, counters):
        results = [{"code": "000001", "name": "甲基金", "est_rate": 1.5,
                    "est_source": "混合", "confidence": "high", "confidence_reason": "",
                    "is_today_real": True, "error_history_n": 9,
                    "candidates": [{"method": "gsz"}, {"method": "fit"}],
                    "adapt_status": "exact", "anchor_code": "sh000300"}]
        funds_disk = [{"code": "000001", "name": "甲基金", "shares": Decimal("100"),
                       "cost": Decimal("1"), "market_group": "A股"}]

        def fake_run(fund_list, store=None):
            counters["run"] += 1
            return ([dict(r) for r in results], {"cn": {"status": "已休市"}}, [], {})

        def counted_load_funds():
            counters["funds"] += 1
            return [dict(f) for f in funds_disk]

        def counted_cache():
            counters["cache"] += 1
            return {"000001": {"error_history": [{"date": "2026-08-26", "diff": 0.2}],
                               "strategy": {"algo_id": "INDEX", "desc": "沪深300跟踪"}}}

        def counted_positions(data, store=None):
            counters["positions"] += 1
            counters["monitor_ids"].add(id(data))
            rows = data.get("results") or []
            return {
                "positions": [{"code": r.get("code"), "name": r.get("name"),
                               "weight_pct": 100.0} for r in rows],
                "total_market": 123.0,
                "pending_market": 7.5,
                "pending_count": 1,
                "pending_buy_market": 3.25,
                "pending_buy_count": 2,
                "estimated_daily_pnl": 4.5,
            }

        monkeypatch.setattr(ms.monitor_engine, "run_monitor", fake_run)
        monkeypatch.setattr(ms, "record_daily_snapshot", lambda d, store=None: None)
        monkeypatch.setattr(STORE, "load_funds", counted_load_funds)
        monkeypatch.setattr(api_svc, "load_cache_readonly", counted_cache)
        # api_service 不再直连 build_positions_payload —— dashboard 走同一个
        # monitor_service.get_positions_result(带私有复用 kwargs),投影点只剩这一处。
        monkeypatch.setattr(ms, "build_positions_payload", counted_positions)

    @staticmethod
    def _counters():
        return {"run": 0, "funds": 0, "cache": 0, "positions": 0, "monitor_ids": set()}

    def test_dashboard_reads_each_source_once(self, monkeypatch):
        counters = self._counters()
        self._install(monkeypatch, counters)
        o = RequestObservation("rid0123456789ab")
        token = bind_observation(o)
        try:
            api_svc.get_dashboard_payload(store=STORE)
        finally:
            unbind_observation(token)
        # 去重前(v1.9.44 第一批)实测:funds 读 4 次(valuation / watchlist /
        # get_positions_result / get_monitor_result 各 1)、`load_cache_readonly` 3 次
        # (valuation / watchlist / aggregate)。
        # ★ monitor 槽查找**仍是 2 次**(get_monitor_result 1 + positions 复用校验 1),
        #   那是正确性闸门不是重复计算 —— 见 test_positions_falls_back_* 两条。
        assert counters["run"] == 1
        assert counters["funds"] == 2, "funds.json 只应读两次(dashboard 共享视图 + monitor 内部)"
        assert counters["cache"] == 1, "load_cache_readonly 只应读一次"
        assert counters["positions"] == 1
        assert len(counters["monitor_ids"]) == 1, "positions 必须复用同一份 monitor_data"
        names = [n for n, _v, _c in o.stages_snapshot()]
        for expected in ("dashboard_monitor", "funds_view_load", "cache_read",
                         "dashboard_valuation", "valuation_project", "dashboard_portfolio",
                         "positions_build", "dashboard_watchlist", "watchlist_project",
                         "dashboard_aggregate"):
            assert expected in names, f"缺阶段 {expected}: {names}"
        # v1.12.62:四块诊断聚合删除,其同名阶段不再出现
        for gone in ("valuation_quality", "anchor_adapt", "valuation_todo", "valuation_accuracy"):
            assert gone not in names, f"已删阶段仍被记录 {gone}: {names}"
        # 常态复用不该出现回落锚点
        assert "positions_reuse_reject" not in names, names
        assert o.dropped == 0, "有阶段被丢弃 —— 说明 _MAX_STAGES 不够"


    def test_aggregate_outer_stage_is_not_pre_rounded(self, monkeypatch):
        """★ 第三批 review P2:外层 `dashboard_aggregate` 不得先按 0.1ms 取整。

        上一条的不变量断言靠真实墙钟,亚毫秒场景下时灵时不灵(全量实测出现过
        `0.0 >= 0.000740...`)。这里换**确定性时钟**:`perf_counter` 每次调用固定
        推进 1e-7 秒(= 0.0001ms),于是
        - 外层 = 本段消耗的时钟次数 × 0.0001ms,恒 > 0 但远小于 0.05ms;
        - 内层各段 = 0.0001ms。
        老写法 `elapsed_ms(aggregate_started)` 把外层舍成 0.0,断言必挂;
        改用 `stage_elapsed_ms` 后外层严格大于 0,与运行速度无关。
        (v1.12.62 删除四个内层诊断阶段后,只剩外层本身的不取整约束。)
        """
        counters = self._counters()
        self._install(monkeypatch, counters)

        class _TickClock:
            """单调假时钟:每次读推进一个固定极小步长,不依赖真实耗时。"""

            def __init__(self, step=1e-7):
                self._now = 1000.0
                self._step = step

            def __call__(self):
                self._now += self._step
                return self._now

        monkeypatch.setattr(time, "perf_counter", _TickClock())
        o = RequestObservation("rid0123456789ab")
        token = bind_observation(o)
        try:
            api_svc.get_dashboard_payload(store=STORE)
        finally:
            unbind_observation(token)
        totals = dict((n, v) for n, v, _c in o.stages_snapshot())
        assert totals["dashboard_aggregate"] > 0.0, "dashboard_aggregate 被取整成 0,阶段等于白记"
        # 整段确实处在「取整就会归零」的量级 —— 否则这条测试挡不住老 bug。
        assert totals["dashboard_aggregate"] < 0.05
        # 出参侧才 round:round 单调,故序关系在 Server-Timing / 日志里依然成立。
        header = o.server_timing(totals["dashboard_aggregate"])
        assert "dashboard_aggregate;dur=0.0" in header

    @staticmethod
    def _without_wall_clock(payload):
        """剥掉**按设计就该随读取时刻变**的字段,其余必须逐字段相同。

        两次调用天然发生在不同时刻,拿墙钟派生字段做等值断言是知识性错误:
        - `server_elapsed_ms` 是本次服务端耗时,亚毫秒量级下 round(…, 1) 会在
          0.0 / 0.1 之间跳(实测本机 5 次里挂 4 次,与本批改动无关 —— 把分支源码
          改动全部 stash 掉照挂);
        - `snapshot.age_ms`(v1.9.45)是**读时现算**的行情年龄,契约就要求它随时间增长。
        要守的不变量是「dashboard 子块 == 独立端点」的**结构与业务值**,不是这两个数。
        """
        out = {k: v for k, v in payload.items() if k != "server_elapsed_ms"}
        snap = out.get("snapshot")
        if isinstance(snap, dict):
            out["snapshot"] = {k: v for k, v in snap.items() if k != "age_ms"}
        return out

    def test_sub_payloads_match_independent_endpoints(self, monkeypatch):
        counters = self._counters()
        self._install(monkeypatch, counters)
        dash = api_svc.get_dashboard_payload(store=STORE)
        cache_state.MONITOR_RESULT_CACHE.clear()
        solo_valuation = api_svc.get_valuation_payload(store=STORE)
        solo_portfolio = api_svc.get_portfolio_payload(store=STORE)
        solo_watchlist = api_svc.get_watchlist_payload(store=STORE)
        assert self._without_wall_clock(dash["valuation"]) == self._without_wall_clock(solo_valuation)
        assert isinstance(dash["valuation"]["server_elapsed_ms"], (int, float))
        assert set(dash["valuation"]) == set(solo_valuation), "键集合仍必须一字不差"
        assert dash["watchlist"] == solo_watchlist
        # 尤其 pending 金额 / summary 一字不变
        assert dash["portfolio"] == solo_portfolio
        assert dash["portfolio"]["summary"]["pending_market"] == 7.5
        assert dash["portfolio"]["summary"]["pending_buy_market"] == 3.25
        assert dash["portfolio"]["summary"]["pending_buy_count"] == 2
        assert dash["portfolio"]["summary"]["estimated_daily_pnl"] == 4.5

    def test_independent_endpoints_keep_their_own_reads(self, monkeypatch):
        """默认调用行为兼容:不传 `_snapshot` 时各自现取,一次都不少。"""
        counters = self._counters()
        self._install(monkeypatch, counters)
        api_svc.get_valuation_payload(store=STORE)
        assert (counters["funds"], counters["cache"]) == (2, 1)   # monitor 1 + valuation 1
        api_svc.get_watchlist_payload(store=STORE)
        assert (counters["funds"], counters["cache"]) == (3, 2)
        api_svc.get_portfolio_payload(store=STORE)
        assert counters["positions"] == 1

    @staticmethod
    def _install_pending_aware(monkeypatch, counters, disk):
        """与 `_install` 同款,但 funds 视图和 positions 投影都跟着 `disk` 走。

        `disk["pending"]` 模拟磁盘上的在途买入队列;`disk["shares"]` 模拟持仓份额
        (它进 `_fund_list_key` 指纹)。`counted_positions` 从 `data["fund_list"]`
        —— 也就是 `get_monitor_result` 定格的那份视图 —— 现算在途金额与笔数,
        所以「用了旧 monitor_data」在断言里会直接表现为在途金额/笔数丢失。
        """
        def fake_run(fund_list, store=None):
            counters["run"] += 1
            return ([], {"cn": {"status": "已休市"}}, [], {})

        def counted_load_funds():
            counters["funds"] += 1
            return [{"code": "000001", "name": "甲基金",
                     "shares": Decimal(disk["shares"]), "cost": Decimal("1"),
                     "market_group": "A股",
                     "pending_buys": [dict(p) for p in disk["pending"]]}]

        def counted_positions(data, store=None):
            counters["positions"] += 1
            counters["monitor_ids"].add(id(data))
            rows = data.get("fund_list") or []
            pend = [p for item in rows for p in (item.get("pending_buys") or [])]
            return {
                "positions": [],
                "total_market": 0.0,
                "pending_buy_market": float(sum(Decimal(p["amount"]) for p in pend)),
                "pending_buy_count": len(pend),
            }

        monkeypatch.setattr(ms.monitor_engine, "run_monitor", fake_run)
        monkeypatch.setattr(ms, "record_daily_snapshot", lambda d, store=None: None)
        monkeypatch.setattr(STORE, "load_funds", counted_load_funds)
        monkeypatch.setattr(ms, "build_positions_payload", counted_positions)

        def counted_cache():
            counters["cache"] += 1
            return {"000001": {"strategy": {"algo_id": "INDEX", "desc": "沪深300跟踪"}}}

        # 默认也要挡住 load_cache_readonly —— 否则会去读真实 data/(本文件不碰真实数据)。
        monkeypatch.setattr(api_svc, "load_cache_readonly", counted_cache)

    @staticmethod
    def _write_on_cache_read(monkeypatch, disk, mutate):
        """把「写操作」精确插进 dashboard 取完 monitor + funds 视图之后的那一刻。

        `_ReadSnapshot` 的构造顺序是 monitor → funds 视图 → cache,所以在被 patch 的
        `load_cache_readonly` 里动手,正好落在 P1 描述的窗口内:monitor 结果已定格、
        共享 funds 视图已读完,portfolio 还没投影。
        """
        fired = {"done": False}

        def writing_cache():
            if not fired["done"]:
                fired["done"] = True
                mutate(disk)
            return {"000001": {"strategy": {"algo_id": "INDEX", "desc": "沪深300跟踪"}}}

        monkeypatch.setattr(api_svc, "load_cache_readonly", writing_cache)
        return fired

    def test_positions_falls_back_when_write_invalidates_after_monitor(self, monkeypatch):
        """P1:取完 monitor 后发生买入 + 写失效 —— 复用必须被拒,在途金额/笔数不丢。

        直连 `build_positions_payload(_snapshot.monitor_data)` 会漏掉这笔在途
        (旧 monitor_data 的 fund_list 里根本没有它);安全复用入口在锁内发现槽已被
        `invalidate_read_cache` 清掉(身份校验不通过),整条回落重取。
        """
        counters = self._counters()
        disk = {"shares": "100", "pending": []}
        self._install_pending_aware(monkeypatch, counters, disk)

        def buy(d):
            d["pending"] = [{"amount": "500.00"}, {"amount": "250.00"}]
            cache_state.invalidate_read_cache(*cache_state.WRITE_INVALIDATION_KEYS)

        self._write_on_cache_read(monkeypatch, disk, buy)
        o = RequestObservation("rid0123456789ab")
        token = bind_observation(o)
        try:
            dash = api_svc.get_dashboard_payload(store=STORE)
        finally:
            unbind_observation(token)
        summary = dash["portfolio"]["summary"]
        assert summary["pending_buy_count"] == 2, "回落后仍漏了在途买入笔数"
        assert summary["pending_buy_market"] == 750.0, "回落后仍漏了在途买入金额"
        assert counters["run"] == 2, "槽被清空后必须真的重跑 monitor"
        names = [n for n, _v, _c in o.stages_snapshot()]
        assert "positions_reuse_reject" in names, names
        assert o.dropped == 0

    def test_positions_falls_back_when_fund_fingerprint_changed(self, monkeypatch):
        """P1 同类:不走 invalidate 的外部改盘(直接编辑 funds.json 改份额)。

        槽还在、身份也还是同一份 monitor_data,但共享 funds 视图读到的份额已变 ——
        指纹校验(与 `get_positions_result` 的 m21 同口径)必须把它拦下来回落。

        ☠ 覆盖边界:指纹比的是**调用方给的那份视图**,即 dashboard 在 monitor 之后读的
        funds。若改盘发生在这份视图读完**之后**,本轮 positions 仍会用旧指纹通过 ——
        与去重前相比,窗口从「positions 现读那一刻」前移到「dashboard 共享视图那一刻」,
        并未消失。走 invalidate 的正常写路径不受此影响(身份校验会拦,见上一条)。
        """
        counters = self._counters()
        disk = {"shares": "100", "pending": []}
        self._install_pending_aware(monkeypatch, counters, disk)
        # T57 起 monitor 与 dashboard 共享视图都经同一个 store.load_funds 读盘:
        # dashboard 链里 monitor 先读一次、共享视图再读一次,所以在**第二次**读之前改盘
        # 正好模拟「monitor 已跑完、dashboard 还没读 funds」时磁盘被外部改掉。
        inner = STORE.load_funds
        reads = {"n": 0}

        def load_after_external_edit():
            reads["n"] += 1
            if reads["n"] == 2:
                disk["shares"] = "300"
            return inner()

        monkeypatch.setattr(STORE, "load_funds", load_after_external_edit)
        o = RequestObservation("rid0123456789ab")
        token = bind_observation(o)
        try:
            api_svc.get_dashboard_payload(store=STORE)
        finally:
            unbind_observation(token)
        assert counters["run"] == 2, "指纹变了必须重跑,不能复用旧份额的 monitor 结果"
        assert "positions_reuse_reject" in [n for n, _v, _c in o.stages_snapshot()]

    def test_snapshot_param_is_private_keyword_only(self):
        for fn in (api_svc.get_valuation_payload, api_svc.get_portfolio_payload,
                   api_svc.get_watchlist_payload):
            param = inspect.signature(fn).parameters["_snapshot"]
            assert param.kind is inspect.Parameter.KEYWORD_ONLY
            assert param.default is None

    def test_positions_reuse_params_are_private_keyword_only(self):
        """复用入口是 `get_positions_result` 的私有 kw-only 入参,不是另一个公开函数。

        接缝唯一性:既有调用方与测试 patch 的都是 `api_service.get_positions_result`,
        多开一个公开 helper 会让 dashboard 绕过那个接缝(v1.9.44 第二批一度如此,
        表现为 patch 失效、持仓 / 质量 / accuracy 整块变空)。
        """
        sig = inspect.signature(ms.get_positions_result)
        for name in ("_monitor_data", "_fund_list"):
            param = sig.parameters[name]
            assert param.kind is inspect.Parameter.KEYWORD_ONLY
            assert param.default is None
        assert not hasattr(ms, "get_positions_result_reusing"), "独立公开复用 helper 不应存在"
        # dashboard 必须经这个接缝:patch 掉它,portfolio 段就该拿到替身结果。
        assert "get_positions_result" in api_svc.get_portfolio_payload.__code__.co_names

    def test_dashboard_goes_through_patched_get_positions_result(self, monkeypatch):
        """MagicMock patch 能自然接住私有 kwargs(既有 test_api_routes 的用法)。"""
        counters = self._counters()
        self._install(monkeypatch, counters)
        seen = {}

        def fake_positions(store=None, **kwargs):
            seen.update(kwargs)
            return {"positions": [{"code": "000001"}], "total_market": 1.0}

        monkeypatch.setattr(api_svc, "get_positions_result", fake_positions)
        dash = api_svc.get_dashboard_payload(store=STORE)
        assert dash["portfolio"]["positions"] == [{"code": "000001"}]
        assert counters["positions"] == 0, "替身生效时不应再走真实投影"
        assert set(seen) == {"_monitor_data", "_fund_list"}

    def test_positions_reuse_requires_both_private_kwargs(self, monkeypatch):
        """只给一个私有入参 → 完整走旧路径(重读 funds + 重查槽),不走复用。"""
        counters = self._counters()
        self._install(monkeypatch, counters)
        monitor_data = ms.get_monitor_result(store=STORE)
        assert (counters["funds"], counters["run"]) == (1, 1)
        o = RequestObservation("rid0123456789ab")
        token = bind_observation(o)
        try:
            ms.get_positions_result(_monitor_data=monitor_data, store=STORE)     # 缺 _fund_list
        finally:
            unbind_observation(token)
        assert counters["funds"] == 2, "旧路径必须自己重读一次 funds 视图"
        assert counters["run"] == 1, "槽还在 TTL 内,不该重跑 monitor"
        names = [n for n, _v, _c in o.stages_snapshot()]
        assert "funds_view_load" in names
        assert "positions_reuse_reject" not in names, "没进复用路径就不该出回落锚点"

    def test_positions_reuse_hit_skips_second_funds_load(self, monkeypatch):
        """常态复用:两个私有入参齐全且槽校验通过 → 不再读 funds,仍记 hit + 投影。"""
        counters = self._counters()
        self._install(monkeypatch, counters)
        monitor_data = ms.get_monitor_result(store=STORE)
        fund_list = monitor_data["fund_list"]
        assert counters["funds"] == 1
        o = RequestObservation("rid0123456789ab")
        token = bind_observation(o)
        try:
            payload = ms.get_positions_result(
                _monitor_data=monitor_data, _fund_list=fund_list, store=STORE)
        finally:
            unbind_observation(token)
        assert payload["total_market"] == 123.0
        assert counters["funds"] == 1, "复用命中不该再读 funds.json"
        assert counters["run"] == 1
        assert len(counters["monitor_ids"]) == 1
        names = [n for n, _v, _c in o.stages_snapshot()]
        assert "monitor_cache_hit" in names and "positions_build" in names
        assert "positions_reuse_reject" not in names
        assert "funds_view_load" not in names


def test_cpu_stage_excludes_sink_work(monkeypatch):
    """计时回调的 CPU 开销不混进被观测阶段。"""
    cpu = [1.0]
    monkeypatch.setattr(stage_timing.time, "perf_counter", lambda: 10.0)
    monkeypatch.setattr(stage_timing.time, "thread_time", lambda: cpu[0])
    seen = []
    def slow_sink(name, ms):
        seen.append((name, ms))
        cpu[0] += 0.5
    with stage_timing.stage_sink(slow_sink):
        with stage_timing.stage("ledger_validate", cpu_name="ledger_validate_cpu"):
            cpu[0] += 0.01
    assert dict(seen)["ledger_validate_cpu"] == pytest.approx(10)


def test_unobserved_stage_does_not_read_clocks(monkeypatch):
    """未绑定观测时不为逐基金细分额外读取时钟，业务异常照常传播。"""
    def forbidden_clock():
        raise AssertionError("无观测不应读取时钟")
    monkeypatch.setattr(stage_timing.time, "perf_counter", forbidden_clock)
    monkeypatch.setattr(stage_timing.time, "thread_time", forbidden_clock)
    with pytest.raises(ValueError, match="原始异常"):
        with stage_timing.stage("ledger_validate", cpu_name="ledger_validate_cpu"):
            raise ValueError("原始异常")
