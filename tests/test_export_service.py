"""CSV 导出服务测试。

验证 4 类导出的结构 / BOM / 字段行 / 中文不乱码 / 字段对齐。
不依赖外网,通过 monkeypatch 替换 load_funds / monitor / history。
"""
import csv
import io

from web.services import export_service
import pytest
from tests.store_helpers import FakeStore

# ── v1.10.18 T57:业务链 store 必传。本模块用内存 FakeStore,每个测试刷新一份;
#    原先 monkeypatch / patch 模块级 `load_funds` 的写法改成打在 STORE 上。
STORE = FakeStore()


@pytest.fixture(autouse=True)
def _fresh_store():
    global STORE
    STORE = FakeStore()


def _decode(data: bytes) -> list[list[str]]:
    """CSV bytes → 行列表(去掉 BOM)。"""
    text = data.decode("utf-8")
    if text.startswith("﻿"):
        text = text[1:]
    return list(csv.reader(io.StringIO(text)))


class TestExportFunds:
    def test_basic(self, monkeypatch):
        monkeypatch.setattr(STORE, "load_funds", lambda: [
            {
                "code": "100001", "name": "基金A", "shares": "100.5", "cost": "1.234",
                "created": "2024-01-15",
                "history": [
                    {"type": "buy", "date": "2024-01-15"},
                    {"type": "buy", "date": "2024-02-01"},
                    {"type": "sell", "date": "2024-03-01"},
                ],
                "pending_sells": [{"sell_shares": "10", "sell_date": "2026-05-09"}],
                # v1.10.17(T53):申购在途一笔(扣款 500.5)→ 待结算笔数 = 赎回 1 + 申购 1
                "pending_buys": [{"buy_amount": "500.5", "fee_rate": "0.0", "buy_date": "2026-05-09"}],
            },
            # 零份额但申购在途的基金:positions 不会有它,但 funds.csv 必须能看到在途笔数 / 金额
            {"code": "100002", "name": "基金B 含中文", "shares": "0", "cost": "0", "created": "2023-06-01",
             "pending_buys": [{"buy_amount": "1000", "fee_rate": "0.0", "buy_date": "2026-05-09"}]},
        ])
        fname, data = export_service.export_funds_csv(store=STORE)
        assert fname.startswith("funds-") and fname.endswith(".csv")
        rows = _decode(data)
        assert rows[0] == ["代码", "名称", "份额", "成本价", "建仓日期", "买入次数", "卖出次数", "待结算笔数",
                           "申购在途笔数", "申购在途金额", "互认定投待核扣款笔数"]
        assert rows[1][0] == "100001"
        assert rows[1][1] == "基金A"
        assert rows[1][5] == "2"  # 2 笔买入
        assert rows[1][6] == "1"  # 1 笔卖出
        assert rows[1][7] == "2"  # 待结算 = 赎回 1 + 申购 1(T53)
        assert rows[1][8] == "1" and rows[1][9] == "500.50"
        assert rows[2][0] == "100002" and rows[2][7] == "1" and rows[2][8] == "1" and rows[2][9] == "1000.00"
        # 中文不乱码
        assert "基金B 含中文" in rows[2][1]

    def test_empty(self, monkeypatch):
        monkeypatch.setattr(STORE, "load_funds", lambda: [])
        fname, data = export_service.export_funds_csv(store=STORE)
        rows = _decode(data)
        # 仅表头
        assert len(rows) == 1


def test_mutual_export_separates_pending_debit_and_preserves_trade_precision(monkeypatch):
    item = {"code": "968997", "name": "示例", "shares": "10", "cost": "1",
            "history": [{"date": "2026-01-06", "type": "buy", "nav": "1.1234567891", "amount": "101.10",
                         "mutual_original_date": "2026-01-05"},
                        {"date": "2026-01-07", "type": "sell", "nav": "1.123456",
                         "mutual_original_date": "20260106"}],
            "pending_buys": [{"src": "dca_prediction", "buy_date": "2026-01-08", "buy_amount": "500"}]}
    monkeypatch.setattr(STORE, "load_funds", lambda: [item])
    funds = _decode(export_service.export_funds_csv(store=STORE)[1])
    assert funds[1][-4:] == ["0", "0", "0.00", "1"]
    history = _decode(export_service.export_transactions_csv(store=STORE)[1])
    assert len(history) == 3
    assert history[1][5] == "1.1234567891" and history[1][-2:] == ["101.10", "2026-01-05"]
    assert history[2][5] == "1.123456" and history[2][-2:] == ["", "2026-01-06"]
    assert export_service._nav_cell("968997", "1e-999999999") == ""


