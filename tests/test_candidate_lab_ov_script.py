"""scripts/candidate_lab_ov.py 的整条流程:回填 → 收盘采样 → 每晚配对与重学 → 核对。

全部在临时目录里跑,取数函数换成假的;真实网络与真实 data/ 都不碰。
"""
import argparse
import hashlib
import importlib.util
import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from core import trading_calendar
from core.candidate_lab import overseas as ov
from core.candidate_lab.store import LabStore
from core.valuation import session_schedule

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
_BEIJING = timezone(timedelta(hours=8))
T = "2026-11-11"                       # 采样的目标净值日(美股、港股都恰好一场)
FUND_US, FUND_HK, FUND_HK_PROXY = "160213", "012349", "014425"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, _SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ovs = _load("candidate_lab_ov")
base = ovs.base


class Clock:
    """每调用一次前进一秒的假时钟(北京时间)。"""

    def __init__(self, *beijing):
        self.moment = datetime(*beijing, tzinfo=_BEIJING)

    def set(self, *beijing):
        self.moment = datetime(*beijing, tzinfo=_BEIJING)

    def __call__(self):
        self.moment += timedelta(seconds=1)
        return self.moment.astimezone(timezone.utc)


def _rate(code, day, scale=1.5):
    raw = int(hashlib.sha256(f"{code}:{day}".encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
    return round((raw - 0.5) * 2 * scale, 2)


def _days(check, last, count):
    out, cursor = [], date.fromisoformat(last)
    while len(out) < count and cursor.year >= 2026:
        if cursor.weekday() < 5 and check(cursor):
            out.append(cursor.isoformat())
        cursor -= timedelta(days=1)
    return out[::-1]


def _us_days(last, count=220):
    return _days(lambda d: session_schedule.is_us_session_day(d.strftime("%Y%m%d")) is True, last, count)


def _hk_days(last, count=220):
    return _days(lambda d: session_schedule.is_hk_session_day(d.strftime("%Y%m%d")) is True, last, count)


def _cn_days(last, count=220):
    return _days(trading_calendar.is_trading_day, last, count)


def _mid(day):
    return {"USD": Decimal("6.7") + Decimal(int(day[-2:])) / Decimal(1000), "HKD": Decimal("0.85")}


def _cny(code, day):
    """假行情下某个因子在净值日 ``day`` 上的人民币口径涨跌(与采样、回填同一算法)。"""
    market = ov.market_of(code)
    if market == "cn":
        return _rate(code, day)
    prev = _cn_days(day, 2)[0]
    change = float((_mid(day)[ov.currency_of(market)] / _mid(prev)[ov.currency_of(market)] - 1) * 100)
    return ov.to_cny(_rate(code, day), change)


def _fund_rate(code, day):
    if code == FUND_US:                 # 美股基金另含一条美股 ETF 的腿,组合型候选因此会用到它
        return round(0.65 * _cny("usNDX", day) + 0.3 * _cny("usQQQ", day), 2)
    anchor = {FUND_HK: "hkHSTECH", FUND_HK_PROXY: "sh513060"}[code]
    return round(0.9 * _cny(anchor, day), 2)


def _args(data_dir, lab, **extra):
    return argparse.Namespace(data_dir=str(data_dir), lab=lab, execute=extra.pop("execute", False),
                              no_network=extra.pop("no_network", False), pages=extra.pop("pages", 8),
                              replay=extra.pop("replay", False))


def _records(data_dir, lab):
    return list(LabStore(data_dir, ov.LABS[lab].store_name).ledger().iter_records())


def _write_cache(data_dir, *, paired=None, window_days=()):
    """估值缓存:三只海外基金 + 一只境内基金。``paired`` 是 ``{代码: 净值日}``,给这些基金写一条配对行。"""
    paired = paired or {}

    def entry(code, anchor):
        history, window = [], {}
        for day in window_days:
            window[day.replace("-", "")] = _fund_rate(code, day)
        if code in paired:
            day = paired[code]
            value = _fund_rate(code, day)
            window[day.replace("-", "")] = value
            history.append({"date": day, "official": value, "est_raw": value + 0.3, "est_display": value + 0.3,
                            "diff": 0.3, "diff_display": 0.3, "source": "拟合(海外)", "display_source": "拟合(海外)",
                            "display_status": "recorded", "display_policy_version": "display_policy_v4"})
        latest = max(window) if window else "20261110"
        return {"strategy": {"algo_id": "INDEX", "anchor": anchor}, "error_history": history,
                "actual": {"date": f"{latest[:4]}-{latest[4:6]}-{latest[6:]}", "rate": 0.1, "official_window": window}}

    cache = {"_version": 3, FUND_US: entry(FUND_US, "usNDX"), FUND_HK: entry(FUND_HK, "hkHSTECH"),
             FUND_HK_PROXY: entry(FUND_HK_PROXY, "sh513060"),
             "100001": {"strategy": {"algo_id": "INDEX", "anchor": "sh510300"}, "error_history": [], "actual": {}}}
    (data_dir / "quant_engine_cache.json").write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")


@pytest.fixture
def lab(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    (data_dir / "users" / "u1").mkdir(parents=True)
    (data_dir / "users" / "u1" / "funds.json").write_text(json.dumps({"funds": [
        {"code": FUND_US, "name": "国泰纳斯达克100指数", "shares": "100.00"},
        {"code": FUND_HK, "name": "天弘恒生科技ETF联接C"},
        {"code": FUND_HK_PROXY, "name": "博时恒生医疗保健ETF发起式联接(QDII)C"},
        {"code": "100001", "name": "测试沪深300ETF联接A"},
    ]}, ensure_ascii=False), encoding="utf-8")
    _write_cache(data_dir)
    state = {"us_last": "2026-11-10", "hk_last": "2026-11-10", "cn_last": "2026-11-10", "events": {}, "fail": set(),
             "safe": "same", "kline_calls": 0, "mid_calls": 0, "quote_calls": 0, "lsjz_calls": 0, "nav_last": "2026-11-10",
             "drop": set(), "restate": {}, "mid_error": None, "bump_last": {}, "counts": [], "symbols": {}, "events_by_symbol": {},
             "reference": "ok", "reference_calls": []}

    def bars(code, count, market, symbol, *, raw=False):
        """假日线的行。``raw=True`` 给真正不复权的收盘(不理会「供应商改写」)。"""
        market = market or ov.market_of(code)
        # 收盘从当年第一场起累乘:同一场的收盘不随这次取多少行而变(真实日线也是这样)
        days = (_us_days if market == "us" else _hk_days)(state[f"{market}_last"], 400)
        rows, close = [], 100.0
        before, scale = ("", 1.0) if raw else state["restate"].get(code, ("", 1.0))
        for day in days:
            close = round(close * (1 + _rate(code, day) / 100), 4)
            if (code, day) not in state["drop"]:
                shown = round(close * scale, 4) if day < before else close
                info = state["events_by_symbol"].get((symbol, day)) or state["events"].get((code, day))
                rows.append((day, shown, info))
        return rows[-count:]

    def fake_reference(session, code, count, *, market=None, symbol=None):
        """同一供应商的前复权对照序列:真正的不复权收盘减去之后各次分红(两位小数)。"""
        state["reference_calls"].append(code)
        if state["reference"] == "down":
            raise base.InputError("假:对照序列取不到")
        if state["reference"] == "same_as_bars":              # 对照序列与日线一模一样
            return {day: close for day, close, _info in bars(code, count, market, symbol)}
        adjusted, later = {}, 0.0
        for day, close, info in reversed(bars(code, count, market, symbol, raw=True)):
            adjusted[day] = round(close - later, 2)
            later += ov.parse_event(info)[0] if info else 0.0
        return adjusted

    def fake_kline(session, code, count, *, market=None, symbol=None):
        state["kline_calls"] += 1
        state["counts"].append(count)
        state["symbols"][code] = symbol
        if code in state["fail"]:
            raise base.InputError("假:取不到")
        rows = bars(code, count, market, symbol)
        close = rows[-1][1]
        prev = rows[-2][1] if len(rows) > 1 else close
        if code in state["bump_last"]:                        # 日线最后一行不对,实时行情是对的
            rows[-1] = (rows[-1][0], round(close * state["bump_last"][code], 4), rows[-1][2])
        stamp = rows[-1][0].replace("-", "")
        if code in state.get("mismatch", ()):                 # 整条日线与实时行情差一个倍数(像是后复权价)
            close, prev = close * 2, prev * 2
        return {"rows": rows, "qt": {"price": close, "prev_close": prev, "date": stamp, "time": "1600"}}

    def fake_mid(session, start, end, *, with_safe=True):
        state["mid_calls"] += 1
        if state["mid_error"] is not None:
            raise state["mid_error"]
        cfets = {}
        for day in _cn_days(end.isoformat(), 400):
            if start.isoformat() <= day:
                cfets[day] = _mid(day)
        if not with_safe or state["safe"] == "down":
            return cfets, None
        safe = {day: dict(row) for day, row in cfets.items()}
        if state["safe"] == "usd_differs":
            for row in safe.values():
                row["USD"] += Decimal("0.0001")
        return cfets, safe

    def fake_quotes(session, codes):
        state["quote_calls"] += 1
        day = state["cn_last"]
        quotes = {}
        for code in codes:
            if code in state["fail"]:
                continue
            prev = 100.0
            price = round(prev * (1 + _rate(code, day) / 100), 4)
            quotes[code] = {"price": price, "change_pct": _rate(code, day), "date": day.replace("-", ""), "time": "1500",
                            "volume": 1000.0, "prev_close": prev, "sec_type": "ETF"}
        return quotes, {"started_at": "x", "finished_at": "y", "requests": 1, "failed_requests": 0,
                        "codes": len(codes), "received": len(quotes)}

    def fake_kline_rates(session, code, count):
        if code in state["fail"]:
            raise base.InputError("假:取不到")
        return {day: (None if (code, day) in state["drop"] else _rate(code, day))
                for day in _cn_days(state["cn_last"])[-count:]}

    def fake_lsjz(session, fund_code, page):
        state["lsjz_calls"] += 1
        newest_first = _cn_days(state["nav_last"], 170)[::-1]
        chunk = newest_first[(page - 1) * 20: page * 20]
        return [{"FSRQ": day, "DWJZ": "1.0000", "JZZZL": f"{_fund_rate(fund_code, day):.2f}"} for day in chunk]

    monkeypatch.setattr(ovs, "fetch_kline", fake_kline)
    monkeypatch.setattr(ovs, "fetch_reference", fake_reference)
    monkeypatch.setattr(ovs, "fetch_mid", fake_mid)
    monkeypatch.setattr(base, "fetch_quotes", fake_quotes)
    monkeypatch.setattr(base, "fetch_kline_rates", fake_kline_rates)
    monkeypatch.setattr(base, "fetch_lsjz_page", fake_lsjz)
    monkeypatch.setattr(base.time, "sleep", lambda seconds: None)
    monkeypatch.setenv(ovs.SWITCH_ENV, ovs.SWITCH_RECORD)
    return argparse.Namespace(data_dir=data_dir, state=state, clock=Clock(2026, 11, 11, 13, 0))


def _backfill(lab, name):
    assert ovs.cmd_backfill(_args(lab.data_dir, name, execute=True), clock=lab.clock) == 0


def _capture_us(lab):
    lab.state.update(us_last=T, hk_last=T, cn_last=T)
    lab.clock.set(2026, 11, 12, 5, 30)
    return ovs.cmd_capture(_args(lab.data_dir, "us", execute=True), clock=lab.clock)


def _capture_hk(lab):
    lab.state.update(hk_last=T, cn_last=T)
    lab.clock.set(2026, 11, 11, 16, 20)
    return ovs.cmd_capture(_args(lab.data_dir, "hk", execute=True), clock=lab.clock)


def test_explicit_backfill_restarts_stopped_local_factors_but_keeps_daily_usage(lab, monkeypatch):
    store = LabStore(lab.data_dir, ov.LABS["us"].store_name)
    original = ovs._load_profiles

    def hedged(*args):
        profiles = original(*args)
        profiles[FUND_US]["fx_hedged"] = True
        return profiles

    monkeypatch.setattr(ovs, "_load_profiles", hedged)
    store.save_local_backfill({"schema": 1, "day": T, "used": ["usNDX"], "retry": {}, "stopped": {"usNDX": []}})
    _backfill(lab, "us")
    state = store.load_local_backfill()
    assert state["used"] == ["usNDX"] and not state["stopped"]
    assert len(store.load_factor_history()["local:usNDX"]) >= 60


def test_corrupt_local_quota_keeps_nightly_pair_observation_and_recent_history(lab, monkeypatch, capsys):
    _backfill(lab, "us")
    assert _capture_us(lab) == 0
    _write_cache(lab.data_dir, paired={FUND_US: T}, window_days=("2026-11-10",))
    lab.state["nav_last"] = T
    lab.clock.set(2026, 11, 12, 23, 58)
    store = LabStore(lab.data_dir, "candidate_lab_us")
    original = ovs._load_profiles

    def hedged(*args):
        profiles = original(*args)
        profiles[FUND_US]["fx_hedged"] = True
        return profiles

    monkeypatch.setattr(ovs, "_load_profiles", hedged)
    store.local_backfill_path.write_bytes(b'{"schema":')
    capsys.readouterr()
    for _ in range(2):
        assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True), clock=lab.clock) == 0
        report = json.loads(capsys.readouterr().out)["factor_history"]
        assert report["local_backfill_error"] == "quota_unreadable" and not report["local_backfill"]
        assert "usNDX" in report["local_deferred"]
        assert store.local_backfill_path.read_bytes() == b'{"schema":'
    kinds = [row["kind"] for row in _records(lab.data_dir, "us")]
    assert kinds.count("fund_pair") == kinds.count("nav_obs") == 1
    assert T in store.load_factor_history()["local:usNDX"]
    assert store.load_nav_history()[FUND_US][T] == _fund_rate(FUND_US, T)


def test_backfill_respects_existing_exclusions_without_changing_history(lab, monkeypatch):
    _backfill(lab, "us")
    store = LabStore(lab.data_dir, ov.LABS["us"].store_name)
    history = store.load_factor_history()
    code, day = next((c, d) for c, rows in history.items() for d, value in rows.items() if value is not None)
    state = ovs.second_source.empty_state()
    state["excluded"][code] = {day: {"primary": 1.0, "secondary": 2.0}}
    store.save_second_source(state, lab.clock())
    monkeypatch.setenv(base.SECOND_SOURCE_ENV, base.SECOND_SOURCE_CHECK)
    original = ov.train
    inputs = []

    def capture_training(*args):
        inputs.append(args[-2][code][day])
        return original(*args)

    monkeypatch.setattr(ov, "train", capture_training)
    _backfill(lab, "us")
    assert inputs == [None]
    assert store.load_factor_history()[code][day] == history[code][day]


def test_us_lab_backfill_capture_nightly_and_verify(lab, capsys):
    _backfill(lab, "us")
    summary = json.loads(capsys.readouterr().out)
    assert summary["lab"] == "us" and summary["funds"] == 1 and summary["snapshot"] == 1 and summary["failed_funds"] == []
    assert summary["through"] == "2026-11-10" and summary["train_cutoff"] == "2026-11-10"
    store = LabStore(lab.data_dir, "candidate_lab_us")
    history = store.load_factor_history()
    assert history["usNDX"]["2026-11-10"] == _cny("usNDX", "2026-11-10") and "2026-10-08" not in history["usNDX"]
    assert store.load_snapshot()[0]["contract_version"] == ov.OV_CONTRACT_VERSION
    assert not (lab.data_dir / "candidate_lab").exists() and not (lab.data_dir / "candidate_lab_hk").exists()

    assert _capture_us(lab) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["result"] == "captured" and summary["target_date"] == T and summary["fx_check"] == "safe_ok"
    assert summary["params_usable"] and summary["predictions"] == 4 and summary["eligible_funds"] == 1
    rows = _records(lab.data_dir, "us")
    batch = next(r["body"] for r in rows if r["kind"] == "batch")
    fund = next(r["body"] for r in rows if r["kind"] == "fund_prediction")
    assert batch["lab"] == "us" and batch["sessions"] == [T] and batch["quotes"]["sh000300"]["market"] == "cn"
    assert fund["code"] == FUND_US and fund["status"] == "eligible" and fund["anchor_rate"] == _cny("usNDX", T)
    assert set(fund["preds"]) == {spec.name for spec in ov.CANDIDATES}
    assert fund["preds"]["lab_ov_track_unit"] == _cny("usNDX", T)
    assert _capture_us(lab) == 0 and json.loads(capsys.readouterr().out)["result"] == "already_captured"

    # 官方净值次日晚间落账:每晚任务配对
    _write_cache(lab.data_dir, paired={FUND_US: T}, window_days=("2026-11-10",))
    lab.state["nav_last"] = T
    lab.clock.set(2026, 11, 12, 23, 58)
    assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True), clock=lab.clock) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["records"]["fund_pair"] == 1 and summary["records"]["nav_obs"] == 1 and summary["snapshot"] == 2
    pair = next(r["body"] for r in _records(lab.data_dir, "us") if r["kind"] == "fund_pair")
    assert pair["status"] == "eligible" and pair["reasons"] == [] and pair["baseline"]["diff_display"] == 0.3
    assert pair["base_check"] == "not_applicable" and pair["excluded"] == {}
    assert pair["errors"]["lab_ov_track_unit"] == round(_cny("usNDX", T) - _fund_rate(FUND_US, T), 4)
    assert store.load_factor_history()["usNDX"][T] == _cny("usNDX", T)        # 每晚重新取的日线进了因子历史
    assert ovs.cmd_verify(_args(lab.data_dir, "us", replay=True)) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["replay"] == {"checked": 1, "mismatch_count": 0, "mismatched": []} and report["snapshots"]["current"] == 2
    assert ovs.cmd_status(_args(lab.data_dir, "us")) == 0
    assert json.loads(capsys.readouterr().out)["last_batch"] == T


