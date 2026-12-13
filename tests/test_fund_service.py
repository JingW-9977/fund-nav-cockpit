"""走势图 service 契约：复权基金线 + F10 对口中证全收益基准。"""
import copy
from contextlib import contextmanager
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from core import anchor_overrides, config
from tests.store_helpers import FakeStore
from web.schemas import FundCreatePayload, FundUpdatePayload
from web.services.api_service import funds_revision_of
from web.services.fund_service import (
    batch_delete_funds_entry,
    batch_update_funds_entry,
    buy_fund_entry,
    create_fund_entry,
    delete_fund_entry,
    get_nav_chart_payload,
    reorder_funds,
    sell_fund_entry,
    update_fund_entry,
)


def _fake_chart(record):
    """返回固定 chart dict,同时记录被调用时的 days 入参。"""
    def fake(code, days=90):
        record["code"] = code
        record["days"] = days
        return {
            "nav_list": [
                {"date": "2026-05-01", "nav": 1.0, "daily_return_pct": None, "return_pct": 0.0},
                {"date": "2026-06-01", "nav": 1.1, "daily_return_pct": 10.0, "return_pct": 10.0},
            ],
            "date_range": "2026-05-01 ~ 2026-06-01",
            "count": 2,
            "period_complete": True,
        }
    return fake


# ── v1.10.18 T57:业务链 store 必传。本模块用内存 FakeStore,每个测试刷新一份;
#    旧写法 _loads(rows)
#    → `_loads(rows)`;patch("...save_funds", ...) → `patch.object(STORE, "save_funds", ...)`。
STORE = FakeStore()


@pytest.fixture(autouse=True)
def _fresh_store():
    global STORE
    STORE = FakeStore()


@contextmanager
def _loads(rows, status="ok"):
    old_rows, old_status = STORE.funds, STORE.status
    STORE.funds, STORE.status = rows, status
    try:
        yield rows
    finally:
        STORE.funds, STORE.status = old_rows, old_status


class TestNavChartPayload:
    def test_wraps_and_passes_valid_days(self):
        rec = {}
        with patch("core.data.FETCHER.get_nav_chart_data", side_effect=_fake_chart(rec)), \
             patch("web.services.fund_service.peek_resolved_anchor", return_value=None):
            payload = get_nav_chart_payload("005827", days=365)
        assert payload["code"] == "005827"
        assert payload["nav_list"][0]["nav"] == 1.0
        assert payload["date_range"] == "2026-05-01 ~ 2026-06-01"
        assert payload["summary"]["fund_return_pct"] == 10.0
        assert payload["benchmark"] is None
        assert rec["days"] == 365  # 白名单内原样透传

    def test_zero_days_allowed(self):
        rec = {}
        with patch("core.data.FETCHER.get_nav_chart_data", side_effect=_fake_chart(rec)), \
             patch("web.services.fund_service.peek_resolved_anchor", return_value=None):
            get_nav_chart_payload("005827", days=0)
        assert rec["days"] == 0  # 0 = 全部历史,在白名单

    def test_invalid_days_falls_back_to_90(self):
        rec = {}
        with patch("core.data.FETCHER.get_nav_chart_data", side_effect=_fake_chart(rec)), \
             patch("web.services.fund_service.peek_resolved_anchor", return_value=None):
            get_nav_chart_payload("005827", days=7)
        assert rec["days"] == 90  # 非白名单 days 兜底 90,挡超大窗口抓取

    def test_three_year_days_allowed(self):
        rec = {}
        with patch("core.data.FETCHER.get_nav_chart_data", side_effect=_fake_chart(rec)), \
             patch("web.services.fund_service.peek_resolved_anchor", return_value=None):
            get_nav_chart_payload("005827", days=1095)
        assert rec["days"] == 1095  # 近3年(1095)v1.0 加入白名单

    def test_exact_f10_anchor_uses_total_return_and_common_dates(self):
        rec = {}
        history = {
            "name": "中证1000全收益指数",
            "points": [
                {"date": "2026-05-01", "close": 100.0},
                {"date": "2026-06-01", "close": 107.0},
            ],
        }
        with patch("core.data.FETCHER.get_nav_chart_data", side_effect=_fake_chart(rec)), \
             patch("web.services.fund_service.peek_resolved_anchor", return_value={
                 "anchor": "sh000852", "anchor_source": "f10", "tracking": "中证1000指数",
             }), \
             patch("core.data.FETCHER.resolve_csi_total_return_index", return_value={
                 "code": "H00852", "name": "中证1000全收益",
             }), \
             patch("core.data.FETCHER.get_csi_index_history", return_value=history):
            payload = get_nav_chart_payload("005827", days=365)
        assert payload["benchmark"]["code"] == "H00852"
        assert payload["benchmark"]["name"] == "中证1000全收益指数"
        assert payload["benchmark"]["points"][-1]["return_pct"] == 7.0
        assert payload["summary"]["fund_return_pct"] == 10.0
        assert payload["summary"]["benchmark_return_pct"] == 7.0
        assert payload["summary"]["excess_return_pp"] == 3.0

    @pytest.mark.parametrize("source", ["keyword", "manual", "f10_benchmark"])
    def test_non_exact_anchor_never_falls_back_to_wrong_benchmark(self, source):
        rec = {}
        with patch("core.data.FETCHER.get_nav_chart_data", side_effect=_fake_chart(rec)), \
             patch("web.services.fund_service.peek_resolved_anchor", return_value={
                 "anchor": "sh000300", "anchor_source": source,
             }), \
             patch("core.data.FETCHER.resolve_csi_total_return_index") as resolve:
            payload = get_nav_chart_payload("005827", days=90)
        assert payload["benchmark"] is None
        assert payload["summary"]["benchmark_return_pct"] is None
        resolve.assert_not_called()

    def test_benchmark_common_range_rebases_fund_line(self):
        rec = {}
        chart = _fake_chart(rec)("005827")
        chart["nav_list"].insert(0, {
            "date": "2026-04-30", "nav": 0.95, "daily_return_pct": None, "return_pct": -5.0,
        })
        history = {
            "name": "中证1000全收益指数",
            "points": [
                {"date": "2026-05-01", "close": 100.0},
                {"date": "2026-06-01", "close": 105.0},
            ],
        }
        with patch("core.data.FETCHER.get_nav_chart_data", return_value=chart), \
             patch("web.services.fund_service.peek_resolved_anchor", return_value={
                 "anchor": "sh000852", "anchor_source": "f10",
             }), \
             patch("core.data.FETCHER.resolve_csi_total_return_index", return_value={
                 "code": "H00852", "name": "中证1000全收益",
             }), \
             patch("core.data.FETCHER.get_csi_index_history", return_value=history):
            payload = get_nav_chart_payload("005827", days=90)
        assert payload["date_range"] == "2026-05-01 ~ 2026-06-01"
        assert payload["nav_list"][0]["return_pct"] == 0.0
        assert payload["nav_list"][0]["daily_return_pct"] is None
        assert payload["summary"]["fund_return_pct"] == 10.0
        assert payload["summary"]["period_complete"] is False

    def test_rounded_minus_100_start_hides_benchmark_instead_of_dividing_by_zero(self):
        rec = {}
        chart = _fake_chart(rec)("005827")
        chart["nav_list"][0]["return_pct"] = -100.0
        history = {
            "name": "中证1000全收益指数",
            "points": [
                {"date": "2026-05-01", "close": 100.0},
                {"date": "2026-06-01", "close": 105.0},
            ],
        }
        with patch("core.data.FETCHER.get_nav_chart_data", return_value=chart), \
             patch("web.services.fund_service.peek_resolved_anchor", return_value={
                 "anchor": "sh000852", "anchor_source": "f10",
             }), \
             patch("core.data.FETCHER.resolve_csi_total_return_index", return_value={
                 "code": "H00852", "name": "中证1000全收益",
             }), \
             patch("core.data.FETCHER.get_csi_index_history", return_value=history):
            payload = get_nav_chart_payload("005827", days=90)
        assert payload["benchmark"] is None
        assert payload["nav_list"][0]["return_pct"] == -100.0

    def test_malformed_benchmark_rows_are_ignored(self):
        rec = {}
        history = {
            "name": "中证1000全收益指数",
            "points": [
                {"close": 99.0},
                {"date": None, "close": 99.0},
                {"date": "2026-05-01", "close": 100.0},
                {"date": "2026-06-01", "close": 105.0},
            ],
        }
        with patch("core.data.FETCHER.get_nav_chart_data", side_effect=_fake_chart(rec)), \
             patch("web.services.fund_service.peek_resolved_anchor", return_value={
                 "anchor": "sh000852", "anchor_source": "f10",
             }), \
             patch("core.data.FETCHER.resolve_csi_total_return_index", return_value={
                 "code": "H00852", "name": "中证1000全收益",
             }), \
             patch("core.data.FETCHER.get_csi_index_history", return_value=history):
            payload = get_nav_chart_payload("005827", days=90)
        assert payload["benchmark"]["points"][-1]["return_pct"] == 5.0

class TestFundUpdateMeta:
    """阶段5:FundUpdatePayload 的标签/分组/定投校验。"""

    def test_dca_valid_coerces_types(self):
        p = FundUpdatePayload(dca={"amount": "500", "freq": "monthly", "day": "15"})
        assert p.dca == {"amount": Decimal("500.00"), "freq": "monthly", "day": 15}

    def test_dca_amount_uses_exact_decimal_rounding(self):
        # float+round 会把 2.675 错落成 2.67；Decimal 半偶数两位应为 2.68。
        p = FundUpdatePayload(dca={"amount": "2.675", "freq": "daily"})
        assert p.dca["amount"] == Decimal("2.68")

    @pytest.mark.parametrize("amount", ["0.001", True, "NaN", "Infinity"])
    def test_dca_amount_rejects_non_money_values(self, amount):
        with pytest.raises(ValidationError):
            FundUpdatePayload(dca={"amount": amount, "freq": "daily"})

    def test_dca_empty_dict_means_clear(self):
        assert FundUpdatePayload(dca={}).dca == {}

    def test_dca_bad_freq_rejected(self):
        with pytest.raises(ValidationError):
            FundUpdatePayload(dca={"amount": 500, "freq": "yearly"})

    def test_dca_daily_accepted_drops_day(self):
        # 每天定投合法,且无执行日概念 → 即便传 day 也不落库
        p = FundUpdatePayload(dca={"amount": 500, "freq": "daily", "day": 5})
        assert p.dca == {"amount": Decimal("500.00"), "freq": "daily"}

    def test_dca_day_out_of_range_rejected(self):
        with pytest.raises(ValidationError):
            FundUpdatePayload(dca={"amount": 500, "freq": "monthly", "day": 31})

    def test_user_tags_trim_and_dedup(self):
        p = FundUpdatePayload(user_tags=[" 核心 ", "核心", "长期"])
        assert p.user_tags == ["核心", "长期"]

    def test_user_tag_too_long_rejected(self):
        with pytest.raises(ValidationError):
            FundUpdatePayload(user_tags=["x" * 13])


