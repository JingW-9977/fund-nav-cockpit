"""v1.9.23 codex R20:R19 修了产出端,这轮补**真实消费链**。

  1. 持仓 / 估值业务链(当时经 /api/health/data 触发,v1.12.62 该接口已删)不再被 dca.amount="1e99"
     打成 500 —— 根修在洗数层:quantize 溢出与"坏值"同轨(DirtyDecimal 0 + 盘上 verbatim)。
  2. DCA freq 枚举 / day 范围全量校验:非法配置判 invalid,绝不静默推进游标;
     写入 schema 对 weekly/monthly 强制要求 day(消除首方契约冲突)。
  3. 日期消费端归一化:dict/int 日期不再 unhashable/TypeError,legacy 格式不再错序;
     降序场景非法日期仍沉底。
  4. 过往日 partial 快照点每日自动重算覆盖,不再永久冒充完整数据。
  5. DirtyDecimal 与合法零在 user-cache 并发 token 中必须不同。

全程隔离 DATA_DIR 到 tmp_path,不碰真实 data/。
"""
import json
from decimal import Decimal

import pytest

import scripts.dca_reconcile as dca
from core import config, fund_sanitizer
from core.money import DirtyDecimal
from core.user_store import UserStore
from web import cache_state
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


# ════════════════════════════════════════════════════════════════════════════
# 1. 溢出金额:整条业务链不 500(路由级),盘上 verbatim
# ════════════════════════════════════════════════════════════════════════════

class TestOverflowNeverKillsBusinessChain:
    _ROW = {"code": "000006", "name": "溢出定投", "shares": "1", "cost": "1",
            "created": "2026-01-01", "dca": {"amount": "1e99", "freq": "daily"}}

    def test_business_loader_washes_overflow_to_dirty_zero(self, env):
        s = _store_with([dict(self._ROW)])
        item = s.load_funds()[0]
        from core.money import is_dirty_zero
        assert item["dca"]["amount"] == Decimal("0")
        assert is_dirty_zero(item["dca"]["amount"])
        # 盘上 verbatim(读路径绝不写盘,R14 保真另有写路径测试锁)
        raw = json.loads(s.funds_file.read_text("utf-8"))["funds"][0]
        assert raw["dca"]["amount"] == "1e99"

    @staticmethod
    def _fake_run(fund_list, store=None):
        """只 stub 真会走网络的 run_monitor;monitor_service 包装层(含 R21-P1#1 的
        爆点 `_fund_list_key` 量化)与 loader 全部走真实代码。"""
        results = [
            {"code": f["code"], "name": f["name"], "est_rate": 0.1, "is_today_real": True,
             "adapt_status": "exact", "error_history_n": 0, "candidates": []}
            for f in fund_list
        ]
        return results, {"a_share": "15:00"}, [], {}

    @pytest.mark.parametrize("row", [
        {"code": "000006", "name": "溢出定投", "shares": "1", "cost": "1",
         "created": "2026-01-01", "dca": {"amount": "1e99", "freq": "daily"}},
        {"code": "000006", "name": "溢出份额", "shares": "1e99", "cost": "1",
         "created": "2026-01-01"},
        {"code": "000006", "name": "溢出成本", "shares": "1", "cost": "1e99",
         "created": "2026-01-01"},
    ])
    def test_portfolio_and_valuation_chain_survives_overflow(self, env, monkeypatch, row):
        """codex R20→R21 探针场景:portfolio / valuation 业务链(原经 /api/health/data 无条件触发)。
        R21-P1#1:顶层 shares/cost 的 1e99 此前洗数无感通过(places=None 不量化),到 monitor
        `_fund_list_key` 的 D(…, PLACES) 才炸 —— 所以本测试**只 stub run_monitor**(网络),让
        _load_fund_list / _fund_list_key / 缓存链全部真实执行。"""
        from web.services import api_service, monitor_service as ms
        s = _store_with([dict(row)])
        monkeypatch.setattr(ms.monitor_engine, "run_monitor", self._fake_run)
        assert api_service.get_portfolio_payload(store=s) is not None   # 不抛 = 不 500
        assert api_service.get_valuation_payload(store=s) is not None


