'v1.10.21 T42:金额 Decimal 链一次故障注入探针(沿用 v1.9.26 三类脏值:A 超大 JSON 整数 / C 运算结果溢出 / NaN-inf)。'
import json
import logging
import math
from decimal import Decimal

import pytest

from core import config
from core.engine.monitor import LiveMonitorEngine
from core.money import D
from tests.store_helpers import FakeStore
from web.decimal_utils import DecimalJSONResponse

HUGE_INT = 10 ** 310                 # A 类:JSON 里 311 位整数,json.loads 产出无上限 int
HUGE_DEC = Decimal(HUGE_INT)         # D() 后仍是合法有限 Decimal(float() 会变 inf)
TINY_DEC = Decimal("1e-300")


def _render(obj) -> dict:
    return json.loads(DecimalJSONResponse(content={}).render(obj))


def _row(code, market_val, daily_est_pnl, region="A", **extra):
    base = {"code": code, "name": f"基金{code}", "shares": D("100"), "cost": D("100"),
            "market_val": market_val, "daily_est_pnl": daily_est_pnl, "daily_actual_pnl": D("0"),
            "region": region, "is_today_real": True, "est_rate": 1.0, "success": True}
    base.update(extra)
    return base


# ── 链 1 ────────────────────────────────────────────────────────────────────────
class TestComputeSummaryChain:
    def test_huge_decimal_totals_stay_exact_and_render(self):
        # A 类:市值 1e310 是有限 Decimal,汇总不动、渲染成定点串,不经 float。
        summary = LiveMonitorEngine.compute_summary([_row("A", HUGE_DEC, D("1"))])
        assert summary["total_market_val"] == HUGE_DEC
        out = _render(summary)
        assert out["total_market_val"] == format(HUGE_DEC, "f")
        assert math.isfinite(out["total_est_rate"])

    def test_overflowing_rate_falls_back_to_zero_not_500(self, caplog):
        # C 类:pnl / market_val 的比值超 float 域 → float(Decimal) 静默成 inf → 渲染 500。
        # 期望:total_est_rate 兜到 0.0(+warning),Decimal 总额原样,响应可渲染。
        rows = [_row("A", TINY_DEC, D("1e300"))]
        with caplog.at_level(logging.WARNING, logger="core.engine.monitor"):
            summary = LiveMonitorEngine.compute_summary(rows)
        assert summary["total_est_rate"] == 0.0
        assert summary["total_est_pnl"] == D("1e300") and summary["total_market_val"] == TINY_DEC
        assert any("total_est_rate" in r.getMessage() for r in caplog.records)
        _render(summary)

    def test_normal_rate_unchanged(self):
        summary = LiveMonitorEngine.compute_summary([_row("A", D("1000"), D("12.5"))])
        assert summary["total_est_rate"] == pytest.approx(1.25)


# ── 链 2 ────────────────────────────────────────────────────────────────────────
def _positions_env(monkeypatch, tmp_path, funds, cache_entries):
    cache_file = tmp_path / "quant_engine_cache.json"
    cache_file.write_text(json.dumps({"_version": config.CACHE_VERSION, **cache_entries}), encoding="utf-8")
    monkeypatch.setattr(config, "CACHE_FILE", cache_file)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    from web import fund_ops
    monkeypatch.setattr(fund_ops, "_fetch_ljjz_network", lambda need: {})
    return FakeStore(funds)


def _fund(code, shares, cost="1"):
    return {"code": code, "name": f"基金{code}", "shares": shares, "cost": cost, "created": "2026-01-05",
            "history": [{"type": "buy", "date": "2026-01-05", "shares": shares, "nav": cost}]}