class TestReorderFunds:
    """阶段5⑦:拖拽重排 — 列出的按序在前,未列出的保持原序接末尾(防丢)。"""

    def test_reorder_listed_first_rest_appended(self):
        funds = [{"code": "000001"}, {"code": "000002"}, {"code": "000003"}]
        saved: dict = {}
        with _loads(funds), \
             patch.object(STORE, "save_funds", side_effect=lambda fl: saved.update(order=[f["code"] for f in fl])), \
             patch("web.services.fund_service.invalidate_read_cache"):
            r = reorder_funds(["000003", "000001"], store=STORE)
        assert r["ok"] and r["count"] == 3
        assert saved["order"] == ["000003", "000001", "000002"]

    def test_reorder_ignores_unknown_codes(self):
        funds = [{"code": "000001"}, {"code": "000002"}]
        saved: dict = {}
        with _loads(funds), \
             patch.object(STORE, "save_funds", side_effect=lambda fl: saved.update(order=[f["code"] for f in fl])), \
             patch("web.services.fund_service.invalidate_read_cache"):
            reorder_funds(["999999", "000002"], store=STORE)
        assert saved["order"] == ["000002", "000001"]  # 未知 code 跳过,剩余补后


class TestUpdateFundDcaCursor:
    """codex P2:dca_last 游标生命周期绑 dca —— 删/重启不残留,改金额则保留。

    update_fund_entry 是全库唯一的 dca 增删点(delete_fund_entry 删整只,无残留),
    在此根治残留游标导致重启回填暂停期的问题。
    """

    def _apply(self, item, dca_payload):
        """用内存 funds 跑一次 update_fund_entry,返回被原地改过的 item。"""
        funds = [item]
        with _loads(funds), \
             patch.object(STORE, "save_funds"), \
             patch("web.services.fund_service.invalidate_read_cache"), \
             patch("web.services.fund_service.invalidate_today_snapshot"), \
             patch("web.services.fund_service.normalize_fund", side_effect=lambda x, **kw: x):
            update_fund_entry(item["code"], FundUpdatePayload(dca=dca_payload, expected_dca=item.get("dca") or {}), store=STORE)
        return item

    def test_clearing_dca_also_clears_cursor(self):
        # 暂停定投:删 dca 时 dca_last 一并清,否则重启会被当 active cursor 回填暂停期。
        # v1.14.3:前提是游标已到今天(没有待补的扣款);还有待补时游标与旧计划保留到补完,
        # 见 tests/test_dca_plan_versions.py。
        from datetime import datetime, timedelta, timezone
        today = datetime(2026, 5, 20, 10, 0, tzinfo=timezone(timedelta(hours=8)))
        with patch("web.services.fund_service.now_bjt", return_value=today):
            item = self._apply(
                {"code": "160213", "dca": {"amount": 500, "freq": "daily"}, "dca_last": "2026-05-20"}, {})
        assert "dca" not in item
        assert "dca_last" not in item and "dca_prev" not in item

    def test_clearing_dca_with_unreconciled_days_keeps_cursor(self):
        # v1.14.3:游标之后到今天还没对账 → 清除计划不删游标,旧计划记到今天为止,对账脚本补完再删
        from datetime import datetime, timedelta, timezone
        today = datetime(2026, 5, 22, 10, 0, tzinfo=timezone(timedelta(hours=8)))
        with patch("web.services.fund_service.now_bjt", return_value=today):
            item = self._apply(
                {"code": "160213", "dca": {"amount": 500, "freq": "daily"}, "dca_last": "2026-05-20"}, {})
        assert "dca" not in item and item["dca_last"] == "2026-05-20"
        assert item["dca_prev"] == [{"amount": 500, "freq": "daily", "until": "2026-05-22"}]

    def test_reenabling_dca_clears_stale_cursor(self):
        # 重新启用(此前无 dca、但残留 dca_last)→ 清残留,reconciler 走首跑锚定不回填
        item = self._apply({"code": "160213", "dca_last": "2026-05-20"}, {"amount": 500, "freq": "daily"})
        assert item["dca"] == {"amount": Decimal("500.00"), "freq": "daily"}
        assert "dca_last" not in item

    def test_editing_active_dca_keeps_cursor(self):
        # 改已有定投(从有到有,调金额)→ 游标保留不重置,否则漏掉中间到期日
        item = self._apply(
            {"code": "160213", "dca": {"amount": 500, "freq": "daily"}, "dca_last": "2026-05-20"},
            {"amount": 800, "freq": "daily"})
        assert item["dca"]["amount"] == Decimal("800.00")
        assert item["dca_last"] == "2026-05-20"


class TestBatchFundsV168:
    """v1.6.8 P1-5:批量删除 / 批量更新元信息。前端 useFundsActions 走单次
    POST + partial 报告,服务层 per-code try/except 不整体回滚。

    Mock load_funds / save_funds / invalidate_*:服务层每条都调 FUNDS_LOCK 内
    load+save,这里把单条 entry 函数的 IO mock 掉,只测批量编排逻辑。
    """

    def _patch_io(self, funds):
        """共享 load/save/invalidate mock。funds 列表在 patch 间共享(模拟连续 save)。
        save 实际只 record 序列(简单,不真改 funds);delete 后 funds 已经 pop 了。"""
        saved: list[list[str]] = []
        return funds, saved, [
            _loads(funds),
            patch.object(STORE, "save_funds", side_effect=lambda fl: saved.append([f["code"] for f in fl])),
            patch("web.services.fund_service.invalidate_read_cache"),
            patch("web.services.fund_service.invalidate_today_snapshot"),
            patch("web.services.fund_service.normalize_fund", side_effect=lambda x, **kw: x),
        ]

    def test_batch_delete_all_success(self):
        funds, saved, patches = self._patch_io([
            {"code": "000001", "name": "A"},
            {"code": "000002", "name": "B"},
            {"code": "000003", "name": "C"},
        ])
        from contextlib import ExitStack
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            r = batch_delete_funds_entry(["000001", "000003"], store=STORE, expected_revision=funds_revision_of(STORE))
        assert r["ok"] is True
        assert r["total"] == 2
        assert r["succeeded_count"] == 2
        assert r["failed_count"] == 0
        assert set(r["succeeded"]) == {"000001", "000003"}
        assert r["failed"] == []
        assert "已删除 2 只" in r["message"]

    def test_batch_delete_partial_failure_not_atomic(self):
        """1 只不存在,2 只成功 → ok=False + 失败明细 + 仍删了 2 只(不回滚)。"""
        funds, saved, patches = self._patch_io([
            {"code": "000001", "name": "A"},
            {"code": "000002", "name": "B"},
        ])
        from contextlib import ExitStack
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            r = batch_delete_funds_entry(["000001", "999999", "000002"], store=STORE, expected_revision=funds_revision_of(STORE))
        assert r["ok"] is False
        assert r["succeeded"] == ["000001", "000002"]
        assert r["failed_count"] == 1
        assert r["failed"][0]["code"] == "999999"
        assert "未找到" in r["failed"][0]["error"]
        assert "已删除 2 只,失败 1 只" in r["message"]

    def test_batch_delete_all_fail(self):
        funds, saved, patches = self._patch_io([
            {"code": "000001", "name": "A"},
        ])
        from contextlib import ExitStack
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            r = batch_delete_funds_entry(["888888", "999999"], store=STORE, expected_revision=funds_revision_of(STORE))
        assert r["ok"] is False
        assert r["succeeded_count"] == 0
        assert r["failed_count"] == 2
        assert "批量删除全部失败" in r["message"]

    def test_batch_update_group_all_success(self):
        funds, saved, patches = self._patch_io([
            {"code": "000001", "name": "A"},
            {"code": "000002", "name": "B"},
        ])
        from contextlib import ExitStack
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            r = batch_update_funds_entry(["000001", "000002"], group="核心仓", store=STORE, expected_revision=funds_revision_of(STORE))
        assert r["ok"] is True
        assert r["succeeded_count"] == 2
        # 验 group 真的被写入(共享 funds 引用 by item)
        assert funds[0].get("group") == "核心仓"
        assert funds[1].get("group") == "核心仓"

    def test_batch_update_group_empty_removes(self):
        """group='' = 移出分组(对齐单条 update_fund_entry 行为)。"""
        funds, saved, patches = self._patch_io([
            {"code": "000001", "name": "A", "group": "旧组"},
        ])
        from contextlib import ExitStack
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            r = batch_update_funds_entry(["000001"], group="", store=STORE, expected_revision=funds_revision_of(STORE))
        assert r["ok"] is True
        assert "group" not in funds[0]  # 旧组被移除

    def test_batch_update_unknown_code_recorded_as_failed(self):
        funds, saved, patches = self._patch_io([{"code": "000001", "name": "A"}])
        from contextlib import ExitStack
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            r = batch_update_funds_entry(["000001", "999999"], group="X", store=STORE, expected_revision=funds_revision_of(STORE))
        assert r["succeeded"] == ["000001"]
        assert r["failed"][0]["code"] == "999999"
        assert r["failed_count"] == 1

    # v1.6.9 P0-2:单次 load/save/invalidate IO 计数 + 重复 code 边界。
    def _patch_io_with_counts(self, funds):
        """与 _patch_io 同,但用 MagicMock 计数 load/save/invalidate 调用次数。"""
        from unittest.mock import MagicMock
        saved: list[list[str]] = []
        load_mock = MagicMock(side_effect=lambda: (funds, "ok"))
        save_mock = MagicMock(side_effect=lambda fl: saved.append([f["code"] for f in fl]))
        inv_read_mock = MagicMock()
        inv_snap_mock = MagicMock()
        return funds, saved, [load_mock, save_mock, inv_read_mock, inv_snap_mock], [
            patch.object(STORE, "load_funds_with_status", load_mock),
            patch.object(STORE, "save_funds", save_mock),
            patch("web.services.fund_service.invalidate_read_cache", inv_read_mock),
            patch("web.services.fund_service.invalidate_today_snapshot", inv_snap_mock),
            patch("web.services.fund_service.normalize_fund", side_effect=lambda x, **kw: x),
        ]

    def test_batch_delete_single_io_per_batch(self):
        """v1.6.9 P0-2:删 3 只只调一次 load/save/invalidate(对比 v1.6.8 的 N 次)。"""
        funds, saved, mocks, patches = self._patch_io_with_counts([
            {"code": "000001", "name": "A"}, {"code": "000002", "name": "B"},
            {"code": "000003", "name": "C"}, {"code": "000004", "name": "D"},
        ])
        load_mock, save_mock, inv_read_mock, inv_snap_mock = mocks
        from contextlib import ExitStack
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            r = batch_delete_funds_entry(["000001", "000002", "000003"], store=STORE, expected_revision=funds_revision_of(STORE))
        assert r["ok"] is True
        assert r["succeeded_count"] == 3
        assert load_mock.call_count == 1, "应单次 load_funds(对比逐条 N 次)"
        assert save_mock.call_count == 1, "应单次 save_funds 落盘"
        assert inv_read_mock.call_count == 1, "应单次 invalidate_read_cache"
        assert inv_snap_mock.call_count == 1, "应单次 invalidate_today_snapshot"
        # 最终落盘的列表只剩 D
        assert saved == [["000004"]]

    def test_batch_delete_all_fail_skips_save(self):
        """v1.6.9 P0-2:全失败时不调 save_funds(无落盘 = 无 IO 浪费)。"""
        funds, saved, mocks, patches = self._patch_io_with_counts([{"code": "000001", "name": "A"}])
        load_mock, save_mock, inv_read_mock, inv_snap_mock = mocks
        from contextlib import ExitStack
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            r = batch_delete_funds_entry(["888888", "999999"], store=STORE, expected_revision=funds_revision_of(STORE))
        assert r["ok"] is False
        assert save_mock.call_count == 0, "全失败应跳过 save_funds"
        assert inv_read_mock.call_count == 0
        assert inv_snap_mock.call_count == 0

    def test_batch_update_single_io_per_batch(self):
        """v1.6.9 P0-2:更新 3 只 group 只调一次 load/save/invalidate。"""
        funds, saved, mocks, patches = self._patch_io_with_counts([
            {"code": "000001", "name": "A"}, {"code": "000002", "name": "B"},
            {"code": "000003", "name": "C"},
        ])
        load_mock, save_mock, inv_read_mock, inv_snap_mock = mocks
        from contextlib import ExitStack
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            r = batch_update_funds_entry(["000001", "000002", "000003"], group="核心", store=STORE, expected_revision=funds_revision_of(STORE))
        assert r["ok"] is True
        assert load_mock.call_count == 1
        assert save_mock.call_count == 1
        assert inv_read_mock.call_count == 1
        assert inv_snap_mock.call_count == 1
        assert all(f["group"] == "核心" for f in funds)

    def test_batch_update_group_none_skips_save(self):
        """v1.6.9 P0-2:group=None(无 mutate)跳过 save_funds。前端不会传这种,
        但 service 层契约要明确:无副作用调用不该污染落盘节奏。"""
        funds, saved, mocks, patches = self._patch_io_with_counts([{"code": "000001", "name": "A"}])
        load_mock, save_mock, inv_read_mock, inv_snap_mock = mocks
        from contextlib import ExitStack
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            r = batch_update_funds_entry(["000001"], group=None, store=STORE, expected_revision=funds_revision_of(STORE))
        assert r["ok"] is True
        assert r["succeeded_count"] == 1, "code 验证通过仍算 succeeded"
        assert save_mock.call_count == 0, "group=None 无 mutate,跳过落盘"

    def test_batch_delete_duplicate_code_reports_404(self):
        """v1.6.9 P0-2:重复传同 code,第二次走"未找到"路径(与旧版"第二次调 delete
        报 404"语义对齐)。"""
        funds, saved, mocks, patches = self._patch_io_with_counts([
            {"code": "000001", "name": "A"}, {"code": "000002", "name": "B"},
        ])
        from contextlib import ExitStack
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            r = batch_delete_funds_entry(["000001", "000001", "000002"], store=STORE, expected_revision=funds_revision_of(STORE))
        assert r["succeeded"] == ["000001", "000002"]
        assert r["failed_count"] == 1
        assert r["failed"][0]["code"] == "000001"
        assert "未找到" in r["failed"][0]["error"]

    def test_batch_update_duplicate_code_reports_error(self):
        """v1.6.9 P0-2:重复传同 code 在 batch_update 走"重复"路径(400)。"""
        funds, saved, mocks, patches = self._patch_io_with_counts([{"code": "000001", "name": "A"}])
        from contextlib import ExitStack
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            r = batch_update_funds_entry(["000001", "000001"], group="X", store=STORE, expected_revision=funds_revision_of(STORE))
        assert r["succeeded"] == ["000001"]
        assert r["failed_count"] == 1
        assert r["failed"][0]["code"] == "000001"
        assert "重复" in r["failed"][0]["error"]