# ════════════════════════════════════════════════════════════════════════════
# 2. DCA freq / day 全量校验
# ════════════════════════════════════════════════════════════════════════════

class TestDcaFreqDayValidation:
    _NAVS = [{"date": "2026-07-01", "dwjz": Decimal("1.0")},
             {"date": "2026-07-02", "dwjz": Decimal("1.0")}]

    @pytest.mark.parametrize("dca_cfg", [
        {"amount": "100", "freq": "bogus"},
        {"amount": "100", "freq": "weekly", "day": 8},
        {"amount": "100", "freq": "weekly", "day": 0},
        {"amount": "100", "freq": "monthly", "day": 32},
        {"amount": "100", "freq": "monthly", "day": "x"},
        {"amount": "100", "freq": "monthly", "day": True},
        {"amount": "100", "freq": "weekly", "day": 1.5},     # R21-P2#1:int() 静默截 1
        {"amount": "100", "freq": "weekly", "day": "3.0"},
        {"amount": "1e10", "freq": "daily"},                 # R21-P1#2:超契约上限 1e9
        {"amount": "100", "freq": None},
    ])
    def test_bad_freq_or_day_never_advances_cursor(self, dca_cfg):
        item = {"code": "000004", "name": "脏配置", "shares": "0", "cost": "0",
                "dca": dca_cfg, "dca_last": "2026-07-01"}
        out = dca.compute_planned(item, self._NAVS)
        assert out.get("invalid"), f"{dca_cfg} 应判 invalid,实际 {out}"
        assert out["planned"] == []
        assert out["new_last"] == "2026-07-01", \
            f"{dca_cfg} 游标被推进到 {out['new_last']},应补窗口将永久漏掉"

    def test_valid_weekly_with_day_still_works(self):
        item = {"code": "000005", "name": "正常", "shares": "0", "cost": "0",
                "dca": {"amount": "100", "freq": "weekly", "day": 3},
                "dca_last": "2026-06-28"}
        navs = [{"date": "2026-06-28", "dwjz": Decimal("1.0")},
                {"date": "2026-07-01", "dwjz": Decimal("1.0")},   # 周三
                {"date": "2026-07-02", "dwjz": Decimal("1.0")}]
        out = dca.compute_planned(item, navs)
        assert not out.get("invalid")
        assert [p["date"] for p in out["planned"]] == ["2026-07-01"]

    def test_schema_requires_day_for_weekly_monthly(self):
        """写入契约与 cron 对齐:weekly/monthly 缺 day 在写入时就 422,不再造出
        一个执行侧永远 invalid 的计划。"""
        from pydantic import ValidationError
        from web.schemas import FundUpdatePayload
        with pytest.raises(ValidationError, match="day"):
            FundUpdatePayload(dca={"amount": "100", "freq": "monthly"})
        ok = FundUpdatePayload(dca={"amount": "100", "freq": "monthly", "day": 5})
        assert ok.dca["day"] == 5
        assert FundUpdatePayload(dca={"amount": "100", "freq": "daily"}).dca.get("day") is None

    @pytest.mark.parametrize("bad_day", [1.5, True, "1.5", "3.0"])
    def test_schema_rejects_non_integer_day(self, bad_day):
        """R21-P2#1:int(1.5) 静默截 1、int(True)=1 —— schema 必须整数严判。"""
        from pydantic import ValidationError
        from web.schemas import FundUpdatePayload
        with pytest.raises(ValidationError):
            FundUpdatePayload(dca={"amount": "100", "freq": "weekly", "day": bad_day})
        ok = FundUpdatePayload(dca={"amount": "100", "freq": "weekly", "day": "3"})
        assert ok.dca["day"] == 3


# ════════════════════════════════════════════════════════════════════════════
# 3. 日期消费端:dict/int/legacy 全形态
# ════════════════════════════════════════════════════════════════════════════

