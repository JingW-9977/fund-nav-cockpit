"""v1.9.23 R4:删除清理 user_cache + 陈旧 writer 守门(core/user_cache_guard.py)。

覆盖三块:
  1. 完整状态 token 的 deep-freeze 语义(类型标签 / Decimal 归一 / fail-closed);
  2. 两条 writer 路径(monitor 尾部整体覆盖、fund_ops LJJZ 预取)在「读旧视图 → 网络 IO →
     整体覆盖」窗口期内被并发改动时必须放弃写入,且**自身**的 pending 结算不被误拦;
  3. 删除(单删 / 批删)清 user_cache、清理失败的返回语义 + 限频 warning。
     (原第 6 组「health 暴露」随 v1.12.62 删除 /api/health/data 移除。)

全部用例隔离 DATA_DIR / CACHE_FILE / FUNDS_FILE 到 tmp_path,绝不碰真实 data/。
"""
import logging
from decimal import Decimal

import pytest

from core import config, user_cache_guard as guard
from core.user_store import UserStore
from web.services.api_service import funds_revision_of

# monitor 写 intraday_pnl_snapshot 时 date 一律取 today_bjt(),不读 row 的 date,
# 所以断言必须现算今天,不能写死日期(否则用例明天就红)。
TODAY_ROW = {"est_rate": 1.5, "est_nav": "1.2345",
             "est_source": "实时", "est_time": "15:00", "daily_est_pnl": "12.34"}
OLD_SNAPSHOT = {"date": "20260609", "est_rate": 9.9, "est_nav": "9.9999",
                "est_source": "实时", "est_time": "15:00", "daily_est_pnl": "999.99"}


def _today_ymd():
    from core.timeutil import today_bjt
    return today_bjt().strftime("%Y%m%d")


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "FUNDS_FILE", tmp_path / "funds.json")
    monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "quant_engine_cache.json")
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    from web import cache_state
    cache_state.READ_CACHE.clear()
    cache_state.MONITOR_RESULT_CACHE.clear()
    guard.reset_stats()          # 计数是进程内模块级状态,用例间必须清场
    yield tmp_path
    guard.reset_stats()


def _fund(code, shares="100", cost="1.0000", history=None, **extra):
    item = {"code": code, "name": f"基金{code}", "shares": shares, "cost": cost,
            "total_cost": Decimal(str(shares)) * Decimal(str(cost)),
            "created": "2026-01-05"}
    item["history"] = history if history is not None else [
        {"type": "buy", "date": "2026-01-05", "shares": shares, "nav": "1.0000"},
    ]
    item.update(extra)
    return item


def _seed(store, funds, user_map=None):
    """把持仓写进权威 funds.json,并落一份 user_cache;返回 load_funds() 的 fresh 视图。"""
    with store.lock:
        store.save_funds(funds)
        store.save_user_cache(user_map or {})
    return store.load_funds()


# ══ 1. token deep-freeze 语义 ══════════════════════════════════════════════


class TestFundStateToken:
    def test_decimal_trailing_zero_and_key_order_are_same_state(self):
        """Decimal("100") == Decimal("100.00") 为 True → 磁盘往返的尾随零不是状态变化;
        dict 按 key 排序冻结 → 键序不同不是状态变化。"""
        a = guard.fund_state_token([{"code": "A", "shares": Decimal("100")}])
        b = guard.fund_state_token([{"shares": Decimal("100.00"), "code": "A"}])
        assert a == b

    def test_float_and_decimal_same_value_are_same(self):
        """Decimal("0.1") == 0.1 为 False → float 必须经 str() 归一成 Decimal。"""
        assert guard.fund_state_token([0.1]) == guard.fund_state_token([Decimal("0.1")])

    def test_int_float_decimal_one_are_same(self):
        assert (guard.fund_state_token([1])
                == guard.fund_state_token([1.0])
                == guard.fund_state_token([Decimal("1")]))

    def test_bool_is_isolated_from_numbers(self):
        """True == Decimal("1") 为 True → bool 必须带类型标签隔离。"""
        assert guard.fund_state_token([True]) != guard.fund_state_token([1])
        assert guard.fund_state_token([True]) != guard.fund_state_token([Decimal("1")])
        assert guard.fund_state_token([False]) != guard.fund_state_token([0])

    def test_true_and_false_differ(self):
        """core.money.D(True) 与 D(False) 都是 Decimal("0") —— 这正是 bool 必须
        「保留原值」而不是「加标签再过 D()」的原因。"""
        assert guard.fund_state_token([True]) != guard.fund_state_token([False])

    def test_numeric_string_is_not_numeric(self):
        assert guard.fund_state_token(["0.1"]) != guard.fund_state_token([0.1])
        assert guard.fund_state_token(["100"]) != guard.fund_state_token([100])

    def test_none_is_distinct_from_zero_and_empty_string(self):
        assert guard.fund_state_token([None]) != guard.fund_state_token([0])
        assert guard.fund_state_token([None]) != guard.fund_state_token([""])

    def test_list_order_matters(self):
        assert guard.fund_state_token([1, 2]) != guard.fund_state_token([2, 1])

    def test_history_changes_move_the_token(self):
        """★ 窄指纹(code, shares, cost)覆盖不到的字段级变化必须被 token 捕获。"""
        base = _fund("005827")
        # 日期变
        t0 = guard.fund_state_token([base])
        t1 = guard.fund_state_token([_fund("005827", history=[
            {"type": "buy", "date": "2026-01-06", "shares": "100", "nav": "1.0000"}])])
        assert t0 != t1
        # 类型变
        t2 = guard.fund_state_token([_fund("005827", history=[
            {"type": "sell", "date": "2026-01-05", "shares": "100", "nav": "1.0000"}])])
        assert t0 != t2
        # 份额拆成两笔:总份额 / cost 不变,窄指纹纹丝不动,token 必须变
        t3 = guard.fund_state_token([_fund("005827", history=[
            {"type": "buy", "date": "2026-01-05", "shares": "60", "nav": "1.0000"},
            {"type": "buy", "date": "2026-01-05", "shares": "40", "nav": "1.0000"}])])
        assert t0 != t3

    def test_created_change_moves_the_token(self):
        assert (guard.fund_state_token([_fund("005827")])
                != guard.fund_state_token([_fund("005827", created="2026-02-01")]))

    def test_narrow_fingerprint_would_miss_what_token_catches(self):
        """对照实证:web.services.monitor_service._fund_list_key(问「结果能否复用」)
        对 history 拆分不敏感;core 的 token(问「视图是否过期」)敏感。两者不同契约,
        故意各自独立,不是双真源。"""
        from web.services.monitor_service import _fund_list_key
        a = [_fund("005827", history=[{"type": "buy", "date": "2026-01-05", "shares": "100"}])]
        b = [_fund("005827", history=[{"type": "buy", "date": "2026-01-05", "shares": "60"},
                                      {"type": "buy", "date": "2026-01-05", "shares": "40"}])]
        assert _fund_list_key(a) == _fund_list_key(b)
        assert guard.fund_state_token(a) != guard.fund_state_token(b)

    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"),
                                     Decimal("NaN"), Decimal("Infinity")])
    def test_non_finite_is_fail_closed(self, bad):
        """NaN/Inf 绝不能像 D() 那样静默变成合法零 —— 必须抛,让 writer fail-closed。"""
        with pytest.raises(guard.FundStateTokenError):
            guard.fund_state_token([{"shares": bad}])

    def test_unknown_runtime_type_is_fail_closed(self):
        with pytest.raises(guard.FundStateTokenError):
            guard.fund_state_token([{"shares": {1, 2}}])
        with pytest.raises(guard.FundStateTokenError):
            guard.fund_state_token([{"shares": object()}])

    def test_non_str_dict_key_is_fail_closed(self):
        with pytest.raises(guard.FundStateTokenError):
            guard.fund_state_token([{1: "x"}])

    def test_non_list_input_is_fail_closed(self):
        with pytest.raises(guard.FundStateTokenError):
            guard.fund_state_token({"code": "A"})

    def test_deep_nesting_is_fail_closed_not_recursion_error(self):
        deep = cur = {}
        for _ in range(guard._MAX_DEPTH + 5):
            cur["x"] = {}
            cur = cur["x"]
        with pytest.raises(guard.FundStateTokenError):
            guard.fund_state_token([deep])

    def test_capture_records_token_error_and_returns_sentinel(self, env, caplog):
        # 坏值必须挂在**能通过 sanitizer 投影的合法行**上:capture 走投影版 token,
        # 没 code 的行会先被投影剔除(它进不了任何业务视图),就不再是 fail-closed 场景。
        with caplog.at_level(logging.WARNING):
            out = guard.capture_fund_state_token(
                [_fund("005827", shares=float("nan"))],
                scope="alice", writer=guard.WRITER_MONITOR)
        assert out is guard.TOKEN_UNAVAILABLE
        stats = guard.stats_snapshot("alice")[guard.WRITER_MONITOR]
        assert stats["reasons"][guard.REASON_TOKEN_ERROR]["total"] == 1
        assert stats["last_reason"] == guard.REASON_TOKEN_ERROR
        assert any("token 构造失败" in r.getMessage() for r in caplog.records)