def test_hk_lab_roundtrip_keeps_us_factors_out(lab, capsys):
    lab.clock.set(2026, 11, 10, 18, 0)
    _backfill(lab, "hk")
    summary = json.loads(capsys.readouterr().out)
    assert summary["funds"] == 2 and summary["through"] == "2026-11-10"
    assert _capture_hk(lab) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["result"] == "captured" and summary["funds"] == 2 and summary["predictions"] == 8
    rows = _records(lab.data_dir, "hk")
    batch = next(r["body"] for r in rows if r["kind"] == "batch")
    assert not any(code.startswith("us") for code in batch["quotes"])
    funds = {r["body"]["code"]: r["body"] for r in rows if r["kind"] == "fund_prediction"}
    assert funds[FUND_HK]["anchor_rate"] == _cny("hkHSTECH", T) and funds[FUND_HK_PROXY]["anchor_rate"] == _rate("sh513060", T)
    _write_cache(lab.data_dir, paired={FUND_HK: T, FUND_HK_PROXY: T}, window_days=("2026-11-10",))
    lab.clock.set(2026, 11, 11, 23, 55)
    assert ovs.cmd_nightly(_args(lab.data_dir, "hk", execute=True, no_network=True), clock=lab.clock) == 0
    pairs = {r["body"]["code"]: r["body"]["status"] for r in _records(lab.data_dir, "hk") if r["kind"] == "fund_pair"}
    assert pairs == {FUND_HK: "eligible", FUND_HK_PROXY: "eligible"}
    capsys.readouterr()
    assert ovs.cmd_verify(_args(lab.data_dir, "hk", replay=True)) == 0


def test_switch_off_only_dry_runs(lab, monkeypatch, capsys):
    _backfill(lab, "us")
    monkeypatch.delenv(ovs.SWITCH_ENV)
    before = len(_records(lab.data_dir, "us"))
    assert _capture_us(lab) == 0
    summary = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert summary["result"] == "dry_run" and summary["switch"] == "off" and summary["predictions"] == 4
    calls = lab.state["kline_calls"]
    lab.clock.set(2026, 11, 12, 23, 58)
    assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True), clock=lab.clock) == 0
    assert json.loads(capsys.readouterr().out)["result"] == "dry_run"
    assert len(_records(lab.data_dir, "us")) == before and lab.state["kline_calls"] == calls      # 不写、不联网


@pytest.mark.parametrize("name, moment, result", [
    ("us", (2026, 11, 12, 5, 10), "outside_window"),
    ("us", (2026, 11, 27, 5, 30), "no_session"),
    ("us", (2026, 10, 2, 4, 30), "multi_session_target"),
    ("hk", (2026, 11, 11, 15, 30), "outside_window"),
    ("hk", (2026, 10, 19, 16, 20), "no_session"),
])
def test_capture_skips_without_touching_the_network(lab, capsys, name, moment, result):
    lab.clock.set(*moment)
    assert ovs.cmd_capture(_args(lab.data_dir, name, execute=True), clock=lab.clock) == 0
    assert json.loads(capsys.readouterr().out)["result"] == result
    assert lab.state["kline_calls"] == lab.state["quote_calls"] == lab.state["mid_calls"] == 0
    assert not (lab.data_dir / ov.LABS[name].store_name).exists()


def test_capture_refuses_when_too_few_factors_have_final_closes(lab, capsys):
    _backfill(lab, "us")
    lab.state["fail"] = set(sorted(ov.US_ETF)[:20])
    with pytest.raises(base.InputError, match="合格的收盘事实"):
        _capture_us(lab)
    assert ovs.main(["--data-dir", str(lab.data_dir), "capture", "--lab", "us", "--execute"]) in (base.EXIT_OK, base.EXIT_INPUT)
    assert not any(r["kind"] == "batch" for r in _records(lab.data_dir, "us"))


def test_stale_factor_rows_are_problems_not_predictions(lab, capsys):
    """日线最后一行还不是这一场(供应商还没更新):这个因子当天不用。"""
    _backfill(lab, "us")
    lab.state.update(us_last="2026-11-10", hk_last=T, cn_last=T)       # 美股日线停在上一场
    lab.clock.set(2026, 11, 12, 5, 30)
    with pytest.raises(base.InputError, match="合格的收盘事实"):
        ovs.cmd_capture(_args(lab.data_dir, "us", execute=True), clock=lab.clock)


def test_fx_sources_disagreeing_blocks_the_foreign_legs(lab, capsys):
    _backfill(lab, "us")
    lab.state["safe"] = "usd_differs"
    with pytest.raises(base.InputError, match="没有任何一只基金出得了预测"):
        _capture_us(lab)
    assert not any(r["kind"] == "batch" for r in _records(lab.data_dir, "us"))
    lab.state["safe"] = "down"                                           # 第二来源取不到:单来源,照常记并标注
    assert _capture_us(lab) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["fx_check"] == "safe_unavailable"
    batch = next(r["body"] for r in _records(lab.data_dir, "us") if r["kind"] == "batch")
    assert batch["fx"]["check"] == "safe_unavailable" and batch["fx"]["rates"]["USD"]["cur"] == str(_mid(T)["USD"])


