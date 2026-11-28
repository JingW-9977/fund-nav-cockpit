"""D 批(v1.10.17):官方涨幅合理性 —— 规则纯函数 + `_estimate_fund` 真实配对链 + 展示回退。

拍板(2026-09-15):B1 = min(30pp, 4×P90)两者取严(实现加 3pp 下限);非有限 → 标签级 rate=None
(nav / date 保留);A2 ε=0.02pp(按 NAV 精度放宽);B4 T_pair=5pp;可证明非法时展示回退取 None。
设计稿 D.5 的九条用例全部在此。金额路径(NAV 差)不在本文件断言范围 —— ⑤ 本就不用 rate。
"""
from decimal import Decimal
from unittest.mock import patch

from core.engine import monitor as monitor_mod
from core.engine.monitor import LiveMonitorEngine
from core.valuation import official_sanity as osan
from core.valuation import official_window as ow
from core.valuation.official_window import OFFICIAL_WINDOW_KEY
from web.fund_ops import _official_display_rate

CODE = "000001"


def _act(rate, *, nav="1.5150", base_nav="1.5000", ljjz="2.0150", prev_ljjz="2.0000",
         date="2026-05-12", base_date="2026-05-11", window=None):
    act = {
        "rate": rate, "nav": Decimal(nav), "base_nav": Decimal(base_nav),
        "ljjz": Decimal(ljjz), "prev_ljjz": Decimal(prev_ljjz),
        "date": date, "base_date": base_date,
    }
    if window is not None:
        act[OFFICIAL_WINDOW_KEY] = window
    return act


def _calm_window(latest="20260512", latest_rate=1.0, n=12):
    """最近 n 日平静窗口(|rate| ≤ 0.8)+ 最新日。"""
    days = [f"202605{d:02d}" for d in range(1, n + 1)]
    win = {d: ((-1) ** i) * 0.3 + 0.5 for i, d in enumerate(days)}
    win[latest] = latest_rate
    return win


# ── 纯函数规则 ────────────────────────────────────────────────────────────────