# ══ 1b. 投影对齐(v1.9.23 R5 codex 第一轮 P1#1)═════════════════════════════
#
# writer 手上的 fund_list 是 core.fund_sanitizer 的**净化视图**,守门锁内重读的是**磁盘
# 原始视图**。改动前两侧投影不同:盘上只要有一条脏行(缺 name 兜底 / 非法行过滤),
# token 就恒不等 → 每轮 stale_state_skip → intraday_pnl_snapshot 与 buy_ljjz **永久**
# 写不进去,health 还会把原因误报成「并发持仓变化」。现在两侧共用
# guard.projected_fund_state_token。


def _nameless(code, **kw):
    """磁盘上真实出现过的脏行:有 code、没 name(sanitizer 兜底成 code,绝不跳过)。"""
    item = _fund(code, **kw)
    item.pop("name")
    return item


class TestProjectedTokenAlignment:
    def test_raw_disk_and_sanitized_view_agree(self):
        """★ 根因锁:同一份脏数据,磁盘原始视图与净化视图必须算出**同一个** token。"""
        from core.fund_sanitizer import sanitize_fund_list
        raw = ["我是脏数据", _fund("005827"), _nameless("009860"), {"name": "无 code 的行"}]
        view = sanitize_fund_list(raw, consumer="monitor", scope="alice")
        assert guard.projected_fund_state_token(raw) == guard.projected_fund_state_token(view)

    def test_projection_is_idempotent(self):
        """幂等 → 两侧各投影一次即可对齐,与调用方是否已净化无关。"""
        from core.fund_sanitizer import project_fund_list
        raw = ["我是脏数据", _fund("005827"), _nameless("009860")]
        assert (guard.projected_fund_state_token(raw)
                == guard.projected_fund_state_token(project_fund_list(raw)))

    def test_real_name_fix_still_moves_the_token(self):
        """★ 反向不许放松:「缺 name 兜底成 code」是投影的确定性变换,
        「用户把 name 真填成 科技 ETF」是真实状态变化 —— 后者必须让 token 变。"""
        assert (guard.projected_fund_state_token([_nameless("009860")])
                != guard.projected_fund_state_token([_fund("009860")]))

    def test_position_fields_still_move_the_token_under_dirt(self):
        """脏行共存时,shares / history / created 的变化照样要被 token 捕获。"""
        dirt = ["我是脏数据"]
        base = [*dirt, _nameless("005827")]
        assert (guard.projected_fund_state_token(base)
                != guard.projected_fund_state_token([*dirt, _nameless("005827", shares="200")]))
        assert (guard.projected_fund_state_token(base)
                != guard.projected_fund_state_token(
                    [*dirt, _nameless("005827", created="2026-02-01")]))
        assert (guard.projected_fund_state_token(base)
                != guard.projected_fund_state_token([*dirt, _nameless("005827", history=[
                    {"type": "buy", "date": "2026-01-05", "shares": "60", "nav": "1.0000"},
                    {"type": "buy", "date": "2026-01-05", "shares": "40", "nav": "1.0000"}])]))

    def test_added_or_removed_fund_still_moves_the_token_under_dirt(self):
        dirt = ["我是脏数据", {"name": "无 code 的行"}]
        assert (guard.projected_fund_state_token([*dirt, _fund("005827")])
                != guard.projected_fund_state_token(
                    [*dirt, _fund("005827"), _fund("009860")]))

    def test_non_list_is_still_fail_closed(self):
        """整份损坏不许走投影的「空视图」降级 —— 那等于允许在损坏态上整体覆盖。"""
        with pytest.raises(guard.FundStateTokenError):
            guard.projected_fund_state_token({"code": "A"})

    def test_bad_value_on_a_valid_row_is_still_fail_closed(self):
        """投影只剔除进不了业务视图的行;合法行里的 NaN 仍必须 fail-closed。"""
        with pytest.raises(guard.FundStateTokenError):
            guard.projected_fund_state_token([_fund("005827", shares=float("nan"))])


