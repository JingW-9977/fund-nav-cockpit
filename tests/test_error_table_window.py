"""A 批(方案 §3.2「迟到写入与 30 条窗口」):四张误差表按净值日保留最新窗口。

补配把更早的净值日 append 到尾部时,旧 `[-30:]` 会把头部更新的日期永久挤掉;新规则按
独立日期保留最新 30 个、同日保留先写入的行、脏行视同最旧。四表分别验证。
"""
import json
from datetime import date, timedelta

import pytest

from core.valuation import evaluation
from core.valuation.constants import _CANDIDATE_FORMULA_VERSIONS, _ERROR_HISTORY_MAX
from core.valuation.holding_basket import FORMULA_VERSION, MODEL_NAME

MAX = _ERROR_HISTORY_MAX
START = date(2026, 3, 1)


def _day(i):
    return (START + timedelta(days=i)).strftime("%Y%m%d")


def _dash(i):
    return (START + timedelta(days=i)).strftime("%Y-%m-%d")


def _row(i, **extra):
    return {"date": _dash(i), "est": float(i), "official": 0.0, "diff": float(i), **extra}


def _dates(rows):
    return [r.get("date") for r in rows]


class TestRetainLatestWindow:
    def test_full_table_plus_older_samples_keeps_same_date_set(self):
        rows = [_row(i) for i in range(10, 10 + MAX)]            # 满 30
        before = set(_dates(rows))
        rows_plus = rows + [_row(i) for i in range(0, 5)]        # 补 5 个早于全部现存日期
        out = evaluation._retain_latest_window(rows_plus)
        assert set(_dates(out)) == before
        assert len(out) == MAX

    def test_newer_date_enters_and_oldest_leaves(self):
        rows = [_row(i) for i in range(0, MAX)] + [_row(40)]     # 满 30 后再进一个更新的
        out = evaluation._retain_latest_window(rows)
        assert _dash(0) not in _dates(out) and _dash(40) in _dates(out) and len(out) == MAX

    def test_late_middle_date_enters_window(self):
        gap_rows = [_row(i) for i in range(0, MAX) if i != 15] + [_row(40)]   # 15 缺席,满 30
        out = evaluation._retain_latest_window(gap_rows + [_row(15)])        # 迟到的中间日
        assert _dash(15) in _dates(out)
        assert _dash(0) not in _dates(out)                                    # 最旧被裁
        assert len(out) == MAX

    def test_same_day_duplicates_keep_first_and_do_not_consume_capacity(self):
        rows = [_row(i) for i in range(0, MAX)]
        dup = _row(5, est=99.0)
        out = evaluation._retain_latest_window(rows + [dup, dup])
        assert len(out) == MAX
        assert [r for r in out if r["date"] == _dash(5)][0]["est"] == 5.0   # 先来者
        assert set(_dates(out)) == set(_dates(rows))

    def test_compact_and_dash_dates_are_same_day(self):
        rows = [{"date": _dash(3), "diff": 1.0}, {"date": _day(3), "diff": 2.0}]
        out = evaluation._retain_latest_window(rows)
        assert out == [{"date": _dash(3), "diff": 1.0}]

    @pytest.mark.parametrize("dirty", [None, "", "x", 20260301, {"a": 1}, ["2026-03-01"]])
    def test_dirty_rows_kept_when_room_and_cut_first_when_full(self, dirty):
        undated = {"date": dirty, "diff": 1.0}
        small = [_row(0), undated, _row(1)]
        assert evaluation._retain_latest_window(small) == small          # 未满:原位保留
        full = [undated] + [_row(i) for i in range(0, MAX)]
        out = evaluation._retain_latest_window(full)
        assert undated not in out and len(out) == MAX                     # 满:脏行最先裁
        assert evaluation._retain_latest_window([_row(0), 42, "str"]) == [_row(0), 42, "str"]

    def test_input_order_does_not_change_kept_date_set(self):
        rows = [_row(i) for i in range(0, MAX + 10)]
        forward = evaluation._retain_latest_window(rows)
        backward = evaluation._retain_latest_window(list(reversed(rows)))
        assert set(_dates(forward)) == set(_dates(backward)) == {_dash(i) for i in range(10, MAX + 10)}
        # 保持各自 append 相对顺序,不重排
        assert _dates(backward) == list(reversed(_dates(forward)))

    def test_bounds(self):
        assert evaluation._retain_latest_window(None) == []
        assert evaluation._retain_latest_window([_row(0)], max_n=0) == []
        assert evaluation._retain_latest_window([_row(i) for i in range(5)], max_n=2) == [_row(3), _row(4)]


