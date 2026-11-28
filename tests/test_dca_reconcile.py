"""定投自动对账(scripts/dca_reconcile.py)纯函数契约 + 应用不变量。

锁住:forward-only 首跑只锚定不回填、daily 每净值日生成、休市(无净值)跳过、
游标幂等不重复、shares 口径(与 monitor 结算同一函数 subscription_shares)、期初保护(history 买入份额之和==聚合)、
weekly/monthly 执行日顺延。全部 fake 净值,无网络。
"""

from scripts.dca_reconcile import (
    _FEE,
    _first_nav_on_or_after,
    _has_buy_history,
    _ideal_dates,
    _inject_opening,
    _is_overnight_fund,
    _occupied_dates,
    compute_planned,
    normalized_cursor,
)
from core.money import subscription_shares
from web.decimal_utils import D
from web.fund_ops import buy_fund


def nr(*pairs):
    """(date, dwjz) → 升序净值记录列表。"""
    return [{"date": d, "dwjz": D(v)} for d, v in pairs]


def _held_item(**over):
    """有持仓、无买入 history、设了定投的基金(默认 daily 300)。"""
    # v1.9.28:名字必须是**境内**基金 —— compute_planned 现按 regions.is_overnight_market
    # 分流(海外 QDII 走在途模式),原来的「纳指」会命中海外分支,而本组用例测的是境内
    # 「按净值判交易日」那条链。海外链另见 TestOvernightPendingMode。
    item = {"code": "000001", "name": "沪深300指数", "shares": D("100"), "cost": D("3"),
            "total_cost": D("300"),
            "created": "2024-01-01", "history": [], "dca": {"amount": 300, "freq": "daily"}}
    item.update(over)
    return item


class TestIdealDates:
    def test_daily_every_day_in_open_interval(self):
        # (after, until]:不含 after,含 until
        assert _ideal_dates("daily", None, "2026-05-20", "2026-05-23") == [
            "2026-05-21", "2026-05-22", "2026-05-23"]

    def test_weekly_matches_isoweekday(self):
        # day=1 周一;2026-05-25 是周一
        assert _ideal_dates("weekly", 1, "2026-05-18", "2026-05-31") == ["2026-05-25"]

    def test_monthly_matches_day_of_month(self):
        # (04-30, 06-01] 内 day-of-month==15 的只有 05-15
        assert _ideal_dates("monthly", 15, "2026-04-30", "2026-06-01") == ["2026-05-15"]


class TestFirstNavOnOrAfter:
    def test_exact_and_顺延_and_none(self):
        dates = ["2026-05-20", "2026-05-22", "2026-05-25"]
        assert _first_nav_on_or_after("2026-05-20", dates) == "2026-05-20"   # 命中
        assert _first_nav_on_or_after("2026-05-21", dates) == "2026-05-22"   # 顺延
        assert _first_nav_on_or_after("2026-05-26", dates) is None           # 超出