class TestExportTransactions:
    def test_buy_and_sell_sorted(self, monkeypatch):
        monkeypatch.setattr(STORE, "load_funds", lambda: [
            {
                "code": "100001", "name": "A",
                "history": [
                    {"type": "sell", "date": "2024-03-01", "shares": "10", "nav": "1.5", "fee_rate": "0.005",
                     "pnl": "5.50", "applied_date": "2024-02-29"},
                    {"type": "buy", "date": "2024-01-15", "shares": "100", "nav": "1.0", "fee_rate": "0.0008"},
                ],
            },
            {
                "code": "100002", "name": "B",
                "history": [
                    {"type": "buy", "date": "2024-02-01", "shares": "50", "nav": "2.0", "fee_rate": "0.0008"},
                ],
            },
        ])
        _, data = export_service.export_transactions_csv(store=STORE)
        rows = _decode(data)
        assert rows[0] == ["日期", "代码", "名称", "类型", "份额", "净值", "费率", "盈亏", "申购金额", "原定日期"]
        # 排序应该是日期升序: 2024-01-15(A buy), 2024-02-01(B buy), 2024-03-01(A sell)
        assert rows[1][0] == "2024-01-15"
        assert rows[1][3] == "买入"
        assert rows[2][0] == "2024-02-01"
        assert rows[3][0] == "2024-03-01"
        assert rows[3][3] == "卖出"
        assert rows[3][7] == "5.50"
        assert rows[1][-1] == "" and rows[3][-1] == "2024-02-29"

    def test_fee_rate_column_keeps_eight_places(self, monkeypatch):
        # 先进先出锁定的加权赎回费率量化到 1e-8(core.redeem_fee.FEE_RATE_PLACES):导出 8 位,
        # 凭导出可逐分复算 份额 × 净值 ×(1 − 费率)
        from decimal import Decimal

        from core.redeem_fee import FEE_RATE_PLACES

        assert FEE_RATE_PLACES == Decimal("0.00000001")
        monkeypatch.setattr(STORE, "load_funds", lambda: [{
            "code": "990101", "name": "A",
            "history": [
                {"type": "buy", "date": "2026-08-24", "shares": "17.25", "nav": "1.45", "fee_rate": "0.0012"},
                {"type": "sell", "date": "2026-09-21", "shares": "12.25", "nav": "1.45",
                 "fee_rate": "0.0123456", "pnl": "0.28"},
                {"type": "sell", "date": "2026-09-22", "shares": "1", "nav": "1.45",
                 "fee_rate": "0.00833333", "pnl": "0.28"},
            ],
        }])
        _, data = export_service.export_transactions_csv(store=STORE)
        rows = _decode(data)
        assert [r[6] for r in rows[1:]] == ["0.00120000", "0.01234560", "0.00833333"]
        assert Decimal(rows[3][6]) == Decimal("0.00833333")          # 1e-8 末位不丢

    def test_no_history(self, monkeypatch):
        monkeypatch.setattr(STORE, "load_funds", lambda: [{"code": "X", "name": "X"}])
        _, data = export_service.export_transactions_csv(store=STORE)
        rows = _decode(data)
        assert len(rows) == 1  # 仅表头


class TestExportPortfolioHistory:
    def test_full_history(self, monkeypatch):
        monkeypatch.setattr(export_service, "get_portfolio_history", lambda days, store=None: [
            {"date": "2024-01-01", "market_val": 10000.0, "total_cost": 9000.0, "pnl_rate": 11.1111, "fund_count": 3},
            {"date": "2024-01-02", "market_val": 10200.0, "total_cost": 9000.0, "pnl_rate": 13.3333, "fund_count": 3},
        ])
        fname, data = export_service.export_portfolio_history_csv(store=STORE)
        assert fname.startswith("portfolio-history-")
        rows = _decode(data)
        assert rows[0] == ["日期", "市值", "持仓成本", "收益率(%)", "持仓基金数", "标记不完整", "应有持仓数", "收益率对应成本"]
        assert rows[1][-3:] == ["否", "", ""]
        assert rows[1][0] == "2024-01-01"
        assert rows[1][1] == "10000.00"
        assert rows[1][3] == "11.1111"

    def test_partial_includes_expected_coverage(self, monkeypatch):
        monkeypatch.setattr(export_service, "get_portfolio_history", lambda **_: [
            {"date": "2026-03-10", "partial": True, "fund_count": 2, "expected_fund_count": 3,
             "total_cost": 2000, "holding_pnl_cost": 1000, "pnl_rate": 10},
        ])
        _, data = export_service.export_portfolio_history_csv(store=STORE)
        assert _decode(data)[1][2:] == ["2000.00", "10.0000", "2", "是", "3", "1000.00"]

    def test_passes_days_zero_for_full(self, monkeypatch):
        captured = {}
        def _stub(days, store=None):
            captured["days"] = days
            return []
        monkeypatch.setattr(export_service, "get_portfolio_history", _stub)
        export_service.export_portfolio_history_csv(store=STORE)
        assert captured["days"] == 0