def test_late_corporate_action_excludes_the_candidates_that_used_the_factor(lab, capsys):
    _backfill(lab, "us")
    assert _capture_us(lab) == 0
    fund = next(r["body"] for r in _records(lab.data_dir, "us") if r["kind"] == "fund_prediction")
    etf_legs = sorted({leg for legs in fund["legs"].values() for leg in legs if leg in ov.US_ETF})
    assert etf_legs, "这个场景需要组合型里有美股 ETF 的腿"
    late = etf_legs[0]
    lab.state["events"][(late, T)] = {"FHcontent": "每股分配0.5美元", "hgcgContent": "", "cqr": T}
    _write_cache(lab.data_dir, paired={FUND_US: T}, window_days=("2026-11-10",))
    lab.clock.set(2026, 11, 12, 23, 58)
    assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True), clock=lab.clock) == 0
    summary = json.loads(capsys.readouterr().out.splitlines()[-1])
    foreign = [code for code in ov.required_codes(ov.LABS["us"], {FUND_US: {"anchor": "usNDX"}}) if ov.market_of(code) != "cn"]
    assert summary["excluded_predictions"] == 1 and summary["kline_requests"] == len(foreign)
    pair = next(r["body"] for r in _records(lab.data_dir, "us") if r["kind"] == "fund_pair")
    hit = {name for name, legs in fund["legs"].items() if late in legs}
    assert set(pair["excluded"]) == hit and all(v == f"late_corporate_action:{late}" for v in pair["excluded"].values())
    assert "lab_ov_track_unit" not in pair["excluded"] and set(pair["errors"]) == set(fund["preds"])


def test_unverifiable_corporate_actions_are_excluded_too(lab, capsys):
    _backfill(lab, "us")
    assert _capture_us(lab) == 0
    fund = next(r["body"] for r in _records(lab.data_dir, "us") if r["kind"] == "fund_prediction")
    etf_legs = sorted({leg for legs in fund["legs"].values() for leg in legs if leg in ov.US_ETF})
    lab.state["fail"] = {etf_legs[0]}                                    # 每晚重取这只 ETF 的日线失败
    _write_cache(lab.data_dir, paired={FUND_US: T}, window_days=("2026-11-10",))
    lab.clock.set(2026, 11, 12, 23, 58)
    assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True), clock=lab.clock) == 0
    pair = next(r["body"] for r in _records(lab.data_dir, "us") if r["kind"] == "fund_pair")
    assert pair["excluded"] and all(v == f"corporate_action_unverified:{etf_legs[0]}" for v in pair["excluded"].values())


def test_nightly_without_network_cannot_verify_corporate_actions(lab, capsys):
    """人工加了 --no-network:不重取日线,用到美股 ETF 的候选按「没核对」排除;只用指数的候选不受影响。"""
    _backfill(lab, "us")
    assert _capture_us(lab) == 0
    fund = next(r["body"] for r in _records(lab.data_dir, "us") if r["kind"] == "fund_prediction")
    _write_cache(lab.data_dir, paired={FUND_US: T}, window_days=("2026-11-10",))
    calls = lab.state["kline_calls"]
    lab.clock.set(2026, 11, 12, 23, 58)
    assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True, no_network=True), clock=lab.clock) == 0
    assert lab.state["kline_calls"] == calls
    pair = next(r["body"] for r in _records(lab.data_dir, "us") if r["kind"] == "fund_pair")
    with_etf = {name for name, legs in fund["legs"].items() if any(leg in ov.US_ETF for leg in legs)}
    assert with_etf and set(pair["excluded"]) == with_etf
    assert all(reason.startswith("corporate_action_unverified:") for reason in pair["excluded"].values())
    assert pair["status"] == "eligible" and "lab_ov_track_unit" not in pair["excluded"]


def test_history_from_a_series_that_does_not_match_the_live_price_is_not_used(lab, capsys):
    """回填时某个因子的日线与实时行情对不上(最后一行对现价、上一行对昨收都不符,可能已不是不复权序列):这个因子的历史不用。"""
    lab.state["mismatch"] = {"usQQQ"}
    _backfill(lab, "us")
    summary = json.loads(capsys.readouterr().out)
    assert summary["failed_factor_codes"] == ["usQQQ"]
    history = LabStore(lab.data_dir, "candidate_lab_us").load_factor_history()
    assert "usQQQ" not in history and "usSPY" in history


def test_nightly_registers_gaps_with_their_real_reason(lab, capsys):
    _backfill(lab, "us")
    assert _capture_us(lab) == 0
    capsys.readouterr()
    lab.clock.set(2026, 11, 28, 13, 0)                                   # 之后一直没采:11-12 起都是缺口
    assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True, no_network=True), clock=lab.clock) == 0
    gaps = {r["body"]["date"]: r["body"]["reason"] for r in _records(lab.data_dir, "us") if r["kind"] == "gap"}
    assert gaps["2026-11-12"] == "no_capture_batch" and gaps["2026-11-26"] == "no_session"       # 感恩节:美股休市
    assert max(gaps) == "2026-11-27" and "2026-11-28" not in gaps
    # 北京时间中午之前,前一个美东场次的采样窗口可能还没结束:那一天先不算缺口
    assert ovs._last_due(ov.LABS["us"], datetime(2026, 11, 13, 11, 59, tzinfo=_BEIJING)) == date(2026, 11, 11)
    assert ovs._last_due(ov.LABS["us"], datetime(2026, 11, 13, 12, 0, tzinfo=_BEIJING)) == date(2026, 11, 12)
    assert ovs._last_due(ov.LABS["hk"], datetime(2026, 11, 13, 17, 29, tzinfo=_BEIJING)) == date(2026, 11, 12)
    assert ovs._last_due(ov.LABS["hk"], datetime(2026, 11, 13, 17, 30, tzinfo=_BEIJING)) == date(2026, 11, 13)


def test_nightly_repairs_factor_history_after_a_missed_capture(lab, capsys):
    _backfill(lab, "us")
    lab.state.update(us_last="2026-11-12", hk_last="2026-11-12", cn_last="2026-11-12")
    lab.clock.set(2026, 11, 13, 23, 58)                                  # 11-11、11-12 两天都没采
    assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True), clock=lab.clock) == 0
    summary = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert summary["factor_history"]["written"] > 0 and summary["factor_history"]["failed_codes"] == {}
    history = LabStore(lab.data_dir, "candidate_lab_us").load_factor_history()
    assert history["usNDX"]["2026-11-11"] == _cny("usNDX", "2026-11-11")
    assert history["usNDX"]["2026-11-12"] == _cny("usNDX", "2026-11-12")
    assert history["sh000300"]["2026-11-12"] == _rate("sh000300", "2026-11-12")


def test_main_maps_errors_to_exit_codes(lab, capsys):
    assert ovs.main(["--data-dir", str(lab.data_dir), "status", "--lab", "us"]) == 0
    assert json.loads(capsys.readouterr().out)["records"] == {}
    (lab.data_dir / "quant_engine_cache.json").unlink()
    assert ovs.main(["--data-dir", str(lab.data_dir), "backfill", "--lab", "us"]) == base.EXIT_INPUT
    assert "输入不可用" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        ovs.main(["--data-dir", str(lab.data_dir), "status"])           # --lab 必填


# ── 首轮独立复审的回归 ────────────────────────────────────────────────
def _pairs(data_dir, lab_name):
    return [r["body"] for r in _records(data_dir, lab_name) if r["kind"] == "fund_pair"]


def test_a_nav_fetched_by_backfill_before_capture_is_not_a_forward_sample(lab, capsys):
    """回填(或新基金补历史)先取到了目标净值日的官方净值,之后的采样只能记诊断,配对时也不会变回合格。"""
    lab.state["nav_last"] = T                       # 净值接口已经有 11-11 的净值;估值缓存还停在 11-10
    lab.clock.set(2026, 11, 12, 5, 0)
    _backfill(lab, "us")
    store = LabStore(lab.data_dir, "candidate_lab_us")
    assert T in store.load_nav_history()[FUND_US]
    assert store.load_snapshot()[0]["funds"][FUND_US]["lab_ov_track_beta"]["last"] == "2026-11-10"   # 参数截止拦不住它
    assert _capture_us(lab) == 0
    summary = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert summary["result"] == "captured" and summary["eligible_funds"] == 0 and summary["predictions"] == 4
    fund = next(r["body"] for r in _records(lab.data_dir, "us") if r["kind"] == "fund_prediction")
    assert fund["status"] == "diagnostic" and fund["reasons"] == ["official_already_known"]
    _write_cache(lab.data_dir, paired={FUND_US: T}, window_days=("2026-11-10",))
    lab.clock.set(2026, 11, 12, 23, 58)
    assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True), clock=lab.clock) == 0
    assert [pair["status"] for pair in _pairs(lab.data_dir, "us")] == ["diagnostic"]


def test_a_nav_already_observed_in_the_ledger_is_not_a_forward_sample(lab, capsys):
    """记录层里已经观察到过这一天(或更晚)的官方净值——训练历史还没落盘也一样——采样只记诊断。"""
    _backfill(lab, "us")
    store = LabStore(lab.data_dir, "candidate_lab_us")
    store.ledger().append([("nav_obs", {"rows": [[FUND_US, T, 0.5, "official_window", None]]})], now=lab.clock())
    assert T not in store.load_nav_history()[FUND_US]
    assert _capture_us(lab) == 0
    fund = next(r["body"] for r in _records(lab.data_dir, "us") if r["kind"] == "fund_prediction")
    assert fund["status"] == "diagnostic" and fund["reasons"] == ["official_already_known"]


def test_a_late_corporate_action_corrects_the_training_history(lab, capsys):
    """采样之后才出现的分红:冻结的事实不动,训练历史里那一场的收益按新的除权信息重算,之后不会被旧批次冲回去。"""
    _backfill(lab, "us")
    assert _capture_us(lab) == 0
    late = "usQQQ"
    frozen = next(r["body"] for r in _records(lab.data_dir, "us") if r["kind"] == "batch")["quotes"][late]
    assert frozen["problem"] == "" and frozen["cash"] == 0.0
    lab.state["events"][(late, T)] = {"FHcontent": "每股分配2美元", "hgcgContent": "", "cqr": T}
    lab.clock.set(2026, 11, 12, 23, 58)
    assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True), clock=lab.clock) == 0
    store = LabStore(lab.data_dir, "candidate_lab_us")
    usd_change = float((_mid(T)["USD"] / _mid(_cn_days(T, 2)[0])["USD"] - 1) * 100)
    corrected = ov.to_cny(ov.history_rates(ovs.fetch_kline(None, late, 5)["rows"], "us",
                                            reference=ovs.fetch_reference(None, late, 5))[T], usd_change)
    assert corrected > _cny(late, T) + 1 and store.load_factor_history()[late][T] == corrected
    again = next(r["body"] for r in _records(lab.data_dir, "us") if r["kind"] == "batch")["quotes"][late]
    assert again == frozen                                               # 批次里冻结的事实没有改
    # 下一晚不联网:外盘因子不从旧批次进训练历史,改正过的值还在
    lab.clock.set(2026, 11, 13, 23, 58)
    assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True, no_network=True), clock=lab.clock) == 0
    assert store.load_factor_history()[late][T] == corrected


def test_an_unreadable_late_event_removes_the_day_from_the_training_history(lab, capsys):
    """每晚重取时那一场的除权信息成了认不得的写法:训练历史里这一天拿掉,不留着旧值。"""
    _backfill(lab, "us")
    store = LabStore(lab.data_dir, "candidate_lab_us")
    assert "2026-11-10" in store.load_factor_history()["usQQQ"]
    lab.state["events"][("usQQQ", "2026-11-10")] = {"FHcontent": "", "hgcgContent": "10送3"}
    lab.clock.set(2026, 11, 11, 23, 58)
    assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True), clock=lab.clock) == 0
    history = store.load_factor_history()
    assert "2026-11-10" not in history["usQQQ"] and "2026-11-09" in history["usQQQ"] and "2026-11-10" in history["usSPY"]


