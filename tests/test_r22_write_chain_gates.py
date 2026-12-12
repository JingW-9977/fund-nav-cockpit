"""v1.9.23 codex R22:**交易写链**金额守门 + 快照 CAS + 后置条件闭合。

R19~R21 修的是读链/诊断链的 fail-closed;R22 指出写链更要命 —— 结算/CRUD/DCA 在
脏基数上算出的新值会**不可逆落账**(0 份 0 盈亏的假流水、把"坏值"覆写成看似合法
的持仓)。本文件全部走真实 loader(业务视图,洗数产 DirtyDecimal)→ 真实写链。

全程隔离 DATA_DIR 到 tmp_path,不碰真实 data/。
"""
import json
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import scripts.dca_reconcile as dca
from core import config, fund_sanitizer
from core.money import parse_dca_amount
from core.user_store import UserStore
from web import cache_state
from web.decimal_utils import D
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
        snap._PARTIAL_REPAIR_ATTEMPT.clear()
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


def _raw_rows(s):
    return json.loads(s.funds_file.read_text("utf-8"))["funds"]


def _act_cache(code):
    return {code: {"actual": {"date": "2026-07-20", "base_nav": D("2.0000"),
                              "nav": D("2.1000"), "rate": 5.0}}}


# ════════════════════════════════════════════════════════════════════════════
# P1#1  结算链金额守门(真实 loader → engine)
# ════════════════════════════════════════════════════════════════════════════

class TestSettlementMoneyGate:
    def _settle(self, s, code):
        from core.engine.monitor import LiveMonitorEngine
        engine = LiveMonitorEngine()
        return engine._try_settle_pending(s.load_funds(), _act_cache(code), store=s)

    def test_dirty_sell_shares_never_settles_zero_share_row(self, env):
        """codex 反例:sell_shares="坏值" 经业务 loader 是 DirtyDecimal(0),旧
        `_strict_decimal` 对任何 Decimal 放行 → 结算出 0 份 0 盈亏流水并删 pending。
        必须走 retry/归档路径,磁盘原值保真。"""
        s = _store_with([{
            "code": "000001", "name": "脏卖出", "shares": "0", "cost": "1.5000",
            "pending_sells": [{"sell_date": "2026-07-20", "sell_shares": "坏值",
                               "old_cost": "1.4000", "fee_rate": "0.005",
                               "is_clear": False}]}])
        msgs = self._settle(s, "000001")
        assert not msgs, f"脏 sell_shares 不得结算成功: {msgs}"
        row = _raw_rows(s)[0]
        assert not row.get("history"), "不得写出 0 份假流水"
        entry = (row.get("pending_sells") or row.get("failed_pending"))[0]
        assert entry["sell_shares"] == "坏值", "磁盘原值必须保真"
        assert entry.get("retry_count", 0) >= 1, "应走 retry/归档路径"

    @pytest.mark.parametrize("fee", ["2", "-0.5"])
    def test_out_of_domain_fee_rate_sell_not_settled(self, env, fee):
        """fee_rate=2 的卖出此前"成功"结算出负额假账 —— [0,1] 域外一律 retry/归档。"""
        s = _store_with([{
            "code": "000001", "name": "费率越界", "shares": "0", "cost": "1.5000",
            "pending_sells": [{"sell_date": "2026-07-20", "sell_shares": "30",
                               "old_cost": "1.4000", "fee_rate": fee,
                               "is_clear": False}]}])
        msgs = self._settle(s, "000001")
        assert not msgs
        row = _raw_rows(s)[0]
        assert not row.get("history")
        entry = (row.get("pending_sells") or row.get("failed_pending"))[0]
        assert entry.get("retry_count", 0) >= 1

    def test_negative_fee_rate_buy_not_settled(self, env):
        s = _store_with([{
            "code": "000001", "name": "负费率买入", "shares": "10", "cost": "1.5000",
            "pending_buys": [{"buy_amount": "100.00", "fee_rate": "-0.5",
                              "buy_date": "2026-07-20"}]}])
        msgs = self._settle(s, "000001")
        assert not msgs
        row = _raw_rows(s)[0]
        assert not row.get("history")
        assert row["shares"] == "10", "持仓不得被虚增份额覆写"
        entry = (row.get("pending_buys") or row.get("failed_pending_buys"))[0]
        assert entry.get("retry_count", 0) >= 1

    def test_dirty_base_shares_blocks_buy_settlement(self, env):
        """codex 反例:现有 shares="坏值" + 合法 pending buy → 旧版把 shares/cost
        覆写成 50.00/2.0000,磁盘原始证据消失。脏基数必须拒绝结算、原值保真。"""
        s = _store_with([{
            "code": "000001", "name": "脏基数", "shares": "坏值", "cost": "1.5000",
            "pending_buys": [{"buy_amount": "100.00", "fee_rate": "0",
                              "buy_date": "2026-07-20"}]}])
        msgs = self._settle(s, "000001")
        assert not msgs, "脏基数上的买入不得结算"
        row = _raw_rows(s)[0]
        assert row["shares"] == "坏值", f"磁盘原值被覆写: {row['shares']!r}"
        assert not row.get("history")
        entry = (row.get("pending_buys") or row.get("failed_pending_buys"))[0]
        assert entry.get("retry_count", 0) >= 1

    def test_clear_settle_does_not_wipe_cost_on_dirty_shares(self, env):
        """全清结算的抹 cost 判据基数守门:shares="坏值"(DirtyDecimal 0 < EPSILON)
        不得触发抹 cost。构造:A 行脏 shares,B 行合法全清结算(any_clear 只在
        B 行内生效,断言 A 的 cost 原样)。"""
        s = _store_with([
            {"code": "111111", "name": "脏份额", "shares": "坏值", "cost": "1.5000"},
            {"code": "000001", "name": "全清", "shares": "0", "cost": "1.4000",
             "pending_sells": [{"sell_date": "2026-07-20", "sell_shares": "30",
                                "old_cost": "1.4000", "fee_rate": "0.005",
                                "is_clear": True}]}])
        msgs = self._settle(s, "000001")
        assert msgs, "合法全清必须照常结算(反向保护)"
        rows = _raw_rows(s)
        dirty = next(r for r in rows if r["code"] == "111111")
        cleared = next(r for r in rows if r["code"] == "000001")
        assert dirty["shares"] == "坏值" and dirty["cost"] == "1.5000"
        assert cleared["cost"] == "0"  # 合法行照常抹


# ════════════════════════════════════════════════════════════════════════════
# P1#1  CRUD / DCA 基数守门
# ════════════════════════════════════════════════════════════════════════════

class TestCrudMoneyGate:
    def test_buy_fund_rejects_dirty_base(self, env):
        from web.fund_ops import buy_fund
        s = _store_with([{"code": "000001", "name": "脏基数", "shares": "坏值", "cost": "1.5"}])
        item = s.load_funds()[0]
        with pytest.raises(HTTPException) as e:
            buy_fund(item, shares="10", nav="1.0")
        assert e.value.status_code == 409
        assert "shares" in e.value.detail

    def test_sell_fund_rejects_dirty_base(self, env):
        from web.fund_ops import sell_fund
        from web.schemas import SellPayload
        s = _store_with([{"code": "000001", "name": "脏成本", "shares": "100", "cost": "坏值"}])
        item = s.load_funds()[0]
        with pytest.raises(HTTPException) as e:
            sell_fund(item, SellPayload(all=True, nav="1.0"))
        assert e.value.status_code == 409
        assert "cost" in e.value.detail

    def test_enqueue_pending_buy_rejects_dirty_base(self, env):
        from web.fund_ops import _enqueue_pending_buy
        s = _store_with([{"code": "000001", "name": "脏基数", "shares": "坏值", "cost": "1.5"}])
        item = s.load_funds()[0]
        with pytest.raises(HTTPException) as e:
            _enqueue_pending_buy(item, "100", None, "2026-07-20")
        assert e.value.status_code == 409

    def test_clean_base_still_trades(self, env):
        """反向保护:合法基数照常买入。"""
        from web.fund_ops import buy_fund
        s = _store_with([{"code": "000001", "name": "正常", "shares": "100", "cost": "1.5"}])
        item = s.load_funds()[0]
        buy_fund(item, shares="10", nav="1.0")
        assert item["shares"] == Decimal("110.00")