class TestDateConsumersNormalized:
    def test_dict_date_in_history_does_not_crash_ljjz_chain(self, env):
        """codex 反例:_collect_buy_dates 返回原值当 dict key → dict 日期 unhashable。"""
        from web.fund_ops import _collect_buy_dates, _iter_missing_buy_ljjz
        s = _store_with([{
            "code": "000010", "name": "dict 日期", "shares": "2", "cost": "1",
            "created": "2026-01-01",
            "history": [
                {"type": "buy", "date": {"y": 2026}, "shares": "1", "nav": "1"},
                {"type": "buy", "date": "20260102", "shares": "1", "nav": "1"},
            ],
        }])
        item = s.load_funds()[0]
        dates = _collect_buy_dates(item)
        # R21-P1#3 语义升级:非法日期不再「跳过收集其余」(那会虚增覆盖率拿子集
        # 加权)—— 任一事件读不出即整体 [](退成本法)。unhashable 自然不进消费端。
        assert dates == []
        assert list(_iter_missing_buy_ljjz([item], {})) == []
        # 反向保护:去掉脏行后 legacy 日期归一成 dash,消费端(dict 成员判断)走通
        clean = dict(item, history=[h for h in item["history"]
                                    if isinstance(h.get("date"), str)])
        assert _collect_buy_dates(clean) == [("2026-01-02", Decimal("1"))]
        assert list(_iter_missing_buy_ljjz([clean], {})) == [("000010", "2026-01-02", None)]

    def test_first_buy_date_picks_calendar_min(self, env):
        from web.fund_ops import _resolve_first_buy_date
        item = {"code": "x", "name": "x", "shares": "1", "cost": "1",
                "history": [
                    {"type": "buy", "date": "2026-12-31", "shares": "1"},
                    {"type": "buy", "date": "20260102", "shares": "1"},
                ]}
        assert _resolve_first_buy_date(item) == "2026-01-02", "裸 min 会错选 12-31"

    def test_shares_at_with_legacy_timeline_dates(self):
        """legacy 20260110 与 dash 日期混用时,份额台阶按真实日期生效。"""
        from datetime import date
        from core.portfolio_returns import build_share_timeline
        f = {"code": "x", "shares": "2", "cost": "1", "created": "20260101",
             "history": [{"type": "buy", "date": "20260110", "shares": "1"},
                         {"type": "buy", "date": "2026-02-01", "shares": "1"}]}
        timeline = build_share_timeline(f)
        assert timeline.precision == "exact"
        assert timeline.shares_at(date(2026, 1, 15)) == 1, "legacy 20260110 的买入必须在 01-15 时已生效"

    def test_unparseable_timeline_date_degrades_not_crashes(self):
        """int 流水日期定位不了 → 份额时间线不可用(收益日历该基金按缺失、不按 0 或恒定份额)。"""
        from core.portfolio_returns import build_share_timeline
        f = {"code": "x", "shares": "2", "cost": "1", "created": "2026-01-01",
             "history": [{"type": "buy", "date": 20260110, "shares": "1"}]}
        timeline = build_share_timeline(f)
        assert timeline.precision == "unavailable"
        assert timeline.steps == ()

    def test_history_drawer_desc_keeps_illegal_last(self, env):
        """降序场景:非法日期必须仍沉底(reverse=True 会把沉底翻到最前)。"""
        from web.services import fund_service
        s = _store_with([{
            "code": "000011", "name": "非法沉底", "shares": "3", "cost": "1",
            "created": "2026-01-01",
            "history": [
                {"type": "buy", "date": "2026-99-99", "shares": "1", "nav": "1"},
                {"type": "buy", "date": "2026-06-15", "shares": "1", "nav": "1"},
                {"type": "buy", "date": "20260102", "shares": "1", "nav": "1"},
            ],
        }])
        dates = [h["date"] for h in
                 fund_service.get_fund_history_payload("000011", store=s)["history"]]
        assert dates == ["2026-06-15", "20260102", "2026-99-99"], \
            f"合法倒序 + 非法沉底,实际 {dates}"


# ════════════════════════════════════════════════════════════════════════════
# 4. partial 快照点:次日自动重算覆盖
# ════════════════════════════════════════════════════════════════════════════