def test_a_missing_row_in_the_daily_bars_is_not_bridged(lab, capsys):
    """日线里缺了上一场那一行:回填不把两场的累计当成一天,采样也不用这个因子。"""
    lab.state["drop"] = {("usQQQ", "2026-11-09")}
    _backfill(lab, "us")
    history = LabStore(lab.data_dir, "candidate_lab_us").load_factor_history()
    assert "2026-11-10" not in history["usQQQ"] and "2026-11-06" in history["usQQQ"] and "2026-11-10" in history["usSPY"]
    lab.state["drop"] = {("usQQQ", "2026-11-10")}
    assert _capture_us(lab) == 0
    batch = next(r["body"] for r in _records(lab.data_dir, "us") if r["kind"] == "batch")
    assert batch["quotes"]["usQQQ"]["problem"] == "prev_row_not_prev_session" and batch["quotes"]["usSPY"]["problem"] == ""


def test_a_series_restated_after_capture_is_not_trusted(lab, capsys):
    """供应商把日线换成了复权价(除权日之前的收盘整体变了):与采样时核对过现价的收盘对不上,用到这些行的日子不出数。"""
    _backfill(lab, "us")
    assert _capture_us(lab) == 0                                         # 记下了 11-11 核对过现价的收盘
    store = LabStore(lab.data_dir, "candidate_lab_us")
    before = dict(store.load_factor_history()["usQQQ"])
    nxt = "2026-11-12"
    lab.state.update(us_last=nxt, hk_last=nxt, cn_last=nxt)
    lab.state["restate"]["usQQQ"] = (nxt, 0.99)                          # 11-12 除息,之前的收盘都被调低 1%
    lab.state["events"][("usQQQ", nxt)] = {"FHcontent": "每股分配1美元", "hgcgContent": "", "cqr": nxt}
    lab.clock.set(2026, 11, 13, 5, 30)
    assert ovs.cmd_capture(_args(lab.data_dir, "us", execute=True), clock=lab.clock) == 0
    batch = [r["body"] for r in _records(lab.data_dir, "us") if r["kind"] == "batch"][-1]
    assert batch["target_date"] == nxt and batch["quotes"]["usQQQ"]["problem"] == "recorded_close_changed"
    assert batch["quotes"]["usSPY"]["problem"] == ""
    lab.clock.set(2026, 11, 13, 23, 58)
    assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True), clock=lab.clock) == 0
    history = store.load_factor_history()
    assert T not in history["usQQQ"] and nxt not in history["usQQQ"]     # 11-11 的收盘对不上:用到它的两天都不出数
    assert T in history["usSPY"] and nxt in history["usSPY"]
    assert all(history["usQQQ"][day] == pytest.approx(rate, abs=1e-3) for day, rate in before.items())   # 已有的没被改坏


def test_fx_main_source_down_does_not_block_the_nightly_bookkeeping(lab, capsys):
    _backfill(lab, "us")
    assert _capture_us(lab) == 0
    capsys.readouterr()
    lab.state["mid_error"] = base.InputError("中间价接口取不到: ConnectionError")
    _write_cache(lab.data_dir, paired={FUND_US: T}, window_days=("2026-11-10",))
    lab.clock.set(2026, 11, 12, 23, 58)
    assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True), clock=lab.clock) == 0
    summary = json.loads(capsys.readouterr().out.splitlines()[-1])
    report = summary["factor_history"]
    assert summary["result"] == "done" and "中间价" in report["fx_error"] and report["failed_codes"] == {}
    assert LabStore(lab.data_dir, "candidate_lab_us").load_factor_history()["usNDX"].get(T) is None   # 外盘今晚算不出新值
    assert summary["records"]["fund_pair"] == 1 and summary["records"]["nav_obs"] == 1      # 配对与观察照常写
    # 采样与回填取不到中间价:本次不写(退出码 2)
    before = len(_records(lab.data_dir, "us"))
    lab.state.update(us_last="2026-11-12", hk_last="2026-11-12", cn_last="2026-11-12")
    lab.clock.set(2026, 11, 13, 5, 30)
    with pytest.raises(base.InputError, match="中间价"):
        ovs.cmd_capture(_args(lab.data_dir, "us", execute=True), clock=lab.clock)
    with pytest.raises(base.InputError, match="中间价"):
        ovs.cmd_backfill(_args(lab.data_dir, "us", execute=True), clock=lab.clock)
    assert len(_records(lab.data_dir, "us")) == before


def test_main_maps_network_errors_to_the_input_exit_code(lab, monkeypatch, capsys):
    import requests

    def boom(args):
        raise requests.ConnectionError("down")

    monkeypatch.setattr(ovs, "cmd_status", boom)
    assert ovs.main(["--data-dir", str(lab.data_dir), "status", "--lab", "us"]) == base.EXIT_INPUT
    assert "输入不可用" in capsys.readouterr().err


# ── 第二轮独立复审的回归 ──────────────────────────────────────────────
def test_a_completed_last_bar_that_disagrees_with_the_live_close_is_not_used(lab, capsys):
    """周六跑每晚任务:周五那一行已收盘、在范围内,但与实时行情的收盘对不上——只有上一行核得上,这一行不进历史。"""
    _backfill(lab, "us")
    friday = "2026-11-13"
    lab.state.update(us_last=friday, hk_last=friday, cn_last=friday)
    lab.state["bump_last"] = {"usQQQ": 1.01}
    lab.clock.set(2026, 11, 14, 23, 57)
    assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True), clock=lab.clock) == 0
    report = json.loads(capsys.readouterr().out.splitlines()[-1])["factor_history"]
    history = LabStore(lab.data_dir, "candidate_lab_us").load_factor_history()
    assert friday not in history["usQQQ"] and history["usQQQ"]["2026-11-12"] == _cny("usQQQ", "2026-11-12")
    assert history["usSPY"][friday] == _cny("usSPY", friday) and report["failed_codes"] == {}


def test_a_closed_hk_bar_that_disagrees_with_the_live_close_is_not_used(lab, capsys):
    lab.clock.set(2026, 11, 10, 18, 0)
    _backfill(lab, "hk")
    lab.state.update(hk_last=T, cn_last=T)
    lab.state["bump_last"] = {"hkHSTECH": 1.01}
    lab.clock.set(2026, 11, 11, 23, 55)                                  # 港股已收盘,这一天在范围内
    assert ovs.cmd_nightly(_args(lab.data_dir, "hk", execute=True), clock=lab.clock) == 0
    history = LabStore(lab.data_dir, "candidate_lab_hk").load_factor_history()
    assert T not in history["hkHSTECH"] and history["hkHSI"][T] == _cny("hkHSI", T)


def test_unusable_days_are_removed_even_when_the_fx_source_is_down(lab, capsys):
    """日线已经说明那一天不能用(除权信息认不得):中间价取不到也照样拿掉,不带着旧值去重学。"""
    _backfill(lab, "us")
    store = LabStore(lab.data_dir, "candidate_lab_us")
    assert "2026-11-10" in store.load_factor_history()["usQQQ"]
    lab.state["events"][("usQQQ", "2026-11-10")] = {"FHcontent": "", "hgcgContent": "10送3"}
    lab.state["mid_error"] = base.InputError("中间价接口取不到: Timeout")
    lab.clock.set(2026, 11, 11, 23, 58)
    assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True), clock=lab.clock) == 0
    report = json.loads(capsys.readouterr().out.splitlines()[-1])["factor_history"]
    history = store.load_factor_history()
    assert "2026-11-10" not in history["usQQQ"] and "2026-11-09" in history["usQQQ"]
    assert "中间价" in report["fx_error"] and report["removed"] == 1 and report["written"] == 0


def test_frozen_predictions_are_verified_even_after_the_fund_leaves_the_holdings(lab, capsys):
    """采样之后基金被移出持仓名单:今晚要配对的预测当时用到的美股 ETF 照样重取、照样核,排除结果不因此改变。"""
    _backfill(lab, "us")
    assert _capture_us(lab) == 0
    fund = next(r["body"] for r in _records(lab.data_dir, "us") if r["kind"] == "fund_prediction")
    etf_legs = {leg for legs in fund["legs"].values() for leg in legs if leg in ov.US_ETF}
    assert etf_legs
    (lab.data_dir / "users" / "u1" / "funds.json").write_text(json.dumps({"funds": []}), encoding="utf-8")
    _write_cache(lab.data_dir, paired={FUND_US: T}, window_days=("2026-11-10",))
    capsys.readouterr()
    lab.clock.set(2026, 11, 12, 23, 58)
    assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True), clock=lab.clock) == 0
    summary = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert summary["kline_requests"] == len(etf_legs)                    # 名单空了:只取冻结预测用到的那几只
    pair = _pairs(lab.data_dir, "us")[0]
    assert pair["status"] == "eligible" and pair["excluded"] == {}


def test_failed_bar_fetches_are_reported_not_counted_as_updated(lab, capsys):
    """外盘日线今晚一只都没取到:任务照常记账、以 0 退出,但汇总里看得出历史没有更新。"""
    _backfill(lab, "us")
    foreign = {code for code in ov.required_codes(ov.LABS["us"], {FUND_US: {"anchor": "usNDX"}}) if ov.market_of(code) != "cn"}
    lab.state.update(us_last=T, hk_last=T, cn_last=T)
    lab.state["fail"] = set(foreign)
    lab.clock.set(2026, 11, 12, 23, 58)
    assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True), clock=lab.clock) == 0
    summary = json.loads(capsys.readouterr().out.splitlines()[-1])
    report = summary["factor_history"]
    assert summary["result"] == "done" and summary["kline_requests"] == len(foreign)
    assert report["failed_codes"] == dict.fromkeys(sorted(foreign), "fetch_failed") and report["removed"] == 0
    assert T not in LabStore(lab.data_dir, "candidate_lab_us").load_factor_history()["usNDX"]
    # 不联网的一晚:明说这一步没做
    assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True, no_network=True), clock=lab.clock) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["factor_history"]["skipped"] is True


def test_the_nightly_window_really_covers_thirty_nav_days_in_both_markets():
    """每晚重算的范围:30 个目标净值日(另带一天基期),取的日线行数在两个市场都够——长假前后也一样。"""
    cursor, checked = date(2026, 4, 1), 0
    while cursor <= date(2027, 12, 20):
        if trading_calendar.is_trading_day(cursor):
            span = ovs._span(cursor, ovs.REPAIR_NAV_DAYS)
            assert len(span) == ovs.REPAIR_NAV_DAYS + 1 and span[-1] == cursor.isoformat()
            today = cursor + timedelta(days=1)          # 美股截面在次日晚间运行,那时当场还在交易,也占一行
            count = ovs._kline_count(span, today)
            for market, probe in (("us", session_schedule.is_us_session_day), ("hk", session_schedule.is_hk_session_day)):
                # 最早用到的一行:基期那天或它之前最近的一场(第一个目标日所取那一场的上一场不会更早)
                first = span[0] if probe(span[0].replace("-", "")) else ov.prev_session(market, span[0])
                assert first, (market, span[0])
                day, sessions = date.fromisoformat(first), 0
                while day <= today:
                    sessions += probe(day.strftime("%Y%m%d")) is True
                    day += timedelta(days=1)
                assert sessions <= count, (market, cursor.isoformat(), sessions, count)
            checked += 1
        cursor += timedelta(days=1)
    assert checked > 400