def _pending_entry(i, *, rate=0.5, with_candidates=True, with_shadow=True, with_model=True):
    slot = {"rate": rate, "nav_date": _day(i), "source": "混合"}
    if with_candidates:
        slot["candidates"] = {"fit": rate + 0.1}
        slot["candidate_versions"] = dict(_CANDIDATE_FORMULA_VERSIONS)
    if with_shadow:
        slot["shadow"] = {"sz399987": rate + 0.2}
    if with_model:
        slot["model_shadow"] = {MODEL_NAME: {"rate": rate + 0.3, "formula_version": FORMULA_VERSION}}
    return slot


def _pair(entry, i, official=0.0, **kw):
    entry.setdefault("pending_estimates", {})[_day(i)] = _pending_entry(i, **kw)
    return evaluation.record_error_history(entry, _day(i), official, "混合")


def _all_tables(entry):
    return {
        "error_history": entry["error_history"],
        "candidate_errors/fit": entry["candidate_errors"]["fit"],
        "shadow_errors": entry["shadow_errors"]["sz399987"],
        "model_shadow_errors": entry["model_shadow_errors"][MODEL_NAME],
    }


class TestFourTablesIntegration:
    def _full_entry(self):
        entry = {}
        for i in range(10, 10 + MAX):
            assert _pair(entry, i) is True
        for name, rows in _all_tables(entry).items():
            assert len(rows) == MAX, name
        return entry

    def test_backfilling_older_dates_never_evicts_newer_ones(self):
        entry = self._full_entry()
        before = {k: set(_dates(v)) for k, v in _all_tables(entry).items()}
        for i in range(0, 5):                       # 补 5 个比全表都旧的日期
            assert _pair(entry, i) is True          # 官净已消费(槽 pop),只是不入窗
        after = {k: set(_dates(v)) for k, v in _all_tables(entry).items()}
        assert after == before
        assert "pending_estimates" not in entry

    def test_backfilling_middle_date_enters_window(self):
        entry = {}
        for i in [j for j in range(10, 10 + MAX + 1) if j != 20]:   # 缺 20,共 30 条
            _pair(entry, i)
        for rows in _all_tables(entry).values():
            assert len(rows) == MAX
        _pair(entry, 20)                                             # 迟到的中间日期
        for name, rows in _all_tables(entry).items():
            ds = _dates(rows)
            assert _dash(20) in ds and _dash(10) not in ds and len(rows) == MAX, name

    def test_same_day_pending_left_over_does_not_rewrite_or_append(self):
        entry = self._full_entry()
        snapshot = json.dumps(entry, sort_keys=True, default=str)
        i = 15
        entry["pending_estimates"] = {_day(i): _pending_entry(i, rate=9.9)}
        assert evaluation.record_error_history(entry, _day(i), 0.0, "混合") is False
        assert "pending_estimates" not in entry               # 槽 pop:结果已知已入账
        assert json.dumps(entry, sort_keys=True, default=str) == snapshot   # 四表一字不动

    def test_persisted_round_trip_then_backfill_is_consistent(self):
        entry = self._full_entry()
        reloaded = json.loads(json.dumps(entry))
        _pair(entry, 3)
        _pair(reloaded, 3)
        assert json.dumps(entry, sort_keys=True) == json.dumps(reloaded, sort_keys=True)

    def test_downstream_recent_window_ignores_backfilled_old_dates(self):
        entry = self._full_entry()
        _pair(entry, 0, official=5.0)                        # 旧日期,即便进表也不该成「最近」
        recent = evaluation._recent_finite_diffs(entry["error_history"], 10)
        assert 0.5 - 5.0 not in recent
        assert len(recent) == 10

    def test_candidate_table_of_other_method_untouched(self):
        entry = self._full_entry()
        fit_before = json.dumps(entry["candidate_errors"]["fit"])
        _pair(entry, 2, with_candidates=False)               # 老 pending 无候选快照
        assert json.dumps(entry["candidate_errors"]["fit"]) == fit_before
