"""人民币互认份额 · 估值引擎与官净流影子：同日官净复用、影子重启续接、标签更正、参照指数资格。仅用虚构份额与离线数据。"""
import copy
import json
from decimal import Decimal

import pytest

from core import config, hk_mutual, mutual_identity
from core.data import FETCHER
from core.engine import monitor as monitor_mod
from core.engine import official_fetch
from core.engine import official_stream as osm
from core.engine.monitor import LiveMonitorEngine
from core.valuation import evaluation

CNY = "968998"
PLAIN = "990001"
D = Decimal
SRC = {mutual_identity.OFFICIAL_SOURCE_KEY: mutual_identity.OFFICIAL_SOURCE}
READY = {"algo_id": "INDEX", "anchor": "hkHSI", "desc": "示例参照", "anchor_source": "manual", "fx_hedged": True}


def verified(day="2025-01-08", nav="1.2100", base_day="2025-01-07", base_nav="1.2000", rate=0.8333, window=None):
    act = {"date": day, "nav": D(nav), "ljjz": None, "rate": rate, "base_nav": D(base_nav), "base_date": base_day,
           **SRC}
    act["official_window"] = window if window is not None else {base_day.replace("-", ""): 0.0,
                                                                  day.replace("-", ""): rate}
    return act


def pending(reason, day="2025-01-08", nav="1.2100", window=None):
    act = {"date": day, "nav": D(nav), "ljjz": None, "rate": None, "rate_pending": reason, **SRC}
    act["official_window"] = window if window is not None else {"20250107": 0.0, day.replace("-", ""): None}
    return act


# ── 06 同日官净：互认份额不再整份沿用旧记录 ───────────────────────────────────────

@pytest.mark.parametrize("reason", ["coverage", "boundary", "dividend"])
def test_pending_mutual_record_is_returned_as_fetched(reason, monkeypatch):
    fetched = pending(reason)
    monkeypatch.setattr(FETCHER, "get_nav_raw", lambda code, page_size=3: [{"FSRQ": "2025-01-08"}])
    monkeypatch.setattr(official_fetch, "parse_official_records",
                        lambda records, today, mutual: (copy.deepcopy(fetched), {"unusable": ()}))
    engine = LiveMonitorEngine()
    # 盘上与进程里都有同一净值日、同一单价的已核实版本，但前值可能已被修正：不能整份拿来顶替。
    old = verified(base_nav="1.1900", rate=1.6807)
    engine._nav_cache[CNY] = old
    engine._nav_cache_ts[CNY] = 0
    got = engine.get_actual_nav(CNY, cache={CNY: {"actual": copy.deepcopy(old)}})
    assert got == fetched
    poll = engine._nav_polls[CNY]
    # 不进普通基金的涨幅等待期；净值照常给出，五分钟后按短周期重取。
    assert poll.deadline_m is None and poll.retry_m is None
    assert engine._official_ttl(got) == engine._NAV_CACHE_TTL_STALE


def test_same_mutual_nav_special_case_is_gone():
    assert not hasattr(monitor_mod, "_same_mutual_nav")


# ── 07 / 10 影子：重取间隔与主流程同一套，重启后不丢待核状态 ───────────────────────

@pytest.fixture
def fresh_ttl(monkeypatch):
    # 净值日按「此刻已是最新」处理：普通情况下是 24 小时长周期。
    monkeypatch.setattr(LiveMonitorEngine, "_nav_cache_ttl", lambda self, day: self._NAV_CACHE_TTL_FRESH)


class Clock:
    def __init__(self):
        self.w = 1_736_300_000.0
        self.m = 5000.0

    def wall(self):
        return self.w

    def mono(self):
        return self.m


def shadow(tmp_path, clock):
    stream = osm.OfficialStream(fetch_raw=lambda code: [], wall=clock.wall, mono=clock.mono,
                                today=lambda: "2025-01-10", path_fn=lambda: tmp_path / "official_stream.json")
    stream._loaded = True
    return stream


def fetched_state(act, clock):
    st = osm._CodeState(act=act, fetched_m=clock.m, last_fetch_wall=clock.w,
                        last={**osm._jsonable(osm._actual_view(act)), "seen_at": clock.w})
    st.seen_dates.add(osm._ymd(act["date"]))
    return st


def restart(tmp_path, clock, states, *, drop_flags=False):
    before = shadow(tmp_path, clock)
    before._codes.update(states)
    assert before._persist(before._generation, final=True)
    if drop_flags:          # 升级前的旧文件：只记了净值日和抓取时刻
        data = json.loads((tmp_path / "official_stream.json").read_text(encoding="utf-8"))
        for row in data["codes"].values():
            row.pop("act_flags", None)
        (tmp_path / "official_stream.json").write_text(json.dumps(data), encoding="utf-8")
    after = shadow(tmp_path, clock)
    with after._lock:
        after._install(after._load_file())
    return before, after


