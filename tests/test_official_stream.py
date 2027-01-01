"""v1.13.9 阶段 C 第一批 C2:官净流影子(`core/engine/official_stream.py`)。

全部离线:上游官净接口走注入的假 `fetch_raw` / monkeypatch `FETCHER.get_nav_raw`;数据根指到 tmp。
「周期真实写入」用现有 API 模拟(`config.save_cache` / `nav_confirm_log.observe_batch` / `store.save_funds`)。
"""
import ast
import copy
import os
import pathlib
import hashlib
import inspect
import json
import logging
import threading
import time
from collections import Counter
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from core import cache_schema
from core import config
from core import nav_confirm_log as ncl
from core import quant_cache_store as qstore
from core.engine import monitor as monitor_mod
from core.engine import official_stream as osm
from core.money import D
from core.timeutil import BJT
from core.user_store import UserStore

CODE = "000001"
CODE2 = "000002"
TODAY = "2026-10-12"
# v1.15.5:盘上「影子没预测」的项要等宽限期过后的抓取仍没预测到才判漏记 / 无预测。
GRACE = osm.MISSED_GRACE_SECONDS + 1


# ── 夹具 ─────────────────────────────────────────────────────────────────────
class Clock:
    def __init__(self):
        self.w = time.time()
        self.m = 1000.0

    def wall(self):
        return self.w

    def mono(self):
        return self.m

    def advance(self, seconds):
        self.w += seconds
        self.m += seconds


def _records(day="2026-10-12", nav="1.1000", rate="0.50", base_day="2026-10-09", base_nav="1.0945"):
    return [
        {"FSRQ": day, "DWJZ": nav, "LJJZ": nav, "JZZZL": rate},
        {"FSRQ": base_day, "DWJZ": base_nav, "LJJZ": base_nav, "JZZZL": "0.10"},
        # 模拟滞后响应时，第三条仍应早于前一净值日。
        {"FSRQ": "2026-10-08" if base_day > "2026-10-08" else "2026-09-29",
         "DWJZ": "1.0934", "LJJZ": "1.0934", "JZZZL": "0.20"},
    ]


def _disk_act(day="2026-10-12", nav="1.1000", rate=0.5, base_day="2026-10-09", base_nav="1.0945"):
    return {"date": day, "nav": D(nav), "ljjz": D(nav), "rate": rate, "base_nav": D(base_nav),
            "base_date": base_day}


@pytest.fixture
def data_root(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    monkeypatch.setattr(config, "DATA_DIR", root)
    monkeypatch.setattr(config, "CACHE_FILE", root / "quant_engine_cache.json")
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    qstore._memo.clear()
    qstore._manifest_memo.clear()
    monkeypatch.setattr(ncl, "_LOG_FILE", root / "nav_confirm_log.json")
    ncl._reset_mem_cache()
    monkeypatch.setenv(osm.MODE_ENV, "shadow")
    monkeypatch.delenv(osm.BUILD_ROLE_ENV, raising=False)
    monkeypatch.delenv(osm.RPS_ENV, raising=False)
    yield root
    ncl._reset_mem_cache()
    qstore._memo.clear()
    qstore._manifest_memo.clear()


def _save_cache(entries):
    config.save_cache(copy.deepcopy(entries))
    qstore._memo.clear()


def _cache_entry(act=None, **extra):
    entry = {"strategy": {"algo_id": "INDEX", "anchor": "sh000300"}}
    if act is not None:
        entry["actual"] = act
        entry["actual_ts"] = time.time()
    entry.update(extra)
    return entry


def _store(name, rows):
    store = UserStore(name)
    store.ensure_dirs()
    with store.lock:
        store.save_funds(copy.deepcopy(rows))
    return store


def _row(code=CODE, **extra):
    row = {"code": code, "name": "测试基金", "shares": Decimal("100"), "cost": Decimal("1.0000"),
           "total_cost": Decimal("100")}
    row.update(extra)
    return row


class Harness:
    """同步驱动:不起线程,直接调 `_fetch_task` / `_full_scan` / `_tick`(池换成记录器)。"""

    def __init__(self, records=None, codes=(CODE,), big_bucket=True):
        self.clock = Clock()
        self.records = dict(records or {})
        self.calls = []
        self.stream = osm.OfficialStream(fetch_raw=self._fetch, wall=self.clock.wall, mono=self.clock.mono,
                                         today=lambda: TODAY)
        if big_bucket:
            # 假 monotonic 不走,令牌不会回填:同步驱动的决策用例给足令牌(限速另有专测)。
            self.stream._bucket = osm._TokenBucket(1000.0, self.clock.m)
        self.gen = self.stream._generation
        self.submitted = {"fetch": [], "side": []}
        self.gen.pool = self._pool
        with self.stream._lock:
            self.stream._loaded = True
            self.stream._apply_codes(set(codes))

    def _fetch(self, code):
        self.calls.append(code)
        value = self.records.get(code)
        if isinstance(value, Exception):
            raise value
        if value is None:
            raise RuntimeError("no records")
        return copy.deepcopy(value)

    def _pool(self, key, workers, name):
        harness = self

        class _Recorder:
            def submit(self, fn, *args):
                harness.submitted[key].append(args[1])

        return _Recorder()

    def fetch(self, code=CODE):
        assert self.gen.admission.try_acquire()
        self.stream._fetch_task(self.gen, code)

    def scan(self):
        self.stream._full_scan(self.gen)

    def decisions(self, kind=None):
        return [d for d in self.stream._decisions if kind is None or d["kind"] == kind]

    def counters(self):
        return dict(self.stream._counters)

    def st(self, code=CODE):
        return self.stream._codes[code]


def _data_fingerprint(root):
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            out[p.relative_to(root).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


# ── 开关 / 角色 / 依赖方向 ──────────────────────────────────────────────────────
class TestSwitch:
    def test_default_off_no_thread_no_io(self, data_root, monkeypatch):
        monkeypatch.delenv(osm.MODE_ENV)
        stream = osm.OfficialStream()

        def forbidden(*_a, **_k):
            raise AssertionError("关闭时不得读任何文件")

        monkeypatch.setattr(stream, "_load_file", forbidden)
        monkeypatch.setattr(osm.OfficialStream, "_iter_tables", staticmethod(forbidden))
        before = _data_fingerprint(data_root)
        assert stream.start() is False
        assert not stream.is_running()
        stream.stop()
        assert _data_fingerprint(data_root) == before
        assert not any(t.name == "fc-official-stream" for t in threading.enumerate())

    def test_shadow_starts_one_thread_and_stops(self, data_root, monkeypatch):
        monkeypatch.setattr(monitor_mod.FETCHER, "get_nav_raw", lambda code, page_size=3, **kw: _records())
        stream = osm.OfficialStream()
        assert stream.start() is True
        try:
            assert stream.start() is False, "已在跑时不得再起第二条"
            names = [t.name for t in threading.enumerate() if t.name == "fc-official-stream"]
            assert len(names) == 1
        finally:
            stream.stop(timeout=3.0)
        assert not stream.is_running()
        assert not any(t.name == "fc-official-stream" and t.is_alive() for t in threading.enumerate())
        assert stream.stats()["running"] is False

    def test_builder_role_never_starts(self, data_root, monkeypatch):
        monkeypatch.setenv(osm.BUILD_ROLE_ENV, "builder")
        stream = osm.OfficialStream()
        assert stream.start() is False
        assert not stream.is_running()

    def test_unknown_mode_value_is_off_and_warns_once(self, data_root, monkeypatch, caplog):
        from core.engine import official_mode
        monkeypatch.setenv(osm.MODE_ENV, "2")
        monkeypatch.setattr(official_mode, "_unknown_warned", False)
        stream = osm.OfficialStream()
        with caplog.at_level(logging.WARNING, logger=official_mode.logger.name):
            assert stream.start() is False
            assert stream.start() is False
            assert osm.mode() == osm.MODE_OFF
        hits = [r for r in caplog.records if "未识别" in r.getMessage()]
        assert len(hits) == 1
        assert not stream.is_running()

    def test_write_mode_value_is_recognized(self, monkeypatch):
        from core.engine import official_mode
        monkeypatch.setenv(osm.MODE_ENV, "1")
        assert osm.mode() == osm.MODE_WRITE == official_mode.MODE_WRITE
        assert official_mode.write_mode() is True
        monkeypatch.setenv(osm.MODE_ENV, "shadow")
        assert official_mode.write_mode() is False

    def test_builder_env_matches_build_process(self, monkeypatch):
        from web.services import build_process
        assert osm.BUILD_ROLE_ENV == build_process.ROLE_ENV
        for value in (None, "", "builder", "web", "Builder"):
            if value is None:
                monkeypatch.delenv(build_process.ROLE_ENV, raising=False)
            else:
                monkeypatch.setenv(build_process.ROLE_ENV, value)
            assert osm.is_builder() == build_process.is_builder()

    @pytest.mark.parametrize("raw, expected", [(None, 2.0), ("3", 3.0), ("50", 10.0), ("0", 2.0),
                                               ("-1", 2.0), ("abc", 2.0), ("nan", 2.0)])
    def test_rps_limit(self, monkeypatch, raw, expected):
        if raw is None:
            monkeypatch.delenv(osm.RPS_ENV, raising=False)
        else:
            monkeypatch.setenv(osm.RPS_ENV, raw)
        assert osm.rps_limit() == expected

    def test_module_does_not_import_web(self):
        tree = ast.parse(inspect.getsource(osm))
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.add(node.module or "")
        assert not any(n == "web" or n.startswith("web.") for n in names)

    def test_import_has_no_running_singleton(self):
        assert osm.STREAM.is_running() is False or osm.mode() == osm.MODE_SHADOW


# ── 调度 ─────────────────────────────────────────────────────────────────────
class TestSchedule:
    def test_ttl_fresh_and_stale(self, data_root, monkeypatch):
        monkeypatch.setattr(monitor_mod, "_now_bjt",
                            lambda: datetime.strptime("2026-10-12 16:00", "%Y-%m-%d %H:%M").replace(tzinfo=BJT))
        h = Harness({CODE: _records("2026-10-12"), CODE2: _records("2026-10-09", base_day="2026-10-08")},
                    codes=(CODE, CODE2))
        st = h.st()
        assert h.stream._due_m(st) == float("-inf"), "首次全部到期"
        h.fetch(CODE)
        h.fetch(CODE2)
        fetched = h.clock.m
        assert h.stream._due_m(h.st(CODE)) == fetched + LiveTTL.FRESH
        assert h.stream._due_m(h.st(CODE2)) == fetched + LiveTTL.STALE

    def test_token_bucket_limits_and_counts(self, data_root, monkeypatch):
        monkeypatch.setenv(osm.RPS_ENV, "2")
        codes = [f"00000{i}" for i in range(1, 7)]
        h = Harness(codes=codes, big_bucket=False)
        with h.stream._lock:
            h.stream._last_codeset_m = h.stream._last_scan_m = h.clock.m
        wait = h.stream._tick(h.gen)
        assert len(h.submitted["fetch"]) == 2
        assert h.counters()["rps_limited"] == 1
        assert wait == osm.MIN_SLEEP_SECONDS
        h.clock.advance(1.0)
        h.stream._tick(h.gen)
        assert len(h.submitted["fetch"]) == 4
        assert len(set(h.submitted["fetch"])) == 4, "在途 code 不重复派发"

    def test_admission_full_does_not_queue(self, data_root, monkeypatch):
        monkeypatch.setenv(osm.RPS_ENV, "10")
        codes = [f"00000{i}" for i in range(1, 8)]
        h = Harness(codes=codes, big_bucket=False)
        with h.stream._lock:
            h.stream._last_codeset_m = h.stream._last_scan_m = h.clock.m
        h.stream._tick(h.gen)
        assert len(h.submitted["fetch"]) == osm.ADMISSION_LIMIT
        assert h.counters()["admission_full"] == 1
        h.stream._tick(h.gen)       # 额度没归还:一个都不再提交,如实再计一次
        assert len(h.submitted["fetch"]) == osm.ADMISSION_LIMIT
        assert h.counters()["admission_full"] == 2
        assert h.counters().get("rps_limited", 0) == 0

    def test_failure_backoff_doubles_to_cap_and_success_clears(self, data_root):
        h = Harness({CODE: RuntimeError("boom")})
        seen = []
        for _ in range(8):
            h.fetch()
            seen.append(h.st().backoff_s)
            assert h.st().retry_m == h.clock.m + h.st().backoff_s
        assert seen == [60, 120, 240, 480, 960, 1800, 1800, 1800]
        assert h.counters()["fetch_errors"] == 8
        assert h.stream.stats()["backoff_codes"] == 1
        h.records[CODE] = _records()
        h.fetch()
        assert h.st().backoff_s == 0 and h.st().retry_m is None
        assert "backoff_codes" not in h.stream.stats()

    def test_parse_none_counts_as_failure(self, data_root):
        h = Harness({CODE: _records()[:1]})
        h.fetch()
        assert h.counters()["fetch_errors"] == 1
        assert h.st().backoff_s == 60

    def test_codeset_refresh_every_600s_new_code_due_now(self, data_root):
        _store("alice", [_row(CODE)])
        h = Harness(codes=())
        h.stream._refresh_codes(h.gen)
        assert set(h.stream._codes) == {CODE}
        with h.stream._lock:
            h.stream._last_codeset_m = h.stream._last_scan_m = h.clock.m
        h.stream._tick(h.gen)
        assert "codeset" not in h.submitted["side"]
        h.clock.advance(osm.CODESET_REFRESH_SECONDS)
        h.stream._tick(h.gen)
        assert "codeset" in h.submitted["side"]
        _store("bob", [_row(CODE2)])
        h.stream._refresh_codes(h.gen)
        assert set(h.stream._codes) == {CODE, CODE2}
        assert h.stream._due_m(h.st(CODE2)) == float("-inf")


class LiveTTL:
    FRESH = monitor_mod.LiveMonitorEngine._NAV_CACHE_TTL_FRESH
    STALE = monitor_mod.LiveMonitorEngine._NAV_CACHE_TTL_STALE


# ── 决策 ─────────────────────────────────────────────────────────────────────
class TestDecisions:
    def test_actual_recorded_only_on_change(self, data_root):
        h = Harness({CODE: _records()})
        h.fetch()
        h.fetch()
        assert len(h.decisions("actual")) == 1
        d = h.decisions("actual")[0]
        assert d["nav"] == "1.1000" and d["base_date"] == "2026-10-09" and d["status"] == "pending"
        h.records[CODE] = _records(nav="1.1010", rate="0.59")
        h.fetch()
        assert len(h.decisions("actual")) == 2
        assert h.decisions("actual")[0]["status"] == "superseded"   # 同日修订:旧决策被影子新观测取代

    def test_shadow_uses_cumulative_nav_when_payout_marker_is_missing(self, data_root):
        prior = _disk_act("2026-10-09", nav="1.00", base_day="2026-10-08", base_nav="1.00")
        _save_cache({CODE: _cache_entry(prior)})
        ncl.observe_batch({CODE: prior}, TODAY)
        rows = _records(nav="0.90", rate="0", base_nav="1.00")
        rows[0]["LJJZ"] = "1.00"
        h = Harness({CODE: rows})
        h.fetch()
        event = h.decisions("ledger")[0]["events"][-1]
        assert ncl._per_share_delta(event) * 1000 == 0
        act, _ = monitor_mod.official_fetch.parse_official_records(rows)
        ncl.observe_batch({CODE: act}, TODAY)
        h.clock.advance(1)
        h.scan()
        assert h.decisions("ledger")[0]["status"] == "match"

    def test_bad_rate_shadow_matches_real_nav_delta(self, data_root):
        prior = _disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934")
        _save_cache({CODE: _cache_entry(prior)})
        ncl.observe_batch({CODE: prior}, TODAY)
        rows = _records(nav="1.0100", rate="-2.00", base_nav="1.0000")
        h = Harness({CODE: rows})
        h.fetch()
        event = h.decisions("ledger")[0]["events"][-1]
        assert ncl._per_share_delta(event) == D("0.01")
        act, _ = monitor_mod.official_fetch.parse_official_records(rows)
        ncl.observe_batch({CODE: act}, TODAY)
        h.clock.advance(1)
        h.scan()
        assert h.decisions("ledger")[0]["status"] == "match"

    def test_ledger_matches_real_observe_batch(self, data_root):
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"))})
        ncl.observe_batch({CODE: _disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934")}, TODAY)
        h = Harness({CODE: _records()})
        h.fetch()
        ledger = h.decisions("ledger")
        assert len(ledger) == 1
        # 周期用同一份 act 真实写账本
        act, _ = monitor_mod.official_fetch.parse_official_records(_records())
        ncl._reset_mem_cache()
        assert ncl.observe_batch({CODE: act}, TODAY) == len(ledger[0]["events"])
        disk_events = ncl.load_log()["funds"][CODE]["events"]
        assert osm._same(disk_events[-len(ledger[0]["events"]):], ledger[0]["events"])
        h.clock.advance(1)
        h.scan()
        assert ledger[0]["status"] == "match"
        assert h.counters()["match_ledger"] == 1

    def test_settle_dry_run_does_not_touch_funds(self, data_root, monkeypatch):
        store = _store("alice", [_row(pending_sells=[{"sell_date": "2026-10-09", "sell_shares": "10",
                                                      "old_cost": "1.0000", "old_shares": "100",
                                                      "fee_rate": "0.005", "is_clear": False}])])
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"))})
        before = store.funds_file.read_bytes()

        def forbidden():
            raise AssertionError("干跑不得通知 funds 写入")

        monkeypatch.setattr(monitor_mod, "note_funds_writing", forbidden)
        h = Harness({CODE: _records()})
        h.fetch()
        assert store.funds_file.read_bytes() == before
        settle = h.decisions("settle")
        assert len(settle) == 1
        entry = settle[0]["entries"][0]
        assert settle[0]["owner"] == "alice"
        assert entry["type"] == "sell" and entry["date"] == "2026-10-09"
        assert entry["nav"] == "1.0945", "base_date == sell_date → base_nav"
        assert isinstance(entry["pnl"], str), "金额落盘为字符串"
        h.fetch()
        assert len(h.decisions("settle")) == 1, "同一 act + 同一 pending 不重复干跑记决策"

    def test_pair_dry_run_does_not_touch_cache(self, data_root):
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"),
                                        pending_estimates={"20261012": {"rate": 0.4, "nav_date": "20261012",
                                                                        "source": "拟合"}})})
        shard = qstore.entry_path(config.CACHE_FILE, CODE)
        before = shard.read_bytes()
        h = Harness({CODE: _records()})
        h.fetch()
        assert shard.read_bytes() == before
        pair = h.decisions("pair")
        assert len(pair) == 1
        assert pair[0]["popped"] == ["20261012"]
        row = pair[0]["rows"][0]
        assert row["date"] == "2026-10-12" and row["est_raw"] == 0.4 and row["official"] == 0.5


# ── 对账 ─────────────────────────────────────────────────────────────────────
class TestReconcileActual:
    def _setup(self, disk_act):
        _save_cache({CODE: _cache_entry(disk_act)})

    def test_match_and_late(self, data_root):
        old = dict(base_day="2026-10-08", base_nav="1.0934")
        self._setup(_disk_act("2026-10-09", **old))
        h = Harness({CODE: _records("2026-10-09", **old)})
        h.clock.advance(5)
        h.fetch()                       # 首次看到这只基金:只做基线核对,不算落后(v1.15.5)
        c = h.counters()
        assert c["match_actual"] == 1 and c["baseline_actual"] == 1 and "late_actual" not in c
        assert "late_seconds_max" not in h.stream.stats()
        disk = _cache_entry(_disk_act())
        disk["actual_ts"] = h.clock.w
        _save_cache({CODE: disk})       # 周期先写了新净值(actual_ts 早于影子 seen_at)
        h.clock.advance(5)
        h.records[CODE] = _records()
        h.fetch()
        d = h.decisions("actual")[-1]
        assert d["status"] == "match" and "baseline" not in d
        c = h.counters()
        assert c["match_actual"] == 2 and c["late_actual"] == 1 and c["baseline_actual"] == 1
        stats = h.stream.stats()
        assert stats["late_seconds_max"] >= 5 and stats["late_seconds_p50"] >= 5
        assert h.stream.days()[d["day"]]["late"][0] == 1

    def test_match_not_late_when_shadow_first(self, data_root):
        self._setup(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"))
        h = Harness({CODE: _records()})
        h.fetch()
        assert h.decisions("actual")[0]["status"] == "pending"
        h.clock.advance(10)
        disk = _cache_entry(_disk_act())
        disk["actual_ts"] = h.clock.w
        _save_cache({CODE: disk})
        h.scan()
        assert h.decisions("actual")[0]["status"] == "match"
        assert "late_actual" not in h.counters()

    def test_mismatch(self, data_root):
        self._setup(_disk_act(nav="1.2000"))
        h = Harness({CODE: _records()})
        h.fetch()
        assert h.decisions("actual")[0]["status"] == "pending", "同日内容不同先等正式流程跟上(v1.15.5),不立刻判"
        h.clock.advance(osm.UNCONFIRMED_AFTER_SECONDS - 60)
        h.scan()
        assert h.decisions("actual")[0]["status"] == "pending"
        h.clock.advance(60)
        disk = _cache_entry(_disk_act(nav="1.2000"))
        disk["actual_ts"] = h.clock.w
        _save_cache({CODE: disk})       # 正式流程这期间重抓过,拿到的还是它那个值(v1.15.6:盘上那份仍在有效期内才判)
        h.scan()                        # 满 24 h 仍不一致:判 mismatch(不转 unconfirmed)
        assert h.decisions("actual")[0]["status"] == "mismatch"
        assert h.counters()["mismatch_actual"] == 1 and "unconfirmed_actual" not in h.counters()
        assert h.stream._mismatches[0]["disk"]["nav"] == "1.2000"

    def test_same_day_revision_seen_by_shadow_first_waits_for_the_cycle(self, data_root):
        self._setup(_disk_act())
        h = Harness({CODE: _records()})
        h.fetch()
        h.clock.advance(300)
        h.records[CODE] = _records(nav="1.1010", rate="0.59")
        h.fetch()                       # 影子先看到同日修订,盘上还是修订前的值
        revised = h.decisions("actual")[-1]
        assert revised["status"] == "pending" and "mismatch_actual" not in h.counters()
        h.clock.advance(600)
        self._setup(_disk_act(nav="1.1010", rate=0.59))     # 正式流程随后也看到
        h.scan()
        assert revised["status"] == "match" and "mismatch_actual" not in h.counters()

    def test_superseded(self, data_root):
        self._setup(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"))
        h = Harness({CODE: _records()})
        h.fetch()
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-13", base_day="2026-10-12", base_nav="1.1000"))})
        h.scan()
        assert h.decisions("actual")[0]["status"] == "superseded"
        assert h.counters()["superseded_actual"] == 1

    def test_missed(self, data_root, caplog):
        self._setup(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"))
        h = Harness({CODE: _records("2026-10-09", base_day="2026-10-08", base_nav="1.0934")})
        h.fetch()
        _save_cache({CODE: _cache_entry(_disk_act())})    # 周期写了影子从未见过的 10-12
        h.clock.advance(1)
        h.scan()                                          # 先被看到
        assert h.counters().get("missed_actual", 0) == 0, "影子还没机会抓,不能判 missed"
        h.clock.advance(1)
        with caplog.at_level(logging.WARNING, logger=osm.logger.name):
            h.fetch()                                     # 抓到的仍是 10-09
            assert h.counters().get("missed_actual", 0) == 0, "宽限期内:上游一次旧响应不算漏记"
            assert h.counters()["lag_fetches"] == 1
            h.clock.advance(GRACE)
            h.fetch()
            h.clock.advance(1)
            h.fetch()
        assert h.counters()["missed_actual"] == 1
        assert sum("missed" in r.getMessage() for r in caplog.records) == 1

    def test_unconfirmed_then_match(self, data_root):
        self._setup(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"))
        h = Harness({CODE: _records()})
        h.fetch()
        h.clock.advance(osm.UNCONFIRMED_AFTER_SECONDS + 1)
        h.scan()
        d = h.decisions("actual")[0]
        assert d["status"] == "unconfirmed"
        assert h.counters()["unconfirmed_actual"] == 1
        _save_cache({CODE: _cache_entry(_disk_act())})
        h.scan()
        assert d["status"] == "match"
        assert h.counters()["match_actual"] == 1
        # 单向:已 match 不会再被改
        _save_cache({CODE: _cache_entry(_disk_act(nav="1.3000"))})
        h.scan()
        assert d["status"] == "match"


class TestReconcileLedger:
    def _base(self):
        old = _disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934")
        _save_cache({CODE: _cache_entry(old)})
        ncl.observe_batch({CODE: old}, TODAY)
        ncl._reset_mem_cache()

    def test_mismatch(self, data_root):
        self._base()
        h = Harness({CODE: _records()})
        h.fetch()
        act, _ = monitor_mod.official_fetch.parse_official_records(_records(nav="1.2000", rate="9.64"))
        ncl.observe_batch({CODE: act}, TODAY)            # 周期看到的是另一笔
        h.scan()
        assert h.decisions("ledger")[0]["status"] == "mismatch"
        assert h.counters()["mismatch_ledger"] == 1
        assert h.counters()["ledger_resync"] >= 1

    def test_missed(self, data_root):
        self._base()
        h = Harness({CODE: _records("2026-10-09", base_day="2026-10-08", base_nav="1.0934")})
        h.fetch()
        assert h.decisions("ledger") == []
        act, _ = monitor_mod.official_fetch.parse_official_records(_records())
        ncl.observe_batch({CODE: act}, TODAY)
        h.clock.advance(1)
        h.scan()
        h.clock.advance(1)
        h.fetch()
        assert h.counters().get("missed_ledger", 0) == 0, "宽限期内不判"
        h.clock.advance(GRACE)
        h.fetch()
        assert h.counters()["missed_ledger"] == 1


class TestReconcileSettle:
    PENDING = {"sell_date": "2026-10-09", "sell_shares": "10", "old_cost": "1.0000", "old_shares": "100",
               "fee_rate": "0.005", "is_clear": False}

    def _setup(self):
        store = _store("alice", [_row(pending_sells=[dict(self.PENDING)])])
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"))})
        return store

    def _cycle_writes(self, store, nav):
        hist = {"type": "sell", "date": "2026-10-09", "shares": Decimal("10"), "nav": Decimal(nav),
                "pnl": Decimal("0.89"), "fee_rate": Decimal("0.005")}
        _store(store.username, [_row(shares=Decimal("100"), history=[hist])])

    def test_match(self, data_root):
        store = self._setup()
        h = Harness({CODE: _records()})
        h.fetch()
        self._cycle_writes(store, "1.0945")
        h.scan()
        assert h.decisions("settle")[0]["status"] == "match"
        assert h.counters()["match_settle"] == 1

    def test_cycle_first_still_predicted_from_snapshot(self, data_root):
        store = self._setup()
        h = Harness({CODE: _records("2026-10-08", base_day="2026-10-07", base_nav="1.0900")})
        h.fetch()                                         # 净值未追上 sell_date:只留下有 pending 的前态快照
        self._cycle_writes(store, "1.0945")               # 周期先结算
        h.records[CODE] = _records()
        h.clock.advance(1)
        h.fetch()
        assert h.decisions("settle")[0]["status"] == "match"
        assert h.counters().get("missed_settle", 0) == 0

    def test_mismatch(self, data_root):
        store = self._setup()
        h = Harness({CODE: _records()})
        h.fetch()
        self._cycle_writes(store, "1.0999")
        h.scan()
        assert h.decisions("settle")[0]["status"] == "mismatch"
        assert h.counters()["mismatch_settle"] == 1

    def test_missed(self, data_root):
        store = self._setup()
        h = Harness({CODE: _records("2026-10-08", base_day="2026-10-07", base_nav="1.0900")})
        h.fetch()                                         # 净值未追上:干跑不结算
        assert h.decisions("settle") == []
        self._cycle_writes(store, "1.0945")
        h.clock.advance(1)
        h.scan()
        h.clock.advance(1)
        h.fetch()
        assert h.counters().get("missed_settle", 0) == 0, "宽限期内不判"
        h.clock.advance(GRACE)
        h.fetch()
        assert h.counters()["missed_settle"] == 1


class TestReconcilePair:
    SLOT = {"20261012": {"rate": 0.4, "nav_date": "20261012", "source": "拟合"}}

    def _setup(self):
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"),
                                        pending_estimates=copy.deepcopy(self.SLOT))})

    def _cycle_pairs(self, est_raw, official):
        row = {"date": "2026-10-12", "est_raw": est_raw, "official": official,
               "diff": round(est_raw - official, 4), "source": "拟合"}
        _save_cache({CODE: _cache_entry(_disk_act(), error_history=[row])})

    def test_match(self, data_root):
        self._setup()
        h = Harness({CODE: _records()})
        h.fetch()
        self._cycle_pairs(0.4, 0.5)
        h.scan()
        assert h.decisions("pair")[0]["status"] == "match"
        assert h.counters()["match_pair"] == 1

    def test_mismatch(self, data_root):
        self._setup()
        h = Harness({CODE: _records()})
        h.fetch()
        self._cycle_pairs(0.3, 0.5)
        h.scan()
        assert h.decisions("pair")[0]["status"] == "mismatch"
        assert h.counters()["mismatch_pair"] == 1

    def test_unpredicted_is_not_mismatch(self, data_root):
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"))})
        h = Harness({CODE: _records("2026-10-09", base_day="2026-10-08", base_nav="1.0934")})
        h.fetch()
        row = {"date": "2026-10-12", "est_raw": 0.4, "official": 0.5, "diff": -0.1, "source": "拟合"}
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"),
                                        error_history=[row])})
        h.clock.advance(1)
        h.scan()
        h.clock.advance(1)
        h.fetch()
        assert "pair_unpredicted" not in h.counters(), "宽限期内不判"
        h.clock.advance(GRACE)
        h.fetch()
        c = h.counters()
        assert c["pair_unpredicted"] == 1
        assert not any(k.startswith("mismatch_") for k in c)
        note = h.stream._unpredicted[-1]
        assert (note["code"], note["date"], note["reason"]) == (CODE, "20261012", "lag_timeout"), "无预测留明细"
        assert h.stream.days()[osm._day_of(h.clock.w)]["codes"][CODE][osm._KIND_POS["pair"]] == "u"


