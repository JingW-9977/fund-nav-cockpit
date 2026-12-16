"""按市场分桶历史(by_market)单测(v1.8.3)。

汇总页市场卡走势线靠快照里的 by_market(每市场每日市值)。这里覆盖反推路径
_build_daily_snapshots:每日 by_market 按基金名 classify_market_group 分桶,且
各桶之和 == 当日 market_val(分桶不漏不重)。record_daily_snapshot 走同口径
(sum market_val by classify_market_group(name)),其按市场和由本路径口径保证。
"""
from __future__ import annotations

from web.services.snapshot_service import _build_daily_snapshots


def _fund(code, name, shares, created, cost=1.0):
    return {"code": code, "name": name, "shares": shares, "cost": cost, "total_cost": shares * cost, "created": created}


def _nav(codes_dates_vals):
    """{code: (dates, ljjz_vals)} → (all_nav, all_ljjz, all_dwjz);无分红 DWJZ=LJJZ。"""
    all_nav, all_ljjz, all_dwjz = {}, {}, {}
    for code, (dates, vals) in codes_dates_vals.items():
        all_nav[code] = {d: v for d, v in zip(dates, vals)}
        all_ljjz[code] = (list(dates), list(vals))
        all_dwjz[code] = (list(dates), list(vals))
    return all_nav, all_ljjz, all_dwjz


def test_by_market_buckets_and_sum_equals_market_val():
    """三只基金落三桶(美股/A股/海外其他),每日 by_market 分桶正确且之和 == market_val。"""
    dates = ["2026-01-01", "2026-01-02"]
    held = [
        _fund("US01", "建信纳斯达克100指数(QDII)A人民币", 100, "2026-01-01"),  # 美股
        _fund("CN01", "华夏中证500ETF联接A", 50, "2026-01-01"),               # A股
        _fund("OS01", "易方达全球优质企业混合(QDII)A", 200, "2026-01-01"),     # 海外其他
    ]
    # mv(d) = shares × ljjz_d(无分红,nav_today=ljjz_today → ratio=ljjz_d/ljjz_today)
    all_nav, all_ljjz, all_dwjz = _nav({
        "US01": (dates, [1.0, 1.1]),   # mv: 100, 110
        "CN01": (dates, [2.0, 2.2]),   # mv: 100, 110
        "OS01": (dates, [1.0, 1.05]),  # mv: 200, 210
    })
    snaps = _build_daily_snapshots(held, all_nav, all_ljjz, all_dwjz, "2026-01-01")
    assert len(snaps) == 2
    for s in snaps:
        assert "by_market" in s
        # 各桶之和 == 当日 market_val(分桶不漏不重)
        assert round(sum(s["by_market"].values()), 2) == s["market_val"]
    d1 = snaps[1]["by_market"]
    assert d1["A股"] == 110.0
    assert d1["海外"] == 320.0  # 美股 110 + 全球 210(v1.8.12 两桶合并)


def test_by_market_merges_same_bucket_funds():
    """同桶多只基金市值合并到一个桶(港股 + 全球 QDII 都进海外)。"""
    dates = ["2026-01-01", "2026-01-02"]
    held = [
        _fund("HK01", "泰康香港银行指数A", 100, "2026-01-01"),          # HK → 海外其他
        _fund("OS01", "广发全球精选股票(QDII)人民币A", 100, "2026-01-01"),  # QDII → 海外其他
    ]
    all_nav, all_ljjz, all_dwjz = _nav({
        "HK01": (dates, [1.0, 1.2]),   # mv: 100, 120
        "OS01": (dates, [1.0, 1.3]),   # mv: 100, 130
    })
    snaps = _build_daily_snapshots(held, all_nav, all_ljjz, all_dwjz, "2026-01-01")
    d1 = snaps[1]["by_market"]
    assert set(d1.keys()) == {"海外"}   # 两只都进同一桶
    assert d1["海外"] == 250.0           # 120 + 130


def test_by_market_manual_override_wins(monkeypatch):
    """v1.8.12 #11:funds.json 用户字段 market_group 覆盖按名派生 —— 名字判 A股的
    冷门海外基金,手动标「海外」后 backfill 分桶按覆盖走。"""
    dates = ["2026-01-01", "2026-01-02"]
    held = [
        # 名不含任何海外关键字 → classify 会判 A股;手动覆盖标成 海外其他
        {"code": "OD01", "name": "某某优选混合A", "shares": 100, "cost": 1.0, "total_cost": 100,
         "created": "2026-01-01", "market_group": "海外"},
        _fund("CN01", "华夏中证500ETF联接A", 50, "2026-01-01"),
    ]
    all_nav, all_ljjz, all_dwjz = _nav({
        "OD01": (dates, [1.0, 1.1]),
        "CN01": (dates, [2.0, 2.2]),
    })
    snaps = _build_daily_snapshots(held, all_nav, all_ljjz, all_dwjz, "2026-01-01")
    bm = snaps[-1]["by_market"]
    assert "海外" in bm and abs(bm["海外"] - 110) < 1e-6
    assert abs(bm["A股"] - 110) < 1e-6


def test_by_market_invalid_override_falls_back(monkeypatch):
    """脏 override(手编 funds.json 写了未知桶名)静默回退按名派生,不产生未知桶。"""
    dates = ["2026-01-01"]
    held = [
        {"code": "CN02", "name": "华夏中证500ETF联接A", "shares": 100, "cost": 1.0, "total_cost": 100,
         "created": "2026-01-01", "market_group": "port股"},
    ]
    all_nav, all_ljjz, all_dwjz = _nav({"CN02": (dates, [1.0])})
    snaps = _build_daily_snapshots(held, all_nav, all_ljjz, all_dwjz, "2026-01-01")
    assert list(snaps[-1]["by_market"].keys()) == ["A股"]


def test_repair_uses_recorded_total_and_decimal_rounding():
    day = "2026-04-01"
    fund = _fund("990883", "示例指数", 1000000, day)
    fund["total_cost"] = "1000049.00500000"
    inputs = _nav({fund["code"]: ([day], [1.1])})
    point, = _build_daily_snapshots([fund], *inputs, day)
    assert point["total_cost"] == point["holding_pnl_cost"] == 1000049.00
    assert point["pnl_rate"] == 9.9946
    fund["total_cost"] = None
    assert _build_daily_snapshots([fund], *inputs, day) == []