# ══ 2. monitor writer 路径 ═════════════════════════════════════════════════


def _harness(pause=None):
    """把 run_monitor 的网络/估值全部拍死,只留「读 user_cache → (pause) → 守门整体覆盖」骨架。

    pause:模拟「已读旧缓存、尚未保存」的窗口 —— 在原本做网络 IO 的位置回调,
    让用例在此刻做并发改动(删基金 / 加减仓 invalidate)。
    """
    from core.engine.monitor import LiveMonitorEngine
    eng = LiveMonitorEngine()

    def fake_fetch(fund_list, cache):
        if pause is not None:
            pause()
        return {}

    def fake_estimate(item, cache, prices, bond_avg, max_date, keys, fx_rates=None):
        return {"code": item["code"], "is_today_real": True, **TODAY_ROW}

    eng._init_strategies = lambda fund_list, cache: None
    eng._maybe_refresh_anchors = lambda fund_list: None
    eng._fetch_all_data = fake_fetch
    eng._prefetch_settle_navs = lambda fund_list, cache: {}
    eng._compute_market_times = lambda prices: {}
    eng._compute_bond_averages = lambda codes, cache: {}
    eng._portfolio_needs_fx = lambda fund_list, cache: False
    eng._shadow_needs_fx = lambda: False
    eng._holding_shadow_needs_fx = lambda: False
    eng._estimate_fund = fake_estimate
    eng.compute_summary = lambda results: {"total_est_pnl": Decimal("0")}
    eng.decorate_contribution = lambda results, total: None
    return eng