# ── 资金表 memo / 令牌不足保留前态 / 告警去重隔离 ─────────────────────────────
class TestFundsTableMemo:
    def _count_loads(self, monkeypatch):
        calls = []
        real = UserStore.load_funds_table

        def counting(self):
            calls.append(self.username)
            return real(self)

        monkeypatch.setattr(UserStore, "load_funds_table", counting)
        return calls

    def test_same_identity_loads_once_and_change_reloads(self, data_root, monkeypatch):
        store = _store("alice", [_row(CODE)])
        _save_cache({CODE: _cache_entry(_disk_act())})
        calls = self._count_loads(monkeypatch)
        h = Harness({CODE: _records()})
        for _ in range(5):
            disk = h.stream._read_disk(CODE)
        assert calls == ["alice"], "同一文件身份只加载一次"
        assert disk.rows["alice"]["code"] == CODE
        _store("alice", [_row(CODE, shares=Decimal("200"))])     # 文件变了
        disk = h.stream._read_disk(CODE)
        assert calls == ["alice", "alice"]
        assert disk.rows["alice"]["shares"] == Decimal("200")
        assert store.funds_file.exists()

    def test_owner_added_and_removed(self, data_root, monkeypatch):
        import shutil
        _store("alice", [_row(CODE)])
        calls = self._count_loads(monkeypatch)
        h = Harness()
        assert [o for o, _t in h.stream._iter_tables()] == ["alice"]
        bob = _store("bob", [_row(CODE2)])
        assert [o for o, _t in h.stream._iter_tables()] == ["alice", "bob"]
        assert calls == ["alice", "bob"]
        shutil.rmtree(bob.root)
        assert [o for o, _t in h.stream._iter_tables()] == ["alice"]
        assert len(h.stream._tables_memo) == 1

    def test_full_scan_reads_tables_per_code_inside_lock(self, data_root, monkeypatch):
        _store("alice", [_row(CODE), _row(CODE2)])
        _save_cache({CODE: _cache_entry(_disk_act()), CODE2: _cache_entry(_disk_act())})
        h = Harness({CODE: _records(), CODE2: _records()}, codes=(CODE, CODE2))
        rounds = []
        real = osm.OfficialStream._iter_tables
        monkeypatch.setattr(osm.OfficialStream, "_iter_tables",
                            lambda self, failed=None: rounds.append((self._disk_lock.locked(), self._lock.locked()))
                            or real(self, failed))
        h.scan()
        assert rounds == [(True, False), (True, False)], "每只基金一次持 _disk_lock 读表(memo 命中只付 stat),读到即进 _lock 对账"

    def test_memo_does_not_write(self, data_root):
        _store("alice", [_row(CODE)])
        before = _data_fingerprint(data_root)
        h = Harness()
        h.stream._iter_tables()
        h.stream._iter_tables()
        assert _data_fingerprint(data_root) == before


def _sell(day, shares="10", submitted="2026-10-05T10:00:00+08:00"):
    return {"sell_date": day, "sell_shares": shares, "old_cost": "1.0000", "old_shares": "100",
            "fee_rate": "0.005", "is_clear": False, "submitted_at": submitted}


def _sell_hist(day, nav, shares="10"):
    return {"type": "sell", "date": day, "shares": Decimal(shares), "nav": Decimal(nav),
            "pnl": Decimal("0.89"), "fee_rate": Decimal("0.005")}


class _LedgerBucket:
    """记录每次取令牌的桶(与假抓取共用一条事件流,核「先扣令牌再出网」)。"""

    def __init__(self, tokens, log):
        self.tokens = tokens
        self.log = log

    def try_take(self, _now):
        if self.tokens >= 1:
            self.tokens -= 1
            self.log.append("token")
            return True
        return False


class _Calls(list):
    sessions: list


def _gap_fetcher(monkeypatch, log, values):
    """假 `get_settle_nav`:模拟一次 HTTP(先过 on_request 回调,拒绝即返回 None),按调用顺序返回 values
    (None = 取不到;取到的都是结算日当天的净值);真正发出的 HTTP 记一笔 fetch。返回实际发出请求的 (code, date) 列表。"""
    calls = _Calls()
    sessions = []

    def fake(code, settle_date, *, session=None, on_request=None):
        sessions.append(session)
        if on_request is not None and not on_request():
            return None
        calls.append((code, settle_date))
        log.append("fetch")
        value = values[min(len(calls) - 1, len(values) - 1)]
        return None if value is None else (settle_date, Decimal(value))

    monkeypatch.setattr(monitor_mod.FETCHER, "get_settle_nav", fake)
    calls.sessions = sessions
    return calls


def test_settle_snapshot_kept_when_token_unavailable(data_root, monkeypatch):
    """gap 取价令牌等不到时本次不干跑,但前态快照必须留着:周期随后先结算,下一次照样能预测到、对上账。"""
    monkeypatch.setattr(osm, "SETTLE_TOKEN_WAIT_SECONDS", 0.01)
    log = []
    _gap_fetcher(monkeypatch, log, ["1.0800"])
    store = _store("alice", [_row(pending_sells=[_sell("2026-10-06")])])
    _save_cache({CODE: _cache_entry(_disk_act("2026-10-05", base_day="2026-10-04", base_nav="1.0700"))})
    h = Harness({CODE: _records("2026-10-05", base_day="2026-10-04", base_nav="1.0700")})
    h.fetch()                                          # 净值未追上:不结算,只留前态快照
    assert "alice" in h.st().row_snapshots
    h.stream._bucket = _LedgerBucket(0, log)
    h.records[CODE] = _records()                       # 10-12 / base 10-09:与 sell_date 10-06 多日 gap
    h.fetch()                                          # 令牌不足:跳过干跑
    assert h.counters()["rps_limited"] == 1
    assert h.decisions("settle") == [] and "fetch" not in log
    assert "alice" in h.st().row_snapshots, "跳过干跑时前态快照不能丢"
    _store(store.username, [_row(history=[_sell_hist("2026-10-06", "1.0800")])])   # 周期先结算
    h.stream._bucket = osm._TokenBucket(1000.0, h.clock.m)
    h.clock.advance(1)
    h.fetch()
    assert h.decisions("settle")[0]["status"] == "match"
    assert h.counters().get("missed_settle", 0) == 0


class TestReviewFixes:
    """独立 Review first_full(b46ad613…c397ed4c)P1-1～P2-2 的复现与回归。"""

    # P1-1:决策被淘汰后,盘上仍在的事件不能再判 missed
    def test_compacted_ledger_decision_not_missed_later(self, data_root):
        TestReconcileLedger()._base()
        h = Harness({CODE: _records()})
        h.fetch()
        act, _ = monitor_mod.official_fetch.parse_official_records(_records())
        ncl.observe_batch({CODE: act}, TODAY)
        h.scan()
        assert h.counters()["match_ledger"] == 1
        with h.stream._lock:
            for d in h.stream._decisions:
                d["resolved_at"] = d["seen_at"] = h.clock.w - osm.MATCH_RETENTION_SECONDS - 10
            h.stream._compact(h.clock.w)
            assert not h.decisions("ledger"), "前提:ledger 决策已被淘汰"
        h.clock.advance(1)
        h.scan()
        h.clock.advance(1)
        h.fetch()
        h.clock.advance(1)
        h.fetch()
        assert h.counters().get("missed_ledger", 0) == 0

    def test_handled_marks_persist_and_restore(self, data_root):
        TestReconcileLedger()._base()
        h = Harness({CODE: _records()})
        h.fetch()
        marks = dict(h.st().handled_ledger)
        assert marks
        h.stream._persist(h.gen)
        data = json.loads(osm.shadow_file_path().read_text(encoding="utf-8"))
        assert set(data["codes"][CODE]["handled_ledger"]) == set(marks)
        h2 = Harness({CODE: _records()})
        with h2.stream._lock:
            h2.stream._install(h2.stream._load_file())
        assert set(h2.st().handled_ledger) == set(marks)

    def test_handled_marks_pruned_only_after_retention_and_gone(self, data_root):
        h = Harness()
        st = h.st()
        old = h.clock.w - osm.HANDLED_RETENTION_SECONDS - 1
        st.handled_ledger = {"gone-old": old, "gone-new": h.clock.w}
        st.pair_decided = {"20260101": old, "20261012": old}
        osm.OfficialStream._prune_handled(st, osm._DiskView(), [], [{"date": "2026-10-12"}], h.clock.w)
        assert set(st.handled_ledger) == {"gone-new"}
        assert set(st.pair_decided) == {"20261012"}, "盘上 history 还在的日期不剪"

    # P1-2:未完成的事项不记标识,之后条件满足照常出决策
    def test_buy_not_yet_settleable_then_next_day(self, data_root, monkeypatch):
        buy = {"buy_amount": "1000.00", "fee_rate": "0", "buy_date": "2026-10-12",
               "submitted_at": "2026-10-12T10:00:00+08:00"}
        _store("alice", [_row(pending_buys=[buy])])
        _save_cache({CODE: _cache_entry(_disk_act())})
        monkeypatch.setattr(monitor_mod, "today_bjt", lambda: datetime(2026, 10, 12).date())
        h = Harness({CODE: _records()})
        h.fetch()
        assert h.decisions("settle") == [], "当天(today <= buy_date)不能结算"
        monkeypatch.setattr(monitor_mod, "today_bjt", lambda: datetime(2026, 10, 13).date())
        h.clock.advance(1)
        h.fetch()                                     # 同一 act、同一 pending:次日照常干跑
        settle = h.decisions("settle")
        assert len(settle) == 1 and settle[0]["entries"][0]["nav"] == "1.1000"

    def test_exact_nav_missing_first_then_found(self, data_root, monkeypatch):
        log = []
        calls = _gap_fetcher(monkeypatch, log, [None, "1.0800"])
        _store("alice", [_row(pending_sells=[_sell("2026-10-06")])])
        _save_cache({CODE: _cache_entry(_disk_act())})
        h = Harness({CODE: _records()})
        h.fetch()
        assert h.decisions("settle") == [] and len(calls) == 1
        h.clock.advance(1)
        h.fetch()
        assert len(calls) == 2
        assert h.decisions("settle")[0]["entries"][0]["nav"] == "1.0800"

    # P1-3:两笔中第一笔被周期先结算、第二笔仍挂 → 第一笔仍能预测并 match
    def test_partial_cycle_settle_merges_snapshot(self, data_root, monkeypatch):
        first, second = _sell("2026-10-09", "10", "a"), _sell("2026-11-30", "20", "b")
        store = _store("alice", [_row(pending_sells=[first, second])])
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-08", base_day="2026-10-07", base_nav="1.0900"))})
        h = Harness({CODE: _records("2026-10-08", base_day="2026-10-07", base_nav="1.0900")})
        h.fetch()                                     # 都不能结算:留前态
        _store(store.username, [_row(pending_sells=[second], history=[_sell_hist("2026-10-09", "1.0945")])])
        h.records[CODE] = _records()
        h.clock.advance(1)
        h.fetch()
        settle = h.decisions("settle")
        assert len(settle) == 1 and settle[0]["entries"][0]["date"] == "2026-10-09"
        assert settle[0]["status"] == "match"
        assert h.counters().get("missed_settle", 0) == 0
        snap = h.st().row_snapshots["alice"]
        assert [e["sell_date"] for e in snap["pending_sells"]] == ["2026-11-30"], "已预测的消失项从快照剔除"

    # P1-4:逐笔身份 + 基线之后新增
    def test_old_identical_history_does_not_match_pending(self, data_root):
        old = _sell_hist("2026-10-09", "1.0945")
        _store("alice", [_row(pending_sells=[_sell("2026-10-09")], history=[old])])
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"))})
        h = Harness({CODE: _records()})
        h.fetch()
        h.scan()
        d = h.decisions("settle")[0]
        assert d["status"] == "pending", "pending 仍挂着,旧的同型同日同价行不能让它 match"
        assert d["entries"][0]["base_first"] == 1

    def test_same_day_two_orders_only_one_settled(self, data_root):
        a, b = _sell("2026-10-09", "10", "a"), _sell("2026-10-09", "20", "b")
        store = _store("alice", [_row(pending_sells=[a, b])])
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"))})
        h = Harness({CODE: _records()})
        h.fetch()
        settle = sorted(h.decisions("settle"), key=lambda d: d["entries"][0]["shares"])
        assert len(settle) == 2
        _store(store.username, [_row(pending_sells=[b], history=[_sell_hist("2026-10-09", "1.0945", "10")])])
        h.scan()
        assert [d["status"] for d in settle] == ["match", "pending"]
        assert h.counters()["match_settle"] == 1

    # P2-1:旧代持久化与新代启动交错,计数不回退
    def test_old_generation_persist_cannot_overwrite_new(self, data_root, monkeypatch):
        stream = osm.OfficialStream(fetch_raw=lambda code: _records())
        assert stream.start() is True
        old_gen = stream._generation
        with stream._lock:
            stream._counters["fetch_attempts"] = 5
            stream._dirty = True
        release = threading.Event()
        entered = threading.Event()
        real_save = config.save_json_file
        writes = []

        def slow_save(path, data, **kw):
            writes.append(data["counters"].get("fetch_attempts"))
            if len(writes) == 1:
                entered.set()
                release.wait(5)
            return real_save(path, data, **kw)

        monkeypatch.setattr(config, "save_json_file", slow_save)
        t_persist = threading.Thread(target=stream._persist, args=(old_gen,))
        t_persist.start()
        assert entered.wait(3)
        with stream._lock:
            stream._counters["fetch_attempts"] = 7     # 旧代在写盘期间又前进了
        t_stop = threading.Thread(target=stream.stop, kwargs={"timeout": 3.0})
        t_start = threading.Thread(target=stream.start)
        t_stop.start()
        time.sleep(0.1)
        t_start.start()
        time.sleep(0.2)
        assert t_stop.is_alive() and t_start.is_alive(), "旧代写盘没完成前,stop / start 都必须等"
        release.set()
        for t in (t_persist, t_stop, t_start):
            t.join(5)
        try:
            assert stream._generation is not old_gen
            assert writes[:2] == [5, 7], "stop 的最终写盘在旧写入之后"
            assert stream._counters["fetch_attempts"] >= 7, "新一代读入的计数不得回退"
        finally:
            stream.stop(timeout=3.0)
        assert json.loads(osm.shadow_file_path().read_text(encoding="utf-8"))["counters"]["fetch_attempts"] >= 7

    # P2-2 / R2 P2-A:gap 取价每次 HTTP 之前扣 1 枚令牌、同步出网
    def test_gap_prices_take_one_token_per_http(self, data_root, monkeypatch):
        log = []
        calls = _gap_fetcher(monkeypatch, log, ["1.0800"])
        pend = [_sell("2026-10-06", "10", "a"), _sell("2026-10-07", "11", "b"), _sell("2026-10-08", "12", "c")]
        _store("alice", [_row(pending_sells=pend)])
        _save_cache({CODE: _cache_entry(_disk_act())})
        h = Harness({CODE: _records()})
        h.stream._bucket = _LedgerBucket(100, log)
        h.fetch()
        assert len(calls) == 3
        assert all(sess is osm._shadow_session() for sess in calls.sessions), "影子必须走专用无重试会话"
        assert log == ["token", "fetch"] * 3
        assert len(h.decisions("settle")) == 3

    def test_gap_tokens_enough_for_one_request_only(self, data_root, monkeypatch):
        monkeypatch.setattr(osm, "SETTLE_TOKEN_WAIT_SECONDS", 0.01)
        log = []
        calls = _gap_fetcher(monkeypatch, log, ["1.0800"])
        pend = [_sell("2026-10-06", "10", "a"), _sell("2026-10-07", "11", "b")]
        _store("alice", [_row(pending_sells=pend)])
        _save_cache({CODE: _cache_entry(_disk_act())})
        h = Harness({CODE: _records()})
        h.stream._bucket = _LedgerBucket(1, log)
        h.fetch()
        assert len(calls) == 1, "令牌只够一次 HTTP:第二项的请求一次都不发"
        assert len(h.decisions("settle")) == 1, "取到价的那笔照常干跑出决策,没取到价的保留重试(R11 P2-5)"
        assert h.counters()["rps_limited"] == 1
        assert "alice" in h.st().row_snapshots


def test_pair_label_reject_dedupe_isolated_from_cycle_engine(data_root):
    """干跑配对撞上「不作学习标签」:只记在 `_ShadowEngine` 自己的去重表,周期引擎的类级表不变。"""
    _save_cache({CODE: _cache_entry(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"),
                                    pending_estimates=copy.deepcopy(TestReconcilePair.SLOT))})
    parent_before = copy.deepcopy(monitor_mod.LiveMonitorEngine._official_reject_logged)
    assert osm._ShadowEngine._official_reject_logged is not monitor_mod.LiveMonitorEngine._official_reject_logged
    h = Harness({CODE: _records(rate="3.00")})        # 涨幅与净值差不符 → 标签被拒
    h.fetch()
    assert monitor_mod.LiveMonitorEngine._official_reject_logged == parent_before
    shadow_seen = osm._ShadowEngine._official_reject_logged.get(CODE, set())
    assert any(day == "20261012" for day, _rule in shadow_seen)
    pair = h.decisions("pair")[0]
    assert pair["rows"] == [] and pair["popped"] == ["20261012"]


# ── Review R2(fix_incremental,c397ed4c…bb478b14)P1-A～P2-A ─────────────────────
class TestReviewR2:
    # P1-A:重试不推进流水基线
    def test_retry_keeps_first_seen_baseline(self, data_root, monkeypatch):
        monkeypatch.setattr(osm, "SETTLE_TOKEN_WAIT_SECONDS", 0.01)
        log = []
        _gap_fetcher(monkeypatch, log, ["1.0800"])
        store = _store("alice", [_row(pending_sells=[_sell("2026-10-06")])])
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-05", base_day="2026-10-04", base_nav="1.0700"))})
        h = Harness({CODE: _records("2026-10-05", base_day="2026-10-04", base_nav="1.0700")})
        h.fetch()                                      # 首次见到:基线 0
        _store(store.username, [_row(history=[_sell_hist("2026-10-06", "1.0800")])])   # 周期先结算
        h.stream._bucket = _LedgerBucket(0, log)
        h.records[CODE] = _records()
        h.clock.advance(1)
        h.fetch()                                      # 第一次令牌不足
        assert h.decisions("settle") == []
        h.stream._bucket = osm._TokenBucket(1000.0, h.clock.m)
        h.clock.advance(1)
        h.fetch()                                      # 第二次干跑:快照里已含周期那行,基线仍是首次的 0
        d = h.decisions("settle")[0]
        assert d["entries"][0]["base_first"] == 0, "基线来自首次见到时,不是重试时已含周期新行的流水"
        assert d["status"] == "match"

    # P1-B:一条新增流水不能让两笔同日同量订单同时 match
    def test_one_new_history_row_claims_only_one_order(self, data_root):
        a, b = _sell("2026-10-09", "10", "a"), _sell("2026-10-09", "10", "b")
        store = _store("alice", [_row(pending_sells=[a, b])])
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"))})
        h = Harness({CODE: _records()})
        h.fetch()
        settle = h.decisions("settle")
        assert len(settle) == 2
        assert [d["entries"][0]["base_first"] for d in settle] == [0, 0]
        _store(store.username, [_row(history=[_sell_hist("2026-10-09", "1.0945", "10")])])  # 两笔都消失、只一条流水
        h.scan()
        statuses = sorted(d["status"] for d in settle)
        assert statuses == ["match", "mismatch"]
        assert h.counters()["match_settle"] == 1

    # P1-C:同身份多笔按数量处理
    def _two_identical(self):
        legacy = {"sell_date": "2026-10-09", "sell_shares": "10", "old_cost": "1.0000", "old_shares": "100",
                  "fee_rate": "0.005", "is_clear": False}
        store = _store("alice", [_row(pending_sells=[dict(legacy), dict(legacy)])])
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"))})
        return store

    def test_identical_orders_two_decisions_partial_then_all(self, data_root):
        store = self._two_identical()
        h = Harness({CODE: _records()})
        h.fetch()
        settle = h.decisions("settle")
        assert len(settle) == 2
        assert sorted(d["entries"][0]["pending_after"] for d in settle) == [0, 1]
        assert len(h.st().handled_settle["alice|sell|20261009|10|"]) == 2
        one = _sell_hist("2026-10-09", "1.0945", "10")
        legacy_left = dict(store.load_funds_table().rows[0]["pending_sells"][0])
        _store(store.username, [_row(pending_sells=[legacy_left], history=[one])])   # 周期只结算一笔
        h.scan()
        assert sorted(d["status"] for d in settle) == ["match", "pending"]
        _store(store.username, [_row(history=[one, dict(one)])])                    # 都结算
        h.scan()
        assert [d["status"] for d in settle] == ["match", "match"]
        assert h.counters()["match_settle"] == 2

    def test_identical_orders_extra_vanished_is_missed(self, data_root):
        store = self._two_identical()
        h = Harness({CODE: _records("2026-10-08", base_day="2026-10-07", base_nav="1.0900")})
        h.fetch()                                      # 都不能结算
        with h.stream._lock:                           # 只预测到一笔(模拟另一笔影子没机会)
            h.st().handled_settle["alice|sell|20261009|10|"] = [h.clock.w]
            h.st().row_snapshots.clear()
        _store(store.username, [_row(history=[_sell_hist("2026-10-09", "1.0945", "10")] * 2)])
        h.clock.advance(1)
        h.scan()
        h.clock.advance(GRACE)
        h.fetch()
        assert h.counters()["missed_settle"] == 1

    # P2-A:影子会话不重试、每次 HTTP 扣 1 枚令牌
    def test_shadow_session_has_no_retries(self):
        adapter = osm._shadow_session().get_adapter("https://api.fund.eastmoney.com/f10/lsjz")
        assert adapter.max_retries.total == 0

    def test_each_http_takes_a_token_and_stops_when_short(self, data_root, monkeypatch):
        """真实 `get_settle_nav` + 本地假会话:前两次「结算日当天 0 条」(还要再看之后的窗口)、第三次 503、
        第四次才取到当天净值。无重试会话下每次 get 一次 HTTP,每次 HTTP 之前扣 1 枚;令牌不足即停,不再发任何请求。"""
        monkeypatch.setattr(osm, "SETTLE_TOKEN_WAIT_SECONDS", 0.01)

        class Resp:
            def __init__(self, status, payload):
                self.status_code = status
                self.headers = {}
                self.content = json.dumps(payload).encode()

            def json(self):
                return json.loads(self.content)

        class FakeSession:
            def __init__(self):
                self.gets = 0

            def get(self, url, params=None, headers=None, timeout=None, allow_redirects=True):
                assert allow_redirects is False, "影子取价不得跟随重定向"
                self.gets += 1
                log.append("http")
                if self.gets <= 2:
                    return Resp(200, {"Data": {"LSJZList": []}, "TotalCount": 0})
                if self.gets == 3:
                    return Resp(503, {})
                return Resp(200, {"Data": {"LSJZList": [{"FSRQ": "2026-10-06", "LJJZ": "1.08", "DWJZ": "1.08"}]},
                                  "TotalCount": 1})

        log = []
        fake = FakeSession()
        monkeypatch.setattr(osm, "_shadow_session", lambda: fake)
        _store("alice", [_row(pending_sells=[_sell("2026-10-06")])])
        _save_cache({CODE: _cache_entry(_disk_act())})
        h = Harness({CODE: _records()})
        h.stream._bucket = _LedgerBucket(1, log)
        h.fetch()                                      # 当天 0 条 → 看之后的窗口要令牌时已不足:停,不再发请求
        assert fake.gets == 1 and log == ["token", "http"]
        assert h.decisions("settle") == [] and h.counters()["rps_limited"] == 1
        h.stream._bucket = _LedgerBucket(100, log)
        h.clock.advance(1)
        h.fetch()                                      # 第 2 次当天 0 条、第 3 次窗口 503(各一次 HTTP,不重试)
        assert fake.gets == 3 and h.decisions("settle") == []
        h.clock.advance(1)
        h.fetch()                                      # 第 4 次成功
        assert fake.gets == 4
        assert log.count("token") == log.count("http") == 4
        assert h.decisions("settle")[0]["entries"][0]["nav"] == "1.0800"


# ── Review R3(fix_incremental,bb478b14…1f21f4ae)P1-1 / P1-2 ───────────────────
class TestReviewR3:
    LEGACY = {"sell_date": "2026-10-09", "sell_shares": "10", "old_cost": "1.0000", "old_shares": "100",
              "fee_rate": "0.005", "is_clear": False}

    def _broken(self):
        bad = dict(self.LEGACY)
        del bad["old_cost"]                         # 缺 old_cost:结算异常、留在队列里重试
        return bad

    def _hist(self, n=1):
        return [_sell_hist("2026-10-09", "1.0945", "10") for _ in range(n)]

    # P1-1:累计预测数不能挡住同身份里后来补齐的那一笔
    def test_same_identity_second_order_after_fix(self, data_root):
        store = _store("alice", [_row(pending_sells=[dict(self.LEGACY), self._broken()])])
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"))})
        h = Harness({CODE: _records()})
        h.fetch()
        assert len(h.decisions("settle")) == 1          # 第一笔预测到;第二笔缺字段暂留
        left = store.load_funds_table().rows[0]["pending_sells"]
        _store(store.username, [_row(pending_sells=[dict(left[-1])], history=self._hist())])  # 周期移除成功的那笔
        h.clock.advance(1)
        h.fetch()
        assert len(h.decisions("settle")) == 1, "缺字段那笔仍不能结算"
        _store(store.username, [_row(pending_sells=[dict(self.LEGACY)], history=self._hist())])  # 补齐字段
        h.clock.advance(1)
        h.fetch()
        settle = h.decisions("settle")
        assert len(settle) == 2, "补齐后的第二笔必须出决策"
        assert h.st().settle_active.get("alice|sell|20261009|10|") == 1, "active 只计队列里已预测、尚未消失的笔数"
        _store(store.username, [_row(history=self._hist(2))])
        h.scan()
        assert [d["status"] for d in settle] == ["match", "match"]
        assert h.counters().get("missed_settle", 0) == 0

    def test_three_identical_settled_one_at_a_time(self, data_root):
        store = _store("alice", [_row(pending_sells=[dict(self.LEGACY), self._broken(), self._broken()])])
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"))})
        h = Harness({CODE: _records()})
        h.fetch()
        for step in (1, 2):
            # 周期结算掉一笔(成功的那笔消失、流水 +1);用户补齐下一笔
            queue = [dict(self.LEGACY)] + [self._broken() for _ in range(2 - step)]
            _store(store.username, [_row(pending_sells=queue, history=self._hist(step))])
            h.clock.advance(1)
            h.fetch()
            assert len(h.decisions("settle")) == step + 1
        _store(store.username, [_row(history=self._hist(3))])
        h.scan()
        settle = h.decisions("settle")
        assert [d["status"] for d in settle] == ["match", "match", "match"]
        assert len(h.st().handled_settle["alice|sell|20261009|10|"]) == 3
        assert h.counters().get("missed_settle", 0) == 0 and h.counters().get("mismatch_settle", 0) == 0

    # P1-2:未产生流水的旧决策不占名额
    def test_cancelled_order_does_not_hold_slot(self, data_root):
        a, b = _sell("2026-10-09", "10", "a"), _sell("2026-10-09", "10", "b")
        store = _store("alice", [_row(pending_sells=[a])])
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"))})
        h = Harness({CODE: _records()})
        h.fetch()
        _store(store.username, [_row()])                # 第一笔撤单:消失、无流水
        h.scan()
        first = h.decisions("settle")[0]
        assert first["status"] == "mismatch" and first["reason"] == "pending_gone_without_history"
        _store(store.username, [_row(pending_sells=[b])])
        h.clock.advance(1)
        h.fetch()
        second = h.decisions("settle")[1]
        _store(store.username, [_row(history=[_sell_hist("2026-10-09", "1.0945", "10")])])
        h.scan()
        assert second["status"] == "match", "只有一条真实流水,也该匹配给第二笔"

    def test_compacted_match_still_holds_its_slot(self, data_root):
        a, b = _sell("2026-10-09", "10", "a"), _sell("2026-10-09", "10", "b")
        store = _store("alice", [_row(pending_sells=[a, b])])
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"))})
        h = Harness({CODE: _records()})
        h.fetch()
        first, second = h.decisions("settle")
        _store(store.username, [_row(pending_sells=[b], history=[_sell_hist("2026-10-09", "1.0945", "10")])])
        h.scan()
        assert first["status"] == "match" and second["status"] == "pending"
        h.stream._persist(h.gen)
        h2 = Harness({CODE: _records()})               # 重启 + 决策淘汰:名额靠落盘的 matched_at 兜住
        with h2.stream._lock:
            h2.stream._install(h2.stream._load_file())
            h2.stream._decisions = [d for d in h2.stream._decisions if d["id"] != first["id"]]
        _store(store.username, [_row(history=[_sell_hist("2026-10-09", "1.0945", "10")])])  # 第二笔消失、没有新流水
        h2.scan()
        second2 = next(d for d in h2.decisions("settle") if d["id"] == second["id"])
        assert second2["status"] == "mismatch", "第一条流水已被第一笔认领,第二笔不能误 match"


class TestReviewR4:
    """R4:① 全量扫描不得先删 settle_active(下次抓取会重复预测已结算订单);② 认领按 history 下标,基线内的流水不再被重复扣除。"""

    HIST = ("2026-10-09", "1.0945", "10")

    def _setup(self, pending):
        store = _store("alice", [_row(pending_sells=list(pending))])
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"))})
        return store, Harness({CODE: _records()})

    # P1-1:周期结算后先来一次全量扫描(match),再抓取不得把同一笔再预测一次
    def test_scan_after_cycle_settle_does_not_repredict(self, data_root):
        store, h = self._setup([_sell("2026-10-09", "10", "a")])
        h.fetch()
        assert len(h.decisions("settle")) == 1
        _store(store.username, [_row(history=[_sell_hist(*self.HIST)])])     # 周期结算:pending 消失、流水 +1
        h.scan()                                                              # 先扫描(不是抓取)
        assert h.decisions("settle")[0]["status"] == "match"
        h.clock.advance(1)
        h.fetch()
        settle = h.decisions("settle")
        assert len(settle) == 1, "扫描后再抓取不得把已结算的那笔再预测一次"
        assert h.counters().get("mismatch_settle", 0) == 0
        assert h.st().settle_active == {}, "消失后 active 由抓取时的记账抵扣清零"

    # P1-2:B 的基线里已含 A 的流水,A 在同一轮扫描 match;B 结算后两笔都该 match
    def test_baseline_row_not_double_counted_by_claims(self, data_root):
        a, b = _sell("2026-10-09", "10", "a"), _sell("2026-10-09", "10", "b")
        store, h = self._setup([a])
        h.fetch()                                                             # A 预测
        _store(store.username, [_row(pending_sells=[b], history=[_sell_hist(*self.HIST)])])  # 周期结算 A,用户录入 B
        h.scan()                                                              # B 首见基线含 A 的流水;A 同轮 match
        assert h.decisions("settle")[0]["status"] == "match"
        h.clock.advance(1)
        h.fetch()                                                             # B 预测
        assert len(h.decisions("settle")) == 2
        _store(store.username, [_row(history=[_sell_hist(*self.HIST), _sell_hist(*self.HIST)])])  # 周期结算 B
        h.scan()
        assert [d["status"] for d in h.decisions("settle")] == ["match", "match"], \
            "A 的流水已在 B 的基线里,不能再被当成 B 之后被认领的名额"
        claims = h.st().settle_claims
        assert len(claims) == 1 and len(next(iter(claims.values()))) == 2


