"""共享展示证据闸(v1.13.0 阶段 A,方案 4.7)。

钉住方案「测试策略 · 发布顺序(A)」:
① 官净在覆盖计算中途到达 —— 行消费的 actual 与盘上不同(日期前进 / 同日修订 / base_nav 修订)→ 整份候选不记;
   身份未变免读正文;身份变了但 actual 落盘口径相同(别的账户只写回估值槽)→ 放行;
② 目标日复现:10-30 已配对后旧覆盖行想重新建槽 → 按账本 history 拒绝;同一行在无 history 时放行;
③ 合法补采:港股「官净早于收盘到达、收盘后补采再配对」整条路径经闸入口跑通(放行路径);
④ 任一 code 失败整份不记、原因逐 code 可见;盘上无条目不作拒绝理由;盘上读不出按不可验证拒绝;
   builder RPC 的主进程端经闸;api_service 把拒绝映射成状态、不抛。
"""
from datetime import datetime
from decimal import Decimal

import pytest

from core import config, quant_cache_store
from core.timeutil import BJT
from core.valuation import champion_model, display_evidence, evidence_gate
from core.valuation.constants import _DISPLAY_POLICY_VERSION as V
from tests.store_helpers import FakeStore
from web.routes import api_routes, ops_routes
from web.services import api_service, build_jobs, page_refresh

CODE = "000001"


def _at(monkeypatch, moment):
    fixed = datetime.fromisoformat(moment).replace(tzinfo=BJT)
    monkeypatch.setattr(display_evidence, "now_bjt", lambda: fixed)


def _actual(day="2026-10-29", nav="1.1000", base="1.0900", rate=0.92):
    return {"date": day, "nav": nav, "base_nav": base, "rate": rate, "ljjz": nav, "base_date": "2026-10-28"}


def _row(estimate=0.5, *, actual=None, target="2026-10-30", pending=True, source="实时估值", code=CODE):
    return {"code": code, "est_rate": estimate, "est_source": source, "effective_date": target,
            "anchor_code": "sh000300", "actual": _actual() if actual is None else actual,
            "_display_pending": pending, "_display_revision": "quote:1:1.0"}


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    path = tmp_path / "display_evidence.json"
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", path)
    _at(monkeypatch, "2026-10-30T10:00:00")
    return path


@pytest.fixture
def disk(monkeypatch):
    """盘上 actual 与分片身份的替身:`state["actual"][code]` / `state["identity"][code]`。"""
    state = {"actual": {}, "identity": {}, "reads": 0, "stat": 0}

    def fake_read(path, codes=None, *, active_cache_file=None):
        state["reads"] += 1
        return {code: {"actual": state["actual"][code]} for code in (codes or ()) if code in state["actual"]}

    def fake_ids(codes):
        state["stat"] += 1
        return tuple((code, state["identity"].get(code)) for code in codes)

    monkeypatch.setattr(quant_cache_store, "read_cache_at", fake_read)
    monkeypatch.setattr(config, "cache_entry_file_identities", fake_ids)
    return state


def _recorded(monkeypatch):
    calls = []
    monkeypatch.setattr(display_evidence, "record_display_batch",
                        lambda rows, **kw: calls.append((rows, kw)) or "written")
    return calls


def _fallback_monitor(view, codes, started_at=None):
    return {"_cache_view": view, "_cycle_inputs": {
        "monitor_started_at": started_at, "cycle_state": {"champion_unreadable": list(codes)},
    }}