class TestComputePlanned:
    def test_first_run_anchors_only_no_backfill(self):
        item = _held_item()  # 无 dca_last
        r = compute_planned(item, nr(("2026-05-20", "3.0"), ("2026-05-22", "3.2")))
        assert r["anchor_only"] is True
        assert r["new_last"] == "2026-05-22"
        assert r["planned"] == []

    def test_daily_generates_each_nav_day_after_cursor(self):
        item = _held_item(dca_last="2026-05-20")
        recs = nr(("2026-05-20", "3.0"), ("2026-05-21", "3.1"), ("2026-05-22", "3.2"))
        r = compute_planned(item, recs, fee_rate=D("0"))
        assert [b["date"] for b in r["planned"]] == ["2026-05-21", "2026-05-22"]  # 20=游标,排除
        assert r["new_last"] == "2026-05-22"
        assert r["need_opening"] is True
        # shares 走 core.money.subscription_shares:fee=0 → 300/3.1 = 96.774… → HALF_UP 96.77
        assert r["planned"][0]["shares"] == D("96.77")
        assert r["planned"][1]["shares"] == D("93.75")      # 300/3.2

    def test_shares_use_bank_rounding_with_fee(self):
        # 300 @ 0.08% / 3.1:申购费 0.24 → 净额 299.76 → 96.696… → HALF_UP 96.70(旧 ROUND_DOWN 公式为 96.69)
        item = _held_item(dca_last="2026-05-20")
        r = compute_planned(item, nr(("2026-05-20", "3.0"), ("2026-05-21", "3.1")), fee_rate=D("0.0008"))
        assert r["planned"][0]["shares"] == subscription_shares(D("300"), D("0.0008"), D("3.1"))[2]
        assert r["planned"][0]["shares"] == D("96.70")

    def test_holiday_no_nav_is_skipped(self):
        # 05-21 无净值(休市)→ daily 不生成 21(游标 05-19 = 窗口最早,符合连续性)
        item = _held_item(dca_last="2026-05-19")
        recs = nr(("2026-05-19", "2.9"), ("2026-05-20", "3.0"), ("2026-05-22", "3.2"))
        r = compute_planned(item, recs, fee_rate=D("0"))
        assert [b["date"] for b in r["planned"]] == ["2026-05-20", "2026-05-22"]

    def test_cursor_idempotent_no_refire(self):
        item = _held_item(dca_last="2026-05-22")
        recs = nr(("2026-05-20", "3.0"), ("2026-05-21", "3.1"), ("2026-05-22", "3.2"))
        r = compute_planned(item, recs, fee_rate=D("0"))
        assert r["planned"] == []
        assert r["new_last"] == "2026-05-22"

    def test_forward_only_does_not_touch_before_cursor(self):
        item = _held_item(dca_last="2026-05-21")
        recs = nr(("2026-05-19", "2.9"), ("2026-05-20", "3.0"), ("2026-05-21", "3.1"), ("2026-05-22", "3.2"))
        r = compute_planned(item, recs, fee_rate=D("0"))
        assert [b["date"] for b in r["planned"]] == ["2026-05-22"]  # 19/20/21 都 <= 游标

    def test_need_opening_false_when_history_has_buy(self):
        item = _held_item(dca_last="2026-05-20", history=[{"type": "buy", "date": "2025-01-01", "shares": D("100")}])
        recs = nr(("2026-05-20", "3.0"), ("2026-05-21", "3.1"))
        r = compute_planned(item, recs, fee_rate=D("0"))
        assert r["planned"] and r["need_opening"] is False

    def test_need_opening_false_when_no_position(self):
        item = _held_item(dca_last="2026-05-20", shares=D("0"))
        recs = nr(("2026-05-20", "3.0"), ("2026-05-21", "3.1"))
        r = compute_planned(item, recs, fee_rate=D("0"))
        assert r["planned"] and r["need_opening"] is False

    def test_dwjz_zero_skipped(self):
        item = _held_item(dca_last="2026-05-20")
        recs = nr(("2026-05-20", "3.0"), ("2026-05-21", "0"), ("2026-05-22", "3.2"))
        r = compute_planned(item, recs, fee_rate=D("0"))
        assert [b["date"] for b in r["planned"]] == ["2026-05-22"]

    def test_no_nav_keeps_cursor(self):
        item = _held_item(dca_last="2026-05-20")
        r = compute_planned(item, [], fee_rate=D("0"))
        assert r["planned"] == [] and r["new_last"] == "2026-05-20" and r["anchor_only"] is False

    def test_gap_guard_skips_when_window_misses_cursor(self):
        # codex P2:抓回的最早净值日 > 游标(窗口没覆盖到 last,抓取不全)→ gap,不推进不生成
        item = _held_item(dca_last="2026-01-01")
        recs = nr(("2026-05-20", "3.0"), ("2026-05-22", "3.2"))  # 最早 05-20 ≫ 游标 01-01
        r = compute_planned(item, recs, fee_rate=D("0"))
        assert r["gap"] is True
        assert r["planned"] == []
        assert r["new_last"] == "2026-01-01"   # 游标不前进,避免漏掉中间到期日

    def test_contiguous_window_no_gap(self):
        # 最早记录 == 游标(窗口覆盖到 last)→ 正常,无 gap
        item = _held_item(dca_last="2026-05-20")
        recs = nr(("2026-05-20", "3.0"), ("2026-05-21", "3.1"))
        r = compute_planned(item, recs, fee_rate=D("0"))
        assert r["gap"] is False
        assert [b["date"] for b in r["planned"]] == ["2026-05-21"]

    def test_weekly_missing_day_is_invalid(self):
        # codex P2:schema 允许 weekly/monthly 省略 day → 拒绝(invalid),不锚定/不推进/不生成
        item = _held_item(dca={"amount": 300, "freq": "weekly"})   # 无 day,无 dca_last
        recs = nr(("2026-05-22", "3.0"), ("2026-05-25", "3.1"))
        r = compute_planned(item, recs, fee_rate=D("0"))
        assert r.get("invalid")
        assert r["anchor_only"] is False    # 不锚定无效计划
        assert r["planned"] == []
        assert r["new_last"] is None        # 不推进(本就无游标)

    def test_monthly_missing_day_is_invalid_keeps_cursor(self):
        item = _held_item(dca_last="2026-05-14", dca={"amount": 300, "freq": "monthly"})
        recs = nr(("2026-05-14", "3.0"), ("2026-05-18", "3.2"))
        r = compute_planned(item, recs, fee_rate=D("0"))
        assert r.get("invalid")
        assert r["planned"] == []
        assert r["new_last"] == "2026-05-14"   # 游标不变(不推进)