class TestDcaBaseGate:
    def test_dirty_base_skips_booking_and_keeps_cursor(self, env, monkeypatch):
        """DCA 补录会 buy_fund 加权覆写 shares/cost —— 脏基数跳过且不推游标。"""
        monkeypatch.setattr(dca, "FETCHER", SimpleNamespace(
            get_nav_range=lambda code, start, end: [
                {"date": "2026-05-20", "dwjz": D("3.0")},
                {"date": "2026-05-21", "dwjz": D("3.1")}]))
        s = _store_with([{
            "code": "160213", "name": "脏定投基数", "shares": "坏值", "cost": "3.0000",
            "created": "2024-01-01", "history": [],
            "dca": {"amount": "300", "freq": "daily"}, "dca_last": "2026-05-20"}])
        assert dca._process_user(s, SimpleNamespace(execute=True, code=None, user=None)) == 1  # v1.15.3:跳过的那只属于本轮没做完,返回 1
        row = _raw_rows(s)[0]
        assert row["shares"] == "坏值", "磁盘原值必须保真"
        assert not row.get("history"), "不得在脏基数上补录买入"
        assert row["dca_last"] == "2026-05-20", "游标不得推进(修复后要能补回)"


    def test_zero_cost_base_without_buy_history_skips_and_keeps_cursor(self, env, monkeypatch):
        """final_consistency P2-2:shares>0 且 cost==0 的期初注入会写 nav=0(违反 nav 契约,checked 拒写)——
        此前 SchemaWriteError 穿出锁,该用户**整轮**记账停摆;现在按只跳过、不推游标,其余基金照常落盘。"""
        monkeypatch.setattr(dca, "FETCHER", SimpleNamespace(
            get_nav_range=lambda code, start, end: [
                {"date": "2026-05-20", "dwjz": D("3.0")},
                {"date": "2026-05-21", "dwjz": D("3.1")}]))
        s = _store_with([
            {"code": "160213", "name": "零成本基数", "shares": "100", "cost": "0",
             "created": "2024-01-01", "history": [],
             "dca": {"amount": "300", "freq": "daily"}, "dca_last": "2026-05-20"},
            {"code": "160214", "name": "正常定投", "shares": "100", "cost": "3.0000",
             "created": "2024-01-01", "history": [{"type": "buy", "date": "2024-01-01", "shares": "100", "nav": "3.0"}],
             "dca": {"amount": "300", "freq": "daily"}, "dca_last": "2026-05-20"},
        ])
        assert dca._process_user(s, SimpleNamespace(execute=True, code=None, user=None)) == 1  # v1.15.3:跳过的那只属于本轮没做完,返回 1
        rows = {r["code"]: r for r in _raw_rows(s)}
        assert rows["160213"]["cost"] == "0" and not rows["160213"].get("history")
        assert rows["160213"]["dca_last"] == "2026-05-20", "零成本基数:不推进游标"
        assert rows["160214"]["dca_last"] == "2026-05-21", "同用户其它基金照常记账并落盘"
        assert any(h.get("src") == "dca" for h in rows["160214"]["history"])

    def test_unparseable_created_opening_is_isolated_per_fund(self, env, monkeypatch):
        """期初行 date 不可解析 → checked 拒写 → 只隔离该只,不停整轮。"""
        monkeypatch.setattr(dca, "FETCHER", SimpleNamespace(
            get_nav_range=lambda code, start, end: [
                {"date": "2026-05-20", "dwjz": D("3.0")},
                {"date": "2026-05-21", "dwjz": D("3.1")}]))
        s = _store_with([
            {"code": "160213", "name": "坏建仓日", "shares": "100", "cost": "3.0000",
             "created": "不是日期", "history": [],
             "dca": {"amount": "300", "freq": "daily"}, "dca_last": "2026-05-20"},
            {"code": "160214", "name": "正常", "shares": "100", "cost": "3.0000",
             "created": "2024-01-01", "history": [{"type": "buy", "date": "2024-01-01", "shares": "100", "nav": "3.0"}],
             "dca": {"amount": "300", "freq": "daily"}, "dca_last": "2026-05-20"},
        ])
        assert dca._process_user(s, SimpleNamespace(execute=True, code=None, user=None)) == 1  # v1.15.3:跳过的那只属于本轮没做完,返回 1
        rows = {r["code"]: r for r in _raw_rows(s)}
        assert not rows["160213"].get("history") and rows["160213"]["dca_last"] == "2026-05-20"
        assert rows["160214"]["dca_last"] == "2026-05-21"


# ════════════════════════════════════════════════════════════════════════════
# P1#2  加权 LJJZ:任一流水不可解释 → 整体退成本法
# ════════════════════════════════════════════════════════════════════════════

class TestWeightedCoverageFailClosed:
    _BASE = {"code": "000002", "name": "x", "shares": "2", "cost": "1",
             "created": "2026-01-01"}
    _GOOD_BUY = {"type": "buy", "date": "2026-01-02", "shares": "1", "nav": "1"}

    def _collect_via_loader(self, extra):
        from web.fund_ops import _collect_buy_dates
        s = _store_with([dict(self._BASE, **extra)])
        return _collect_buy_dates(s.load_funds()[0])

    def test_missing_date_event_fails_closed(self, env):
        assert self._collect_via_loader({"history": [
            dict(self._GOOD_BUY), {"type": "buy", "shares": "1"}]}) == []

    def test_non_dict_entry_fails_closed(self, env):
        assert self._collect_via_loader({"history": [
            dict(self._GOOD_BUY), "bad"]}) == []

    def test_dirty_shares_event_fails_closed(self, env):
        """真实 loader:history shares="坏值" 洗成 DirtyDecimal(0)—— 旧宽松 D() 当
        0 份收集,覆盖率分母被子集劫持。"""
        assert self._collect_via_loader({"history": [
            dict(self._GOOD_BUY),
            {"type": "buy", "date": "2026-01-03", "shares": "坏值", "nav": "1"}]}) == []

    def test_unknown_type_fails_closed(self, env):
        assert self._collect_via_loader({"history": [
            dict(self._GOOD_BUY), {"type": "dividend", "date": "2026-01-03", "shares": "1"}]}) == []

    def test_broken_pending_container_fails_closed(self, env):
        assert self._collect_via_loader({"history": [dict(self._GOOD_BUY)],
                                         "pending_sells": 7}) == []

    def test_weighted_navs_fall_back_to_cost_method(self, env):
        """消费端:collect [] → _weighted_buy_navs_details 两值皆 None(成本法)。"""
        from web.fund_ops import _weighted_buy_navs_details
        s = _store_with([dict(self._BASE, history=[
            dict(self._GOOD_BUY), {"type": "buy", "shares": "1"}])])
        assert _weighted_buy_navs_details(s.load_funds()[0], {})[:2] == (None, None)

    def test_clean_history_still_collects(self, env):
        assert self._collect_via_loader({"history": [dict(self._GOOD_BUY)]}) == \
            [("2026-01-02", Decimal("1"))]


# ════════════════════════════════════════════════════════════════════════════
# P1#3  历史抽屉:pending 派生日期字段
# ════════════════════════════════════════════════════════════════════════════

class TestHistoryDerivedDates:
    def test_pending_derived_dates_are_strings(self, env):
        from web.services import fund_service
        s = _store_with([{
            "code": "000003", "name": "脏派生日期", "shares": "1", "cost": "1",
            "created": "2026-01-01",
            "pending_buys": [{"buy_amount": "100.00", "fee_rate": "0.005",
                              "buy_date": {"y": 2026}, "submitted_at": 123}],
        }])
        payload = fund_service.get_fund_history_payload("000003", store=s)
        for h in payload["history"]:
            for k in ("date", "order_date", "expected_trade_date"):
                if k in h and h[k] is not None:
                    assert isinstance(h[k], str), \
                        f"{k} 必须是 str(React child 契约),实际 {h[k]!r}"

    def test_settled_applied_date_is_string_or_none(self, env):
        """v1.14.3 final_consistency P2:顺延成交的 `applied_date` 不在磁盘形状定义里、按未知键原样保留,
        恢复了含坏值的备份后可能是任意 JSON 值;前端拿它当文字渲染,对象 / 数字曾让整张交易记录表渲染失败。"""
        from web.services import fund_service
        base = {"type": "buy", "shares": "1", "nav": "1"}
        s = _store_with([{
            "code": "000003", "name": "脏原定成交日", "shares": "5", "cost": "1", "created": "2026-01-01",
            "history": [
                dict(base, date="2026-08-07", applied_date={"y": 2026}),
                dict(base, date="2026-08-06", applied_date=20260805),
                dict(base, date="2026-08-05", applied_date=None),
                dict(base, date="2026-08-04", applied_date="2026-08-03"),
                dict(base, date="2026-08-03"),
            ],
        }])
        history = fund_service.get_fund_history_payload("000003", store=s)["history"]
        assert [h.get("applied_date", "缺") for h in history] == \
            ["{'y': 2026}", "20260805", None, "2026-08-03", "缺"]


# ════════════════════════════════════════════════════════════════════════════
# P1#4  快照 CAS
# ════════════════════════════════════════════════════════════════════════════