@pytest.mark.parametrize("revision, seconds, accepted", [
    ("quote:2:101", 10, False),   # 较早行情不能盖掉已经发布的第 3 拍
    ("quote:1:103", 0, False),    # 行情更新也不能证明沿用值晚于本遍开始时才记下的值
    ("quote:1:103", 2, True),     # 已知是普通盘中旧记录，且本遍开始前已经记下
    ("quote:3:102", 0, False),    # 同一拍、不同值,同秒不能定先后
    ("", 0, False), ("", 2, True),
])
@pytest.mark.parametrize("unchanged_price", [False, True])
def test_base_fallback_orders_shared_evidence(ledger, monkeypatch, revision, seconds, accepted, unchanged_price):
    latest = {**_row(6.5), "_display_revision": "quote:3:102"}
    if unchanged_price:
        display_evidence.record_display_batch([{**latest, "_display_revision": "quote:1:100"}],
                                              display_policy_version=V, scope="first")
    display_evidence.record_display_batch([latest], display_policy_version=V, scope="first")
    captured = display_evidence.now_bjt().timestamp()
    monkeypatch.setattr(config, "CACHE_FILE", ledger.parent / "quant_engine_cache.json")
    config.save_cache({CODE: {"actual": _actual()}})
    view = config.load_cache_view((CODE,))
    fallback = {"capture_rows": [{**_row(3.0), "_display_revision": revision}], "scope": "second"}
    check = evidence_gate.FallbackCheck.from_monitor(_fallback_monitor(view, [CODE], captured + seconds))
    with evidence_gate.guard_base_fallback(check, fallback) as current:
        assert current is accepted


@pytest.mark.parametrize("updated_code, accepted", [("990001", False), ("990002", True)])
def test_base_fallback_compares_only_unreadable_codes_evidence(ledger, monkeypatch, updated_code, accepted):
    codes = ("990001", "990002")
    monkeypatch.setattr(config, "CACHE_FILE", ledger.parent / "quant_engine_cache.json")
    assert config.save_cache({code: {"actual": _actual()} for code in codes}) == set()
    view = config.load_cache_view(codes)
    fallback = {"capture_rows": [_row(code=code) for code in codes], "scope": "second"}
    newer = {**_row(0.75, code=updated_code), "_display_revision": "quote:2:2.0"}
    assert display_evidence.record_display_batch([newer], display_policy_version=V, scope="first")
    check = evidence_gate.FallbackCheck.from_monitor(_fallback_monitor(view, codes[:1]))
    with evidence_gate.guard_base_fallback(check, fallback) as current:
        assert current is accepted


@pytest.mark.parametrize("other_kind, other_time, held_kind, accepted", [
    ("tracking", "10:00:00", "combo", True),    # 早先降级到另一候选
    ("base", "15:10:00", "combo", True),        # 收盘后先记现行算法，再记所选候选
    ("tracking", "15:20:00", "combo", False),   # 同秒，无法证明两笔的先后
    ("tracking", "15:25:00", "combo", False),   # 另一个候选才是后来发布的那笔
    ("tracking_seen_again", "15:10:00", "combo", False),  # 后来同值复现，仅内存记了这次行情
    ("tracking", "10:00:00", "base", False),    # 已记过候选，不能因读不到记录而退回现行算法
    ("base", "15:25:00", "base", False),        # 即使现行算法也有完全相同的样本，仍须保留候选保护
])
def test_held_champion_with_another_record_for_the_same_day(
        ledger, monkeypatch, other_kind, other_time, held_kind, accepted):
    code = "990051"
    combo = {**_row(0.85, code=code, source=champion_model.LABEL_BY_FAMILY["combination"]),
             "_display_identity": V + "+lab.cn.lab_combo_core@v1#s1"}
    other = _row(0.5, code=code)
    if other_kind != "base":
        other.update(est_source=champion_model.LABEL_BY_FAMILY["tracking"],
                     _display_identity=V + "+lab.cn.lab_track_unit@v1#s1")
    for moment, row in sorted([("15:20:00", combo), (other_time, other)], key=lambda item: item[0]):
        _at(monkeypatch, "2026-10-30T" + moment)
        assert display_evidence.record_display_batch([row], display_policy_version=V, scope="first")

    saved = ledger.read_bytes()
    # 只用落盘的证据证明哪一笔在先，模拟服务重启。
    monkeypatch.setattr(display_evidence, "_MEM", {"stamp": None, "data": None})
    monkeypatch.setattr(display_evidence, "_LAST_SEEN", {})
    if other_kind == "tracking_seen_again":
        _at(monkeypatch, "2026-10-30T16:00:00")
        repeated = {**other, "_display_revision": f"quote:2:{display_evidence.now_bjt().timestamp()}"}
        assert not display_evidence.record_display_batch([repeated], display_policy_version=V, scope="first")
    _at(monkeypatch, "2026-10-30T19:05:00")
    monkeypatch.setattr(config, "CACHE_FILE", ledger.parent / "quant_engine_cache.json")
    assert config.save_cache({code: {"actual": _actual()}}) == set()
    view = config.load_cache_view((code,))
    monitor = _fallback_monitor(view, [code], display_evidence.now_bjt().timestamp())
    held = dict(combo) if held_kind == "combo" else _row(0.5, code=code)
    held["_display_revision"] = f"quote:3:{display_evidence.now_bjt().timestamp()}"
    status = api_service.record_valuation_evidence(
        [held], {}, scope="second", fallback=evidence_gate.FallbackCheck.from_monitor(monitor),
    )
    assert status["persisted"] is accepted
    assert ledger.read_bytes() == saved