@pytest.mark.parametrize("act, short", [
    (pending("coverage"), True),
    (pending("boundary"), True),
    (pending("dividend"), True),
    ({"date": "2025-01-08", "nav": D("1.2100"), "nav_only": True}, True),
    (verified(), False),
])
def test_shadow_due_time_survives_restart(act, short, tmp_path, fresh_ttl):
    clock = Clock()
    before, after = restart(tmp_path, clock, {CNY: fetched_state(act, clock)})
    expected = LiveMonitorEngine._NAV_CACHE_TTL_STALE if short else LiveMonitorEngine._NAV_CACHE_TTL_FRESH
    # 影子与主流程同一个判据：重启前后的下次到期一致。
    assert before._due_m(before._codes[CNY]) - clock.m == expected == LiveMonitorEngine()._official_ttl(act)
    assert after._due_m(after._codes[CNY]) - clock.m == expected


def test_old_shadow_file_without_flags_polls_mutual_share_on_short_cycle(tmp_path, fresh_ttl):
    clock = Clock()
    plain = {"date": "2025-01-08", "nav": D("1.1"), "rate": 0.5, "base_nav": D("1.0945"), "base_date": "2025-01-07"}
    _, after = restart(tmp_path, clock, {CNY: fetched_state(verified(), clock), PLAIN: fetched_state(plain, clock)},
                       drop_flags=True)
    # 读不出来源与待核状态：互认份额宁可五分钟后多取一次；普通基金照旧。
    assert after._due_m(after._codes[CNY]) - clock.m == LiveMonitorEngine._NAV_CACHE_TTL_STALE
    assert after._due_m(after._codes[PLAIN]) - clock.m == LiveMonitorEngine._NAV_CACHE_TTL_FRESH
    assert after._codes[PLAIN].act == {"date": "2025-01-08"}


def test_mirror_watermark_keeps_mutual_floor_across_restart(tmp_path):
    clock = Clock()
    mirror = {"last_seen_date": "2025-01-08", "last_seen_nav": "1.2100", "last_seen_rate": 0.8333,
              "mutual_floor": "2025-01-06", "events": []}
    st = fetched_state(verified(), clock)
    st.baseline_done, st.ledger_mirror, st.mirror_ready = True, mirror, True
    st.mirror_wm = osm._mirror_wm(mirror)
    _, after = restart(tmp_path, clock, {CNY: st})
    restored = after._codes[CNY]
    assert restored.mirror_wm["floor"] == "2025-01-06" and not restored.mirror_ready
    # 盘上账本项（例如主流程还没写下首见日）没有这个字段：还原的镜像仍按影子自己的首见日判断。
    disk_ledger = {"last_seen_date": "2025-01-08", "last_seen_nav": "1.2100", "events": []}
    with after._lock:
        rebuilt = after._rebuild_mirror(CNY, disk_ledger, restored)
    assert rebuilt["mutual_floor"] == "2025-01-06"
    # 普通基金的水位不多出这个字段。
    assert "floor" not in osm._mirror_wm({"last_seen_date": "2025-01-08", "events": []})


# ── 08 分红证据迟到：已配对的标签失效，用当时的预测重配 ─────────────────────────────

@pytest.fixture(autouse=True)
def _no_session_gate(monkeypatch):
    # 学习闸另有专测；这里只看标签更正，配对不因虚构名称的身份核验被拦下。
    monkeypatch.setattr(LiveMonitorEngine, "_multi_session_gate_reasons", staticmethod(lambda *a, **k: ()))


def slot(rate=0.0):
    return {"rate": rate, "nav_date": "20250108", "source": "拟合(海外)", "display_rate": rate,
            "candidates": {"fit": rate}, "candidate_versions": copy.deepcopy(evaluation._CANDIDATE_FORMULA_VERSIONS)}


def paired_entry():
    entry = {"strategy": dict(READY), "pending_estimates": {"20250108": slot()}}
    first = verified(rate=-0.8333, base_nav="1.2201")     # 漏算了分红的涨幅
    assert LiveMonitorEngine._record_error_history(entry, "20250108", first["rate"], "拟合(海外)",
                                                   code=CNY, act=first)
    row = entry["error_history"][0]
    assert row["official"] == -0.8333 and row["diff"] == 0.8333
    return entry