class TestSnapshotCas:
    _ROW = {"code": "000001", "name": "甲", "shares": "100", "cost": "1.0",
            "total_cost": "100", "created": "2026-01-01"}

    def test_fingerprint_is_multiset(self):
        row = dict(self._ROW)
        assert snap._funds_fingerprint([row, row]) != snap._funds_fingerprint([row]), \
            "frozenset 折叠重复行:删一个重复行的窗口里陈旧结果照样通过比对"

    def test_duplicate_row_mismatch_blocks_stale_write(self, env):
        s = _store_with([dict(self._ROW)])
        view = snap._load_funds_for(s)
        stale_fund_list = view + view          # monitor 拉数据时磁盘还是两行(重复)
        snap.record_daily_snapshot(
            {"fund_list": stale_fund_list, "results": [
                {"code": "000001", "name": "甲", "shares": 100, "cost": 100.0,
                 "market_val": 150.0}]}, store=s)
        assert snap.get_portfolio_history(store=s) == [], \
            "重复行已被删除,陈旧 monitor 结果不得写入"

    def test_dividend_only_change_blocks_stale_write(self, env):
        """v1.12.59 Review R1 P1:只改已收现金分红(总成本不变)时，写入前起跑的旧 monitor 结果不得写入并
        设完成标记 —— 否则今日点锁在旧收益率。"""
        s = _store_with([{**self._ROW, "cash_dividend": "20", "cash_dividend_date": "2026-10-28"}])
        stale = [dict(self._ROW)]               # monitor 拉数据时磁盘还没有已收现金分红
        snap.record_daily_snapshot(
            {"fund_list": stale, "results": [
                {"code": "000001", "name": "甲", "shares": 100, "cost": 100.0, "market_val": 100.0}]},
            store=s)
        assert snap.get_portfolio_history(store=s) == []

    def test_compare_write_marker_all_inside_funds_lock(self, env, monkeypatch):
        """结构性锁序断言:最终指纹比对、history 写入、完成标记都发生在 funds 锁内。"""
        s = _store_with([dict(self._ROW)])
        events = []

        class ProbeLock:
            def __enter__(self):
                events.append("lock+")
                return self

            def __exit__(self, *a):
                events.append("lock-")
                return False

        monkeypatch.setattr(snap, "_funds_lock_of", lambda store: ProbeLock())
        real_fp = snap._funds_fingerprint
        monkeypatch.setattr(snap, "_funds_fingerprint",
                            lambda fl, *evidence: (events.append("compare"), real_fp(fl, *evidence))[1])
        real_save = snap._save_history
        monkeypatch.setattr(snap, "_save_history",
                            lambda h, st: (events.append("save"), real_save(h, st))[1])
        view = snap._load_funds_for(s)
        snap.record_daily_snapshot(
            {"fund_list": view, "results": [
                {"code": "000001", "name": "甲", "shares": 100, "cost": 100.0,
                 "market_val": 150.0}]}, store=s)
        assert "save" in events, "前置:快照必须真的写入"
        lock_open = events.index("lock+")
        lock_close = len(events) - 1 - events[::-1].index("lock-")
        for ev in ("save",):
            assert lock_open < events.index(ev) < lock_close, \
                f"{ev} 必须在 funds 锁内: {events}"
        # 锁内至少发生一次指纹比对(重读磁盘那次)
        assert any(lock_open < i < lock_close
                   for i, ev in enumerate(events) if ev == "compare"), events

    def test_repair_aborts_when_holdings_change_during_fetch(self, env, monkeypatch):
        """修复的网络窗口里 CRUD 改了持仓 → 应用前复核指纹,放弃本次应用。"""
        from core.timeutil import today_bjt
        s = _store_with([dict(self._ROW)])
        stale_point = {"date": "2026-07-20", "market_val": 1.0, "total_cost": 100.0,
                       "fund_count": 1, "pnl_rate": None, "partial": True,
                       "expected_fund_count": 1}
        snap._save_history([stale_point], s)

        def fetch_and_mutate(held):
            with s.lock:      # 模拟抓取期间的并发 CRUD
                s.save_funds([dict(self._ROW, shares="999")])
            d = "2026-07-20"
            return ({"000001": {d: 1.5}}, {"000001": ([d], [1.5])}, {"000001": ([d], [1.5])})

        monkeypatch.setattr(snap, "_fetch_all_nav_and_ljjz", fetch_and_mutate)
        snap._maybe_repair_stale_partials(s, snap._scope_of(s), str(today_bjt()))
        history = snap.get_portfolio_history(store=s)
        assert history[0].get("partial") is True, \
            "持仓变化后旧反推点不得覆盖 partial(过时持仓冒充完整)"


# ════════════════════════════════════════════════════════════════════════════
# P2#1  DCA 金额单一判据(量化后 ≥ 0.01)
# ════════════════════════════════════════════════════════════════════════════

class TestDcaAmountSingleSource:
    def test_parse_rejects_sub_cent(self):
        amount, why = parse_dca_amount("0.001")
        assert amount is None and "量化后" in why


    def test_schema_and_cron_agree(self):
        from pydantic import ValidationError
        from web.schemas import FundUpdatePayload
        with pytest.raises(ValidationError, match="量化后"):
            FundUpdatePayload(dca={"amount": "0.001", "freq": "daily"})
        out = dca.compute_planned(
            {"code": "x", "name": "x", "shares": "0", "cost": "0",
             "dca": {"amount": "0.001", "freq": "daily"}, "dca_last": "2026-07-01"},
            [{"date": "2026-07-01", "dwjz": Decimal("1.0")},
             {"date": "2026-07-02", "dwjz": Decimal("1.0")}])
        assert out.get("invalid") and out["new_last"] == "2026-07-01"


# ════════════════════════════════════════════════════════════════════════════
# R23:守门补负数/跨字段、结算业务不变量、快照版本令牌
# ════════════════════════════════════════════════════════════════════════════

class TestR23HoldingGate:
    def test_buy_rejects_missing_cost_with_positive_shares(self, env):
        """codex 反例:shares=100、缺 cost → 买入把成本永久改写成 0.0909。"""
        from web.fund_ops import buy_fund
        s = _store_with([{"code": "000001", "name": "缺成本", "shares": "100"}])
        item = s.load_funds()[0]
        with pytest.raises(HTTPException) as e:
            buy_fund(item, shares="10", nav="1.0")
        assert e.value.status_code == 409
        assert "cost 缺失" in e.value.detail

    @pytest.mark.parametrize("field,val", [("shares", "-5"), ("cost", "-1")])
    def test_negative_holding_rejected(self, env, field, val):
        """codex 反例:cost=-1 即时卖出落出虚假 +20 盈亏 —— 负数同属脏基数。"""
        from web.fund_ops import sell_fund
        from web.schemas import SellPayload
        row = {"code": "000001", "name": "负持仓", "shares": "100", "cost": "1.0"}
        row[field] = val
        s = _store_with([row])
        item = s.load_funds()[0]
        with pytest.raises(HTTPException) as e:
            sell_fund(item, SellPayload(all=True, nav="1.0"))
        assert e.value.status_code == 409

    def test_watchlist_row_still_buyable(self, env):
        """反向保护:shares/cost 都缺(watchlist)照常首次买入。"""
        from web.fund_ops import buy_fund
        s = _store_with([{"code": "000001", "name": "自选", "total_cost": "0"}])
        item = s.load_funds()[0]
        buy_fund(item, shares="10", nav="1.0")
        assert item["shares"] == Decimal("10.00")

    def test_dca_negative_shares_skipped_cursor_kept(self, env, monkeypatch):
        """codex 反例:shares=-5 的 DCA 被补录成 91.69 并推进游标。"""
        monkeypatch.setattr(dca, "FETCHER", SimpleNamespace(
            get_nav_range=lambda code, start, end: [
                {"date": "2026-05-20", "dwjz": D("3.0")},
                {"date": "2026-05-21", "dwjz": D("3.1")}]))
        s = _store_with([{
            "code": "160213", "name": "负持仓定投", "shares": "-5", "cost": "3.0000",
            "created": "2024-01-01", "history": [],
            "dca": {"amount": "300", "freq": "daily"}, "dca_last": "2026-05-20"}])
        assert dca._process_user(s, SimpleNamespace(execute=True, code=None, user=None)) == 1  # v1.15.3:跳过的那只属于本轮没做完,返回 1
        row = _raw_rows(s)[0]
        assert row["shares"] == "-5" and not row.get("history")
        assert row["dca_last"] == "2026-05-20"

    def test_settle_buy_rejects_missing_cost_base(self, env):
        """monitor 侧同口径:shares>0 但 cost 缺失 → 按 0 加权会写出假成本。"""
        from core.engine.monitor import LiveMonitorEngine
        s = _store_with([{
            "code": "000001", "name": "缺成本", "shares": "100",
            "pending_buys": [{"buy_amount": "100.00", "fee_rate": "0",
                              "buy_date": "2026-07-20"}]}])
        engine = LiveMonitorEngine()
        msgs = engine._try_settle_pending(s.load_funds(), _act_cache("000001"), store=s)
        assert not msgs
        row = _raw_rows(s)[0]
        assert "cost" not in row or row.get("cost") in (None, ""), "不得写出假成本"
        entry = (row.get("pending_buys") or row.get("failed_pending_buys"))[0]
        assert entry.get("retry_count", 0) >= 1