def test_the_nightly_requests_enough_rows_and_rewrites_thirty_days(lab, capsys):
    _backfill(lab, "us")
    lab.state.update(us_last=T, hk_last=T, cn_last=T)
    lab.state["counts"].clear()
    lab.clock.set(2026, 11, 12, 23, 58)
    assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True), clock=lab.clock) == 0
    span = ovs._span(date(2026, 11, 11), ovs.REPAIR_NAV_DAYS)
    assert set(lab.state["counts"]) == {ovs._kline_count(span, date(2026, 11, 12))}
    # 把这 30 个目标日里最早的一天改坏,再跑一晚:会被重算回来(它在范围内)
    store = LabStore(lab.data_dir, "candidate_lab_us")
    history = store.load_factor_history()
    oldest = next(day for day in span[1:] if not ov.day_status(ov.LABS["us"], day)["reason"])
    history["usNDX"][oldest] = 9.99
    store.save_factor_history(history, lab.clock())
    assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True), clock=lab.clock) == 0
    assert store.load_factor_history()["usNDX"][oldest] == _cny("usNDX", oldest)


def test_a_restatement_is_caught_across_a_missed_capture(lab, capsys):
    """11-11 采到过,11-12 漏采,供应商在 11-13 除息时把之前的收盘改成了复权价:11-13 的采样与每晚重算都不用这只 ETF 的还原。"""
    _backfill(lab, "us")
    assert _capture_us(lab) == 0
    friday = "2026-11-13"
    lab.state.update(us_last=friday, hk_last=friday, cn_last=friday)
    lab.state["restate"]["usQQQ"] = (friday, 0.99)
    lab.state["events"][("usQQQ", friday)] = {"FHcontent": "每股分配1美元", "hgcgContent": "", "cqr": friday}
    lab.clock.set(2026, 11, 14, 5, 30)
    assert ovs.cmd_capture(_args(lab.data_dir, "us", execute=True), clock=lab.clock) == 0
    batch = [r["body"] for r in _records(lab.data_dir, "us") if r["kind"] == "batch"][-1]
    assert batch["target_date"] == friday and batch["quotes"]["usQQQ"]["problem"] == "adjusted_series_suspected"
    assert batch["quotes"]["usSPY"]["problem"] == ""
    lab.clock.set(2026, 11, 14, 23, 58)
    assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True), clock=lab.clock) == 0
    history = LabStore(lab.data_dir, "candidate_lab_us").load_factor_history()
    assert not {T, "2026-11-12", friday} & set(history["usQQQ"])          # 到除息那一天为止都不出数
    assert {T, "2026-11-12", friday} <= set(history["usSPY"])


# ── 第三轮独立复审的回归 ──────────────────────────────────────────────
def test_an_unreadable_event_is_removed_even_when_recorded_closes_disagree(lab, capsys):
    """与记下的收盘对不上 + 那一天的除权信息认不得 + 中间价取不到,三样叠在一起:那一天的旧值照样拿掉。"""
    _backfill(lab, "us")
    assert _capture_us(lab) == 0                                         # 记下 11-11 核对过现价的收盘
    nxt = "2026-11-12"
    lab.state.update(us_last=nxt, hk_last=nxt, cn_last=nxt)
    lab.clock.set(2026, 11, 13, 23, 58)
    assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True), clock=lab.clock) == 0
    store = LabStore(lab.data_dir, "candidate_lab_us")
    kept = store.load_factor_history()["usQQQ"][T]
    assert nxt in store.load_factor_history()["usQQQ"]
    lab.state["restate"]["usQQQ"] = (nxt, 0.99)                          # 之前的收盘被改写,与 11-11 记下的对不上
    lab.state["events"][("usQQQ", nxt)] = {"FHcontent": "", "hgcgContent": "10送3"}       # 这一天的除权信息认不得
    lab.state["mid_error"] = base.InputError("中间价接口取不到: Timeout")
    capsys.readouterr()
    assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True), clock=lab.clock) == 0
    report = json.loads(capsys.readouterr().out.splitlines()[-1])["factor_history"]
    history = store.load_factor_history()
    assert nxt not in history["usQQQ"] and history["usQQQ"][T] == kept    # 明确不能用的拿掉;分不清的不动
    assert report["removed"] == 1 and "中间价" in report["fx_error"]


def test_a_frozen_leg_is_still_verified_after_the_etf_leaves_the_factor_list(lab, monkeypatch, capsys):
    """采样之后某只 ETF 被移出因子清单:已经冻结的预测照样按批次里记下的日线代码去取、去核,排除结果不变。"""
    _backfill(lab, "us")
    assert _capture_us(lab) == 0
    rows = _records(lab.data_dir, "us")
    fund = next(r["body"] for r in rows if r["kind"] == "fund_prediction")
    batch = next(r["body"] for r in rows if r["kind"] == "batch")
    late = sorted({leg for legs in fund["legs"].values() for leg in legs if leg in ov.US_ETF})[0]
    frozen = batch["quotes"][late]
    assert frozen["kind"] == "etf" and frozen["symbol"] == ov.US_ETF[late] and batch["quotes"]["usNDX"]["kind"] == "index"
    hit = {name for name, legs in fund["legs"].items() if late in legs}
    lab.state["events"][(late, T)] = {"FHcontent": "每股分配0.5美元", "hgcgContent": "", "cqr": T}
    monkeypatch.delitem(ov.US_ETF, late)                                 # 之后的版本把它移出了清单
    assert late not in ov.required_codes(ov.LABS["us"], {FUND_US: {"anchor": "usNDX"}})
    _write_cache(lab.data_dir, paired={FUND_US: T}, window_days=("2026-11-10",))
    lab.state["symbols"].clear()
    lab.clock.set(2026, 11, 12, 23, 58)
    assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True), clock=lab.clock) == 0
    pair = _pairs(lab.data_dir, "us")[0]
    assert set(pair["excluded"]) == hit and all(v == f"late_corporate_action:{late}" for v in pair["excluded"].values())
    assert lab.state["symbols"][late] == frozen["symbol"]                # 用的是批次里记下的日线代码


def test_a_frozen_leg_that_can_no_longer_be_fetched_is_unverified_not_forgotten(lab, monkeypatch, capsys):
    _backfill(lab, "us")
    assert _capture_us(lab) == 0
    fund = next(r["body"] for r in _records(lab.data_dir, "us") if r["kind"] == "fund_prediction")
    late = sorted({leg for legs in fund["legs"].values() for leg in legs if leg in ov.US_ETF})[0]
    hit = {name for name, legs in fund["legs"].items() if late in legs}
    monkeypatch.delitem(ov.US_ETF, late)
    lab.state["fail"] = {late}                                           # 而且现在已经取不到它的日线
    _write_cache(lab.data_dir, paired={FUND_US: T}, window_days=("2026-11-10",))
    lab.clock.set(2026, 11, 12, 23, 58)
    assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True), clock=lab.clock) == 0
    pair = _pairs(lab.data_dir, "us")[0]
    assert set(pair["excluded"]) == hit
    assert all(v == f"corporate_action_unverified:{late}" for v in pair["excluded"].values())


def test_recorded_closes_cover_the_whole_recomputed_range_not_just_recent_batches(lab, capsys):
    """对账用的收盘按日期范围从记录层取:要重算 30 个净值日,第 31 批之前记下的收盘也要拿来对。"""
    _backfill(lab, "us")
    lab.state.update(us_last=T, hk_last=T, cn_last=T)
    store = LabStore(lab.data_dir, "candidate_lab_us")
    span = ovs._span(date(2026, 11, 11), ovs.REPAIR_NAV_DAYS)
    base_day, first = span[0], span[1]
    assert not ov.day_status(ov.LABS["us"], first)["reason"]
    closes = {day: close for day, close, _info in ovs.fetch_kline(None, "usQQQ", 80)["rows"]}
    # 这段日子每天都采到过:各记一批(只带 usQQQ 当时核对过现价的收盘)
    entries = [("batch", {"target_date": day, "quotes": {"usQQQ": {**ov.fact_stub("usQQQ", day), "close": closes[day],
                                                                    "problem": ""}}})
               for day in span if day in closes]
    assert len(entries) > 30 and entries[0][1]["target_date"] == base_day        # 基期那天是倒数第 31 批之前的
    store.ledger().append(entries, now=lab.clock())
    evidence = ovs.RecordedCloses(store.ledger())
    assert base_day not in evidence.covering(T).get("usQQQ", {})          # 只要 11-11 之后的:基期那天不在里面
    assert base_day in evidence.covering(base_day)["usQQQ"]               # 要更早的:重读,拿得到
    assert base_day in evidence.covering(T)["usQQQ"]                      # 已经读过更早的范围:不重读,直接用
    before = store.load_factor_history()["usQQQ"][first]
    lab.state["restate"]["usQQQ"] = (first, 0.99)                # 供应商改成前复权:first 那天除息,之前的收盘全被调低
    lab.state["events"][("usQQQ", first)] = {"FHcontent": "每股分配1美元", "hgcgContent": "", "cqr": first}
    lab.clock.set(2026, 11, 12, 23, 58)
    assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True), clock=lab.clock) == 0
    assert store.load_factor_history()["usQQQ"][first] == before          # 基期那天的收盘对不上:这次还原不可信,原值不动


# ── 第四轮独立复审的回归 ──────────────────────────────────────────────
def test_a_frozen_leg_is_verified_under_its_frozen_bar_symbol_even_if_the_list_now_maps_it_elsewhere(lab, monkeypatch, capsys):
    """因子还在清单里,但日线代码换了:核冻结的预测用批次里记下的代码,训练历史用现在的代码,两边各取各的。"""
    _backfill(lab, "us")
    assert _capture_us(lab) == 0
    rows = _records(lab.data_dir, "us")
    fund = next(r["body"] for r in rows if r["kind"] == "fund_prediction")
    batch = next(r["body"] for r in rows if r["kind"] == "batch")
    late = sorted({leg for legs in fund["legs"].values() for leg in legs if leg in ov.US_ETF})[0]
    frozen_symbol, moved_symbol = batch["quotes"][late]["symbol"], "usMOVED.N"
    hit = {name for name, legs in fund["legs"].items() if late in legs}
    # 当时那个标的在采样之后才出现分红;现在清单里这个因子指向另一个日线代码(那边没有这次分红)
    lab.state["events_by_symbol"][(frozen_symbol, T)] = {"FHcontent": "每股分配0.5美元", "hgcgContent": "", "cqr": T}
    monkeypatch.setitem(ov.US_ETF, late, moved_symbol)
    _write_cache(lab.data_dir, paired={FUND_US: T}, window_days=("2026-11-10",))
    capsys.readouterr()
    lab.clock.set(2026, 11, 12, 23, 58)
    assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True), clock=lab.clock) == 0
    summary = json.loads(capsys.readouterr().out.splitlines()[-1])
    pair = _pairs(lab.data_dir, "us")[0]
    assert set(pair["excluded"]) == hit and all(v == f"late_corporate_action:{late}" for v in pair["excluded"].values())
    foreign = [code for code in ov.required_codes(ov.LABS["us"], {FUND_US: {"anchor": "usNDX"}}) if ov.market_of(code) != "cn"]
    assert summary["kline_requests"] == len(foreign) + 1                 # 同一个因子两个身份:多取一条
    assert LabStore(lab.data_dir, "candidate_lab_us").load_factor_history()[late][T] == _cny(late, T)   # 训练历史用现在的


