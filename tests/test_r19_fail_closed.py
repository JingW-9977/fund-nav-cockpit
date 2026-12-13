"""v1.9.23 codex R19:跨链 fail-closed 与完整性回归。

R11~R18 逐轮收口的是**恢复链**;R19 复审整分支后指出脏数据的失效面不止那里,五处
都是「测试盲区 —— 全绿但真实链上失效」:

  1. 入账收益守门被**洗数**架空:业务 loader 先把 `shares="坏值"` 变成 Decimal("0"),
     守门看到的是合法零值(P1#1-a);非法 `created="2026-99-99"` 被 `_digits8` 抽成
     "20269999" 恒大于任何净值日,把不可信伪装成「已覆盖的零收益」(P1#1-b)。
  2. 脏 DCA 配置让 cron 算出空计划却照常推进游标 → 镜像定投**永久漏补**(P1#2)。
     (v1.12.62 删除 /api/health/data 后,原「health 看得见脏 dca」一组用例随之删除。)
  3. 日期真源认两种格式,多个消费方仍直接比较原值 —— 混格式字典序与日历序相反,
     int 日期直接 TypeError 打挂四条链(P1#3)。
  4. 每日组合快照会把**不完整**结果固化并标记当天完成,当天恢复也无法纠正(P1#4)。

本文件全程隔离 DATA_DIR 到 tmp_path,不碰真实 data/。
"""
import json
from datetime import date
from decimal import Decimal

import pytest

import scripts.dca_reconcile as dca
from core import config, fund_sanitizer
from core.money import DirtyDecimal, is_dirty_zero
from core.portfolio_returns import build_share_timeline
from core.timeutil import ymd_sort_key
from core.user_store import UserStore
from web import cache_state
from web.services import daily_pnl_service as dp
from web.services import snapshot_service as snap


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "FUNDS_FILE", tmp_path / "funds.json")
    monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "quant_engine_cache.json")
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})

    def _reset():
        cache_state.READ_CACHE.clear()
        cache_state.MONITOR_RESULT_CACHE.clear()
        snap._LAST_SNAP_DATE.clear()
        fund_sanitizer.reset_warn_state()

    _reset()
    yield tmp_path
    _reset()


def _store_with(rows, name="alice"):
    s = UserStore(name)
    s.ensure_dirs()
    current_rows = []
    for raw in rows:
        if not isinstance(raw, dict):
            current_rows.append(raw)
            continue
        item = dict(raw)
        code = item.get("code")
        if isinstance(code, str) and code.strip() and "total_cost" not in item:
            try:
                item["total_cost"] = Decimal(str(item.get("shares"))) * Decimal(str(item.get("cost")))
            except (ArithmeticError, ValueError):
                item["total_cost"] = Decimal("0")
        current_rows.append(item)
    with s.lock:
        s.save_funds(current_rows)
    return s


# ════════════════════════════════════════════════════════════════════════════
# P1#1-a  洗数产出的 0 必须可辨识,守门不得被它架空
# ════════════════════════════════════════════════════════════════════════════