class TestR23SettlementInvariants:
    def _settle(self, s, code, cache=None):
        from core.engine.monitor import LiveMonitorEngine
        return LiveMonitorEngine()._try_settle_pending(
            s.load_funds(), cache or _act_cache(code), store=s)

    def test_bad_actual_nav_never_settles_at_zero(self, env):
        """codex 反例:actual.nav="坏值" 经宽松 D() 是 0 → 按净值 0.0000 结算出
        -100 盈亏并删 pending。结算价必须为正。"""
        s = _store_with([{
            "code": "000001", "name": "坏净值", "shares": "0", "cost": "1.4000",
            "pending_sells": [{"sell_date": "2026-07-20", "sell_shares": "100",
                               "old_shares": "100", "old_cost": "1.4000",
                               "fee_rate": "0", "is_clear": True}]}])
        cache = {"000001": {"actual": {"date": "2026-07-20", "nav": "坏值",
                                       "base_nav": "坏值", "rate": 0.0}}}
        msgs = self._settle(s, "000001", cache)
        assert not msgs
        row = _raw_rows(s)[0]
        assert not row.get("history"), "不得按 0 净值落出 -100% 假亏损"
        entry = (row.get("pending_sells") or row.get("failed_pending"))[0]
        assert entry.get("retry_count", 0) >= 1

    def test_sell_shares_over_old_shares_not_settled(self, env):
        """codex 反例:sell_shares=1000 > old_shares=100 仍成功落 +1000。"""
        s = _store_with([{
            "code": "000001", "name": "超卖", "shares": "0", "cost": "1.4000",
            "pending_sells": [{"sell_date": "2026-07-20", "sell_shares": "1000",
                               "old_shares": "100", "old_cost": "1.4000",
                               "fee_rate": "0", "is_clear": True}]}])
        msgs = self._settle(s, "000001")
        assert not msgs
        row = _raw_rows(s)[0]
        assert not row.get("history")
        entry = (row.get("pending_sells") or row.get("failed_pending"))[0]
        assert entry.get("retry_count", 0) >= 1

    def test_buy_amount_over_contract_cap_not_settled(self, env):
        """codex 反例:buy_amount=1e10 超 schema 上限仍结算出 50 亿份。"""
        s = _store_with([{
            "code": "000001", "name": "巨额买入", "shares": "10", "cost": "1.5000",
            "pending_buys": [{"buy_amount": "1e10", "fee_rate": "0",
                              "buy_date": "2026-07-20"}]}])
        msgs = self._settle(s, "000001")
        assert not msgs
        row = _raw_rows(s)[0]
        assert row["shares"] == "10" and not row.get("history")
        entry = (row.get("pending_buys") or row.get("failed_pending_buys"))[0]
        assert entry.get("retry_count", 0) >= 1


class TestR23SnapshotVersionToken:
    _ROW = {"code": "000001", "name": "甲", "shares": "100", "cost": "1.0",
            "total_cost": "100", "created": "2026-01-01"}

    @staticmethod
    def _md(view, mv):
        return {"fund_list": view, "results": [
            {"code": "000001", "name": "甲", "shares": 100, "cost": 100.0,
             "market_val": mv}]}

    def test_cross_process_funds_write_invalidates_marker(self, env):
        """codex 场景:web 进程置完成标记后,独立 cron 进程写 funds(无法清 web
        进程内标记)—— 仅日期早退让当天快照永锁旧市值。令牌含指纹后必须重算。"""
        s = _store_with([dict(self._ROW)])
        snap.record_daily_snapshot(self._md(snap._load_funds_for(s), 100.0), store=s)
        assert snap.get_portfolio_history(store=s)[0]["market_val"] == 100.0
        # 模拟 06:30 cron:直接 store.save_funds(不调 invalidate_today_snapshot)
        with s.lock:
            s.save_funds([dict(self._ROW, shares="200")])
        snap.record_daily_snapshot(self._md(snap._load_funds_for(s), 300.0), store=s)
        history = snap.get_portfolio_history(store=s)
        assert len(history) == 1
        assert history[0]["market_val"] == 300.0, \
            "funds 已变(跨进程写入),当天快照必须重算而不是锁在旧值"

    def test_unchanged_funds_still_early_returns(self, env, monkeypatch):
        """反向保护:funds 没变时令牌照常早退(不重复写盘)。"""
        s = _store_with([dict(self._ROW)])
        snap.record_daily_snapshot(self._md(snap._load_funds_for(s), 100.0), store=s)
        saves = {"n": 0}
        real_save = snap._save_history
        monkeypatch.setattr(snap, "_save_history",
                            lambda h, st: (saves.__setitem__("n", saves["n"] + 1),
                                           real_save(h, st))[1])
        snap.record_daily_snapshot(self._md(snap._load_funds_for(s), 999.0), store=s)
        assert saves["n"] == 0, "指纹未变应早退"
        assert snap.get_portfolio_history(store=s)[0]["market_val"] == 100.0

    @pytest.mark.parametrize("mutate", [
        lambda r: dict(r, market_group="海外"),
        lambda r: dict(r, name="改名"),
        lambda r: dict(r, history=[{"type": "buy", "date": "2026-01-02", "shares": "1"}]),
    ])
    def test_fingerprint_sees_name_market_group_history(self, env, mutate):
        """codex 反例:改 market_group 成"海外"后旧 monitor 仍写 by_market={"A股"}。"""
        base = snap._funds_fingerprint([dict(self._ROW)])
        assert snap._funds_fingerprint([mutate(dict(self._ROW))]) != base


# ════════════════════════════════════════════════════════════════════════════
# R24:抹 cost 尾部守门、契约单一真源、零持仓快照收口
# ════════════════════════════════════════════════════════════════════════════

class TestR24CostWipeGuard:
    def _settle(self, s, code):
        from core.engine.monitor import LiveMonitorEngine
        return LiveMonitorEngine()._try_settle_pending(
            s.load_funds(), _act_cache(code), store=s)

    @staticmethod
    def _clear_row(code, **over):
        row = {"code": code, "name": "全清", "cost": "1.4000",
               "pending_sells": [{"sell_date": "2026-07-20", "sell_shares": "30",
                                  "old_shares": "30", "old_cost": "1.4000",
                                  "fee_rate": "0", "is_clear": True}]}
        row.update(over)
        return row

    @pytest.mark.parametrize("shares_over", [{"shares": "-5"}, {}])
    def test_dirty_or_missing_shares_never_wipes_cost(self, env, shares_over):
        """codex 反例:shares=-5(-5 < 0.001 满足旧判据)/ shares 缺失(被当 0)
        → 全清结算把 cost=1.4 不可逆抹成 0。只有「明确、干净、非负、≈0」才许抹。"""
        s = _store_with([self._clear_row("000001", **shares_over)])
        msgs = self._settle(s, "000001")
        assert msgs, "结算本身应照常发生(问题只在抹 cost)"
        row = _raw_rows(s)[0]
        assert row["cost"] == "1.4000", f"cost 被抹掉了: {row['cost']!r}"

    def test_clean_zero_shares_still_wipes(self, env):
        """反向保护:干净的 shares=0 全清照常抹 cost。"""
        s = _store_with([self._clear_row("000001", shares="0")])
        msgs = self._settle(s, "000001")
        assert msgs
        assert _raw_rows(s)[0]["cost"] == "0"


class TestR24ContractSingleSource:
    def _settle(self, s, code):
        from core.engine.monitor import LiveMonitorEngine
        return LiveMonitorEngine()._try_settle_pending(
            s.load_funds(), _act_cache(code), store=s)

    def test_giant_sell_shares_not_settled(self, env):
        """codex 反例:sell_shares=old_shares=1e16 越过 schema 1e15,仍结算写出 pnl=1e16。
        契约单一真源后结算拒绝(v1.12.62 删除 /api/health/data 后不再核诊断侧)。"""
        row = {"code": "000001", "name": "巨额", "shares": "0", "cost": "1.4000",
               "pending_sells": [{"sell_date": "2026-07-20", "sell_shares": "1e16",
                                  "old_shares": "1e16", "old_cost": "1.4000",
                                  "fee_rate": "0", "is_clear": True}]}
        s = _store_with([dict(row)])
        msgs = self._settle(s, "000001")
        assert not msgs, "1e16 份额不得结算"
        assert not _raw_rows(s)[0].get("history")

    def test_giant_holding_crud_rejects(self, env):
        """codex 反例:顶层 shares=1e16 / cost=1e10 时 CRUD 照常算账。"""
        from web.fund_ops import buy_fund
        row = {"code": "000001", "name": "巨额持仓", "shares": "1e16", "cost": "1e10"}
        s = _store_with([dict(row)])
        item = s.load_funds()[0]
        with pytest.raises(HTTPException) as e:
            buy_fund(item, shares="10", nav="1.0")
        assert e.value.status_code == 409

    def test_schema_rejects_sub_quantum_shares_and_amount(self):
        """codex 反例:BuyPayload(shares=0.001) 返回成功但落盘 0.00、history 记
        0.001;amount=0.001 生成必失败 pending。schema 现量化后校验并写回量化值。"""
        from pydantic import ValidationError
        from web.schemas import BuyPayload, SellPayload
        with pytest.raises(ValidationError, match="量化后为 0"):
            BuyPayload(shares="0.001", nav="1.0")
        with pytest.raises(ValidationError, match="量化后为 0"):
            BuyPayload(amount="0.001")
        with pytest.raises(ValidationError, match="量化后为 0"):
            SellPayload(shares="0.001", nav="1.0")
        ok = BuyPayload(shares="10.5", nav="1.23456")
        assert ok.shares == Decimal("10.50"), "写回量化值,history 与落盘一致"
        assert ok.nav == Decimal("1.2346")

    def test_percent_sell_of_tiny_position_rejected(self, env):
        """codex 反例:0.01 份卖 25% 返回成功却生成 sell_shares=0.00。"""
        from web.fund_ops import sell_fund
        from web.schemas import SellPayload
        s = _store_with([{"code": "000001", "name": "微仓", "shares": "0.01",
                          "cost": "1.0", "created": "2026-01-01"}])
        item = s.load_funds()[0]
        with pytest.raises(HTTPException) as e:
            sell_fund(item, SellPayload(percent="25", nav="1.0"))
        assert e.value.status_code == 400
        assert "量化后为 0" in e.value.detail

    def test_engine_settles_within_share_tolerance(self, env):
        """codex 反例:1000.0005 > 1000 在份额容差内,engine 必须正常结算。"""
        entry = {"sell_date": "2026-07-20", "sell_shares": "1000.0005",
                 "old_shares": "1000", "old_cost": "1.4000",
                 "fee_rate": "0.005", "is_clear": True}
        row = {"code": "000001", "name": "容差", "shares": "0", "cost": "1.4000",
               "pending_sells": [dict(entry)]}
        s = _store_with([dict(row)])
        msgs = self._settle(s, "000001")
        assert msgs, "容差内的份额关系必须照常结算"