class TestMonitorWriterGuard:
    def test_evidence_sidecar_flush_runs_after_cache_lock_release(self, env, monkeypatch):
        """0B 只在大锁内组装内存值；独立文件事务必须离开 CACHE_LOCK 后执行。"""
        from core.engine import monitor as monitor_module

        s = UserStore("alice")
        fund_list = _seed(s, [_fund("005827")])
        eng = _harness()
        original_estimate = eng._estimate_fund

        def estimate_with_evidence(*args, **kwargs):
            row = original_estimate(*args, **kwargs)
            eng._cycle_replay_observations.append(("005827", {"probe": True}))
            return row

        ownership = []

        def fake_flush(observations, official_rates, **kwargs):
            ownership.append(monitor_module.CACHE_LOCK._is_owned())  # noqa: SLF001
            assert observations == [("005827", {"probe": True})]
            assert isinstance(official_rates, dict)
            return {"observed": 1, "paired": 0, "written": True}

        eng._estimate_fund = estimate_with_evidence
        monkeypatch.setattr(monitor_module.evidence_ledger, "flush_observations", fake_flush)
        eng.run_monitor(fund_list, store=s)
        assert ownership == [False]

    def test_baseline_saves_when_nothing_changed(self, env):
        """正对照:无并发改动时守门必须放行,否则 intraday_pnl_snapshot 永不更新
        (v1.5.0「官方净值公布后仍显示盘中预估」会静默失效)。"""
        s = UserStore("alice")
        fund_list = _seed(s, [_fund("005827")], {"005827": {"intraday_pnl_snapshot": OLD_SNAPSHOT}})
        _harness().run_monitor(fund_list, store=s)
        snap = s.load_user_cache()["005827"]["intraday_pnl_snapshot"]
        assert snap["date"] == _today_ymd() and snap["est_rate"] == TODAY_ROW["est_rate"]
        stats = guard.stats_snapshot("alice")[guard.WRITER_MONITOR]
        assert stats["last_success_ts"] is not None
        assert stats["consecutive_failures"] == 0

    def test_single_delete_is_not_resurrected(self, env):
        from web.services.fund_service import delete_fund_entry
        s = UserStore("alice")
        fund_list = _seed(s, [_fund("005827"), _fund("009860")], {
            "005827": {"intraday_pnl_snapshot": OLD_SNAPSHOT},
            "009860": {"intraday_pnl_snapshot": OLD_SNAPSHOT},
        })
        _harness(pause=lambda: delete_fund_entry("005827", store=s)).run_monitor(fund_list, store=s)
        assert "005827" not in s.load_user_cache()          # 在途 writer 没写回来
        stats = guard.stats_snapshot("alice")[guard.WRITER_MONITOR]
        assert stats["reasons"][guard.REASON_STALE_STATE]["total"] == 1
        assert stats["last_reason"] == guard.REASON_STALE_STATE

    def test_batch_delete_is_not_resurrected(self, env):
        from web.services.fund_service import batch_delete_funds_entry
        s = UserStore("alice")
        fund_list = _seed(s, [_fund("005827"), _fund("009860"), _fund("110022")], {
            c: {"intraday_pnl_snapshot": OLD_SNAPSHOT} for c in ("005827", "009860", "110022")
        })

        def pause():
            r = batch_delete_funds_entry(["005827", "009860"], store=s, expected_revision=funds_revision_of(s))
            assert r["ok"] and r["succeeded_count"] == 2

        _harness(pause=pause).run_monitor(fund_list, store=s)
        remaining = s.load_user_cache()
        assert "005827" not in remaining and "009860" not in remaining
        assert "110022" in remaining

    def test_position_change_invalidate_is_not_resurrected(self, env):
        """★ 按 code 过滤挡不住的那一类:code 还在,但 invalidate_intraday_pnl_snapshot
        刚删掉的旧快照被整体覆盖写回来 → /api/portfolio 会按变动前份额展示今日预估收益。"""
        from web.fund_ops import invalidate_intraday_pnl_snapshot
        s = UserStore("alice")
        fund_list = _seed(s, [_fund("005827")], {"005827": {"intraday_pnl_snapshot": OLD_SNAPSHOT}})

        def pause():  # 等价于 buy_fund_entry / sell_fund_entry 的两步:改份额 + 清快照
            with s.lock:
                fl = s.load_funds()
                fl[0]["shares"] = Decimal("200")
                s.save_funds(fl)
            invalidate_intraday_pnl_snapshot("005827", store=s)

        _harness(pause=pause).run_monitor(fund_list, store=s)
        assert "intraday_pnl_snapshot" not in s.load_user_cache().get("005827", {})
        stats = guard.stats_snapshot("alice")[guard.WRITER_MONITOR]
        assert stats["reasons"][guard.REASON_STALE_STATE]["total"] == 1

    def test_history_only_change_is_caught(self, env):
        """总份额 / 成本不变、只动 history 一条 —— 窄指纹看不见,完整状态 token 必须拦住。"""
        s = UserStore("alice")
        fund_list = _seed(s, [_fund("005827")], {"005827": {"intraday_pnl_snapshot": OLD_SNAPSHOT}})

        def pause():
            with s.lock:
                fl = s.load_funds()
                fl[0]["history"] = [
                    {"type": "buy", "date": "2026-01-05", "shares": Decimal("60"), "nav": Decimal("1.0000")},
                    {"type": "buy", "date": "2026-01-05", "shares": Decimal("40"), "nav": Decimal("1.0000")},
                ]
                s.save_funds(fl)

        _harness(pause=pause).run_monitor(fund_list, store=s)
        # 放弃整轮写入 → user_cache 停在旧值(下一轮用新视图重算,自愈)
        assert s.load_user_cache()["005827"]["intraday_pnl_snapshot"]["date"] == OLD_SNAPSHOT["date"]
        assert guard.stats_snapshot("alice")[guard.WRITER_MONITOR][
            "reasons"][guard.REASON_STALE_STATE]["total"] == 1

    def test_own_pending_settlement_is_not_blocked(self, env):
        """★ 自身结算会合法改写 funds.json;token 必须取在结算**之后**,
        否则 monitor 把自己的更新误判成并发变化 → 永远放弃写入。"""
        from core.timeutil import today_bjt
        from datetime import timedelta
        yday = (today_bjt() - timedelta(days=1)).strftime("%Y-%m-%d")
        yday_digits = yday.replace("-", "")
        s = UserStore("alice")
        pending = _fund("005827", shares="50", history=[
            {"type": "buy", "date": "2026-01-05", "shares": "100", "nav": "1.0000"}])
        pending["pending_sells"] = [{
            "sell_shares": "50", "old_shares": "100", "old_cost": "1.0000",
            "sell_date": yday, "submitted_at": f"{yday}T15:00:00", "is_clear": False,
            "fee_rate": "0",
        }]
        fund_list = _seed(s, [pending], {"005827": {"intraday_pnl_snapshot": OLD_SNAPSHOT}})
        with config.CACHE_LOCK:
            cache = config.load_cache()
            cache["005827"] = {"actual": {"date": yday_digits, "nav": "1.2000",
                                          "base_nav": "1.1000", "base_date": "", "rate": 0.5}}
            config.save_cache(cache)

        _, _, settled_msgs, _ = _harness().run_monitor(fund_list, store=s)

        assert settled_msgs, "前置条件:本用例必须真的结算掉一笔 pending"
        on_disk = s.load_funds()[0]
        assert "pending_sells" not in on_disk
        assert any(h.get("type") == "sell" for h in on_disk["history"])
        # 结算后 token 与磁盘一致 → 守门放行,快照正常刷新
        snap = s.load_user_cache()["005827"]["intraday_pnl_snapshot"]
        assert snap["date"] == _today_ymd() and snap["est_rate"] == TODAY_ROW["est_rate"]
        stats = guard.stats_snapshot("alice")[guard.WRITER_MONITOR]
        assert stats["reasons"][guard.REASON_STALE_STATE]["total"] == 0
        assert stats["last_success_ts"] is not None

    def test_preexisting_orphan_is_pruned_on_successful_save(self, env):

        s = UserStore("alice")
        fund_list = _seed(s, [_fund("005827")], {
            "005827": {"intraday_pnl_snapshot": OLD_SNAPSHOT},
            "666666": {"intraday_pnl_snapshot": OLD_SNAPSHOT},   # funds.json 里已没有
        })
        _harness().run_monitor(fund_list, store=s)
        assert set(s.load_user_cache()) == {"005827"}

    def test_global_error_tables_still_persist_when_guard_skips(self, env):
        """放弃的只是 user_cache 那一次写:全局 cache 在 _save_cache_scrubbed 已先落盘。"""
        from web.services.fund_service import delete_fund_entry
        s = UserStore("alice")
        fund_list = _seed(s, [_fund("005827"), _fund("009860")], {})
        eng = _harness(pause=lambda: delete_fund_entry("005827", store=s))
        real_estimate = eng._estimate_fund

        def estimate_and_mark(item, cache, *a, **kw):
            cache.setdefault(item["code"], {})["error_offset"] = 0.42
            return real_estimate(item, cache, *a, **kw)

        eng._estimate_fund = estimate_and_mark
        eng.run_monitor(fund_list, store=s)
        on_disk = config.read_cache_at(config.CACHE_FILE)
        assert on_disk["009860"]["error_offset"] == 0.42


# ══ 3. LJJZ prefetch writer 路径(第二条,不可用 monitor 用例代替)══════════