class TestWashedZeroIsDistinguishable:
    def test_business_loader_marks_washed_shares(self, env):
        """盘上 shares='坏值' → 业务视图里是 DirtyDecimal(0),不是普通 Decimal(0)。"""
        s = _store_with([{"code": "000001", "name": "脏份额", "shares": "坏值", "cost": "1.0"}])
        item = s.load_funds()[0]
        assert item["shares"] == Decimal("0"), "值仍是 0(算术行为不能变)"
        assert is_dirty_zero(item["shares"]), "但必须携带「原值不可解析」这个事实"

    def test_legit_zero_is_not_marked(self, env):
        """真的 0 份(watchlist 行)绝不能被误判成脏 —— 否则守门从假绿翻成假红。"""
        s = _store_with([{"code": "000002", "name": "关注", "shares": "0", "cost": "0"}])
        item = s.load_funds()[0]
        assert not is_dirty_zero(item["shares"])
        assert not is_dirty_zero(item["cost"])

    def test_arithmetic_does_not_propagate_dirty_marker(self):
        """算术结果必须是普通 Decimal —— 脏标记只描述「这个槽位的原值」,不传染金额。"""
        d = DirtyDecimal("0")
        assert not is_dirty_zero(d + Decimal("1"))
        assert not is_dirty_zero(d * Decimal("2"))
        assert not is_dirty_zero(-d)
        assert json.dumps({"v": d}, default=str)  # 序列化不炸

    def test_reverse_guard_rejects_washed_shares(self, env):
        """codex 反例:真实 loader 链上守门必须判坏(此前 False → 错误入账)。"""
        s = _store_with([{
            "code": "000001", "name": "脏份额", "shares": "坏值", "cost": "1.0",
            "created": "2026-01-01",
            "pending_sells": [{"sell_date": "2026-07-01", "sell_shares": "1.0", "nav": "1.0"}],
        }])
        item = s.load_funds()[0]
        assert dp._reverse_inputs_broken(item) is True
        assert dp._shares_asof_nav_date(item, "2026-07-02") is None, \
            "逆推基数不可信时必须返回不可计算,不能拿洗出来的 0 加回 pending 份额"

    def test_booked_pnl_skips_dirty_row_entirely(self, env):
        """端到端:该基金不得进 per_code(不入账),而是计进「待披露」。"""
        s = _store_with([{
            "code": "000001", "name": "脏份额", "shares": "坏值", "cost": "1.0",
            "created": "2026-01-01",
            "pending_sells": [{"sell_date": "2026-07-01", "sell_shares": "1.0", "nav": "1.0"}],
        }])
        log = {"funds": {"000001": {"events": [{
            "booked_date": "2026-07-02", "nav_date": "2026-07-02",
            "nav": "1.1", "base_nav": "1.0",
        }]}}}
        out = dp.compute_booked_daily_pnl(s.load_funds(), log, "2026-07-02")
        assert "000001" not in out["per_code"], \
            f"脏行被入账了: {out['per_code']}"


# ════════════════════════════════════════════════════════════════════════════
# P1#1-b  非法 created 不得伪装成「已覆盖的零收益」
# ════════════════════════════════════════════════════════════════════════════

class TestIllegalCreatedIsNotZeroCoverage:
    _ROW = {
        "code": "000003", "name": "非法建仓日", "shares": "100", "cost": "1.0",
        "created": "2026-99-99",          # 真日历不存在;_digits8 会抽成 "20269999"
    }

    def test_guard_rejects_illegal_created_without_buy_flow(self, env):
        s = _store_with([dict(self._ROW)])
        item = s.load_funds()[0]
        assert dp._reverse_inputs_broken(item) is True
        assert dp._shares_asof_nav_date(item, "2026-07-02") is None

    def test_invalid_created_still_blocks_after_top_up(self, env):
        row = dict(self._ROW, shares="150", history=[{"type": "buy", "date": "2026-07-03", "shares": "50"}])
        item = _store_with([row]).load_funds()[0]
        assert dp._reverse_inputs_broken(item)
        assert dp._shares_asof_nav_date(item, "2026-07-02") is None
        log = {"funds": {item["code"]: {"events": [{
            "booked_date": "2026-07-02", "nav_date": "2026-07-02", "nav": "1.1", "base_nav": "1",
        }]}}}
        result = dp.compute_booked_daily_pnl([item], log, "2026-07-02")
        assert item["code"] not in result["per_code"] and result["booked_missing_count"] == 1

    def test_booked_does_not_report_it_as_covered_zero(self, env):
        """此前:booked_count=1 / amount=0 / missing=0 —— 不可信被记成「今天零收益」。"""
        s = _store_with([dict(self._ROW)])
        log = {"funds": {"000003": {"events": [{
            "booked_date": "2026-07-02", "nav_date": "2026-07-02",
            "nav": "1.1", "base_nav": "1.0",
        }]}}}
        out = dp.compute_booked_daily_pnl(s.load_funds(), log, "2026-07-02")
        assert "000003" not in out["per_code"], "非法建仓日的行不得入账"
        assert out["booked_missing_count"] >= 1, "持仓未入账应计进「待披露」而不是消失"

    def test_legal_created_still_gates_pre_position_days(self, env):
        """反向保护:合法 created 的建仓前净值日仍应记 0 份(闸本身不能被改坏)。"""
        s = _store_with([dict(self._ROW, created="2026-07-10")])
        item = s.load_funds()[0]
        assert dp._shares_asof_nav_date(item, "2026-07-02") == Decimal("0")