class TestR24ZeroHoldings:
    _ROW = {"code": "000001", "name": "甲", "shares": "100", "cost": "1.0",
            "total_cost": "100", "created": "2026-01-01"}

    @staticmethod
    def _md(view, results):
        return {"fund_list": view, "results": results}

    def _write_today_100(self, s):
        snap.record_daily_snapshot(self._md(snap._load_funds_for(s), [
            {"code": "000001", "name": "甲", "shares": 100, "cost": 100.0,
             "market_val": 100.0}]), store=s)
        assert snap.get_portfolio_history(store=s)[0]["market_val"] == 100.0

    def test_full_clearout_rewrites_today_as_zero_point(self, env):
        """codex 反例:先写今日 100,跨进程式存 shares=0 + 空 results → 旧 100
        永远冒充当前资产。必须改写成明确零值点并置完成令牌。"""
        s = _store_with([dict(self._ROW)])
        self._write_today_100(s)
        with s.lock:
            s.save_funds([dict(self._ROW, shares="0")])
        snap.record_daily_snapshot(self._md(snap._load_funds_for(s), []), store=s)
        history = snap.get_portfolio_history(store=s)
        assert len(history) == 1
        assert history[0]["market_val"] == 0.0 and history[0]["fund_count"] == 0, \
            f"清仓后今日点必须归零: {history[0]}"
        # 令牌已置:再来一轮空结果应幂等早退(不重复写盘)
        snap.record_daily_snapshot(self._md(snap._load_funds_for(s), []), store=s)
        assert snap.get_portfolio_history(store=s)[0]["market_val"] == 0.0

    def test_transient_empty_results_keep_old_point(self, env):
        """反向保护:funds 仍有持仓、只是 monitor 空转(估值全失败)→ 不落零点。"""
        s = _store_with([dict(self._ROW)])
        self._write_today_100(s)
        snap._LAST_SNAP_DATE.clear()      # 模拟令牌已失效,仍不得写零点
        snap.record_daily_snapshot(self._md(snap._load_funds_for(s), []), store=s)
        assert snap.get_portfolio_history(store=s)[0]["market_val"] == 100.0

    def test_delete_last_fund_also_zeroes(self, env):
        """删光最后一只基金同样收口。"""
        s = _store_with([dict(self._ROW)])
        self._write_today_100(s)
        with s.lock:
            s.save_funds([])
        snap.record_daily_snapshot(self._md([], []), store=s)
        history = snap.get_portfolio_history(store=s)
        assert history[0]["market_val"] == 0.0 and history[0]["fund_count"] == 0


# ════════════════════════════════════════════════════════════════════════════
# R25:结算净值契约、派生结果契约、零持仓三态、日期/布尔严格化
# ════════════════════════════════════════════════════════════════════════════

def _settle_with(s, code, cache):
    from core.engine.monitor import LiveMonitorEngine
    return LiveMonitorEngine()._try_settle_pending(s.load_funds(), cache, store=s)


class TestR25SettleNavContract:
    @staticmethod
    def _cache(code, nav):
        return {code: {"actual": {"date": "2026-07-20", "base_nav": nav,
                                  "nav": nav, "rate": 0.0}}}

    @pytest.mark.parametrize("nav", ["0.00001", "1000000001"])
    def test_sell_rejects_out_of_contract_nav(self, env, nav):
        """codex 反例:nav=0.00001 量化成 0.0000 照常落账;1000000001 越 MAX_NAV。"""
        s = _store_with([{
            "code": "000001", "name": "坏结算价", "shares": "0", "cost": "1.4000",
            "pending_sells": [{"sell_date": "2026-07-20", "sell_shares": "30",
                               "old_shares": "30", "old_cost": "1.4000",
                               "fee_rate": "0", "is_clear": True}]}])
        msgs = _settle_with(s, "000001", self._cache("000001", nav))
        assert not msgs
        row = _raw_rows(s)[0]
        assert not row.get("history")
        assert row["cost"] == "1.4000", "契约外净值不得结算,更不得抹 cost"

    def test_buy_rejects_tiny_nav_share_explosion(self, env):
        """codex 反例:nav=0.00001 买入落出 shares=10000000.00、cost=0.0000。"""
        s = _store_with([{
            "code": "000001", "name": "坏结算价买入", "shares": "0", "cost": "0",
            "pending_buys": [{"buy_amount": "100.00", "fee_rate": "0",
                              "buy_date": "2026-07-20"}]}])
        msgs = _settle_with(s, "000001", self._cache("000001", "0.00001"))
        assert not msgs
        row = _raw_rows(s)[0]
        assert row["shares"] == "0" and not row.get("history")


class TestR25DerivedResultContract:
    def test_buy_fund_rejects_overflowing_sum(self, env):
        """codex 反例:合法旧仓 1e15 再买 0.01 → 磁盘 1000000000000000.01。"""
        from web.fund_ops import buy_fund
        s = _store_with([{"code": "000001", "name": "顶格仓", "shares": "1e15",
                          "cost": "1.0", "created": "2026-01-01"}])
        item = s.load_funds()[0]
        with pytest.raises(HTTPException) as e:
            buy_fund(item, shares="0.01", nav="1.0")
        assert e.value.status_code == 400
        assert "买入后持仓份额" in e.value.detail
        assert _raw_rows(s)[0]["shares"] == "1e15", "磁盘不得被越界派生值污染"

    def test_buy_fund_rejects_overflowing_cost(self, env):
        """codex 反例:空仓按 nav=1e9、fee_rate=1 买入 → 成本 2e9 越 MAX_COST。"""
        from web.fund_ops import buy_fund
        s = _store_with([{"code": "000001", "name": "空仓", "shares": "0", "cost": "0"}])
        item = s.load_funds()[0]
        with pytest.raises(HTTPException) as e:
            buy_fund(item, shares="1", nav="1e9", fee_rate="1")
        assert e.value.status_code == 400
        assert "买入后成本" in e.value.detail

    def test_pending_settle_rejects_overflowing_sum(self, env):
        """结算侧同口径:旧仓 1e15 + pending buy → retry,不落越界行。"""
        s = _store_with([{
            "code": "000001", "name": "顶格仓", "shares": "1e15", "cost": "1.0000",
            "pending_buys": [{"buy_amount": "100.00", "fee_rate": "0",
                              "buy_date": "2026-07-20"}]}])
        msgs = _settle_with(s, "000001", _act_cache("000001"))
        assert not msgs
        row = _raw_rows(s)[0]
        # 合法值保存时会规范化序列化(非保真对象),按数值断言未被派生值污染
        assert D(row["shares"]) == Decimal("1e15") and not row.get("history")
        entry = (row.get("pending_buys") or row.get("failed_pending_buys"))[0]
        assert entry.get("retry_count", 0) >= 1

    def test_normal_buy_still_works(self, env):
        from web.fund_ops import buy_fund
        s = _store_with([{"code": "000001", "name": "正常", "shares": "100",
                          "cost": "1.5", "created": "2026-01-01"}])
        item = s.load_funds()[0]
        buy_fund(item, shares="10", nav="1.0")
        assert item["shares"] == Decimal("110.00")