class TestRules:
    def test_true_zero_is_fine(self):
        act = _act(0.0, nav="1.5000", base_nav="1.5000", ljjz="2.0000", prev_ljjz="2.0000",
                   window=_calm_window(latest_rate=0.0))
        assert osan.check_label(act, "20260512", 0.0) is None

    def test_nonfinite_or_missing_is_a1(self):
        for bad in (None, float("inf"), float("nan"), "--", "", 10 ** 309, True):
            assert osan.check_label(_act(bad), "20260512", bad) == osan.RULE_NONFINITE

    def test_finite_but_nav_inconsistent_is_a2(self):
        # 999 与 nav/base_nav 的 1.0% 完全不自洽
        act = _act(999.0, window=_calm_window(latest_rate=999.0))
        assert osan.check_label(act, "20260512", 999.0) == osan.RULE_NAV_INCONSISTENT
        # 自洽:1.5150/1.5000 − 1 = 1.00%
        assert osan.check_label(_act(1.0, window=_calm_window()), "20260512", 1.0) is None

    def test_a2_epsilon_widens_for_low_nav(self):
        # 低净值基金:0.3001/0.3000 → 0.0333%,涨幅公布 0.03 —— 舍入差 0.0033pp 在 ε 内;
        # 极端:公布 0.04(差 0.0067)仍在放宽后的 ε(0.005+100×0.0001/0.3=0.038)内
        act = _act(0.04, nav="0.3001", base_nav="0.3000", ljjz="1.0001", prev_ljjz="1.0000")
        assert osan.check_label(act, "20260512", 0.04) is None

    def test_nav_event_skips_a2(self):
        # 分红:DWJZ 1.50 → 1.20,LJJZ 平滑,JZZZL ≈ 0 → 不是异常,A2 在该日不适用
        act = _act(0.0, nav="1.2000", base_nav="1.5000", ljjz="2.0000", prev_ljjz="2.0000",
                   window=_calm_window(latest_rate=0.0))
        assert osan.nav_event(act) is True
        assert osan.check_label(act, "20260512", 0.0) is None

    def test_b1_outlier_takes_stricter_of_abs_and_p90(self):
        win = _calm_window(latest_rate=1.0)
        act = _act(1.0, window=win)
        # 平静窗口 P90≈0.8 → 4×P90=3.2 > 3 下限 → 阈值 3.2;历史日 9.1 命中 B1
        win["20260505"] = 9.1
        assert osan.b1_threshold(act, "20260505") < 30.0
        assert osan.check_label(act, "20260505", 9.1) == osan.RULE_OUTLIER
        # 窗口不足 8 日只用 T_abs=30:9.1 放行、31 拒(评估历史日,避开最新日的 A2 自洽校验)
        small = {"20260511": 9.1, "20260512": 1.0}
        assert osan.check_label(_act(1.0, window=small), "20260511", 9.1) is None
        small["20260511"] = 31.0
        assert osan.check_label(_act(1.0, window=small), "20260511", 31.0) == osan.RULE_OUTLIER

    def test_b3_gap_relaxes_latest_day_threshold(self):
        # QDII 长假后:base_date 5-04 → date 5-12 隔 6 个 A 股交易日,+8.4 与 NAV 比值自洽 → 不隔离
        win = _calm_window(latest_rate=8.4)
        act = _act(8.4, nav="1.6260", base_nav="1.5000", ljjz="2.1260", prev_ljjz="2.0000",
                   date="2026-05-12", base_date="2026-05-04", window=win)
        assert osan.gap_trading_days("20260504", "20260512") >= 5
        assert osan.check_label(act, "20260512", 8.4) is None
        # 同样的 +8.4 若只隔一日则命中 B1(平静窗口阈值 3.2)
        act1 = _act(8.4, nav="1.6260", base_nav="1.5000", ljjz="2.1260", prev_ljjz="2.0000",
                    date="2026-05-12", base_date="2026-05-11", window=win)
        assert osan.check_label(act1, "20260512", 8.4) == osan.RULE_OUTLIER

    def test_b3_does_not_relax_path_c_day_after_latest(self):
        # Review R2 P2-2(显式契约):路径 C 的 nav_date = published_date > act.date,gszzl 基准日无法从 gd
        # 证明 → 不按 act.date→nav_date 放宽;阈值与最新日相同,超阈值只隔离标签(B1 不动展示)。
        win = _calm_window(latest="20260511", latest_rate=1.0, n=11)
        act = _act(1.0, date="2026-05-11", base_date="2026-05-08", window=win)
        assert osan.gap_trading_days("20260511", "20260513") == 2      # 若按 act.date→nav_date 会 ×2
        assert osan.b1_threshold(act, "20260513") == osan.b1_threshold(act, "20260511")
        assert osan.check_label(act, "20260513", 5.0) == osan.RULE_OUTLIER
        assert osan.RULE_OUTLIER not in osan.PROVABLY_INVALID               # 展示不受影响
        assert osan.check_label(act, "20260513", 3.0) is None

    def test_b4_adjacent_swap_isolates_both_days(self):
        win = _calm_window(latest_rate=0.4)
        win["20260510"], win["20260511"] = 9.1, -9.05      # 反号等幅、|r|>5
        act = _act(0.4, nav="1.5060", base_nav="1.5000", ljjz="2.0060", prev_ljjz="2.0000", window=win)
        assert osan.check_label(act, "20260510", 9.1) in (osan.RULE_ADJACENT_SWAP, osan.RULE_OUTLIER)
        assert osan.check_label(act, "20260511", -9.05) in (osan.RULE_ADJACENT_SWAP, osan.RULE_OUTLIER)
        # 最新日照常
        assert osan.check_label(act, "20260512", 0.4) is None


# ── 真实配对链(_estimate_fund) ──────────────────────────────────────────────