def reload(entry):
    """模拟写盘、重启后读回。"""
    return json.loads(json.dumps(entry))


def test_late_dividend_relabels_paired_sample_with_original_prediction():
    entry = paired_entry()
    corrected = verified(rate=0.0, base_nav="1.2201")      # 分红核实后的含息涨幅
    assert LiveMonitorEngine._relabel_mutual_samples(entry, corrected, CNY)
    row = entry["error_history"][0]
    assert (row["est_raw"], row["official"], row["diff"]) == (0.0, 0.0, 0.0)
    assert row["est_display"] == 0.0 and row["diff_display"] == 0.0
    assert row["label_history"] == [{"official": -0.8333, "diff": 0.8333, "diff_display": 0.8333}]
    fit = entry["candidate_errors"]["fit"][0]
    assert (fit["official"], fit["diff"]) == (0.0, 0.0) and fit["label_history"][0]["official"] == -0.8333
    # 再配对入口照常：这一天已有标签，不重复写。
    assert not LiveMonitorEngine._record_error_history(entry, "20250108", 0.0, "拟合(海外)", code=CNY, act=corrected)
    assert len(entry["error_history"]) == 1
    # 学习统计只看到新标签。
    assert evaluation._recent_finite_diffs(entry["error_history"], 10) == [0.0]


def test_disputed_dividend_voids_label_then_restores_after_verification():
    entry = paired_entry()
    disputed = pending("dividend", window={"20250107": 0.0, "20250108": None})
    assert LiveMonitorEngine._relabel_mutual_samples(entry, disputed, CNY)
    assert entry["error_history"] == [] and entry["candidate_errors"]["fit"] == []
    kept = entry[evaluation.LABEL_VOIDED_KEY]
    assert {item["table"] for item in kept} == {"error_history", "candidate_errors"}
    assert all(item["row"]["official"] == -0.8333 and item["reason"] == "dividend_disputed" for item in kept)
    # 作废期间：证据只是没取全，不动缺口；不会被配对入口补出一条诊断。
    entry = reload(entry)
    assert not LiveMonitorEngine._relabel_mutual_samples(entry, pending("coverage"), CNY)
    assert not LiveMonitorEngine._record_error_history(entry, "20250108", -0.8333, "拟合(海外)", code=CNY,
                                                       act=verified(rate=-0.8333))
    assert "pending_missing_diag" not in entry and entry["error_history"] == []
    # 核实后用当时记下的预测重配放回。
    assert LiveMonitorEngine._relabel_mutual_samples(entry, verified(rate=0.0), CNY)
    row = entry["error_history"][0]
    assert (row["official"], row["diff"]) == (0.0, 0.0)
    assert row["label_history"] == [{"official": -0.8333, "diff": 0.8333, "diff_display": 0.8333,
                                     "voided": "dividend_disputed"}]
    assert entry["candidate_errors"]["fit"][0]["official"] == 0.0
    assert evaluation.LABEL_VOIDED_KEY not in entry


def test_unverified_coverage_or_boundary_keeps_existing_label():
    entry = paired_entry()
    before = copy.deepcopy(entry)
    for reason in ("coverage", "boundary"):
        assert not LiveMonitorEngine._relabel_mutual_samples(entry, pending(reason), CNY)
    assert entry == before


def test_relabel_is_idempotent_across_restart():
    entry = paired_entry()
    corrected = verified(rate=0.0, base_nav="1.2201")
    LiveMonitorEngine._relabel_mutual_samples(entry, corrected, CNY)
    once = reload(entry)
    restarted = reload(once)
    assert not LiveMonitorEngine._relabel_mutual_samples(restarted, corrected, CNY)
    assert restarted == once
    # 作废 → 重启 → 核实：同样只放回一条。
    entry = paired_entry()
    LiveMonitorEngine._relabel_mutual_samples(entry, pending("dividend"), CNY)
    entry = reload(entry)
    assert not LiveMonitorEngine._relabel_mutual_samples(entry, pending("dividend"), CNY)
    LiveMonitorEngine._relabel_mutual_samples(entry, corrected, CNY)
    entry = reload(entry)
    assert not LiveMonitorEngine._relabel_mutual_samples(entry, corrected, CNY)
    assert len(entry["error_history"]) == 1 and len(entry["candidate_errors"]["fit"]) == 1


def test_ordinary_fund_labels_are_never_rewritten():
    entry = paired_entry()
    before = copy.deepcopy(entry)
    act = {k: v for k, v in verified(rate=0.0).items() if k != mutual_identity.OFFICIAL_SOURCE_KEY}
    assert not LiveMonitorEngine._relabel_mutual_samples(entry, act, PLAIN)
    assert entry == before