class TestReviewR5:
    """R5:① 重启后基线 len 必须装回(否则基线内旧流水被当成新结算);② 认领按流水内容多重集,删行移位后不会被再次认领。"""

    def _setup(self, pending, history=()):
        store = _store("alice", [_row(pending_sells=list(pending), history=list(history))])
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"))})
        return store, Harness({CODE: _records()})

    # P1:已有同键旧流水、尚未生成决策时重启 → 装回的基线必须带 len,旧流水不能支撑 match
    def test_restart_restores_baseline_len(self, data_root):
        broken = dict(TestReviewR3.LEGACY)
        del broken["old_cost"]                                   # 缺字段:首次抓取只记基线、不出决策
        old_row = _sell_hist("2026-10-09", "1.0945", "10")
        store, h = self._setup([broken], history=[old_row])
        h.fetch()
        assert h.decisions("settle") == []
        key = "alice|sell|20261009|10|"
        assert h.st().settle_baselines[key]["day"] == 1
        h.stream._persist(h.gen)
        h2 = Harness({CODE: _records()})                         # 重启
        with h2.stream._lock:
            h2.stream._install(h2.stream._load_file())
        assert h2.st().settle_baselines[key].get("day") == 1, "重启必须装回基线里的流水数"
        _store(store.username, [_row(pending_sells=[dict(TestReviewR3.LEGACY)], history=[old_row])])  # 补齐字段
        h2.clock.advance(1)
        h2.fetch()
        d = h2.decisions("settle")[0]
        assert d["entries"][0]["base_first"] == 1
        _store(store.username, [_row(history=[old_row])])        # 消失、没有新增流水
        h2.scan()
        assert d["status"] == "mismatch", "基线内的旧流水不能被当成这笔的结算"

    # P2:已认领的流水因前面无关行被删而移位 → 不能被另一笔再次认领
    def test_deleted_prefix_row_cannot_be_reclaimed(self, data_root):
        a, b = _sell("2026-10-09", "10", "a"), _sell("2026-10-09", "10", "b")
        store, h = self._setup([a, b])
        h.fetch()
        da, db = h.decisions("settle")
        unrelated = {"type": "buy", "date": "2026-10-09", "shares": Decimal("5"), "nav": Decimal("1.0945")}
        a_row = _sell_hist("2026-10-09", "1.0945", "10")
        _store(store.username, [_row(pending_sells=[b], history=[unrelated, a_row])])  # 先多一条无关买入,再结算 A
        h.scan()
        assert da["status"] == "match" and db["status"] == "pending"
        _store(store.username, [_row(history=[a_row])])          # 删掉无关行:A 的流水移到下标 0;B 消失、无新流水
        h.scan()
        assert db["status"] == "mismatch", "A 的流水已被认领,移位后不能再支撑 B 的 match"
        assert h.counters().get("match_settle", 0) == 1


class TestReviewR6:
    """R6 P2:已认领的流水被改了字段(签名变了)不能被当成新流水再次认领;认领的行彻底找不到时隔离本次对账。"""

    def _setup(self, pending):
        store = _store("alice", [_row(pending_sells=list(pending))])
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"))})
        return store, Harness({CODE: _records()})

    def test_edited_claimed_row_is_not_reclaimed(self, data_root):
        a, b = _sell("2026-10-09", "10", "a"), _sell("2026-10-09", "10", "b")
        store, h = self._setup([a, b])
        h.fetch()
        da, db = h.decisions("settle")
        a_row = _sell_hist("2026-10-09", "1.0945", "10")
        _store(store.username, [_row(pending_sells=[b], history=[a_row])])     # 周期结算 A
        h.scan()
        assert da["status"] == "match" and db["status"] == "pending"
        edited = dict(a_row, pnl=Decimal("0.90"))                                # 用户改了 A 流水的 pnl(键不变)
        _store(store.username, [_row(history=[edited])])                        # B 消失、没有新增流水
        h.scan()
        assert db["status"] == "mismatch", "改过字段的 A 流水不能支撑 B 的 match"
        assert h.counters().get("match_settle", 0) == 1

    def test_lost_claimed_row_isolates_reconcile(self, data_root):
        a, b = _sell("2026-10-09", "10", "a"), _sell("2026-10-09", "10", "b")
        store, h = self._setup([a, b])
        h.fetch()
        da, db = h.decisions("settle")
        _store(store.username, [_row(pending_sells=[b], history=[_sell_hist("2026-10-09", "1.0945", "10")])])
        h.scan()
        assert da["status"] == "match"
        _store(store.username, [_row(history=[])])                              # A 的流水被整行删掉;B 消失、无新流水
        h.scan()
        assert db["status"] == "mismatch" and db["reason"] == "history_edited"
        assert h.st().settle_claims == {}, "失效的认领已清掉,不会再影响之后的对账"


class TestReviewR7:
    """R7:流水按内容多重集对账(与顺序无关);以前见过的流水不见了(删行 / 改字段)→ 该账户该基金整体隔离、认领作废、基线重建。"""

    HIST = ("2026-10-09", "1.0945", "10")

    def _setup(self, pending):
        store = _store("alice", [_row(pending_sells=list(pending))])
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"))})
        return store, Harness({CODE: _records()})

    # P2-1:删掉无关行后,两条已认领流水不能变成三次 match
    def test_deleting_unrelated_row_isolates_instead_of_triple_match(self, data_root):
        a, b, c = (_sell("2026-10-09", "10", x) for x in "abc")
        store, h = self._setup([a, b, c])
        h.fetch()
        da, db, dc = h.decisions("settle")
        unrelated = {"type": "buy", "date": "2026-10-09", "shares": Decimal("5"), "nav": Decimal("1.0945")}
        r1 = _sell_hist(*self.HIST)
        r2 = dict(_sell_hist(*self.HIST), pnl=Decimal("0.88"))          # 同键不同内容的第二条
        _store(store.username, [_row(pending_sells=[c], history=[unrelated, r1, r2])])
        h.scan()
        assert [d["status"] for d in (da, db, dc)] == ["match", "match", "pending"]
        _store(store.username, [_row(history=[r1, r2])])                     # 删掉无关行;C 消失、无新流水
        h.scan()
        assert dc["status"] == "mismatch" and dc["reason"] == "history_edited"
        assert h.counters().get("match_settle", 0) == 2 and h.counters().get("isolated_settle", 0) == 1

    # P2-2:改份额跨匹配分组也不能再认领
    def test_editing_shares_cannot_be_reclaimed_across_key(self, data_root):
        a, b = _sell("2026-10-09", "10", "a"), _sell("2026-10-09", "20", "b")
        store, h = self._setup([a, b])
        h.fetch()
        da, db = h.decisions("settle")
        a_row = _sell_hist(*self.HIST)
        _store(store.username, [_row(pending_sells=[b], history=[a_row])])
        h.scan()
        assert da["status"] == "match"
        _store(store.username, [_row(history=[dict(a_row, shares=Decimal("20"))])])   # A 流水改成 20 份;B 消失无新流水
        h.scan()
        assert db["status"] == "mismatch" and db["reason"] == "history_edited"
        assert h.counters().get("match_settle", 0) == 1

    # P2-3:unconfirmed 的决策也要被隔离,且认领清空后不能在下一轮误判成功
    def test_unconfirmed_decision_is_isolated_too(self, data_root):
        a, b = _sell("2026-10-09", "10", "a"), _sell("2026-10-09", "10", "b")
        store, h = self._setup([a, b])
        h.fetch()
        da, db = h.decisions("settle")
        a_row = _sell_hist(*self.HIST)
        _store(store.username, [_row(pending_sells=[b], history=[a_row])])
        h.scan()
        assert da["status"] == "match"
        h.clock.advance(osm.UNCONFIRMED_AFTER_SECONDS + 1)
        h.scan()
        assert db["status"] == "unconfirmed"
        _store(store.username, [_row(history=[dict(a_row, pnl=Decimal("0.90"))])])   # 改 A 流水;B 消失无新流水
        h.scan()
        assert db["status"] == "mismatch" and db["reason"] == "history_edited"
        assert h.st().settle_claims == {}
        h.scan()                                                                      # 再来一轮也不会翻成 match
        assert db["status"] == "mismatch"

    # 只是重排顺序不算改动(磁盘流水只追加,UI 的日期倒序只是读侧投影;即便被重排也不隔离,照常对账)
    def test_reordering_history_is_not_an_edit(self, data_root):
        a, b = _sell("2026-10-09", "10", "a"), _sell("2026-10-09", "10", "b")
        store, h = self._setup([a, b])
        h.fetch()
        da, db = h.decisions("settle")
        older = {"type": "buy", "date": "2026-09-01", "shares": Decimal("5"), "nav": Decimal("1.0000")}
        a_row = _sell_hist(*self.HIST)
        _store(store.username, [_row(pending_sells=[b], history=[older, a_row])])
        h.scan()
        assert da["status"] == "match"
        b_row = dict(a_row, pnl=Decimal("0.91"))
        _store(store.username, [_row(history=[b_row, a_row, older])])                 # 重排成日期倒序 + B 的新流水
        h.scan()
        assert db["status"] == "match"
        assert h.counters().get("isolated_settle", 0) == 0 and h.counters().get("mismatch_settle", 0) == 0


class TestReviewR8:
    """R8:① 逐笔序号不能覆盖对账轮次;② 认领占序号、与基线不重复扣;③(原「过期盘面不推进对账」:R15 读盘串行化后该情形不存在,用例删除);④ 隔离清快照与旧基线;⑤ 身份复用时重建基线。"""

    LEGACY = TestReviewR3.LEGACY

    def _cache(self):
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"))})

    # P1-1
    def test_pass_seq_not_shadowed_by_item_index(self, data_root):
        _store("alice", [_row(pending_sells=[dict(self.LEGACY) for _ in range(4)])])
        _store("bob", [_row(pending_sells=[dict(self.LEGACY)])])
        self._cache()
        h = Harness({CODE: _records()})
        h.fetch()
        assert len([d for d in h.decisions("settle") if d["owner"] == "alice"]) == 4
        bob_seq = h.st().settle_baselines["bob|sell|20261009|10|"]["seq"]
        assert bob_seq == h.st().settle_baselines["alice|sell|20261009|10|"]["seq"] == 1, \
            "两个账户的基线都用本次抓取的轮次号(锁内读盘前取的 1),不能被逐笔序号覆盖"

    # P1-2:A 未预测时周期先结算 A;B 的基线含 A 的流水;之后补回预测 A 并认领;B 正常结算 → 两笔都 match
    def test_late_claim_does_not_double_count_baseline_row(self, data_root):
        a_row = _sell_hist("2026-10-09", "1.0945", "10")
        broken = dict(self.LEGACY)
        del broken["old_cost"]
        store = _store("alice", [_row(pending_sells=[_sell("2026-10-09", "10", "a")])])
        self._cache()
        h = Harness({CODE: _records(day="2026-10-08", base_day="2026-10-07", base_nav="1.0934")})  # 净值未追上:A 不出决策
        h.fetch()
        assert h.decisions("settle") == []
        _store(store.username, [_row(pending_sells=[broken], history=[a_row])])          # 周期结算 A;用户录入 B(缺字段)
        h.scan()                                                                       # B 首见基线含 A 的流水
        assert h.st().settle_baselines["alice|sell|20261009|10|"]["full"] == {_hkey(a_row): 1}
        h.records[CODE] = _records()                                                   # 净值追上
        h.clock.advance(1)
        h.fetch()                                                                      # 补回 A → 预测并认领
        da = h.decisions("settle")[0]
        assert da["status"] == "match"
        _store(store.username, [_row(pending_sells=[dict(self.LEGACY)], history=[a_row])])  # B 补齐字段
        h.clock.advance(1)
        h.fetch()
        db = h.decisions("settle")[1]
        _store(store.username, [_row(history=[a_row, _sell_hist("2026-10-09", "1.0945", "10")])])  # 周期结算 B
        h.scan()
        assert [da["status"], db["status"]] == ["match", "match"]

    # P2-4:隔离必须一并清掉前态快照与已消失项的基线,隔离前的订单不得再进对账
    def test_isolation_clears_snapshot_and_stale_baselines(self, data_root):
        old_row = _sell_hist("2026-10-09", "1.0945", "10")
        store = _store("alice", [_row(pending_sells=[dict(self.LEGACY)], history=[old_row])])
        self._cache()
        h = Harness({CODE: _records(day="2026-10-08", base_day="2026-10-07", base_nav="1.0934")})  # 净值未到:B 无决策
        h.fetch()
        assert h.decisions("settle") == [] and h.st().row_snapshots
        _store(store.username, [_row(history=[dict(old_row, pnl=Decimal("0.90"))])])   # 改旧流水并撤掉 B
        h.scan()
        assert h.counters().get("isolated_settle", 0) == 1
        assert not h.st().row_snapshots.get("alice", {}).get("pending_sells") and h.st().settle_baselines == {}
        h.records[CODE] = _records()
        h.clock.advance(1)
        h.fetch()
        assert all(d["status"] == "missed" for d in h.decisions("settle")), "隔离前撤掉的 B 不能被补回并拿改过的旧流水当结算"
        assert h.counters().get("match_settle", 0) == 0

    # P2-5:同身份订单在停止跟踪后再次出现,必须按当前流水重建基线
    def test_reused_identity_gets_fresh_baseline(self, data_root):
        store = _store("alice", [_row(pending_sells=[dict(self.LEGACY)])])
        self._cache()
        h = Harness({CODE: _records()})
        h.fetch()
        da = h.decisions("settle")[0]
        a_row = _sell_hist("2026-10-09", "1.0945", "10")
        _store(store.username, [_row(history=[a_row])])
        h.scan()
        assert da["status"] == "match"
        h.scan()
        assert h.st().history_seen == {}                                                # 结案后下一轮停止跟踪
        _store(store.username, [_row(history=[dict(a_row, pnl=Decimal("0.90"))])])     # 停止跟踪期间改了 A 的流水
        h.scan()
        _store(store.username, [_row(pending_sells=[dict(self.LEGACY)], history=[dict(a_row, pnl=Decimal("0.90"))])])  # 同身份 B
        h.clock.advance(1)
        h.fetch()
        db = h.decisions("settle")[1]
        assert db["entries"][0]["base_first"] == 1, "B 首见时盘上已有一条同键流水,基线必须重建"
        _store(store.username, [_row(history=[dict(a_row, pnl=Decimal("0.90"))])])     # B 消失、无新流水
        h.scan()
        assert db["status"] == "mismatch"


def _hkey(row):
    return osm._hkey_str(osm._history_key(row))


class TestReviewR9:
    """R9(codex):② 读表前后身份不一致要重读;③ 重启后的抓取不能把恢复的状态当成不存活清掉;④ 隔离重预测不抬高累计预测数;
    ⑤ 停止跟踪时认领一并作废。(① 「晚返回的抓取」在 R15 读盘串行化后不存在,用例删除。)"""

    LEGACY = TestReviewR3.LEGACY
    A_ROW = ("2026-10-09", "1.0945", "10")

    def _cache(self):
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"))})

    # P1-2:读表前后文件身份不一致 → 重读到稳定为止,返回的身份必须对应返回的内容
    def test_iter_tables_rereads_until_identity_stable(self, data_root, monkeypatch):
        _store("alice", [_row()])
        self._cache()
        h = Harness({CODE: _records()})
        real = osm.config._funds_file_identity
        calls = []
        loads = []
        real_load = UserStore.load_funds_table
        monkeypatch.setattr(UserStore, "load_funds_table", lambda self: loads.append(self.username) or real_load(self))

        def flaky(path):
            ident = real(path)
            calls.append(ident)
            if len(calls) == 2:
                return (ident[0], ident[1], ident[2] - 1, ident[3], ident[4])   # 第一次加载的读前身份与读后不同
            return ident

        monkeypatch.setattr(osm.config, "_funds_file_identity", flaky)
        tables = h.stream._iter_tables()
        assert [o for o, _t in tables] == ["alice"]
        funds_file = UserStore("alice").funds_file
        assert loads == ["alice", "alice"], "第一次加载读前读后身份不一致必须重读一次"
        assert h.stream._tables_memo[str(funds_file)][0] == real(funds_file), "memo 登记的身份必须是与内容一致的那一次"

    # P1-3(R15 改写):重启后没有 row_snapshots,同内容重写文件再抓取,不得把恢复的 settle_active / 基线当成不存活清掉、也不重复预测
    def test_fetch_after_restart_keeps_active(self, data_root):
        key = "alice|sell|20261009|10|a"
        store = _store("alice", [_row(pending_sells=[_sell("2026-10-09", "10", "a")])])
        self._cache()
        h = Harness({CODE: _records()})
        h.fetch()
        h.stream._persist(h.gen)
        h2 = Harness({CODE: _records()})
        with h2.stream._lock:
            h2.stream._install(h2.stream._load_file())
        h2.scan()
        _store(store.username, [_row(pending_sells=[_sell("2026-10-09", "10", "a")])])   # 同内容重写:文件身份前进
        h2.scan()
        h2.clock.advance(1)
        h2.fetch()
        assert h2.st().settle_active.get(key) == 1 and key in h2.st().settle_baselines
        assert len(h2.decisions("settle")) == 1, "只有重启前装回的那条决策,仍挂着的订单不得再预测一次"
        _store(store.username, [_row(history=[_sell_hist(*self.A_ROW)])])
        h2.clock.advance(1)
        h2.fetch()
        settle = h2.decisions("settle")
        assert [d["status"] for d in settle] == ["match"], settle

    # P2-4:隔离后重预测不得把累计预测数抬高,否则之后真正的漏预测被抵掉
    def test_isolation_repredict_does_not_inflate_handled(self, data_root):
        old = {"type": "buy", "date": "2026-10-01", "shares": Decimal("5"), "nav": Decimal("1.0000")}
        key = "alice|sell|20261009|10|"
        store = _store("alice", [_row(pending_sells=[dict(self.LEGACY)], history=[old])])
        self._cache()
        h = Harness({CODE: _records()})
        h.fetch()
        assert len(h.st().handled_settle[key]) == 1
        _store(store.username, [_row(pending_sells=[dict(self.LEGACY)], history=[dict(old, nav=Decimal("1.0001"))])])  # 改旧流水
        h.scan()
        assert h.counters().get("isolated_settle", 0) == 1 and len(h.st().handled_settle.get(key, [])) == 0
        h.clock.advance(1)
        h.fetch()                                                                    # A 重新预测
        assert len(h.st().handled_settle[key]) == 1
        hist = [dict(old, nav=Decimal("1.0001")), _sell_hist(*self.A_ROW)]
        _store(store.username, [_row(history=hist)])                                          # 周期结算 A
        h.scan()
        _store(store.username, [_row(pending_sells=[dict(self.LEGACY)], history=hist)])   # 同身份 B 入队
        h.scan()
        _store(store.username, [_row(history=hist + [_sell_hist(*self.A_ROW)])])          # 周期结算 B(影子没预测过)
        h.scan()
        h.clock.advance(GRACE)
        h.fetch()
        assert h.counters().get("missed_settle", 0) == 1, "B 未被预测就结算,必须判一条 missed"

    # P2-5:停止跟踪时旧认领一并作废,之后删掉的旧流水不会让新流水被旧序号占住
    def test_claims_dropped_when_tracking_stops(self, data_root):
        store = _store("alice", [_row(pending_sells=[_sell("2026-10-09", "10", "a")])])
        self._cache()
        h = Harness({CODE: _records()})
        h.fetch()
        _store(store.username, [_row(history=[_sell_hist(*self.A_ROW)])])
        h.scan()
        assert h.decisions("settle")[0]["status"] == "match"
        h.scan()                                                                     # 结案后停止跟踪
        assert h.st().settle_claims == {}
        _store(store.username, [_row(history=[])])                                  # 停止跟踪期间删掉 A 的流水
        h.scan()
        _store(store.username, [_row(pending_sells=[_sell("2026-10-09", "10", "b")])])
        h.clock.advance(1)
        h.fetch()
        db = h.decisions("settle")[1]
        _store(store.username, [_row(history=[_sell_hist(*self.A_ROW)])])          # 周期结算 B
        h.scan()
        assert db["status"] == "match"


class TestReviewR10:
    """R10(codex):结算记账 + 干跑挪到锁内(与扫描串行);读取不稳定不当删行;读取不稳定的 owner 不判 missed;隔离只扣仍挂着的预测。"""

    LEGACY = TestReviewR3.LEGACY
    A_ROW = ("2026-10-09", "1.0945", "10")

    def _cache(self):
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"))})

    # P1-1①:抓取读盘前后扫描已记下 min_pending=0,抓取不得用过期的内存快照覆盖它、也不得漏掉同身份新单
    def test_scan_during_fetch_min_pending_not_overwritten(self, data_root):
        key = "alice|sell|20261009|10|"
        store = _store("alice", [_row(pending_sells=[dict(self.LEGACY)])])
        self._cache()
        h = Harness({CODE: _records()})
        h.fetch()
        assert h.st().min_pending[key] == 1
        a_row = _sell_hist(*self.A_ROW)
        real = h.stream._read_disk
        fired = []

        def during(code):
            if fired:                                   # 只在本次抓取锁外看盘那一眼触发;锁内读盘与内层扫描自己的读盘走原函数
                return real(code)
            fired.append(True)
            _store(store.username, [_row(history=[a_row])])                                   # 周期结算 A
            h.scan()
            _store(store.username, [_row(pending_sells=[dict(self.LEGACY)], history=[a_row])])  # 同身份 B 入队
            h.scan()
            return real(code)

        h.stream._read_disk = during
        try:
            h.clock.advance(1)
            h.fetch()
        finally:
            del h.stream._read_disk
        assert len(h.decisions("settle")) == 2, "扫描期间出现的同身份新单必须被预测"
        assert h.st().min_pending[key] == 1

    # P1-1②:扫描在抓取读盘后执行了隔离,抓取不得恢复隔离前的 active;仍挂着的订单按新基线重新预测
    def test_isolation_during_fetch_is_respected(self, data_root):
        key = "alice|sell|20261009|10|"
        old = {"type": "buy", "date": "2026-10-01", "shares": Decimal("5"), "nav": Decimal("1.0000")}
        store = _store("alice", [_row(pending_sells=[dict(self.LEGACY)], history=[old])])
        self._cache()
        h = Harness({CODE: _records()})
        h.fetch()
        real = h.stream._read_disk
        fired = []

        def during(code):
            if fired:
                return real(code)
            fired.append(True)
            _store(store.username, [_row(pending_sells=[dict(self.LEGACY)], history=[dict(old, nav=Decimal("1.0001"))])])
            h.scan()                                                                          # 隔离
            return real(code)

        h.stream._read_disk = during
        try:
            h.clock.advance(1)
            h.fetch()
        finally:
            del h.stream._read_disk
        assert h.counters().get("isolated_settle", 0) == 1
        assert [d["status"] for d in h.decisions("settle")] == ["mismatch", "pending"]
        assert h.st().settle_active.get(key) == 1

    # P1-2:读取不稳定(读前读后身份一直变)不是账户消失:快照 / active 原样保留,不重复预测,代码集合不删
    def test_unreadable_owner_is_not_treated_as_deleted(self, data_root, monkeypatch):
        key = "alice|sell|20261009|10|a"
        store = _store("alice", [_row(pending_sells=[_sell("2026-10-09", "10", "a")])])
        self._cache()
        h = Harness({CODE: _records()})
        h.fetch()
        real = osm.config._funds_file_identity
        counter = [0]

        def unstable(path):
            ident = real(path)
            counter[0] += 1
            return (ident[0], ident[1], ident[2] + counter[0], ident[3], ident[4])

        monkeypatch.setattr(osm.config, "_funds_file_identity", unstable)
        h.clock.advance(1)
        h.fetch()
        h.stream._refresh_codes(h.gen)
        monkeypatch.setattr(osm.config, "_funds_file_identity", real)
        assert h.counters().get("unreadable_rows_skipped", 0) == 1
        assert h.st().settle_active.get(key) == 1 and "alice" in h.st().row_snapshots
        assert CODE in h.stream._codes, "读取不稳定时不得删掉该账户的基金"
        _store(store.username, [_row(history=[_sell_hist(*self.A_ROW)])])
        h.clock.advance(1)
        h.fetch()
        assert [d["status"] for d in h.decisions("settle")] == ["match"]

    # P1-3(R15 改写为读取不稳定):本轮没读到的 owner 不得被判漏预测
    def test_unreadable_owner_is_not_judged_missed(self, data_root, monkeypatch):
        store = _store("alice", [_row(pending_sells=[_sell("2026-10-09", "10", "a")])])
        self._cache()
        h = Harness({CODE: _records(day="2026-10-08", base_day="2026-10-07", base_nav="1.0934")})  # 净值未到:无决策
        h.fetch()
        _store(store.username, [_row(history=[_sell_hist(*self.A_ROW)])])                    # 周期结算 A(影子尚未预测)
        h.scan()
        real = osm.config._funds_file_identity
        counter = [0]

        def unstable(path):
            ident = real(path)
            counter[0] += 1
            return ident if ident is None else (ident[0], ident[1], ident[2] + counter[0], ident[3], ident[4])

        monkeypatch.setattr(osm.config, "_funds_file_identity", unstable)
        h.clock.advance(1)
        h.fetch()                                                                             # alice 本轮读不到
        monkeypatch.setattr(osm.config, "_funds_file_identity", real)
        assert h.counters().get("unreadable_rows_skipped", 0) == 1 and h.counters().get("missed_settle", 0) == 0
        h.records[CODE] = _records()
        h.clock.advance(1)
        h.fetch()                                                                             # 补回 A → 预测 → match
        assert [d["status"] for d in h.decisions("settle")] == ["match"]
        assert h.counters().get("missed_settle", 0) == 0

    # P2-4:隔离只扣「仍挂着、要重新预测」的那部分预测数;已经结算的预测不扣
    def test_isolation_trims_only_still_pending(self, data_root):
        a, b = _sell("2026-10-09", "10", "a"), _sell("2026-10-09", "10", "b")
        old = {"type": "buy", "date": "2026-10-01", "shares": Decimal("5"), "nav": Decimal("1.0000")}
        store = _store("alice", [_row(pending_sells=[a, b], history=[old])])
        self._cache()
        h = Harness({CODE: _records()})
        h.fetch()
        a_row = _sell_hist(*self.A_ROW)
        _store(store.username, [_row(pending_sells=[b], history=[old, a_row])])              # 周期结算 A
        h.scan()
        assert h.decisions("settle")[0]["status"] == "match"
        _store(store.username, [_row(pending_sells=[b], history=[dict(old, nav=Decimal("1.0001")), a_row])])  # 改旧流水 → 隔离
        h.scan()
        assert len(h.st().handled_settle["alice|sell|20261009|10|a"]) == 1, "已结算的 A 的预测记录不能被扣掉"
        h.clock.advance(1)
        h.fetch()                                                                             # B 重新预测
        hist = [dict(old, nav=Decimal("1.0001")), a_row, dict(a_row, pnl=Decimal("0.91"))]
        _store(store.username, [_row(history=hist)])                                          # 周期结算 B
        h.scan()
        h.clock.advance(1)
        h.fetch()
        assert h.counters().get("missed_settle", 0) == 0


class TestReviewR11:
    """R11(codex):被剔除 owner 不推进决策也不剪认领;启动路径保护读取失败;损坏表算不可读;
    取价只为真正要干跑的项且允许部分;代码集合按账户保留。(「缺行视图也带版本」随 R15 读盘串行化删除。)"""

    A_ROW = ("2026-10-09", "1.0945", "10")

    def _cache(self):
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"))})

    # P1-1(R15 改写为读取不稳定):本轮没读到的 owner 的决策不得超时推进成 unconfirmed(否则之后真正的 mismatch 判不出来)
    def test_excluded_owner_decision_not_timed_out(self, data_root, monkeypatch):
        store = _store("alice", [_row(pending_sells=[_sell("2026-10-09", "10", "a")])])
        self._cache()
        h = Harness({CODE: _records()})
        h.fetch()
        d = h.decisions("settle")[0]
        real = osm.config._funds_file_identity
        counter = [0]

        def unstable(path):
            ident = real(path)
            counter[0] += 1
            return ident if ident is None else (ident[0], ident[1], ident[2] + counter[0], ident[3], ident[4])

        monkeypatch.setattr(osm.config, "_funds_file_identity", unstable)
        h.clock.advance(osm.UNCONFIRMED_AFTER_SECONDS + 1)
        h.fetch()                                                                          # alice 读不到 + 已超 24 h
        monkeypatch.setattr(osm.config, "_funds_file_identity", real)
        assert d["status"] == "pending", "本轮没看该 owner 的盘面,不能把它的决策推进成 unconfirmed"
        _store(store.username, [_row(history=[_sell_hist("2026-10-09", "1.2000", "10")])])   # 周期按错的净值结算
        h.scan()
        assert d["status"] == "mismatch"

    # P1-2:启动时某账户读取不稳定,不得把恢复的影子状态(该账户的基金)删掉
    def test_start_keeps_restored_state_when_owner_unreadable(self, data_root, monkeypatch):
        key = "alice|sell|20261009|10|a"
        _store("alice", [_row(pending_sells=[_sell("2026-10-09", "10", "a")])])
        self._cache()
        h = Harness({CODE: _records()})
        h.fetch()
        assert h.st().settle_active[key] == 1
        h.stream._persist(h.gen)
        real = osm.config._funds_file_identity
        counter = [0]

        def unstable(path):
            ident = real(path)
            counter[0] += 1
            return (ident[0], ident[1], ident[2] + counter[0], ident[3], ident[4])

        monkeypatch.setattr(osm.config, "_funds_file_identity", unstable)
        stream = osm.OfficialStream(fetch_raw=lambda code: _records())
        assert stream.start() is True
        try:
            assert CODE in stream._codes and stream._codes[CODE].settle_active.get(key) == 1
            assert stream.stats().get("codeset_unreadable") == 1
        finally:
            stream.stop(timeout=3.0)

    # P1-3:文件身份稳定但内容读不出来(损坏)→ 不可读,不是账户消失
    def test_corrupt_funds_file_is_unreadable(self, data_root):
        key = "alice|sell|20261009|10|a"
        store = _store("alice", [_row(pending_sells=[_sell("2026-10-09", "10", "a")])])
        self._cache()
        h = Harness({CODE: _records()})
        h.fetch()
        store.funds_file.write_text("{not json", encoding="utf-8")
        failed = set()
        h.stream._iter_tables(failed)
        assert failed == {"alice"}
        h.clock.advance(1)
        h.fetch()
        assert h.counters().get("unreadable_rows_skipped", 0) == 1 and h.st().settle_active.get(key) == 1
        h.stream._refresh_codes(h.gen)
        assert CODE in h.stream._codes

    # P2-5a:已预测且仍挂着的订单,后续抓取不再为它出网取价
    def test_prefetch_skips_already_predicted(self, data_root, monkeypatch):
        log = []
        calls = _gap_fetcher(monkeypatch, log, ["1.0800"])
        _store("alice", [_row(pending_sells=[_sell("2026-10-06", "10", "a")])])
        _save_cache({CODE: _cache_entry(_disk_act())})
        h = Harness({CODE: _records()})
        h.stream._bucket = _LedgerBucket(100, log)
        h.fetch()
        assert len(calls) == 1 and len(h.decisions("settle")) == 1
        for _ in range(2):
            h.clock.advance(1)
            h.fetch()
        assert len(calls) == 1, "已预测仍挂着的订单不该每次抓取都再取一次价"

    # P2-5b:某笔的取价拿不到令牌,不得连累同账户里不需要出网就能结算的新单
    def test_partial_navs_do_not_block_other_orders(self, data_root, monkeypatch):
        monkeypatch.setattr(osm, "SETTLE_TOKEN_WAIT_SECONDS", 0.01)
        log = []
        _gap_fetcher(monkeypatch, log, ["1.0800"])
        pend = [_sell("2026-10-06", "10", "a"), _sell("2026-10-09", "10", "b")]     # a 多日 gap;b 用 act.base_nav 即可
        _store("alice", [_row(pending_sells=pend)])
        self._cache()
        h = Harness({CODE: _records()})
        h.stream._bucket = _LedgerBucket(0, log)
        h.fetch()
        assert h.counters()["rps_limited"] == 1
        assert [d["entries"][0]["pid"] for d in h.decisions("settle")] == ["sell|20261009|10|b"]

    # P2-6:代码集合按账户保留最近一次成功读取;只冻结读取失败的账户;没有 funds.json 的空账户不算失败
    def test_owner_codes_kept_per_owner(self, data_root):
        _store("alice", [_row(CODE)])
        bob = _store("bob", [_row(CODE2)])
        UserStore("carol").ensure_dirs()                                                   # 空账户:没有 funds.json
        h = Harness(codes=())
        h.stream._refresh_codes(h.gen)
        assert set(h.stream._codes) == {CODE, CODE2}
        bob.funds_file.write_text("{not json", encoding="utf-8")                           # bob 读不出来
        _store("alice", [_row("000003")])                                                  # alice 换了基金
        h.stream._refresh_codes(h.gen)
        assert set(h.stream._codes) == {"000003", CODE2}, "bob 的基金冻结保留,alice 的旧基金照常移除"
        failed = set()
        h.stream._iter_tables(failed)
        assert failed == {"bob"}