class TestIntradayPnlSnapshotInvalidation:
    """v1.6.17 #4:持仓变动(买/卖/设仓)清掉盘中预估收益冻结快照 intraday_pnl_snapshot。

    snapshot 冻的是变动前份额的当日预估收益绝对值,官方公布后(is_today_real=False)做部分卖出/加仓
    旧快照不被 monitor 覆盖也不失效 → /api/portfolio 按旧份额展示今日预估收益。清掉后回落 live/missing。
    """

    # T57:快照是用户私有字段,只清该用户 user_cache.json;全局 cache 的 legacy 分支已收口。
    def test_helper_pops_snapshot_preserves_others(self):
        from web.fund_ops import invalidate_intraday_pnl_snapshot
        STORE.user_cache = {"000001": {"buy_ljjz_map": {"2026-01-01": 1.5},
                                       "intraday_pnl_snapshot": {"date": "20260529", "daily_est_pnl": "50"}}}
        with patch("web.fund_ops.save_cache") as m_global:
            invalidate_intraday_pnl_snapshot("000001", store=STORE)
        m_global.assert_not_called()                       # 不碰全局 cache
        STORE.save_user_cache.assert_called_once()
        assert "intraday_pnl_snapshot" not in STORE.user_cache["000001"]
        assert STORE.user_cache["000001"]["buy_ljjz_map"] == {"2026-01-01": 1.5}  # 其它字段保留

    def test_helper_noop_when_no_snapshot(self):
        from web.fund_ops import invalidate_intraday_pnl_snapshot
        STORE.user_cache = {"000001": {"buy_ljjz_map": {"2026-01-01": 1.5}}}
        invalidate_intraday_pnl_snapshot("000001", store=STORE)
        STORE.save_user_cache.assert_not_called()  # 无快照不写盘

    def test_helper_noop_unknown_code(self):
        from web.fund_ops import invalidate_intraday_pnl_snapshot
        STORE.user_cache = {}
        invalidate_intraday_pnl_snapshot("999999", store=STORE)
        STORE.save_user_cache.assert_not_called()
        with pytest.raises(TypeError, match="store 必传"):
            invalidate_intraday_pnl_snapshot("999999", store=None)

    def _patch_entry_io(self, item):
        """patch fund_service 写入口的 IO 依赖,只留真实的 buy_fund/sell_fund/get_fund_or_404 逻辑跑。"""
        return [
            _loads([item]),
            patch.object(STORE, "save_funds"),
            patch("web.services.fund_service.invalidate_read_cache"),
            patch("web.services.fund_service.invalidate_today_snapshot"),
            patch("web.services.fund_service.normalize_fund", side_effect=lambda it, **kw: {"code": it.get("code")}),
        ]

    def _run_entry(self, item, fn):
        from contextlib import ExitStack
        with ExitStack() as stack:
            for p in self._patch_entry_io(item):
                stack.enter_context(p)
            m_inv = stack.enter_context(patch("web.services.fund_service.invalidate_intraday_pnl_snapshot"))
            fn()
        return m_inv

    def test_buy_entry_invalidates(self):
        item = {"code": "000001", "name": "X", "shares": "100", "cost": "1.0",
                "total_cost": "100", "created": "2026-01-01"}
        m_inv = self._run_entry(item, lambda: buy_fund_entry(
            "000001", SimpleNamespace(shares="10", nav="1.5", fee_rate=None, date=None, amount=None), store=STORE))
        m_inv.assert_called_once_with("000001", store=STORE)

    def test_sell_entry_invalidates(self):
        item = {"code": "000001", "name": "X", "shares": "100", "cost": "1.0",
                "total_cost": "100", "created": "2026-01-01"}
        m_inv = self._run_entry(item, lambda: sell_fund_entry(
            "000001", SimpleNamespace(all=True, percent=None, shares=None, nav="1.5", date=None), store=STORE))
        m_inv.assert_called_once_with("000001", store=STORE)

    def test_setposition_update_invalidates(self):
        item = {"code": "000001", "name": "X", "shares": "100", "cost": "1.0",
                "total_cost": "100"}
        m_inv = self._run_entry(item, lambda: update_fund_entry(
            "000001", FundUpdatePayload(shares="50", cost="1.1"), store=STORE))
        m_inv.assert_called_once_with("000001", store=STORE)

    def test_setposition_total_cost_is_truth_and_derives_unit_projection(self):
        item = {"code": "000001", "name": "X", "shares": "100", "cost": "1.0",
                "total_cost": "100.00"}
        self._run_entry(item, lambda: update_fund_entry(
            "000001", FundUpdatePayload(shares="30", total_cost="100"), store=STORE))
        assert item["shares"] == Decimal("30.00")
        assert item["total_cost"] == Decimal("100.00")
        assert item["cost"] == Decimal("3.3333")

    def test_cost_only_update_preserves_unquantized_stored_shares(self):
        item = {"code": "000001", "name": "X", "shares": "1.23456", "cost": "1",
                "total_cost": "1.23456"}
        self._run_entry(item, lambda: update_fund_entry(
            "000001", FundUpdatePayload(cost="2"), store=STORE))
        assert item["shares"] == "1.23456"
        assert item["total_cost"] == Decimal("2.46912000")

    def test_shares_only_update_uses_old_shares_for_unit_cost(self):
        item = {"code": "000001", "name": "X", "shares": "100", "cost": "2",
                "total_cost": "200"}
        self._run_entry(item, lambda: update_fund_entry(
            "000001", FundUpdatePayload(shares="50"), store=STORE))
        assert item["shares"] == Decimal("50.00")
        assert item["total_cost"] == Decimal("100.00000000")
        assert item["cost"] == Decimal("2.0000")

    @pytest.mark.parametrize("field", ["cost", "total_cost"])
    def test_cost_only_update_rejects_dirty_stored_shares(self, field):
        item = {"code": "000001", "name": "X", "shares": "坏值", "cost": "1",
                "total_cost": "1"}
        payload = FundUpdatePayload(**{field: "2"})
        with pytest.raises(HTTPException) as exc:
            self._run_entry(item, lambda: update_fund_entry(
                "000001", payload, store=STORE))
        assert exc.value.status_code == 409
        assert "持仓份额无法解析" in exc.value.detail
        assert item["shares"] == "坏值"

    def test_update_rejects_two_cost_sources(self):
        with pytest.raises(ValidationError, match="不能同时提交"):
            FundUpdatePayload(shares="10", cost="1", total_cost="10")

    def test_create_rejects_two_cost_sources(self):
        with pytest.raises(ValidationError, match="不能同时提交"):
            FundCreatePayload(code="000001", shares="10", cost="1", total_cost="10")

    def test_metadata_only_update_skips_invalidation(self):
        item = {"code": "000001", "name": "X", "shares": "100", "cost": "1.0",
                "total_cost": "100"}
        m_inv = self._run_entry(item, lambda: update_fund_entry(
            "000001", FundUpdatePayload(group="核心仓"), store=STORE))
        m_inv.assert_not_called()  # 仅改分组不清快照(不影响今日收益)