class TestOwnedFieldMerge:
    """v1.12.58 Review R1 P1:funds 没变、token 一致时，两条 writer 也不能用开头读到的旧视图冲掉对方字段。"""

    DIV = {"from": "2026-01-05", "to": "2026-10-28", "full": False,
           "events": [["2026-03-02", "cash", "0.1"]]}
    MAP = {"2026-01-05": {"ljjz": "1.55", "dwjz": "1.50"}}

    def test_owned_fields_partition_private_fields(self):
        from core.user_store import USER_PRIVATE_CACHE_FIELDS
        owned = [name for fields in guard.WRITER_OWNED_FIELDS.values() for name in fields]
        assert sorted(owned) == sorted(USER_PRIVATE_CACHE_FIELDS) and len(owned) == len(set(owned))

    def test_monitor_keeps_prefetch_fields_written_meanwhile(self, env):
        s = UserStore("alice")
        fund_list = _seed(s, [_fund("005827")], {"005827": {"intraday_pnl_snapshot": OLD_SNAPSHOT}})
        token = guard.capture_fund_state_token(fund_list, scope="alice", writer=guard.WRITER_MONITOR)
        with s.lock:   # 窗口期内预取落了分红记录 / 买入日累计净值
            s.save_user_cache({"005827": {"intraday_pnl_snapshot": OLD_SNAPSHOT,
                                          "div_events": self.DIV, "buy_ljjz_map": self.MAP}})
        stale_view = {"005827": {"intraday_pnl_snapshot": {"date": "20261028"}}}
        assert guard.save_user_cache_guarded(s, stale_view, token, writer=guard.WRITER_MONITOR) == guard.OUTCOME_SAVED
        got = s.load_user_cache()["005827"]
        assert got == {"intraday_pnl_snapshot": {"date": "20261028"}, "div_events": self.DIV, "buy_ljjz_map": self.MAP}

    def test_prefetch_keeps_monitor_snapshot_and_monitor_drops_its_own(self, env):
        s = UserStore("alice")
        fund_list = _seed(s, [_fund("005827")], {"005827": {"intraday_pnl_snapshot": OLD_SNAPSHOT}})
        token = guard.capture_fund_state_token(fund_list, scope="alice", writer=guard.WRITER_PREFETCH)
        assert guard.save_user_cache_guarded(s, {"005827": {"div_events": self.DIV}}, token,
                                             writer=guard.WRITER_PREFETCH) == guard.OUTCOME_SAVED
        assert s.load_user_cache()["005827"] == {"intraday_pnl_snapshot": OLD_SNAPSHOT, "div_events": self.DIV}
        # monitor 清掉自己的盘中快照(换锚)照样生效，不影响预取字段
        assert guard.save_user_cache_guarded(s, {}, token, writer=guard.WRITER_MONITOR) == guard.OUTCOME_SAVED
        assert s.load_user_cache()["005827"] == {"div_events": self.DIV}


    def test_merge_read_failure_is_fail_closed(self, env, monkeypatch):
        # Review R2 P2:合并时重读当前私有字段失败 → 按写失败计、放弃本轮，不打挂调用方
        s = UserStore("alice")
        fund_list = _seed(s, [_fund("005827")], {"005827": {"intraday_pnl_snapshot": OLD_SNAPSHOT}})
        token = guard.capture_fund_state_token(fund_list, scope="alice", writer=guard.WRITER_MONITOR)

        def boom(_self):
            raise OSError("disk")
        monkeypatch.setattr(UserStore, "load_user_cache", boom)
        outcome = guard.save_user_cache_guarded(s, {"005827": {"intraday_pnl_snapshot": {"date": "x"}}}, token,
                                                writer=guard.WRITER_MONITOR)
        assert outcome == guard.REASON_WRITE_ERROR
        monkeypatch.undo()
        assert s.load_user_cache()["005827"]["intraday_pnl_snapshot"] == OLD_SNAPSHOT


class TestPrefetchWriterGuard:
    def _fetched(self):
        return {("005827", "2026-01-05"): {"ljjz": "1.55", "dwjz": "1.50"}}

    def test_baseline_writes(self, env):
        from web import fund_ops
        s = UserStore("alice")
        fund_list = _seed(s, [_fund("005827")], {})
        with config.CACHE_LOCK:
            fund_ops._prefetch_buy_ljjz_locked(fund_list, self._fetched(), store=s)
        assert s.load_user_cache()["005827"]["buy_ljjz_map"]["2026-01-05"]["ljjz"] == "1.55"
        assert guard.stats_snapshot("alice")[guard.WRITER_PREFETCH]["last_success_ts"] is not None

    def test_deleted_fund_not_resurrected_by_stale_prefetch(self, env):
        """在途 prefetch:视图取自网络抓取之前,窗口期内基金被删 → 旧结果不得整体覆盖。"""
        from web import fund_ops
        from web.services.fund_service import delete_fund_entry
        s = UserStore("alice")
        fund_list = _seed(s, [_fund("005827"), _fund("009860")], {
            "009860": {"intraday_pnl_snapshot": OLD_SNAPSHOT}})
        delete_fund_entry("009860", store=s)          # 模拟网络抓取窗口期内的删除
        with config.CACHE_LOCK:
            fund_ops._prefetch_buy_ljjz_locked(fund_list, self._fetched(), store=s)
        assert "009860" not in s.load_user_cache()
        assert "005827" not in s.load_user_cache()    # 整轮放弃,不是只过滤被删的那条
        stats = guard.stats_snapshot("alice")[guard.WRITER_PREFETCH]
        assert stats["reasons"][guard.REASON_STALE_STATE]["total"] == 1

    def test_history_change_blocks_stale_prefetch(self, env):
        """_collect_buy_dates 依赖 history[].date/type/shares 与 created —— 总份额不变的
        history 改动同样让本轮 prefetch 结果过期。"""
        from web import fund_ops
        s = UserStore("alice")
        fund_list = _seed(s, [_fund("005827")], {})
        with s.lock:
            fl = s.load_funds()
            fl[0]["history"] = [
                {"type": "buy", "date": "2026-01-05", "shares": Decimal("60"), "nav": Decimal("1.0000")},
                {"type": "buy", "date": "2026-01-05", "shares": Decimal("40"), "nav": Decimal("1.0000")},
            ]
            s.save_funds(fl)
        with config.CACHE_LOCK:
            fund_ops._prefetch_buy_ljjz_locked(fund_list, self._fetched(), store=s)
        assert s.load_user_cache() == {}
        assert guard.stats_snapshot("alice")[guard.WRITER_PREFETCH][
            "reasons"][guard.REASON_STALE_STATE]["total"] == 1

    def test_created_change_blocks_stale_prefetch(self, env):
        from web import fund_ops
        s = UserStore("alice")
        fund_list = _seed(s, [_fund("005827")], {})
        with s.lock:
            fl = s.load_funds()
            fl[0]["created"] = "2026-02-01"
            s.save_funds(fl)
        with config.CACHE_LOCK:
            fund_ops._prefetch_buy_ljjz_locked(fund_list, self._fetched(), store=s)
        assert s.load_user_cache() == {}


# ══ 3b. 脏 funds.json 不得饿死两条 writer(R5 codex 第一轮 P1#1 全流程回归)═══