class TestReviewR12:
    """R12(codex):取价只为未预测的项;单账户读取异常不拖住其它账户。(「文件不存在的视图也带版本」随 R15 读盘串行化删除。)"""

    A_ROW = ("2026-10-09", "1.0945", "10")

    def _cache(self):
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"))})

    # P2:每轮额度只够一次请求时,已预测的订单不再抢额度,下一笔能拿到价
    def test_prefetch_targets_unpredicted_items(self, data_root, monkeypatch):
        monkeypatch.setattr(osm, "SETTLE_TOKEN_WAIT_SECONDS", 0.01)
        log = []
        calls = _gap_fetcher(monkeypatch, log, ["1.0800", "1.0900"])
        pend = [_sell("2026-10-06", "10", "a"), _sell("2026-10-07", "11", "b")]
        _store("alice", [_row(pending_sells=pend)])
        _save_cache({CODE: _cache_entry(_disk_act())})
        h = Harness({CODE: _records()})
        h.stream._bucket = _LedgerBucket(1, log)
        h.fetch()
        assert [c[1] for c in calls] == ["2026-10-06"] and len(h.decisions("settle")) == 1
        h.stream._bucket = _LedgerBucket(1, log)
        h.clock.advance(1)
        h.fetch()
        assert [c[1] for c in calls] == ["2026-10-06", "2026-10-07"], "第二轮必须为尚未预测的第二笔取价"
        assert len(h.decisions("settle")) == 2

    # P2:单账户读取抛异常(如权限)只冻结该账户,其它账户照常
    def test_owner_read_exception_isolated(self, data_root, monkeypatch):
        _store("alice", [_row(CODE)])
        _store("bob", [_row(CODE2)])
        h = Harness(codes=())
        h.stream._refresh_codes(h.gen)
        assert set(h.stream._codes) == {CODE, CODE2}
        real = UserStore.load_funds_table

        def flaky(self):
            if self.username == "bob":
                raise PermissionError("denied")
            return real(self)

        monkeypatch.setattr(UserStore, "load_funds_table", flaky)
        _store("bob", [_row(CODE2)])                          # bob 文件身份变了:memo 失效,真正走到抛异常的读取
        _store("alice", [_row("000003")])
        h.stream._refresh_codes(h.gen)
        assert set(h.stream._codes) == {"000003", CODE2}, "bob 异常只冻结 bob;alice 的变化照常生效"
        assert h.counters().get("codeset_unreadable", 0) == 1 and h.counters().get("codeset_errors", 0) == 0
        failed = set()
        h.stream._iter_tables(failed)
        assert failed == {"bob"}


class TestReviewR13:
    """R13(codex):「文件不存在」必须是同一次稳定观察(两次观察之间目录身份一致、文件仍不存在);取身份时的权限异常按读取失败冻结;
    迁回的旧时间戳文件照常处理(R15 读盘串行化后不再比较任何时间戳 / 顺序号)。"""

    def _cache(self):
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"))})

    # P1:检查「不存在」后文件又被重建 → 这次观察不稳定,按读取失败处理,不得返回空视图
    def test_missing_file_recheck_detects_race(self, data_root, monkeypatch):
        store = _store("alice", [_row(pending_sells=[_sell("2026-10-09", "10", "a")])])
        self._cache()
        h = Harness({CODE: _records()})
        real = osm.config._funds_file_identity
        hits = []

        def racy(path):
            if pathlib.Path(path) == store.funds_file:
                hits.append(1)
                if len(hits) == 1:
                    return None                      # 第一次:文件「不存在」
            return real(path)                        # 之后:文件已重建

        monkeypatch.setattr(osm.config, "_funds_file_identity", racy)
        failed = set()
        tables = h.stream._iter_tables(failed)
        assert failed == {"alice"} and all(o != "alice" for o, _t in tables)

    # P2(R15 后):文件以保留旧 mtime 的方式迁回 → 照常处理(没有任何时间戳 / 顺序号比较能把它挡掉)
    def test_moved_in_file_with_old_mtime_is_processed(self, data_root):
        store = _store("alice", [_row(pending_sells=[_sell("2026-10-09", "10", "a")])])
        self._cache()
        h = Harness({CODE: _records()})
        h.fetch()
        store.funds_file.unlink()
        h.scan()                                                                           # 处理了「缺文件」视图(目录版本)
        _store(store.username, [_row(pending_sells=[_sell("2026-10-09", "10", "a")])])
        old = 1_600_000_000
        os.utime(store.funds_file, (old, old))                                             # 迁回的文件保留旧 mtime
        h.clock.advance(1)
        h.fetch()
        assert "alice" in h.st().row_snapshots and h.st().settle_active.get("alice|sell|20261009|10|a") == 1
        assert "stale_rows_skipped" not in h.counters()

    # P2:取文件身份时权限异常 → 读取失败冻结,不是空账户
    def test_stat_permission_error_marks_failed(self, data_root, monkeypatch):
        _store("alice", [_row(CODE)])
        _store("bob", [_row(CODE2)])
        h = Harness(codes=())
        h.stream._refresh_codes(h.gen)
        real = osm.config._funds_file_identity
        bob_file = UserStore("bob").funds_file

        def denied(path):
            if pathlib.Path(path) == bob_file:
                raise PermissionError("denied")
            return real(path)

        monkeypatch.setattr(osm.config, "_funds_file_identity", denied)
        failed = set()
        h.stream._iter_tables(failed)
        assert failed == {"bob"}
        h.stream._refresh_codes(h.gen)
        assert set(h.stream._codes) == {CODE, CODE2} and h.counters().get("codeset_unreadable", 0) == 1


class TestReviewR14:
    """R14(codex):整目录恢复带回旧 ctime 的账户照常处理。(顺序号方案随 R15 读盘串行化整套删除,相关两例删除。)"""

    def _cache(self):
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"))})

    # P2-3:整目录恢复带回旧 ctime,恢复后的账户不得持续被判过期
    def test_directory_restore_with_older_identity_not_stale(self, data_root, monkeypatch):
        store = _store("alice", [_row(pending_sells=[_sell("2026-10-09", "10", "a")])])
        self._cache()
        h = Harness({CODE: _records()})
        h.fetch()
        store.funds_file.unlink()
        h.scan()                                                                           # 处理了「缺文件」视图
        _store(store.username, [_row(pending_sells=[_sell("2026-10-09", "10", "a")])])
        real = osm.config._funds_file_identity

        def old_ctime(path):
            ident = real(path)
            if ident is not None and pathlib.Path(path) == store.funds_file:
                return (ident[0], ident[1], 1, 1, ident[4])                                # mtime / ctime 都很旧
            return ident

        monkeypatch.setattr(osm.config, "_funds_file_identity", old_ctime)
        h.clock.advance(1)
        h.fetch()
        assert "alice" in h.st().row_snapshots and "stale_rows_skipped" not in h.counters()


class TestReviewR15:
    """R15(codex)后改模型 —— 读盘串行化:喂状态的读盘(抓取的串行读、全量扫描、代码集合刷新)都在读盘串行锁 `_disk_lock` 内做、
    随即进 `_lock` 处理完,不再有「哪次读到的更新」要判;顺序号 / 版本号 / 过期剔除整套删除。R16 起 `_lock` 回到零 IO。"""

    A_ROW = ("2026-10-09", "1.0945", "10")

    def _cache(self):
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"))})

    def test_state_feeding_reads_hold_disk_lock_not_lock(self, data_root, monkeypatch):
        _store("alice", [_row(pending_sells=[_sell("2026-10-09", "10", "a")])])
        self._cache()
        h = Harness({CODE: _records()})
        seen = []
        real = osm.OfficialStream._iter_tables
        monkeypatch.setattr(osm.OfficialStream, "_iter_tables",
                            lambda self, failed=None: seen.append((self._disk_lock.locked(), self._lock.locked()))
                            or real(self, failed))
        h.fetch()
        assert seen == [(False, False), (True, False)], "抓取:锁外看一眼(只为取价)+ 持 _disk_lock 读盘;读盘时绝不持 _lock"
        seen.clear()
        h.scan()
        assert seen == [(True, False)], "全量扫描:每只基金一次持 _disk_lock 读盘"
        seen.clear()
        h.stream._refresh_codes(h.gen)
        assert seen == [(True, False)], "代码集合刷新:持 _disk_lock 读盘,随即进 _lock 应用"

    def test_peek_read_feeds_no_state(self, data_root):
        """锁外看的那一眼读到什么都不进状态:把它换成一份面目全非的「旧盘面」,结果与正常抓取一致。"""
        key = "alice|sell|20261009|10|a"
        store = _store("alice", [_row(pending_sells=[_sell("2026-10-09", "10", "a")])])
        self._cache()
        h = Harness({CODE: _records()})
        h.fetch()
        d = h.decisions("settle")[0]
        _store(store.username, [_row(history=[_sell_hist(*self.A_ROW)])])          # 周期结算 A
        real = h.stream._read_disk
        fired = []

        def peek_old(code):
            if fired:
                return real(code)
            fired.append(True)
            fake = _row(pending_sells=[_sell("2026-10-09", "10", "a"), _sell("2026-10-09", "10", "b")])
            return osm._DiskView(rows={"alice": fake})                            # 假的旧盘面:A、B 都挂着

        h.stream._read_disk = peek_old
        try:
            h.clock.advance(1)
            h.fetch()
        finally:
            del h.stream._read_disk
        assert d["status"] == "match" and len(h.decisions("settle")) == 1
        assert key not in h.st().settle_active and h.counters().get("missed_settle", 0) == 0
        assert "alice" not in h.st().settle_restored or not h.st().settle_restored

    def test_scan_waits_for_fetch_locked_read_and_processing(self, data_root, monkeypatch):
        """真实两线程:抓取在串行读盘时被卡住,同时起的全量扫描必须等它读完并处理完才能读盘(串行化的直接证据);
        放行后两边结果一致:A 被周期结算 → match,无 missed / 隔离 / 重复预测。"""
        store = _store("alice", [_row(pending_sells=[_sell("2026-10-09", "10", "a")])])
        self._cache()
        h = Harness({CODE: _records()})
        h.fetch()
        d = h.decisions("settle")[0]
        real = osm.OfficialStream._iter_tables
        entered, release = threading.Event(), threading.Event()
        armed = [True]

        def gated(self, failed=None):
            if armed[0] and self._disk_lock.locked():     # 抓取的串行读盘:卡在这里
                armed[0] = False
                entered.set()
                assert release.wait(5)
            return real(self, failed)

        monkeypatch.setattr(osm.OfficialStream, "_iter_tables", gated)
        h.clock.advance(1)
        fetcher = threading.Thread(target=h.fetch, daemon=True)
        fetcher.start()
        assert entered.wait(5)
        _store(store.username, [_row(history=[_sell_hist(*self.A_ROW)])])          # 抓取卡住期间周期结算了 A
        scanner = threading.Thread(target=h.scan, daemon=True)
        scanner.start()
        scanner.join(0.3)
        assert scanner.is_alive(), "扫描必须等抓取的串行读盘 + 处理结束"
        release.set()
        fetcher.join(5)
        scanner.join(5)
        assert not fetcher.is_alive() and not scanner.is_alive()
        assert d["status"] == "match" and len(h.decisions("settle")) == 1
        assert h.counters().get("missed_settle", 0) == 0 and h.counters().get("isolated_settle", 0) == 0

    def test_no_version_or_stale_machinery(self, data_root):
        """顺序号 / 版本号 / 过期剔除整套删除:数据结构没有这些字段,表迭代只返回 (owner, table),计数里没有 stale_rows_skipped。"""
        _store("alice", [_row(pending_sells=[_sell("2026-10-09", "10", "a")])])
        self._cache()
        h = Harness({CODE: _records()})
        h.fetch()
        h.scan()
        h.stream._refresh_codes(h.gen)
        assert not hasattr(osm._DiskView(), "row_versions") and not hasattr(osm._CodeState(), "row_versions")
        assert not hasattr(h.stream, "_owner_last_seq") and not hasattr(h.stream, "_filter_disk")
        assert all(len(t) == 2 for t in h.stream._iter_tables())
        assert "stale_rows_skipped" not in h.counters()
        assert h.stream._pass_seq == 2, "轮次号只在抓取 / 扫描的锁内对账各 +1,读表不再推进它"


class TestReviewR16:
    """R16(codex):① 取价阶段失败 / 缺价时本轮没有预测机会,不得判结算漏预测;② 读盘串行用独立 _disk_lock,_lock 零 IO,
    stop() 不被串行读盘里的共享文件锁等待拖住。"""

    A_ROW = ("2026-10-09", "1.0945", "10")

    def _cache(self):
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"))})

    # P1:锁外预读抛一次异常 → 没取价 → 不得把周期已结算、影子尚未预测的订单判成 missed;记账照常落地,不需要取价的 A 当轮就预测 → match
    def test_peek_failure_does_not_judge_missed(self, data_root):
        store = _store("alice", [_row(pending_sells=[_sell("2026-10-09", "10", "a")])])
        self._cache()
        h = Harness({CODE: _records(day="2026-10-08", base_day="2026-10-07", base_nav="1.0934")})  # 净值未到:无决策
        h.fetch()
        _store(store.username, [_row(history=[_sell_hist(*self.A_ROW)])])                    # 周期结算 A(影子尚未预测)
        h.scan()                                                                              # 登记 A 消失
        real = h.stream._read_disk
        fired = []

        def boom(code):
            if fired:
                return real(code)
            fired.append(True)
            raise OSError("peek failed")

        h.stream._read_disk = boom
        try:
            h.records[CODE] = _records()
            h.clock.advance(1)
            h.fetch()                                                                         # 预读失败:本轮没有预测机会
        finally:
            del h.stream._read_disk
        assert h.counters().get("decision_errors", 0) == 1
        assert h.counters().get("missed_settle", 0) == 0, "没有取价结果的一轮不得判漏预测"
        assert [d["status"] for d in h.decisions("settle")] == ["match"], "A 不需要取价:记账补回后当轮就预测并对上"
        h.clock.advance(1)
        h.fetch()
        assert [d["status"] for d in h.decisions("settle")] == ["match"]
        assert h.counters().get("missed_settle", 0) == 0

    # P1(同类):gap 取价令牌不足 → 该账户缺价 → 本轮不判它的结算漏预测;拿到价后预测 → match
    def test_partial_navs_do_not_judge_missed(self, data_root, monkeypatch):
        monkeypatch.setattr(osm, "SETTLE_TOKEN_WAIT_SECONDS", 0.01)
        log = []
        _gap_fetcher(monkeypatch, log, ["1.0800"])
        store = _store("alice", [_row(pending_sells=[_sell("2026-10-06")])])
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-05", base_day="2026-10-04", base_nav="1.0700"))})
        h = Harness({CODE: _records("2026-10-05", base_day="2026-10-04", base_nav="1.0700")})
        h.fetch()                                          # 净值未追上:只留前态快照
        _store(store.username, [_row(history=[_sell_hist("2026-10-06", "1.0800")])])   # 周期先结算(影子没预测)
        h.scan()                                           # 登记消失
        h.stream._bucket = _LedgerBucket(0, log)
        h.records[CODE] = _records()                       # 10-12 / base 10-09:与 10-06 多日 gap,要取价
        h.clock.advance(1)
        h.fetch()                                          # 令牌不足:缺价,本轮没有预测机会
        assert h.counters()["rps_limited"] == 1 and h.decisions("settle") == []
        assert h.counters().get("missed_settle", 0) == 0, "缺价不是漏预测"
        h.stream._bucket = osm._TokenBucket(1000.0, h.clock.m)
        h.clock.advance(1)
        h.fetch()
        assert [d["status"] for d in h.decisions("settle")] == ["match"]
        assert h.counters().get("missed_settle", 0) == 0

    # P2:扫描持 _disk_lock 卡在共享文件锁(CACHE_LOCK)上时,stop() 只取 _lock,必须立刻关代返回
    def test_stop_not_blocked_by_disk_lock_wait(self, data_root, monkeypatch):
        _store("alice", [_row(pending_sells=[_sell("2026-10-09", "10", "a")])])
        self._cache()
        h = Harness({CODE: _records()})
        h.fetch()
        real_view = osm.config.load_cache_raw_view
        reached = threading.Event()

        def waiting(codes):
            if h.stream._disk_lock.locked() and not reached.is_set():
                reached.set()
                with osm.config.CACHE_LOCK:                # 串行读盘等共享文件锁(主线程正持着):真的卡在这里
                    pass
            return real_view(codes)

        monkeypatch.setattr(osm.config, "load_cache_raw_view", waiting)
        scanner = threading.Thread(target=h.scan, daemon=True)
        stopper = threading.Thread(target=lambda: h.stream.stop(timeout=1.0), daemon=True)
        with osm.config.CACHE_LOCK:
            scanner.start()
            assert reached.wait(5)
            stopper.start()
            stopper.join(2.0)
            stopped = not stopper.is_alive()
            closed = h.gen.closed
        scanner.join(5)
        stopper.join(5)
        assert not scanner.is_alive() and not stopper.is_alive()
        assert stopped and closed, "stop() 不得被 _disk_lock 内的共享锁等待拖住"
        assert h.counters().get("scan_runs", 0) == 0, "关代后扫描结果丢弃"


class TestReviewR17:
    """R17(codex):① 取价接口无数据 / 抛异常也是缺价,本轮不判缺价项的结算漏预测;② 结算干跑中途异常时该账户只落记账
    (R18 起:新看到 / 新消失的订单都留下)、不出决策,下次抓取照常补预测;其它账户不受影响。"""

    A_ROW = ("2026-10-09", "1.0945", "10")

    def _cache(self):
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"))})

    def _settled_then_blind_round(self, data_root, monkeypatch, values=None, raise_once=False):
        """周期先结算了多日 gap 的卖出(影子没预测);下一次抓取取价失败(无数据 / 抛异常)→ 不得判 missed;再取到价 → match。"""
        log = []
        calls = _gap_fetcher(monkeypatch, log, values or [None, "1.0800"])
        if raise_once:
            fake = monitor_mod.FETCHER.get_settle_nav
            fired = []

            def boom(code, settle_date, *, session=None, on_request=None):
                if not fired:
                    fired.append(True)
                    raise ConnectionError("upstream down")
                return fake(code, settle_date, session=session, on_request=on_request)

            monkeypatch.setattr(monitor_mod.FETCHER, "get_settle_nav", boom)
        store = _store("alice", [_row(pending_sells=[_sell("2026-10-06")])])
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-05", base_day="2026-10-04", base_nav="1.0700"))})
        h = Harness({CODE: _records("2026-10-05", base_day="2026-10-04", base_nav="1.0700")})
        h.fetch()                                          # 净值未追上:只留前态快照
        _store(store.username, [_row(history=[_sell_hist("2026-10-06", "1.0800")])])   # 周期先结算(影子没预测)
        h.scan()                                           # 登记消失
        h.records[CODE] = _records()                       # 10-12 / base 10-09:与 10-06 多日 gap,要取价
        h.clock.advance(1)
        h.fetch()                                          # 取价失败:缺价,本轮没有预测机会
        assert h.decisions("settle") == [] and h.counters().get("missed_settle", 0) == 0, "取价失败不是漏预测"
        assert h.counters().get("settle_nav_unavailable", 0) == 1 and h.counters().get("rps_limited", 0) == 0
        h.clock.advance(1)
        h.fetch()                                          # 取到价 → 补回 A → 预测 → match
        assert [d["status"] for d in h.decisions("settle")] == ["match"]
        assert h.counters().get("missed_settle", 0) == 0
        return calls

    # P1-1a:接口返回 None(无数据)
    def test_nav_none_does_not_judge_missed(self, data_root, monkeypatch):
        calls = self._settled_then_blind_round(data_root, monkeypatch)
        assert len(calls) == 2

    # P1-1b:接口抛异常
    def test_nav_exception_does_not_judge_missed(self, data_root, monkeypatch):
        self._settled_then_blind_round(data_root, monkeypatch, values=["1.0800"], raise_once=True)

    # P1-2:干跑中途抛异常 → 该账户只落记账(快照按盘面更新、消失的 A 进补回项),无决策、无 missed,下一轮恢复 → match
    def test_dry_run_exception_keeps_state_for_retry(self, data_root, monkeypatch):
        store = _store("alice", [_row(pending_sells=[_sell("2026-10-09", "10", "a")])])
        self._cache()
        h = Harness({CODE: _records(day="2026-10-08", base_day="2026-10-07", base_nav="1.0934")})  # 净值未到:无决策
        h.fetch()
        _store(store.username, [_row(history=[_sell_hist(*self.A_ROW)])])                    # 周期结算 A(影子尚未预测)
        h.scan()
        real = osm.OfficialStream._dry_run_settle
        fired = []

        def boom(self, *a, **k):
            if not fired:
                fired.append(True)
                raise RuntimeError("dry run blew up")
            return real(self, *a, **k)

        monkeypatch.setattr(osm.OfficialStream, "_dry_run_settle", boom)
        h.records[CODE] = _records()
        h.clock.advance(1)
        h.fetch()                                                                             # 干跑异常
        assert h.counters().get("decision_errors", 0) == 1
        assert h.decisions("settle") == [] and h.counters().get("missed_settle", 0) == 0
        assert not h.st().row_snapshots["alice"].get("pending_sells"), "记账已落地:快照按盘面更新(A 已消失)"
        assert len(h.st().settle_restored.get("alice|sell|20261009|10|a", [])) == 1, "消失的 A 必须留在补回项里等下次预测"
        assert h.st().settle_active == {}
        h.clock.advance(1)
        h.fetch()                                                                             # 恢复:补回 A → 预测 → match
        assert [d["status"] for d in h.decisions("settle")] == ["match"]
        assert h.counters().get("missed_settle", 0) == 0

    # P1-2(同类):一个账户干跑异常不连累另一个账户
    def test_dry_run_exception_isolated_per_owner(self, data_root, monkeypatch):
        _store("alice", [_row(pending_sells=[_sell("2026-10-09", "10", "a")])])
        _store("bob", [_row(pending_sells=[_sell("2026-10-09", "10", "b")])])
        self._cache()
        h = Harness({CODE: _records()})
        real = osm.OfficialStream._dry_run_settle

        def boom(self, engine, code, act, disk, base, exact):
            if any(e.get("submitted_at") == "a" for e in base.get("pending_sells") or []):
                raise RuntimeError("alice blew up")
            return real(self, engine, code, act, disk, base, exact)

        monkeypatch.setattr(osm.OfficialStream, "_dry_run_settle", boom)
        h.fetch()
        assert [d["owner"] for d in h.decisions("settle")] == ["bob"], "bob 照常预测"
        assert "alice" in h.st().row_snapshots and "bob" in h.st().row_snapshots, "两家的记账都落地"
        assert h.st().settle_active == {"bob|sell|20261009|10|b": 1}
        assert h.counters().get("decision_errors", 0) == 1
        monkeypatch.setattr(osm.OfficialStream, "_dry_run_settle", real)
        h.clock.advance(1)
        h.fetch()
        assert sorted(d["owner"] for d in h.decisions("settle")) == ["alice", "bob"]


class TestReviewR18:
    """R18(codex):① 干跑异常不得丢掉本轮新看到的订单(记账无条件落地,干跑产出成功才落地);② 缺价按项(结算日)屏蔽漏预测判定,
    一笔长期缺价的在途单不能无限拖住同账户其它订单。"""

    A_ROW = ("2026-10-09", "1.0945", "10")

    def _cache(self):
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"))})

    # P1-1:此前快照没有 A(或根本没有快照)→ 本轮看到 A 但干跑异常 → 周期在重试前结算 A → 恢复后必须能补回预测 → match
    @pytest.mark.parametrize("prior_snapshot", [True, False])
    def test_dry_run_exception_keeps_newly_seen_order(self, data_root, monkeypatch, prior_snapshot):
        store = _store("alice", [_row()])                                                  # 还没有订单
        self._cache()
        h = Harness({CODE: _records()})
        if prior_snapshot:
            h.fetch()                                                                     # 快照里没有 A
            assert "alice" in h.st().row_snapshots
        _store(store.username, [_row(pending_sells=[_sell("2026-10-09", "10", "a")])])   # 用户录入 A
        real = osm.OfficialStream._dry_run_settle
        fired = []

        def boom(self, *a, **k):
            if not fired:
                fired.append(True)
                raise RuntimeError("dry run blew up")
            return real(self, *a, **k)

        monkeypatch.setattr(osm.OfficialStream, "_dry_run_settle", boom)
        h.clock.advance(1)
        h.fetch()                                                                         # 本轮看到 A,干跑异常
        assert h.decisions("settle") == [] and h.counters().get("decision_errors", 0) == 1
        assert [e["submitted_at"] for e in h.st().row_snapshots["alice"]["pending_sells"]] == ["a"], "新看到的订单必须进快照"
        _store(store.username, [_row(history=[_sell_hist(*self.A_ROW)])])                # 周期在重试前结算 A
        h.scan()
        h.clock.advance(1)
        h.fetch()                                                                         # 恢复:A 消失 → 补回 → 预测 → match
        assert [d["status"] for d in h.decisions("settle")] == ["match"]
        assert h.counters().get("missed_settle", 0) == 0

    # P1-2:A、B 都要同一天的净值且一直取不到;A 被周期结算、B 仍挂着 → A 的补回项 24 h 过期后,A 的漏预测照判,B 的缺价挡不住
    def test_missing_nav_blinds_only_affected_orders(self, data_root, monkeypatch):
        log = []
        _gap_fetcher(monkeypatch, log, [None])                                            # 该结算日的净值一直取不到
        a, b = _sell("2026-10-06", "10", "a"), _sell("2026-10-06", "20", "b")
        store = _store("alice", [_row(pending_sells=[a, b])])
        _save_cache({CODE: _cache_entry(_disk_act())})
        h = Harness({CODE: _records()})                                                    # 10-12 / base 10-09:两笔都要 10-06 的价
        h.fetch()
        assert h.decisions("settle") == [] and h.counters()["settle_nav_unavailable"] == 1
        _store(store.username, [_row(pending_sells=[b], history=[_sell_hist("2026-10-06", "1.0800", "10")])])  # 周期结算 A;B 仍挂着
        h.scan()
        h.clock.advance(1)
        h.fetch()                                                                         # A 补回、仍缺价:A、B 都没有预测机会
        assert h.counters().get("missed_settle", 0) == 0 and h.st().settle_restored
        h.clock.advance(osm.UNCONFIRMED_AFTER_SECONDS)
        h.fetch()                                                                         # A 的补回项过期退出:A 不再等价,B 仍缺价
        assert h.counters()["settle_restored_expired"] == 1 and h.st().settle_restored == {}
        assert h.counters().get("missed_settle", 0) == 1, "B 长期缺价不能无限屏蔽 A 的漏预测判定"
        assert [d["status"] for d in h.decisions("settle")] == ["missed"]
        assert h.st().row_snapshots["alice"]["pending_sells"], "B 仍挂着、仍在快照里等价"

    # 缺价集合按结算日报回:无数据只记那一天;令牌不足把余下的结算日全部记缺
    def test_gap_navs_reports_missing_dates(self, data_root, monkeypatch):
        monkeypatch.setattr(osm, "SETTLE_TOKEN_WAIT_SECONDS", 0.01)
        log = []
        _gap_fetcher(monkeypatch, log, [None, "1.0800"])
        h = Harness({CODE: _records()})
        row = _row(pending_sells=[_sell("2026-10-06", "10", "a"), _sell("2026-10-07", "11", "b")])
        cache = {CODE: _cache_entry(_disk_act())}
        exact, missing = h.stream._gap_navs(h.gen, h.stream._engine(), row, cache)
        assert missing == {"20261006"} and set(exact) == {(CODE, "20261007")}
        assert h.counters()["settle_nav_unavailable"] == 1 and "rps_limited" not in h.counters()
        h.stream._bucket = _LedgerBucket(0, log)
        exact, missing = h.stream._gap_navs(h.gen, h.stream._engine(), row, cache)
        assert exact == {} and missing == {"20261006", "20261007"} and h.counters()["rps_limited"] == 1


class TestReviewR19:
    """R19(codex):锁外预读 / 取价整体失败(navs=None)时记账照常落地(本轮新看到的订单进快照),干跑按「一个价都没补到」进行,
    只是整轮不判结算漏预测。"""

    # P1:快照没有 A(或根本没有快照)→ 本轮看到要取价的 A 但预读失败 → 周期在重试前结算 A → 恢复后必须能补回预测 → match
    @pytest.mark.parametrize("prior_snapshot", [True, False])
    def test_peek_failure_keeps_newly_seen_order(self, data_root, monkeypatch, prior_snapshot):
        log = []
        _gap_fetcher(monkeypatch, log, ["1.0800"])
        store = _store("alice", [_row()])                                                  # 还没有订单
        _save_cache({CODE: _cache_entry(_disk_act())})
        h = Harness({CODE: _records()})
        if prior_snapshot:
            h.fetch()
            assert "alice" in h.st().row_snapshots
        _store(store.username, [_row(pending_sells=[_sell("2026-10-06")])])             # 用户录入多日 gap 的 A(要取价)
        real = h.stream._read_disk
        fired = []

        def boom(code):
            if fired:
                return real(code)
            fired.append(True)
            raise OSError("peek failed")

        h.stream._read_disk = boom
        try:
            h.clock.advance(1)
            h.fetch()                                                                     # 预读失败:没取价、A 预测不了,但记账要落地
        finally:
            del h.stream._read_disk
        assert h.counters().get("decision_errors", 0) == 1 and h.decisions("settle") == []
        assert [e["sell_date"] for e in h.st().row_snapshots["alice"]["pending_sells"]] == ["2026-10-06"], "新看到的订单必须进快照"
        assert "fetch" not in log, "预读失败的一轮没有出网取价"
        _store(store.username, [_row(history=[_sell_hist("2026-10-06", "1.0800")])])     # 周期在重试前结算 A
        h.scan()
        h.clock.advance(1)
        h.fetch()                                                                         # 恢复:A 消失 → 补回 → 取价 → 预测 → match
        assert [d["status"] for d in h.decisions("settle")] == ["match"]
        assert h.counters().get("missed_settle", 0) == 0

    # 预读失败时不需要取价的订单照常当轮预测(干跑按「一个价都没补到」进行,不是整段跳过)
    def test_peek_failure_still_predicts_items_needing_no_nav(self, data_root):
        store = _store("alice", [_row()])
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"))})
        h = Harness({CODE: _records()})
        h.fetch()
        _store(store.username, [_row(pending_sells=[_sell("2026-10-09", "10", "a")])])   # 10-09 = base_date:不要取价
        real = h.stream._read_disk
        fired = []

        def boom(code):
            if fired:
                return real(code)
            fired.append(True)
            raise OSError("peek failed")

        h.stream._read_disk = boom
        try:
            h.clock.advance(1)
            h.fetch()
        finally:
            del h.stream._read_disk
        assert [d["status"] for d in h.decisions("settle")] == ["pending"], "不需要取价的 A 当轮就预测"
        _store(store.username, [_row(history=[_sell_hist("2026-10-09", "1.0945", "10")])])
        h.scan()
        assert [d["status"] for d in h.decisions("settle")] == ["match"] and h.counters().get("missed_settle", 0) == 0