class TestFundWriteLockOrder:
    """P1 回归:写入口提交持仓后,响应 normalize 必须在 funds 锁外。

    run_monitor 的全局顺序是 CACHE_LOCK → funds/user 锁；normalize_fund 会反向取
    CACHE_LOCK。这里用探针直接锁定调用边界,避免用真死锁线程把 pytest 永久挂住。
    """

    class _ProbeLock:
        def __init__(self):
            self.held = False

        def __enter__(self):
            assert not self.held
            self.held = True
            return self

        def __exit__(self, *_exc):
            self.held = False
            return False

    @pytest.mark.parametrize("operation", ["update", "buy", "sell"])
    def test_normalize_runs_after_funds_lock_released(self, operation):
        from contextlib import ExitStack

        lock = self._ProbeLock()
        item = {"code": "000001", "name": "X", "shares": "100", "cost": "1.0",
                "total_cost": "100", "created": "2026-01-01"}
        normalized = []

        def _save_while_locked(_funds):
            assert lock.held

        def _normalize_after_unlock(it, **_kwargs):
            assert not lock.held
            normalized.append(it["code"])
            return {"code": it["code"]}

        with ExitStack() as stack:
            # R10-P1#4:fund_service 已改动态取 config.FUNDS_LOCK,补丁打 config 一侧
            stack.enter_context(patch.object(STORE, "_lock", lock))
            stack.enter_context(_loads([item]))
            stack.enter_context(patch.object(STORE, "save_funds", side_effect=_save_while_locked))
            stack.enter_context(patch("web.services.fund_service.invalidate_read_cache"))
            stack.enter_context(patch("web.services.fund_service.invalidate_today_snapshot"))
            stack.enter_context(patch("web.services.fund_service.invalidate_intraday_pnl_snapshot"))
            stack.enter_context(patch("web.services.fund_service.normalize_fund", side_effect=_normalize_after_unlock))

            if operation == "update":
                update_fund_entry("000001", FundUpdatePayload(group="核心仓"), store=STORE)
            elif operation == "buy":
                buy_fund_entry("000001", SimpleNamespace(
                    shares="10", nav="1.5", fee_rate=None, date=None, amount=None,
                ), store=STORE)
            else:
                sell_fund_entry("000001", SimpleNamespace(
                    all=True, percent=None, shares=None, nav="1.5", date=None,
                ), store=STORE)

        assert normalized == ["000001"]


class TestCreateAnchorResolve:
    'v1.7.3:加基金后台单只 anchor 解析 + 二次 invalidate。'

    def test_async_resolves_then_invalidates(self):
        from web.services.fund_service import _resolve_anchor_async
        calls = []
        with patch("web.services.fund_service.get_resolved_anchor",
                   side_effect=lambda code, name: calls.append(("resolve", code))), \
             patch("web.services.fund_service.invalidate_read_cache",
                   side_effect=lambda *k: calls.append(("inval_read",))), \
             patch("web.services.fund_service.invalidate_today_snapshot",
                   side_effect=lambda: calls.append(("inval_snap",))):
            _resolve_anchor_async("009860", "易方达中证银行ETF联接(LOF)C")
        # 解析必须先于失效(否则失效早于落盘 = 无效)
        assert calls == [("resolve", "009860"), ("inval_read",), ("inval_snap",)]

    def test_async_resolve_fail_skips_invalidate(self):
        from web.services.fund_service import _resolve_anchor_async
        inval = []
        with patch("web.services.fund_service.get_resolved_anchor",
                   side_effect=RuntimeError("network down")), \
             patch("web.services.fund_service.invalidate_read_cache",
                   side_effect=lambda *k: inval.append(1)):
            _resolve_anchor_async("009860", "x")  # 吞异常,不抛
        assert inval == []  # 解析失败 = 无新数据,不失效

    def test_create_submits_single_anchor_resolve(self):
        from web.schemas import FundCreatePayload
        from web.services.fund_service import create_fund_entry
        submitted = []

        class _FakePool:
            def submit(self, fn, *a):
                submitted.append((fn.__name__, a))

        with _loads([]), \
             patch.object(STORE, "save_funds"), \
             patch("web.services.fund_service.invalidate_read_cache"), \
             patch("web.services.fund_service.invalidate_today_snapshot"), \
             patch("web.services.fund_service.GLOBAL_FETCH_POOL", _FakePool()):
            res = create_fund_entry(FundCreatePayload(code="009860", name="测试基金"), store=STORE)
        assert res["ok"] is True
        # 单只 submit(code,name,store) —— 不是全量 refresh(限流铁律);store 用于保留本账户首页。
        # v1.16.0:另有一只后台任务拉官方最新净值与正式基金类型,当场定更新档位(同样只针对这一只)。
        assert submitted == [("_resolve_anchor_async", ("009860", "测试基金", STORE)),
                             ("_adapt_disclosure_async", ("009860", "测试基金"))]

    def test_async_resolve_with_store_keeps_own_pages_inside_funds_lock(self):
        """锚只改估值口径:发起添加的账户在资金锁内取写前身份 → 全局失效 → 保留已发布首页。"""
        from web.services.fund_service import _resolve_anchor_async
        calls = []
        with patch("web.services.fund_service.get_resolved_anchor"), \
             patch("web.services.fund_service._soft_write_token",
                   side_effect=lambda store: calls.append(("token", store)) or "before"), \
             patch("web.services.fund_service.invalidate_read_cache",
                   side_effect=lambda *k, **kw: calls.append(("inval_read", kw.get("scope")))), \
             patch("web.services.fund_service.invalidate_today_snapshot",
                   side_effect=lambda **kw: calls.append(("inval_snap",))), \
             patch("web.services.fund_service._keep_pages_after_soft_write",
                   side_effect=lambda store, before: calls.append(("keep", store, before))):
            _resolve_anchor_async("009860", "x", STORE)
        # 全局失效照旧(其他账户同码基金也要换锚),只多一步保留发起账户的已发布首页
        assert calls == [("token", STORE), ("inval_read", None), ("inval_snap",), ("keep", STORE, "before")]


class TestSoftWritesKeepPublishedPages:
    """加自选 / 只改元信息 / 删纯自选 / 排序不改资金事实:保留已发布首页(不再整页清空金额);
    任何触及份额、成本、建仓日、流水或手动锚的写入照旧硬失效。"""

    @staticmethod
    def _watch(code="000001"):
        return {"code": code, "name": "自选", "shares": Decimal("0"), "total_cost": Decimal("0"),
                "created": "2026-10-01"}

    @staticmethod
    def _held(code="000002"):
        return {"code": code, "name": "持仓", "shares": Decimal("100"), "total_cost": Decimal("150"),
                "cost": Decimal("1.5"), "created": "2026-10-01",
                "history": [{"type": "buy", "date": "2026-10-01", "shares": "100", "nav": "1.5"}]}

    @contextmanager
    def _recording(self, rows):
        kept = []
        with _loads(rows), \
             patch.object(STORE, "save_funds"), \
             patch("web.services.fund_service.invalidate_read_cache"), \
             patch("web.services.fund_service.invalidate_today_snapshot"), \
             patch("web.services.fund_service.invalidate_intraday_pnl_snapshot"), \
             patch("web.services.fund_service._purge_user_cache"), \
             patch("web.services.fund_service.GLOBAL_FETCH_POOL", SimpleNamespace(submit=lambda *a: None)), \
             patch("web.services.fund_service._soft_write_token", return_value="before"), \
             patch("web.services.fund_service._keep_pages_after_soft_write",
                   side_effect=lambda store, before: kept.append(before)):
            yield kept

    def test_pure_watch_row_predicate_is_fail_closed(self):
        from web.dashboard_identity import is_pure_watch_row
        assert is_pure_watch_row(self._watch()) is True
        assert is_pure_watch_row(self._held()) is False
        assert is_pure_watch_row({**self._watch(), "pending_buys": [{"buy_amount": "10"}]}) is False
        assert is_pure_watch_row({**self._watch(), "history": "坏容器"}) is False
        assert is_pure_watch_row({**self._watch(), "pending_sell": {"sell_shares": "1"}}) is False
        assert is_pure_watch_row({**self._watch(), "total_cost": "5"}) is False
        assert is_pure_watch_row({**self._watch(), "shares": "abc"}) is False
        assert is_pure_watch_row({k: v for k, v in self._watch().items() if k != "shares"}) is False
        assert is_pure_watch_row("not-a-row") is False

    def test_create_watch_keeps_pages_but_create_holding_does_not(self):
        with patch("web.services.page_refresh.PAGES.retire_owner_dashboards") as retire:
            with self._recording([]) as kept:
                create_fund_entry(FundCreatePayload(code="000001", name="自选"), store=STORE)
            assert kept == ["before"]
            retire.assert_not_called()
            with self._recording([]) as kept:
                create_fund_entry(FundCreatePayload(code="000002", name="持仓", shares="100", cost="1.5"), store=STORE)
            assert not kept
            retire.assert_called_once_with(STORE)

    def test_failed_dashboard_retirement_still_returns_created_holding(self):
        with self._recording([]), patch("web.services.page_refresh.PAGES.retire_owner_dashboards",
                                       side_effect=RuntimeError("模拟首页退役失败")):
            result = create_fund_entry(FundCreatePayload(code="000002", name="持仓", shares="100", cost="1.5"),
                                       store=STORE)
        assert result["ok"] is True

    @pytest.mark.parametrize(("fields", "soft"), [
        ({"group": "观察"}, True),
        ({"user_tags": ["消费"]}, True),
        ({"name": "改名"}, True),
        ({"market_group": "海外"}, True),
        ({"shares": "200"}, False),
        ({"total_cost": "300"}, False),
        ({"created": "2026-09-30"}, False),
    ])
    def test_update_keeps_pages_only_for_metadata(self, fields, soft):
        with self._recording([self._held()]) as kept:
            update_fund_entry("000002", FundUpdatePayload(**fields), store=STORE)
        assert kept == (["before"] if soft else [None])

    def test_delete_keeps_pages_only_for_pure_watch_rows(self):
        with self._recording([self._watch(), self._held()]) as kept:
            delete_fund_entry("000001", store=STORE)
        assert kept == ["before"]
        with self._recording([self._watch(), self._held()]) as kept:
            delete_fund_entry("000002", store=STORE)
        assert kept == [None]

    def test_batch_delete_is_soft_only_when_every_row_is_pure_watch(self):
        with self._recording([self._watch("000001"), self._watch("000003"), self._held()]) as kept:
            batch_delete_funds_entry(["000001", "000003"], store=STORE, expected_revision=funds_revision_of(STORE))
        assert kept == ["before"]
        with self._recording([self._watch("000001"), self._held()]) as kept:
            batch_delete_funds_entry(["000001", "000002"], store=STORE, expected_revision=funds_revision_of(STORE))
        assert kept == [None]

    def test_batch_group_update_and_reorder_keep_pages(self):
        with self._recording([self._watch(), self._held()]) as kept:
            batch_update_funds_entry(["000001", "000002"], group="观察", store=STORE, expected_revision=funds_revision_of(STORE))
        assert kept == ["before"]
        with self._recording([self._watch(), self._held()]) as kept:
            reorder_funds(["000002", "000001"], STORE)
        assert kept == ["before"]