class TestDirtyFundsDoNotStarveWriters:


    FETCHED = {("005827", "2026-01-05"): {"ljjz": "1.55", "dwjz": "1.50"},
               ("009860", "2026-01-05"): {"ljjz": "2.55", "dwjz": "2.50"}}

    def _seed_dirty(self, s, extra_dirt=None):
        """盘上写:1 只合法 + 1 只缺 name(兜底)+ 非 dict 行 + 缺 code 行;返回**净化视图**。"""
        dirt = ["我是脏数据", {"name": "无 code 的行", "shares": "10"}] if extra_dirt is None \
            else extra_dirt
        with s.lock:
            s.save_funds([_fund("005827"), _nameless("009860"), *dirt])
            s.save_user_cache({"005827": {"intraday_pnl_snapshot": OLD_SNAPSHOT}})
        from web.services.monitor_service import _load_fund_list
        return _load_fund_list(s)

    def _stats(self, writer):
        return guard.stats_snapshot("alice")[writer]

    def test_monitor_writes_user_cache_despite_dirty_rows(self, env):
        """★ 缺 name 行 + 非 dict 行 + 缺 code 行同时在盘上 → user_cache **确实被更新**。"""
        s = UserStore("alice")
        fund_list = self._seed_dirty(s)
        _harness().run_monitor(fund_list, store=s)

        uc = s.load_user_cache()
        for code in ("005827", "009860"):
            assert uc[code]["intraday_pnl_snapshot"]["date"] == _today_ymd()
            assert uc[code]["intraday_pnl_snapshot"]["est_rate"] == TODAY_ROW["est_rate"]
        stats = self._stats(guard.WRITER_MONITOR)
        assert stats["reasons"][guard.REASON_STALE_STATE]["total"] == 0
        assert stats["consecutive_failures"] == 0
        assert stats["last_success_ts"] is not None
        # 守门 / monitor 都不许把脏行从盘上抹掉
        from core.fund_sanitizer import scan_fund_list
        assert scan_fund_list(s.load_funds())["total"] == 3

    def test_monitor_writes_when_only_non_dict_row_present(self, env):
        """单独锁「非 dict 行」这一类(它是 R5 实测里最早的 500 爆点)。"""
        s = UserStore("alice")
        fund_list = self._seed_dirty(s, extra_dirt=["我是脏数据"])
        _harness().run_monitor(fund_list, store=s)

        assert s.load_user_cache()["005827"]["intraday_pnl_snapshot"]["date"] == _today_ymd()
        assert self._stats(guard.WRITER_MONITOR)[
            "reasons"][guard.REASON_STALE_STATE]["total"] == 0

    def test_repeated_rounds_never_starve(self, env):
        """同一份脏数据连跑三轮(首页 5s 一刷的稳态)—— 轮轮都得写进去。"""
        s = UserStore("alice")
        fund_list = self._seed_dirty(s)
        for _ in range(3):
            _harness().run_monitor(fund_list, store=s)
        stats = self._stats(guard.WRITER_MONITOR)
        assert stats["reasons"][guard.REASON_STALE_STATE]["total"] == 0
        assert s.load_user_cache()["009860"]["intraday_pnl_snapshot"]["date"] == _today_ymd()

    def test_position_change_under_dirt_is_still_caught(self, env):
        """真实并发变化(改份额 + invalidate)在脏数据下仍须正确跳过并计数。"""
        from web.fund_ops import invalidate_intraday_pnl_snapshot
        s = UserStore("alice")
        fund_list = self._seed_dirty(s)

        def pause():
            with s.lock:
                fl = s.load_funds()
                fl[0]["shares"] = Decimal("200")
                s.save_funds(fl)
            invalidate_intraday_pnl_snapshot("005827", store=s)

        _harness(pause=pause).run_monitor(fund_list, store=s)
        assert "intraday_pnl_snapshot" not in s.load_user_cache().get("005827", {})
        assert self._stats(guard.WRITER_MONITOR)[
            "reasons"][guard.REASON_STALE_STATE]["total"] == 1

    def test_delete_under_dirt_is_still_caught(self, env):
        """窗口期内基金被删,脏数据不得让守门放行(否则删了又被写回来)。"""
        s = UserStore("alice")
        fund_list = self._seed_dirty(s)

        def pause():
            with s.lock:
                s.save_funds([f for f in s.load_funds()
                              if not (isinstance(f, dict) and f.get("code") == "009860")])

        _harness(pause=pause).run_monitor(fund_list, store=s)
        assert "009860" not in s.load_user_cache()
        assert self._stats(guard.WRITER_MONITOR)[
            "reasons"][guard.REASON_STALE_STATE]["total"] == 1

    def test_name_fix_under_dirt_is_still_caught(self, env):
        """用户在窗口期内把 name 真填对 = 真实状态变化,仍须触发保护(不是投影噪声)。"""
        s = UserStore("alice")
        fund_list = self._seed_dirty(s)

        def pause():
            with s.lock:
                fl = s.load_funds()
                fl[1]["name"] = "科技 ETF"
                s.save_funds(fl)

        _harness(pause=pause).run_monitor(fund_list, store=s)
        assert self._stats(guard.WRITER_MONITOR)[
            "reasons"][guard.REASON_STALE_STATE]["total"] == 1

    def test_prefetch_writes_user_cache_despite_dirty_rows(self, env):
        """★ 第二条 writer(fund_ops LJJZ 预取)同样不能被脏数据饿死。"""
        from web import fund_ops
        s = UserStore("alice")
        fund_list = self._seed_dirty(s)
        with config.CACHE_LOCK:
            fund_ops._prefetch_buy_ljjz_locked(fund_list, self.FETCHED, store=s)

        uc = s.load_user_cache()
        assert uc["005827"]["buy_ljjz_map"]["2026-01-05"]["ljjz"] == "1.55"
        assert uc["009860"]["buy_ljjz_map"]["2026-01-05"]["ljjz"] == "2.55"
        stats = self._stats(guard.WRITER_PREFETCH)
        assert stats["reasons"][guard.REASON_STALE_STATE]["total"] == 0
        assert stats["last_success_ts"] is not None

    def test_prefetch_still_skips_on_real_change_under_dirt(self, env):
        """脏数据下 prefetch 的保护能力不许被削弱:窗口期内改 history 仍要放弃本轮。"""
        from web import fund_ops
        s = UserStore("alice")
        fund_list = self._seed_dirty(s)
        with s.lock:                       # 模拟锁外网络抓取窗口期内的并发改动
            fl = s.load_funds()
            fl[0]["history"] = [
                {"type": "buy", "date": "2026-01-05", "shares": Decimal("60"), "nav": Decimal("1.0000")},
                {"type": "buy", "date": "2026-01-05", "shares": Decimal("40"), "nav": Decimal("1.0000")},
            ]
            s.save_funds(fl)
        with config.CACHE_LOCK:
            fund_ops._prefetch_buy_ljjz_locked(fund_list, self.FETCHED, store=s)

        assert "buy_ljjz_map" not in s.load_user_cache().get("005827", {})
        assert self._stats(guard.WRITER_PREFETCH)[
            "reasons"][guard.REASON_STALE_STATE]["total"] == 1