class TestFundsLock:
    """FUNDS_LOCK 升级为跨进程 RLock+flock 后仍可重入、可释放重取(本机 POSIX 走 flock)。"""

    def test_reentrant_and_reacquire(self):
        """v1.9.23 P2#6:原用例零断言(只验"不抛不死锁")—— 补上可观测不变量。

        `_depth` 是重入计数,`_fh` 是跨进程 flock 句柄:内层退出不许提前放 flock,
        外层退出必须归零 + 句柄置空,否则 cron 进程会永远等一把没人放的锁。
        """
        from core.config import FUNDS_LOCK
        assert FUNDS_LOCK._depth == 0
        with FUNDS_LOCK:
            assert FUNDS_LOCK._depth == 1
            with FUNDS_LOCK:   # 同线程重入,不死锁
                assert FUNDS_LOCK._depth == 2
            assert FUNDS_LOCK._depth == 1
        assert FUNDS_LOCK._depth == 0
        assert FUNDS_LOCK._fh is None
        with FUNDS_LOCK:       # 释放后能再取(flock 已解)
            assert FUNDS_LOCK._depth == 1
        assert FUNDS_LOCK._depth == 0

    def test_weekly_fires_on_weekday(self):
        # 游标 05-22(周五,= 窗口最早)→ 下周一 05-25 触发
        item = _held_item(dca_last="2026-05-22", dca={"amount": 300, "freq": "weekly", "day": 1})
        recs = nr(("2026-05-22", "3.0"), ("2026-05-25", "3.1"), ("2026-05-26", "3.2"))  # 25=周一
        r = compute_planned(item, recs, fee_rate=D("0"))
        assert [b["date"] for b in r["planned"]] == ["2026-05-25"]

    def test_weekly_顺延_when_scheduled_day_closed(self):
        # 周一 05-25 休市(无净值)→ 顺延到下一个净值日 05-26
        item = _held_item(dca_last="2026-05-22", dca={"amount": 300, "freq": "weekly", "day": 1})
        recs = nr(("2026-05-22", "3.0"), ("2026-05-26", "3.2"))
        r = compute_planned(item, recs, fee_rate=D("0"))
        assert [b["date"] for b in r["planned"]] == ["2026-05-26"]

    def test_monthly_fires_on_dom_with_顺延(self):
        # 游标 05-14(= 窗口最早);执行日 15 号休市顺延到 18
        item = _held_item(dca_last="2026-05-14", dca={"amount": 300, "freq": "monthly", "day": 15})
        recs = nr(("2026-05-14", "3.0"), ("2026-05-18", "3.2"))  # 15/16/17 休市 → 顺延 18
        r = compute_planned(item, recs, fee_rate=D("0"))
        assert [b["date"] for b in r["planned"]] == ["2026-05-18"]


class TestApplyInvariants:
    def test_opening_then_dca_keeps_history_shares_sum_equals_aggregate(self):
        # 期初注入 + 一笔 DCA 后:history 买入份额之和 == 聚合 shares(_collect_buy_dates 不被带偏)
        item = _held_item()
        _inject_opening(item)
        assert _has_buy_history(item) is True
        dca_shares = subscription_shares(D("300"), _FEE, D("3.2"))[2]
        buy_fund(item, shares=dca_shares, nav=D("3.2"), fee_rate=_FEE, buy_date="2026-05-22", src="dca")
        hist_buy_shares = sum((D(h["shares"]) for h in item["history"] if h.get("type") == "buy"), D("0"))
        assert hist_buy_shares == D(item["shares"])
        # 本笔成本≈amount → 总成本市值 ≈ 100*3 + 300 = 600
        assert abs(D(item["cost"]) * D(item["shares"]) - D("600")) < D("0.1")
        # DCA 买入带 src 标记
        assert item["history"][-1]["src"] == "dca"
        assert item["history"][0]["src"] == "opening"