class TestUpdateFundAnchor:
    """v1.7.4 手动锚覆盖(高级纠正)→ v1.9.0:真源 = 全局 anchor_overrides 表(非 item.strategy),
    仅 admin(allow_anchor=True)可改;非空登记 override,空串清 override + 单只重解析。"""

    @pytest.fixture(autouse=True)
    def _tmp_data(self, monkeypatch, tmp_path):
        # anchor_overrides.overrides_file() 动态派生自 config.DATA_DIR → 落 tmp,不碰真实 data/
        monkeypatch.setattr(config, "DATA_DIR", tmp_path)

    def _apply(self, item, anchor, allow_anchor=True):
        funds = [item]
        with _loads(funds), \
             patch.object(STORE, "save_funds"), \
             patch("web.services.fund_service.invalidate_read_cache"), \
             patch("web.services.fund_service.invalidate_today_snapshot"), \
             patch("web.services.fund_service.invalidate_intraday_pnl_snapshot"), \
             patch("web.services.fund_service.normalize_fund", side_effect=lambda x, **kw: x), \
             patch("web.services.fund_service.GLOBAL_FETCH_POOL") as pool:
            update_fund_entry(item["code"], FundUpdatePayload(anchor=anchor), allow_anchor=allow_anchor, store=STORE)
        return item, pool

    def test_set_manual_anchor_domestic(self):
        item = {"code": "009860", "name": "x", "shares": "1", "cost": "1.0"}
        item, _ = self._apply(item, "sz399986")
        assert anchor_overrides.load_overrides()["009860"] == {"anchor": "sz399986"}
        assert "strategy" not in item   # v1.9.0:不再写 item.strategy

    def test_anchor_change_invalidates_all_user_caches(self):
        item = {"code": "009860", "name": "x", "shares": "1", "cost": "1.0"}
        with _loads([item]), patch.object(STORE, "save_funds"), \
             patch("web.services.fund_service.invalidate_read_cache") as inv_read, \
             patch("web.services.fund_service.invalidate_today_snapshot") as inv_today, \
             patch("web.services.fund_service.invalidate_intraday_pnl_snapshot"), \
             patch("web.services.fund_service.normalize_fund", side_effect=lambda x, **kw: x):
            update_fund_entry(
                item["code"], FundUpdatePayload(anchor="sz399986"),
                allow_anchor=True, store=STORE,
            )
        assert "scope" not in inv_read.call_args.kwargs
        assert "scope" not in inv_today.call_args.kwargs

    def test_set_manual_anchor_overseas_registered(self):
        from core.config import IDX_TO_QT
        overseas = next(iter(IDX_TO_QT.values()))
        item = {"code": "270042", "name": "x", "shares": "1", "cost": "1.0"}
        item, _ = self._apply(item, overseas)
        assert anchor_overrides.load_overrides()["270042"] == {"anchor": overseas}
        assert "strategy" not in item

    def test_invalid_anchor_rejected(self):
        from fastapi import HTTPException
        item = {"code": "009860", "name": "x", "shares": "1", "cost": "1.0"}
        with pytest.raises(HTTPException) as exc:
            self._apply(item, "garbage123")
        assert exc.value.status_code == 400
        assert anchor_overrides.load_overrides() == {}   # 非法锚不落表

    def test_restore_auto_clears_strategy_and_resolves(self):
        # 空串 = 恢复自动:清全局 override(+ 兜清 item.strategy 残留)+ 触发单只重解析
        anchor_overrides.set_override("009860", {"anchor": "sz399986"})
        item = {"code": "009860", "name": "x", "shares": "1", "cost": "1.0",
                "strategy": {"anchor": "sz399986"}}
        with patch("web.services.fund_service.peek_resolved_anchor", return_value={
            "anchor": "sh000300", "anchor_source": "f10", "desc": "沪深300",
        }):
            item, pool = self._apply(item, "")
        assert anchor_overrides.load_overrides()["009860"]["restore_auto"] is True
        assert "strategy" not in item
        pool.submit.assert_called_once()
        assert pool.submit.call_args[0][1] == "009860"   # 单只 submit(code, name)

    def test_restore_auto_clears_manual_override_when_resolution_is_missing(self):
        anchor_overrides.set_override("009860", {"anchor": "sz399986"})
        item = {"code": "009860", "name": "x", "shares": "1", "cost": "1.0"}
        with patch("web.services.fund_service.peek_resolved_anchor", return_value=None):
            _item, pool = self._apply(item, "")
        assert anchor_overrides.load_overrides()["009860"]["restore_auto"] is True
        pool.submit.assert_called_once()

    def test_non_admin_anchor_rejected_403(self):
        # allow_anchor=False(默认)+ payload.anchor 非 None → 403,override 表不动
        from fastapi import HTTPException
        item = {"code": "009860", "name": "x", "shares": "1", "cost": "1.0"}
        with pytest.raises(HTTPException) as exc:
            self._apply(item, "sz399986", allow_anchor=False)
        assert exc.value.status_code == 403
        assert anchor_overrides.load_overrides() == {}

    @pytest.mark.parametrize("anchor", ["sz399986", "", "   "])
    def test_rejected_mixed_anchor_request_has_no_mutation_or_side_effect(self, anchor):
        """普通用户的混合字段请求先拒绝，内存对象与全局锚都不变。"""
        from copy import deepcopy

        item = {"code": "009860", "name": "原名", "shares": "1", "cost": "1.0",
                "group": "原组", "user_tags": ["原标签"], "strategy": {"anchor": "sh000300"}}
        before = deepcopy(item)
        with _loads([item]), patch.object(STORE, "save_funds") as save, \
             patch("web.services.fund_service.anchor_overrides.set_override") as override, \
             patch("web.services.fund_service.GLOBAL_FETCH_POOL") as pool, \
             patch("web.services.fund_service.invalidate_read_cache") as invalidate:
            with pytest.raises(HTTPException) as exc:
                update_fund_entry(item["code"], FundUpdatePayload(
                    anchor=anchor, name="新名", group="新组", user_tags=["新标签"]),
                    store=STORE)
        assert exc.value.status_code == 403
        assert item == before
        save.assert_not_called()
        override.assert_not_called()
        pool.submit.assert_not_called()
        invalidate.assert_not_called()

    def test_anchor_storage_failure_returns_sanitized_503_without_saving_funds(self):
        from fastapi import HTTPException
        item = {"code": "009860", "name": "x", "shares": "1", "cost": "1.0"}
        funds = [item]
        with _loads(funds), \
             patch.object(STORE, "save_funds") as save_funds, \
             patch("web.services.fund_service.anchor_overrides.set_override",
                   side_effect=anchor_overrides.AnchorOverridesStorageError(
                       "schema 不兼容:F:/secret/data/anchor_overrides.json")):
            with pytest.raises(HTTPException) as exc:
                update_fund_entry(
                    item["code"], FundUpdatePayload(anchor="sz399986"), allow_anchor=True, store=STORE)

        assert exc.value.status_code == 503
        assert exc.value.detail == "手动锚存储暂不可用，请先检查并恢复备份后重试"
        assert "F:/secret" not in exc.value.detail
        save_funds.assert_not_called()