class TestPositionsPayloadChain:
    @pytest.mark.parametrize("shares", [str(HUGE_INT), HUGE_INT], ids=["str", "json-int"])
    def test_huge_shares_payload_renders(self, monkeypatch, tmp_path, shares):
        # A 类:份额 1e310(串 / JSON 整数两种落盘形态)→ 市值 / 盈亏 / 比率全链不得炸成 500。
        from web import fund_ops
        funds = [_fund("000001", shares)]
        store = _positions_env(monkeypatch, tmp_path, funds, {
            "000001": {"actual": {"date": "2026-09-17", "nav": "2.0000", "base_nav": "1.9000", "rate": 5.26}},
        })
        monitor = {"results": [_row("000001", D(shares) * D("2"), D("1"), shares=D(shares))],
                   "fund_list": funds, "summary": {}, "market_times": {}}
        payload = fund_ops.build_positions_payload(monitor, store=store)
        out = _render(payload)
        assert isinstance(out, dict) and out.get("positions")

    def test_tiny_cost_rate_overflow_renders(self, monkeypatch, tmp_path):
        # C 类:成本 1e-300、盈亏正常 → 收益率超 float 域,任何 float 化都必须兜成有限或 None。
        from web import fund_ops
        funds = [_fund("000001", "1e300", cost="1e-300")]
        store = _positions_env(monkeypatch, tmp_path, funds, {
            "000001": {"actual": {"date": "2026-09-17", "nav": "2.0000", "base_nav": "1.9000", "rate": 5.26}},
        })
        monitor = {"results": [_row("000001", D("2e300"), D("1e299"), shares=D("1e300"), cost=D("1"))],
                   "fund_list": funds, "summary": {}, "market_times": {}}
        payload = fund_ops.build_positions_payload(monitor, store=store)
        _render(payload)

    def test_nan_est_rate_in_row_renders(self, monkeypatch, tmp_path):
        # NaN:monitor 行里 est_rate 是 float nan(上游脏值)→ 当日汇总不得把 NaN 透出去。
        from web import fund_ops
        funds = [_fund("000001", "100")]
        store = _positions_env(monkeypatch, tmp_path, funds, {
            "000001": {"actual": {"date": "2026-09-17", "nav": "2.0000", "base_nav": "1.9000", "rate": 5.26}},
        })
        monitor = {"results": [_row("000001", D("200"), D("1"), est_rate=float("nan"))],
                   "fund_list": funds, "summary": {}, "market_times": {}}
        payload = fund_ops.build_positions_payload(monitor, store=store)
        _render(payload)


    def test_funds_payload_tiny_cost_rate_marks_cost_invalid(self, monkeypatch, tmp_path):
        # 同类扫描(自审 #1):/api/funds 的持有收益率 (nav − cost) / cost 在成本 1e-300 时同样 inf。
        # 期望:视同成本非法(method unavailable / reason cost_invalid),payload 可渲染。
        from web import fund_ops
        funds = [_fund("000001", "100", cost="1e-320")]        # (2 − 1e-320) / 1e-320 × 100 ≈ 2e322 > float 上限
        store = _positions_env(monkeypatch, tmp_path, funds, {
            "000001": {"actual": {"date": "2026-09-17", "nav": "2.0000", "base_nav": "1.9000", "rate": 5.26}},
        })
        payload = fund_ops.build_funds_payload(funds, store=store)
        out = _render(payload)
        row = out["funds"][0]
        assert row.get("pnl_method") == fund_ops.PNL_METHOD_UNAVAILABLE
        assert row.get("pnl_fallback_reason") == fund_ops.PNL_REASON_COST_INVALID


class TestContributionChain:
    def test_contribution_ratio_overflow_becomes_none(self):
        # decorate_contribution:单只 pnl / 总 pnl 比值超 float 域 → None(与 total 为 0 时同款)。
        rows = [_row("A", D("100"), D("1e300")), _row("B", D("100"), D("2"))]
        LiveMonitorEngine.decorate_contribution(rows, TINY_DEC)     # 1e300 / 1e-300 = 1e600 超 float 域
        assert rows[0]["contribution"] is None
        assert rows[1]["contribution"] == pytest.approx(2e300)        # 有限比值照常
        _render({"results": rows})

    def test_contribution_normal_unchanged(self):
        rows = [_row("A", D("100"), D("3")), _row("B", D("100"), D("1"))]
        LiveMonitorEngine.decorate_contribution(rows, D("4"))
        assert rows[0]["contribution"] == pytest.approx(0.75)


# ── 链 3 ────────────────────────────────────────────────────────────────────────
def _snapshot_env(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "quant_engine_cache.json")
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    from web.services import snapshot_service as S
    S._LAST_SNAP_DATE.clear()
    return S