class TestScriptEntrypointImport:
    '回归守门。'

    def _run(self, args):
        import subprocess
        import sys
        from pathlib import Path
        root = Path(__file__).resolve().parent.parent
        return subprocess.run([sys.executable, *args], cwd=root,
                              capture_output=True, text=True)

    def test_import_fund_ops_first_in_clean_process(self):
        # 环的触发点:干净进程先 import fund_ops 必须成功
        r = self._run(["-c", "import web.fund_ops"])
        assert r.returncode == 0, f"import web.fund_ops 失败(循环依赖回归):\n{r.stderr}"

    def test_dca_reconcile_script_starts(self):
        # 端到端:脚本真实入口(--help 在任何网络/写库前触发全部顶层 import 后 argparse 退出 0)
        r = self._run(["scripts/dca_reconcile.py", "--help"])
        assert r.returncode == 0, f"dca_reconcile.py 无法启动(循环依赖回归):\n{r.stderr}"


# ── v1.9.28:幂等 + 海外 QDII 在途模式 ────────────────────────────────────────
_QDII_NAME = "广发全球精选股票(QDII)人民币A"     # regions.is_overnight_market → True
_CN_NAME = "沪深300指数"                        # → False


def _qdii_item(**over):
    item = {"code": "270023", "name": _QDII_NAME, "shares": D("100"), "cost": D("3"),
            "created": "2024-01-01", "history": [{"type": "buy", "date": "2026-07-01",
                                                  "shares": "1", "nav": "3.0"}],
            "dca": {"amount": 200, "freq": "daily"}, "dca_last": "2026-07-27"}
    item.update(over)
    return item


class TestOccupiedDates:
    """幂等的判据来源:history 任何 buy + 在途队列,都算这一天已被占用。"""

    def test_collects_history_buys_regardless_of_src(self):
        item = {"history": [
            {"type": "buy", "date": "2026-07-21", "src": "dca"},
            {"type": "buy", "date": "2026-07-22", "src": "pending"},
            {"type": "buy", "date": "2026-07-23"},            # 手工,无 src
            {"type": "sell", "date": "2026-07-24"},           # 卖出不占位
        ]}
        assert _occupied_dates(item)[0] == {"2026-07-21", "2026-07-22", "2026-07-23"}

    def test_collects_pending_queue(self):
        item = {"history": [], "pending_buys": [{"buy_date": "2026-07-28", "buy_amount": "200"}]}
        assert _occupied_dates(item) == ({"2026-07-28"}, True)

    def test_tolerates_missing_and_garbage(self):
        assert _occupied_dates({}) == (set(), True)
        assert _occupied_dates({"history": ["x", None], "pending_buys": ["y"]}) == (set(), True)
        # 容器不是 list = 脏数据 → fail-closed(ok=False),由调用方整只跳过
        assert _occupied_dates({"pending_buys": {"2026-05-21": {}}})[1] is False
        assert _occupied_dates({"failed_pending_buys": 5})[1] is False


class TestIdempotencyDomestic:


    def test_skips_date_already_bought(self):
        item = _held_item(name=_CN_NAME, dca_last="2026-05-20", history=[
            {"type": "buy", "date": "2026-05-21", "shares": "1", "nav": "3.1", "src": "pending"},
        ])
        r = compute_planned(item, nr(("2026-05-20", "3.0"), ("2026-05-21", "3.1"),
                                     ("2026-05-22", "3.2")))
        dates = [b["date"] for b in r["planned"]]
        assert "2026-05-21" not in dates, "该日已由 pending 结算记过,不得再补 dca"
        assert dates == ["2026-05-22"]

    def test_still_advances_cursor_past_skipped_date(self):
        item = _held_item(name=_CN_NAME, dca_last="2026-05-20", history=[
            {"type": "buy", "date": "2026-05-21", "shares": "1", "nav": "3.1"},
            {"type": "buy", "date": "2026-05-22", "shares": "1", "nav": "3.2"},
        ])
        r = compute_planned(item, nr(("2026-05-20", "3.0"), ("2026-05-21", "3.1"),
                                     ("2026-05-22", "3.2")))
        assert r["planned"] == []
        assert r["new_last"] == "2026-05-22", "全被幂等跳过也要推进游标,否则下轮重算"