# ══ 4. 落盘失败 / token 失败的返回语义 ═════════════════════════════════════


class TestWriteFailureSemantics:
    def test_write_error_is_counted_and_warned(self, env, monkeypatch, caplog):
        s = UserStore("alice")
        fund_list = _seed(s, [_fund("005827")], {})

        def boom(self, funds_map):
            raise OSError("disk full")

        monkeypatch.setattr(UserStore, "save_user_cache", boom)
        token = guard.fund_state_token(fund_list)
        with caplog.at_level(logging.WARNING):
            out = guard.save_user_cache_guarded(
                s, {"005827": {"intraday_pnl_snapshot": TODAY_ROW}}, token,
                writer=guard.WRITER_MONITOR)
        assert out == guard.REASON_WRITE_ERROR
        stats = guard.stats_snapshot("alice")[guard.WRITER_MONITOR]
        assert stats["reasons"][guard.REASON_WRITE_ERROR]["consecutive"] == 1
        assert stats["last_success_ts"] is None
        msgs = [r.getMessage() for r in caplog.records]
        assert any("落盘失败" in m for m in msgs)
        assert not any("005827" in m for m in msgs), "warning 不得带原始用户数据"

    def test_token_unavailable_short_circuits_without_writing(self, env, monkeypatch):
        s = UserStore("alice")
        _seed(s, [_fund("005827")], {})
        calls = []
        monkeypatch.setattr(UserStore, "save_user_cache",
                            lambda self, m: calls.append(m))
        out = guard.save_user_cache_guarded(
            s, {"005827": {}}, guard.TOKEN_UNAVAILABLE, writer=guard.WRITER_MONITOR)
        assert out == guard.REASON_TOKEN_ERROR
        assert calls == []

    def test_none_token_is_token_error_not_silent_stale(self, env, monkeypatch):
        """漏传 token 不能伪装成「并发保护」:合法 token 恒为 tuple,None 直接算 token_error。"""
        s = UserStore("alice")
        _seed(s, [_fund("005827")], {})
        calls = []
        monkeypatch.setattr(UserStore, "save_user_cache", lambda self, m: calls.append(m))
        out = guard.save_user_cache_guarded(s, {"005827": {}}, None, writer=guard.WRITER_MONITOR)
        assert out == guard.REASON_TOKEN_ERROR and calls == []
        stats = guard.stats_snapshot("alice")[guard.WRITER_MONITOR]
        assert stats["reasons"][guard.REASON_TOKEN_ERROR]["total"] == 1
        assert stats["reasons"][guard.REASON_STALE_STATE]["total"] == 0

    def test_success_resets_consecutive_but_keeps_totals(self, env):
        s = UserStore("alice")
        fund_list = _seed(s, [_fund("005827")], {})
        guard.record_failure("alice", guard.WRITER_MONITOR, guard.REASON_STALE_STATE)
        guard.record_failure("alice", guard.WRITER_MONITOR, guard.REASON_STALE_STATE)
        out = guard.save_user_cache_guarded(
            s, {"005827": {"intraday_pnl_snapshot": TODAY_ROW}},
            guard.fund_state_token(fund_list), writer=guard.WRITER_MONITOR)
        assert out == guard.OUTCOME_SAVED
        stats = guard.stats_snapshot("alice")[guard.WRITER_MONITOR]
        assert stats["reasons"][guard.REASON_STALE_STATE]["total"] == 2
        assert stats["reasons"][guard.REASON_STALE_STATE]["consecutive"] == 0
        assert stats["consecutive_failures"] == 0

    @pytest.mark.parametrize("corrupt", ['{"funds": 42}', '{"funds": [{"code"'])
    def test_corrupt_funds_refuses_wholesale_overwrite(self, env, corrupt):
        """★ R10-P1#5:funds.json 损坏时守门必须拒写,不能把 user_cache 裁成空表。

        复现链:损坏文件在 loader 里退化成 `[]`(状态被 `store.load_funds()` 丢掉)→
        capture 侧(writer 的视图同样来自 loader)也是空投影 → 两侧 token **相等** →
        放行 → `addressable_codes([]) = ∅` 过滤 → 整份 user_cache 被清空。
        结构损坏(list_invalid)与解码失败(decode_error)两种形态都得挡。"""
        s = UserStore("alice")
        _seed(s, [_fund("005827")],
              {"005827": {"intraday_pnl_snapshot": TODAY_ROW}})
        s.funds_file.write_text(corrupt, encoding="utf-8")
        # capture 侧拿到的正是 loader 的空投影 —— token 构造本身成功
        token = guard.projected_fund_state_token(s.load_funds())
        out = guard.save_user_cache_guarded(
            s, s.load_user_cache(), token, writer=guard.WRITER_MONITOR)
        assert out == guard.REASON_WRITE_ERROR
        assert "005827" in s.load_user_cache(), "损坏态下 user_cache 不得被裁剪"
        stats = guard.stats_snapshot("alice")[guard.WRITER_MONITOR]
        assert stats["reasons"][guard.REASON_WRITE_ERROR]["total"] == 1


# ══ 4.5 删除清理的身份匹配(R10-P2#1)═══════════════════════════════════════


