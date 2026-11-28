"""T02 [②](v1.10.17):逐日补配走同一 entry 事务 —— CAS 冲突下补配结果不得落盘、不得盖掉并发写入。

A 批(v1.10.15)的多日官净逐日补配在 `_estimate_fund` 里直接改 entry(`error_history` /
`pending_estimates`),与本轮其它派生结果同一份 CacheSnapshot、同一次 `save_cache` 提交。
此前只有通用 CAS 测试(test_save_cache),没有「补配 + 并发写」的专用用例:
读快照 → 另一 writer 抢先提交同一 entry → 本快照带着补配结果提交 → 该 entry 必须判冲突
(磁盘保留 writer 的版本、无补配行),`_check_cache_commit` 抛 CacheConflictError 交给轮次协调层重跑。
"""
import json
from unittest.mock import patch

import pytest

from core import config
from core.engine.monitor import LiveMonitorEngine
from core.valuation.official_window import OFFICIAL_WINDOW_KEY

CODE = "000001"


def _item():
    return {"code": CODE, "name": "测试基金", "shares": 100.0, "cost": 1.0, "history": [], "pending_sells": []}


def _slot(day, rate):
    return {"rate": rate, "nav_date": day, "source": "拟合"}


ACT_WINDOW = {
    "rate": 0.3, "nav": 1.5, "base_nav": 1.49, "date": "2026-05-12",
    "base_date": "2026-05-11", "prev_rate": -0.2,
    OFFICIAL_WINDOW_KEY: {"20260508": 0.05, "20260509": 0.0, "20260511": -0.2, "20260512": 0.3},
}


def _initial_file():
    return {
        "_version": config.CACHE_VERSION,
        "_entry_versions": {CODE: 3},
        CODE: {
            "strategy": {"algo_id": "INDEX", "anchor": "sh000300", "desc": ""},
            "actual": ACT_WINDOW,
            "deviation": {"fit_mae": 0.2},
            "pending_estimates": {
                "20260508": _slot("20260508", 0.1),
                "20260509": _slot("20260509", 0.2),
                "20260511": _slot("20260511", 0.8),
            },
        },
    }


def _setup(tmp_path, monkeypatch):
    cache_file = tmp_path / "cache.json"
    cache_file.write_text(json.dumps(_initial_file()), encoding="utf-8")
    monkeypatch.setattr(config, "CACHE_FILE", cache_file)
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    return cache_file


def _backfill_on(cache):
    eng = LiveMonitorEngine()
    with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=0.4):
        eng._estimate_fund(
            _item(), cache, prices={}, bond_avg={}, max_price_date="20260513", is_overseas_keys=set(),
        )
    return cache[CODE]


class TestBackfillUnderCasConflict:
    def test_backfill_computed_on_stale_snapshot_is_rejected_at_commit(self, tmp_path, monkeypatch):
        cache_file = _setup(tmp_path, monkeypatch)

        # ① 本轮读快照(entry 版本 3),锁外算补配:三个中间日配上官净
        mine = config.load_cache()
        entry = _backfill_on(mine)
        assert [h["date"] for h in entry["error_history"]] == ["2026-05-08", "2026-05-09", "2026-05-11"]

        # ② 另一 writer 抢先提交同一 entry(如另一进程 / 结算路径改了 strategy_ts):版本 3 → 4
        other = config.load_cache()
        other[CODE]["strategy_ts"] = 999.0
        other[CODE]["marker"] = "other-writer"
        config.save_cache(other)
        assert json.loads(cache_file.read_text(encoding="utf-8"))["_entry_versions"][CODE] == 4

        # ③ 本轮带着补配结果提交:entry 判冲突,不写盘
        conflicts = config.save_cache(mine)
        assert conflicts == {CODE}
        assert mine.conflicts == {CODE}
        on_disk = json.loads(cache_file.read_text(encoding="utf-8"))
        assert on_disk[CODE]["marker"] == "other-writer"            # writer 的版本原样保留
        assert "error_history" not in on_disk[CODE]                # 补配行没有半路落盘
        assert set(on_disk[CODE]["pending_estimates"]) == {"20260508", "20260509", "20260511"}
        assert on_disk["_entry_versions"][CODE] == 4                # 版本不再递增

        # ④ 轮次协调层收到冲突信号,禁止继续持久化派生结果
        with pytest.raises(config.CacheConflictError):
            LiveMonitorEngine._check_cache_commit(mine)

    def test_backfill_on_fresh_snapshot_commits_and_bumps_version(self, tmp_path, monkeypatch):
        cache_file = _setup(tmp_path, monkeypatch)
        mine = config.load_cache()
        _backfill_on(mine)
        assert config.save_cache(mine) == set()
        on_disk = json.loads(cache_file.read_text(encoding="utf-8"))
        assert [h["date"] for h in on_disk[CODE]["error_history"]] == ["2026-05-08", "2026-05-09", "2026-05-11"]
        assert on_disk["_entry_versions"][CODE] == 4
        LiveMonitorEngine._check_cache_commit(mine)                  # 无冲突不抛

    def test_retry_from_reloaded_snapshot_backfills_once_over_writer_state(self, tmp_path, monkeypatch):
        """冲突后按协调层语义重读快照再算:补配基于 writer 之后的状态重做,每个日期只配一次。"""
        cache_file = _setup(tmp_path, monkeypatch)
        stale = config.load_cache()
        _backfill_on(stale)
        other = config.load_cache()
        other[CODE]["marker"] = "other-writer"
        config.save_cache(other)
        assert config.save_cache(stale) == {CODE}

        retry = config.load_cache()
        assert retry[CODE]["marker"] == "other-writer"
        _backfill_on(retry)
        assert config.save_cache(retry) == set()
        on_disk = json.loads(cache_file.read_text(encoding="utf-8"))
        assert on_disk[CODE]["marker"] == "other-writer"
        assert [h["date"] for h in on_disk[CODE]["error_history"]] == ["2026-05-08", "2026-05-09", "2026-05-11"]
        assert on_disk["_entry_versions"][CODE] == 5