class TestOvernightPendingMode:
    """海外 QDII:按 A 股交易日历预判扣款日 → 入在途,不再等官净(v1.9.28)。"""

    def test_plans_pending_not_direct_buy(self):
        # 官净只到 07-27(QDII 滞后 2 日),但 07-28/07-29 都是交易日 → 仍要入在途
        r = compute_planned(_qdii_item(), nr(("2026-07-27", "6.1678")),
                            today_str="2026-07-29")
        assert r["planned"] == [], "海外不走直接落账"
        assert [b["date"] for b in r["pending"]] == ["2026-07-28", "2026-07-29"]
        assert all(b["amount"] == D("200") for b in r["pending"])
        assert r["new_last"] == "2026-07-29"

    def test_does_not_need_nav_records(self):
        """在途只锁金额,份额结算时才算 —— 净值一条都没有也要能出计划。"""
        r = compute_planned(_qdii_item(), [], today_str="2026-07-29")
        assert [b["date"] for b in r["pending"]] == ["2026-07-28", "2026-07-29"]

    def test_skips_weekend_and_holiday(self):
        # 2026-07-25/26 是周六日;游标停 07-24 → 只应生成 07-27
        r = compute_planned(_qdii_item(dca_last="2026-07-24"), [], today_str="2026-07-27")
        assert [b["date"] for b in r["pending"]] == ["2026-07-27"]

    def test_idempotent_against_pending_queue(self):
        """在途未结算期间每天都会跑 cron —— 不去重就会天天重复入队。"""
        item = _qdii_item(pending_buys=[{"buy_date": "2026-07-28", "buy_amount": "200"}])
        r = compute_planned(item, [], today_str="2026-07-29")
        assert [b["date"] for b in r["pending"]] == ["2026-07-29"]
        assert r["new_last"] == "2026-07-29", "被幂等跳过的日子仍要推进游标"

    def test_idempotent_against_history(self):
        item = _qdii_item(history=[{"type": "buy", "date": "2026-07-28", "shares": "1", "nav": "6.0"}])
        r = compute_planned(item, [], today_str="2026-07-29")
        assert [b["date"] for b in r["pending"]] == ["2026-07-29"]

    def test_first_run_anchors_only(self):
        r = compute_planned(_qdii_item(dca_last=None), [], today_str="2026-07-29")
        assert r["anchor_only"] is True
        assert r["pending"] == [] and r["new_last"] == "2026-07-29"

    def test_invalid_plan_still_rejected(self):
        """金额/频率非法的守门对海外同样生效 —— 不锚定、不推进、不生成。"""
        r = compute_planned(_qdii_item(dca={"amount": "坏值", "freq": "daily"}), [],
                            today_str="2026-07-29")
        assert r["pending"] == [] and r["new_last"] == "2026-07-27"
        assert "金额" in (r.get("invalid") or "")

    def test_domestic_unaffected(self):
        """境内仍走净值口径,不受在途分支影响。"""
        r = compute_planned(_held_item(name=_CN_NAME, dca_last="2026-05-20"),
                            nr(("2026-05-20", "3.0"), ("2026-05-22", "3.2")),
                            today_str="2026-07-29")
        assert r["pending"] == []
        assert [b["date"] for b in r["planned"]] == ["2026-05-22"]