class TestPurgeMatchesRawKeys:
    def test_purge_clears_raw_key_entries_by_canonical_code(self, env):
        """★ R10-P2#1:删除链传规范化 code,user_cache key 是磁盘原样值(" 005827 ")
        —— exact-key pop 必打空,孤儿留存。改走 matching_cache_keys 等价匹配。"""
        s = UserStore("alice")
        _seed(s, [_fund(" 005827 ")],
              {" 005827 ": {"intraday_pnl_snapshot": TODAY_ROW},
               "017193": {"buy_ljjz_map": {}}})
        ok, removed = guard.purge_user_cache_entries(s, ["005827"])
        assert ok is True and removed == [" 005827 "]
        left = s.load_user_cache()
        assert " 005827 " not in left and "017193" in left

    def test_purge_exact_match_still_works_and_missing_is_noop(self, env):
        s = UserStore("alice")
        _seed(s, [_fund("005827")], {"005827": {"buy_ljjz_map": {}}})
        ok, removed = guard.purge_user_cache_entries(s, ["005827"])
        assert ok is True and removed == ["005827"]
        ok2, removed2 = guard.purge_user_cache_entries(s, ["999999"])
        assert ok2 is True and removed2 == []

    def test_switching_reason_breaks_the_streak(self, env):
        guard.record_failure("alice", guard.WRITER_MONITOR, guard.REASON_STALE_STATE)
        guard.record_failure("alice", guard.WRITER_MONITOR, guard.REASON_TOKEN_ERROR)
        stats = guard.stats_snapshot("alice")[guard.WRITER_MONITOR]
        assert stats["reasons"][guard.REASON_STALE_STATE]["consecutive"] == 0
        assert stats["reasons"][guard.REASON_TOKEN_ERROR]["consecutive"] == 1
        assert stats["consecutive_failures"] == 2       # 任意失败的连续段

    def test_warning_is_rate_limited_after_first(self, env, monkeypatch, caplog):
        s = UserStore("alice")
        fund_list = _seed(s, [_fund("005827")], {})
        monkeypatch.setattr(UserStore, "save_user_cache",
                            lambda self, m: (_ for _ in ()).throw(OSError("boom")))
        token = guard.fund_state_token(fund_list)
        with caplog.at_level(logging.WARNING):
            for _ in range(4):
                guard.save_user_cache_guarded(s, {}, token, writer=guard.WRITER_MONITOR)
        assert sum("落盘失败" in r.getMessage() for r in caplog.records) == 1
        assert guard.stats_snapshot("alice")[guard.WRITER_MONITOR][
            "reasons"][guard.REASON_WRITE_ERROR]["total"] == 4

    def test_stale_skip_is_not_warned(self, env, caplog):
        """单次真实并发跳过是正常保护,不该刷 warning(计数仍记入守门统计)。"""
        s = UserStore("alice")
        fund_list = _seed(s, [_fund("005827")], {})
        token = guard.fund_state_token(fund_list)
        with s.lock:
            s.save_funds([_fund("005827"), _fund("009860")])
        with caplog.at_level(logging.WARNING):
            out = guard.save_user_cache_guarded(s, {}, token, writer=guard.WRITER_MONITOR)
        assert out == guard.REASON_STALE_STATE
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


# ══ 5. 删除清理(单删 / 批删 / 清理失败)══════════════════════════════════


class TestDeleteCleansUserCache:
    def test_single_delete_removes_user_cache_entry(self, env):
        from web.services.fund_service import delete_fund_entry
        s = UserStore("alice")
        _seed(s, [_fund("005827"), _fund("009860")], {
            "005827": {"intraday_pnl_snapshot": OLD_SNAPSHOT,
                       "buy_ljjz_map": {"2026-01-05": {"ljjz": "1.5", "dwjz": "1.4"}}},
            "009860": {"intraday_pnl_snapshot": OLD_SNAPSHOT},
        })
        r = delete_fund_entry("005827", store=s)
        assert r["ok"] is True
        assert set(s.load_user_cache()) == {"009860"}

    def test_batch_delete_removes_user_cache_entries(self, env):
        from web.services.fund_service import batch_delete_funds_entry
        s = UserStore("alice")
        _seed(s, [_fund("005827"), _fund("009860"), _fund("110022")], {
            c: {"intraday_pnl_snapshot": OLD_SNAPSHOT} for c in ("005827", "009860", "110022")
        })
        r = batch_delete_funds_entry([" 005827 ", "009860", "999999"], store=s, expected_revision=funds_revision_of(s))
        assert r["succeeded_count"] == 2 and r["failed_count"] == 1
        assert set(s.load_user_cache()) == {"110022"}

    def test_funds_is_authoritative_and_saved_first(self, env, monkeypatch, caplog):
        """两文件非原子:user_cache 清理失败**不**报删除失败(重试只会拿到 404),
        funds.json 已删且权威,残留仅是无害孤儿。"""
        from web.services.fund_service import delete_fund_entry
        s = UserStore("alice")
        _seed(s, [_fund("005827")], {"005827": {"intraday_pnl_snapshot": OLD_SNAPSHOT}})
        monkeypatch.setattr(UserStore, "save_user_cache",
                            lambda self, m: (_ for _ in ()).throw(OSError("boom")))
        with caplog.at_level(logging.WARNING):
            r = delete_fund_entry("005827", store=s)
        assert r["ok"] is True                       # 不向用户报失败
        assert s.load_funds() == []                  # 权威已删
        assert "005827" in s.load_user_cache()       # 残留孤儿
        msgs = [m.getMessage() for m in caplog.records]
        assert any("user_cache 清理失败" in m for m in msgs)
        assert not any("005827" in m for m in msgs), "warning 不得带原始用户数据"
        assert guard.stats_snapshot("alice")[guard.WRITER_DELETE][
            "reasons"][guard.REASON_WRITE_ERROR]["total"] == 1

    def test_delete_without_store_fails_closed_and_touches_nothing(self, env, monkeypatch):
        """T57:legacy store=None 路径已收口 —— 直接 TypeError,全局 cache 与磁盘一概不碰。"""
        from web.services import fund_service
        with config.CACHE_LOCK:
            cache = config.load_cache()
            cache["005827"] = {"intraday_pnl_snapshot": OLD_SNAPSHOT}
            config.save_cache(cache)
        with pytest.raises(TypeError, match="store 必传"):
            fund_service.delete_fund_entry("005827", store=None)
        assert "intraday_pnl_snapshot" in config.read_cache_at(config.CACHE_FILE)["005827"]