def test_base_fallback_rejects_unreadable_code_outside_original_view(ledger, monkeypatch):
    monkeypatch.setattr(config, "CACHE_FILE", ledger.parent / "quant_engine_cache.json")
    view = config.load_cache_view(("990001",))
    check = evidence_gate.FallbackCheck.from_monitor(_fallback_monitor(view, ["990002"]))
    with evidence_gate.guard_base_fallback(check, {}) as current:
        assert not current


# ── ① 分片 actual 身份 ────────────────────────────────────────────────────────

class TestActualIdentity:
    def test_identity_unchanged_skips_body_read_and_records(self, ledger, disk, monkeypatch):
        calls = _recorded(monkeypatch)
        disk["identity"][CODE] = ("stamp-1", 0)
        out = evidence_gate.record_display_batch([_row()], identities={CODE: ("stamp-1", 0)},
                                                 display_policy_version=V, scope="demo_user")
        assert out == "written" and len(calls) == 1 and calls[0][1]["scope"] == "demo_user"
        assert disk["reads"] == 0 and disk["stat"] == 1

    def test_identity_changed_but_actual_same_is_benign(self, ledger, disk, monkeypatch):
        calls = _recorded(monkeypatch)
        disk["identity"][CODE] = ("stamp-2", 0)
        disk["actual"][CODE] = {**_actual(), "nav": Decimal("1.1000"), "official_window": {"x": 1}}   # 内部窗口键剥离、Decimal 同口径
        evidence_gate.record_display_batch([_row()], identities={CODE: ("stamp-1", 0)}, display_policy_version=V, scope="demo_user")
        assert len(calls) == 1 and disk["reads"] == 1

    @pytest.mark.parametrize("changed", [
        _actual(day="2026-10-30", nav="1.1200", base="1.1000", rate=1.82),   # 日期前进
        _actual(nav="1.1010"),                                              # 同日净值修订
        _actual(base="1.0950"),                                             # base_nav 修订
        _actual(rate=0.93),                                                 # 同日涨幅修订
    ])
    def test_actual_changed_rejects_whole_batch(self, ledger, disk, monkeypatch, changed):
        calls = _recorded(monkeypatch)
        disk["identity"][CODE] = ("stamp-2", 0)
        disk["actual"][CODE] = changed
        disk["actual"]["000002"] = _actual()
        rows = [_row(), _row(code="000002")]
        with pytest.raises(evidence_gate.EvidenceGateRejected) as info:
            evidence_gate.record_display_batch(rows, identities={CODE: ("stamp-1", 0), "000002": ("s", 0)},
                                               display_policy_version=V, scope="demo_user")
        assert info.value.reasons == {CODE: evidence_gate.REASON_ACTUAL_CHANGED}
        assert calls == []                                                 # 整份不记,000002 也不记

    @pytest.mark.parametrize("stamps", [None, {CODE: ("earlier", 0)}])
    def test_recheck_us_disclosure_when_only_internal_window_changes(self, ledger, disk, monkeypatch, stamps):
        calls = _recorded(monkeypatch)
        public = _actual(day="2026-11-03", nav=1.518, base=1.5, rate=1.2)
        internal = dict(public, official_window={"20261102": .1, "20261103": 1.2})
        row = _row(actual=public, source="官方", target="2026-11-03")
        row["_us_display_label"] = display_evidence.us_display_label(CODE, internal)
        assert row["_us_display_label"]["verdict"] == "ok"
        disk["identity"][CODE] = ("current", 0)
        disk["actual"][CODE] = dict(internal, official_window={"20261030": .1, "20261103": 1.2})
        with pytest.raises(evidence_gate.EvidenceGateRejected) as info:
            evidence_gate.record_display_batch([row], identities=stamps, display_policy_version=V)
        assert info.value.reasons == {CODE: evidence_gate.REASON_ACTUAL_CHANGED}
        assert not calls
        disk["actual"][CODE] = internal
        assert evidence_gate.record_display_batch([row], identities=stamps, display_policy_version=V) == "written"

    def test_without_identities_compares_body(self, ledger, disk, monkeypatch):
        calls = _recorded(monkeypatch)
        disk["actual"][CODE] = _actual(day="2026-10-30")
        with pytest.raises(evidence_gate.EvidenceGateRejected):
            evidence_gate.record_display_batch([_row()], display_policy_version=V, scope="demo_user")
        assert disk["stat"] == 0 and calls == []
        disk["actual"][CODE] = _actual()
        assert evidence_gate.record_display_batch([_row()], display_policy_version=V, scope="demo_user") == "written"

    def test_missing_disk_entry_is_not_a_rejection(self, ledger, disk, monkeypatch):
        calls = _recorded(monkeypatch)
        assert evidence_gate.record_display_batch([_row()], display_policy_version=V, scope="demo_user") == "written"
        assert len(calls) == 1

    def test_unreadable_disk_rejects_fail_closed(self, ledger, disk, monkeypatch):
        calls = _recorded(monkeypatch)

        def boom(*_a, **_k):
            raise RuntimeError("新旧缓存同时存在")

        monkeypatch.setattr(quant_cache_store, "read_cache_at", boom)
        with pytest.raises(evidence_gate.EvidenceGateRejected) as info:
            evidence_gate.record_display_batch([_row()], display_policy_version=V, scope="demo_user")
        assert info.value.reasons == {CODE: evidence_gate.REASON_DISK_UNREADABLE} and calls == []

    def test_rows_without_actual_or_policy_pass_through(self, ledger, disk, monkeypatch):
        calls = _recorded(monkeypatch)
        assert evidence_gate.record_display_batch([{"code": "A"}], scope="admin") == "written"
        assert calls == [([{"code": "A"}], {"scope": "admin"})]