class TestReviewFixesV1928:
    """codex review(2026-07-29)扫出的 4 项:休市顺延 / failed 占位 / 日期归一化 / 游标保护。"""

    def test_weekly_rolls_over_market_holiday(self):
        """海外 weekly 计划日撞休市必须**顺延**,不能整期丢失。

        2026-05-01 是周五 + 劳动节休市。修复前只保留「计划日当天就是交易日」的日期,
        那一期直接消失(境内路径本来会顺延)。
        """
        item = _qdii_item(dca={"amount": 200, "freq": "weekly", "day": 5},
                          dca_last="2026-04-28")
        r = compute_planned(item, [], today_str="2026-05-08")
        dates = [b["date"] for b in r["pending"]]
        assert "2026-05-06" in dates, "05-01 劳动节那期应顺延到下一交易日"
        assert dates == ["2026-05-06", "2026-05-08"]

    def test_weekly_on_weekend_still_fires(self):
        """配周六/周日的 weekly 修复前**永远不执行**(计划日恒非交易日)。"""
        item = _qdii_item(dca={"amount": 200, "freq": "weekly", "day": 6},
                          dca_last="2026-07-01")
        dates = [b["date"] for b in compute_planned(item, [], today_str="2026-07-29")["pending"]]
        assert dates == ["2026-07-06", "2026-07-13", "2026-07-20", "2026-07-27"]
        assert all(d not in ("2026-07-04", "2026-07-11") for d in dates), "周六不该被当交易日"

    def test_rollover_dedupes_and_stays_after_cursor(self):
        """多个计划日顺延到同一交易日时去重,且不得回到游标之前。"""
        # daily 频率下 07-25(六)/07-26(日) 都会顺延到 07-27
        item = _qdii_item(dca_last="2026-07-24")
        dates = [b["date"] for b in compute_planned(item, [], today_str="2026-07-27")["pending"]]
        assert dates == ["2026-07-27"], "周末两天顺延到同一日,只应入一笔"

    def test_failed_pending_buys_occupies_date(self):
        """failed_pending_buys = 已下单、结算失败待人工,history 没落账但不能重复生成。"""
        item = _qdii_item(failed_pending_buys=[{"buy_date": "2026-07-28", "buy_amount": "200"}])
        assert "2026-07-28" in _occupied_dates(item)[0]
        dates = [b["date"] for b in compute_planned(item, [], today_str="2026-07-29")["pending"]]
        assert dates == ["2026-07-29"]

    def test_legacy_ymd_format_occupies_date(self):
        """仓库兼容 YYYYMMDD 遗留格式;直接字符串比会漏拦(codex 实测)。"""
        item = _qdii_item(history=[{"type": "buy", "date": "20260728", "shares": "1", "nav": "6.0"}])
        assert _occupied_dates(item)[0] == {"2026-07-28"}
        dates = [b["date"] for b in compute_planned(item, [], today_str="2026-07-29")["pending"]]
        assert dates == ["2026-07-29"], "legacy 格式同样要占位"

    def test_occupied_dates_ignores_unparseable(self):
        item = {"history": [{"type": "buy", "date": "不是日期"},
                            {"type": "buy", "date": 12345},
                            {"type": "buy", "date": None}]}
        assert _occupied_dates(item)[0] == set()


class TestCursorNormalization:
    """codex round-2 P1:游标的 legacy 形态会让定投**静默停摆**。

    health 明确认可 `YYYYMMDD` 与带空白日期、不告警,所以它们会安静地留在磁盘上。而
    `"2026-07-28" < "20260727"`(`-` 码位小于 `0`)—— 直接字符串比会把所有新日期过滤掉,
    pending 恒空、游标不动、无任何报警。
    """

    def test_legacy_and_padded_cursor_behave_like_canonical(self):
        canonical = [b["date"] for b in compute_planned(
            _qdii_item(dca_last="2026-07-27"), [], today_str="2026-07-29")["pending"]]
        assert canonical == ["2026-07-28", "2026-07-29"]
        for variant in ("20260727", " 2026-07-27 ", "2026-07-27 "):
            r = compute_planned(_qdii_item(dca_last=variant), [], today_str="2026-07-29")
            assert [b["date"] for b in r["pending"]] == canonical, f"{variant!r} 应与规范格式一致"
            assert r["new_last"] == "2026-07-29", "游标写回必须是 isoformat(顺带升级 legacy)"

    def test_unparseable_cursor_is_invalid_not_silent(self):
        r = compute_planned(_qdii_item(dca_last="不是日期"), [], today_str="2026-07-29")
        assert r["pending"] == [] and r["planned"] == []
        assert "无法解析" in (r.get("invalid") or ""), "不可解析必须报警,不能静默跳过"
        assert r["new_last"] == "不是日期", "invalid 时不推进游标"

    def test_domestic_path_also_normalizes(self):
        r = compute_planned(_held_item(name=_CN_NAME, dca_last="20260520"),
                            nr(("2026-05-20", "3.0"), ("2026-05-22", "3.2")))
        assert [b["date"] for b in r["planned"]] == ["2026-05-22"]

    def test_normalized_cursor_helper(self):
        assert normalized_cursor({"dca_last": "20260727"}) == ("2026-07-27", None)
        assert normalized_cursor({"dca_last": " 2026-07-27 "}) == ("2026-07-27", None)
        assert normalized_cursor({}) == (None, None), "字段缺失 = 首跑锚定"
        iso, bad = normalized_cursor({"dca_last": 20260727})
        assert iso is None and "无法解析" in bad, "非 str 游标不得被 str() 洗白"
        # v1.9.28 round-3:空白串与 health 对齐判非法(此前 cron 当成缺失去锚定今天)
        iso, bad = normalized_cursor({"dca_last": "  "})
        assert iso is None and "空白串" in bad
        # 未来游标 = 静默停摆型故障,cron 与 health 同判非法
        iso, bad = normalized_cursor({"dca_last": "2099-01-01"}, "2026-07-29")
        assert iso is None and "在未来" in bad

    def test_non_string_date_is_not_legalized(self):
        """parse_ymd 契约:非 str 一律非法。整数日期若被 str() 兜一手会占位 → 漏补。"""
        assert _occupied_dates({"history": [{"type": "buy", "date": 20260728}]})[0] == set()
        assert _occupied_dates({"history": [{"type": "buy", "date": "20260728"}]})[0] == {"2026-07-28"}
        item = _qdii_item(history=[{"type": "buy", "date": 20260728, "shares": "1", "nav": "6"}])
        dates = [b["date"] for b in compute_planned(item, [], today_str="2026-07-29")["pending"]]
        assert dates == ["2026-07-28", "2026-07-29"], "脏 int 日期不占位,该期照常补"