class TestBuyFundEntryDualMode:
    """v1.8.5:buy_fund_entry 按 payload.amount 分流 —— pending 入队 / 即时加权。"""

    def _patches(self, funds):
        from contextlib import ExitStack
        stack = ExitStack()
        stack.enter_context(_loads(funds))
        stack.enter_context(patch.object(STORE, "save_funds"))
        stack.enter_context(patch("web.services.fund_service.invalidate_read_cache"))
        stack.enter_context(patch("web.services.fund_service.invalidate_today_snapshot"))
        stack.enter_context(patch("web.services.fund_service.invalidate_intraday_pnl_snapshot"))
        stack.enter_context(patch("web.services.fund_service.normalize_fund", side_effect=lambda item, *a, **k: {"code": item["code"]}))
        return stack

    def test_pending_branch_enqueues_not_touch_shares(self):
        from decimal import Decimal
        from web.schemas import BuyPayload
        funds = [{"code": "100001", "name": "测试", "shares": Decimal("1000"), "cost": Decimal("2.0"), "history": []}]
        with self._patches(funds):
            resp = buy_fund_entry("100001", BuyPayload(amount=Decimal("1000"), date="2024-02-01"), store=STORE)
        assert resp["pending"] is True
        assert resp["message"] == "已记录待结算买入"
        item = funds[0]
        assert item["shares"] == Decimal("1000")  # 未动
        assert len(item["pending_buys"]) == 1
        assert item["pending_buys"][0]["buy_amount"] == Decimal("1000.00")

    @pytest.mark.parametrize(
        ("submitted_at", "expected_date", "expected_mode"),
        [
            ("2026-06-08T14:59:59+08:00", "2026-06-08", "before15"),
            ("2026-06-08T15:00:00+08:00", "2026-06-09", "after15"),
            ("2026-06-06T10:00:00+08:00", "2026-06-08", "before15"),
            ("2026-06-06T16:00:00+08:00", "2026-06-08", "after15"),
        ],
    )
    def test_pending_default_date_obeys_cutoff_and_exchange_calendar(
        self, monkeypatch, submitted_at, expected_date, expected_mode,
    ):
        from datetime import datetime
        from decimal import Decimal
        from web.schemas import BuyPayload

        monkeypatch.setattr(
            "web.services.fund_service.now_bjt",
            lambda: datetime.fromisoformat(submitted_at),
        )
        funds = [{"code": "100001", "name": "测试", "shares": Decimal("1000"),
                  "cost": Decimal("2.0"), "history": []}]
        with self._patches(funds):
            buy_fund_entry("100001", BuyPayload(amount=Decimal("1000")), store=STORE)

        pending = funds[0]["pending_buys"][0]
        assert pending["buy_date"] == expected_date
        assert pending["cutoff_mode"] == expected_mode

    def test_pending_explicit_history_date_is_not_rewritten_by_current_cutoff(self, monkeypatch):
        from datetime import datetime
        from decimal import Decimal
        from web.schemas import BuyPayload

        monkeypatch.setattr(
            "web.services.fund_service.now_bjt",
            lambda: datetime.fromisoformat("2026-06-08T16:00:00+08:00"),
        )
        funds = [{"code": "100001", "name": "测试", "shares": Decimal("1000"),
                  "cost": Decimal("2.0"), "history": []}]
        with self._patches(funds):
            buy_fund_entry(
                "100001",
                BuyPayload(amount=Decimal("1000"), date="2024-02-01"),
                store=STORE,
            )

        assert funds[0]["pending_buys"][0]["buy_date"] == "2024-02-01"

    @pytest.mark.parametrize(
        ("submitted_at", "buy_date", "cutoff_mode"),
        [
            ("2026-06-08T16:00:00+08:00", "2026-06-09", "after15"),    # 周一盘后 → 周二
            ("2026-06-06T10:00:00+08:00", "2026-06-08", "before15"),   # 周六 → 下周一(当天起首个交易日)
            ("2026-06-05T16:00:00+08:00", "2026-06-08", "after15"),    # 周五盘后 → 下周一
            ("2026-06-08T16:00:00+08:00", "2026-06-09", None),         # 不带时段的客户端:两个目标都认
        ],
    )
    def test_pending_future_date_on_calendar_target_is_accepted(
        self, monkeypatch, submitted_at, buy_date, cutoff_mode,
    ):
        """v1.14.2:买入弹窗盘后 / 休市日提交的是按交易日历算出的未来成交日,服务端复核后入队。"""
        from datetime import datetime
        from decimal import Decimal
        from web.schemas import BuyPayload

        monkeypatch.setattr(
            "web.services.fund_service.now_bjt",
            lambda: datetime.fromisoformat(submitted_at),
        )
        funds = [{"code": "100001", "name": "测试", "shares": Decimal("1000"),
                  "cost": Decimal("2.0"), "history": []}]
        with self._patches(funds):
            resp = buy_fund_entry(
                "100001",
                BuyPayload(amount=Decimal("1000"), date=buy_date, cutoff_mode=cutoff_mode),
                store=STORE,
            )

        assert resp["pending"] is True
        pending = funds[0]["pending_buys"][0]
        assert pending["buy_date"] == buy_date
        assert pending["cutoff_mode"] == cutoff_mode
        assert funds[0]["shares"] == Decimal("1000")

    @pytest.mark.parametrize(
        ("submitted_at", "buy_date", "cutoff_mode"),
        [
            ("2026-06-08T16:00:00+08:00", "2026-06-10", "after15"),    # 隔了一个交易日
            ("2026-06-08T10:00:00+08:00", "2026-06-09", "before15"),   # 盘前时段的目标是当天
            ("2026-06-06T10:00:00+08:00", "2026-06-07", "before15"),   # 周日不是交易日
            ("2026-06-08T16:00:00+08:00", "2026-06-10", None),
        ],
    )
    def test_pending_future_date_off_calendar_target_is_rejected(
        self, monkeypatch, submitted_at, buy_date, cutoff_mode,
    ):
        from datetime import datetime
        from decimal import Decimal
        from fastapi import HTTPException
        from web.schemas import BuyPayload

        monkeypatch.setattr(
            "web.services.fund_service.now_bjt",
            lambda: datetime.fromisoformat(submitted_at),
        )
        funds = [{"code": "100001", "name": "测试", "shares": Decimal("1000"),
                  "cost": Decimal("2.0"), "history": []}]
        with self._patches(funds):
            with pytest.raises(HTTPException) as exc:
                buy_fund_entry(
                    "100001",
                    BuyPayload(amount=Decimal("1000"), date=buy_date, cutoff_mode=cutoff_mode),
                    store=STORE,
                )
            STORE.save_funds.assert_not_called()

        assert exc.value.status_code == 400
        assert "按交易日历计算的目标日期" in exc.value.detail
        assert not funds[0].get("pending_buys")

    def test_pending_default_date_cannot_override_server_cutoff(self, monkeypatch):
        from datetime import datetime
        from decimal import Decimal
        from web.schemas import BuyPayload

        monkeypatch.setattr(
            "web.services.fund_service.now_bjt",
            lambda: datetime.fromisoformat("2026-06-08T16:00:00+08:00"),
        )
        funds = [{"code": "100001", "name": "测试", "shares": Decimal("1000"),
                  "cost": Decimal("2.0"), "history": []}]
        with self._patches(funds):
            buy_fund_entry(
                "100001", BuyPayload(amount=Decimal("1000"), cutoff_mode="before15"),
                store=STORE,
            )

        pending = funds[0]["pending_buys"][0]
        assert pending["buy_date"] == "2026-06-09"
        assert pending["cutoff_mode"] == "after15"

    def test_immediate_branch_buys_weighted(self):
        from decimal import Decimal
        from web.schemas import BuyPayload
        funds = [{"code": "100001", "name": "测试", "shares": Decimal("0"),
                  "cost": Decimal("0"), "total_cost": Decimal("0"), "history": []}]
        with self._patches(funds):
            resp = buy_fund_entry("100001", BuyPayload(shares=Decimal("100"), nav=Decimal("2.0"), fee_rate=Decimal("0"), date="2024-02-01"), store=STORE)
        assert resp["pending"] is False
        assert resp["message"] == "加仓成功"
        item = funds[0]
        assert item["shares"] == Decimal("100.00")
        assert "pending_buys" not in item


class TestUpdateFundMarketGroup:
    """v1.8.12 #11:市场归属手动覆盖 —— 非空写 item['market_group'];空串恢复自动(pop)。"""

    def _apply(self, item, market_group):
        funds = [item]
        with _loads(funds), \
             patch.object(STORE, "save_funds"), \
             patch("web.services.fund_service.invalidate_read_cache"), \
             patch("web.services.fund_service.invalidate_today_snapshot"), \
             patch("web.services.fund_service.invalidate_intraday_pnl_snapshot"), \
             patch("web.services.fund_service.normalize_fund", side_effect=lambda x, **kw: x):
            update_fund_entry(item["code"], FundUpdatePayload(market_group=market_group), store=STORE)
        return item

    def test_set_override(self):
        item = {"code": "018229", "name": "某某优选混合A", "shares": "1", "cost": "1.0"}
        item = self._apply(item, "海外")
        assert item["market_group"] == "海外"

    def test_clear_restores_auto(self):
        item = {"code": "018229", "name": "某某优选混合A", "shares": "1", "cost": "1.0",
                "market_group": "海外"}
        item = self._apply(item, "")
        assert "market_group" not in item

    def test_none_unchanged(self):
        item = {"code": "018229", "name": "某某优选混合A", "shares": "1", "cost": "1.0",
                "market_group": "海外"}
        funds = [item]
        with _loads(funds), \
             patch.object(STORE, "save_funds"), \
             patch("web.services.fund_service.invalidate_read_cache"), \
             patch("web.services.fund_service.invalidate_today_snapshot"), \
             patch("web.services.fund_service.invalidate_intraday_pnl_snapshot"), \
             patch("web.services.fund_service.normalize_fund", side_effect=lambda x, **kw: x):
            update_fund_entry(item["code"], FundUpdatePayload(name="新名字"), store=STORE)
        assert item["market_group"] == "海外"


class TestCreateFundOrder:
    """v1.12.16 D01:新基金插到 funds.json 最前(默认排序即列表顺序，重新登录 / 换设备后仍排第一),
    其余行相对顺序不变；加自选与加持仓走同一入口。"""

    @pytest.mark.parametrize("payload", [
        FundCreatePayload(code="000003", name="新自选"),
        FundCreatePayload(code="000003", name="新持仓", shares="100", cost="1.5"),
    ])
    def test_new_fund_goes_first_and_others_keep_relative_order(self, payload):
        rows = [
            {"code": "000001", "name": "甲", "shares": Decimal("0"), "total_cost": Decimal("0"),
             "created": "2026-10-01"},
            {"code": "000002", "name": "乙", "shares": Decimal("100"), "total_cost": Decimal("150"),
             "cost": Decimal("1.5"), "created": "2026-10-01"},
        ]
        saved = {}
        with _loads(rows), \
             patch.object(STORE, "save_funds", side_effect=lambda fl: saved.update(order=[f["code"] for f in fl])), \
             patch("web.services.fund_service.invalidate_read_cache"), \
             patch("web.services.fund_service.invalidate_today_snapshot"), \
             patch("web.services.fund_service._soft_write_token", return_value=None), \
             patch("web.services.fund_service.GLOBAL_FETCH_POOL", SimpleNamespace(submit=lambda *a: None)):
            res = create_fund_entry(payload, store=STORE)
        assert res["ok"] is True
        assert saved["order"] == ["000003", "000001", "000002"]