class TestR25ZeroHoldingsTriState:
    _ROW = {"code": "000001", "name": "甲", "shares": "100", "cost": "1.0",
            "total_cost": "100", "created": "2026-01-01"}

    def _write_today_100(self, s):
        snap.record_daily_snapshot(
            {"fund_list": snap._load_funds_for(s), "results": [
                {"code": "000001", "name": "甲", "shares": 100, "cost": 100.0,
                 "market_val": 100.0}]}, store=s)
        assert snap.get_portfolio_history(store=s)[0]["market_val"] == 100.0

    @pytest.mark.parametrize("mutate", [
        lambda s: s.save_funds([{"code": "000001", "name": "甲", "shares": "坏值",
                                 "cost": "1.0", "total_cost": "100"}]),
        lambda s: s.save_funds([{"code": "000001", "name": "甲", "shares": "-5",
                                 "cost": "1.0", "total_cost": "100"}]),
        lambda s: s.save_funds([{"code": "000001", "name": "甲", "shares": "NaN",
                                 "cost": "1.0", "total_cost": "100"}]),
        lambda s: s.save_funds(["垃圾行"]),
        lambda s: s.funds_file.write_bytes(b"{truncated"),
    ], ids=["dirty", "negative", "nan", "not-dict", "decode-error"])
    def test_unconfirmable_states_never_zero_the_day(self, env, mutate):
        """codex 五种盘态反例:「查不到持仓」≠「确认没有持仓」,零点是破坏性覆盖,
        任何无法确认都保持旧点且不置令牌。"""
        s = _store_with([dict(self._ROW)])
        self._write_today_100(s)
        snap._LAST_SNAP_DATE.clear()
        with s.lock:
            mutate(s)
        snap.record_daily_snapshot({"fund_list": [], "results": []}, store=s)
        history = snap.get_portfolio_history(store=s)
        assert history and history[0]["market_val"] == 100.0, \
            f"无法确认的盘态把今日点改写成了 {history}"
        assert snap._LAST_SNAP_DATE.get(snap._scope_of(s)) is None, "不得置完成令牌"

    def test_confirmed_zero_still_zeroes(self, env):
        """反向保护:干净 shares=0 确认空仓 → 照常归零(R24 行为保留)。"""
        s = _store_with([dict(self._ROW)])
        self._write_today_100(s)
        with s.lock:
            s.save_funds([dict(self._ROW, shares="0", total_cost="0")])
        snap.record_daily_snapshot({"fund_list": snap._load_funds_for(s),
                                    "results": []}, store=s)
        assert snap.get_portfolio_history(store=s)[0]["market_val"] == 0.0

    def test_partial_pseudo_zero_point_is_replaced_not_blessed(self, env):
        """R25-P2#2:market_val=0 但 total_cost=100/fund_count=1/partial 的残缺点
        不是规范零点 —— 不得直接置令牌,应覆盖成规范零点;market_val="坏值" 也不抛。"""
        from core.timeutil import today_bjt
        s = _store_with([dict(self._ROW, shares="0")])
        today = str(today_bjt())
        snap._save_history([{"date": today, "market_val": 0.0, "total_cost": 100.0,
                             "fund_count": 1, "pnl_rate": None, "partial": True}], s)
        snap.record_daily_snapshot({"fund_list": snap._load_funds_for(s),
                                    "results": []}, store=s)
        p = snap.get_portfolio_history(store=s)[0]
        assert p["total_cost"] == 0.0 and p["fund_count"] == 0 and "partial" not in p
        snap._save_history([{"date": today, "market_val": "坏值"}], s)
        snap._LAST_SNAP_DATE.clear()
        snap.record_daily_snapshot({"fund_list": [], "results": []}, store=s)  # 不抛
        assert snap.get_portfolio_history(store=s)[0]["market_val"] == 0.0


class TestR25StrictDatesAndBool:
    def test_mangled_pending_date_not_settled(self, env):
        """codex 反例:sell_date="2026x07x20" health 判非法、engine 剥数字照常结算。"""
        s = _store_with([{
            "code": "000001", "name": "坏日期", "shares": "0", "cost": "1.4000",
            "pending_sells": [{"sell_date": "2026x07x20", "sell_shares": "30",
                               "old_shares": "30", "old_cost": "1.4000",
                               "fee_rate": "0", "is_clear": True}]}])
        msgs = _settle_with(s, "000001", _act_cache("000001"))
        assert not msgs
        row = _raw_rows(s)[0]
        assert not row.get("history"), "非法日期不得被猜成 20260720 结算"
        entry = (row.get("pending_sells") or row.get("failed_pending"))[0]
        assert entry.get("retry_count", 0) >= 1

    def test_settled_history_gets_canonical_dash_date(self, env):
        """合法 legacy 8 位日期结算后,history 写规范 dash(不透传原串)。"""
        s = _store_with([{
            "code": "000001", "name": "legacy 日期", "shares": "0", "cost": "1.4000",
            "pending_sells": [{"sell_date": "20260720", "sell_shares": "30",
                               "old_shares": "30", "old_cost": "1.4000",
                               "fee_rate": "0", "is_clear": True}]}])
        msgs = _settle_with(s, "000001", _act_cache("000001"))
        assert msgs
        assert _raw_rows(s)[0]["history"][0]["date"] == "2026-07-20"

    def test_string_false_is_clear_never_wipes_cost(self, env):
        """codex 反例:is_clear="false" truthiness 为真 → 误抹 cost。非 bool → retry。"""
        row = {"code": "000001", "name": "假布尔", "shares": "0", "cost": "1.4000",
               "pending_sells": [{"sell_date": "2026-07-20", "sell_shares": "30",
                                  "old_shares": "30", "old_cost": "1.4000",
                                  "fee_rate": "0", "is_clear": "false"}]}
        s = _store_with([dict(row)])
        msgs = _settle_with(s, "000001", _act_cache("000001"))
        assert not msgs
        assert _raw_rows(s)[0]["cost"] == "1.4000"

    def test_empty_old_shares_semantics_aligned(self, env):
        """R25-P2#3:old_shares="" 判「无法解析」—— engine 不再当缺失结算。"""
        row = {"code": "000001", "name": "空串", "shares": "0", "cost": "1.4000",
               "pending_sells": [{"sell_date": "2026-07-20", "sell_shares": "30",
                                  "old_shares": "", "old_cost": "1.4000",
                                  "fee_rate": "0", "is_clear": False}]}
        s = _store_with([dict(row)])
        msgs = _settle_with(s, "000001", _act_cache("000001"))
        assert not msgs, 'engine 不得把 "" 当缺失照常结算'


# ════════════════════════════════════════════════════════════════════════════
# R26:存量精度、零折叠防护、官方日期、规范零点、空串成本
# ════════════════════════════════════════════════════════════════════════════

class TestR26StoredPrecision:
    def test_pending_settle_pnl_matches_full_precision(self, env):
        """codex 反例:cost=0.00001 被 contract 量化成 0.0000,pending 结算 PnL 与
        即时卖出相差 1e10。存量值必须原精度参与计算。"""
        s = _store_with([{
            "code": "000001", "name": "微成本", "shares": "0", "cost": "0",
            "pending_sells": [{"sell_date": "2026-07-20", "sell_shares": "1e15",
                               "old_shares": "1e15", "old_cost": "0.00001",
                               "fee_rate": "0", "is_clear": True}]}])
        cache = {"000001": {"actual": {"date": "2026-07-20", "nav": "1.0000",
                                       "base_nav": "1.0000", "rate": 0.0}}}
        msgs = _settle_with(s, "000001", cache)
        assert msgs
        pnl = D(_raw_rows(s)[0]["history"][0]["pnl"])
        assert pnl == Decimal("999990000000000.00"), \
            f"存量 cost 0.00001 必须原精度参与计算,实际 pnl={pnl}"

    def test_sub_quantum_full_sell_settles(self, env):
        """codex 反例:shares=0.001 的合法全卖 pending 被结算侧判'量化后为 0'
        永远归档 —— 存量校验不做量化后非零。"""
        s = _store_with([{
            "code": "000001", "name": "微仓全卖", "shares": "0", "cost": "1.0000",
            "pending_sells": [{"sell_date": "2026-07-20", "sell_shares": "0.001",
                               "old_shares": "0.001", "old_cost": "1.0000",
                               "fee_rate": "0", "is_clear": True}]}])
        msgs = _settle_with(s, "000001", _act_cache("000001"))
        assert msgs, "0.001 份的合法全卖必须能结算"
        row = _raw_rows(s)[0]
        assert D(row["history"][0]["shares"]) == Decimal("0.001")
        assert not row.get("pending_sells") and not row.get("failed_pending")


class TestR26ZeroFoldProtection:
    _ROW = {"code": "000001", "name": "甲", "shares": "0.001", "cost": "1.0",
            "total_cost": "0.001", "created": "2026-01-01"}

    def test_micro_position_is_not_confirmed_zero(self, env):
        """codex 反例:0.001 被 contract 量化成 0.00 → 判空仓,今日旧资产点被归零。"""
        from core.timeutil import today_bjt
        s = _store_with([dict(self._ROW)])
        assert snap._confirmed_zero_holdings(s) is False
        today = str(today_bjt())
        snap._save_history([{"date": today, "market_val": 100.0, "total_cost": 100.0,
                             "fund_count": 1, "pnl_rate": 0.0}], s)
        snap.record_daily_snapshot({"fund_list": [], "results": []}, store=s)
        assert snap.get_portfolio_history(store=s)[0]["market_val"] == 100.0, \
            "0.001 份是正持仓,不得被折叠成空仓归零"

    def test_fingerprint_and_cache_key_distinguish_micro(self):
        """codex 反例:量化让 shares 0 → 0.001 指纹/cache key 相同,零点被令牌锁死。"""
        from web.services.monitor_service import _fund_list_key
        a = [dict(self._ROW, shares="0")]
        b = [dict(self._ROW, shares="0.001")]
        assert snap._funds_fingerprint(a) != snap._funds_fingerprint(b)
        assert _fund_list_key(a) != _fund_list_key(b)

    def test_token_stable_across_representations(self):
        """反向保护:数值等价但字面不同(100 vs 100.00)仍同 token —— 这正是当年
        引入量化的动机,normalize 保住它。"""
        from core.money import money_state_token
        assert money_state_token(Decimal("100")) == money_state_token(Decimal("100.00"))
        assert money_state_token("100") == money_state_token(Decimal("100.0000"))