class TestRound3Fixes:
    """codex round-3:脏在途容器 fail-closed / 海外不经 NAV 门 / 游标边界。"""

    def test_dirty_pending_container_is_fail_closed(self):
        """脏容器里记着的日期不占位 → 境内链照样落同日 buy = 重复缺口重开。

        与 history 的既有守门同档:容器不是 list 就整只跳过、原样保留字段。
        """
        item = _held_item(name=_CN_NAME, dca_last="2026-05-20",
                          pending_buys={"2026-05-21": {"buy_amount": "300"}})
        r = compute_planned(item, nr(("2026-05-20", "3.0"), ("2026-05-21", "3.1")))
        assert r["planned"] == [] and r["pending"] == []
        assert "fail-closed" in (r.get("invalid") or "")
        assert r["new_last"] == "2026-05-20", "脏容器不得推进游标"

    def test_dirty_failed_container_also_fail_closed(self):
        item = _qdii_item(failed_pending_buys=5)
        r = compute_planned(item, [], today_str="2026-07-29")
        assert r["pending"] == [] and "fail-closed" in (r.get("invalid") or "")

    def test_blank_cursor_rejected_like_health(self):
        """空白串:health 报非法,cron 此前当成「无游标」去锚定今天 —— 两边契约分叉。"""
        r = compute_planned(_qdii_item(dca_last="  "), [], today_str="2026-07-29")
        assert r["pending"] == [] and "空白串" in (r.get("invalid") or "")

    def test_future_cursor_rejected(self):
        """游标停在未来 → fire 恒空、游标永不推进,而两边此前都判它合法。"""
        r = compute_planned(_qdii_item(dca_last="2099-01-01"), [], today_str="2026-07-29")
        assert r["pending"] == [] and "在未来" in (r.get("invalid") or "")

    def test_missing_cursor_still_anchors(self):
        """「字段缺失」与「空白串」必须区分:前者是首跑锚定,后者是脏数据。"""
        r = compute_planned(_qdii_item(dca_last=None), [], today_str="2026-07-29")
        assert r["anchor_only"] is True and r.get("invalid") is None