class TestCsvInjectionGuard:
    """OWASP CSV 公式注入:首字 = + - @ \\t \\r 的字段会被 Excel 当公式执行。"""

    def test_equals_prefix_escaped(self, monkeypatch):
        monkeypatch.setattr(STORE, "load_funds", lambda: [
            {"code": "100001", "name": "=cmd|'/c calc'!A1", "shares": "10", "cost": "1.0", "created": "2024-01-01"},
        ])
        _, data = export_service.export_funds_csv(store=STORE)
        rows = _decode(data)
        # 名字字段应该被加 ' 前缀
        assert rows[1][1] == "'=cmd|'/c calc'!A1"

    def test_dangerous_formula_prefixes_escaped(self, monkeypatch):
        # 真正的公式注入(非纯数值)仍须转义:@cmd、前导负号的表达式、前导加号的表达式
        monkeypatch.setattr(STORE, "load_funds", lambda: [
            {"code": "001", "name": "@evil", "shares": "1", "cost": "1", "created": ""},
            {"code": "002", "name": "-1+2", "shares": "1", "cost": "1", "created": ""},
            {"code": "003", "name": "+cmd|'/c calc'!A1", "shares": "1", "cost": "1", "created": ""},
        ])
        _, data = export_service.export_funds_csv(store=STORE)
        rows = _decode(data)
        assert rows[1][1] == "'@evil"
        assert rows[2][1] == "'-1+2"
        assert rows[3][1] == "'+cmd|'/c calc'!A1"

    def test_plain_numbers_not_escaped(self, monkeypatch):
        # v1.6.16(deep-audit):纯数值(含前导负号/正号)是 Excel 可计算的数,不再被误转义成文本
        monkeypatch.setattr(STORE, "load_funds", lambda: [
            {"code": "001", "name": "+1", "shares": "1", "cost": "1", "created": ""},
            {"code": "002", "name": "-1", "shares": "1", "cost": "1", "created": ""},
        ])
        _, data = export_service.export_funds_csv(store=STORE)
        rows = _decode(data)
        assert rows[1][1] == "+1"   # 未加 ' 前缀
        assert rows[2][1] == "-1"

    def test_negative_amount_cells_stay_numeric(self):
        # 核心修复:负数金额经 _sanitize_cell 不被转义,Excel 仍按数字处理(可 SUM/筛选)
        assert export_service._sanitize_cell("-3.2000") == "-3.2000"
        assert export_service._sanitize_cell("-100.5000") == "-100.5000"
        assert export_service._sanitize_cell("+0.0500") == "+0.0500"
        # 危险文本仍转义
        assert export_service._sanitize_cell("=1+1") == "'=1+1"
        assert export_service._sanitize_cell("-1-2") == "'-1-2"

    def test_normal_name_unchanged(self, monkeypatch):
        monkeypatch.setattr(STORE, "load_funds", lambda: [
            {"code": "100001", "name": "正常名字 A股 ETF", "shares": "10", "cost": "1.0", "created": "2024-01-01"},
        ])
        _, data = export_service.export_funds_csv(store=STORE)
        rows = _decode(data)
        assert rows[1][1] == "正常名字 A股 ETF"


class TestExportPositions:
    def test_unknown_return_is_not_a_zero(self, monkeypatch):
        import web.fund_ops as ops
        monkeypatch.setattr(export_service, "get_monitor_result", lambda **_: {})
        monkeypatch.setattr(ops, "build_positions_payload", lambda *a, **kw: {"positions": [
            {"code": "990001", "pnl_method": "unavailable", "pnl_rate": 0},
            {"code": "990002", "pnl_rate": 0},
        ]})
        _, data = export_service.export_positions_csv(store=STORE)
        assert [r[7] for r in _decode(data)[1:]] == ["", "0.0000"]

    def test_basic(self, monkeypatch):
        # 用最小 stub 替换 build_positions_payload(因为它需要 cache + monitor 复杂依赖)
        from web.services import export_service as exp
        monkeypatch.setattr(exp, "get_monitor_result", lambda store=None: {"results": [], "fund_list": []})
        # 替换 build_positions_payload — 它在函数内 import,需 patch 模块 web.fund_ops
        import web.fund_ops as ops_mod
        monkeypatch.setattr(ops_mod, "build_positions_payload", lambda monitor, store=None: {
            "positions": [
                {
                    "code": "100001", "name": "测试", "shares": 100.5, "cost": 1.234,
                    "nav": 1.456, "market_val": 146.328, "total_cost": 124.017,
                    "pnl_rate": 17.99, "est_rate": 1.5, "weight_pct": 100.0,
                    "is_today_real": True, "pending": False,
                },
                # v1.10.17(T38):今日已清仓虚拟行不进持仓 CSV
                {
                    "code": "100009", "name": "已清仓", "shares": 0, "cost": 0, "nav": 1.0,
                    "market_val": 0, "total_cost": 0, "pnl_rate": 0.0, "est_rate": 0.0, "weight_pct": 0.0,
                    "is_today_real": True, "pending": False, "cleared_today": True,
                },
                # T52:行级 pending 含申购在途
                {
                    "code": "100003", "name": "在途", "shares": 10, "cost": 1.0, "nav": 1.1,
                    "market_val": 11, "total_cost": 10, "pnl_rate": 10.0, "est_rate": 0.5, "weight_pct": 7.0,
                    "is_today_real": True, "pending": True, "pending_buy_count": 1,
                },
            ],
        })
        fname, data = export_service.export_positions_csv(store=STORE)
        assert fname.startswith("positions-")
        rows = _decode(data)
        assert rows[0] == [
            "代码", "名称", "份额", "成本价", "净值", "市值", "持仓成本",
            "收益率(%)", "实时涨幅(%)", "占比(%)", "今日真实", "待结算", "互认定投待核扣款笔数",
        ]
        assert rows[1][0] == "100001"
        assert rows[1][10] == "是"  # is_today_real
        assert rows[1][11] == "否"  # pending
        assert [r[0] for r in rows[1:]] == ["100001", "100003"]   # cleared_today 虚拟行已过滤(T38)
        assert rows[2][11] == "是"                                  # 申购在途也算待结算(T52)