def _item():
    return {"code": CODE, "name": "测试基金", "shares": 100.0, "cost": 1.0, "history": [], "pending_sells": []}


def _slot(day, rate=0.8):
    return {"rate": rate, "nav_date": day, "source": "拟合"}


def _run(cache, *, max_price_date, fit_rate=0.4):
    eng = LiveMonitorEngine()
    LiveMonitorEngine._official_reject_logged.clear()
    with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=fit_rate):
        row = eng._estimate_fund(
            _item(), cache, prices={}, bond_avg={}, max_price_date=max_price_date, is_overseas_keys=set(),
        )
    return row, cache[CODE]


def _cache(act, pending):
    return {CODE: {
        "strategy": {"algo_id": "INDEX", "anchor": "sh000300", "desc": ""},
        "actual": act, "deviation": {"fit_mae": 0.2},
        "pending_estimates": pending,
    }}


class TestPairingChain:
    def test_finite_outlier_999_rejected_label_and_display_none(self, caplog):
        """D.5 #1:JZZZL=999,NAV 正常 → A2:标签拒、诊断 1 条、不写四表;展示 est_rate 透 None。"""
        win = _calm_window(latest_rate=999.0)
        act = _act(999.0, window=win)
        cache = _cache(act, {"20260512": _slot("20260512", 0.8)})
        with caplog.at_level("WARNING"):
            row, entry = _run(cache, max_price_date="20260512")
        assert "error_history" not in entry
        assert "pending_estimates" not in entry                         # 槽弹出
        assert entry["official_rate_rejected"] == [{"date": "20260512", "rule": osan.RULE_NAV_INCONSISTENT, "official": 999.0}]
        assert row["official_rate_unusable"] is True and row["est_rate"] == 0.0     # 引擎占位
        assert row["est_source"] == "官方"
        assert _official_display_rate(act) is None                       # 展示回退 None(拍板 ④)
        assert row["actual"]["date"] == "2026-05-12"                     # 日期真实

    def test_true_zero_pairs_normally(self):
        """D.5 #2:JZZZL=0.00 且 nav==base_nav → 一切照常,0 入表。"""
        act = _act(0.0, nav="1.5000", base_nav="1.5000", ljjz="2.0000", prev_ljjz="2.0000",
                   window=_calm_window(latest_rate=0.0))
        cache = _cache(act, {"20260512": _slot("20260512", 0.8)})
        row, entry = _run(cache, max_price_date="20260512")
        assert [h["official"] for h in entry["error_history"]] == [0.0]
        assert "official_rate_rejected" not in entry
        assert not row.get("official_rate_unusable")

    def test_nonfinite_upstream_rate_is_label_level_none(self, monkeypatch):
        """D.5 #3:上游 JZZZL=1e400 / '--' → ① rate=None(nav / date 保留),A1 拒标签,展示 None,不 500。"""
        import json
        rows = [
            {"FSRQ": "2026-05-12", "DWJZ": "1.5150", "LJJZ": "2.0150", "JZZZL": "1e400"},
            {"FSRQ": "2026-05-11", "DWJZ": "1.5000", "LJJZ": "2.0000", "JZZZL": "--"},
            {"FSRQ": "2026-05-08", "DWJZ": "1.4900", "LJJZ": "1.9900", "JZZZL": "0.5"},
        ]
        monkeypatch.setattr(monitor_mod.FETCHER, "get_nav_raw", lambda code, page_size=3: rows)
        engine = LiveMonitorEngine()
        monkeypatch.setattr(monitor_mod, "monotonic", lambda: 0)
        assert engine.get_actual_nav(CODE) is None
        monkeypatch.setattr(monitor_mod, "monotonic", lambda: 1800)
        act = engine.get_actual_nav(CODE)
        assert act["rate"] is None and act["prev_rate"] is None
        assert act["date"] == "2026-05-12" and act["nav"] == Decimal("1.5150")
        assert act["prev_ljjz"] == Decimal("2.0000")
        assert ow.pairable_rates(act) == {"20260508": 0.5}
        cache = _cache(act, {"20260512": _slot("20260512", 0.8)})
        row, entry = _run(cache, max_price_date="20260512")
        assert "error_history" not in entry
        assert entry["official_rate_rejected"][0]["rule"] == osan.RULE_NONFINITE
        assert row["official_rate_unusable"] is True
        assert _official_display_rate(act) is None
        json.dumps(ow.public_actual(act), default=str)                  # 序列化不带 inf

    def test_legit_large_cumulative_after_holiday_pairs(self):
        """D.5 #4:QDII 长假后 +8.4,比值自洽 → B3 不隔离,照常配对。"""
        win = _calm_window(latest_rate=8.4)
        act = _act(8.4, nav="1.6260", base_nav="1.5000", ljjz="2.1260", prev_ljjz="2.0000",
                   date="2026-05-12", base_date="2026-05-04", window=win)
        cache = _cache(act, {"20260512": _slot("20260512", 7.9)})
        _row, entry = _run(cache, max_price_date="20260512")
        assert [h["official"] for h in entry["error_history"]] == [8.4]

    def test_nav_event_day_pairs_normally(self):
        """D.5 #5:分红日 DWJZ 跳变、LJJZ 平滑、JZZZL≈0 → B2 不隔离、A2 跳过。"""
        act = _act(0.0, nav="1.2000", base_nav="1.5000", ljjz="2.0000", prev_ljjz="2.0000",
                   window=_calm_window(latest_rate=0.0))
        cache = _cache(act, {"20260512": _slot("20260512", 0.1)})
        _row, entry = _run(cache, max_price_date="20260512")
        assert [h["official"] for h in entry["error_history"]] == [0.0]

    def test_adjacent_swap_history_days_isolated_latest_pairs(self):
        """D.5 #6:窗口 t-1=+9.1 / t-2=−9.0,最新日正常 → 两日隔离(补配不写),最新日照常配对。"""
        win = _calm_window(latest_rate=0.4)
        win["20260510"], win["20260511"] = 9.1, -9.05
        act = _act(0.4, nav="1.5060", base_nav="1.5000", ljjz="2.0060", prev_ljjz="2.0000", window=win)
        cache = _cache(act, {
            "20260510": _slot("20260510", 0.2), "20260511": _slot("20260511", 0.3), "20260512": _slot("20260512", 0.5),
        })
        _row, entry = _run(cache, max_price_date="20260512")
        assert [h["date"] for h in entry["error_history"]] == ["2026-05-12"]
        assert {d["date"] for d in entry["official_rate_rejected"]} == {"20260510", "20260511"}
        assert "pending_estimates" not in entry

    def test_single_bad_history_day_only_that_day_skipped(self):
        """D.5 #7:窗口某历史日 999,其余正常 → B5:仅该日不补配,known 仍含该日。"""
        win = _calm_window(latest_rate=0.4)
        win["20260505"] = 999.0
        act = _act(0.4, nav="1.5060", base_nav="1.5000", ljjz="2.0060", prev_ljjz="2.0000", window=win)
        cache = _cache(act, {"20260505": _slot("20260505", 0.2), "20260506": _slot("20260506", 0.3)})
        _row, entry = _run(cache, max_price_date="20260512")
        assert [h["date"] for h in entry["error_history"]] == ["2026-05-06"]
        assert entry["official_rate_rejected"] == [{"date": "20260505", "rule": osan.RULE_OUTLIER, "official": 999.0}]
        assert "20260505" in ow.known_dates(act)

    def test_warning_throttled_across_rounds(self, caplog):
        """D.5 #9:同一异常连续 3 轮只 1 条 warning。"""
        win = _calm_window(latest_rate=999.0)
        act = _act(999.0, window=win)
        cache = _cache(act, {"20260512": _slot("20260512", 0.8)})
        LiveMonitorEngine._official_reject_logged.clear()
        with caplog.at_level("WARNING"):
            for _ in range(3):
                cache[CODE]["pending_estimates"] = {"20260512": _slot("20260512", 0.8)}
                eng = LiveMonitorEngine()
                with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=0.4):
                    eng._estimate_fund(_item(), cache, prices={}, bond_avg={}, max_price_date="20260512", is_overseas_keys=set())
        warns = [r for r in caplog.records if "官方涨幅不作学习标签" in r.getMessage()]
        assert len(warns) == 1
        assert "用户" not in warns[0].getMessage()

    def test_display_rate_helper_semantics(self):
        assert _official_display_rate(None) is None
        assert _official_display_rate(_act(None)) is None
        assert _official_display_rate(_act(1.0, window=_calm_window())) == 1.0
        # B1 有限可疑:展示照用,只隔离标签
        win = _calm_window(latest_rate=9.1)
        act = _act(9.1, nav="1.6365", base_nav="1.5000", ljjz="2.1365", prev_ljjz="2.0000", window=win)
        assert osan.check_label(act, "20260512", 9.1) == osan.RULE_OUTLIER
        assert _official_display_rate(act) == 9.1