# ════════════════════════════════════════════════════════════════════════════
# P1#2  脏 DCA:不得静默推进游标
# ════════════════════════════════════════════════════════════════════════════

class TestDirtyDcaNeverAdvancesCursor:
    _NAVS = [{"date": "2026-07-01", "dwjz": Decimal("1.0")},
             {"date": "2026-07-02", "dwjz": Decimal("1.0")}]

    @pytest.mark.parametrize("amount", ["坏值", None, "0", "-100", ""])
    def test_illegal_amount_marks_invalid_and_keeps_cursor(self, amount):
        item = {"code": "000004", "name": "脏定投", "shares": "0", "cost": "0",
                "dca": {"amount": amount, "freq": "daily"}, "dca_last": "2026-07-01"}
        out = dca.compute_planned(item, self._NAVS)
        assert out.get("invalid"), f"amount={amount!r} 应判 invalid,实际 {out}"
        assert out["planned"] == []
        assert out["new_last"] == "2026-07-01", \
            f"游标被推进了({out['new_last']}),这段窗口的定投将永久漏补"

    def test_washed_dirty_amount_from_real_loader(self, env):
        """真实链:业务 loader 洗过之后仍要判 invalid(洗出来的 0 不是合法金额)。"""
        s = _store_with([{
            "code": "000004", "name": "脏定投", "shares": "0", "cost": "0",
            "dca": {"amount": "坏值", "freq": "daily"}, "dca_last": "2026-07-01",
        }])
        item = s.load_funds()[0]
        assert is_dirty_zero(item["dca"]["amount"])
        out = dca.compute_planned(item, self._NAVS)
        assert out.get("invalid")
        assert out["new_last"] == "2026-07-01"

    def test_legit_plan_still_advances(self):
        """反向保护:合法计划照常生成并推进游标。"""
        item = {"code": "000005", "name": "正常定投", "shares": "0", "cost": "0",
                "dca": {"amount": "100", "freq": "daily"}, "dca_last": "2026-07-01"}
        out = dca.compute_planned(item, self._NAVS)
        assert not out.get("invalid")
        assert [p["date"] for p in out["planned"]] == ["2026-07-02"]
        assert out["new_last"] == "2026-07-02"


# ════════════════════════════════════════════════════════════════════════════
# P1#3  混格式 / 非法日期:排序按日历,且永不 TypeError
# ════════════════════════════════════════════════════════════════════════════