class TestFinalConsistency:
    """final_consistency(codex)P2:常规官净抓取也走影子专用会话 —— 不自动重试、不跟随跳转,一次抓取恰好一次 HTTP
    (= 调度已扣的那一枚令牌);302 / 503 都按抓取失败退避,不碰共享 FETCHER.session。"""

    def test_regular_fetch_uses_shadow_session_no_redirect_no_retry(self, data_root, monkeypatch):
        class _Resp:
            def __init__(self, status, payload):
                self.status_code = status
                self._payload = payload
                self.content = json.dumps(payload).encode("utf-8")
                self.headers = {}

            def json(self):
                return self._payload

        class FakeSession:
            def __init__(self):
                self.gets = []

            def get(self, url, params=None, headers=None, timeout=None, allow_redirects=True):
                self.gets.append((params.get("fundCode"), allow_redirects))
                if len(self.gets) == 1:
                    return _Resp(302, {})
                if len(self.gets) == 2:
                    return _Resp(503, {})
                return _Resp(200, {"Data": {"LSJZList": _records()}})

        class _Forbidden:
            def get(self, *_a, **_k):
                raise AssertionError("影子常规抓取不得走共享 FETCHER.session")

        fake = FakeSession()
        monkeypatch.setattr(osm, "_shadow_session", lambda: fake)
        monkeypatch.setattr(monitor_mod.FETCHER, "session", _Forbidden())
        _store("alice", [_row()])
        _save_cache({CODE: _cache_entry(_disk_act())})
        h = Harness()
        h.stream._fetch_raw_fn = None                               # 走真实 _fetch_raw → FETCHER.get_nav_raw(专用会话)
        h.fetch()                                                   # 302:不跟随、按无数据 → 抓取失败退避
        assert fake.gets == [(CODE, False)] and h.counters().get("fetch_errors", 0) == 1
        h.clock.advance(1)
        h.fetch()                                                   # 503:不自动重试,只此一次 HTTP → 失败
        assert len(fake.gets) == 2 and h.counters()["fetch_errors"] == 2 and h.decisions("actual") == []
        h.clock.advance(1)
        h.fetch()                                                   # 200 → 解析成功,出 actual 决策
        assert len(fake.gets) == 3 and len(h.decisions("actual")) == 1
        assert all(flag is False for _c, flag in fake.gets), "每次都不跟随重定向"

    def test_regular_fetch_skipped_when_stopping(self, data_root, monkeypatch):
        calls = []
        fake = object()
        monkeypatch.setattr(osm, "_shadow_session", lambda: fake)
        monkeypatch.setattr(monitor_mod.FETCHER, "get_nav_raw",
                            lambda code, page_size=3, session=None, on_request=None:
                            calls.append((session is fake, on_request())) or [])
        _store("alice", [_row()])
        _save_cache({CODE: _cache_entry(_disk_act())})
        h = Harness()
        h.stream._fetch_raw_fn = None
        h.gen.stop_event.set()                                      # 已在停机
        h.fetch()
        assert calls == [(True, False)], "传的是专用会话;停机后回调返回 False → get_nav_raw 不发请求"


@pytest.mark.parametrize("observe", ["scan", "fetch"])
def test_same_day_buy_edit_survives_restart(data_root, monkeypatch, observe):
    """当天净值即便已出也不能结算。改金额后只保留新单，跨过零点换进程后只预测新单。"""
    code = "990581"
    today = datetime.fromisoformat(TODAY).date()
    monkeypatch.setattr(monitor_mod, "today_bjt", lambda: today)
    buy = {"buy_date": TODAY, "buy_amount": "34.00", "fee_rate": "0"}
    replacement = dict(buy, buy_amount="46.00")
    store = _store("sample", [_row(code, pending_buys=[buy])])
    _save_cache({code: _cache_entry(_disk_act())})
    h = Harness({code: _records()}, codes=(code,))
    h.fetch(code)
    _store(store.username, [_row(code, pending_buys=[replacement])])
    if observe == "scan":
        h.scan()
    else:
        h.fetch(code)
    assert not h.st(code).settle_restored and not h.st(code).gone_pending
    assert h.stream._persist(h.gen)

    today = datetime.fromisoformat("2026-10-13").date()
    resumed = Harness({code: _records()}, codes=(code,))
    resumed.stream._today_fn = today.isoformat
    resumed.stream._install(resumed.stream._load_file())
    resumed.clock.advance(GRACE)
    resumed.fetch(code)
    resumed.clock.advance(GRACE)
    resumed.fetch(code)
    assert [d["entries"][0]["pid"] for d in resumed.decisions("settle")] == ["buy|20261012|46|"]
    assert not resumed.st(code).settle_restored and not resumed.st(code).gone_pending
    assert resumed.counters().get("missed_settle", 0) == 0


@pytest.mark.parametrize("legacy", [False, True])
def test_sell_cancel_before_nav_is_not_restored_after_disclosure(data_root, legacy):
    code = "990582"
    pending = _sell("2026-10-09", "17", "example")
    queue = {"pending_sell": pending} if legacy else {"pending_sells": [pending]}
    store = _store("sample", [_row(code, **queue)])
    _save_cache({code: _cache_entry(_disk_act("2026-10-08", base_day="2026-10-07"))})
    h = Harness({code: _records("2026-10-08", base_day="2026-10-07")}, codes=(code,))
    h.fetch(code)
    _store(store.username, [_row(code)])
    h.scan()
    assert not h.st(code).gone_pending
    assert h.stream._persist(h.gen)

    resumed = Harness({code: _records()}, codes=(code,))
    resumed.stream._install(resumed.stream._load_file())
    resumed.clock.advance(GRACE)
    resumed.fetch(code)
    resumed.clock.advance(GRACE)
    resumed.fetch(code)
    assert not resumed.st(code).settle_restored and not resumed.decisions("settle")


@pytest.mark.parametrize("expired", [False, True])
def test_old_restored_entry_resumes_with_original_deadline(data_root, expired):
    """旧文件中的补回项没有首次消失时的官净日，按原来的三元组、原始时限接着处理。"""
    code, owner = "990583", "sample"
    pending = _sell("2026-10-09", "17", "example")
    key = f"{owner}|sell|20261009|17|example"
    _store(owner, [_row(code)])
    _save_cache({code: _cache_entry(_disk_act())})
    h = Harness({code: _records()}, codes=(code,))
    since = h.clock.w - (osm.UNCONFIRMED_AFTER_SECONDS if expired else 60)
    legacy = {"schema": 1, "codes": {code: {"settle_restored": {key: [["pending_sells", pending, since]]},
                                "gone_pending": {key: 1}}}}
    osm.shadow_file_path().write_text(json.dumps(legacy), encoding="utf-8")
    h.stream._install(h.stream._load_file())
    assert h.st(code).settle_restored[key][0][2] == since
    h.fetch(code)
    assert not h.st(code).settle_restored
    if expired:
        assert not h.decisions("settle") and h.counters()["settle_restored_expired"] == 1
        h.clock.advance(GRACE)
        h.fetch(code)
        assert [d["status"] for d in h.decisions("settle")] == ["missed"]
    else:
        assert [d["entries"][0]["pid"] for d in h.decisions("settle")] == [key.split("|", 1)[1]]


# ── 持久化 ───────────────────────────────────────────────────────────────────
class TestPersist:
    def test_atomic_write_and_decimal_as_string(self, data_root):
        h = Harness({CODE: _records()})
        h.fetch()
        assert h.stream._persist(h.gen) is True
        data = json.loads(osm.shadow_file_path().read_text(encoding="utf-8"))
        assert data["schema"] == 1
        assert data["codes"][CODE]["last"]["nav"] == "1.1000"
        assert data["decisions"][0]["nav"] == "1.1000"
        assert data["counters"]["fetch_attempts"] == 1
        assert not list(data_root.glob("*.tmp"))
        assert h.counters()["persist_writes"] == 1

    def test_throttle_60s(self, data_root):
        h = Harness({CODE: _records()})
        with h.stream._lock:
            h.stream._last_codeset_m = h.stream._last_scan_m = h.clock.m
            h.stream._codes[CODE].inflight = True
            h.stream._dirty = True
        h.stream._tick(h.gen)
        assert h.submitted["side"].count("persist") == 1
        h.gen.side_inflight.clear()
        h.stream._persist(h.gen)
        with h.stream._lock:
            h.stream._dirty = True
        h.clock.advance(30)
        h.stream._tick(h.gen)
        assert h.submitted["side"].count("persist") == 1
        h.clock.advance(31)
        h.stream._tick(h.gen)
        assert h.submitted["side"].count("persist") == 2

    def test_closed_generation_does_not_write(self, data_root):
        h = Harness({CODE: _records()})
        h.gen.closed = True
        assert h.stream._persist(h.gen) is False
        h.stream._fetch_task(h.gen, CODE)
        assert not osm.shadow_file_path().exists()
        assert h.decisions() == [] and h.counters() == {}

    def test_corrupt_file_backed_up_and_reset(self, data_root, caplog):
        path = osm.shadow_file_path()
        path.write_text("{not json", encoding="utf-8")
        stream = osm.OfficialStream(fetch_raw=lambda code: _records())
        with caplog.at_level(logging.WARNING, logger=osm.logger.name):
            assert stream.start() is True
        stream.stop(timeout=3.0)
        backups = list(data_root.glob(f"{osm.SHADOW_FILE_NAME}.corrupt-*"))
        assert len(backups) == 1 and backups[0].read_text(encoding="utf-8") == "{not json"
        assert any("损坏" in r.getMessage() for r in caplog.records)
        assert json.loads(path.read_text(encoding="utf-8"))["schema"] == 1

    def test_restart_restores_counters_and_last(self, data_root):
        h = Harness({CODE: _records()})
        h.fetch()
        h.stream._persist(h.gen)
        h2 = Harness({CODE: _records()})
        with h2.stream._lock:
            h2.stream._install(h2.stream._load_file())
        h2.fetch()
        assert len(h2.decisions("actual")) == 1, "重启后同一 act 不重复记决策"
        assert h2.counters()["fetch_attempts"] == 2, "计数跨重启续增"

    def test_compaction_only_evicts_old_matches(self, data_root):
        h = Harness()
        now = h.clock.w
        old = now - osm.MATCH_RETENTION_SECONDS - 10
        decisions = []
        for i in range(2000):
            decisions.append({"id": i, "kind": "actual", "code": CODE, "status": "match", "seen_at": old,
                              "resolved_at": old})
        for i in range(1500):
            decisions.append({"id": 3000 + i, "kind": "actual", "code": CODE, "status": "match", "seen_at": now,
                              "resolved_at": now})
        for i in range(300):
            decisions.append({"id": 5000 + i, "kind": "actual", "code": CODE, "status": "mismatch",
                              "seen_at": old, "resolved_at": old})
        with h.stream._lock:
            h.stream._decisions = decisions
            h.stream._compact(now)
            kept = h.stream._decisions
        assert len(kept) == 1800
        assert all(not (d["status"] == "match" and d["seen_at"] == old) for d in kept)
        assert sum(d["status"] == "mismatch" for d in kept) == 300

    def test_hard_cap_keeps_open_decisions_last(self, data_root):
        h = Harness()
        now = h.clock.w
        decisions = [{"id": i, "kind": "actual", "code": CODE, "status": "superseded", "seen_at": now}
                     for i in range(2500)]
        decisions += [{"id": 9000 + i, "kind": "actual", "code": CODE, "status": "pending", "seen_at": now}
                      for i in range(1000)]
        with h.stream._lock:
            h.stream._decisions = decisions
            h.stream._compact(now)
            kept = h.stream._decisions
        assert len(kept) == osm.DECISIONS_MAX
        assert sum(d["status"] == "pending" for d in kept) == 1000

    def test_mismatches_capped_at_500_newest_kept(self, data_root):
        h = Harness()
        with h.stream._lock:
            for i in range(510):
                d = {"id": i, "kind": "actual", "code": CODE, "status": "pending", "date": f"d{i}", "seen_at": 0}
                h.stream._decisions.append(d)
                h.stream._resolve(d, "mismatch", h.clock.w, reason="t")
            assert len(h.stream._mismatches) == osm.MISMATCHES_MAX
            assert h.stream._mismatches[0]["id"] == 10
            assert h.stream._counters["mismatch_actual"] == 510