class TestSourceConflictRuleIsRetired:
    """v1.16.0:原 A3「两条配对来源同日涨幅冲突」的第二条来源是盘中估值 GSZ 的已结算值。GSZ 2026-07 下线后
    只剩官方净值一条来源,规则与「已结算 GSZ 当今日官方」那条展示路径一起删除。"""

    def test_the_rule_and_its_helper_are_gone(self):
        assert not hasattr(osan, "RULE_SOURCE_CONFLICT") and not hasattr(osan, "sources_conflict")
        assert not hasattr(osan, "EPS_SOURCE_PP")
        assert osan.PROVABLY_INVALID == frozenset({osan.RULE_NONFINITE, osan.RULE_NAV_INCONSISTENT})

    def test_old_a3_diagnostic_rows_stay_in_place_and_do_not_block_pairing(self):
        """诊断表里旧的 A3 行原样保留;同一只基金之后的日子照常配对。"""
        old = {"date": "20260508", "rule": "A3_source_conflict", "official": 1.3}
        act = _act(1.0, window=_calm_window(latest_rate=1.0))
        cache = _cache(act, {"20260512": _slot("20260512", 0.8)})
        cache[CODE]["official_rate_rejected"] = [dict(old)]
        row, entry = _run(cache, max_price_date="20260512")
        assert row["est_source"] == "官方" and not row.get("official_rate_unusable")
        assert [(h["date"], h["official"]) for h in entry["error_history"]] == [("2026-05-12", 1.0)]
        assert entry["official_rate_rejected"] == [old]

    def test_overseas_official_is_never_taken_from_anything_but_the_nav_record(self):
        """海外基金:官净日 == 行情日也不在这里判「今日官方」(展示走海外回显状态机),配对只认 act。"""
        act = _act(1.0, window=_calm_window(latest_rate=1.0), date="2026-05-12", base_date="2026-05-11")
        cache = {CODE: {
            "strategy": {"algo_id": "INDEX", "anchor": "usIXIC", "desc": "纳指跟踪"},
            "actual": act, "deviation": {"fit_mae": 0.2},
            "pending_estimates": {"20260512": _slot("20260512", 0.8)},
        }}
        LiveMonitorEngine._official_reject_logged.clear()
        eng = LiveMonitorEngine()
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=None):
            row = eng._estimate_fund({**_item(), "name": "纳指基金"}, cache, prices={}, bond_avg={},
                                     max_price_date="20260513", is_overseas_keys={CODE})
        entry = cache[CODE]
        assert row["is_today_real"] is False and not row.get("official_rate_unusable")
        assert [(h["date"], h["official"]) for h in entry["error_history"]] == [("2026-05-12", 1.0)]
        assert "official_rate_rejected" not in entry