class TestR26OfficialNavDates:
    @staticmethod
    def _pending_row():
        return {"code": "000001", "name": "官日期", "shares": "0", "cost": "1.4000",
                "pending_sells": [{"sell_date": "2026-07-20", "sell_shares": "30",
                                   "old_shares": "30", "old_cost": "1.4000",
                                   "fee_rate": "0", "is_clear": True}]}

    def test_int_actual_date_does_not_crash_chain(self, env):
        """codex 反例:actual.date=20260720(int)→ 裸 re.sub 未捕获 TypeError
        打崩整条结算链。现整只跳过,pending 保留。"""
        s = _store_with([self._pending_row()])
        cache = {"000001": {"actual": {"date": 20260720, "nav": "2.1000",
                                       "base_nav": "2.0000", "rate": 5.0}}}
        msgs = _settle_with(s, "000001", cache)      # 不抛 = 链没崩
        assert not msgs
        row = _raw_rows(s)[0]
        assert row.get("pending_sells"), "pending 必须原样保留待重试"
        assert not row.get("history")

    def test_mangled_actual_date_not_settled(self, env):
        """codex 反例:actual.date="2026x07x20" 被抽成合法日期完成结算。"""
        s = _store_with([self._pending_row()])
        cache = {"000001": {"actual": {"date": "2026x07x20", "nav": "2.1000",
                                       "base_nav": "2.0000", "rate": 5.0}}}
        msgs = _settle_with(s, "000001", cache)
        assert not msgs
        assert not _raw_rows(s)[0].get("history"), "伪装日期不得完成结算"

    def test_buy_side_same_gate(self, env):
        s = _store_with([{
            "code": "000001", "name": "官日期买", "shares": "10", "cost": "1.5000",
            "pending_buys": [{"buy_amount": "100.00", "fee_rate": "0",
                              "buy_date": "2026-07-20"}]}])
        cache = {"000001": {"actual": {"date": 20260720, "nav": "2.1000",
                                       "base_nav": "2.0000", "rate": 5.0}}}
        msgs = _settle_with(s, "000001", cache)
        assert not msgs
        assert _raw_rows(s)[0].get("pending_buys")


class TestR26CanonicalZeroPointStrict:
    _ROW = {"code": "000001", "name": "甲", "shares": "0", "cost": "0", "total_cost": "0"}

    @pytest.mark.parametrize("stale_point", [
        {"market_val": 0.0, "total_cost": 0.0, "fund_count": 0, "pnl_rate": 123,
         "actual_daily_pnl": 456, "by_market": {"A股": 99}},
        {"market_val": 0.0, "total_cost": 0.0, "fund_count": 0.9, "pnl_rate": None,
         "actual_daily_pnl": None, "by_market": {}},
        {"market_val": 0.0},          # 缺字段不得默认当零
        {"market_val": 10 ** 1000, "total_cost": 0.0, "fund_count": 0,
         "pnl_rate": None, "actual_daily_pnl": None, "by_market": {}},
    ], ids=["residual-fields", "fractional-count", "missing-fields", "huge-int"])
    def test_non_canonical_zero_is_replaced(self, env, stale_point):
        """codex 反例:残留 pnl_rate=123/actual_daily_pnl=456/by_market 的旧点被当
        规范零点置令牌;fund_count=0.9 被 int() 截成 0。逐字段核对后一律覆盖。"""
        from core.timeutil import today_bjt
        s = _store_with([dict(self._ROW)])
        today = str(today_bjt())
        snap._save_history([{"date": today, **stale_point}], s)
        snap.record_daily_snapshot({"fund_list": snap._load_funds_for(s),
                                    "results": []}, store=s)
        p = snap.get_portfolio_history(store=s)[0]
        assert p.get("pnl_rate") is None and p.get("actual_daily_pnl") is None
        assert p.get("by_market") == {} and p.get("fund_count") == 0
        assert p.get("total_cost") == 0.0


class TestExplicitNullTotalCost:
    def test_trade_chain_rejects(self, env):
        """v1.12.23 Review:`total_cost: null` 的行买入 / 卖出被 409(`holding_total_cost` 判无法解析,
        真实 loader → 真实写链)。"""
        from web.fund_ops import buy_fund, sell_fund
        from web.schemas import SellPayload
        s = _store_with([{"code": "000001", "name": "空总成本", "shares": "100", "cost": "1.5",
                          "total_cost": None}])
        assert _raw_rows(s)[0]["total_cost"] is None
        for trade in (lambda it: buy_fund(it, shares="10", nav="1.0"),
                      lambda it: sell_fund(it, SellPayload(all=True, nav="1.0"))):
            with pytest.raises(HTTPException) as e:
                trade(s.load_funds()[0])
            assert e.value.status_code == 409 and "总成本" in e.value.detail


class TestR26FinalClosure:
    def test_money_token_never_rounds_at_decimal_context_boundary(self):
        """Decimal.normalize() 会按默认 28 位 context 先舍入；第 29 位不同的两个
        合法存量值必须仍生成不同状态令牌。"""
        from core.money import money_state_token
        a = Decimal("0.12345678901234567890123456781")
        b = Decimal("0.12345678901234567890123456782")
        assert a != b
        assert money_state_token(a) != money_state_token(b)
        assert money_state_token(Decimal("100")) == money_state_token(Decimal("100.00"))

    def test_buy_preserves_legacy_share_tail(self):
        """存量 0.001 + 新买 0.01 必须得到 0.011，不能因派生结果归一化丢份额。"""
        from web.fund_ops import buy_fund
        item = {"code": "000001", "name": "微量尾仓", "shares": Decimal("0.001"),
                "cost": Decimal("1"), "total_cost": Decimal("0.001"), "history": []}
        buy_fund(item, shares=Decimal("0.01"), nav=Decimal("1"),
                 fee_rate=Decimal("0"))
        assert item["shares"] == Decimal("0.011")

    def test_pending_buy_preserves_legacy_share_tail(self, env):
        """monitor 内联买入是独立 consumer，也必须保留旧份额尾数。"""
        s = _store_with([{
            "code": "000001", "name": "微量尾仓", "shares": "0.001", "cost": "1",
            "pending_buys": [{"buy_amount": "0.01", "fee_rate": "0",
                              "buy_date": "2026-07-20"}],
        }])
        cache = {"000001": {"actual": {
            "date": "2026-07-20", "nav": "1", "base_nav": "1", "rate": 0,
        }}}
        assert _settle_with(s, "000001", cache)
        assert D(_raw_rows(s)[0]["shares"]) == Decimal("0.011")

    @pytest.mark.parametrize("nav", [Decimal("1"), None], ids=["immediate", "pending"])
    def test_partial_sell_preserves_legacy_share_tail(self, nav):
        """100.001 卖 100 后真实余仓是 0.001；即时和 pending 生产链都必须保留。"""
        from web.fund_ops import sell_fund
        item = {"code": "000001", "name": "微量尾仓", "shares": Decimal("100.001"),
                "cost": Decimal("1"), "total_cost": Decimal("100.001"), "history": []}
        payload = SimpleNamespace(all=False, percent=None, shares=Decimal("100"),
                                  nav=nav, date="2026-07-20",
                                  redeem_fee_rate=Decimal("0"))
        sell_fund(item, payload)
        assert item["shares"] == Decimal("0.001")
        assert item["total_cost"] == Decimal("0.00100000")

    def test_subcent_tail_cost_survives_followup_buy_and_clear(self):
        """微量余仓的真源成本须保留，并参与后续加仓后再完整清仓。"""
        from web.fund_ops import buy_fund, sell_fund

        item = {"code": "000001", "name": "微量尾仓", "shares": Decimal("0.001"),
                "cost": Decimal("1"), "total_cost": Decimal("0.00100000"), "history": []}
        # 这条测同日清仓精度；固定买入日，否则测试时钟越过卖出日就变成倒序补录。
        buy_fund(item, shares=Decimal("0.01"), nav=Decimal("1"), fee_rate=Decimal("0"), buy_date="2026-07-20")
        assert item["total_cost"] == Decimal("0.01100000")
        sell_fund(item, SimpleNamespace(
            all=True, percent=None, shares=None, nav=Decimal("1"),
            date="2026-07-20", redeem_fee_rate=Decimal("0"),
        ))
        assert item["shares"] == Decimal("0")
        assert item["total_cost"] == Decimal("0E-8")

    @pytest.mark.parametrize("cache_entry", [
        {"actual": "corrupt"},
        {"actual": ["corrupt"]},
        "corrupt-entry",
    ], ids=["actual-string", "actual-list", "entry-string"])
    def test_corrupt_actual_container_does_not_crash_settlement(self, env, cache_entry):
        """派生 cache 的 actual/entry 损坏应按缺失降级，不能在日期闸 `.get()` 处打崩。"""
        s = _store_with([{
            "code": "000001", "name": "坏官净容器", "shares": "0", "cost": "1",
            "pending_sells": [{"sell_date": "2026-07-20", "sell_shares": "1",
                               "old_shares": "1", "old_cost": "1",
                               "fee_rate": "0", "is_clear": True}]}])
        assert not _settle_with(s, "000001", {"000001": cache_entry})
        row = _raw_rows(s)[0]
        assert row.get("pending_sells") and not row.get("history")

    def test_corrupt_cache_entry_is_rebuilt_before_monitor_use(self, monkeypatch):
        """完整 monitor 在结算前先初始化策略；顶层基金槽非 dict 也必须可重建。"""
        import core.engine.monitor as monitor_mod
        engine = monitor_mod.LiveMonitorEngine()
        monkeypatch.setattr(monitor_mod.anchor_overrides, "load_overrides", lambda: {})
        monkeypatch.setattr(
            engine, "_resolve_strategy",
            lambda *_args, **_kwargs: {
                "algo_id": "BASIC", "anchor": "sh000300",
                "desc": "测试", "anchor_source": "default",
            },
        )
        cache = {"000001": "corrupt-entry"}
        engine._init_strategies(
            [{"code": "000001", "name": "坏 cache", "shares": Decimal("1"),
              "cost": Decimal("1")}],
            cache,
        )
        assert isinstance(cache["000001"], dict)
        assert cache["000001"]["strategy"]["anchor"] == "sh000300"

    def test_prefetch_passes_canonical_dash_date(self, monkeypatch):
        """parse_ymd 接受 legacy YYYYMMDD，但 fetcher fallback 只解析 dash 日期。"""
        import core.engine.monitor as monitor_mod
        calls = []

        def _fetch(_code, settle_date):
            calls.append(settle_date)
            return settle_date, D("1")

        monkeypatch.setattr(monitor_mod, "today_bjt", lambda: date(2026, 7, 27))
        monkeypatch.setattr(
            monitor_mod, "FETCHER",
            SimpleNamespace(get_settle_nav=_fetch),
        )
        fund_list = [{
            "code": "000001", "name": "legacy 日期",
            "pending_sells": [{"sell_date": "20260720"}],
        }]
        cache = {"000001": {"actual": {
            "date": "2026-07-23", "base_date": "2026-07-22",
        }}}
        out = monitor_mod.LiveMonitorEngine()._prefetch_settle_navs(fund_list, cache)
        assert calls == ["2026-07-20"]
        assert out[("000001", "20260720")] == ("20260720", D("1"))