class TestDateOrderingIsCalendarBased:
    def test_sort_key_orders_mixed_formats(self):
        raw = ["2026-12-31", "20260102", "2026-06-15"]
        assert sorted(raw, key=ymd_sort_key) == ["20260102", "2026-06-15", "2026-12-31"]
        assert sorted(raw) != sorted(raw, key=ymd_sort_key), "字典序本来就是错的,别测了个寂寞"

    def test_sort_key_tolerates_non_str_and_illegal(self):
        for bad in (None, 20260102, ["x"], {"a": 1}, "", "2026-99-99", True):
            assert ymd_sort_key(bad) == ymd_sort_key(None), "不可解析的一律同键"
        mixed = ["2026-01-02", 20260101, None, "20251231"]
        assert sorted(mixed, key=ymd_sort_key)[:2] == ["20251231", "2026-01-02"], \
            "合法日期按日历排前面,不可解析的沉底且不参与比较"

    def test_history_drawer_orders_by_calendar(self, env):
        """基金详情历史抽屉(fund_service):混格式必须按日历倒序。"""
        from web.services import fund_service
        s = _store_with([{
            "code": "000007", "name": "混格式", "shares": "3", "cost": "1",
            "created": "2026-01-01",
            "history": [
                {"type": "buy", "date": "2026-12-31", "shares": "1", "nav": "1"},
                {"type": "buy", "date": "20260102", "shares": "1", "nav": "1"},
                {"type": "buy", "date": "2026-06-15", "shares": "1", "nav": "1"},
            ],
        }])
        payload = fund_service.get_fund_history_payload("000007", store=s)
        dates = [h["date"] for h in payload["history"]]
        assert dates == ["2026-12-31", "2026-06-15", "20260102"], f"实际 {dates}"

    def test_share_timeline_orders_by_calendar(self, env):
        """组合历史的份额台阶(snapshot):顺序错了整条曲线的份额归属都错。"""
        f = {
            "code": "000008", "name": "混格式", "shares": "2", "cost": "1",
            "created": "20260101",
            "history": [
                {"type": "buy", "date": "2026-12-31", "shares": "1", "nav": "1"},
                {"type": "buy", "date": "20260102", "shares": "1", "nav": "1"},
            ],
        }
        # v1.12.12:收益日历改用 core.portfolio_returns.build_share_timeline(与收益走势同源)。
        timeline = build_share_timeline(f)
        assert timeline.precision == "exact"
        step_dates = [d for (d, _sh) in timeline.steps]
        assert step_dates == sorted(step_dates)
        # legacy "20260101" 锚点与混格式流水都解析成 date 再排序,不靠字符串比较。
        assert step_dates[0] == date(2026, 1, 1), "锚点应是更早的建仓日"

    def test_int_date_does_not_crash_consumers(self, env):
        """日期是 int(手改 funds.json 常见)时四条链都只是排序退化,不得 500。"""
        from web.services import export_service, fund_service
        rows = [{
            "code": "000009", "name": "int 日期", "shares": "2", "cost": "1",
            "created": "2026-01-01",
            "history": [
                {"type": "buy", "date": 20260102, "shares": "1", "nav": "1"},
                {"type": "buy", "date": "2026-06-15", "shares": "1", "nav": "1"},
            ],
        }]
        s = _store_with(rows)
        assert fund_service.get_fund_history_payload("000009", store=s)["history"]
        _name, blob = export_service.export_transactions_csv(store=s)
        assert blob
        # int 流水日期定位不了 → 份额时间线 fail-closed 为不可用(收益日历按缺失处理),不抛。
        assert build_share_timeline(s.load_funds()[0]).precision == "unavailable"
        from web.fund_ops import _collect_buy_dates
        assert _collect_buy_dates(s.load_funds()[0]) is not None


# ════════════════════════════════════════════════════════════════════════════
# P1#4  今日快照:不完整不得固化
# ════════════════════════════════════════════════════════════════════════════