class TestFundsEventRegistration:
    """v1.13.x 阶段 B:硬资金写入(买入两种模式 / 卖出 / PUT 金额字段与建仓日 / 删持仓)在资金锁内、`_save` 与两个读缓存
    失效之后登记首页资金事件(资金行写后从盘上重读;`codes` 与该路径清 `intraday_pnl_snapshot` 的代码同义,不变量 #11);
    释放资金锁、`normalize_fund` 与 `invalidate_intraday_pnl_snapshot` 之后才 `submit` / `wait`(`submit` 在 finally 里,
    之后的步骤抛异常也照常提交)。软写入、元信息 PUT、手动锚、纯自选删除、
    排序、批量改分组不登记;登记返回 None / 抛异常、回执超时 / 跳过 / 异常都不改变响应体。"""

    class _DepthLock:
        """可重入探针锁:记录调用点是否处在资金锁内。"""

        def __init__(self):
            self.depth = 0

        def __enter__(self):
            self.depth += 1
            return self

        def __exit__(self, *_exc):
            self.depth -= 1
            return False

        @property
        def held(self):
            return self.depth > 0

    class _Ticket:
        def __init__(self, events, lock, outcome="published"):
            self.events, self.lock, self.outcome = events, lock, outcome

        def submit(self):
            self.events.append(("submit", self.lock.held))

        def wait(self, timeout):
            self.events.append(("wait", timeout, self.lock.held))
            return self.outcome

    @staticmethod
    def _held(code="000001"):
        return {"code": code, "name": "持仓", "shares": Decimal("100"), "cost": Decimal("1.0"),
                "total_cost": Decimal("100"), "created": "2026-01-01",
                "history": [{"type": "buy", "date": "2026-01-01", "shares": "100", "nav": "1.0"}]}

    @staticmethod
    def _watch(code="000003"):
        return {"code": code, "name": "自选", "shares": Decimal("0"), "total_cost": Decimal("0"),
                "created": "2026-10-01"}

    @contextmanager
    def _rig(self, monkeypatch, rows, *, armed=True, register="ticket", outcome="published",
             reload_status="ok", fail=None):
        """探针:资金锁深度、写盘 / 写后重读 / 失效 / 写后 token / 登记 / 响应构造 / 清快照 / 回执的调用顺序与当时是否持锁。
        写盘之后的读取返回盘上「重读」的新列表(深拷贝,状态 `reload_status`);`fail` = 让 normalize / intraday 抛异常。"""
        from web.services import api_service, dashboard_state, page_refresh

        lock = self._DepthLock()
        events, registered, reloaded, saves = [], [], [], {"n": 0, "rows": None}

        def _save(fl):
            saves["n"] += 1
            saves["rows"] = fl
            STORE.funds = fl
            events.append(("save", lock.held))

        def _load_with_status():
            if saves["n"] == 0:
                return STORE.funds, STORE.status
            fresh = copy.deepcopy(list(STORE.funds))          # 写后重读:与调用方内存列表不是同一对象
            reloaded.append(fresh)
            events.append(("reload", lock.held))
            return fresh, reload_status

        def _normalize(it, **kw):
            events.append(("normalize", lock.held))
            if fail == "normalize":
                raise RuntimeError("probe")
            return {"code": it["code"]}

        def _intraday(code, store):
            events.append(("inval_intraday", code, lock.held))
            if fail == "intraday":
                raise RuntimeError("probe")

        def _token(store):
            assert store is STORE
            events.append(("token", lock.held))
            return ("2026-11-03", "funds.json", saves["n"])

        def _revision(store):
            events.append(("revision" if saves["n"] else "check_revision", lock.held))
            return f"rev{saves['n']}"

        def _register(store, rows_arg, codes, after_token, after_revision, *, before_token=None):
            events.append(("register", lock.held))
            registered.append({"store": store, "rows": rows_arg, "rows_copy": [dict(r) for r in rows_arg],
                               "saved": saves["rows"], "codes": codes, "after_token": after_token,
                               "after_revision": after_revision, "before_token": before_token})
            if register == "raise":
                raise RuntimeError("probe")
            return None if register == "none" else self._Ticket(events, lock, outcome)

        monkeypatch.setattr(dashboard_state, "enabled", lambda: armed)
        monkeypatch.setattr(dashboard_state.MANAGER, "is_running", lambda: True)
        monkeypatch.setattr(dashboard_state.MANAGER, "register_funds_write", _register)
        monkeypatch.setattr(page_refresh, "source_token", _token)
        monkeypatch.setattr(api_service, "funds_revision_of", _revision)
        fs = "web.services.fund_service."
        with _loads(rows), \
             patch.object(STORE, "_lock", lock), \
             patch.object(STORE, "save_funds", side_effect=_save), \
             patch.object(STORE, "load_funds_with_status", side_effect=_load_with_status), \
             patch(fs + "invalidate_read_cache", side_effect=lambda *a, **k: events.append(("inval_read", lock.held))), \
             patch(fs + "invalidate_today_snapshot", side_effect=lambda *a, **k: events.append(("inval_snap", lock.held))), \
             patch(fs + "_purge_user_cache", side_effect=lambda store, codes: events.append(("purge", lock.held))), \
             patch(fs + "_soft_write_token", return_value="soft-before"), \
             patch(fs + "_keep_pages_after_soft_write",
                   side_effect=lambda store, before: events.append(("keep", before, lock.held))), \
             patch(fs + "normalize_fund", side_effect=_normalize), \
             patch(fs + "invalidate_intraday_pnl_snapshot", side_effect=_intraday), \
             patch(fs + "GLOBAL_FETCH_POOL", SimpleNamespace(submit=lambda *a: None)):
            yield SimpleNamespace(events=events, registered=registered, reloaded=reloaded, lock=lock)

    _HARD_TAIL = [("reload", True), ("token", True), ("revision", True), ("register", True)]
    _RECEIPT = [("submit", False), ("wait", 2.0, False)]

    def _assert_registered(self, rig, codes):
        assert len(rig.registered) == 1
        call = rig.registered[0]
        assert call["store"] is STORE
        assert call["rows"] is rig.reloaded[-1] and call["rows"] is not call["saved"]   # 写后从盘上重读的那份
        assert call["rows"] == call["saved"]                                   # 内容 = 刚 _save 的资金行
        assert call["codes"] == codes
        assert call["before_token"] == ("2026-11-03", "funds.json", 0)         # 写前:资金锁内、写盘前
        assert call["after_token"] == ("2026-11-03", "funds.json", 1)          # 写后:_save 与失效之后
        assert call["after_revision"] == "rev1"
        return call

    @staticmethod
    def _buy_amount():
        from web.schemas import BuyPayload
        return BuyPayload(amount=Decimal("500"), fee_rate=Decimal("0.0015"), date="2026-10-30",
                          cutoff_mode="before15")

    @staticmethod
    def _buy_instant():
        from web.schemas import BuyPayload
        return BuyPayload(shares=Decimal("10"), nav=Decimal("1.5"), fee_rate=Decimal("0"), date="2026-10-30")

    @staticmethod
    def _sell():
        from web.schemas import SellPayload
        return SellPayload(all=True, nav=Decimal("1.5"), date="2026-10-30", redeem_fee_rate=Decimal("0.005"))

    def test_buy_amount_mode_registers_inside_lock_and_waits_after_unlock(self, monkeypatch):
        with self._rig(monkeypatch, [self._held()]) as rig:
            resp = buy_fund_entry("000001", self._buy_amount(), store=STORE)
        assert resp["ok"] is True and resp["pending"] is True
        assert rig.events == [("token", True), ("save", True), ("inval_read", True), ("inval_snap", True),
                              *self._HARD_TAIL, ("normalize", False), ("inval_intraday", "000001", False),
                              *self._RECEIPT]
        call = self._assert_registered(rig, ("000001",))
        assert call["rows_copy"][0]["pending_buys"]                             # 写后资金行(含新在途)

    def test_buy_instant_registers(self, monkeypatch):
        with self._rig(monkeypatch, [self._held()]) as rig:
            resp = buy_fund_entry("000001", self._buy_instant(), store=STORE)
        assert resp["pending"] is False
        assert rig.events[-5:] == [("register", True), ("normalize", False), ("inval_intraday", "000001", False),
                                   *self._RECEIPT]
        call = self._assert_registered(rig, ("000001",))
        assert call["rows_copy"][0]["shares"] == Decimal("110.00")

    def test_sell_registers(self, monkeypatch):
        with self._rig(monkeypatch, [self._held()]) as rig:
            resp = sell_fund_entry("000001", self._sell(), store=STORE)
        assert resp["ok"] is True
        assert rig.events == [("token", True), ("save", True), ("inval_read", True), ("inval_snap", True),
                              *self._HARD_TAIL, ("normalize", False), ("inval_intraday", "000001", False),
                              *self._RECEIPT]
        self._assert_registered(rig, ("000001",))

    @pytest.mark.parametrize("fields", [{"shares": "50"}, {"total_cost": "80"}, {"shares": "50", "cost": "1.1"},
                                        {"cash_dividend": {"amount": "3.20", "date": "2026-10-20"}}])
    def test_put_position_fields_register_the_code(self, monkeypatch, fields):
        with self._rig(monkeypatch, [self._held()]) as rig:
            update_fund_entry("000001", FundUpdatePayload(**fields), store=STORE)
        assert rig.events == [("token", True), ("save", True), ("inval_read", True), ("inval_snap", True),
                              ("keep", None, True), *self._HARD_TAIL, ("normalize", False),
                              ("inval_intraday", "000001", False), *self._RECEIPT]
        self._assert_registered(rig, ("000001",))

    def test_put_created_only_registers_with_no_codes(self, monkeypatch):
        """只改建仓日:硬资金写入照登记,但写路由不清盘中快照 → 受影响代码为空(与写路由同义)。"""
        with self._rig(monkeypatch, [self._held()]) as rig:
            update_fund_entry("000001", FundUpdatePayload(created="2025-12-01"), store=STORE)
        assert ("inval_intraday", "000001", False) not in rig.events
        assert rig.events[-4:] == [("register", True), ("normalize", False), *self._RECEIPT]
        self._assert_registered(rig, ())

    @pytest.mark.parametrize("fields", [{"group": "核心仓"}, {"name": "改名"}, {"user_tags": ["消费"]},
                                        {"market_group": "海外"}])
    def test_put_metadata_does_not_register(self, monkeypatch, fields):
        with self._rig(monkeypatch, [self._held()]) as rig:
            update_fund_entry("000001", FundUpdatePayload(**fields), store=STORE)
        assert rig.registered == []
        assert [e for e in rig.events if e[0] in ("reload", "token", "submit", "wait")] == []
        assert ("keep", "soft-before", True) in rig.events

    def test_put_anchor_does_not_register(self, monkeypatch, tmp_path):
        monkeypatch.setattr(config, "DATA_DIR", tmp_path)         # anchor_overrides 落 tmp,不碰真实 data/
        with self._rig(monkeypatch, [self._held()]) as rig:
            update_fund_entry("000001", FundUpdatePayload(anchor="sz399986", shares="50"), allow_anchor=True,
                              store=STORE)
        assert rig.registered == []
        assert [e for e in rig.events if e[0] in ("token", "submit", "wait")] == []

    def test_delete_holding_registers_after_purge(self, monkeypatch):
        with self._rig(monkeypatch, [self._held(), self._watch()]) as rig:
            resp = delete_fund_entry("000001", store=STORE)
        assert resp["ok"] is True
        assert rig.events == [("token", True), ("save", True), ("inval_read", True), ("inval_snap", True),
                              ("purge", True), ("keep", None, True), *self._HARD_TAIL, *self._RECEIPT]
        call = self._assert_registered(rig, ("000001",))
        assert [row["code"] for row in call["rows_copy"]] == ["000003"]

    def test_delete_pure_watch_does_not_register(self, monkeypatch):
        with self._rig(monkeypatch, [self._held(), self._watch()]) as rig:
            delete_fund_entry("000003", store=STORE)
        assert rig.registered == []
        assert ("keep", "soft-before", True) in rig.events
        assert [e for e in rig.events if e[0] in ("token", "submit", "wait")] == []

    def test_batch_delete_registers_only_held_codes(self, monkeypatch):
        rows = [self._watch("000003"), self._held("000001"), self._held("000002")]
        with self._rig(monkeypatch, rows) as rig:
            resp = batch_delete_funds_entry(["000002", "000003", "000001"], store=STORE, expected_revision="rev0")
        assert resp["succeeded_count"] == 3
        assert rig.events == [("check_revision", True), ("token", True), ("save", True), ("inval_read", True), ("inval_snap", True),
                              ("purge", True), ("keep", None, True), *self._HARD_TAIL, *self._RECEIPT]
        call = self._assert_registered(rig, ("000001", "000002"))               # 纯自选 000003 不在受影响代码里
        assert call["rows_copy"] == []

    def test_batch_delete_all_watch_or_all_failed_does_not_register(self, monkeypatch):
        with self._rig(monkeypatch, [self._watch("000003"), self._held("000001")]) as rig:
            batch_delete_funds_entry(["000003"], store=STORE, expected_revision="rev0")
            batch_delete_funds_entry(["999999"], store=STORE, expected_revision="rev1")
        assert rig.registered == []
        assert [e for e in rig.events if e[0] in ("token", "submit", "wait")] == []

    def test_reorder_and_batch_group_and_create_do_not_register(self, monkeypatch):
        with self._rig(monkeypatch, [self._held("000001"), self._held("000002")]) as rig:
            reorder_funds(["000002", "000001"], STORE)
            batch_update_funds_entry(["000001"], group="观察", store=STORE, expected_revision="rev1")
            create_fund_entry(FundCreatePayload(code="000004", name="新持仓", shares="10", cost="1.5"), store=STORE)
        assert rig.registered == []
        assert [e for e in rig.events if e[0] in ("token", "submit", "wait")] == []

    def _baseline(self, monkeypatch, call):
        """状态机关闭时的同一写入:不取写前 token、不登记、不等回执(今天的路径)。"""
        with self._rig(monkeypatch, [self._held(), self._watch()], armed=False) as rig:
            resp = call()
        assert rig.registered == []
        assert [e for e in rig.events
                if e[0] in ("reload", "token", "revision", "register", "submit", "wait")] == []
        return resp

    _CALLS = {
        "buy_amount": lambda self: buy_fund_entry("000001", self._buy_amount(), store=STORE),
        "buy_instant": lambda self: buy_fund_entry("000001", self._buy_instant(), store=STORE),
        "sell": lambda self: sell_fund_entry("000001", self._sell(), store=STORE),
        "put": lambda self: update_fund_entry("000001", FundUpdatePayload(shares="50"), store=STORE),
        "delete": lambda self: delete_fund_entry("000001", store=STORE),
        "batch_delete": lambda self: batch_delete_funds_entry(["000001", "000003"], store=STORE, expected_revision="rev0"),
    }

    @pytest.mark.parametrize("name", list(_CALLS))
    def test_register_none_skips_receipt_and_response_unchanged(self, monkeypatch, name):
        call = self._CALLS[name]
        baseline = self._baseline(monkeypatch, lambda: call(self))
        with self._rig(monkeypatch, [self._held(), self._watch()], register="none") as rig:
            resp = call(self)
        assert len(rig.registered) == 1
        assert [e for e in rig.events if e[0] in ("submit", "wait")] == []
        assert resp == baseline

    @pytest.mark.parametrize("outcome", ["published", "timeout", "skipped:aux_missing", "skipped:stopped"])
    @pytest.mark.parametrize("name", ["buy_amount", "sell", "put", "delete"])
    def test_any_receipt_outcome_keeps_response(self, monkeypatch, name, outcome):
        call = self._CALLS[name]
        baseline = self._baseline(monkeypatch, lambda: call(self))
        with self._rig(monkeypatch, [self._held(), self._watch()], outcome=outcome) as rig:
            resp = call(self)
        assert rig.events[-2:] == self._RECEIPT
        assert resp == baseline

    @pytest.mark.parametrize("name", list(_CALLS))
    def test_register_exception_never_fails_the_write(self, monkeypatch, caplog, name):
        call = self._CALLS[name]
        baseline = self._baseline(monkeypatch, lambda: call(self))
        with caplog.at_level("WARNING", logger="web.services.fund_service"), \
             self._rig(monkeypatch, [self._held(), self._watch()], register="raise") as rig:
            resp = call(self)
        assert resp == baseline
        assert ("save", True) in rig.events
        assert [e for e in rig.events if e[0] in ("submit", "wait")] == []
        assert any("首页资金事件登记失败" in r.getMessage() and r.levelname == "WARNING" for r in caplog.records)

    def test_receipt_exception_and_token_failure_never_fail_the_write(self, monkeypatch, caplog):
        from web.services import page_refresh
        baseline = self._baseline(monkeypatch, lambda: buy_fund_entry("000001", self._buy_amount(), store=STORE))

        class _Broken(self._Ticket):
            def wait(self, timeout):
                raise RuntimeError("probe")

        with caplog.at_level("WARNING", logger="web.services.fund_service"), \
             self._rig(monkeypatch, [self._held(), self._watch()]) as rig:
            monkeypatch.setattr(dashboard_state_manager(), "register_funds_write",
                                lambda *a, **k: _Broken(rig.events, rig.lock))
            assert buy_fund_entry("000001", self._buy_amount(), store=STORE) == baseline
        assert any("首页资金事件回执异常" in r.getMessage() for r in caplog.records)
        caplog.clear()
        with caplog.at_level("WARNING", logger="web.services.fund_service"), \
             self._rig(monkeypatch, [self._held(), self._watch()]) as rig:
            monkeypatch.setattr(page_refresh, "source_token", lambda store: (_ for _ in ()).throw(OSError("probe")))
            assert buy_fund_entry("000001", self._buy_amount(), store=STORE) == baseline
        assert rig.registered == []                                            # 写前标记失败 → 不登记
        assert any("首页资金事件写前标记失败" in r.getMessage() for r in caplog.records)

    def test_receipt_wait_is_recorded_as_stage_and_log_without_account_data(self, monkeypatch, caplog):
        from web.observability import bind_observation, start_observation, unbind_observation
        obs = start_observation("POST")
        token = bind_observation(obs)
        try:
            with caplog.at_level("INFO", logger="web.services.fund_service"), \
                 self._rig(monkeypatch, [self._held()], outcome="timeout"):
                buy_fund_entry("000001", self._buy_amount(), store=STORE)
        finally:
            unbind_observation(token)
        stages = {name: count for name, _total, count in obs.stages_snapshot()}
        assert stages.get("funds_event_wait") == 1
        lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("funds_event receipt")]
        assert len(lines) == 1 and "outcome=timeout" in lines[0] and "ms=" in lines[0]
        assert "000001" not in lines[0] and STORE.username not in lines[0] and "500" not in lines[0]

    @pytest.mark.parametrize("status", ["decode_error", "list_invalid"])
    @pytest.mark.parametrize("name", ["buy_amount", "sell", "put", "delete"])
    def test_reload_not_ok_skips_registration(self, monkeypatch, caplog, name, status):
        call = self._CALLS[name]
        baseline = self._baseline(monkeypatch, lambda: call(self))
        with caplog.at_level("WARNING", logger="web.services.fund_service"), \
             self._rig(monkeypatch, [self._held(), self._watch()], reload_status=status) as rig:
            resp = call(self)
        assert resp == baseline
        assert ("reload", True) in rig.events and rig.registered == []
        assert [e for e in rig.events if e[0] in ("token", "revision", "submit", "wait")] == [("token", True)]
        assert any("写后资金表状态" in r.getMessage() and status in r.getMessage() for r in caplog.records)

    @pytest.mark.parametrize("fail", ["normalize", "intraday"])
    @pytest.mark.parametrize("name", ["buy_amount", "buy_instant", "sell", "put"])
    def test_submit_happens_even_if_post_lock_step_raises(self, monkeypatch, name, fail):
        """写入已落盘:释放资金锁后 normalize / 清盘中快照抛异常,请求照旧抛出,但资金事件照常提交(不滞留);不等回执。"""
        call = self._CALLS[name]
        with self._rig(monkeypatch, [self._held(), self._watch()], fail=fail) as rig:
            with pytest.raises(RuntimeError, match="probe"):
                call(self)
        assert ("save", True) in rig.events and len(rig.registered) == 1
        assert rig.events[-1] == ("submit", False)
        assert not any(e[0] == "wait" for e in rig.events)
        assert rig.events.index(("register", True)) < rig.events.index(("submit", False))

    def test_registered_rows_carry_real_loader_classification_of_dirty_money(self, monkeypatch, tmp_path):
        """真实 UserStore:另一只基金的份额是脏值 → 登记的 rows 就是 loader 重读的结果(脏值洗成 DirtyDecimal),
        经 B1 的 deepcopy(list(rows)) 后,校验裁定与视图代码仍与完整周期 `load_funds_table()` 逐位一致。"""
        import json

        from core import funds_schema
        from core.money import DirtyDecimal
        from core.user_store import UserStore
        from web.services import api_service, dashboard_state, fund_service

        monkeypatch.setattr(config, "DATA_DIR", tmp_path)
        store = UserStore("alice")
        store.ensure_dirs()
        store.funds_file.write_text(json.dumps({"_schema_version": config.FUNDS_SCHEMA_VERSION, "funds": [
            {"code": "000001", "name": "目标", "shares": "100", "cost": "1.0000", "total_cost": "100.00",
             "created": "2026-01-05", "history": []},
            {"code": "000002", "name": "脏份额", "shares": "坏值", "cost": "1.0000", "total_cost": "100.00",
             "created": "2026-01-05", "history": []},
        ]}, ensure_ascii=False), encoding="utf-8")
        captured = []
        monkeypatch.setattr(dashboard_state, "enabled", lambda: True)
        monkeypatch.setattr(dashboard_state.MANAGER, "is_running", lambda: True)
        monkeypatch.setattr(dashboard_state.MANAGER, "register_funds_write",
                            lambda store_, rows, codes, after, rev, *, before_token=None: captured.append(
                                (copy.deepcopy(list(rows)), after, rev)))
        monkeypatch.setattr(fund_service, "normalize_fund", lambda it, **kw: {"code": it["code"]})
        monkeypatch.setattr(fund_service, "invalidate_intraday_pnl_snapshot", lambda code, store: None)
        buy_fund_entry("000001", self._buy_amount(), store=store)
        assert len(captured) == 1
        rows, after, rev = captured[0]
        dirty = next(row for row in rows if row["code"] == "000002")
        assert type(dirty["shares"]) is DirtyDecimal                          # loader 的洗数分类,不是原始脏串
        assert next(row for row in rows if row["code"] == "000001")["pending_buys"]   # 写后资金(新在途)
        cycle = store.load_funds_table()                                       # 完整周期用的同一个 loader
        derived = funds_schema.validate_rows(rows)
        assert derived.verdicts == cycle.verdicts
        assert (funds_schema.view_codes(funds_schema.read_views(derived, consumer="monitor", scope="alice"))
                == funds_schema.view_codes(funds_schema.read_views(cycle, consumer="monitor", scope="alice")))
        assert after == page_refresh_source_token(store) and rev == api_service.funds_revision_of(store)

    def test_receipt_timeout_constant(self):
        from web.services import fund_service
        assert fund_service.FUNDS_EVENT_RECEIPT_SECONDS == 2.0


def dashboard_state_manager():
    from web.services import dashboard_state
    return dashboard_state.MANAGER


def page_refresh_source_token(store):
    from web.services import page_refresh
    return page_refresh.source_token(store)