class TestDirtyFundRowsDoNotCrash:
    """v1.9.23 R5 P2#3(codex 第一轮):funds.json 脏行不得把 CSV 导出打成 500。

    「把数据导出来看看」恰恰是磁盘数据变脏时最该能用的自救手段,而旧实现在
    `item.get("history")` / `item.get("code")` 上对非 dict 行直接 AttributeError。

    ★ 只读净化:导出全程不写 funds.json,磁盘坏行原样保留(条数与原始下标由
      /api/health/data 的 funds_invalid 读**原始**行如实上报);缺 name 的行只把
      展示名兜底成 code、**绝不跳过**,否则它的份额与交易记录会从导出里凭空消失。
    """

    def _dirty(self):
        return [
            "我是脏数据",                                    # 非 dict → 跳过
            None,                                            # 非 dict → 跳过
            {"name": "无 code 的行", "shares": "10"},         # 缺 code → 跳过
            {                                                # 缺 name → 兜底成 code,保留
                "code": "100002", "shares": "5", "cost": "2.0", "created": "2024-02-01",
                "history": [{"type": "buy", "date": "2024-02-01", "shares": "5", "nav": "2.0"}],
            },
            {
                "code": "100001", "name": "正常", "shares": "10", "cost": "1.0",
                "created": "2024-01-15",
                "history": [
                    {"type": "buy", "date": "2024-01-15", "shares": "10", "nav": "1.0"},
                    {"type": "sell", "date": "2024-03-01", "shares": "3", "nav": "1.2", "pnl": "0.60"},
                ],
            },
        ]

    def _patch(self, monkeypatch):
        from core import fund_sanitizer
        fund_sanitizer.reset_warn_state()          # 限频状态是模块级,用例间清场
        monkeypatch.setattr(STORE, "load_funds", self._dirty)

    def test_export_funds_survives_dirty_rows(self, monkeypatch):
        self._patch(monkeypatch)
        rows = _decode(export_service.export_funds_csv(store=STORE)[1])
        assert [r[0] for r in rows[1:]] == ["100002", "100001"]
        # 缺 name 只兜底成 code:份额照常出现在导出里,没被整行丢掉
        assert rows[1][1] == "100002"
        assert rows[1][2] == "5.0000"
        assert rows[2][1] == "正常"

    def test_export_transactions_survives_dirty_rows(self, monkeypatch):
        self._patch(monkeypatch)
        rows = _decode(export_service.export_transactions_csv(store=STORE)[1])
        assert rows[0][0] == "日期"
        # 3 笔交易(缺 name 那只的买入也在),按日期升序
        assert [r[0] for r in rows[1:]] == ["2024-01-15", "2024-02-01", "2024-03-01"]
        assert rows[2][1] == "100002" and rows[2][2] == "100002"   # 名称兜底成 code

    def test_dirty_rows_are_not_written_back(self, monkeypatch):
        """★ 红线:导出是只读投影,磁盘原始列表不得被净化视图改写。"""
        raw = self._dirty()
        from core import fund_sanitizer
        fund_sanitizer.reset_warn_state()
        monkeypatch.setattr(STORE, "load_funds", lambda: raw)
        export_service.export_funds_csv(store=STORE)
        export_service.export_transactions_csv(store=STORE)
        assert raw[0] == "我是脏数据" and raw[1] is None
        assert "name" not in raw[3], "缺 name 的原始行不得被就地补上"