def test_bar_identities_come_from_the_frozen_fact_first():
    assert ovs._identity("usQQQ") == ("us", "usQQQ.OQ")
    assert ovs._identity("usQQQ", {"market": "us", "symbol": "usOLD.N"}) == ("us", "usOLD.N")
    assert ovs._identity("usQQQ", {"market": "us"}) == ("us", "usQQQ.OQ")          # 旧记录缺日线代码:按现在的清单补
    assert ovs._identity("usGONE", {}) == ("", "")
    # 不知道去哪里取的身份:取不到,记 None(之后按没法核对排除),不抛出
    assert ovs._fetch_foreign(None, {("", ""): "usGONE"}, 5) == {("", ""): None}


def test_reconciliation_evidence_is_loaded_from_the_earliest_bar_actually_returned(lab):
    """对账用的收盘读多早,由实际取到的日线最早一行决定,不靠估一个余量。"""
    asked = []

    class Probe:
        def covering(self, since):
            asked.append(since)
            return {}

    earliest = ovs.fetch_kline(None, "usQQQ", 300)["rows"][0][0]
    ovs._history_inputs(None, ["usQQQ", "usSPY", "sh000300"], 300, recorded=Probe())
    assert asked == [earliest]
    asked.clear()
    lab.state.update(us_last=T, hk_last=T, cn_last=T)
    first_of_five = ovs.fetch_kline(None, "usQQQ", ovs.CAPTURE_KLINE_COUNT)["rows"][0][0]
    ovs.fetch_facts(None, ov.LABS["us"], ["usQQQ", "usSPY", "hkHSI", "sh000300"], date(2026, 11, 11), T, Probe())
    assert asked == [min(first_of_five, ovs.fetch_kline(None, "hkHSI", ovs.CAPTURE_KLINE_COUNT)["rows"][0][0])]


def _evidence_far_back(lab, store):
    '记一批很早的旁证。'
    d0, d1 = "2026-01-12", "2026-01-13"
    closes = {day: close for day, close, _info in ovs.fetch_kline(None, "usQQQ", 400)["rows"]}
    store.ledger().append([("batch", {"target_date": d0, "quotes": {
        "usQQQ": {**ov.fact_stub("usQQQ", d0), "close": closes[d0], "problem": ""}}})], now=lab.clock())
    for code in ("usQQQ", "usSPY"):
        lab.state["events"][(code, d1)] = {"FHcontent": "每股分配1美元", "hgcgContent": "", "cqr": d1}
    lab.state["reference"] = "down"
    return d1


def test_backfill_reconciles_against_evidence_far_back_in_the_returned_bars(lab, capsys):
    """回填 300 个净值日:十个月前记下的一场收盘也拿得到,它证实了次日那次分红之前日线没被复权过。"""
    store = LabStore(lab.data_dir, "candidate_lab_us")
    d1 = _evidence_far_back(lab, store)
    _backfill(lab, "us")
    summary = json.loads(capsys.readouterr().out)
    history = store.load_factor_history()
    assert history["usQQQ"][d1] > _cny("usQQQ", d1) + 0.5                # 有旁证:照常把分红还原进去
    # 同一天分红、但没有旁证的 usSPY 只能靠对照序列,而对照序列取不到:到那一天为止都不出数,只写它之后的
    assert summary["failed_factor_reasons"] == {} and summary["partial_factor_reasons"] == {"usSPY": "dividend_basis_unverified"}
    assert min(history["usSPY"]) == "2026-01-14" and history["usSPY"]["2026-01-14"] == _cny("usSPY", "2026-01-14")
    assert summary["reference_requests"] == 1 and lab.state["reference_calls"] == ["usSPY"]


def test_nightly_refill_of_a_short_history_factor_reconciles_the_same_way(lab, capsys):
    _backfill(lab, "us")
    store = LabStore(lab.data_dir, "candidate_lab_us")
    history = store.load_factor_history()
    history["usQQQ"] = dict(sorted(history["usQQQ"].items())[-10:])      # 历史太短:每晚会回填一整段
    store.save_factor_history(history, lab.clock())
    d1 = _evidence_far_back(lab, store)
    capsys.readouterr()
    lab.clock.set(2026, 11, 11, 23, 58)
    assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True), clock=lab.clock) == 0
    report = json.loads(capsys.readouterr().out.splitlines()[-1])["factor_history"]
    history = store.load_factor_history()
    assert len(history["usQQQ"]) > 100 and history["usQQQ"][d1] > _cny("usQQQ", d1) + 0.5
    assert report["failed_codes"] == {} and report["reference_requests"] == 0     # usSPY 的那次分红不在每晚重算的范围里


DIVIDEND = {"FHcontent": "每股分配1美元", "hgcgContent": ""}


def test_backfilled_dividends_are_checked_against_the_forward_adjusted_series(lab, capsys):
    """首次回填没有任何采样旁证:有分红的 ETF 另取前复权对照序列,核得上才把分红还原进历史。"""
    day = "2026-06-15"
    lab.state["events"][("usQQQ", day)] = DIVIDEND
    lab.state["events"][("usSPY", day)] = DIVIDEND
    lab.state["restate"]["usSPY"] = (day, 0.99)                 # usSPY 的日线已经被换成前复权价
    _backfill(lab, "us")
    summary = json.loads(capsys.readouterr().out)
    history = LabStore(lab.data_dir, "candidate_lab_us").load_factor_history()
    assert summary["reference_requests"] == 2 and sorted(lab.state["reference_calls"]) == ["usQQQ", "usSPY"]
    assert history["usQQQ"][day] > _cny("usQQQ", day) + 0.5              # 不复权:分红还原进去了
    assert summary["failed_factor_reasons"] == {"usSPY": "adjusted_series_suspected"} and "usSPY" not in history


@pytest.mark.parametrize("mode, reason", [("down", "dividend_basis_unverified"), ("same_as_bars", "adjusted_series_suspected")])
def test_a_missing_or_useless_reference_fails_safe(lab, capsys, mode, reason):
    """对照序列取不到、或者与日线一模一样(供应商的两个序列口径变了):宁可不出数,也不把分红算进去。"""
    day = "2026-06-15"
    lab.state["events"][("usQQQ", day)] = DIVIDEND
    lab.state["reference"] = mode
    _backfill(lab, "us")
    summary = json.loads(capsys.readouterr().out)
    history = LabStore(lab.data_dir, "candidate_lab_us").load_factor_history()
    if mode == "down":                       # 没法核:到分红那一天为止都不出数,只写它之后的
        assert summary["partial_factor_reasons"] == {"usQQQ": reason} and summary["failed_factor_reasons"] == {}
        assert min(history["usQQQ"]) == "2026-06-16" and history["usQQQ"]["2026-06-16"] == _cny("usQQQ", "2026-06-16")
        assert min(history["usSPY"]) < "2026-03-01"                       # 没有这类分红的照常回填一整段
    else:                                    # 对照显示已经复权过:整条不用
        assert summary["failed_factor_reasons"] == {"usQQQ": reason} and "usQQQ" not in history


def test_capture_on_an_ex_dividend_day_needs_evidence_or_the_reference(lab, capsys):
    _backfill(lab, "us")
    lab.state["events"][("usQQQ", T)] = DIVIDEND                        # 采样那一场 usQQQ 除息;之前一场都没采到过
    lab.state["reference_calls"].clear()
    assert _capture_us(lab) == 0
    batch = next(r["body"] for r in _records(lab.data_dir, "us") if r["kind"] == "batch")
    fact = batch["quotes"]["usQQQ"]
    assert fact["problem"] == "" and fact["basis"] == "reference" and fact["cash"] == 1.0
    assert batch["fetch"]["reference_requests"] == 1 and lab.state["reference_calls"] == ["usQQQ"]
    assert "basis" not in batch["quotes"]["usSPY"]
    # 下一场又除息:上一场已经采到过、收盘对得上,不用再取对照序列
    nxt = "2026-11-12"
    lab.state.update(us_last=nxt, hk_last=nxt, cn_last=nxt)
    lab.state["events"][("usQQQ", nxt)] = DIVIDEND
    lab.state["reference"] = "down"
    lab.clock.set(2026, 11, 13, 5, 30)
    assert ovs.cmd_capture(_args(lab.data_dir, "us", execute=True), clock=lab.clock) == 0
    batch = [r["body"] for r in _records(lab.data_dir, "us") if r["kind"] == "batch"][-1]
    assert batch["quotes"]["usQQQ"]["problem"] == "" and batch["quotes"]["usQQQ"]["basis"] == "recorded"
    assert batch["fetch"]["reference_requests"] == 0 and lab.state["reference_calls"] == ["usQQQ"]


def test_capture_without_evidence_or_reference_does_not_use_the_dividend_day(lab, capsys):
    _backfill(lab, "us")
    lab.state["events"][("usQQQ", T)] = DIVIDEND
    lab.state["reference"] = "down"
    assert _capture_us(lab) == 0
    batch = next(r["body"] for r in _records(lab.data_dir, "us") if r["kind"] == "batch")
    assert batch["quotes"]["usQQQ"]["problem"] == "dividend_basis_unverified"
    assert batch["fetch"]["failed_requests"] == 1 and batch["quotes"]["usSPY"]["problem"] == ""
    fund = next(r["body"] for r in _records(lab.data_dir, "us") if r["kind"] == "fund_prediction")
    assert all("usQQQ" not in legs for legs in fund["legs"].values())    # 用到它的候选当天不出预测


def test_domestic_bars_that_skip_a_trading_day_are_not_used_in_the_overseas_labs(lab, capsys):
    """境内因子的日线里缺了一行(停牌):次日那一格不写,已经写过的拿掉。"""
    lab.state["drop"] = {("sh000300", "2026-11-06")}            # 假日线:这一天的上一行不是上一个交易日
    _backfill(lab, "us")
    store = LabStore(lab.data_dir, "candidate_lab_us")
    history = store.load_factor_history()
    assert history["sh000300"]["2026-11-06"] is None and history["sh000300"]["2026-11-05"] is not None
    history["sh000300"]["2026-11-06"] = 9.99                    # 以前的版本写进去过
    history["sh000300"].pop("2026-11-10")                       # 另有一个采样缺口,触发每晚补缺
    store.save_factor_history(history, lab.clock())
    lab.clock.set(2026, 11, 11, 23, 58)
    assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True), clock=lab.clock) == 0
    history = store.load_factor_history()
    assert history["sh000300"]["2026-11-06"] is None and history["sh000300"]["2026-11-10"] == _rate("sh000300", "2026-11-10")


# ── 第六轮独立复审的回归 ──────────────────────────────────────────────
@pytest.mark.parametrize("whole_series_problem", ["adjusted_series_suspected", "close_mismatch"])
def test_definitely_unusable_days_are_removed_even_when_the_whole_series_is_refused(lab, capsys, whole_series_problem):
    """一条日线今晚整条不能用(对照显示已复权、或没核上是不复权序列),它里面明确不能用的日子照样把已有的值拿掉。"""
    _backfill(lab, "us")
    store = LabStore(lab.data_dir, "candidate_lab_us")
    bad_day = "2026-11-05"
    assert bad_day in store.load_factor_history()["usQQQ"]
    lab.state["events"][("usQQQ", bad_day)] = {"FHcontent": "", "hgcgContent": "10送3"}      # 这一天的除权信息认不得
    if whole_series_problem == "adjusted_series_suspected":
        lab.state["events"][("usQQQ", "2026-11-09")] = DIVIDEND                              # 另有一次分红要对照,
        lab.state["restate"]["usQQQ"] = ("2026-11-09", 0.99)                                 # 而日线已被前复权
    else:
        lab.state["mismatch"] = {"usQQQ"}                                                    # 最后一行与昨收都对不上
    lab.state["mid_error"] = base.InputError("中间价接口取不到: Timeout")
    lab.clock.set(2026, 11, 11, 23, 58)
    assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True), clock=lab.clock) == 0
    report = json.loads(capsys.readouterr().out.splitlines()[-1])["factor_history"]
    history = store.load_factor_history()
    assert report["failed_codes"] == {"usQQQ": whole_series_problem} and report["removed"] == 1
    assert bad_day not in history["usQQQ"] and "2026-11-04" in history["usQQQ"] and "2026-11-06" in history["usQQQ"]