class TestPortfolioHistoryDateFilter:
    def test_dirty_snapshot_dates_stay_on_disk_but_not_in_response(self, env):
        """历史接口仅投影规范日期；脏记录不打断合法点，也不改写原文件。"""
        from core.timeutil import today_bjt
        from web.services.api_service import get_portfolio_history_payload

        s = _store_with([])
        today = str(today_bjt())
        points = [
            {"date": {"bad": "day"}, "market_val": 99,
             "_earnings_persist_from": today},
            {"date": today, "market_val": 10, "total_cost": 8, "fund_count": 1},
            {"date": 20260720, "market_val": 88},
            {"date": "2026-7-20", "market_val": 77},
            ["bad", "row"],
        ]
        snap._save_history(points, s)
        before = s.history_file.read_bytes()

        assert [p["date"] for p in snap.get_portfolio_history(store=s)] == [today]
        payload = get_portfolio_history_payload(days=365, store=s)
        assert [p["date"] for p in payload["history"]] == [today]
        assert s.history_file.read_bytes() == before


class TestStalePartialRepair:
    """R20-P1#4 → R21-P1#6:重建走**真实** _build_daily_snapshots(codex:stub 成
    '一只持仓生成 fund_count=2' 的假构建器 = 没测真实缺口)。"""

    _DAY = "2026-07-20"

    @staticmethod
    def _two_fund_store():
        return _store_with([
            {"code": "000001", "name": "甲", "shares": "100", "cost": "1.0",
             "created": "2026-07-01"},
            {"code": "000002", "name": "乙", "shares": "100", "cost": "1.0",
             "created": "2026-07-01"},
        ])

    def _stale_point(self):
        return {"date": self._DAY, "market_val": 1.0, "total_cost": 200.0,
                "fund_count": 1, "pnl_rate": -99.0, "partial": True,
                "expected_fund_count": 2}

    @staticmethod
    def _navs_for(codes):
        """真实 _fetch_all_nav_and_ljjz 的返回形状:
        ({code: {date: dwjz}}, {code: ([dates],[ljjz])}, {code: ([dates],[dwjz])})"""
        d = TestStalePartialRepair._DAY
        all_nav = {c: {d: 1.5} for c in codes}
        all_ljjz = {c: ([d], [1.5]) for c in codes}
        all_dwjz = {c: ([d], [1.5]) for c in codes}
        return all_nav, all_ljjz, all_dwjz

    def test_stale_partial_is_rebuilt_next_day(self, env, monkeypatch):
        """两只都抓到净值 → 真实构建器产出 fund_count=2 → 验收通过,替换残缺点。"""
        from core.timeutil import today_bjt
        s = self._two_fund_store()
        snap._save_history([self._stale_point()], s)
        monkeypatch.setattr(snap, "_fetch_all_nav_and_ljjz",
                            lambda held: self._navs_for(["000001", "000002"]))
        snap._maybe_repair_stale_partials(s, snap._scope_of(s), str(today_bjt()))
        history = snap.get_portfolio_history(store=s)
        assert history[0]["fund_count"] == 2
        assert history[0]["market_val"] > 1.0
        assert "partial" not in history[0], "重算点必须替换残缺点"

    def test_dirty_partial_dates_do_not_block_valid_repair(self, env, monkeypatch):
        """脏日期在扫描和锁内应用均跳过；合法点仍修复，缺覆盖点仍残缺。"""
        from core.timeutil import today_bjt
        s = self._two_fund_store()
        dirty = [
            dict(self._stale_point(), date={"bad": "day"}),
            dict(self._stale_point(), date=20260720),
            dict(self._stale_point(), date="2026-7-20"),
        ]
        valid = self._stale_point()
        incomplete = dict(self._stale_point(), expected_fund_count=3)
        original = [dirty[0], valid, dirty[1], incomplete, dirty[2]]
        snap._save_history(original, s)
        monkeypatch.setattr(snap, "_fetch_all_nav_and_ljjz",
                            lambda held: self._navs_for(["000001", "000002"]))

        snap._maybe_repair_stale_partials(s, snap._scope_of(s), str(today_bjt()))

        stored = snap._load_history(s)
        assert stored[1]["fund_count"] == 2 and "partial" not in stored[1]
        for index in (0, 2, 3, 4):
            assert stored[index] == original[index]

    def test_stale_partial_repair_preserves_persisted_earnings_fact(self, env, monkeypatch):
        """重建展示字段不能覆盖已固化的官方收益与前向启用日。"""
        from core.timeutil import today_bjt
        s = self._two_fund_store()
        point = self._stale_point()
        point.update({"actual_daily_pnl": "12.34", "actual_pnl_basis": "official_ljjz_v1",
                      "_earnings_persist_from": self._DAY})
        snap._save_history([point], s)
        monkeypatch.setattr(snap, "_fetch_all_nav_and_ljjz",
                            lambda held: self._navs_for(["000001", "000002"]))
        snap._maybe_repair_stale_partials(s, snap._scope_of(s), str(today_bjt()))
        stored = snap._load_history(s)[0]
        assert stored["actual_daily_pnl"] == "12.34"
        assert stored["actual_pnl_basis"] == "official_ljjz_v1"
        assert stored["_earnings_persist_from"] == self._DAY

    def test_rebuild_keeps_invalid_persist_marker_for_diagnosis(self, env, monkeypatch):
        """脏启用标记不得被修复重写洗掉，随后仍须由收益固化守卫拦截。"""
        from core.timeutil import today_bjt
        s = self._two_fund_store()
        point = self._stale_point()
        point["_earnings_persist_from"] = {"bad": "marker"}
        snap._save_history([point], s)
        monkeypatch.setattr(snap, "_fetch_all_nav_and_ljjz",
                            lambda held: self._navs_for(["000001", "000002"]))
        snap._maybe_repair_stale_partials(s, snap._scope_of(s), str(today_bjt()))
        stored = snap._load_history(s)[0]
        assert stored["fund_count"] == 2 and "partial" not in stored
        assert stored["_earnings_persist_from"] == {"bad": "marker"}

    def test_incomplete_rebuild_keeps_partial(self, env, monkeypatch):
        """codex R21-P1#6 反例:只抓到一只净值 → 真实构建器静默产出 fund_count=1
        的子集点 —— 验收(覆盖数 < expected)必须拦下,残缺点保持 partial 待明日。"""
        from core.timeutil import today_bjt
        s = self._two_fund_store()
        snap._save_history([self._stale_point()], s)
        monkeypatch.setattr(snap, "_fetch_all_nav_and_ljjz",
                            lambda held: self._navs_for(["000001"]))    # 乙缺净值
        snap._maybe_repair_stale_partials(s, snap._scope_of(s), str(today_bjt()))
        history = snap.get_portfolio_history(store=s)
        assert history[0].get("partial") is True, \
            "仍不完整的重建点不得清除 partial(把残缺洗成完整)"
        assert history[0]["fund_count"] == 1, "残缺点应保持原样"

    def test_repair_failure_keeps_partial_and_retries_next_day(self, env, monkeypatch):
        from core.timeutil import today_bjt
        s = _store_with([{"code": "000001", "name": "甲", "shares": "100",
                          "cost": "1.0", "created": "2026-01-01"}])
        today = str(today_bjt())
        stale_point = {"date": "2026-07-20", "market_val": 1.0, "total_cost": 100.0,
                       "fund_count": 1, "pnl_rate": None, "partial": True}
        snap._save_history([stale_point], s)
        monkeypatch.setattr(snap, "_fetch_all_nav_and_ljjz", lambda held: ({}, {}, {}))
        snap._maybe_repair_stale_partials(s, snap._scope_of(s), today)   # 抓取失败,不炸
        history = snap.get_portfolio_history(store=s)
        assert history[0].get("partial") is True, "修不动就保持残缺标记(明日再试)"
        assert snap._PARTIAL_REPAIR_ATTEMPT[snap._scope_of(s)] == today, \
            "当天已尝试过,不再反复抓取"

    def test_record_daily_snapshot_triggers_repair_even_when_today_done(self, env, monkeypatch):
        from core.timeutil import today_bjt
        s = _store_with([{"code": "000001", "name": "甲", "shares": "100",
                          "cost": "1.0", "created": "2026-01-01"}])
        today = str(today_bjt())
        snap._LAST_SNAP_DATE[snap._scope_of(s)] = today    # 今日已完成
        called = {"n": 0}
        monkeypatch.setattr(snap, "_maybe_repair_stale_partials",
                            lambda *a, **kw: called.__setitem__("n", called["n"] + 1))
        snap.record_daily_snapshot({"fund_list": [], "results": []}, store=s)
        assert called["n"] == 1, "今日完成标记不得挡住昨日残缺点的修复"


