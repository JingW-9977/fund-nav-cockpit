"""test_build_process_real.py 的 builder 子进程入口(在 forkserver 子进程里执行，不经 pytest)。

与生产入口 web/builder_entry.main 同序：先定数据根与角色，再导入业务模块；随后把 monitor 引擎、日快照与
首页构建换成不出网的替身，再照常安装 builder 侧替身与请求处理器，另加几种只在测试用的请求。
"""
import os
import time
from decimal import Decimal
from pathlib import Path


def entry(conn, epoch, settings):
    from web import builder_entry
    builder_entry.prepare(settings)

    from core import config
    from core.engine import monitor as core_monitor
    from web import cache_only, cache_state
    from web.services import api_service, build_jobs, build_process, monitor_service, page_refresh

    marks = Path(settings["marks"])

    def mark(name):
        with open(marks / name, "a", encoding="utf-8") as fh:
            fh.write(f"{os.getpid()}\n")

    def run_monitor(fund_list, store=None):
        mark("monitor_runs")
        time.sleep(0.3)                                  # 让并发调用方确实重叠
        if store is not None and store.username.endswith("settle"):
            fund_list[0]["shares"] = Decimal("150")      # 模拟本轮合法结算：就地并入新份额
        return [{"code": row["code"], "pid": os.getpid()} for row in fund_list], {}, [], {}

    def build_dashboard_page(store, build_payload):
        if store.username.endswith("stale"):
            raise page_refresh.StaleBuild("资金事实在构建期间变化")
        api_service._record_display_batch([{"code": "X"}], scope=store.username)
        core_monitor.note_funds_writing()
        core_monitor.note_funds_written()
        return {
            "pid": os.getpid(),
            "cache_only": cache_only.enabled(),
            "require_persisted": monitor_service._REQUIRE_PERSISTED.get(),
            "max_age": monitor_service.accepted_monitor_age(),
            "generation": cache_state.cache_generation("monitor_result", store.username),
        }

    def poll_nav(_rid, payload):
        from unittest.mock import patch

        with patch.object(core_monitor.FETCHER, "get_nav_raw", return_value=payload["records"]), \
                patch.object(core_monitor, "monotonic", return_value=payload["now"]):
            return monitor_service.monitor_engine._fetch_nav_worker("017481", payload["cache"])

    def hold_lock(_rid, _payload):
        config.FUNDS_LOCK.__enter__()                   # 持有跨进程资金锁后卡住，等主进程按期限回收
        mark("lock_held")
        time.sleep(600)

    def hold_lock_until_released(_rid, _payload):
        # 持锁直到主进程放行(写 release_lock 标记)后正常返回：主进程核「子进程持锁对它可见」时不必与请求期限赛跑。
        release = marks / "release_lock"
        with config.FUNDS_LOCK:
            mark("lock_held_wait")
            give_up = time.monotonic() + 60
            while not release.exists() and time.monotonic() < give_up:
                time.sleep(0.02)
        return os.getpid()

    monitor_service.monitor_engine.run_monitor = run_monitor
    monitor_service.record_daily_snapshot = lambda data, store=None: None
    page_refresh.build_dashboard_page = build_dashboard_page

    server = build_process.BuilderServer(conn, epoch)
    build_jobs._install_builder(server)
    server.register_request("pid", lambda _rid, _payload: os.getpid())
    server.register_request("crash", lambda _rid, _payload: os._exit(3))
    server.register_request("poll_nav", poll_nav)
    server.register_request("record_fallback", lambda _rid, payload: api_service.record_valuation_evidence(
        payload["rows"], {}, scope="second", fallback=payload["fallback"],
    ))
    server.register_request("hold_lock", hold_lock)
    server.register_request("hold_lock_until_released", hold_lock_until_released)
    server.run()
    os._exit(0)