def test_a_domestic_factor_with_no_usable_bar_still_gets_its_unusable_days_marked(lab, capsys):
    """境内因子的日线一天能用的都没有:算取不到,但日线说明不能用的日子照样标出来,旧值不留。"""
    _backfill(lab, "us")
    store = LabStore(lab.data_dir, "candidate_lab_us")
    days = [day for day in sorted(store.load_factor_history()["sh000300"])][-40:]
    lab.state["drop"] = {("sh000300", day) for day in _cn_days("2026-11-10", 400)}           # 假日线:每一天都不能用
    history = store.load_factor_history()
    history["sh000300"].pop(days[-1])                                                        # 制造一个缺口,触发每晚补缺
    store.save_factor_history(history, lab.clock())
    lab.clock.set(2026, 11, 11, 23, 58)
    assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True), clock=lab.clock) == 0
    report = json.loads(capsys.readouterr().out.splitlines()[-1])["factor_history"]
    history = store.load_factor_history()
    assert report["failed_codes"] == {"sh000300": "no_rows"} and report["removed"] > 20
    assert history["sh000300"][days[-2]] is None and history["sh000300"][days[-1]] is None


def test_a_resume_day_is_not_ingested_after_the_halt_batch_leaves_the_recent_window(lab, capsys):
    """整条流程:停牌那一批之后又采了 30 批,它刚滚出最近 30 批;复牌那一天的涨跌仍然不并进训练历史。"""
    _backfill(lab, "us")
    store = LabStore(lab.data_dir, "candidate_lab_us")
    days = _cn_days("2026-11-10", 31)                           # 31 个交易日:第 1 天停牌,第 2 天复牌
    good = {"market": "cn", "price": 101.0, "prev_close": 100.0, "change_pct": 1.0, "problem": ""}
    entries = [("batch", {"target_date": days[0], "quotes": {"sh513100": {"market": "cn", "problem": "stale_quote"}}})]
    entries += [("batch", {"target_date": day, "quotes": {"sh513100": dict(good)}}) for day in days[1:]]
    store.ledger().append(entries, now=lab.clock())
    history = store.load_factor_history()
    history.pop("sh513100", None)
    store.save_factor_history(history, lab.clock())
    lab.clock.set(2026, 11, 10, 23, 58)
    assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True, no_network=True), clock=lab.clock) == 0
    history = store.load_factor_history()["sh513100"]
    assert days[1] not in history and history[days[2]] == 1.0 and len(history) == 29


# ── 第七轮独立复审的回归 ──────────────────────────────────────────────
def test_existing_values_before_an_unsettled_dividend_are_left_alone(lab, capsys):
    """主序列被换成前复权价、对照又取不到:分红之前那些日子的旧值不被改写(它们的「涨跌」也已经失真),只写分红之后的。"""
    _backfill(lab, "us")
    store = LabStore(lab.data_dir, "candidate_lab_us")
    before = dict(store.load_factor_history()["usQQQ"])
    day = "2026-11-09"
    lab.state["events"][("usQQQ", day)] = DIVIDEND
    lab.state["restate"]["usQQQ"] = (day, 0.9)                  # 之前的收盘整体被改写(幅度够大,比值也跟着变)
    lab.state["reference"] = "down"
    lab.clock.set(2026, 11, 11, 23, 58)
    assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True), clock=lab.clock) == 0
    report = json.loads(capsys.readouterr().out.splitlines()[-1])["factor_history"]
    after = store.load_factor_history()["usQQQ"]
    assert report["partial_codes"] == {"usQQQ": "dividend_basis_unverified"} and report["failed_codes"] == {}
    assert all(after[d] == before[d] for d in before if d <= day)        # 到分红那一天为止:原值一个没动
    assert after["2026-11-10"] == before["2026-11-10"] == _cny("usQQQ", "2026-11-10")


def test_a_split_in_an_unverified_last_bar_is_kept_for_the_reference_check(lab, monkeypatch):
    """经由每晚任务用的同一个函数:最后一行价格没核上,但它那天的并股照样用于折算对照价,不把正常的日线误判成已复权。"""
    rows = [("2026-11-09", 10.0, None), ("2026-11-10", 9.9, {"FHcontent": "每股分配0.1美元", "hgcgContent": ""}),
            ("2026-11-11", 99.0, {"FHcontent": "", "hgcgContent": "每10股合并成1股"})]
    series = {"rows": rows, "qt": {"price": 98.0, "prev_close": 9.9, "date": "20261111", "time": "1200"}}
    monkeypatch.setattr(ovs, "fetch_reference", lambda session, code, count, **kw: {"2026-11-09": 99.0, "2026-11-10": 99.0})
    out = ovs._history_inputs(None, ["usQQQ"], 5, parsed={"usQQQ": series})
    assert out["failed"] == {} and out["partial"] == {} and out["local"] == {"usQQQ": {"2026-11-10": 0.0}}


# ── 第二来源交叉核对(v1.15.2 补做;开关与境内记账台同一个,缺省关闭) ─────────────────

def _jsonp(rows):
    body = ",".join(f'{{"d":"{day}","c":"{close}"}}' for day, close in rows)
    return f"/*x*/ var _x=([{body}]);".encode()


def test_second_source_is_off_by_default_and_changes_nothing(lab, capsys):
    _backfill(lab, "us")
    capsys.readouterr()
    lab.clock.set(2026, 11, 12, 23, 58)
    assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True), clock=lab.clock) == 0
    summary = json.loads(capsys.readouterr().out)
    assert "second_source" not in summary
    assert not (lab.data_dir / "candidate_lab_us" / "second_source.json").exists()


def test_cross_check_masks_the_nav_days_whose_sessions_disagree(monkeypatch):
    us_lab = ov.LABS["us"]
    us_days, hk_days = _us_days("2026-11-10", 40), _hk_days("2026-11-11", 40)
    parsed = {"usNDX": {"rows": [(day, 100.0 + index, None) for index, day in enumerate(us_days)]},
              "hkHSI": {"rows": [(day, 200.0 + index, None) for index, day in enumerate(hk_days)]}}
    bad = us_days[-5]
    second_us = [(day, close + (1.0 if day == bad else 0.0)) for day, close, _info in parsed["usNDX"]["rows"]]
    hk_quote = (f'var hq_str_rt_hkHSI="HSI,x,1,{200.0 + len(hk_days) - 2},1,1,{200.0 + len(hk_days) - 1},0,0,0,0,0,0,0,0,0,0,'
                f'{hk_days[-1].replace("-", "/")},16:08:30,,,,,,";').encode("gbk")
    cn_days = _cn_days("2026-11-11", 12)
    cn_bars = json.dumps([{"day": day, "close": f"{4.0 + index * 0.04:.3f}"} for index, day in enumerate(cn_days)])
    cn_rates = {day: round((4.0 + index * 0.04) / (4.0 + (index - 1) * 0.04) * 100 - 100, 4)
                for index, day in enumerate(cn_days) if index}
    cn_bad = cn_days[-3]
    history = {"sh513100": {**cn_rates, cn_bad: cn_rates[cn_bad] + 0.5}}
    local = datetime(2026, 11, 12, 23, 57)
    calls = []

    def fake_get(session, url, *, params=None, referer=None, form=None):
        calls.append((url, dict(params or {})))
        if "CN_MarketDataService" in url:
            return cn_bars.encode()
        return _jsonp(second_us) if "US_MinKService" in url else hk_quote

    monkeypatch.setattr(base, "_get", fake_get)
    monkeypatch.setattr(ovs.time, "sleep", lambda seconds: None)
    state = ovs.second_source.empty_state()
    summary = ovs._cross_check(object(), us_lab, state, ["usNDX", "hkHSI", "sh513100"], parsed,
                               date(2026, 11, 11), date(2026, 11, 12), history=history, local=local)
    assert summary["requests"] == 4 and summary["checked_codes"] == 3 and summary["unavailable"] == []
    assert calls[0][1] == {"symbol": ".ndx", "___qn": "3"}
    assert calls[1][0] == ovs.second_source.HK_BARS_URL and calls[1][1]["secid"] == "100.HSI", "港股指数先问历史日线"
    assert "rt_hkHSI" in calls[2][0], "历史日线给的不是日线:退回实时行情"
    assert calls[3][1]["symbol"] == "sh513100", "这个实例里的境内因子走境内记账台的同一段"
    hit = sorted(state["excluded"]["usNDX"])
    assert summary["mismatched"] == {"usNDX": hit, "sh513100": [cn_bad]} and 1 <= len(hit) <= 2
    assert all(state["excluded"]["usNDX"][day]["session"] == bad for day in hit)
    assert sorted(state["excluded"]["sh513100"]) == [cn_bad], "境内因子比的是涨跌幅"
    assert "hkHSI" not in state["excluded"] and state["checked"] == {
        "usNDX": "2026-11-12", "hkHSI": "2026-11-12", "sh513100": "2026-11-12"}
    assert summary["uncovered"] == [] and summary["excluded_days"] == len(hit) + 1
    assert ovs.second_source.masked(history, state)["sh513100"][cn_bad] is None
    # 训练时遮掉这些净值日,落盘用的那份不动
    history = {"usNDX": {day: 0.5 for day in hit} | {"2026-11-11": 0.7}}
    masked = ovs.second_source.masked(history, state)
    assert all(masked["usNDX"][day] is None for day in hit) and masked["usNDX"]["2026-11-11"] == 0.7
    assert all(history["usNDX"][day] == 0.5 for day in hit)
    # 下一晚来源改对了:恢复使用
    second_us[:] = [(day, close) for day, close, _info in parsed["usNDX"]["rows"]]
    ovs._cross_check(object(), us_lab, state, ["usNDX"], parsed, date(2026, 11, 11), date(2026, 11, 12),
                     history={}, local=local)
    assert "usNDX" not in state["excluded"]


def test_cross_check_survives_a_dead_second_source_and_lists_uncovered_factors(monkeypatch):
    def dead(*args, **kwargs):
        raise base.InputError("假:第二来源取不到")

    monkeypatch.setattr(base, "_get", dead)
    monkeypatch.setattr(ovs.time, "sleep", lambda seconds: None)
    state = ovs.second_source.empty_state()
    parsed = {"usNDX": {"rows": [("2026-11-10", 100.0, None)]}}
    summary = ovs._cross_check(object(), ov.LABS["us"], state, ["usNDX", "hkHSI", "sh513100"], parsed,
                               date(2026, 11, 11), date(2026, 11, 12), history={},
                               local=datetime(2026, 11, 12, 23, 57))
    assert summary["checked_codes"] == 0 and sorted(summary["unavailable"]) == ["hkHSI", "sh513100", "usNDX"]
    assert summary["requests"] == 4, "美股日线、港股历史日线、港股实时行情、境内日线各问一次"
    assert state["checked"] == {} and state["excluded"] == {}, "取不到的下次再核,不记成核过"


def test_nightly_with_the_switch_on_records_the_state_without_breaking_the_night(lab, capsys, monkeypatch):
    _backfill(lab, "us")
    capsys.readouterr()
    monkeypatch.setenv(base.SECOND_SOURCE_ENV, base.SECOND_SOURCE_CHECK)
    lab.clock.set(2026, 11, 12, 23, 58)
    assert ovs.cmd_nightly(_args(lab.data_dir, "us", execute=True), clock=lab.clock) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["result"] == "done" and "second_source" in summary
    assert summary["second_source"]["mismatched"] == {}
    state = json.loads((lab.data_dir / "candidate_lab_us" / "second_source.json").read_text(encoding="utf-8"))
    assert state["source"] == "sina_us_daily_bars+eastmoney_hk_daily_bars+sina_hk_realtime_quote+sina_daily_bars"
    assert state["excluded"] == {}
    assert ovs.cmd_verify(_args(lab.data_dir, "us", replay=True)) == 0