# ════════════════════════════════════════════════════════════════════════════
# 5. DirtyDecimal 并发 token
# ════════════════════════════════════════════════════════════════════════════

class TestDirtyZeroToken:
    def test_dirty_zero_and_legit_zero_have_distinct_tokens(self):
        from core.user_cache_guard import _freeze
        assert _freeze(DirtyDecimal("0")) != _freeze(Decimal("0")), \
            "显式把非法值修成 0 时 token 必须变化,否则陈旧 writer 看不见修复"
        assert _freeze(Decimal("0")) == _freeze(Decimal("0"))
        assert _freeze(DirtyDecimal("0")) == _freeze(DirtyDecimal("0"))


# ════════════════════════════════════════════════════════════════════════════
# R21:消费链补漏
# ════════════════════════════════════════════════════════════════════════════

class TestR21ConsumerGaps:
    def test_collect_buy_dates_fails_closed_on_any_invalid_date(self, env):
        """R21-P1#3:非法日期事件**不能删掉了事** —— 覆盖率分母只数剩下的事件,
        一笔非法 + 一笔合法会被判 100% 覆盖、拿子集加权;全非法还会掉进 created
        兜底编造基线。任一事件读不出 → 整只返回 [](退成本法)。"""
        from web.fund_ops import _collect_buy_dates
        base = {"code": "000012", "name": "x", "shares": "2", "cost": "1",
                "created": "2026-01-01"}
        mixed = dict(base, history=[
            {"type": "buy", "date": {"y": 2026}, "shares": "1"},
            {"type": "buy", "date": "2026-01-02", "shares": "1"},
        ])
        assert _collect_buy_dates(mixed) == [], \
            "混入非法日期必须整体退成本法,不得拿合法子集当全量加权"
        all_bad = dict(base, history=[
            {"type": "buy", "date": "2026-99-99", "shares": "1"},
        ])
        assert _collect_buy_dates(all_bad) == [], \
            "全非法不得回退 created+当前总份额编造基线"
        bad_created = dict(base, created=20260101)
        assert _collect_buy_dates(bad_created) == [], \
            "created 有值但读不出:不编造单笔建仓基线"
        bad_pending = dict(base, history=[
            {"type": "buy", "date": "2026-01-02", "shares": "1"}],
            pending_sells=[{"sell_date": 20260103, "sell_shares": "1"}])
        assert _collect_buy_dates(bad_pending) == [], \
            "pending 卖出日期读不出 → 清仓点裁剪不可靠,同退成本法"
        # 反向保护:全合法照常收集
        ok = dict(base, history=[{"type": "buy", "date": "20260102", "shares": "1"}])
        assert _collect_buy_dates(ok) == [("2026-01-02", Decimal("1"))]

    def test_fingerprint_and_snapshot_survive_dict_created(self, env):
        """R21-P1#4:_funds_fingerprint 挂在真实 monitor 尾部且无异常隔离,
        dict/list created 直接 unhashable TypeError → /api/dashboard 500。"""
        row = {"code": "000013", "name": "脏建仓日", "shares": "100", "cost": "1.0",
               "created": {"y": 2026}}
        s = _store_with([row])
        view = snap._load_funds_for(s)
        fp = snap._funds_fingerprint(view)               # 不抛
        assert fp == snap._funds_fingerprint(snap._load_funds_for(s)), \
            "两次同源指纹必须相等,否则今日快照永远静默写不进去"
        monitor_data = {"fund_list": view, "results": [
            {"code": "000013", "name": "脏建仓日", "shares": 100, "cost": 100.0,
             "market_val": 150.0}]}
        snap.record_daily_snapshot(monitor_data, store=s)   # 真实链不炸
        assert snap.get_portfolio_history(store=s), "快照应写入成功"

    def test_done_snapshot_is_redone_when_official_grouping_changes(self, env):
        """v1.16.0 复审 B:今日点已完成之后,正式资料把一只基金的市场归属改了(持仓文件一个字没变)——
        完成标记随之失效,今日点按新分组重写;此前会一直留在旧桶,与列表分组对不上。"""
        import json

        from core.valuation import market_facts, profile
        from web.fund_ops import resolve_market_group

        grid = "广发恒生A股电网设备ETF发起式联接C"
        s = _store_with([{"code": "028663", "name": grid, "shares": "100", "cost": "1.0", "created": "2026-01-01"}])

        def today_buckets():
            snap.record_daily_snapshot({"fund_list": snap._load_funds_for(s), "results": [
                {"code": "028663", "name": grid, "shares": 100, "cost": 100.0, "market_val": 150.0}]}, store=s)
            return snap._load_history(s)[-1]["by_market"]

        market_facts._reset_cache()
        try:
            assert today_buckets() == {"海外": 150.0}
            assert today_buckets() == {"海外": 150.0}, "没有变化:完成标记照常早退"
            (env / "valuation_profile.json").write_text(json.dumps({
                "schema": 1, "updated_at": "2026-11-17T00:00:00Z", "rules": profile.RULES_VERSION, "funds": {"028663": {
                    "name": "028663", "fetched_at": "", "allocation_fetched_at": "", "classified_on": "",
                    "facts": {"ftype": "指数型-股票", "index_name": "恒生A股电网设备指数", "holdings": {"stocks": []}},
                    "result": {"decision": profile.DECISION_PENDING, "dims": {}}}},
            }), encoding="utf-8")
            market_facts._reset_cache()
            assert resolve_market_group(grid, None, "028663") == "A股"
            assert today_buckets() == {"A股": 150.0}, "与列表分组一致"
        finally:
            market_facts._reset_cache()

    GRID = "广发恒生A股电网设备ETF发起式联接C"

    @staticmethod
    def _write_grid_profile(directory):
        import json

        from core.valuation import profile
        (directory / "valuation_profile.json").write_text(json.dumps({
            "schema": 1, "updated_at": "2026-11-17T00:00:00Z", "rules": profile.RULES_VERSION, "funds": {"028663": {
                "name": "028663", "fetched_at": "", "allocation_fetched_at": "", "classified_on": "",
                "facts": {"ftype": "指数型-股票", "index_name": "恒生A股电网设备指数", "holdings": {"stocks": []}},
                "result": {"decision": profile.DECISION_PENDING, "dims": {}}}},
        }), encoding="utf-8")

    def _grid_round(self, store):
        """跑一轮当日快照;返回 (今日点的分桶 | None, 是否已置完成标记)。"""
        snap.record_daily_snapshot({"fund_list": snap._load_funds_for(store), "results": [
            {"code": "028663", "name": self.GRID, "shares": 100, "cost": 100.0, "market_val": 150.0}]}, store=store)
        history = snap._load_history(store)
        done = isinstance(snap._LAST_SNAP_DATE.get(snap._scope_of(store)), tuple)
        return (history[-1]["by_market"] if history else None), done

    def test_snapshot_is_not_marked_done_when_the_evidence_read_failed_then_recovered(self, env, monkeypatch):
        """v1.16.0 复审 B 第二轮:算分桶时正式资料一时读不出来(按名称分成海外),紧接着算指纹时又读到了(A股)。
        分桶与指纹必须出自同一份资料;写入前按此刻的资料核对不上 → 本轮不写、不置完成标记,下一轮重算。"""
        from pathlib import Path

        from core.valuation import market_facts

        s = _store_with([{"code": "028663", "name": self.GRID, "shares": "100", "cost": "1.0", "created": "2026-01-01"}])
        self._write_grid_profile(env)
        real, state = Path.read_bytes, {"left": 1, "attempts": 0}

        def flaky(self_path):
            if self_path.name == "valuation_profile.json":
                state["attempts"] += 1
                if state["left"] > 0:
                    state["left"] -= 1
                    raise OSError("temporary I/O failure")
            return real(self_path)

        monkeypatch.setattr(Path, "read_bytes", flaky)
        market_facts._reset_cache()
        try:
            assert self._grid_round(s) == (None, False), "旧分桶不落盘,也不标完成"
            assert state["attempts"] >= 2, "第一次读失败、核对时又读到了"
            assert self._grid_round(s) == ({"A股": 150.0}, True), "下一轮按读到的资料写对"
        finally:
            market_facts._reset_cache()

    def test_snapshot_is_not_marked_done_when_the_evidence_changes_mid_round(self, env, monkeypatch):
        """同一窗口的另一种来法:分桶算完、指纹还没核对之前,正式资料被带外更新。"""
        import web.fund_ops as fund_ops
        from core.valuation import market_facts

        s = _store_with([{"code": "028663", "name": self.GRID, "shares": "100", "cost": "1.0", "created": "2026-01-01"}])
        real, updated = fund_ops.build_positions_payload, []

        def profile_is_refreshed_meanwhile(*args, **kwargs):
            if not updated:
                updated.append(True)
                self._write_grid_profile(env)
            return real(*args, **kwargs)

        monkeypatch.setattr(fund_ops, "build_positions_payload", profile_is_refreshed_meanwhile)
        market_facts._reset_cache()
        try:
            assert self._grid_round(s) == (None, False)
            assert updated
            assert self._grid_round(s) == ({"A股": 150.0}, True)
        finally:
            market_facts._reset_cache()

    def test_snapshot_bucket_and_marker_share_one_evidence_read(self, env, monkeypatch):
        """资料一直读不出来:分桶与指纹都按名称(同一份「没有证据」),照常写入并标完成;
        之后读到了,指纹对不上 → 标记失效,今日点按官方证据重写。"""
        from pathlib import Path

        from core.valuation import market_facts

        s = _store_with([{"code": "028663", "name": self.GRID, "shares": "100", "cost": "1.0", "created": "2026-01-01"}])
        self._write_grid_profile(env)
        real, broken = Path.read_bytes, [True]

        def flaky(self_path):
            if self_path.name == "valuation_profile.json" and broken[0]:
                raise OSError("disk trouble")
            return real(self_path)

        monkeypatch.setattr(Path, "read_bytes", flaky)
        market_facts._reset_cache()
        try:
            assert self._grid_round(s) == ({"海外": 150.0}, True)
            broken[0] = False
            assert self._grid_round(s) == ({"A股": 150.0}, True)
        finally:
            market_facts._reset_cache()

    def test_history_payload_dates_are_always_str(self, env):
        """R21-P1#5:前端契约 date: string,fmtDate 返回值直接当 React child ——
        dict/int 原样透出会把整个详情抽屉打挂(SSR 实测 Objects are not valid)。"""
        from web.services import fund_service
        s = _store_with([{
            "code": "000014", "name": "脏日期行", "shares": "3", "cost": "1",
            "created": "2026-01-01",
            "history": [
                {"type": "buy", "date": {"y": 2026}, "shares": "1", "nav": "1"},
                {"type": "buy", "date": 20260102, "shares": "1", "nav": "1"},
                {"type": "buy", "date": "2026-06-15", "shares": "1", "nav": "1"},
            ],
        }])
        payload = fund_service.get_fund_history_payload("000014", store=s)
        for h in payload["history"]:
            assert isinstance(h["date"], str), f"date 必须是 str,实际 {h['date']!r}"
        # 合法的排前面,非法 repr 沉底
        assert payload["history"][0]["date"] == "2026-06-15"

    def test_history_payload_does_not_mutate_memory_view(self, env):
        """归一化必须写时复制 —— load_funds 有 2s 内存缓存,mutate 会污染共享行。"""
        from web.services import fund_service
        s = _store_with([{
            "code": "000015", "name": "x", "shares": "1", "cost": "1",
            "created": "2026-01-01",
            "history": [{"type": "buy", "date": 20260102, "shares": "1", "nav": "1"}],
        }])
        fund_list = s.load_funds()
        fund_service.get_fund_history_payload("000015", store=s)
        assert fund_list[0]["history"][0]["date"] == 20260102, \
            "内存视图的原始行不得被展示层归一化改写"