# ── ② / ③ 目标日已观测 与 合法补采 ────────────────────────────────────────────

class TestTargetDay:
    def _pair(self, monkeypatch):
        """真账本:10-30 目标日先留样(盘中 + 收盘后版本),官净 10-30 到达后配对 → history 有 10-30。"""
        _at(monkeypatch, "2026-10-30T10:00:00")
        display_evidence.record_display_batch([_row(0.4)], display_policy_version=V, scope="demo_user")
        _at(monkeypatch, "2026-10-30T15:05:00")      # A 股收盘后首次展示 → 收盘后版本,官净只与它配对
        display_evidence.record_display_batch([_row(0.5)], display_policy_version=V, scope="demo_user")
        _at(monkeypatch, "2026-10-30T19:30:00")
        official = _row(1.8, actual=_actual(day="2026-10-30", nav="1.1200", base="1.1000", rate=1.82),
                        source="官方", pending=False)
        assert display_evidence.record_display_batch([official], display_policy_version=V, scope="demo_user")
        hist = display_evidence.load_display_evidence()["history"][CODE]
        assert [(r["date"], r["estimate"], r["official"]) for r in hist] == [("2026-10-30", 0.5, 1.82)]

    def test_reslotting_observed_target_day_is_rejected(self, ledger, disk, monkeypatch):
        self._pair(monkeypatch)
        # 盘上 actual 被写回 10-29(旧覆盖行与磁盘重新相等)—— 身份检查过不了关的情况下仍要被目标日检查拦住
        disk["actual"][CODE] = _actual()
        stale = _row(0.6)                       # 旧基底:actual 10-29、目标 10-30、仍标 pending
        before = display_evidence.load_display_evidence()
        with pytest.raises(evidence_gate.EvidenceGateRejected) as info:
            evidence_gate.record_display_batch([stale], display_policy_version=V, scope="admin")
        assert info.value.reasons == {CODE: evidence_gate.REASON_TARGET_DAY_OBSERVED}
        assert display_evidence.load_display_evidence() == before
        # 同一行在 history 没有该日时(另一只基金)正常建槽
        fresh = _row(0.6, code="000009")
        disk["actual"]["000009"] = _actual()
        assert evidence_gate.record_display_batch([fresh], display_policy_version=V, scope="admin")
        assert "20261030" in display_evidence.load_display_evidence()["pending"]["000009"]

    def test_hk_official_before_close_waits_and_pairs_post_close_display_through_gate(self, ledger, disk, monkeypatch):
        def hk(rate, *, source="拟合(海外)", actual_date="2026-09-25", official_rate=0.0):
            return {"code": "HK", "effective_date": "2026-09-29", "anchor_code": "hkHSI", "est_source": source,
                    "est_rate": rate, "actual": {"date": actual_date, "rate": official_rate, "base_nav": "1.2"}}

        def sync_disk(row):
            disk["actual"]["HK"] = dict(row["actual"])

        _at(monkeypatch, "2026-09-29T15:05:00")
        first = hk(0.2)
        sync_disk(first)
        evidence_gate.record_display_batch([first], display_policy_version=V, scope="admin")
        _at(monkeypatch, "2026-09-29T15:30:00")
        early = hk(0.3, actual_date="2026-09-29", official_rate=-0.6)
        sync_disk(early)
        assert evidence_gate.record_display_batch([early], display_policy_version=V, scope="admin")
        sample = display_evidence.load_display_evidence()["pending"]["HK"]["20260929"][V]
        assert sample["official"] == {"date": "20260929", "rate": -0.6, "base_nav": "1.2"}
        _at(monkeypatch, "2026-09-29T16:20:00")
        # 收盘后补采:目标日 20260929 的官净已观测(pending 槽带 official 标记),但这是完成既有等待样本 → 放行
        late = hk(0.5, actual_date="2026-09-29", official_rate=-0.6)
        assert evidence_gate.record_display_batch([late], display_policy_version=V, scope="admin")
        rows = display_evidence.load_display_evidence()["history"]["HK"]
        assert [(r["date"], r["estimate"], r["official"], r["diff"]) for r in rows] == [("2026-09-29", 0.5, -0.6, 1.1)]
        assert "HK" not in display_evidence.load_display_evidence()["pending"]
        # 配对完成后,旧基底行(actual 仍 09-25、目标 09-29、pending)再来 → 重新建槽被拒
        disk["actual"]["HK"] = dict(first["actual"])
        with pytest.raises(evidence_gate.EvidenceGateRejected):
            evidence_gate.record_display_batch([{**hk(0.4), "_display_pending": True}], display_policy_version=V, scope="demo_user")

    def test_corrupt_ledger_is_left_to_record_display_batch(self, ledger, disk, monkeypatch):
        ledger.write_text("{not json", encoding="utf-8")
        with pytest.raises(display_evidence.DisplayEvidenceCorruptError):
            evidence_gate.record_display_batch([_row()], display_policy_version=V, scope="demo_user")