# ── 零写入 ───────────────────────────────────────────────────────────────────
def test_shadow_round_writes_only_shadow_file(data_root, monkeypatch):
    _store("alice", [_row(CODE, pending_sells=[dict(TestReconcileSettle.PENDING)]), _row(CODE2)])
    _save_cache({
        CODE: _cache_entry(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934"),
                           pending_estimates=copy.deepcopy(TestReconcilePair.SLOT)),
        CODE2: _cache_entry(_disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934")),
    })
    ncl.observe_batch({CODE: _disk_act("2026-10-09", base_day="2026-10-08", base_nav="1.0934")}, TODAY)
    ncl._reset_mem_cache()
    before = _data_fingerprint(data_root)
    monkeypatch.setattr(monitor_mod.FETCHER, "get_nav_raw", lambda code, page_size=3, **kw: _records())
    stream = osm.OfficialStream()
    assert stream.start() is True
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and stream.stats().get("fetch_attempts", 0) < 2:
            time.sleep(0.02)
        # 每只基金四类决策都至少干跑过一次
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not {"decisions_settle", "decisions_pair"} <= set(stream.stats()):
            time.sleep(0.02)
    finally:
        stream.stop(timeout=3.0)
    stats = stream.stats()
    assert stats["fetch_attempts"] >= 2
    assert {"decisions_actual", "decisions_ledger", "decisions_settle", "decisions_pair"} <= set(stats)
    after = _data_fingerprint(data_root)
    changed = {k for k in set(before) | set(after) if before.get(k) != after.get(k)}
    assert changed <= {osm.SHADOW_FILE_NAME, osm.SHADOW_FILE_NAME + ".lock"}, changed
    assert osm.SHADOW_FILE_NAME in changed


# ── lifespan ─────────────────────────────────────────────────────────────────
def test_lifespan_starts_and_stops_without_leaking_threads(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from web.main import app

    monkeypatch.setenv(osm.MODE_ENV, "shadow")
    monkeypatch.delenv(osm.BUILD_ROLE_ENV, raising=False)
    monkeypatch.setattr(monitor_mod.FETCHER, "get_nav_raw", lambda code, page_size=3, **kw: _records())
    monkeypatch.setattr(osm.STREAM, "_path_fn", lambda: tmp_path / osm.SHADOW_FILE_NAME)
    with TestClient(app):
        assert osm.STREAM.is_running()
    assert not osm.STREAM.is_running()
    assert not any(t.name == "fc-official-stream" and t.is_alive() for t in threading.enumerate())
    assert (tmp_path / osm.SHADOW_FILE_NAME).exists()


class TestSettleDeferral:
    """v1.14.3:结算日当天没有净值时结算顺延,流水记在其后最早的净值日名下 —— 影子的基线要覆盖那一天。"""

    def _defer_to(self, monkeypatch, day="2026-10-08", nav="1.0934"):
        monkeypatch.setattr(monitor_mod.FETCHER, "get_settle_nav",
                            lambda code, settle_date, *, session=None, on_request=None: (
                                (day, Decimal(nav)) if on_request is None or on_request() else None))

    def test_deferred_settle_is_predicted_on_the_actual_day_and_matches(self, data_root, monkeypatch):
        self._defer_to(monkeypatch)
        store = _store("alice", [_row(pending_sells=[_sell("2026-10-06")])])
        _save_cache({CODE: _cache_entry(_disk_act())})
        h = Harness({CODE: _records()})
        h.fetch()
        entry = h.decisions("settle")[0]["entries"][0]
        assert (entry["date"], entry["applied_date"], entry["nav"]) == ("2026-10-08", "2026-10-06", "1.0934")
        _store(store.username, [_row(history=[{**_sell_hist("2026-10-08", "1.0934"), "applied_date": "2026-10-06"}])])
        h.clock.advance(1)
        h.fetch()
        assert h.decisions("settle")[0]["status"] == "match"

    def test_older_row_on_the_deferred_day_is_not_taken_for_the_new_one(self, data_root, monkeypatch):
        """fix_incremental P2:顺延日上早就有一条同键旧流水;周期实际结算出的净值与预测不同,不得拿旧流水判 match。"""
        self._defer_to(monkeypatch)
        old = _sell_hist("2026-10-08", "1.0934")
        store = _store("alice", [_row(pending_sells=[_sell("2026-10-06")], history=[old])])
        _save_cache({CODE: _cache_entry(_disk_act())})
        h = Harness({CODE: _records()})
        h.fetch()
        entry = h.decisions("settle")[0]["entries"][0]
        assert (entry["date"], entry["nav"], entry["base_first"], entry["base_day"]) == ("2026-10-08", "1.0934", 1, 1)
        _store(store.username, [_row(history=[old, _sell_hist("2026-10-08", "1.0950")])])     # 周期按另一个净值结算
        h.clock.advance(1)
        h.fetch()
        settle = h.decisions("settle")[0]
        assert settle["status"] == "mismatch" and settle["reason"] == "settle_differs"

    def test_baseline_survives_a_restart(self):
        baseline = osm._settle_baseline(
            _row(history=[_sell_hist("2026-10-06", "1.08"), _sell_hist("2026-10-08", "1.0934"),
                          _sell_hist("2026-10-30", "1.2"), {"type": "buy", "date": "2026-10-08", "shares": "1", "nav": "1"}]),
            "sell|20261006|10|", 1.0)
        assert baseline["day"] == 1 and baseline["days"] == {"20261006": 1, "20261008": 1}     # 窗口外、别的类型都不算
        assert sum(baseline["full"].values()) == 2


class TestSettleVanish:
    """v1.14.3(fix_incremental P2):干跑预测「这一笔离开在途队列、不写流水」时也登记决策 ——
    此前不登记,周期照做之后被判成 pending_gone_unpredicted。"""

    def _prediction(self, day, amount="100.00"):
        return {"buy_amount": amount, "fee_rate": "0.0012", "buy_date": day, "src": "dca_prediction",
                "submitted_at": f"{day}T06:30:00+08:00", "retry_count": 0, "last_error": None, "cutoff_mode": None}

    def test_voided_landing_matches_real_settlement(self, data_root, monkeypatch):
        monkeypatch.setattr(monitor_mod.FETCHER, "get_settle_nav",
                            lambda code, settle_date, *, session=None, on_request=None: (
                                ("2026-10-08", Decimal("1.0934")) if on_request is None or on_request() else None))
        row = _row(pending_buys=[self._prediction("2026-10-06")], dca_voided=["2026-10-08"])
        store = _store("alice", [row])
        _save_cache({CODE: _cache_entry(_disk_act())})
        h = Harness({CODE: _records()})
        h.fetch()
        decision = h.decisions("settle")[0]
        assert decision["entries"][0]["vanish"]
        engine = monitor_mod.LiveMonitorEngine()
        assert engine._try_settle_pending(store.load_funds(), {CODE: _cache_entry(_disk_act())}, store) == []
        after = store.load_funds()[0]
        assert not after.get("pending_buys") and not after.get("history")
        h.clock.advance(1)
        h.scan()
        h.clock.advance(1)
        h.fetch()
        assert decision["status"] == "match"

    def test_dropped_dca_prediction_is_predicted_and_matched_not_missed(self, data_root, monkeypatch):
        # 10-06 休市那天的定投预判 + 10-08 自己的预判;10-06 顺延到 10-08,那天已有申购 → 不记
        monkeypatch.setattr(monitor_mod.FETCHER, "get_settle_nav",
                            lambda code, settle_date, *, session=None, on_request=None: (
                                ("2026-10-08", Decimal("1.0934")) if on_request is None or on_request() else None))
        holiday, regular = self._prediction("2026-10-06"), self._prediction("2026-10-08")
        store = _store("alice", [_row(pending_buys=[holiday, regular])])
        _save_cache({CODE: _cache_entry(_disk_act())})
        h = Harness({CODE: _records()})
        h.fetch()
        settle = h.decisions("settle")
        vanish = [d for d in settle if d["entries"][0].get("vanish")]
        booked = [d for d in settle if not d["entries"][0].get("vanish")]
        assert len(vanish) == 1 and vanish[0]["entries"][0]["pid"].startswith("buy|20261006|")
        assert [d["entries"][0]["date"] for d in booked] == ["2026-10-08"]
        # 周期照做:只落 10-08 一笔,两条在途都离开
        _store(store.username, [_row(history=[{"type": "buy", "date": "2026-10-08", "shares": Decimal("91.35"),
                                               "nav": Decimal("1.0934"), "fee_rate": Decimal("0.0012"),
                                               "src": "dca_prediction"}])])
        h.clock.advance(1)
        h.fetch()
        h.clock.advance(1)
        h.scan()
        h.clock.advance(1)
        h.fetch()
        assert h.counters().get("missed_settle", 0) == 0
        assert next(d for d in h.decisions("settle") if d["entries"][0].get("vanish"))["status"] == "match"

    def test_archived_entry_is_predicted_and_matched_not_missed(self, data_root, monkeypatch):
        """重试超限归档的在途买入:干跑同样预测它离开在途队列(原有路径,同一个缺口)。"""
        _gap_fetcher(monkeypatch, [], ["1.0800"])
        broken = {"buy_amount": "坏值", "fee_rate": "0.0012", "buy_date": "2026-10-06",
                  "submitted_at": "2026-10-05T10:00:00+08:00", "retry_count": monitor_mod.PENDING_BUY_MAX_RETRY - 1}
        store = _store("alice", [_row(pending_buys=[broken])])
        _save_cache({CODE: _cache_entry(_disk_act())})
        h = Harness({CODE: _records()})
        h.fetch()
        settle = h.decisions("settle")
        assert len(settle) == 1 and settle[0]["entries"][0]["vanish"] is True
        archived = {**broken, "retry_count": monitor_mod.PENDING_BUY_MAX_RETRY, "last_error": "ValueError: x"}
        _store(store.username, [_row(failed_pending_buys=[archived])])
        h.clock.advance(1)
        h.fetch()
        h.clock.advance(1)
        h.scan()
        h.clock.advance(1)
        h.fetch()
        assert h.counters().get("missed_settle", 0) == 0 and h.decisions("settle")[0]["status"] == "match"

    def test_vanish_decision_waits_while_the_entry_is_still_pending(self, data_root, monkeypatch):
        _gap_fetcher(monkeypatch, [], ["1.0800"])
        broken = {"buy_amount": "坏值", "fee_rate": "0.0012", "buy_date": "2026-10-06",
                  "submitted_at": "2026-10-05T10:00:00+08:00", "retry_count": monitor_mod.PENDING_BUY_MAX_RETRY - 1}
        _store("alice", [_row(pending_buys=[broken])])
        _save_cache({CODE: _cache_entry(_disk_act())})
        h = Harness({CODE: _records()})
        h.fetch()
        h.clock.advance(1)
        h.fetch()                                    # 盘上还挂着:不重复登记,也不结案
        settle = h.decisions("settle")
        assert len(settle) == 1 and settle[0]["status"] not in ("match", "mismatch")

    def test_archived_note_is_not_mistaken_for_a_pending_entry_without_fields(self, data_root, monkeypatch):
        """fix_incremental 第三轮(归档身份碰撞):非对象条目归档成的说明,按内容算出的身份与在途队列里同样没有日期、
        数量的对象条目相同。那条对象条目只是重试计数加一、仍在途,不得被登记成 vanish。"""
        _gap_fetcher(monkeypatch, [], ["1.0800"])
        bare = {"memo": "缺日期和金额", "retry_count": 0}
        note = {"original_type": "str", "raw": "'oops'", "last_error": "pending_buys 条目非 dict,无法解析"}
        pending_buys = osm.fund_sanitizer.FIELD_PENDING_BUYS
        assert osm._pid_of(pending_buys, note) == osm._pid_of(pending_buys, bare)
        store = UserStore("alice")
        store.ensure_dirs()
        store.funds_file.write_text(json.dumps({"_schema_version": config.FUNDS_SCHEMA_VERSION, "funds": [{
            "code": CODE, "name": "测试基金", "shares": "100", "cost": "1.0000", "total_cost": "100",
            "pending_buys": ["oops", bare]}]}), encoding="utf-8")
        _save_cache({CODE: _cache_entry(_disk_act())})
        h = Harness({CODE: _records()})
        for _ in range(3):
            h.fetch()
            h.clock.advance(1)
        h.scan()
        assert h.decisions("settle") == []
        assert h.counters().get("missed_settle", 0) == 0

    def test_non_object_entry_never_produces_vanish_decisions(self, data_root, monkeypatch):
        """fix_incremental 第二轮 P2:在途队列里混了一条不是对象的条目。干跑会把它归档成一条说明(没有日期、数量),
        算出来的身份不对应任何在途项 —— 不得为它登记 vanish(此前每次干跑都登记一条,而且立刻 match)。"""
        _gap_fetcher(monkeypatch, [], ["1.0800"])
        waiting = {"buy_amount": "100.00", "fee_rate": "0.0012", "buy_date": "2099-01-05",
                   "submitted_at": "2026-10-05T10:00:00+08:00", "retry_count": 0}
        store = UserStore("alice")
        store.ensure_dirs()
        store.funds_file.write_text(json.dumps({"_schema_version": config.FUNDS_SCHEMA_VERSION, "funds": [{
            "code": CODE, "name": "测试基金", "shares": "100", "cost": "1.0000", "total_cost": "100",
            "pending_buys": ["oops", waiting]}]}), encoding="utf-8")
        _save_cache({CODE: _cache_entry(_disk_act())})
        h = Harness({CODE: _records()})
        for _ in range(3):
            h.fetch()
            h.clock.advance(1)
        h.scan()
        assert h.decisions("settle") == []
        assert h.counters().get("missed_settle", 0) == 0


# ══ v1.15.5:宽限期、估值槽前态保留、上游回退、重启续接、逐披露日汇总、不重复写文件 ══════════════════
_OLD = dict(base_day="2026-10-08", base_nav="1.0934")
_SLOT = {"20261012": {"rate": 0.4, "nav_date": "20261012", "source": "拟合"}}


def _old_disk(slot=True):
    """盘上:净值停在 10-09,挂着 10-12 的待配对估值槽,入账账本基线 10-09。"""
    old = _disk_act("2026-10-09", **_OLD)
    extra = {"pending_estimates": copy.deepcopy(_SLOT)} if slot else {}
    _save_cache({CODE: _cache_entry(old, **extra)})
    ncl.observe_batch({CODE: old}, TODAY)
    ncl._reset_mem_cache()


def _cycle_new():
    """正式流程先到:写 10-12 净值、入账事件、完成配对(弹掉估值槽、写误差行)。"""
    row = {"date": "2026-10-12", "est_raw": 0.4, "official": 0.5, "diff": -0.1, "source": "拟合"}
    _save_cache({CODE: _cache_entry(_disk_act(), error_history=[row])})
    act, _ = monitor_mod.official_fetch.parse_official_records(_records())
    ncl.observe_batch({CODE: act}, TODAY)
    ncl._reset_mem_cache()


def _stale():
    return _records("2026-10-09", **_OLD)


def _bad(counters):
    return sorted(k for k in counters if k.startswith(("missed_", "mismatch_", "pair_unpredicted", "unconfirmed_")))


def _restart(h, records=None, codes=(CODE,), persist=True):
    """模拟重启 / 换进程:旧进程落盘,新进程从影子文件装回(假时钟接着走)。"""
    if persist:
        assert h.stream._persist(h.gen, final=True)
    h2 = Harness(h.records if records is None else records, codes=codes)
    h2.clock.w, h2.clock.m = h.clock.w, h.clock.m
    with h2.stream._lock:
        h2.stream._install(h2.stream._load_file())
    return h2


class TestPendingRate:
    @pytest.mark.parametrize("first_complete", ["cycle", "shadow", "timeout"])
    def test_disclosure_order_and_timeout(self, data_root, monkeypatch, first_complete):
        """重放 017481 相隔约 18 分钟的两种顺序，另验双方都等到上限。"""
        from core.valuation import official_guard

        old = _disk_act("2026-10-09", **_OLD)
        cache = {CODE: _cache_entry(old, pending_estimates=copy.deepcopy(_SLOT))}
        _old_disk()
        h = Harness({CODE: _records(rate="")})
        engine = monitor_mod.LiveMonitorEngine()
        monkeypatch.setattr(monitor_mod, "monotonic", h.clock.mono)
        rows = _records(rate="")
        monkeypatch.setattr(monitor_mod.FETCHER, "get_nav_raw", lambda *a, **kw: rows)

        def cycle():
            _, act, source = engine._fetch_nav_worker(CODE, cache)
            latest = {}
            engine._apply_official_candidate(cache, CODE, act, source, datetime.fromisoformat(TODAY).date(), latest)
            ncl.observe_batch(latest, TODAY)
            engine._record_error_history(cache[CODE], act["date"].replace("-", ""), act["rate"], "拟合", code=CODE, act=act)
            _save_cache(cache)
            return source

        # 第一次抓取就看到半成品。即使之前没抓到过，这时读到的盘上前态也能续接。
        h.fetch()
        assert h.st().last is None and not h.decisions()
        assert h.stream._due_m(h.st()) == h.clock.m + 300
        assert cycle() == official_guard.SOURCE_DISK_FALLBACK
        assert cache[CODE]["pending_estimates"] == _SLOT
        # 两边各自轮询。15 分钟时落后的那一方还看到半成品，另一方在第 18 分钟先抓到完整值。
        h.clock.advance(15 * 60)
        if first_complete != "shadow":
            h.fetch()
            assert not h.decisions()
        if first_complete != "cycle":
            assert cycle() == official_guard.SOURCE_DISK_FALLBACK
        if first_complete == "timeout":
            h.clock.advance(15 * 60)
        else:
            h.clock.advance(3 * 60)
            rows[0]["JZZZL"] = "0.50"
            h.records[CODE] = _records()
        if first_complete == "shadow":
            h.fetch()
            h.clock.advance(120)
            assert cycle() == official_guard.SOURCE_NETWORK
            h.scan()
        else:
            assert cycle() == official_guard.SOURCE_NETWORK
            h.scan()
            h.clock.advance(120)
            h.fetch()

        entry = cache[CODE]
        expected_rate = None if first_complete == "timeout" else 0.5
        assert entry["actual"]["rate"] == h.st().last["rate"] == expected_rate
        assert ncl.load_log()["funds"][CODE]["events"][-1]["rate"] == expected_rate
        assert "pending_estimates" not in entry
        if first_complete == "timeout":
            assert entry["official_rate_rejected"][0]["rule"] == "A1_nonfinite"
            assert not entry.get("error_history")
        else:
            assert entry["error_history"][0]["official"] == 0.5
            assert not entry.get("official_rate_rejected")
        h.clock.advance(GRACE)
        h.fetch()
        assert _bad(h.counters()) == []
        assert h.counters()["match_pair"] == h.counters()["match_ledger"] == 1
        assert h.stream._mismatches == [] and h.stream._unpredicted == []

    def test_failed_retry_uses_short_interval_and_original_deadline(self, data_root):
        h = Harness({CODE: _records(rate="")})
        h.fetch()
        first = h.clock.m
        h.records[CODE] = RuntimeError("upstream")
        for elapsed, due in [(300, 600), (600, 900), (1610, 1800), (1800, 2100)]:
            h.clock.advance(first + elapsed - h.clock.m)
            h.fetch()
            assert h.stream._due_m(h.st()) == first + due
        h.clock.advance(300)
        h.records[CODE] = _records(rate="")
        h.fetch()
        assert h.st().last["date"] == TODAY
        assert h.counters()["fetch_errors"] == 4

    @pytest.mark.parametrize("restart", [False, True])
    def test_missing_rate_after_full_keeps_decision_but_nav_revision_is_accepted(self, data_root, restart):
        full, _ = monitor_mod.official_fetch.parse_official_records(_records())
        _save_cache({CODE: _cache_entry(full)})
        h = Harness({CODE: _records()})
        h.fetch()
        if restart:
            h = _restart(h)
        h.records[CODE] = _records(rate="")
        h.records[CODE][1]["JZZZL"] = "1.01"
        h.fetch()
        h.clock.advance(1800)
        h.fetch()
        assert len(h.decisions("actual")) == 1 and h.st().last["rate"] == 0.5
        assert osm.official_window.pairable_rates(h.st().act)["20261009"] == 1.01
        h.records[CODE] = _records(rate="", nav="1.1100")
        h.fetch()
        assert len(h.decisions("actual")) == 2
        assert h.st().last["nav"] == "1.1100" and h.st().last["rate"] is None

    @pytest.mark.parametrize("on_disk", [True, False])
    @pytest.mark.parametrize("correction", [{"LJJZ": "1.28"}, {"FHFCZ": "0.03"}])
    def test_restart_never_lends_old_rate_to_revised_nav(self, data_root, on_disk, correction):
        full, _ = monitor_mod.official_fetch.parse_official_records(_records())
        if on_disk:
            _save_cache({CODE: _cache_entry(full)})
        h = Harness({CODE: _records()})
        h.fetch()
        h = _restart(h)
        h.records[CODE] = _records(rate="")
        h.records[CODE][0].update(correction)
        h.fetch()
        h.clock.advance(1800)
        h.fetch()
        assert h.st().last["rate"] is None

    def test_restart_restarts_timer_and_preserves_pre_disclosure_inputs(self, data_root):
        _old_disk()
        store = _store("alice", [_row(pending_sells=[_sell("2026-10-09")])])
        h = Harness({CODE: _records(rate="")})
        h.fetch()
        h.clock.advance(1200)
        h = _restart(h)
        h.fetch()
        h.clock.advance(600)
        h.fetch()
        assert h.st().last is None and not h.decisions()
        _cycle_new()
        _store(store.username, [_row(history=[_sell_hist("2026-10-09", "1.0945")])])
        h.clock.advance(300)
        h.records[CODE] = _records()
        h.fetch()
        assert h.counters()["match_pair"] == h.counters()["match_ledger"] == 1
        assert h.counters()["match_settle"] == 1
        assert _bad(h.counters()) == []


class TestLagGrace:
    """正式流程先拿到新净值、影子随后拿到的还是旧的(上游新旧反复):不是漏预测。宽限期内前态都留着,追上后照常预测、对账。"""

    def test_scan_then_one_stale_fetch_is_not_missed_and_all_three_still_verified(self, data_root):

        _old_disk()
        h = Harness({CODE: _stale()})
        h.fetch()
        _cycle_new()
        h.clock.advance(60)
        h.scan()
        h.clock.advance(60)
        h.fetch()                                    # 旧净值
        c = h.counters()
        assert _bad(c) == [] and c["lag_fetches"] == 1
        assert "20261012" in h.st().pair_orphans, "正式流程已弹掉、影子没决定的估值槽留着"
        h.clock.advance(300)
        h.records[CODE] = _records()
        h.fetch()                                    # 追上
        c = h.counters()
        assert _bad(c) == []
        assert c["match_actual"] == 2 and c["match_ledger"] == 1 and c["match_pair"] == 1
        assert c["late_actual"] == 1 and c["baseline_actual"] == 1
        assert h.st().pair_orphans == {} and "20261012" in h.st().pair_decided
        assert h.stream._mismatches == [] and h.stream._unpredicted == []

    def test_one_stale_fetch_without_scan_keeps_the_slot(self, data_root):

        _old_disk()
        h = Harness({CODE: _stale()})
        h.fetch()
        _cycle_new()
        h.clock.advance(300)
        h.fetch()                                    # 旧净值,中间没有全量扫描
        h.clock.advance(300)
        h.records[CODE] = _records()
        h.fetch()
        c = h.counters()
        assert _bad(c) == [] and c["match_pair"] == 1 and c["match_ledger"] == 1
        pair = h.decisions("pair")[0]
        assert pair["popped"] == ["20261012"] and pair["rows"][0]["est_raw"] == 0.4

    def test_still_behind_after_grace_is_missed_and_later_catch_up_is_recorded(self, data_root):
        _old_disk()
        h = Harness({CODE: _stale()})
        h.fetch()
        _cycle_new()
        h.clock.advance(60)
        h.scan()
        h.clock.advance(GRACE)
        h.fetch()                                    # 宽限期过了仍是旧净值:判漏记
        c = h.counters()
        assert c["missed_actual"] == 1 and c["missed_ledger"] == 1 and c["pair_unpredicted"] == 1
        assert c["ledger_resync"] == 1 and h.stream._unpredicted[-1]["reason"] == "lag_timeout"
        assert h.st().missed_days and h.st().accepted_ledger
        h.clock.advance(300)
        h.records[CODE] = _records()
        h.fetch()                                    # 之后追上:漏记不撤销,另记一次「追上」
        c = h.counters()
        assert c["missed_actual"] == 1 and c["missed_caught_up_actual"] == 1
        missed = [m for m in h.stream._mismatches if m["kind"] == "actual"]
        assert len(missed) == 1 and missed[0]["caught_up_at"] == h.clock.w
        assert h.st().missed_days == {}
        assert c["match_pair"] == 1, "估值槽还留着(不到 24 h),配对仍被核验"
        assert h.decisions("ledger")[0]["status"] == "missed" and len(h.decisions("ledger")) == 1

    def test_clues_with_an_outcome_are_dropped_and_judged_ones_stay_put(self, data_root):
        """「看到还没判」的登记落盘:影子追上后清掉;判过的在盘上期间保持原样(否则文件每轮都被改写)。"""
        _old_disk()
        h = Harness({CODE: _stale()})
        h.fetch()
        _cycle_new()
        h.clock.advance(60)
        h.scan()
        assert {key[0] for key in h.st().noticed} == {"actual", "ledger", "pair"}
        h.clock.advance(300)
        h.records[CODE] = _records()
        h.fetch()                                    # 追上:三项都有了着落
        assert h.st().noticed == {} and h.st().reported == set()

    def test_judged_clues_stay_put_so_the_file_is_not_rewritten(self, data_root):
        _old_disk()
        h = Harness({CODE: _stale()})
        h.fetch()
        _cycle_new()
        h.clock.advance(60)
        h.scan()
        h.clock.advance(GRACE)
        h.fetch()
        judged = dict(h.st().noticed)
        assert set(judged) == h.st().reported and len(judged) == 3
        assert h.stream._persist(h.gen) is True
        h.clock.advance(600)
        h.scan()
        assert h.st().noticed == judged
        assert h.stream._persist(h.gen) is False, "判过的登记不来回变,文件不重写"

    def test_slot_gone_without_any_trace_is_not_restored(self, data_root):
        """换锚清槽之类:盘上没有留下那一天任何结果痕迹,不是配对,影子不补回、不预测。"""
        _old_disk()
        h = Harness({CODE: _stale()})
        h.fetch()
        assert "20261012" in h.st().pair_slots
        _save_cache({CODE: _cache_entry(_disk_act())})          # 槽没了,也没有任何结果行
        h.clock.advance(300)
        h.records[CODE] = _records()
        h.fetch()
        assert h.decisions("pair") == [] and h.st().pair_slots == {} and h.st().pair_orphans == {}

    def test_unpredicted_with_no_slot_reason(self, data_root):
        """影子的净值已覆盖那一天、手里却没有那一天的估值槽(槽在两次抓取之间才出现又被配对):明细原因 no_slot。"""
        _old_disk(slot=False)
        h = Harness({CODE: _stale()})
        h.fetch()
        _cycle_new()
        h.clock.advance(60)
        h.records[CODE] = _records()
        h.fetch()
        h.clock.advance(GRACE)
        h.fetch()
        assert h.counters()["pair_unpredicted"] == 1
        assert h.stream._unpredicted[-1]["reason"] == "no_slot"


class TestUpstreamRegress:
    def test_older_response_after_newer_is_ignored(self, data_root):

        _save_cache({CODE: _cache_entry(_disk_act())})
        h = Harness({CODE: _records()})
        h.fetch()
        assert len(h.decisions("actual")) == 1
        h.clock.advance(300)
        h.records[CODE] = _stale()
        h.fetch()                                    # 上游回退
        c = h.counters()
        assert c["regress_ignored"] == 1 and len(h.decisions("actual")) == 1
        assert h.st().last["date"] == "2026-10-12", "已记下的净值日不倒退"
        assert h.st().act["date"] == "2026-10-09", "只按回退响应的净值日继续短间隔轮询"
        assert "superseded_actual" not in c
        h.clock.advance(300)
        h.records[CODE] = _records()
        h.fetch()                                    # 恢复
        assert len(h.decisions("actual")) == 1 and h.counters()["regress_ignored"] == 1
        day = h.stream.days()[osm._day_of(h.clock.w)]
        assert day["regress"] == 1

    def test_shadow_same_day_correction_requires_fresh_observation(self, data_root):
        h = Harness({CODE: _records()})
        h.fetch()
        old = dict(h.st().last)
        h.clock.advance(300)
        h.records[CODE] = _records(nav="1.1010", rate="0.59")
        h.fetch()
        assert h.st().last["nav"] == "1.1010"
        engine = monitor_mod.LiveMonitorEngine()
        cache = {CODE: {"actual": dict(h.st().last)}}
        assert not engine._apply_official_candidate(cache, CODE, old, "process_cache", datetime.fromisoformat(TODAY).date(), {})
        assert cache[CODE]["actual"]["nav"] == "1.1010"

    def test_same_guard_as_cycle_invalid_baseline_is_corrected(self, data_root):
        """与正式流程的日期守卫同一判据:已记下的那份基础无效(净值日晚于今天)时,更早的有效响应可以纠正它。"""
        h = Harness({CODE: _records("2026-10-20", base_day="2026-10-19")})     # TODAY = 2026-10-12
        h.fetch()
        h.clock.advance(300)
        h.records[CODE] = _records()
        h.fetch()
        assert "regress_ignored" not in h.counters() and h.st().last["date"] == "2026-10-12"


class TestRestartContinuity:
    """重启 / 换进程后接着旧进程的对账往下做:基线不重建、看到还没判的差异接着判、前态接着用(2026-11-13 设计标准)。"""

    def test_seen_but_not_judged_before_restart_is_verified_after(self, data_root):
        _old_disk()
        h = Harness({CODE: _stale()})
        h.fetch()
        _cycle_new()
        h.clock.advance(60)
        h.scan()                                     # 看到差异,还没判
        assert ("actual", "20261012") in h.st().noticed
        h2 = _restart(h, {CODE: _records()})
        st = h2.st()
        assert st.baseline_done and ("actual", "20261012") in st.noticed and "20261012" in st.pair_slots
        assert st.mirror_wm["d"] == "2026-10-09" and not st.mirror_ready
        h2.clock.advance(300)
        h2.fetch()
        c = h2.counters()
        assert _bad(c) == []
        assert c["match_actual"] == 2 and c["match_ledger"] == 1 and c["match_pair"] == 1

    def test_written_while_down_is_verified_not_absorbed(self, data_root):
        """原先:重启后把盘上现状当成新基线,停机前后正式流程写下的入账与配对再也不被核验,也不留任何记录。"""
        _old_disk()
        h = Harness({CODE: _stale()})
        h.fetch()
        assert h.stream._persist(h.gen, final=True)
        _cycle_new()                                 # 旧进程落盘之后、新进程第一次看盘之前写下
        h2 = _restart(h, {CODE: _records()}, persist=False)
        h2.clock.advance(300)
        h2.fetch()
        c = h2.counters()
        assert _bad(c) == []
        assert c["match_ledger"] == 1 and c["match_pair"] == 1 and c["match_actual"] == 2
        assert len(h2.st().handled_ledger) == 1 and "20261012" in h2.st().pair_decided

    def test_restart_does_not_restart_the_grace_clock_or_drop_the_clue(self, data_root):
        _old_disk()
        h = Harness({CODE: _stale()})
        h.fetch()
        _cycle_new()
        h.clock.advance(60)
        h.scan()
        h2 = _restart(h)
        h2.clock.advance(GRACE)
        h2.fetch()                                   # 宽限期从重启前第一次看到算起;仍是旧净值 → 判漏记
        c = h2.counters()
        assert c["missed_actual"] == 1 and c["missed_ledger"] == 1 and c["pair_unpredicted"] == 1
        h3 = _restart(h2)
        h3.clock.advance(300)
        h3.fetch()
        c = h3.counters()
        assert c["missed_actual"] == 1 and c["missed_ledger"] == 1 and c["pair_unpredicted"] == 1, "判过的不重复判"

    def test_shadow_first_then_restart_makes_no_duplicate_ledger_decision(self, data_root):
        _old_disk()
        h = Harness({CODE: _records()})
        h.fetch()                                    # 影子先看到新净值:入账预测在等正式流程
        assert len(h.decisions("ledger")) == 1
        h2 = _restart(h)
        h2.clock.advance(300)
        h2.fetch()
        assert len(h2.decisions("ledger")) == 1 and len(h2.decisions("actual")) == 1
        _cycle_new()
        h2.scan()
        c = h2.counters()
        assert _bad(c) == [] and c["match_ledger"] == 1 and c["decisions_ledger"] == 1

    def test_pending_settle_seen_before_restart_is_predicted_after(self, data_root):
        store = _store("alice", [_row(pending_sells=[_sell("2026-10-09")])])
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-08", base_day="2026-10-07", base_nav="1.0900"))})
        h = Harness({CODE: _records("2026-10-08", base_day="2026-10-07", base_nav="1.0900")})
        h.fetch()                                    # 净值未追上卖出日:只留下有待结算项的那一行
        assert h.decisions("settle") == []
        h2 = _restart(h, {CODE: _records()})
        row = h2.st().row_snapshots["alice"]
        assert isinstance(row["shares"], Decimal) and isinstance(row["pending_sells"][0]["sell_shares"], Decimal)
        assert h2.st().prev_pending["alice"] == Counter({"sell|20261009|10|2026-10-05T10:00:00+08:00": 1})
        _store(store.username, [_row(history=[_sell_hist("2026-10-09", "1.0945")])])   # 正式流程先结算
        h2.clock.advance(300)
        h2.fetch()
        c = h2.counters()
        assert _bad(c) == [] and h2.decisions("settle")[0]["status"] == "match"

    def test_schedule_resumes_instead_of_refetching_everything(self, data_root):
        h = Harness({CODE: _records()})
        h.fetch()
        h.clock.advance(120)
        h2 = _restart(h)
        st = h2.st()
        assert st.act == {"date": "2026-10-12"} and st.last_fetch_wall == h.st().last_fetch_wall
        assert st.fetched_m == h2.clock.m - 120, "到期时间从上次抓取时刻接着算,不是重启后全部立即重抓"
        assert h2.stream._due_m(st) > float("-inf")

    def test_backoff_resumes(self, data_root):
        h = Harness({CODE: _records()})
        h.fetch()
        h.records[CODE] = RuntimeError("boom")
        h.clock.advance(1)
        h.fetch()
        assert h.st().backoff_s == osm.BACKOFF_BASE_SECONDS
        h.clock.advance(20)
        h2 = _restart(h)
        assert h2.st().retry_m == pytest.approx(h2.clock.m + osm.BACKOFF_BASE_SECONDS - 20, abs=0.01)

    def test_file_written_before_v1_15_5_still_loads(self, data_root):
        """升级:旧文件没有续接字段 → 只这一次按原行为从盘上重建基线;混有基线样本的落后时长不再沿用;schema 号不变。"""
        legacy = {
            "schema": 1, "generation_started_at": 1.0, "pass_seq": 7, "next_id": 5,
            "counters": {"fetch_attempts": 9, "late_actual": 3, "match_actual": 3, "decisions_actual": 3},
            "codes": {CODE: {"next_due_wall": 1.0, "backoff_s": 0.0,
                             "last": {"date": "2026-10-09", "nav": "1.1000", "rate": 0.5, "base_nav": "1.0934",
                                      "base_date": "2026-10-08", "seen_at": 1.0},
                             "handled_ledger": {}, "handled_settle": {}, "settle_baselines": {}, "settle_claims": {},
                             "settle_active": {}, "history_seen": {}, "pair_decided": {"20261009": 1.0}}},
            "decisions": [{"id": 4, "status": "match", "kind": "actual", "code": CODE, "date": "2026-10-09",
                           "seen_at": 1.0, "resolved_at": 2.0}],
            "mismatches": [], "late_seconds": [2378.8, 2486.1, 2501.2],
        }
        osm.shadow_file_path().write_text(json.dumps(legacy), encoding="utf-8")
        _old_disk()
        h = Harness({CODE: _stale()})
        with h.stream._lock:
            h.stream._install(h.stream._load_file())
        st = h.st()
        assert h.stream._late == [] and h.counters()["late_actual"] == 3
        assert not st.baseline_done and st.mirror_wm is None and st.act is None
        h.fetch()
        assert st.baseline_done and st.mirror_wm["d"] == "2026-10-09"
        assert h.stream._persist(h.gen, final=True)
        saved = json.loads(osm.shadow_file_path().read_text(encoding="utf-8"))
        assert saved["schema"] == 1 and saved["late_v"] == osm.LATE_SAMPLES_VERSION and "days" in saved
        assert {"last", "handled_ledger", "pair_decided", "baseline", "mirror_wm", "pair_slots"} <= set(saved["codes"][CODE])

    def test_broken_continuity_state_for_one_fund_does_not_block_the_rest(self, data_root):
        _old_disk()
        h = Harness({CODE: _stale()})
        h.fetch()
        assert h.stream._persist(h.gen, final=True)
        path = osm.shadow_file_path()
        data = json.loads(path.read_text(encoding="utf-8"))
        data["codes"][CODE]["row_snapshots"] = {"alice": {"history": [{"shares": {"bad": 1}}], "shares": []}}
        data["codes"][CODE]["settle_restored"] = {"alice|x": [["pending_sells", {"sell_shares": []}, 1.0]]}
        data["codes"][CODE]["noticed"] = [["actual"], "junk", ["pair", "20261012", "not-a-number"]]
        path.write_text(json.dumps(data), encoding="utf-8")
        h2 = _restart(h, persist=False)
        assert CODE in h2.stream._codes and h2.st().last["date"] == "2026-10-09"
        h2.fetch()                                   # 不抛


class TestDayLedger:
    def test_retraction_keeps_original_and_final_after_eviction_and_restart(self, data_root, monkeypatch):
        h = Harness({CODE: _records()})
        day = osm._day_of(h.clock.w)
        orig = dict(nav_date="2026-10-09", nav="2.0000", base_nav="2.0000", booked_date=day)
        cancel = dict(nav_date=orig["nav_date"], revision_of=orig["nav_date"], replaces=orig, booked_date=day)
        final = dict(nav_date=day, nav="2.1000", base_nav="2.0000", booked_date=day)
        for events in ([orig], [cancel, final]):
            h.stream._add_decision(dict(kind="ledger", code=CODE, date=events[-1]["nav_date"],
                                        seen_at=h.clock.w, events=events))
        monkeypatch.setattr(osm, "DECISIONS_MAX", 1)
        h2 = _restart(h)
        saved = h2.stream.days()[day]["retractions"]
        assert len(h2.stream._decisions) == 1
        assert [item["events"] for item in saved.values()] == [[orig], [cancel, final]]

    def test_each_fund_each_disclosure_day_survives_compaction_and_restart(self, data_root):
        """决定明细上限 3000 条只够两天多;逐披露日汇总在淘汰之前先把每只基金的结果记下来,保留 DAYS_MAX 天。"""
        _old_disk()
        h = Harness({CODE: _stale()})
        h.fetch()
        _cycle_new()
        h.clock.advance(300)
        h.records[CODE] = _records()
        h.fetch()
        today = osm._day_of(h.clock.w)
        assert h.stream.days()[today]["codes"][CODE] == "mm-m"
        old_day = "2026-01-05"
        with h.stream._lock:
            for i in range(osm.DECISIONS_MAX + 40):
                h.stream._add_decision({"kind": "ledger", "code": f"{i:06d}x", "date": "2026-01-05",
                                        "seen_at": 1.0, "day": old_day})
                h.stream._resolve(h.stream._decisions[-1], "mismatch" if i == 0 else "match", 2.0)
        assert h.stream._persist(h.gen, final=True)
        assert len(h.stream._decisions) <= osm.DECISIONS_MAX
        saved = json.loads(osm.shadow_file_path().read_text(encoding="utf-8"))["days"]
        codes = saved[old_day]["codes"]
        assert len(codes) == osm.DECISIONS_MAX + 40, "被淘汰的决定也已记进当天的汇总"
        assert codes["000000x"] == "-x--" and codes["000001x"] == "-m--"
        assert saved[today]["codes"][CODE] == "mm-m"
        h2 = _restart(h, persist=False)
        assert h2.stream.days()[old_day]["codes"]["000000x"] == "-x--"

    def test_worst_result_wins_and_open_is_replaced_by_outcome(self, data_root):
        h = Harness({CODE: _records()})
        day = "2026-10-12"
        with h.stream._lock:
            h.stream._add_decision({"kind": "pair", "code": CODE, "date": "20261012", "seen_at": 1.0, "day": day})
            first = h.stream._decisions[-1]
        assert h.stream.days()[day]["codes"][CODE] == "---p"
        with h.stream._lock:
            h.stream._resolve(first, "match", 2.0)
        assert h.stream.days()[day]["codes"][CODE] == "---m"
        with h.stream._lock:
            h.stream._day_mark(day, CODE, "pair", "u")
            h.stream._add_decision({"kind": "pair", "code": CODE, "date": "20261012", "seen_at": 3.0, "day": day})
        assert h.stream.days()[day]["codes"][CODE] == "---u", "已登记的无预测不被之后的对上盖掉"

    def test_only_recent_days_are_kept(self, data_root):
        h = Harness({CODE: _records()})
        with h.stream._lock:
            for i in range(osm.DAYS_MAX + 10):
                h.stream._day_mark(f"2025-{1 + i // 28:02d}-{1 + i % 28:02d}", CODE, "actual", "m")
        days = h.stream.days()
        assert len(days) == osm.DAYS_MAX and min(days) == "2025-01-11"


class TestPersistOnlyWhenChanged:
    def test_unchanged_content_is_not_rewritten(self, data_root):
        _save_cache({CODE: _cache_entry(_disk_act())})
        h = Harness({CODE: _records()})
        h.fetch()
        path = osm.shadow_file_path()
        assert h.stream._persist(h.gen) is True
        before = path.read_bytes()
        h.clock.advance(300)
        h.fetch()                                    # 什么都没变,只多了一次抓取
        assert h.stream._dirty is True
        assert h.stream._persist(h.gen) is False and path.read_bytes() == before
        assert h.counters()["persist_skips"] == 1 and h.counters()["persist_writes"] == 1
        h.clock.advance(osm.PERSIST_SOFT_INTERVAL_SECONDS)
        h.fetch()
        assert h.stream._persist(h.gen) is True, "抓取次数 / 抓取时刻这类信息最多隔一段时间写一次"
        saved = json.loads(path.read_bytes())
        assert saved["counters"]["fetch_attempts"] == 3
        assert saved["codes"][CODE]["fetched_wall"] == h.st().last_fetch_wall

    def test_real_change_is_written_and_final_always_writes(self, data_root):
        _old_disk()
        h = Harness({CODE: _stale()})
        h.fetch()
        path = osm.shadow_file_path()
        assert h.stream._persist(h.gen) is True
        h.clock.advance(300)
        h.records[CODE] = _records()
        h.fetch()                                    # 新决定
        assert h.stream._persist(h.gen) is True
        before = path.stat().st_mtime_ns
        time.sleep(0.01)
        assert h.stream._persist(h.gen, final=True) is True and path.stat().st_mtime_ns != before

    def test_slot_value_change_alone_is_soft_but_new_slot_day_is_hard(self, data_root):
        _old_disk()
        h = Harness({CODE: _stale()})
        h.fetch()
        assert h.stream._persist(h.gen) is True
        entry = _cache_entry(_disk_act("2026-10-09", **_OLD),
                             pending_estimates={"20261012": {"rate": 0.41, "nav_date": "20261012", "source": "拟合"}})
        _save_cache({CODE: entry})                   # 同一天的估值槽数值刷新
        h.clock.advance(300)
        h.fetch()
        assert h.st().pair_slots["20261012"]["rate"] == 0.41
        assert h.stream._persist(h.gen) is False
        entry["pending_estimates"]["20261013"] = {"rate": 0.1, "nav_date": "20261013", "source": "拟合"}
        _save_cache({CODE: entry})                   # 多了一天的槽
        h.clock.advance(300)
        h.fetch()
        assert h.stream._persist(h.gen) is True


class TestVanishExtraRow:
    """「预测这笔离开在途队列、不写流水」的决定:v1.15.5 起还核正式流程没有为它多写一条流水。"""

    def _prediction(self, day, amount="100.00"):
        return {"buy_amount": amount, "fee_rate": "0.0012", "buy_date": day, "src": "dca_prediction",
                "submitted_at": f"{day}T06:30:00+08:00", "retry_count": 0, "last_error": None, "cutoff_mode": None}

    def _booked(self, shares="91.35"):
        return {"type": "buy", "date": "2026-10-08", "shares": Decimal(shares), "nav": Decimal("1.0934"),
                "fee_rate": Decimal("0.0012"), "src": "dca_prediction", "amount": Decimal("100.00")}

    def _start(self, monkeypatch, history=(), regular_amount="100.00"):
        monkeypatch.setattr(monitor_mod.FETCHER, "get_settle_nav",
                            lambda code, settle_date, *, session=None, on_request=None: (
                                ("2026-10-08", Decimal("1.0934")) if on_request is None or on_request() else None))
        store = _store("alice", [_row(pending_buys=[self._prediction("2026-10-06"),
                                                    self._prediction("2026-10-08", regular_amount)],
                                      history=list(history))])
        _save_cache({CODE: _cache_entry(_disk_act())})
        h = Harness({CODE: _records()})
        h.fetch()
        vanish = next(d for d in h.decisions("settle") if d["entries"][0].get("vanish"))
        return store, h, vanish

    def test_cycle_also_booked_the_dropped_one_is_mismatch(self, data_root, monkeypatch):
        store, h, vanish = self._start(monkeypatch)
        assert vanish["entries"][0]["base_qty"] == 0
        _store(store.username, [_row(history=[self._booked(), self._booked()])])     # 正式流程把该撤的那笔也记了
        h.clock.advance(1)
        h.scan()
        assert vanish["status"] == "mismatch" and vanish["reason"] == "vanish_but_history_written"
        booked = next(d for d in h.decisions("settle") if not d["entries"][0].get("vanish"))
        assert booked["status"] == "match"

    def test_a_matched_buy_of_another_amount_does_not_hide_the_extra_row(self, data_root, monkeypatch):
        """Review P1:本应撤掉的 100 元预判被记了流水,同时另一笔 200 元的正常买入已核对成功 —— 后者的认领不能拿来抵扣。"""
        store, h, vanish = self._start(monkeypatch, regular_amount="200.00")
        booked = next(d for d in h.decisions("settle") if not d["entries"][0].get("vanish"))
        entry = booked["entries"][0]
        assert osm._row_qty(entry, "buy") == "200" and vanish["entries"][0]["pid"].startswith("buy|20261006|100|")
        good = {"type": "buy", "date": entry["date"], "shares": Decimal(str(entry["shares"])),
                "nav": Decimal(str(entry["nav"])), "fee_rate": Decimal("0.0012"), "src": "dca_prediction",
                "amount": Decimal("200.00")}
        _store(store.username, [_row(history=[good, self._booked()])])     # 200 元正常落账;100 元本该撤掉却也记了
        h.clock.advance(1)
        h.scan()
        assert booked["status"] == "match"
        assert vanish["status"] == "mismatch" and vanish["reason"] == "vanish_but_history_written"

    def test_a_same_amount_sibling_still_waiting_holds_the_verdict(self, data_root, monkeypatch):
        """同账户还有预测同日同量流水的决定没结案:多出来的那条可能是它的,先等;它认领之后再判。"""
        store, h, vanish = self._start(monkeypatch)
        booked = next(d for d in h.decisions("settle") if not d["entries"][0].get("vanish"))
        other = dict(self._booked("90.00"), nav=Decimal("1.1000"))          # 同日同量,但不是影子预测的那一条
        _store(store.username, [_row(pending_buys=[self._prediction("2026-10-08")], history=[other])])
        h.clock.advance(1)
        h.scan()                                     # 10-06 那笔已离开;10-08 那笔还挂着、它的决定没结案
        assert booked["status"] == "pending" and vanish["status"] == "pending"
        _store(store.username, [_row(history=[other, self._booked()])])
        h.clock.advance(1)
        h.scan()
        assert booked["status"] == "match"
        assert vanish["status"] == "mismatch", "预测的那条被认领后,多出来的同日同量流水仍在"

    def test_cycle_dropped_it_as_predicted_is_match(self, data_root, monkeypatch):
        store, h, vanish = self._start(monkeypatch)
        _store(store.username, [_row(history=[self._booked()])])
        h.clock.advance(1)
        h.scan()
        assert vanish["status"] == "match" and _bad(h.counters()) == []

    def test_same_amount_row_that_was_already_there_does_not_count(self, data_root, monkeypatch):
        earlier = dict(self._booked("91.00"), src="manual")
        store, h, vanish = self._start(monkeypatch, history=[earlier])
        assert vanish["entries"][0]["base_qty"] == 1
        _store(store.username, [_row(history=[earlier, self._booked()])])
        h.clock.advance(1)
        h.scan()
        assert vanish["status"] == "match" and _bad(h.counters()) == []

    def test_decision_without_base_qty_keeps_the_old_rule(self, data_root, monkeypatch):
        store, h, vanish = self._start(monkeypatch)
        vanish["entries"][0].pop("base_qty")                                         # v1.15.5 之前留下的决定
        _store(store.username, [_row(history=[self._booked(), self._booked()])])
        h.clock.advance(1)
        h.scan()
        assert vanish["status"] == "match"


class TestLedgerPredecessorRevision:
    """前值修订(TODO 路线图 C:切写权前须有单测):同一净值日再次看到时,前一净值日的净值被上游改了 ——
    账本补一条前值那天的修订、再修订本日。影子与正式流程谁先看到,两边写下的都得一样。"""

    R0 = [{"FSRQ": "2026-10-08", "DWJZ": "1.0934", "LJJZ": "1.0934", "JZZZL": "0.20"},
          {"FSRQ": "2026-10-07", "DWJZ": "1.0912", "LJJZ": "1.0912", "JZZZL": "0.10"},
          {"FSRQ": "2026-10-06", "DWJZ": "1.0901", "LJJZ": "1.0901", "JZZZL": "0.10"}]
    R1 = [{"FSRQ": "2026-10-09", "DWJZ": "1.0945", "LJJZ": "1.0945", "JZZZL": "0.10"}, *R0[:2]]
    R2 = [{"FSRQ": "2026-10-12", "DWJZ": "1.1000", "LJJZ": "1.1000", "JZZZL": "0.50"}, *R1[:2]]
    R3 = [{"FSRQ": "2026-10-12", "DWJZ": "1.1000", "LJJZ": "1.1000", "JZZZL": "0.46"},
          {"FSRQ": "2026-10-09", "DWJZ": "1.0950", "LJJZ": "1.0950", "JZZZL": "0.15"}, R0[0]]

    @staticmethod
    def _cycle(records):
        act, _ = monitor_mod.official_fetch.parse_official_records(copy.deepcopy(records))
        ncl.observe_batch({CODE: act}, TODAY)
        ncl._reset_mem_cache()
        _save_cache({CODE: _cache_entry(act)})
        return act

    def _booked_through_r2(self):
        for records in (self.R0, self.R1, self.R2):
            self._cycle(records)
        return len(ncl.load_log_view((CODE,))["funds"][CODE]["events"])

    def _revision_events(self, before):
        events = ncl.load_log_view((CODE,))["funds"][CODE]["events"][before:]
        assert [(e["nav_date"], e.get("revision_of")) for e in events] == [("2026-10-09", "2026-10-09"),
                                                                            ("2026-10-12", "2026-10-12")]
        return events

    def test_shadow_first(self, data_root):
        before = self._booked_through_r2()
        h = Harness({CODE: self.R2})
        h.fetch()
        h.clock.advance(300)
        h.records[CODE] = self.R3
        h.fetch()                                    # 影子先看到前值被改
        decision = h.decisions("ledger")[-1]
        assert len(decision["events"]) == 2 and decision["status"] == "pending"
        self._cycle(self.R3)
        events = self._revision_events(before)
        h.scan()
        assert decision["status"] == "match" and _bad(h.counters()) == []
        assert [osm._sig(e) for e in decision["events"]] == [osm._sig(e) for e in events]

    def test_cycle_first(self, data_root):
        before = self._booked_through_r2()
        h = Harness({CODE: self.R2})
        h.fetch()
        self._cycle(self.R3)                         # 正式流程先看到
        self._revision_events(before)
        h.clock.advance(60)
        h.scan()
        h.clock.advance(300)
        h.records[CODE] = self.R3
        h.fetch()
        decision = h.decisions("ledger")[-1]
        assert len(decision["events"]) == 2 and decision["status"] == "match" and _bad(h.counters()) == []


# ══ v1.15.6:盘上的官方净值过了有效期也照样对账 ════════════════════════════════════════════════
_EXPIRED = cache_schema.ACTUAL.ttl_seconds + 3600


def _aged_disk(act, age=_EXPIRED, **extra):
    """盘上那份官方净值是 `age` 秒前写的,正式流程之后没再刷新这只基金(默认 5 小时:已过 4 小时有效期)。"""
    entry = _cache_entry(act, **extra)
    entry["actual_ts"] = time.time() - age
    _save_cache({CODE: entry})


def _day_records(day, nav, base_day, base_nav):
    return [{"FSRQ": day, "DWJZ": nav, "LJJZ": nav, "JZZZL": "0.10"},
            {"FSRQ": base_day, "DWJZ": base_nav, "LJJZ": base_nav, "JZZZL": "0.10"}]


class TestExpiredDiskActual:


    _CHAIN = [("2026-09-28", "1.0010", "2026-09-25", "1.0000"), ("2026-09-29", "1.0020", "2026-09-28", "1.0010"),
              ("2026-09-30", "1.0030", "2026-09-29", "1.0020"), ("2026-10-09", "1.0040", "2026-09-30", "1.0030"),
              ("2026-10-12", "1.0050", "2026-10-09", "1.0040")]

    def _chain(self):
        records = [_day_records(*step) for step in self._CHAIN]
        acts = [monitor_mod.official_fetch.parse_official_records(copy.deepcopy(r))[0] for r in records]
        return records, acts

    def test_read_disk_returns_the_expired_nav_and_keeps_the_dry_run_view(self, data_root):
        _aged_disk(_disk_act(), deviation={"fit_mae": 0.2}, deviation_ts=time.time() - 30 * 3600,
                   pending_estimates=copy.deepcopy(_SLOT))
        h = Harness({CODE: _records()})
        disk = h.stream._read_disk(CODE)
        assert osm._ymd(disk.actual["date"]) == "20261012" and disk.actual_fresh is False
        assert disk.entry_ts == pytest.approx(time.time() - _EXPIRED, abs=60)
        # 干跑用的 entry = 正式流程此刻读到的样子:过期字段不在,其余逐字段相同
        assert not {"actual", "actual_ts", "deviation", "deviation_ts"} & set(disk.entry)
        assert disk.entry == dict(config.load_cache_readonly_view((CODE,))[CODE])
        assert disk.entry["pending_estimates"] == _SLOT
        _save_cache({CODE: _cache_entry(_disk_act())})            # 正式流程刚刷新过
        disk = h.stream._read_disk(CODE)
        assert disk.actual_fresh is True and osm._ymd(disk.entry["actual"]["date"]) == "20261012"
        h.clock.advance(_EXPIRED)                                 # 有效期按影子自己的时钟算
        disk = h.stream._read_disk(CODE)
        assert disk.actual_fresh is False and "actual" not in disk.entry
        assert osm._ymd(disk.actual["date"]) == "20261012"
        _save_cache({CODE: {"actual": _disk_act(), "actual_ts": time.time() - _EXPIRED}})
        disk = h.stream._read_disk(CODE)                          # 只剩一份过期净值:干跑视图为空,对账仍读得到
        assert disk.entry is None and osm._ymd(disk.actual["date"]) == "20261012"

    def test_baseline_records_the_date_of_an_expired_disk_nav(self, data_root):
        """原先唯一会误记的情形:建基线时盘上净值已过期,基线记不下那一天;之后正式流程重抓(日期没变、只刷新时间戳),
        影子又一直没抓到那一天 → 过了宽限期被记成净值漏记。"""
        _aged_disk(_disk_act())
        h = Harness({CODE: _stale()})
        h.scan()                                     # 建基线:盘上 10-12,已过期
        assert h.st().base_actual_dates == {"20261012"}
        _save_cache({CODE: _cache_entry(_disk_act())})
        h.clock.advance(60)
        h.scan()
        h.clock.advance(GRACE)
        h.fetch()                                    # 影子拿到的一直是 10-09
        h.clock.advance(1)
        h.fetch()
        c = h.counters()
        assert _bad(c) == [] and ("actual", "20261012") not in h.st().noticed
        assert c["lag_fetches"] == 2

    def test_a_date_the_shadow_never_saw_is_judged_even_after_the_disk_nav_expired(self, data_root):
        """原先:正式流程写下新净值后 4 小时没再刷新,这段时间影子一直没见到那一天也不记漏记(看不到盘上那份)。"""
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-09", **_OLD))})
        h = Harness({CODE: _stale()})
        h.fetch()                                    # 基线 10-09
        _aged_disk(_disk_act())                      # 正式流程写了 10-12,之后 5 小时没再刷新
        h.clock.advance(60)
        h.scan()
        assert ("actual", "20261012") in h.st().noticed
        h.clock.advance(GRACE)
        h.fetch()                                    # 影子仍是 10-09
        c = h.counters()
        assert c["missed_actual"] == 1 and c["lag_fetches"] == 1

    def test_seeing_it_hours_after_the_cycle_is_matched_and_counted_late(self, data_root):
        """原先:盘上那份已过期 → 影子的决定一直挂着,等正式流程再刷新才对上且不计落后(或满 24 小时转未确认)。"""
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-09", **_OLD))})
        h = Harness({CODE: _stale()})
        h.fetch()
        _aged_disk(_disk_act())
        h.clock.advance(60)
        h.records[CODE] = _records()
        h.fetch()                                    # 影子比正式流程晚 5 小时才见到 10-12
        d = h.decisions("actual")[-1]
        assert d["status"] == "match" and "baseline" not in d
        c = h.counters()
        assert c["late_actual"] == 1 and _bad(c) == []
        assert h.stream.stats()["late_seconds_max"] >= _EXPIRED

    def test_same_day_difference_against_a_stale_disk_copy_is_not_a_mismatch(self, data_root):
        """盘上那份过期后也读得到了:正式流程 24 小时没再抓这只基金时,盘上留着的只是它上次看到的内容,不能判内容不一致。"""
        _save_cache({CODE: _cache_entry(_disk_act(nav="1.2000"))})
        h = Harness({CODE: _records()})
        h.fetch()
        h.clock.advance(osm.UNCONFIRMED_AFTER_SECONDS)
        h.scan()
        d = h.decisions("actual")[0]
        assert d["status"] == "unconfirmed" and "mismatch_actual" not in h.counters()
        fresh = _cache_entry(_disk_act())
        fresh["actual_ts"] = h.clock.w
        _save_cache({CODE: fresh})                   # 正式流程重抓,拿到的与影子一致
        h.scan()
        assert d["status"] == "match"

    def test_disk_date_older_than_every_remembered_date_is_not_judged_after_restart(self, data_root, monkeypatch):
        """「已见净值日」落盘只留最近几个。正式流程很久没刷新这只基金、影子又重启过:盘上那一天见没见过已无从得知,
        不登记、不判(盘上的净值过期后也读得到,才会碰到这种情形)。"""
        monkeypatch.setattr(osm, "SEEN_DATES_MAX", 2)
        records, acts = self._chain()
        _save_cache({CODE: _cache_entry(acts[0])})
        h = Harness({CODE: records[0]})
        h.fetch()                                    # 基线:09-28
        disk = _cache_entry(acts[1])
        disk["actual_ts"] = h.clock.w
        _save_cache({CODE: disk})                    # 正式流程写下 09-29,此后不再刷新这只基金
        for step in records[1:]:
            h.clock.advance(60)
            h.records[CODE] = step
            h.fetch()                                # 影子逐日见到 09-29 … 10-12
        assert h.decisions("actual")[1]["status"] == "match" and h.st().base_actual_dates == set()
        h.clock.advance(osm.MATCH_RETENTION_SECONDS + 60)    # 09-29 那条已对上的决定过了保留期
        assert h.st().seen_known_from == "", "同一进程里什么都没忘"
        h2 = _restart(h)
        assert h2.st().seen_dates == {"20260930", "20261009", "20261012"}
        assert h2.st().seen_known_from == "20261009", "落盘只留了最近 2 个:更早的那些重启后记不得"
        h2.scan()
        h2.clock.advance(GRACE)
        h2.fetch()
        assert h2.counters().get("missed_actual", 0) == 0
        assert ("actual", "20260929") not in h2.st().noticed
        assert _restart(h2).st().seen_known_from == "20261009", "这个起点随文件落盘,再重启不变"

    def test_disk_date_between_remembered_dates_is_still_judged(self, data_root):
        """上一条只拦「落在完整起点之前、无从得知」的日期:夹在影子见过的日期中间的那一天,它记得自己没见过,
        照旧登记、过宽限期仍没见到就判。"""
        records, acts = self._chain()
        _save_cache({CODE: _cache_entry(acts[0])})
        h = Harness({CODE: records[0]})
        h.fetch()                                    # 09-28
        h.clock.advance(60)
        h.records[CODE] = records[2]
        h.fetch()                                    # 影子直接见到 09-30(没见过 09-29)
        _aged_disk(acts[1])                          # 盘上是 09-29
        h.clock.advance(60)
        h.scan()
        assert ("actual", "20260929") in h.st().noticed
        h.clock.advance(GRACE)
        h.fetch()
        assert h.counters()["missed_actual"] == 1

    def test_state_with_an_empty_nav_baseline_from_v1_15_5_continues_without_false_missed(self, data_root):
        """v1.15.5 建基线时盘上净值已过期的基金,影子文件里的净值基线是空的。升级重启后盘上那一天影子见过:不登记、不判。"""
        _save_cache({CODE: _cache_entry(_disk_act())})
        h = Harness({CODE: _records()})
        h.fetch()                                    # 影子见过 10-12
        h.st().base_actual_dates.clear()
        _aged_disk(_disk_act())                      # 升级重启时盘上那份是过期的
        h2 = _restart(h)
        assert h2.st().baseline_done and h2.st().base_actual_dates == set()
        h2.scan()
        h2.clock.advance(GRACE)
        h2.fetch()
        assert _bad(h2.counters()) == [] and h2.st().noticed == {}

    def test_a_never_seen_date_older_than_everything_the_shadow_saw_is_still_judged(self, data_root):
        """Review 首轮 P2:影子从没见过、只是比它见过的日期都早的那一天,不是「记不得」。记忆完整(没被裁过)时照判。"""
        records, acts = self._chain()
        _save_cache({CODE: _cache_entry(acts[0])})
        h = Harness({CODE: records[2]})
        h.scan()                                     # 建基线:盘上 09-28;影子这段时间一次都没抓成
        _aged_disk(acts[1])                          # 正式流程写下 09-29,之后没再刷新
        h.clock.advance(60)
        h.scan()
        assert ("actual", "20260929") in h.st().noticed
        h.clock.advance(GRACE)
        h.fetch()                                    # 影子第一次抓成功,直接是 09-30:09-29 它从没见过
        assert h.st().seen_dates == {"20260930"} and h.st().seen_known_from == ""
        assert h.counters()["missed_actual"] == 1

    def test_a_never_seen_older_date_is_still_judged_after_restart(self, data_root):
        """同上,中间隔一次重启:已见净值日没被裁过,新进程记得的就是全部,比它们都早的那一天照判。"""
        records, acts = self._chain()
        _save_cache({CODE: _cache_entry(acts[0])})
        h = Harness({CODE: records[2]})
        h.fetch()                                    # 影子只见过 09-30(盘上 09-28 进基线)
        h2 = _restart(h)
        assert h2.st().seen_dates == {"20260930"} and h2.st().seen_known_from == ""
        _aged_disk(acts[1])                          # 盘上到了 09-29:影子从没见过
        h2.clock.advance(60)
        h2.scan()
        assert ("actual", "20260929") in h2.st().noticed
        h2.clock.advance(GRACE)
        h2.fetch()
        assert h2.counters()["missed_actual"] == 1

    def test_file_written_before_v1_15_6_cannot_vouch_for_dates_older_than_its_memory(self, data_root):
        """v1.15.5 及之前写的影子文件没有记「已见净值日从哪天起完整」(v1.15.5 才开始落盘已见净值日,之前见过的没留下):
        比文件里记得的日期都早的那一天见没见过无从得知,不登记、不判;这个起点装回后随文件落盘。"""
        records, acts = self._chain()
        _save_cache({CODE: _cache_entry(acts[3])})
        h = Harness({CODE: records[3]})
        h.fetch()                                    # 影子见过 10-09
        assert h.stream._persist(h.gen, final=True)
        path = osm.shadow_file_path()
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["codes"][CODE].pop("seen_from") == "", "本版写的文件:记忆从头完整"
        data["codes"][CODE]["baseline"]["actual"] = []           # v1.15.5 建基线时盘上净值已过期
        path.write_text(json.dumps(data), encoding="utf-8")
        _aged_disk(acts[1])                          # 盘上停在 09-29
        h2 = _restart(h, persist=False)
        assert h2.st().seen_known_from == "20261009"
        h2.scan()
        h2.clock.advance(GRACE)
        h2.fetch()
        assert h2.counters().get("missed_actual", 0) == 0 and ("actual", "20260929") not in h2.st().noticed
        assert _restart(h2).st().seen_known_from == "20261009"

    def test_a_clue_registered_before_restart_is_still_judged_after_the_history_was_trimmed(self, data_root, monkeypatch):
        """增量复审 P2:重启前已经登记「盘上这一天影子没见过」的线索(当时记忆完整)。落盘裁掉更早的已见净值日后,
        那一天落到了完整起点之前;重启后不能因此把线索搁下 —— 宽限期从重启前第一次看到算起,接着判。"""
        monkeypatch.setattr(osm, "SEEN_DATES_MAX", 2)
        records, acts = self._chain()
        _save_cache({CODE: _cache_entry(acts[0])})
        h = Harness({CODE: records[0]})
        h.fetch()                                    # 09-28
        for step in (records[2], records[3], records[4]):
            h.clock.advance(60)
            h.records[CODE] = step
            h.fetch()                                # 影子见到 09-30、10-09、10-12,从没见过 09-29
        _aged_disk(acts[1])                          # 盘上到了 09-29
        h.clock.advance(60)
        h.scan()
        first = h.st().noticed[("actual", "20260929")]
        h2 = _restart(h)                             # 落盘只留最近 2 个:起点前移到 10-09,09-29 落在它之前
        assert h2.st().seen_known_from == "20261009" and "20260929" not in h2.st().seen_dates
        h2.scan()
        assert h2.st().noticed[("actual", "20260929")] == first, "线索还在,首次看到的时刻不变"
        assert h2.counters().get("missed_actual", 0) == 0, "没到宽限期后的抓取,不判"
        h2.clock.advance(GRACE)
        h2.fetch()
        assert h2.counters()["missed_actual"] == 1
        h3 = _restart(h2)                            # 判过的不重复判,落盘内容不来回变
        before = json.loads(osm.shadow_file_path().read_text(encoding="utf-8"))["codes"][CODE]
        h3.scan()
        h3.clock.advance(GRACE)
        h3.fetch()
        assert h3.counters()["missed_actual"] == 1
        assert h3.stream._persist(h3.gen, final=True)
        after = json.loads(osm.shadow_file_path().read_text(encoding="utf-8"))["codes"][CODE]
        assert (after["noticed"], after["reported"]) == (before["noticed"], before["reported"])


@pytest.mark.parametrize("basis", ["nav", "event", None, "invalid"])
def test_mirror_basis_survives_restart(basis):
    day = "2026-10-12"
    act = {"date": day, "base_date": "2026-10-09", "nav": 1.01, "base_nav": 1.0,
           "rate": 5.0, "nav_event": False}
    previous = {"last_seen_date": act["base_date"], "last_seen_nav": 1.0, "events": []}
    mirror = ncl.plan_events({CODE: previous}, {CODE: act}, day).baseline[CODE]
    state = osm._CodeState(baseline_done=True, mirror_wm=osm._mirror_wm(mirror))
    state.base_ledger_sigs = {osm._sig(e) for e in mirror["events"]}
    if basis is None:
        state.mirror_wm.pop("basis")
    else:
        state.mirror_wm["basis"] = basis
    saved = json.loads(json.dumps(osm.OfficialStream._state_extra(state)))
    restored = osm._CodeState()
    osm.OfficialStream._install_extra(restored, saved, 0, 0)
    rebuilt = osm.OfficialStream()._rebuild_mirror(CODE, mirror, restored)
    assert rebuilt.get("last_seen_basis") == (basis if basis in ("nav", "event") else None)
    if basis == "nav":
        # 同日上游撤掉涨幅和事件标记，不能把已经排除的异常涨幅重新借回来。
        partial = {**act, "rate": None}
        partial.pop("nav_event")
        assert ncl.plan_events({CODE: rebuilt}, {CODE: partial}, day).appended == 0


def test_shadow_mutual_uses_one_token_and_never_fetches_directory(data_root, monkeypatch):
    from unittest.mock import Mock
    from core import hk_mutual

    code = "968998"
    key = "9999999998"
    _store("alice", [_row(code)])
    _save_cache({code: _cache_entry(_disk_act())})  # 未核验的旧 actual 不能阻止新官净
    h = Harness(codes=(code,))
    h.stream._fetch_raw_fn = None
    fake = Mock()
    monkeypatch.setattr(osm, "_shadow_session", lambda: fake)
    assert h.stream._fetch_raw(code, h.gen) == []
    fake.get.assert_not_called()
    row = {"FCODE": code, "HKFCODE": key, "CURRENCY": "人民币", "SHORTNAME": "示例分派"}
    hk_mutual._save(config.DATA_DIR / "hk_mutual" / "catalog.json", time.time(), [row])
    response = Mock(status_code=200, content=b"{}")
    response.json.return_value = {"Code": 1, "TotalCount": 1, "Data": [{**row, "PDATE": TODAY, "NAV": "1.23"}]}
    fake.get.return_value = response
    h.fetch(code)
    fake.get.assert_called_once()
    assert fake.get.call_args.kwargs["params"]["m"] == "MethodJZ"
    assert not fake.get.call_args.kwargs["allow_redirects"]
    assert len(h.decisions("actual")) == 1
    h.gen.stop_event.set()
    assert not h.stream._fetch_raw(code, h.gen)
    fake.get.assert_called_once()


# ── 配对旧槽自动归类 ─────────────────────────────────────────────────────────────
_SLOT_A = {"rate": 0.4, "nav_date": "20261012", "source": "拟合", "updated_at": "2026-10-12 14:50"}
_SLOT_B = {"rate": 0.45, "nav_date": "20261012", "source": "拟合", "updated_at": "2026-10-12 14:58"}


def _slot_disk(slot, *, ledger=True):
    """盘上:净值停在 10-09,挂着 10-12 估值槽的给定版本(正式流程每轮重写槽 = 换一版)。"""
    old = _disk_act("2026-10-09", **_OLD)
    _save_cache({CODE: _cache_entry(old, pending_estimates={"20261012": copy.deepcopy(slot)})})
    if ledger:
        ncl.observe_batch({CODE: old}, TODAY)
        ncl._reset_mem_cache()


def _cycle_pairs_with(est_raw, official=0.5):
    """正式流程拿到 10-12 官净:写净值、入账,按盘上当时那一版槽配对(弹槽、写误差行)。"""
    row = {"date": "2026-10-12", "est_raw": est_raw, "official": official,
           "diff": round(est_raw - official, 4), "source": "拟合"}
    _save_cache({CODE: _cache_entry(_disk_act(), error_history=[row])})
    act, _ = monitor_mod.official_fetch.parse_official_records(_records())
    ncl.observe_batch({CODE: act}, TODAY)
    ncl._reset_mem_cache()


_EVIDENCE = {"20261012": {
    "used": {"sig": "a" * 24, "rate": 0.4, "updated_at": "2026-10-12 14:50", "seq": 1, "at": 1.0, "from": "disk"},
    "later": [{"sig": "b" * 24, "rate": 0.45, "updated_at": "2026-10-12 14:58", "seq": 2, "at": 2.0}],
}}


def _pair_row(est_raw, official=0.5, day="2026-10-12"):
    return {"date": day, "est_raw": est_raw, "official": official,
            "diff": None if est_raw is None or official is None else round(est_raw - official, 4), "source": "拟合"}


class TestStaleSlotClassification:
    """配对不一致里「影子用的槽比正式流程配对时用的旧」的自动归类(大哥拍板的口径):原始计数照旧,归类另计。"""

    def _shadow_first(self, *, observe_later=True, paired_est=0.45, official=0.5):
        """影子先拿到 10-12 官净,按盘上 A 版槽预测 → 正式流程(还没拿到官净)把槽重写成 B 版 →(影子扫描看到 B 版)
        → 正式流程拿到官净,按盘上那一版配对。"""
        _slot_disk(_SLOT_A)
        h = Harness({CODE: _stale()})
        h.fetch()
        h.records[CODE] = _records()
        h.clock.advance(60)
        h.fetch()
        _slot_disk(_SLOT_B, ledger=False)
        if observe_later:
            h.clock.advance(60)
            h.scan()
        _cycle_pairs_with(paired_est, official)
        h.clock.advance(60)
        h.scan()
        return h

    def test_shadow_used_older_disk_slot_is_auto_classified(self, data_root):
        h = self._shadow_first()
        d = h.decisions("pair")[0]
        assert d["status"] == "mismatch" and d["reason"] == "pair_differs" and d["auto_class"] == osm.STALE_SLOT
        c = h.counters()
        assert c["mismatch_pair"] == 1 and c["stale_slot_pair"] == 1, "原始计数照旧,自动归类另计"
        assert _bad(c) == ["mismatch_pair"], "归类计数不另算一次例外"
        ev = d["stale_slot"][0]
        assert (ev["date"], ev["official_shadow"], ev["official_disk"], ev["est_shadow"], ev["est_disk"]) \
            == ("20261012", 0.5, 0.5, 0.4, 0.45)
        assert (ev["used"]["from"], ev["used"]["rate"], ev["used"]["updated_at"]) == ("disk", 0.4, "2026-10-12 14:50")
        assert (ev["paired"]["rate"], ev["paired"]["updated_at"]) == (0.45, "2026-10-12 14:58")
        assert ev["paired"]["seq"] > ev["used"]["seq"] and ev["paired"]["at"] > ev["used"]["at"], "按看到的先后作证"
        assert ev["used"]["sig"] == osm._sig(_SLOT_A) and ev["paired"]["sig"] == osm._sig(_SLOT_B)
        detail = h.stream._mismatches[-1]
        assert detail["auto_class"] == osm.STALE_SLOT and detail["stale_slot"] == d["stale_slot"]
        bucket = h.stream.days()[d["day"]]
        pos = osm._KIND_POS["pair"]
        assert bucket["codes"][CODE] == "mm-x", "原始标记照旧是不一致"
        assert bucket["codes_adj"][CODE] == "mm-s" and bucket[osm.STALE_SLOT] == 1
        assert bucket["codes_adj"][CODE][:pos] == bucket["codes"][CODE][:pos]

    def test_no_later_version_seen_is_not_classified(self, data_root):
        """影子没在正式流程配对之前看到过较新的那一版:顺序无从证明(不按任务结束时刻推断),照旧算例外。"""
        h = self._shadow_first(observe_later=False)
        d = h.decisions("pair")[0]
        assert d["status"] == "mismatch" and "auto_class" not in d and d["auto_class_skip"] == "no_later_version"
        c = h.counters()
        assert c["mismatch_pair"] == 1 and "stale_slot_pair" not in c
        bucket = h.stream.days()[d["day"]]
        assert bucket["codes"][CODE] == "mm-x" and "codes_adj" not in bucket and osm.STALE_SLOT not in bucket

    def test_revised_official_is_not_classified(self, data_root):
        h = self._shadow_first(official=0.51)
        d = h.decisions("pair")[0]
        assert d["status"] == "mismatch" and d["auto_class_skip"] == "official_differs"
        assert "stale_slot_pair" not in h.counters()

    def test_paired_estimate_must_be_a_version_seen_later(self, data_root):
        h = self._shadow_first(paired_est=0.47)
        d = h.decisions("pair")[0]
        assert d["status"] == "mismatch" and d["auto_class_skip"] == "later_version_differs"

    def test_slot_back_to_the_used_version_drops_earlier_later_versions(self, data_root):
        """A → B → A:B 不再是「影子最后一次看到 A 之后」的版本;之后正式流程按没看到的 B 版配对 → 证据不足。"""
        _slot_disk(_SLOT_A)
        h = Harness({CODE: _records()})
        h.fetch()
        _slot_disk(_SLOT_B, ledger=False)
        h.clock.advance(60)
        h.scan()
        assert [v["rate"] for v in h.decisions("pair")[0]["slot_evidence"]["20261012"]["later"]] == [0.45]
        _slot_disk(_SLOT_A, ledger=False)
        h.clock.advance(60)
        h.scan()
        item = h.decisions("pair")[0]["slot_evidence"]["20261012"]
        assert item["later"] == [] and item["used"]["reseen_at"] == h.clock.w
        _cycle_pairs_with(0.45)
        h.clock.advance(60)
        h.scan()
        d = h.decisions("pair")[0]
        assert d["status"] == "mismatch" and d["auto_class_skip"] == "no_later_version"

    def test_restored_slot_older_than_the_paired_one_is_auto_classified(self, data_root):
        """正式流程先配对:影子用上次抓取时的前态(A 版)补回预测;那之后扫描在盘上看到过 B 版,正式流程配的正是 B 版。"""
        _slot_disk(_SLOT_A)
        h = Harness({CODE: _stale()})
        h.fetch()                                     # 影子还拿着旧净值:前态记下 A 版槽
        assert h.st().pair_slot_seen["20261012"]["later"] == []
        _slot_disk(_SLOT_B, ledger=False)
        h.clock.advance(60)
        h.scan()
        seen = h.st().pair_slot_seen["20261012"]
        assert seen["sig"] == osm._sig(_SLOT_A) and [v["rate"] for v in seen["later"]] == [0.45]
        assert h.st().pair_slots["20261012"]["rate"] == 0.4, "只记证据,不改预测用的前态"
        _cycle_pairs_with(0.45)
        h.records[CODE] = _records()
        h.clock.advance(60)
        h.fetch()
        d = h.decisions("pair")[0]
        assert d["slot_evidence"]["20261012"]["used"]["from"] == "memory"
        assert d["rows"][0]["est_raw"] == 0.4 and d["status"] == "mismatch" and d["auto_class"] == osm.STALE_SLOT
        ev = d["stale_slot"][0]
        assert ev["used"]["seq"] < ev["paired"]["seq"] and ev["paired"]["rate"] == 0.45
        assert h.counters()["stale_slot_pair"] == 1

    def test_evidence_survives_restart(self, data_root):
        _slot_disk(_SLOT_A)
        h = Harness({CODE: _stale()})
        h.fetch()
        _slot_disk(_SLOT_B, ledger=False)
        h.clock.advance(60)
        h.scan()
        before = osm._jsonable(h.st().pair_slot_seen)
        h2 = _restart(h, {CODE: _records()})
        assert h2.st().pair_slot_seen == before
        saved = json.loads(osm.shadow_file_path().read_text(encoding="utf-8"))
        assert saved["codes"][CODE]["pair_slot_seen"] == before
        _cycle_pairs_with(0.45)
        h2.clock.advance(60)
        h2.fetch()
        d = h2.decisions("pair")[0]
        assert d["status"] == "mismatch" and d["auto_class"] == osm.STALE_SLOT
        h3 = _restart(h2)
        d3 = h3.decisions("pair")[0]
        assert d3["auto_class"] == osm.STALE_SLOT and d3["stale_slot"] == d["stale_slot"]
        assert h3.stream._mismatches[-1]["auto_class"] == osm.STALE_SLOT
        c = h3.counters()
        assert c["mismatch_pair"] == 1 and c["stale_slot_pair"] == 1
        bucket = h3.stream.days()[d["day"]]
        assert bucket["codes"][CODE][-1] == "x" and bucket["codes_adj"][CODE][-1] == "s" and bucket[osm.STALE_SLOT] == 1

    def test_open_decision_evidence_survives_restart(self, data_root):
        _slot_disk(_SLOT_A)
        h = Harness({CODE: _records()})
        h.fetch()
        h2 = _restart(h)
        _slot_disk(_SLOT_B, ledger=False)
        h2.clock.advance(60)
        h2.scan()
        h3 = _restart(h2)
        assert [v["rate"] for v in h3.decisions("pair")[0]["slot_evidence"]["20261012"]["later"]] == [0.45]
        _cycle_pairs_with(0.45)
        h3.clock.advance(60)
        h3.scan()
        assert h3.decisions("pair")[0]["auto_class"] == osm.STALE_SLOT

    def test_slot_observations_are_soft_content(self, data_root):
        """槽版本证据和槽前态一样是「软」信息:只有它变了不值得每分钟重写整个影子文件。"""
        _slot_disk(_SLOT_A)
        h = Harness({CODE: _stale()})
        h.fetch()
        with h.stream._lock:
            sig = h.stream._hard_sig(h.stream._snapshot(h.clock.w))
        _slot_disk(_SLOT_B, ledger=False)
        h.clock.advance(60)
        h.scan()
        with h.stream._lock:
            assert h.stream._hard_sig(h.stream._snapshot(h.clock.w)) == sig
            assert h.st().pair_slot_seen["20261012"]["later"]

    # ── 逐条判据(直接对账一条构造的决定)────────────────────────────────────
    def _judge(self, shadow_row, disk_rows, evidence=_EVIDENCE, popped=("20261012",)):
        h = Harness()
        with h.stream._lock:
            decision = {"kind": "pair", "code": CODE, "date": "20261012", "rows": [shadow_row],
                        "popped": list(popped), "seen_at": h.clock.w}
            if evidence is not None:
                decision["slot_evidence"] = copy.deepcopy(evidence)
            h.stream._add_decision(decision)
            d = h.stream._decisions[-1]
            h.stream._reconcile_pair(d, {}, disk_rows, h.clock.w, seq=9)
        return h, d

    def test_evidence_is_dropped_once_matched(self, data_root):
        _slot_disk(_SLOT_A)
        h = Harness({CODE: _records()})
        h.fetch()
        assert "slot_evidence" in h.decisions("pair")[0]
        _cycle_pairs_with(0.4)
        h.clock.advance(60)
        h.scan()
        d = h.decisions("pair")[0]
        assert d["status"] == "match" and "slot_evidence" not in d and "auto_class_skip" not in d

    def test_rule_positive(self, data_root):
        h, d = self._judge(_pair_row(0.4), [_pair_row(0.45)])
        assert d["status"] == "mismatch" and d["auto_class"] == osm.STALE_SLOT
        assert h.counters() == {"decisions_pair": 1, "mismatch_pair": 1, "stale_slot_pair": 1}

    @pytest.mark.parametrize("shadow_est, disk_est", [(None, 0.45), (0.4, None)])
    def test_rule_one_side_without_estimate(self, data_root, shadow_est, disk_est):
        _h, d = self._judge(_pair_row(shadow_est), [_pair_row(disk_est)])
        assert d["status"] == "mismatch" and d["auto_class_skip"] == "estimate_missing"

    def test_rule_both_estimates_empty_stays_as_today(self, data_root):
        """两边估值都为空:官方相同就是对上(与原先相同);官方不同仍是不一致,不归类。"""
        h, d = self._judge(_pair_row(None), [_pair_row(None)])
        assert d["status"] == "match" and "auto_class" not in d and "auto_class_skip" not in d
        h, d = self._judge(_pair_row(None), [_pair_row(None, official=0.6)])
        assert d["status"] == "mismatch" and "auto_class" not in d
        assert "stale_slot_pair" not in h.counters()

    def test_rule_revised_official(self, data_root):
        _h, d = self._judge(_pair_row(0.4), [_pair_row(0.45, official=0.52)])
        assert d["auto_class_skip"] == "official_differs"

    def test_rule_without_recorded_evidence(self, data_root):
        """旧版本记下的决定没有槽版本证据:按证据不足处理。"""
        _h, d = self._judge(_pair_row(0.4), [_pair_row(0.45)], evidence=None)
        assert d["status"] == "mismatch" and d["auto_class_skip"] == "no_slot_evidence"
        no_later = copy.deepcopy(_EVIDENCE)
        no_later["20261012"]["later"] = []
        _h, d = self._judge(_pair_row(0.4), [_pair_row(0.45)], evidence=no_later)
        assert d["auto_class_skip"] == "no_later_version"

    def test_rule_write_time_going_backwards_is_not_proof(self, data_root):
        backwards = copy.deepcopy(_EVIDENCE)
        backwards["20261012"]["later"][0]["updated_at"] = "2026-10-12 14:40"
        _h, d = self._judge(_pair_row(0.4), [_pair_row(0.45)], evidence=backwards)
        assert d["auto_class_skip"] == "later_version_differs"

    def test_rule_used_slot_must_be_the_one_the_shadow_predicted_from(self, data_root):
        other = copy.deepcopy(_EVIDENCE)
        other["20261012"]["used"]["rate"] = 0.41
        _h, d = self._judge(_pair_row(0.4), [_pair_row(0.45)], evidence=other)
        assert d["auto_class_skip"] == "used_slot_differs"

    @pytest.mark.parametrize("shadow_off, disk_off", [
        (None, None), (float("nan"), float("nan")), ("0.5", 0.5), (0.5, "0.5"), (0.5, None), (None, 0.5),
        (True, True), (0.5, "abc"), (float("inf"), float("inf")),
    ])
    def test_rule_official_must_be_the_same_valid_number(self, data_root, shadow_off, disk_off):
        """Review P1-6:两边官方涨幅都必须是有效数(空 / NaN / 无穷 / 不是数都算证据不足),不能拿「两边都空」当相同。"""
        h, d = self._judge({**_pair_row(0.4), "official": shadow_off}, [{**_pair_row(0.45), "official": disk_off}])
        assert d["status"] == "mismatch" and "auto_class" not in d and d["auto_class_skip"] == "official_invalid"
        assert "stale_slot_pair" not in h.counters()

    @pytest.mark.parametrize("shadow_off, disk_off", [(0.5, Decimal("0.50")), (1, 1.0)])
    def test_rule_official_compared_by_value(self, data_root, shadow_off, disk_off):
        _h, d = self._judge({**_pair_row(0.4), "official": shadow_off}, [{**_pair_row(0.45), "official": disk_off}])
        assert d["status"] == "mismatch" and d["auto_class"] == osm.STALE_SLOT

    @pytest.mark.parametrize("field, value", [
        ("seq", None), ("seq", "1"), ("seq", True), ("seq", -1), ("updated_at", None), ("updated_at", "14:50"),
        ("updated_at", "2026-10-12T14:50Z"), ("reseen_seq", None), ("reseen_seq", "2"),
    ])
    def test_rule_used_version_without_order_evidence(self, data_root, field, value):
        """Review P1-6:影子用的那一版缺轮次号 / 写入时刻(或认不出)→ 先后无从证明,不归类。"""
        evidence = copy.deepcopy(_EVIDENCE)
        evidence["20261012"]["used"][field] = value
        h, d = self._judge(_pair_row(0.4), [_pair_row(0.45)], evidence=evidence)
        assert d["status"] == "mismatch" and "auto_class" not in d and d["auto_class_skip"] == "used_order_missing"
        assert "stale_slot_pair" not in h.counters()

    @pytest.mark.parametrize("field, value", [
        ("seq", None), ("seq", 2.0), ("seq", "2"), ("updated_at", None), ("updated_at", "2026/10/12 14:58"),
    ])
    def test_rule_later_version_without_order_evidence(self, data_root, field, value):
        """较新的那一版估值对得上,但缺轮次号 / 写入时刻(或认不出):不算证据。"""
        evidence = copy.deepcopy(_EVIDENCE)
        evidence["20261012"]["later"][0][field] = value
        _h, d = self._judge(_pair_row(0.4), [_pair_row(0.45)], evidence=evidence)
        assert d["status"] == "mismatch" and "auto_class" not in d and d["auto_class_skip"] == "later_order_missing"

    @pytest.mark.parametrize("later_seq, reseen_seq", [(1, None), (0, None), (2, 2), (2, 3)])
    def test_rule_later_version_must_be_seen_in_a_later_pass(self, data_root, later_seq, reseen_seq):
        """较新的那一版必须在影子最后一次看到它用的那一版之后的一轮看到(轮次号严格更大;又看到过用的那一版时从那一轮算)。"""
        evidence = copy.deepcopy(_EVIDENCE)
        evidence["20261012"]["later"][0]["seq"] = later_seq
        if reseen_seq is not None:
            evidence["20261012"]["used"]["reseen_seq"] = reseen_seq
        _h, d = self._judge(_pair_row(0.4), [_pair_row(0.45)], evidence=evidence)
        assert d["status"] == "mismatch" and "auto_class" not in d and d["auto_class_skip"] == "later_version_differs"

    def test_rule_order_evidence_positive_variants(self, data_root):
        """同一分钟写入(时刻不倒退)、又看到过用的那一版之后才出现的较新版本、带秒的写法:都成立。
        估值对得上但缺证据的版本不挡住另一个证据齐全的版本。"""
        same_minute = copy.deepcopy(_EVIDENCE)
        same_minute["20261012"]["later"][0]["updated_at"] = "2026-10-12 14:50"
        after_reseen = copy.deepcopy(_EVIDENCE)
        after_reseen["20261012"]["used"]["reseen_seq"] = 3
        after_reseen["20261012"]["later"][0]["seq"] = 4
        seconds = copy.deepcopy(_EVIDENCE)
        seconds["20261012"]["later"][0]["updated_at"] = "2026-10-12 14:50:30"
        garbled_newest = copy.deepcopy(_EVIDENCE)
        garbled_newest["20261012"]["later"].append({"sig": "c" * 24, "rate": 0.45, "updated_at": None, "seq": 3, "at": 3.0})
        for evidence in (same_minute, after_reseen, seconds, garbled_newest):
            _h, d = self._judge(_pair_row(0.4), [_pair_row(0.45)], evidence=evidence)
            assert d["status"] == "mismatch" and d["auto_class"] == osm.STALE_SLOT, evidence
            assert d["stale_slot"][0]["paired"]["sig"] == "b" * 24

    def test_rule_popped_slot_difference(self, data_root):
        """影子判另一天「弹槽不入表」,正式流程却写了那一天的结果行:弹槽结果不同,不归类。"""
        h, d = self._judge(_pair_row(0.4), [_pair_row(0.45), _pair_row(0.2, day="2026-10-09")],
                           popped=("20261009", "20261012"))
        assert d["status"] == "mismatch" and d["auto_class_skip"] == "popped_differs"
        assert "stale_slot_pair" not in h.counters()

    def test_rule_other_rows_still_waiting(self, data_root):
        h = Harness()
        with h.stream._lock:
            h.stream._add_decision({"kind": "pair", "code": CODE, "date": "20261012", "seen_at": h.clock.w,
                                    "rows": [_pair_row(0.4), _pair_row(0.3, day="2026-10-13")],
                                    "popped": ["20261012", "20261013"], "slot_evidence": copy.deepcopy(_EVIDENCE)})
            d = h.stream._decisions[-1]
            h.stream._reconcile_pair(d, {}, [_pair_row(0.45)], h.clock.w, seq=9)
        assert d["status"] == "mismatch" and d["auto_class_skip"] == "rows_waiting"

    def test_days_adjusted_marks_keep_other_exceptions(self, data_root):
        """同一天同一只基金另有真不一致 / 无预测:扣除后这一位仍是例外。"""
        h = Harness()
        day = "2026-10-12"
        with h.stream._lock:
            for auto in (True, False):
                h.stream._add_decision({"kind": "pair", "code": CODE, "date": "20261012", "seen_at": 1.0, "day": day})
                d = h.stream._decisions[-1]
                if auto:
                    d["auto_class"] = osm.STALE_SLOT
                h.stream._resolve(d, "mismatch", 2.0)
                h.stream._fold_days()
                if auto:
                    assert h.stream._days[day]["codes_adj"][CODE] == "---s"
            assert h.stream._days[day]["codes"][CODE] == "---x" and h.stream._days[day]["codes_adj"][CODE] == "---x"
            h.stream._add_decision({"kind": "pair", "code": CODE2, "date": "20261012", "seen_at": 1.0, "day": day})
            d = h.stream._decisions[-1]
            d["auto_class"] = osm.STALE_SLOT
            h.stream._resolve(d, "mismatch", 2.0)
            h.stream._fold_days()
            assert h.stream._days[day]["codes_adj"][CODE2] == "---s"
            h.stream._day_mark(day, CODE2, "pair", "u")
            assert h.stream._days[day]["codes"][CODE2] == "---x" and h.stream._days[day]["codes_adj"][CODE2] == "---u"


# ── 模式切换边界(写权模式运行过之后再以影子模式启动)─────────────────────────────
def _write_period(root, now, *, stop=True):
    """用写权待办的真实接口登记一代写者(写权模式启动),`stop` 时正常收尾。返回代次。"""
    from core.engine import official_write_journal as owj
    journal = owj.Journal(lambda: root / owj.FILE_NAME)
    gen = journal.claim(pid=4242, now=now)
    if stop:
        assert journal.release(gen, now=now + 60)
    return gen


def _journal_file(root):
    from core.engine import official_write_journal as owj
    return root / owj.FILE_NAME


class TestModeBoundary:
    def _shadow_ahead(self):
        """影子先看到 10-12:净值 / 入账 / 配对三条决定都在等正式流程。"""
        _old_disk()
        h = Harness({CODE: _records()})
        h.fetch()
        opened = [d for d in h.decisions() if d["status"] in osm._OPEN]
        assert {d["kind"] for d in opened} == {"actual", "ledger", "pair"}
        assert h.stream._persist(h.gen, final=True)
        return h, opened

    def _written_in_write_mode(self):
        """写权模式下官净流自己写下 10-12 的净值、入账与配对(估值与影子当时的预测不同)。"""
        _cycle_pairs_with(0.33)

    @pytest.mark.parametrize("write_period", [True, False])
    def test_pre_boundary_decisions_are_closed_and_baseline_is_retaken(self, data_root, write_period):
        h, opened = self._shadow_ahead()
        gen = _write_period(data_root, h.clock.w) if write_period else None
        self._written_in_write_mode()
        h.clock.advance(3600)
        h2 = _restart(h, persist=False)
        h2.fetch()
        c = h2.counters()
        if not write_period:
            # 对照:没有写权期间,同样的盘面照常核对 —— 估值不同就是配对不一致。
            assert h2.stream._boundaries == [] and c["mismatch_pair"] == 1
            return
        ids = {d["id"] for d in opened}
        closed = [d for d in h2.decisions() if d["id"] in ids]
        assert len(closed) == 3 and all(d["status"] == "superseded" and d["reason"] == "mode_boundary" for d in closed)
        assert _bad(c) == [], "写权期间写下的事实只当基线,不拿切换前的预测去核"
        assert c["mode_boundaries"] == 1 and c["mode_boundary_closed"] == 3
        boundary = h2.stream._boundaries[-1]
        assert (boundary["reason"], boundary["writer_gen"], boundary["prev_gen"], boundary["closed"]) \
            == ("write_period", gen, None, 3)
        assert boundary["first_id"] == max(ids) + 1
        fresh = [d for d in h2.decisions() if d["id"] >= boundary["first_id"]]
        assert [(d["kind"], d.get("baseline"), d["status"]) for d in fresh] == [("actual", True, "match")]
        assert c["baseline_actual"] == 1 and "late_actual" not in c
        st = h2.st()
        assert st.baseline_done and "20261012" in st.base_history_dates and st.last["date"] == "2026-10-12"
        assert h2.stream._persist(h2.gen, final=True)
        saved = json.loads(osm.shadow_file_path().read_text(encoding="utf-8"))
        assert saved["write_gen"] == gen and saved["mode_boundaries"] == h2.stream._boundaries
        assert {d["id"] for d in saved["decisions"]} >= ids, "切换前的决定与明细原样保留"
        day = closed[0]["day"]
        assert h2.stream.days()[day]["codes"][CODE][0] != "p"
        assert all(ch in "-sbm" for ch in h2.stream.days()[day]["codes"][CODE])
        h3 = _restart(h2, persist=False)
        assert len(h3.stream._boundaries) == 1 and h3.counters()["mode_boundaries"] == 1, "同一代次不再切第二刀"
        assert h3.st().baseline_done

    def test_journal_is_only_read(self, data_root):
        h, _opened = self._shadow_ahead()
        gen = _write_period(data_root, h.clock.w)
        before = _data_fingerprint(data_root)
        loaded = osm.OfficialStream(fetch_raw=lambda code: _records())._load_file()
        assert loaded[osm._WRITE_MARKER_KEY] == {"state": "ok", "gen": gen}, "只带回写者代次"
        assert _data_fingerprint(data_root) == before
        _journal_file(data_root).unlink()
        assert osm.OfficialStream()._load_file()[osm._WRITE_MARKER_KEY] == {"state": "missing"}
        assert not _journal_file(data_root).exists()

    def test_marker_not_read_outside_shadow_mode(self, data_root, monkeypatch):
        _write_period(data_root, time.time())
        monkeypatch.setenv(osm.MODE_ENV, "1")
        assert osm._WRITE_MARKER_KEY not in osm.OfficialStream()._load_file()

    def test_unconfirmed_before_boundary_keeps_its_day_result(self, data_root):
        h = Harness({CODE: _records()})
        with h.stream._lock:
            h.stream._add_decision({"kind": "pair", "code": CODE, "date": "20261012", "seen_at": 1.0, "day": "2026-10-12"})
            h.stream._resolve(h.stream._decisions[-1], "unconfirmed", 2.0)
        assert h.stream.days()["2026-10-12"]["codes"][CODE] == "---c"
        assert h.stream._persist(h.gen, final=True)
        _write_period(data_root, h.clock.w)
        h2 = _restart(h, persist=False)
        d = h2.decisions("pair")[0]
        assert (d["status"], d["reason"], d["boundary_was"]) == ("superseded", "mode_boundary", "unconfirmed")
        assert h2.stream.days()["2026-10-12"]["codes"][CODE] == "---c", "边界收口不改写切换前已有的例外"

    def test_pre_boundary_prediction_does_not_vouch_for_later_rows(self, data_root):
        """切换前影子对 10-12 出过配对预测;切换后正式流程写下的 10-12 结果行影子没有预测 → 照常记无预测。"""
        h, _opened = self._shadow_ahead()
        _write_period(data_root, h.clock.w)
        _save_cache({CODE: _cache_entry(_disk_act("2026-10-09", **_OLD))})   # 写权期间槽被清掉,10-12 还没配对
        h.clock.advance(3600)
        h2 = _restart(h, {CODE: _stale()}, persist=False)
        h2.fetch()                                      # 重新取基线:盘上没有 10-12 的结果行
        _cycle_pairs_with(0.4)
        h2.clock.advance(60)
        h2.scan()
        h2.clock.advance(GRACE)
        h2.fetch()
        assert h2.counters()["pair_unpredicted"] == 1
        assert h2.stream._unpredicted[-1]["date"] == "20261012"

    def test_unreadable_journal_rebaselines_conservatively(self, data_root, caplog):
        h, opened = self._shadow_ahead()
        path = _journal_file(data_root)
        path.write_text("{not json", encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger=osm.logger.name):
            h2 = _restart(h, persist=False)
        assert any("读不出写权待办" in r.getMessage() for r in caplog.records)
        boundary = h2.stream._boundaries[-1]
        assert (boundary["reason"], boundary["writer_gen"]) == ("journal_unreadable", None)
        assert all(d["status"] == "superseded" for d in h2.decisions() if d["id"] in {x["id"] for x in opened})
        assert path.read_text(encoding="utf-8") == "{not json", "原件不动"
        path.write_text(json.dumps({"schema": 99, "writer": None}), encoding="utf-8")
        h3 = _restart(h2)
        assert h3.stream._boundaries[-1]["reason"] == "journal_unreadable"

    def test_missing_journal_is_a_plain_restart(self, data_root):
        h, opened = self._shadow_ahead()
        h2 = _restart(h, persist=False)
        assert h2.stream._boundaries == [] and h2.stream._write_gen == 0
        assert all(d["status"] == "pending" for d in h2.decisions() if d["id"] in {x["id"] for x in opened})
        assert h2.st().baseline_done
        assert h2.stream._persist(h2.gen, final=True)
        saved = json.loads(osm.shadow_file_path().read_text(encoding="utf-8"))
        assert "write_gen" not in saved and "mode_boundaries" not in saved, "从没切过的文件与原先相同"

    def test_journal_gone_after_a_seen_write_period_is_a_boundary(self, data_root):
        h, _opened = self._shadow_ahead()
        _write_period(data_root, h.clock.w)
        h2 = _restart(h, persist=False)
        h2.fetch()
        assert h2.stream._write_gen == 1
        _journal_file(data_root).unlink()
        h3 = _restart(h2)
        assert [b["reason"] for b in h3.stream._boundaries] == ["write_period", "journal_missing"]
        assert h3.stream._write_gen == 0 and h3.stream._boundaries[-1]["prev_gen"] == 1

    def test_journal_generation_going_backwards_is_a_boundary(self, data_root):
        """待办被重置(代次比影子记下的小):中间发生过什么说不清,按边界处理。"""
        h, _opened = self._shadow_ahead()
        _write_period(data_root, h.clock.w)
        _write_period(data_root, h.clock.w)
        h2 = _restart(h, persist=False)
        assert h2.stream._write_gen == 2
        from core.engine import official_write_journal as owj
        _journal_file(data_root).write_text(json.dumps({"schema": owj.SCHEMA, "version": 1, "writer": None,
                                                        "codes": {}, "tasks": {}, "settle": {}, "gaps": []}),
                                            encoding="utf-8")
        h3 = _restart(h2)
        boundary = h3.stream._boundaries[-1]
        assert (boundary["reason"], boundary["writer_gen"], boundary["prev_gen"]) == ("journal_reset", 0, 2)
        assert h3.stream._write_gen == 0

    def test_fresh_shadow_file_only_records_the_generation(self, data_root):
        gen = _write_period(data_root, time.time())
        h = Harness({CODE: _records()})
        with h.stream._lock:
            h.stream._install(h.stream._load_file())
        assert h.stream._boundaries == [] and h.stream._write_gen == gen and h.stream._segment_floor == 0

    def test_real_start_reads_marker_and_writes_only_shadow_file(self, data_root):
        _h, _opened = self._shadow_ahead()
        gen = _write_period(data_root, time.time())
        before = _data_fingerprint(data_root)
        stream = osm.OfficialStream(fetch_raw=lambda code: _records())
        assert stream.start() is True
        stream.stop(timeout=3.0)
        after = _data_fingerprint(data_root)
        changed = {k for k in set(before) | set(after) if before.get(k) != after.get(k)}
        assert changed <= {osm.SHADOW_FILE_NAME, osm.SHADOW_FILE_NAME + ".lock"}, changed
        saved = json.loads(osm.shadow_file_path().read_text(encoding="utf-8"))
        assert saved["write_gen"] == gen and saved["mode_boundaries"][-1]["reason"] == "write_period"


# ── 新增基金及时进入抓取 ───────────────────────────────────────────────────────
class Scheduler(Harness):
    """按 `_tick` 返回的睡眠时长推进时钟:旁路任务真执行(可延后若干秒生效)，抓取只记派发时刻并立即归还额度。"""

    def __init__(self, delay=0.0, **kwargs):
        super().__init__(codes=(), **kwargs)
        self.delay, self.queue, self.dispatched, self.jobs = delay, [], [], []
        self.stream._refresh_codes(self.gen)
        with self.stream._lock:
            self.stream._last_codeset_m = self.stream._last_scan_m = self.clock.m
        self.settle()

    def _pool(self, key, workers, name):
        harness = self

        class _Pool:
            def submit(self, fn, *args):
                if key == "fetch":
                    harness.dispatched.append((args[1], harness.clock.m))
                    harness.on_fetch(args[1])
                    harness.gen.admission.release()
                else:
                    harness.jobs.append((args[1], harness.clock.m))
                    harness.queue.append((harness.clock.m + harness.delay, fn, args))

        return _Pool()

    def on_fetch(self, code):
        with self.stream._lock:
            st = self.stream._codes[code]
            st.inflight, st.act, st.fetched_m, st.retry_m = False, {"date": "2026-10-12"}, self.clock.m, self.clock.m + 86400

    def run(self, seconds):
        end = self.clock.m + seconds
        while self.clock.m < end:
            wait = self.stream._tick(self.gen)
            while self.queue and self.queue[0][0] <= self.clock.m:
                _at, fn, args = self.queue.pop(0)
                fn(*args)
            self.clock.advance(min(wait, end - self.clock.m))

    def settle(self):
        self.run(1)

    def first(self, code, since):
        return next((at - since for c, at in self.dispatched if c == code and at >= since), None)


def _add_holding(root):
    _store("alice", [_row(CODE), _row(CODE2)])


def _add_watch(root):
    _store("alice", [_row(CODE), {"code": CODE2, "name": "自选", "shares": Decimal("0"), "cost": Decimal("0"),
                                      "total_cost": Decimal("0")}])


def _restore_backup(root):
    from web.services import ops_service
    payload = {"_schema_version": "1.0", "funds": [{"code": CODE2, "name": "备份", "shares": "10", "cost": "1"}]}
    ops_service.restore_from_uploaded_bytes("funds.json", json.dumps(payload).encode(), store=UserStore("alice"))


def _new_account(root):
    _store("bob", [_row(CODE2)])


@pytest.mark.parametrize("delay", [0.0, 5.0])
@pytest.mark.parametrize("offset", [0, 7, 14, 15, 29, 311, 599])
@pytest.mark.parametrize("change", [_add_holding, _add_watch, _restore_backup, _new_account])
def test_new_fund_is_dispatched_within_a_minute(data_root, change, offset, delay):
    _store("alice", [_row(CODE)])
    h = Scheduler(delay=delay)
    h.run(offset)
    since = h.clock.m
    change(data_root)
    h.run(60)
    assert h.first(CODE2, since) is not None and h.first(CODE2, since) <= 60


class SingleThreadScheduler(Scheduler):
    """每个线程池只有一条线程:前一个旁路任务没做完，后面排在同一条线程上的就得等。"""

    def _pool(self, key, workers, name):
        if key == "fetch":
            return super()._pool(key, workers, name)
        harness, busy = self, self.__dict__.setdefault("busy", {})

        class _Pool:
            def submit(self, fn, *args):
                cost = 90.0 if args[1] == "write" else 0.0
                busy[key] = max(busy.get(key, 0.0), harness.clock.m) + cost
                harness.queue.append((busy[key], fn, args))
                harness.queue.sort(key=lambda entry: entry[0])

        return _Pool()


@pytest.mark.parametrize("offset", [0, 14, 100, 311])
def test_slow_settlement_never_delays_a_new_fund(data_root, offset):
    """上游慢时，结算旁路逐笔取精确净值能占一分半钟;新增基金检查不排在它后面。"""
    _store("alice", [_row(CODE)])
    h = SingleThreadScheduler()
    h.stream._writer = SimpleNamespace(tick=lambda codes: None, stats=dict)
    h.run(offset)
    since = h.clock.m
    _add_holding(data_root)
    h.run(60)
    assert h.first(CODE2, since) is not None and h.first(CODE2, since) <= 60


@pytest.mark.parametrize("write_mode", [False, True])
def test_first_ever_fund_is_found_without_any_scheduled_code(data_root, write_mode):
    _store("alice", [])
    h = Scheduler()
    if write_mode:
        h.stream._writer = SimpleNamespace(tick=lambda codes: None, stats=dict)
    h.run(100)
    since = h.clock.m
    _add_holding(data_root)
    h.run(60)
    assert {code for code, _at in h.dispatched} == {CODE, CODE2} and h.first(CODE2, since) <= 60


def test_unchanged_holdings_cost_no_reload_and_full_check_still_removes(data_root, monkeypatch):
    _store("alice", [_row(CODE), _row(CODE2)])
    h = Scheduler()
    loads = []
    real = UserStore.load_funds_table
    monkeypatch.setattr(UserStore, "load_funds_table", lambda self: loads.append(self.username) or real(self))
    h.run(300)
    assert loads == [] and sum(job == "codeset_add" for job, _at in h.jobs) >= 15
    _store("alice", [_row(CODE)])
    loads.clear()
    h.run(200)
    assert set(h.stream._codes) == {CODE, CODE2} and len(loads) == 1       # 轻量检查只加不删
    h.run(osm.CODESET_REFRESH_SECONDS)
    assert set(h.stream._codes) == {CODE} and any(job == "codeset" for job, _at in h.jobs)


def test_delete_then_readd_keeps_backoff_until_really_removed(data_root):
    _store("alice", [_row(CODE), _row(CODE2)])
    h = Scheduler()
    st = h.st(CODE2)
    st.retry_m, st.backoff_s = h.clock.m + 900, 900
    _store("alice", [_row(CODE)])
    h.run(30)
    _store("alice", [_row(CODE), _row(CODE2)])
    since = h.clock.m
    h.run(30)
    assert h.st(CODE2) is st and st.backoff_s == 900 and h.first(CODE2, since) is None
    _store("alice", [_row(CODE)])
    h.run(osm.CODESET_REFRESH_SECONDS + 30)
    assert CODE2 not in h.stream._codes
    since = h.clock.m
    _store("alice", [_row(CODE), _row(CODE2)])
    h.run(60)
    assert h.first(CODE2, since) <= 60


def test_same_code_in_two_accounts_shares_one_fetch_and_survives_one_removal(data_root):
    _store("alice", [_row(CODE)])
    h = Scheduler()
    st, fetched = h.st(CODE), len(h.dispatched)
    _store("bob", [_row(CODE)])
    h.run(60)
    assert h.st(CODE) is st and len(h.dispatched) == fetched               # 已有官净，不重复抓
    assert h.stream._owner_codes["bob"] == {CODE}                          # 写后通知随即包含新账户
    _store("alice", [])
    h.run(2 * osm.CODESET_REFRESH_SECONDS)
    assert h.st(CODE) is st and h.stream._owner_codes == {"alice": set(), "bob": {CODE}}


def test_new_funds_obey_rate_limit_and_failure_backoff(data_root):
    """新增检查不另开抓取通道:一次加很多只仍受令牌桶约束，上游失败的仍按 60 / 120 / 240 秒退避。"""
    codes = [f"99{n:04d}" for n in range(12)]
    _store("alice", [])
    h = Scheduler(big_bucket=False)
    h.stream._bucket = osm._TokenBucket(2.0, h.clock.m)
    h.on_fetch = lambda code: h.stream._commit_failure(h.gen, code, 1.0) or setattr(h.stream._codes[code], "inflight", False)
    since = h.clock.m
    _store("alice", [_row(code) for code in codes])
    h.run(60)
    assert {code for code, _at in h.dispatched} == set(codes)
    per_second = Counter(int(at) for _code, at in h.dispatched)
    assert max(per_second.values()) <= 4
    h.run(500)
    times = [at - since for code, at in h.dispatched if code == codes[0]]
    gaps = [b - a for a, b in zip(times, times[1:])]
    assert len(gaps) >= 3 and all(gap >= limit for gap, limit in zip(gaps, (60, 120, 240)))
    assert h.calls == []                                                   # 检查过程本身不联网


def test_unreadable_account_does_not_hide_other_accounts_new_funds(data_root):
    _store("alice", [_row(CODE)])
    h = Scheduler()
    UserStore("alice").funds_file.write_text("{broken", encoding="utf-8")
    since = h.clock.m
    _store("bob", [_row(CODE2)])
    h.run(60)
    assert h.first(CODE2, since) <= 60 and CODE in h.stream._codes
    assert h.counters().get("codeset_unreadable", 0) == 0                  # 计数只随全量核对，不因检查变密而虚增