# ════════════════════════════════════════════════════════════════════════════
# R27-P2#1  派生 cache 的 strategy 损坏不得打崩链(d4262c0 只修了父级 entry)
# ════════════════════════════════════════════════════════════════════════════

class TestR27DirtyStrategy:
    """`{"code": {"strategy": "junk"}}` 此前在两处裸 `.get` 抛 AttributeError,
    两处都不在 try 内 → run_monitor 整轮 500 → /api/dashboard 挂。"""

    def test_init_strategies_survives_non_dict_strategy_with_override(self, monkeypatch):
        """显式 override 分支:`existing.get("anchor")` 不在 isinstance 守门内。"""
        from core import anchor_overrides
        import core.engine.monitor as monitor_mod

        monkeypatch.setattr(anchor_overrides, "load_overrides",
                            lambda: {"000001": {"anchor": "sh000300", "desc": "x"}})
        cache = {"000001": {"strategy": "junk"}}
        monitor_mod.LiveMonitorEngine()._init_strategies(
            [{"code": "000001", "name": "测试基金"}], cache)
        # 自愈:坏值被 pop 掉并按冷启动重解析,不是原样留着
        assert isinstance(cache["000001"]["strategy"], dict)

    def test_init_strategies_drops_stale_strategy_ts_too(self, monkeypatch):
        """坏 strategy 连带 strategy_ts 一起清 —— 否则新解析的锚配着旧时间戳。"""
        from core import anchor_overrides
        import core.engine.monitor as monitor_mod

        monkeypatch.setattr(anchor_overrides, "load_overrides", lambda: {})
        cache = {"000001": {"strategy": ["not", "a", "dict"], "strategy_ts": 111.0}}
        monitor_mod.LiveMonitorEngine()._init_strategies(
            [{"code": "000001", "name": "测试基金"}], cache)
        assert cache["000001"].get("strategy_ts") != 111.0

    def test_strategy_of_degrades_every_broken_shape(self):
        from core import cache_schema

        assert cache_schema.strategy_of({"c": {"strategy": "junk"}}, "c") == {}
        assert cache_schema.strategy_of({"c": "whole-entry-junk"}, "c") == {}
        assert cache_schema.strategy_of({"c": {"strategy": ["x"]}}, "c") == {}
        assert cache_schema.strategy_of({}, "c") == {}
        assert cache_schema.strategy_of("not-a-cache", "c") == {}
        # 合法值原样透出(降级不能吃掉真数据)
        good = {"anchor": "sh000300", "algo_id": "INDEX"}
        assert cache_schema.strategy_of({"c": {"strategy": good}}, "c") == good

    def test_bond_codes_derivation_survives_dirty_strategy(self):
        """run_monitor 的 bond_codes 推导:非 dict strategy 此前 AttributeError。"""
        from core import cache_schema

        fund_list = [{"code": "000001"}, {"code": "000002"}]
        cache = {"000001": {"strategy": "junk"},
                 "000002": {"strategy": {"algo_id": "BOND"}}}
        bond = [i["code"] for i in fund_list
                if cache_schema.strategy_of(cache, i["code"]).get("algo_id") == "BOND"]
        assert bond == ["000002"]      # 坏行降级、好行照常识别

    def test_needed_qt_codes_survives_dirty_strategy(self):
        """_collect_needed_qt_codes 同款 `.get("strategy", {})`。"""
        import core.engine.monitor as monitor_mod

        eng = monitor_mod.LiveMonitorEngine()
        out = eng._collect_needed_qt_codes(
            [{"code": "000001"}], {"000001": {"strategy": "junk"}})
        # 不抛即通过;坏 strategy 退化成「无 anchor」→ 走 sh000300 默认锚
        assert "sh000300" in out

    def test_portfolio_needs_fx_survives_truthy_non_dict_entry(self):
        """`cache.get(code) or {}` 挡不住 truthy 的非 dict entry。"""
        import core.engine.monitor as monitor_mod

        eng = monitor_mod.LiveMonitorEngine()
        assert eng._portfolio_needs_fx(
            [{"code": "000001"}], {"000001": "junk"}) is True   # 保守语义不变


# ════════════════════════════════════════════════════════════════════════════
# R27-P2#2  量化不得把非零成本基数抹成 0(R26 只在 shares 侧收了口)
# ════════════════════════════════════════════════════════════════════════════

class TestR27CostBasisNeverWipedByQuantize:
    def test_contract_decimal_preserve_nonzero_rejects_fold_to_zero(self):
        from core.money import contract_decimal

        tiny = Decimal("0.00001000089999")
        assert contract_decimal(tiny, "cost") == (Decimal("0.0000"), None)   # 旧口径
        q, why = contract_decimal(tiny, "cost", preserve_nonzero=True)
        assert q is None and why == "量化后为 0"

    def test_total_cost_uses_eight_decimal_truth_precision(self):
        from core.money import contract_decimal

        assert contract_decimal(Decimal("0.001"), "total_cost", preserve_nonzero=True) == (
            Decimal("0.00100000"), None,
        )
        q, why = contract_decimal(
            Decimal("0.000000001"), "total_cost", preserve_nonzero=True,
        )
        assert q is None and why == "量化后为 0"

    def test_preserve_nonzero_still_allows_legit_zero_and_normal_values(self):
        """清仓行 / watchlist 行的合法 0 成本不能被误伤。"""
        from core.money import contract_decimal

        assert contract_decimal(Decimal("0"), "cost", preserve_nonzero=True) == (Decimal("0.0000"), None)
        assert contract_decimal(Decimal("1.23456"), "cost", preserve_nonzero=True)[0] == Decimal("1.2346")

    def test_buy_preserves_tiny_total_cost_when_unit_projection_is_zero(self, env):
        """CRUD 买入允许单位投影为 0，但 8 位总成本真源必须完整保留。"""
        from web.fund_ops import buy_fund

        item = {"code": "000001", "name": "微成本 legacy 行",
                "shares": D("1000"), "cost": Decimal("0.00001"),
                "total_cost": Decimal("0.01"), "history": []}
        buy_fund(item, D("0.01"), D("0.0001"), fee_rate=D("0"))
        assert item["shares"] == D("1000.01")
        assert item["cost"] == Decimal("0.0000")
        assert item["total_cost"] == Decimal("0.01000100")
        assert len(item["history"]) == 1

    def test_normal_buy_unaffected(self, env):
        from web.fund_ops import buy_fund

        item = {"code": "000001", "name": "正常行", "shares": D("100"), "cost": D("1.0"),
                "total_cost": D("100"), "history": []}
        buy_fund(item, D("100"), D("2.0"), fee_rate=D("0"))
        assert item["shares"] == D("200")
        assert item["cost"] == Decimal("1.5000")

    def test_pending_buy_settlement_uses_total_cost_truth_for_tiny_unit(self, env):
        """结算侧允许单位投影为 0，并继续保留总成本真源。"""
        from core.engine.monitor import LiveMonitorEngine

        s = _store_with([{
            "code": "000001", "name": "微成本 legacy 行",
            "shares": D("1000"), "cost": "0.00001", "total_cost": "0.01000000",
            "history": [],
            "pending_buys": [{"buy_amount": D("0.01"), "buy_date": "2026-07-19",
                              "fee_rate": D("0")}],
        }])
        cache = {"000001": {"actual": {"date": "2026-07-20", "nav": D("0.0001"),
                                       "base_nav": D("0.0001"), "base_date": "2026-07-19"}}}
        LiveMonitorEngine()._try_settle_pending(s.load_funds(), cache, store=s)
        row = _raw_rows(s)[0]
        assert row["cost"] == "0.0000"
        assert row["total_cost"] == "0.02000000"
        assert not row.get("pending_buys")