# ── ④ 写者接线 ─────────────────────────────────────────────────────────────

class TestWriters:
    @pytest.mark.parametrize("writer", ["valuation", "scheduled_capture", "prebuild"])
    def test_later_quotes_cannot_replace_frozen_evidence(self, ledger, monkeypatch, writer):
        code = "990031"
        policy = V + "+lab.cn.lab_track_unit@v1#s1"
        source = champion_model.LABEL_BY_FAMILY["tracking"]
        _at(monkeypatch, "2026-10-30T19:00:00")
        frozen = {**_row(0.85, code=code, source=source), "_display_identity": policy}
        assert evidence_gate.record_display_batch([frozen], display_policy_version=V, scope="first")
        saved = ledger.read_bytes()
        # 模拟重启，仅靠磁盘保护已发布的冻结值。估值开始与行情到达都比这笔冻结记录晚。
        monkeypatch.setattr(display_evidence, "_MEM", {"stamp": None, "data": None})
        monkeypatch.setattr(display_evidence, "_LAST_SEEN", {})
        _at(monkeypatch, "2026-10-30T19:05:00")
        now = display_evidence.now_bjt()
        monkeypatch.setattr(api_service, "today_bjt", now.date)
        monkeypatch.setattr(config, "CACHE_FILE", ledger.parent / "quant_engine_cache.json")
        entry = {"actual": _actual(), "pending_estimates": {"20261030": {}}}
        assert config.save_cache({code: entry}) == set()
        view = config.load_cache_view((code,))
        store = FakeStore([{"code": code, "name": "测试基金"}], username="second")
        monitor = _fallback_monitor(view, [code], now.timestamp())
        row = {**_row(1.25, code=code, source=source), "display_identity": policy, "region": "A"}
        monitor.update(results=[row], fund_list=store.load_funds_table().views,
                       quote_snapshot={"source": "stream", "seq": 20, "published_wall": now.timestamp()})
        monkeypatch.setattr(api_service, "get_monitor_result", lambda **kwargs: monitor)
        monkeypatch.setattr(api_service, "_cache_view", lambda: view)
        if writer == "prebuild":
            with pytest.raises(page_refresh.StaleBuild, match="展示值未能核实"):
                ops_routes._prebuild_dashboard(store, monitor, "user")
        elif writer == "scheduled_capture":
            ops_routes._capture_display_evidence(store, monitor)
        else:
            status = api_routes.api_valuation(store=store)["display_evidence_status"]
            assert status == {"persisted": False, "reason": "evidence_gate_rejected"}
        assert ledger.read_bytes() == saved

        # 故障期间能核对一致的值仍能展示和记账，原样复读不会重写冻结记录。
        row["est_rate"] = frozen["est_rate"]
        assert api_routes.api_valuation(store=store)["display_evidence_status"]["persisted"] is True
        assert ledger.read_bytes() == saved
        # 记账台重新可读后，正常估值恢复记录。
        row["est_rate"] = 1.25
        monitor["_cycle_inputs"]["cycle_state"]["champion_unreadable"] = []
        assert api_routes.api_valuation(store=store)["display_evidence_status"]["persisted"] is True
        assert display_evidence.load_display_evidence()["pending"][code]["20261030"][policy]["latest"]["estimate"] == 1.25

    def test_immediate_writer_checks_cache_at_record_time(self, ledger, monkeypatch):
        code, other = "990031", "990032"
        monkeypatch.setattr(config, "CACHE_FILE", ledger.parent / "quant_engine_cache.json")
        assert config.save_cache({c: {"actual": _actual()} for c in (code, other)}) == set()
        view = config.load_cache_view((code, other))
        check = evidence_gate.FallbackCheck.from_monitor(_fallback_monitor(view, [code]))
        assert set(check.identities) == {code}
        for changed_code, accepted in ((other, True), (code, False)):
            changed = config.load_cache_view((changed_code,))
            changed[changed_code]["pending_estimates"] = {"20261030": {"rate": 0.85}}
            assert config.save_cache(changed) == set()
            status = api_service.record_valuation_evidence([_row(code=code)], {}, scope="second", fallback=check)
            assert status["persisted"] is accepted

    def test_uncommitted_fallback_cannot_record_evidence(self, ledger, monkeypatch):
        code = "990033"
        monkeypatch.setattr(config, "CACHE_FILE", ledger.parent / "quant_engine_cache.json")
        monitor = {"summary": {"cache_persisted": False, "uncommitted_champion_unreadable": [code]}}
        status = api_service.record_valuation_evidence(
            [_row(code=code)], {}, scope="second", fallback=evidence_gate.FallbackCheck.from_monitor(monitor),
        )
        assert status == {"persisted": False, "reason": "evidence_gate_rejected"}
        assert not ledger.exists()

    def test_parent_rpc_handler_goes_through_gate(self, ledger, disk, monkeypatch):
        gate_calls = []
        monkeypatch.setattr(evidence_gate, "record_display_batch",
                            lambda rows, **kw: gate_calls.append((rows, kw)) or "gated")
        handlers = {}

        class Client:
            def set_limit(self, *_a):
                pass

            def register_call(self, name, fn):
                handlers[name] = fn

            def register_note(self, *_a):
                pass

        build_jobs.install_parent(Client())
        assert handlers["evidence"](None, [{"code": "A"}], {"scope": "admin", "identities": {"A": 1}}) == "gated"
        assert gate_calls == [([{"code": "A"}], {"scope": "admin", "identities": {"A": 1}})]

    def test_rejection_is_registered_and_rebuildable_across_processes(self):
        from web.services import build_process as bp
        build_jobs._register_exceptions()
        exc = evidence_gate.EvidenceGateRejected({CODE: evidence_gate.REASON_ACTUAL_CHANGED})
        rebuilt = bp.rebuild_exception(bp.describe_exception(exc))
        assert isinstance(rebuilt, evidence_gate.EvidenceGateRejected)
        assert "000001=actual_changed" in str(rebuilt) and rebuilt.reasons == {}

    def test_api_service_maps_rejection_to_status(self, monkeypatch):
        monkeypatch.setattr(api_service.display_evidence, "load_display_evidence", lambda: {})

        def reject(rows, **kw):
            raise evidence_gate.EvidenceGateRejected({CODE: evidence_gate.REASON_TARGET_DAY_OBSERVED})

        monkeypatch.setattr(api_service, "_record_display_batch", reject)
        status = api_service.record_valuation_evidence([_row()], {}, scope="demo_user", identities={CODE: ("s", 0)})
        assert status == {"persisted": False, "reason": "evidence_gate_rejected"}

    def test_api_service_forwards_identities_from_cache_view(self, monkeypatch):
        seen = {}
        monkeypatch.setattr(api_service, "_record_display_batch", lambda rows, **kw: seen.update(kw))
        monkeypatch.setattr(api_service.display_evidence, "load_display_evidence", lambda: {})
        api_service.record_valuation_evidence([_row()], {}, scope="demo_user", identities={CODE: ("s", 0)})
        assert seen["identities"] == {CODE: ("s", 0)} and seen["scope"] == "demo_user"

    def test_identities_for_picks_batch_codes_from_view(self):
        class View:
            file_identities = {CODE: ("s", 0), "000002": ("t", 0)}

        assert evidence_gate.identities_for(View(), [CODE, "000003"]) == {CODE: ("s", 0)}
        assert evidence_gate.identities_for(None, [CODE]) is None
        assert evidence_gate.identities_for(object(), [CODE]) is None