def test_shadow_dry_run_pairing_sees_the_same_relabel():
    entry = paired_entry()
    copy_for_shadow = copy.deepcopy(entry)
    corrected = verified(rate=0.0, base_nav="1.2201")
    LiveMonitorEngine._relabel_mutual_samples(entry, corrected, CNY)
    osm._ShadowEngine._relabel_mutual_samples(copy_for_shadow, corrected, CNY)
    assert copy_for_shadow == entry
    assert evaluation.LABEL_VOIDED_KEY in osm._PAIR_TRACE_TABLES


# ── 11 参照指数资格读写一致；换指数保留官方净值 ─────────────────────────────────

@pytest.mark.parametrize("strategy", [
    {**READY, "anchor": "sh000300"},                               # 旧缓存里的境内指数
    {k: v for k, v in READY.items() if k != "fx_hedged"},          # 缺对冲方式
    {**READY, "fx_hedged": "yes"},
    {**READY, "anchor_source": "f10"},
])
def test_unready_legacy_strategy_does_not_estimate(strategy, monkeypatch):
    from datetime import date
    monkeypatch.setattr("core.engine.monitor.today_bjt", lambda: date(2025, 1, 9))
    engine = LiveMonitorEngine()
    history = [{"date": "2025-01-07", "est_raw": 0.1, "official": 0.0, "diff": 0.1, "source": "拟合(海外)"}]
    cache = {CNY: {"actual": verified(), "strategy": dict(strategy), "error_history": copy.deepcopy(history)}}
    quote = {q: {"date": "20250109", "time": "1430", "change_pct": 3.0, "volume": 1} for q in ("hkHSI", "sh000300")}
    fund = {"code": CNY, "name": "示例环球人民币对冲", "shares": D("100"), "cost": D("1"), "total_cost": D("100")}
    row = engine._estimate_fund(fund, cache, quote, {}, "20250109", set())
    assert row["no_estimate"] and row["est_source"] == "官方" and "参照指数" in row["confidence_reason"]
    assert "pending_estimates" not in cache[CNY]
    # 样本不删，等管理员改登记。
    assert cache[CNY]["error_history"] == history and cache[CNY]["strategy"] == strategy
    assert hk_mutual.strategy_ready(READY) and not hk_mutual.strategy_ready(strategy)


def test_ready_strategy_still_estimates(monkeypatch):
    from datetime import date
    monkeypatch.setattr("core.engine.monitor.today_bjt", lambda: date(2025, 1, 9))
    engine = LiveMonitorEngine()
    cache = {CNY: {"actual": verified(), "strategy": dict(READY)}}
    quote = {"hkHSI": {"date": "20250109", "time": "1430", "change_pct": 1.0, "volume": 1}}
    fund = {"code": CNY, "name": "示例环球人民币对冲", "shares": D("100"), "cost": D("1"), "total_cost": D("100")}
    row = engine._estimate_fund(fund, cache, quote, {}, "20250109", set())
    assert not row["no_estimate"] and row["est_rate"] == 1.0


@pytest.mark.parametrize("override", [
    {"anchor": "usINX", "fx_hedge": "hedged"},          # 换参照指数
    {"anchor": "hkHSI", "fx_hedge": "unhedged"},        # 改对冲方式
])
def test_changing_reference_keeps_official_nav_when_fetch_fails(override, monkeypatch, tmp_path):
    from core import anchor_overrides
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(anchor_overrides, "load_overrides", lambda: {CNY: dict(override)})
    engine = LiveMonitorEngine()
    official = verified()
    cache = {CNY: {"actual": copy.deepcopy(official), "actual_ts": 123.0, "strategy": dict(READY),
                   "error_history": [{"date": "2025-01-07", "diff": 0.1}], "pending_estimates": {"20250109": {}}}}
    engine._init_strategies([{"code": CNY, "name": "示例环球人民币"}], cache)
    entry = cache[CNY]
    assert entry["strategy"]["anchor"] == override["anchor"]
    assert entry["strategy"]["fx_hedged"] is (override["fx_hedge"] == "hedged")
    # 与参照指数有关的累积清掉，官方净值与时间戳原样保留。
    assert "error_history" not in entry and "pending_estimates" not in entry
    assert entry["actual"] == official and entry["actual_ts"] == 123.0

    # 随后取数失败（断网）：仍按盘上官方净值展示。
    def offline(*args, **kwargs):
        raise OSError("offline")

    monkeypatch.setattr(FETCHER, "get_nav_raw", offline)
    assert engine.get_actual_nav(CNY, cache=cache) == official