class TestSnapshotCompleteness:
    @staticmethod
    def _rows():
        return [
            {"code": "000001", "name": "甲", "shares": "100", "cost": "1.0", "created": "2026-01-01"},
            {"code": "000002", "name": "乙", "shares": "100", "cost": "1.0", "created": "2026-01-01"},
        ]

    @staticmethod
    def _monitor_data(fund_list, results):
        return {"fund_list": fund_list, "results": results, "market_times": {}, "cached": False}

    @staticmethod
    def _result(code, name, mv):
        return {"code": code, "name": name, "shares": 100, "cost": 100.0, "market_val": mv}

    def test_partial_result_is_not_marked_complete(self, env, monkeypatch):
        """只回来一只 → 仍写(曲线不断),但不标记完成、并挂 partial。"""
        s = _store_with(self._rows())
        monkeypatch.setattr(snap, "_load_funds_for", lambda store=None: s.load_funds())
        fund_list = s.load_funds()
        snap.record_daily_snapshot(
            self._monitor_data(fund_list, [self._result("000001", "甲", 150.0)]), store=s)
        history = snap.get_portfolio_history(store=s)
        assert len(history) == 1
        assert history[0]["fund_count"] == 1
        assert history[0].get("partial") is True
        assert history[0].get("expected_fund_count") == 2
        assert snap._LAST_SNAP_DATE.get(snap._scope_of(s)) is None, \
            "不完整的当天绝不能标记完成 —— 否则数据恢复后也会早退,永久少算"

    def test_same_day_recovery_overwrites_partial_point(self, env, monkeypatch):
        """当天数据恢复 → 同日点被完整结果覆盖,并从此标记完成。"""
        s = _store_with(self._rows())
        monkeypatch.setattr(snap, "_load_funds_for", lambda store=None: s.load_funds())
        fund_list = s.load_funds()
        snap.record_daily_snapshot(
            self._monitor_data(fund_list, [self._result("000001", "甲", 150.0)]), store=s)
        snap.record_daily_snapshot(
            self._monitor_data(fund_list, [self._result("000001", "甲", 150.0),
                                           self._result("000002", "乙", 250.0)]), store=s)
        history = snap.get_portfolio_history(store=s)
        assert len(history) == 1, "同日应覆盖而不是追加"
        assert history[0]["fund_count"] == 2
        assert history[0]["market_val"] == 400.0
        assert "partial" not in history[0]
        assert snap._LAST_SNAP_DATE.get(snap._scope_of(s)) is not None

    def test_complete_result_marks_done(self, env, monkeypatch):
        s = _store_with(self._rows())
        monkeypatch.setattr(snap, "_load_funds_for", lambda store=None: s.load_funds())
        fund_list = s.load_funds()
        snap.record_daily_snapshot(
            self._monitor_data(fund_list, [self._result("000001", "甲", 150.0),
                                           self._result("000002", "乙", 250.0)]), store=s)
        history = snap.get_portfolio_history(store=s)
        assert history[0]["fund_count"] == 2 and "partial" not in history[0]
        assert snap._LAST_SNAP_DATE.get(snap._scope_of(s)) is not None

    def test_broken_history_file_is_never_replaced_by_fresh_snapshot(self, env, monkeypatch):
        """组合历史解码失败时拒写，不能把整条历史曲线当空表重建。"""
        s = _store_with(self._rows())
        raw = b'{"date": "truncated"'
        s.history_file.write_bytes(raw)
        monkeypatch.setattr(snap, "_load_funds_for", lambda store=None: s.load_funds())
        fund_list = s.load_funds()

        snap.record_daily_snapshot(
            self._monitor_data(fund_list, [self._result("000001", "甲", 150.0)]),
            store=s,
        )

        assert s.history_file.read_bytes() == raw
        assert snap._LAST_SNAP_DATE.get(snap._scope_of(s)) is None

    def test_broken_history_read_degrades_without_breaking_dashboard_consumers(self, env):
        """只读历史接口可降级为空；严格拒写只约束会覆盖整文件的路径。"""
        s = _store_with(self._rows())
        raw = b'{"date": "truncated"'
        s.history_file.write_bytes(raw)

        assert snap.get_portfolio_history(store=s) == []
        assert s.history_file.read_bytes() == raw

    def test_sanitizer_dropped_row_counts_as_incomplete(self, env):
        """被 sanitizer 丢弃的持仓行(缺 code)不在净化视图里 —— 只比视图看不出缺口,
        必须拿磁盘原始行兜住,否则这只的市值永久从当天曲线里蒸发。"""
        s = _store_with([
            {"code": "000001", "name": "甲", "shares": "100", "cost": "1.0", "created": "2026-01-01"},
            {"name": "没有代码", "shares": "100", "cost": "1.0"},
        ])
        fund_list = snap._load_funds_for(s)   # 真实净化视图:缺 code 那行已被丢弃
        snap.record_daily_snapshot(
            self._monitor_data(fund_list, [self._result("000001", "甲", 150.0)]), store=s)
        history = snap.get_portfolio_history(store=s)
        assert history[0].get("partial") is True
        assert snap._LAST_SNAP_DATE.get(snap._scope_of(s)) is None