# ── 离线验证接海外实例(v1.15.2 补做) ──────────────────────────────────────────

def test_offline_validation_replays_an_overseas_lab(lab, capsys, tmp_path):
    """港股、美股截面的训练历史本来就是按净值日存的人民币口径涨跌:重放直接用它,训练与预测调各自实例的函数。"""
    vo = _load("valuation_offline")
    _backfill(lab, "us")
    capsys.readouterr()
    out = tmp_path / "panel_us.json"
    before = sorted(str(path) for path in Path(lab.data_dir).rglob("*") if path.is_file())
    assert vo.main(["--data-dir", str(lab.data_dir), "replay", "--lab", "us", "--days", "12", "--retrain-every", "6",
                    "--out", str(out)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["lab"] == "us" and report["kind_of_evidence"] == "replay_not_forward" and report["rows"] > 0
    assert "lab_ov_track_unit" in report["candidates"]
    assert sorted(str(path) for path in Path(lab.data_dir).rglob("*") if path.is_file()) == before, "不写数据目录"
    payload = json.loads(out.read_text(encoding="utf-8"))
    from core.valuation import offline
    assert offline.candidate_names(payload["panel"])[0] == "lab_ov_track_unit", "候选按海外实例自己的先后排"
    row = next(iter(payload["panel"].values()))[0]
    store = LabStore(lab.data_dir, "candidate_lab_us")
    assert row["preds"]["lab_ov_track_unit"] == store.load_factor_history()["usNDX"][row["day"]], \
        "系数 1 的对照 = 锚当天的人民币口径涨跌"
    assert row["baseline"] == row["preds"]["lab_ov_track_unit"]
    rc = vo.main(["--data-dir", str(lab.data_dir), "trial", "--lab", "us", "--kind", "clearly_worse",
                  "--panel", str(out)])
    trial = json.loads(capsys.readouterr().out)
    assert rc == (0 if trial["passed"] else 1) and trial["lab"] == "us" and trial["replications"] == 5
    assert vo.main(["--data-dir", str(lab.data_dir), "sealed", "--lab", "us", "--panel", str(out)]) == 0
    assert json.loads(capsys.readouterr().out)["freeze_date"] == "2026-11-12"
    # 重放文件是美股截面的:拿去当别的实例用,拒绝
    assert vo.main(["--data-dir", str(lab.data_dir), "sealed", "--lab", "hk", "--panel", str(out)]) == 2
    assert vo.main(["--data-dir", str(lab.data_dir), "sealed", "--panel", str(out)]) == 2
    # 港股截面还没有回填:输入不可用
    assert vo.main(["--data-dir", str(lab.data_dir), "replay", "--lab", "hk"]) == 2
    capsys.readouterr()


def _hk_quote(day, close, prev_close):
    return (f'var hq_str_rt_hkHSI="HSI,x,1,{prev_close},1,1,{close},0,0,0,0,0,0,0,0,0,0,'
            f'{day.replace("-", "/")},16:08:30,,,,,,";').encode("gbk")


def _hk_parsed(days, start=200.0):
    return {"hkHSI": {"rows": [(day, start + index, None) for index, day in enumerate(days)]}}


def test_hk_nightly_checks_the_session_that_closed_today(monkeypatch):
    """Review 第二轮 P1-4:港股截面夜间任务时当天那一场已经收市,第二来源的「当天 + 上一场」能组成一个净值日。"""
    hk_lab = ov.LABS["hk"]
    days = _hk_days("2026-11-12", 5)
    quote = _hk_quote(days[-1], 206.0, 205.0)                 # 两场都与本机(203、204)对不上
    monkeypatch.setattr(base, "_get", lambda *args, **kwargs: quote)
    monkeypatch.setattr(ovs.time, "sleep", lambda seconds: None)
    state = ovs.second_source.empty_state()
    summary = ovs._cross_check(object(), hk_lab, state, ["hkHSI"], _hk_parsed(days), date(2026, 11, 12),
                               date(2026, 11, 12), history={}, local=datetime(2026, 11, 12, 23, 54))
    assert summary["checked_codes"] == 1 and summary["checked_days"] >= 1 and summary["insufficient"] == []
    assert "2026-11-12" in summary["mismatched"]["hkHSI"] and "2026-11-12" in state["excluded"]["hkHSI"]
    assert state["closes"]["hkHSI"] == {days[-2]: 205.0, days[-1]: 206.0}


def _hk_bars(code, rows):
    return json.dumps({"rc": 0, "data": {"code": code, "klines": [f"{day},{close}" for day, close in rows]}}).encode()


def test_hk_index_uses_the_daily_bar_source_first_and_checks_a_whole_window(monkeypatch):

    hk_lab = ov.LABS["hk"]
    days = _hk_days("2026-11-12", 12)
    parsed = _hk_parsed(days)
    bad = days[-4]
    rows = [(day, close + (3.0 if day == bad else 0.0)) for day, close, _info in parsed["hkHSI"]["rows"]]
    calls = []

    def fake_get(session, url, *, params=None, referer=None, form=None):
        calls.append((url, dict(params or {}), referer))
        return _hk_bars("HSI", rows)

    monkeypatch.setattr(base, "_get", fake_get)
    monkeypatch.setattr(ovs.time, "sleep", lambda seconds: None)
    state = ovs.second_source.empty_state()
    summary = ovs._cross_check(object(), hk_lab, state, ["hkHSI"], parsed, date(2026, 11, 12),
                               date(2026, 11, 12), history={}, local=datetime(2026, 11, 12, 23, 54))
    assert len(calls) == 1 and summary["requests"] == 1, "不再问实时行情"
    assert calls[0][0] == ovs.second_source.HK_BARS_URL and calls[0][2] == ovs.second_source.HK_BARS_REFERER
    assert calls[0][1]["secid"] == "100.HSI" and calls[0][1]["fqt"] == "0"
    assert summary["checked_codes"] == 1 and summary["unavailable"] == [] and summary["insufficient"] == []
    assert all(state["excluded"]["hkHSI"][day]["session"] == bad for day in summary["mismatched"]["hkHSI"])
    assert summary["mismatched"]["hkHSI"], "几天前那一场对不上也能核出来(实时行情只有最新两场,核不到)"
    assert sorted(state["closes"]["hkHSI"]) == days, "取到的一段都记进状态"
    assert state["checked"] == {"hkHSI": "2026-11-12"}


def test_hk_daily_bars_drop_the_session_that_has_not_closed(monkeypatch):
    hk_lab = ov.LABS["hk"]
    days = _hk_days("2026-11-12", 6)
    parsed = _hk_parsed(days)
    rows = [(day, close) for day, close, _info in parsed["hkHSI"]["rows"]]
    rows[-1] = (rows[-1][0], 999.0)                              # 盘中现价,不是收盘
    monkeypatch.setattr(base, "_get", lambda *args, **kwargs: _hk_bars("HSI", rows))
    monkeypatch.setattr(ovs.time, "sleep", lambda seconds: None)
    state = ovs.second_source.empty_state()
    summary = ovs._cross_check(object(), hk_lab, state, ["hkHSI"], parsed, date(2026, 11, 12),
                               date(2026, 11, 12), history={}, local=datetime(2026, 11, 12, 15, 0))
    assert days[-1] not in state["closes"]["hkHSI"] and summary["mismatched"] == {}


def test_hk_index_without_a_registered_bar_code_goes_straight_to_the_realtime_quote(monkeypatch):
    hk_lab = ov.LABS["hk"]
    days = _hk_days("2026-11-12", 5)
    parsed = {"hkHSNEW": {"rows": [(day, 200.0 + index, None) for index, day in enumerate(days)]}}
    calls = []

    def fake_get(session, url, *, params=None, referer=None, form=None):
        calls.append(url)
        return _hk_quote(days[-1], 204.0, 203.0).replace(b"rt_hkHSI", b"rt_hkHSNEW")

    monkeypatch.setattr(base, "_get", fake_get)
    monkeypatch.setattr(ovs.time, "sleep", lambda seconds: None)
    state = ovs.second_source.empty_state()
    summary = ovs._cross_check(object(), hk_lab, state, ["hkHSNEW"], parsed, date(2026, 11, 12),
                               date(2026, 11, 12), history={}, local=datetime(2026, 11, 12, 23, 54))
    assert len(calls) == 1 and "rt_hkHSNEW" in calls[0], "没登记日线代码的指数只问实时行情"
    assert summary["requests"] == 1 and summary["unavailable"] == [], "实时行情给了这只指数的两场收盘"
    assert state["closes"]["hkHSNEW"][days[-2]] == 203.0


def test_hk_close_is_not_final_before_the_market_has_closed(monkeypatch):
    hk_lab = ov.LABS["hk"]
    days = _hk_days("2026-11-12", 5)
    monkeypatch.setattr(base, "_get", lambda *args, **kwargs: _hk_quote(days[-1], 999.0, 203.0))
    monkeypatch.setattr(ovs.time, "sleep", lambda seconds: None)
    state = ovs.second_source.empty_state()
    summary = ovs._cross_check(object(), hk_lab, state, ["hkHSI"], _hk_parsed(days), date(2026, 11, 12),
                               date(2026, 11, 12), history={}, local=datetime(2026, 11, 12, 15, 0))
    assert state["closes"]["hkHSI"] == {days[-2]: 203.0}, "当天还没收市的现价不记"
    assert summary["insufficient"] == ["hkHSI"] and state["checked"] == {} and state["excluded"] == {}


def test_us_lab_hk_factor_is_covered_once_the_history_reaches_its_target(monkeypatch):
    """美股截面的目标净值日落后一天:只有最新两场时凑不齐就报 insufficient、不记成核过;攒够之后照常核。"""
    us_lab = ov.LABS["us"]
    monkeypatch.setattr(ovs.time, "sleep", lambda seconds: None)
    days = _hk_days("2026-11-13", 8)
    parsed = _hk_parsed(days)
    closes = {day: close for day, close, _info in parsed["hkHSI"]["rows"]}
    legs = ovs._nav_legs(us_lab, "hk", ovs._span(date(2026, 11, 12), ovs.REPAIR_NAV_DAYS))
    target = max(day for day, pair in legs.items() if pair[0] <= days[-1])
    leg, prev = legs[target]
    later = days[days.index(leg) + 1]
    state = ovs.second_source.empty_state()
    monkeypatch.setattr(base, "_get", lambda *args, **kwargs: _hk_quote(later, closes[later], closes[leg]))
    first = ovs._cross_check(object(), us_lab, state, ["hkHSI"], parsed, date(2026, 11, 12), date(2026, 11, 13),
                             history={}, local=datetime(2026, 11, 13, 23, 57))
    assert first["insufficient"] == ["hkHSI"] and state["checked"] == {}, "目标净值日的上一场还没有第二来源"
    state["closes"]["hkHSI"][prev] = closes[prev]             # 前一晚取到的那一场(攒下来的历史)
    second = ovs._cross_check(object(), us_lab, state, ["hkHSI"], parsed, date(2026, 11, 12),
                              date(2026, 11, 13), history={}, local=datetime(2026, 11, 13, 23, 57))
    assert second["insufficient"] == [] and second["checked_days"] >= 1 and second["mismatched"] == {}
    assert state["checked"] == {"hkHSI": "2026-11-13"}