class TestRound4Fixes:
    """codex round-4:市场分流安全判据 + 容器 fail-closed 先于一切早退。"""

    # ── P1a:脏 name 既不能抛、也不能被误判成海外 ──────────────────────────
    def test_overnight_predicate_never_raises_on_dirty_name(self):
        """`regions.is_overnight_market(123)` 实测抛 TypeError —— 它原先落在
        `_process_user` 行级 try 之外,一只脏基金能停掉**整个用户**的定投镜像。"""
        for bad in (123, 1.5, True, None, [], ["纳指"], {"全球": "脏值"}, "", "   "):
            assert _is_overnight_fund({"name": bad}) is False, f"{bad!r} 应回落境内"
        assert _is_overnight_fund({}) is False

    def test_dict_name_no_longer_matches_by_key(self):
        """`"全球" in {"全球": ...}` 命中的是 **key** —— 实测让脏 dict name 走进
        预判路径,直接生成两笔 pending 且 invalid=None。"""
        item = _qdii_item(name={"全球": "脏值"})
        r = compute_planned(item, [], today_str="2026-07-29")
        assert r["pending"] == [], "脏 name 不得拿到「预判」这份信任"
        assert _is_overnight_fund(item) is False

    def test_valid_overseas_name_still_routes_overseas(self):
        """安全化不能把真海外也挡了(判据收紧的正回归)。"""
        assert _is_overnight_fund({"name": _QDII_NAME}) is True
        assert _is_overnight_fund({"name": f"  {_QDII_NAME}  "}) is True
        assert _is_overnight_fund({"name": _CN_NAME}) is False

    def test_dirty_name_falls_back_to_domestic_caliber(self):
        """回落必须是**境内事后确认**(有净值才补),不是「什么都不做」。"""
        item = _held_item(name=123, dca_last="2026-05-20")
        r = compute_planned(item, nr(("2026-05-20", "3.0"), ("2026-05-21", "3.1")))
        assert [b["date"] for b in r["planned"]] == ["2026-05-21"]
        assert r["pending"] == []

    # ── P1b:容器 fail-closed 必须先于首跑锚定 ────────────────────────────
    def test_first_run_anchor_blocked_by_dirty_container_overseas(self):
        """无 dca_last + 脏在途容器:实测原先 anchor_only=True 照推游标到今天。"""
        item = _qdii_item(dca_last=None, pending_buys={"2026-05-21": {}})
        r = compute_planned(item, [], today_str="2026-07-29")
        assert r["anchor_only"] is False and "fail-closed" in (r.get("invalid") or "")
        assert r["new_last"] is None, "脏容器下不得锚定游标"

    def test_first_run_anchor_blocked_by_dirty_container_domestic(self):
        item = _held_item(pending_buys={"2026-05-21": {}})   # 无 dca_last = 首跑
        r = compute_planned(item, nr(("2026-05-20", "3.0"), ("2026-05-21", "3.1")))
        assert r["anchor_only"] is False and "fail-closed" in (r.get("invalid") or "")
        assert r["new_last"] is None

    def test_dirty_container_blocks_before_gap_and_no_nav(self):
        """gap / 无净值这两条早退也在容器闸之后 —— 否则脏容器会被别的分支「洗白」成正常跳过。"""
        gapped = _held_item(dca_last="2026-05-01", failed_pending_buys=5)
        r = compute_planned(gapped, nr(("2026-05-20", "3.0")))
        assert r.get("gap") is False and "fail-closed" in (r.get("invalid") or "")
        no_nav = _held_item(dca_last="2026-05-20", failed_pending_buys=5)
        r2 = compute_planned(no_nav, [])
        assert "fail-closed" in (r2.get("invalid") or "")

    def test_dirty_history_container_also_fail_closed(self):
        """history 也收进同一把判据:原先裸迭代,history=5 会直接 TypeError。"""
        assert _occupied_dates({"history": 5})[1] is False
        r = compute_planned(_held_item(history=5, dca_last="2026-05-20"),
                            nr(("2026-05-20", "3.0"), ("2026-05-21", "3.1")))
        assert r["planned"] == [] and "fail-closed" in (r.get("invalid") or "")

    def test_clean_containers_unaffected(self):
        """正回归:容器合法时行为与本轮修复前完全一致。"""
        r = compute_planned(_qdii_item(), [], today_str="2026-07-29")
        assert [b["date"] for b in r["pending"]] == ["2026-07-28", "2026-07-29"]
        assert r.get("invalid") is None


class TestRound5Fixes:
    """codex round-5:市场未知首跑也必须守住 forward-only。"""

    def test_dirty_name_first_run_anchors_today_not_lagging_nav(self):
        """脏 name 可能掩盖真实 QDII；按境内滞后官净锚定会补出启用前买入。

        07-29 启用、官净只到 07-27 时应锚 07-29。后续官净推进到 07-30，
        只允许补 07-30，不得把 07-28 重新纳入窗口。
        """
        item = _qdii_item(name=123, dca_last=None)
        first = compute_planned(
            item, nr(("2026-07-26", "6.0"), ("2026-07-27", "6.1")),
            today_str="2026-07-29")
        assert first["anchor_only"] is True
        assert first["new_last"] == "2026-07-29"
        assert first["planned"] == [] and first["pending"] == []

        item["dca_last"] = first["new_last"]
        second = compute_planned(
            item, nr(("2026-07-29", "6.2"), ("2026-07-30", "6.3")),
            today_str="2026-07-31")
        assert [b["date"] for b in second["planned"]] == ["2026-07-30"]
        assert all(b["date"] >= "2026-07-29" for b in second["planned"])


class TestCronFutureCursor:
    """codex round-4 P2:未来游标按传入的同一日快照判定(cron 侧;原 health 同口径对照随 v1.12.62 删除
    /api/health/data 一并移除)。"""

    def test_future_cursor_is_invalid_on_injected_today(self):
        item = {"code": "160213", "name": _CN_NAME, "shares": "0", "cost": "0",
                "history": [], "created": "2024-01-01", "dca_last": "2026-06-01",
                "dca": {"amount": "200", "freq": "daily"}}
        r = compute_planned(item, [], today_str="2026-01-01")
        assert "在未来" in (r.get("invalid") or "")