class TestSnapshotHistoryChain:
    def test_write_side_refuses_non_finite_totals(self, monkeypatch, tmp_path, caplog):
        # A 类 → float 边界:市值 Decimal 1e310 经 _to_float 变 inf → 旧代码把 Infinity 写进历史。
        S = _snapshot_env(monkeypatch, tmp_path)
        funds = [_fund("000001", str(HUGE_INT))]
        store = FakeStore(funds, root=tmp_path)
        config.save_cache({"000001": {"actual": {"date": "2026-09-17", "nav": "2.0000", "base_nav": "1.9", "rate": 5.0}}})
        monitor = {"results": [_row("000001", HUGE_DEC * 2, D("1"), shares=HUGE_DEC)],
                   "fund_list": funds, "summary": {}, "market_times": {}}
        with caplog.at_level(logging.WARNING, logger="web.services.snapshot_service"):
            S.record_daily_snapshot(monitor, store=store)
        history = S._load_history(store)
        assert history == []                                      # 不写毒点
        assert any("非有限" in r.getMessage() for r in caplog.records)

    def test_read_side_sanitizes_legacy_infinity_point(self, monkeypatch, tmp_path):
        # 历史文件里已有 Infinity / NaN(旧代码写入)→ 读侧数值字段归 None,响应可渲染。
        S = _snapshot_env(monkeypatch, tmp_path)
        store = FakeStore([], root=tmp_path)
        path = S._history_file(store)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('[{"date":"2026-09-17","market_val":Infinity,"total_cost":NaN,"fund_count":1,'
                        '"pnl_rate":-Infinity,"actual_daily_pnl":1.5,"by_market":{"A股":Infinity,"海外":2.0}}]',
                        encoding="utf-8")
        points = S.get_portfolio_history(days=365, store=store)
        assert len(points) == 1
        p = points[0]
        assert p["market_val"] is None and p["total_cost"] is None and p["pnl_rate"] is None
        assert p["actual_daily_pnl"] == 1.5
        assert p["by_market"] == {"海外": 2.0}                  # 非有限桶丢弃,有限桶原样
        _render({"history": points})

    def test_rebuild_path_skips_non_finite_day(self, caplog):
        # 自审 D 项:`_maybe_repair_stale_partials`(record 每轮都调)与 backfill 共用 `_build_daily_snapshots`
        # 直接 `history[i] = nb` 落盘,绕过 record 写侧守门;份额串 "1e310" 经 `_to_float` 静默 inf。
        # 期望:该日不产点(+warning),有限基金的其它日照常。
        from web.services.snapshot_service import _build_daily_snapshots
        dates = ["2026-01-01", "2026-01-02"]
        held = [{"code": "A", "name": "基金A", "shares": "1e310", "cost": "1", "created": "2026-01-01", "history": []}]
        all_nav = {"A": {d: v for d, v in zip(dates, [1.0, 1.1])}}
        all_ljjz = {"A": (dates, [1.0, 1.1])}
        all_dwjz = {"A": (dates, [1.0, 1.1])}
        with caplog.at_level(logging.WARNING, logger="web.services.snapshot_service"):
            snaps = _build_daily_snapshots(held, all_nav, all_ljjz, all_dwjz, "2026-01-01")
        assert snaps == []
        assert any("非有限" in r.getMessage() for r in caplog.records)
        # 对照:正常份额照常产点
        held_ok = [{**held[0], "shares": "100", "total_cost": "100"}]
        snaps_ok = _build_daily_snapshots(held_ok, all_nav, all_ljjz, all_dwjz, "2026-01-01")
        assert [s["market_val"] for s in snaps_ok] == [100.0, 110.0]

    def test_normal_snapshot_still_written(self, monkeypatch, tmp_path):
        S = _snapshot_env(monkeypatch, tmp_path)
        funds = [_fund("000001", "100")]
        store = FakeStore(funds, root=tmp_path)
        config.save_cache({"000001": {"actual": {"date": "2026-09-17", "nav": "2.0000", "base_nav": "1.9", "rate": 5.0}}})
        monitor = {"results": [_row("000001", D("200"), D("1"))], "fund_list": funds, "summary": {}, "market_times": {}}
        S.record_daily_snapshot(monitor, store=store)
        history = S._load_history(store)
        assert len(history) == 1 and history[0]["market_val"] == 200.0
