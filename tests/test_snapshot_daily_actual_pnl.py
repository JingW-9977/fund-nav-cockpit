"""record_daily_snapshot 今日点 actual_daily_pnl 契约(v1.6.55 起；v1.12.12 从收益日历测试拆出)。

收益日历自 v1.12.12 起由 earnings_service 按官方净值日另行计算，不再读快照点上的
actual_daily_pnl；但快照写入链仍遵守「只接受完整 official 组合、estimate/preview 永不记持有
收益」的红线，旧版固化字段在替换同日快照时原样继承。
"""
from datetime import date
from decimal import Decimal
from unittest.mock import patch

import pytest

import web.services.snapshot_service as snap
from web.services.snapshot_service import record_daily_snapshot
from tests.store_helpers import FakeStore

STORE = FakeStore()


@pytest.fixture(autouse=True)
def _fresh_store():
    global STORE
    STORE = FakeStore()


class TestRecordDailySnapshotActualPnl:
    """今日点 actual_daily_pnl 只接受完整 official 组合；estimate/preview 永不记持有收益。"""

    def setup_method(self):
        snap._LAST_SNAP_DATE.clear()

    def teardown_method(self):
        snap._LAST_SNAP_DATE.clear()

    def test_today_rejects_estimate_when_any_official_missing(self, tmp_path):
        fund_list = [
            {"code": "A", "name": "A", "shares": 100, "cost": 1.0, "created": "2026-01-01"},
            {"code": "B", "name": "B", "shares": 50, "cost": 1.0, "created": "2026-01-01"},
        ]
        monitor_data = {
            "fund_list": fund_list,
            "results": [
                {"code": "A", "shares": 100, "market_val": 150, "cost": 100},
                {"code": "B", "shares": 50, "market_val": 80, "cost": 70},
            ],
        }
        # A 已确认；B 只有 estimate。组合实际收益必须保持未记账，不能写 3+4。
        positions_payload = {
            "positions": [
                {"official_daily_pnl": 3.0, "estimated_daily_pnl": 2.5},
                {"official_daily_pnl": None, "estimated_daily_pnl": 4.0},
            ],
            "total_rate": 12.0, "holding_pnl_cost": Decimal("100.005"),
        }
        STORE.root = tmp_path                       # T57:history 落 store.history_file
        snap_file = STORE.history_file
        with patch.object(snap, "today_bjt", return_value=date(2026, 6, 16)), \
             patch("web.fund_ops.build_positions_payload", return_value=positions_payload), \
             patch.object(STORE, "load_funds", return_value=fund_list):
            record_daily_snapshot(monitor_data, store=STORE)
        import json
        hist = json.loads(snap_file.read_text(encoding="utf-8"))
        assert hist[-1]["actual_daily_pnl"] is None
        assert hist[-1]["total_cost"] == 170
        assert hist[-1]["holding_pnl_cost"] == 100
        assert hist[-1]["pnl_rate"] == 12

    def test_today_all_official_writes_sum(self, tmp_path):
        fund_list, monitor_data = self._monitor_data()
        payload = {"positions": [
            {"official_daily_pnl": 3.0, "estimated_daily_pnl": 999.0},
            {"official_daily_pnl": 4.0, "estimated_daily_pnl": 999.0},
        ], "total_rate": 12.0}
        hist = self._run(tmp_path, payload, fund_list, monitor_data)
        assert hist[-1]["actual_daily_pnl"] == 7.0

    def test_today_rewrite_preserves_persisted_official_fact_and_marker(self, tmp_path):
        fund_list, monitor_data = self._monitor_data()
        STORE.root = tmp_path
        snap._save_history([{
            "date": "2026-06-16", "market_val": 100, "total_cost": 100,
            "fund_count": 2, "actual_daily_pnl": "6.50",
            "actual_pnl_basis": "official_ljjz_v1",
            "_earnings_persist_from": "2026-06-16",
        }], STORE)
        payload = {"positions": [
            {"official_daily_pnl": None}, {"official_daily_pnl": None},
        ], "total_rate": 12.0}
        hist = self._run(tmp_path, payload, fund_list, monitor_data)
        assert hist[-1]["actual_daily_pnl"] == "6.50"
        assert hist[-1]["actual_pnl_basis"] == "official_ljjz_v1"
        assert hist[-1]["_earnings_persist_from"] == "2026-06-16"

    def _monitor_data(self):
        fund_list = [
            {"code": "A", "name": "A", "shares": 100, "cost": 1.0, "created": "2026-01-01"},
            {"code": "B", "name": "B", "shares": 50, "cost": 1.0, "created": "2026-01-01"},
        ]
        return fund_list, {
            "fund_list": fund_list,
            "results": [
                {"code": "A", "shares": 100, "market_val": 150, "cost": 100},
                {"code": "B", "shares": 50, "market_val": 80, "cost": 70},
            ],
        }

    def _run(self, tmp_path, positions_payload, fund_list, monitor_data):
        STORE.root = tmp_path                       # T57:history 落 store.history_file
        snap_file = STORE.history_file
        with patch.object(snap, "today_bjt", return_value=date(2026, 6, 16)), \
             patch("web.fund_ops.build_positions_payload", return_value=positions_payload), \
             patch.object(STORE, "load_funds", return_value=fund_list):
            record_daily_snapshot(monitor_data, store=STORE)
        import json
        return json.loads(snap_file.read_text(encoding="utf-8"))

    def test_position_missing_both_pnls_writes_none(self, tmp_path):
        # codex round-3 P2:某持仓 official+estimated 都缺 → 不写部分和,留 None(否则低估)
        fund_list, monitor_data = self._monitor_data()
        payload = {"positions": [
            {"official_daily_pnl": 3.0, "estimated_daily_pnl": 2.5},
            {"official_daily_pnl": None, "estimated_daily_pnl": None},  # B 两者都缺
        ], "total_rate": 12.0}
        hist = self._run(tmp_path, payload, fund_list, monitor_data)
        assert hist[-1]["actual_daily_pnl"] is None

    def test_omitted_fund_writes_none(self, tmp_path):
        # 持仓数(len held)与 positions 数不等(某 share>0 基金无 act 被漏)→ 留 None
        fund_list, monitor_data = self._monitor_data()  # held = 2
        payload = {"positions": [
            {"official_daily_pnl": 3.0, "estimated_daily_pnl": 2.5},  # 只有 1 个(B 被漏)
        ], "total_rate": 12.0}
        hist = self._run(tmp_path, payload, fund_list, monitor_data)
        assert hist[-1]["actual_daily_pnl"] is None

    def test_market_closed_position_contributes_zero(self, tmp_path):
        # codex round-4 P2:某持仓今日整日休市(market_closed_today 真,official/estimated 均 None)
        # → 贡献 0(monitor 已把 daily_est_pnl 归零),不毒化组合总额。否则跨区域组合在某市场休市
        # 日 contribs 含 None → today_daily 整组变 None,白白丢掉开市持仓的 PnL。
        fund_list, monitor_data = self._monitor_data()
        payload = {"positions": [
            {"official_daily_pnl": 3.0, "estimated_daily_pnl": 2.5},                         # A 开市
            {"official_daily_pnl": None, "estimated_daily_pnl": None, "market_closed_today": "美股"},  # B 休市
        ], "total_rate": 12.0}
        hist = self._run(tmp_path, payload, fund_list, monitor_data)
        assert hist[-1]["actual_daily_pnl"] == 3.0   # 3.0 + 0(休市)= 3.0,不是 None

    def test_market_closed_position_ignores_echo_estimate(self, tmp_path):
        # 休市是今日已知 0；历史 echo 即使存在也不能计入今日持有收益。
        fund_list, monitor_data = self._monitor_data()
        payload = {"positions": [
            {"official_daily_pnl": 3.0, "estimated_daily_pnl": 2.5},                          # A 开市
            {"official_daily_pnl": None, "estimated_daily_pnl": -2.0, "market_closed_today": "美股"},  # B 休市+echo
        ], "total_rate": 12.0}
        hist = self._run(tmp_path, payload, fund_list, monitor_data)
        assert hist[-1]["actual_daily_pnl"] == 3.0   # 3.0 + 0(休市)，不加 echo -2.0

    def test_cleared_today_virtual_row_included_as_sell_drift(self, tmp_path):
        # v1.6.57 codex round-1 P2:positions 含 cleared_today 虚拟行(后端给清仓+今日有 sell 的
        # fund 加),held 是 shares>0 真持仓集合(虚拟行 fund 已 shares=0 不在 held)。length 校验
        # 若把虚拟行算进去会 len(pos_list)=3 != len(held)=2 → 误判"不完整"→ today_daily=None。
        # v1.6.57 codex round-2 P2:**虚拟行 sell drift 是今日真实盈亏**(今天卖掉的份额今天经历
        # NAV 浮动),不该丢。修法:真持仓与虚拟行分开累加,合起来才是完整 today_daily。
        fund_list, monitor_data = self._monitor_data()  # held = 2 (A + B)
        payload = {"positions": [
            {"official_daily_pnl": 3.0, "estimated_daily_pnl": 2.5},            # A 真持仓
            {"official_daily_pnl": 4.0, "estimated_daily_pnl": 3.8},            # B 真持仓
            {"official_daily_pnl": 1.5, "estimated_daily_pnl": 1.5,             # 虚拟「今日已卖」行,sell drift
             "cleared_today": True},
        ], "total_rate": 12.0}
        hist = self._run(tmp_path, payload, fund_list, monitor_data)
        # real_total = 3.0 + 4.0 = 7.0(真持仓完整);virtual_total = 1.5(虚拟行 official 优先);
        # today_daily = real_total + virtual_total = 8.5。旧 round-1 修法只算真持仓 = 7.0,
        # 丢了 0.5;再之前会 len 不等 = None,全丢。
        assert hist[-1]["actual_daily_pnl"] == 8.5

    def test_cleared_today_virtual_waits_for_official(self, tmp_path):
        # 清仓 sell drift 只有 estimate 时仍未记账，整组实际收益保持 None。
        fund_list, monitor_data = self._monitor_data()  # held = 2
        payload = {"positions": [
            {"official_daily_pnl": 3.0, "estimated_daily_pnl": 2.5},  # A
            {"official_daily_pnl": 4.0, "estimated_daily_pnl": 3.8},  # B
            # 虚拟行只有 estimated(act 滞后没出 official drift,如 pending sell)
            {"official_daily_pnl": None, "estimated_daily_pnl": 2.0, "cleared_today": True},
        ], "total_rate": 12.0}
        hist = self._run(tmp_path, payload, fund_list, monitor_data)
        assert hist[-1]["actual_daily_pnl"] is None
