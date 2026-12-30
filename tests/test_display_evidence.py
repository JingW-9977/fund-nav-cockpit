"""全系统展示误差证据：最终展示采集、跨账户去重和账户金额换算。"""
import io
import json
from datetime import datetime
import stat

import pytest

from core import config
from core.user_store import UserStore
from core.valuation import display_evidence, official_window
from core.timeutil import BJT
from core.valuation.constants import _DISPLAY_POLICY_VERSION
from web.services.api_service import get_valuation_payload
from web.services import api_service, system_fund_scope
from web.services.error_history_service import build_error_history_payload
from tests.store_helpers import FakeStore


def _history_for(code, *, display_policy_version):

    return display_evidence.display_histories(display_policy_version=display_policy_version).get(code, [])


@pytest.fixture(autouse=True)
def _reset_last_seen_revisions():
    """跨账户冲突基准是进程内存状态，逐用例清空，避免不同用例的同代码同日期互相串味。"""
    display_evidence._LAST_SEEN.clear()
    yield
    display_evidence._LAST_SEEN.clear()


def _at(monkeypatch, moment: str):
    """把账本采集时钟固定在北京时间 ``moment``。"""
    fixed = datetime.fromisoformat(moment).replace(tzinfo=BJT)
    monkeypatch.setattr(display_evidence, "now_bjt", lambda: fixed)


def _pending_sample(code, day):
    return display_evidence.load_display_evidence()["pending"][code][day][_DISPLAY_POLICY_VERSION]


def test_last_pre_official_display_replaces_market_close_snapshot(tmp_path, monkeypatch):
    """收盘后展示继续变化时，官净应配最后一次展示，收盘快照保留收盘后首次展示。"""
    path = tmp_path / "display_evidence.json"
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", path)
    base = {
        "code": "A", "effective_date": "2026-09-28", "est_source": "混合",
        "actual": {"date": "2026-09-27", "rate": 0.0},
    }
    _at(monkeypatch, "2026-09-28T15:05:00")
    assert display_evidence.record_display_batch(
        [{**base, "est_rate": 0.2}],
        display_policy_version=_DISPLAY_POLICY_VERSION, scope="u1",
    )
    _at(monkeypatch, "2026-09-28T19:00:00")
    assert display_evidence.record_display_batch(
        [{**base, "est_rate": 0.4, "est_time": "2026-09-28 19:00"}],
        display_policy_version=_DISPLAY_POLICY_VERSION, scope="u1",
    )
    assert display_evidence.record_display_batch([{
        **base, "est_rate": 0.1, "est_source": "官方", "effective_date": "2026-09-28",
        "actual": {"date": "2026-09-28", "rate": 0.1, "base_nav": "2.0"},
    }], display_policy_version=_DISPLAY_POLICY_VERSION, scope="u1")

    rows = _history_for(
        "A", display_policy_version=_DISPLAY_POLICY_VERSION,
    )
    assert len(rows) == 1
    assert rows[0]["estimate"] == 0.4
    assert rows[0]["official"] == 0.1
    assert rows[0]["diff"] == 0.3
    assert rows[0]["close_estimate"] == 0.2
    assert rows[0]["official_base_nav"] == "2.0"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_closed_placeholder_preserves_friday_display_across_restart(tmp_path, monkeypatch):
    """周六页面归零，迟到的官净仍配周五最后一笔，保留独立的首次收盘快照。"""
    path = tmp_path / "display_evidence.json"
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", path)
    code = "990777"
    cache = {code: {"pending_estimates": {"20260904": {"rate": 0.4}}}}
    row = {
        "code": code, "name": "示例港股指数", "anchor_code": "hkHSI",
        "effective_date": "20260904", "est_source": "拟合(海外)",
        "actual": {"date": "2026-09-03", "rate": 0.0},
    }

    def visit(moment, **changes):
        _at(monkeypatch, moment)
        monkeypatch.setattr(api_service, "today_bjt", lambda: datetime.fromisoformat(moment).date())
        funds, captures, blocked = api_service.project_valuation(
            {"results": [{**row, **changes}]}, cache, [row],
        )
        assert api_service.record_valuation_evidence(captures, blocked, scope="test")["persisted"]
        return funds[0]["est_rate"]

    visit("2026-09-04T16:20", est_rate=0.2)
    visit("2026-09-04T23:05", est_rate=0.4)
    previous = path.read_bytes()
    display_evidence._MEM.update(stamp=None, data=None)
    display_evidence._LAST_SEEN.clear()
    closed = {"est_rate": 0.0, "market_closed_today": "港股", "is_today_real": False}
    assert visit("2026-09-05T03:05", **closed) == 0.0
    assert path.read_bytes() == previous
    cache[code]["pending_estimates"].clear()
    visit("2026-09-05T10:00", **closed, actual={"date": "2026-09-04", "rate": 0.1})
    history = _history_for(code, display_policy_version=_DISPLAY_POLICY_VERSION)
    assert len(history) == 1
    assert (history[0]["estimate"], history[0]["close_estimate"], history[0]["diff"]) == (0.4, 0.2, 0.3)


@pytest.mark.parametrize(("closed", "override", "expected"), [
    ("港股", None, False),  # 周末首次访问也不能补造样本
    (None, None, True),    # 真实的零涨幅
    ("美股", {"est_rate": 0.0, "est_source": "拟合(海外)"}, True),  # 回显接管后的有效零值
])
def test_only_market_closed_placeholder_is_excluded(tmp_path, monkeypatch, closed, override, expected):
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", tmp_path / "evidence.json")
    monkeypatch.setattr(api_service, "echo_valuation_override", lambda *a, **kw: override)
    _at(monkeypatch, "2026-09-05T08:00")
    code = "990778"
    row = {
        "code": code, "name": "示例指数", "effective_date": "20260904",
        "market_closed_today": closed, "est_rate": 0.0, "est_source": "拟合(海外)",
    }
    cache = {code: {"pending_estimates": {"20260904": {"rate": 0.0}}}}
    funds, captures, blocked = api_service.project_valuation({"results": [row]}, cache, [row])
    assert funds[0]["est_rate"] == 0.0
    assert api_service.record_valuation_evidence(captures, blocked, scope="test")["persisted"]
    assert (code in display_evidence.load_display_evidence()["pending"]) is expected


def test_hk_anchor_intraday_display_is_not_paired_with_official(tmp_path, monkeypatch):
    """港股指数锚 15:05 仍在交易：只有盘中采集时，官净到达后记诊断而不产生样本。"""
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", tmp_path / "evidence.json")
    base = {"code": "HK", "effective_date": "2026-09-28", "anchor_code": "hkHSI",
            "est_source": "拟合(海外)", "actual": {"date": "2026-09-25", "rate": 0.0}}
    _at(monkeypatch, "2026-09-28T15:05:00")
    display_evidence.record_display_batch(
        [{**base, "est_rate": -0.3953}], display_policy_version=_DISPLAY_POLICY_VERSION,
        scope="admin",
    )
    sample = _pending_sample("HK", "20260928")
    assert sample["latest"]["after_close"] is False
    assert sample["latest"]["market"] == "hk"
    assert sample["close_snapshot"] is None

    _at(monkeypatch, "2026-09-28T19:05:00")
    display_evidence.record_display_batch([{
        **base, "est_rate": -0.8, "est_source": "官方",
        "actual": {"date": "2026-09-28", "rate": -0.8, "base_nav": "1.2"},
    }], display_policy_version=_DISPLAY_POLICY_VERSION, scope="admin")
    assert _history_for(
        "HK", display_policy_version=_DISPLAY_POLICY_VERSION,
    ) == []
    assert display_evidence.display_diagnostics(
        display_policy_version=_DISPLAY_POLICY_VERSION,
    )["HK"] == {"display_pre_close": 1}


def test_hk_anchor_post_close_capture_marks_same_value_once(tmp_path, monkeypatch):
    """16:20 收盘后看到同一展示值：只补写一次收盘后标记与收盘快照，之后不再写盘。"""
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", tmp_path / "evidence.json")
    base = {"code": "HK", "effective_date": "2026-09-28", "anchor_code": "hkHSI",
            "est_source": "拟合(海外)", "est_rate": -0.5,
            "actual": {"date": "2026-09-25", "rate": 0.0}}
    _at(monkeypatch, "2026-09-28T15:05:00")
    display_evidence.record_display_batch(
        [base], display_policy_version=_DISPLAY_POLICY_VERSION, scope="admin",
    )
    _at(monkeypatch, "2026-09-28T16:20:00")
    assert display_evidence.record_display_batch(
        [base], display_policy_version=_DISPLAY_POLICY_VERSION, scope="admin",
    )
    sample = _pending_sample("HK", "20260928")
    assert sample["latest"]["after_close"] is True
    assert sample["close_snapshot"]["captured_at"] == "2026-09-28T16:20:00+08:00"
    _at(monkeypatch, "2026-09-28T16:25:00")
    with monkeypatch.context() as patched:
        patched.setattr(display_evidence, "state_file_lock", _no_lock)
        assert not display_evidence.record_display_batch(
            [base], display_policy_version=_DISPLAY_POLICY_VERSION, scope="admin",
        )
    display_evidence.record_display_batch([{
        **base, "est_source": "官方",
        "actual": {"date": "2026-09-28", "rate": -0.6, "base_nav": "1.2"},
    }], display_policy_version=_DISPLAY_POLICY_VERSION, scope="admin")
    rows = _history_for("HK", display_policy_version=_DISPLAY_POLICY_VERSION)
    assert rows[0]["estimate"] == -0.5
    assert rows[0]["close_estimate"] == -0.5


@pytest.mark.parametrize(("row", "market", "target", "moment", "expected"), [
    ({"anchor_code": "sh000300"}, "cn", "20260928", "2026-09-28T15:01:00", False),
    ({"anchor_code": "sh000300"}, "cn", "20260928", "2026-09-28T15:02:00", True),
    # v1.13.6 北交所指数锚与沪深同 15:00 收盘、同落定缓冲。
    ({"anchor_code": "bj899050"}, "cn", "20261102", "2026-11-02T15:01:00", False),
    ({"anchor_code": "bj899050"}, "cn", "20261102", "2026-11-02T15:02:00", True),
    ({"anchor_code": "hkHSI"}, "hk", "20260928", "2026-09-28T16:09:00", False),
    ({"anchor_code": "hkHSI"}, "hk", "20260928", "2026-09-28T16:10:00", True),
    ({"anchor_code": "hkHSI"}, "hk", "20261224", "2026-12-24T12:05:00", False),
    ({"anchor_code": "hkHSI"}, "hk", "20261224", "2026-12-24T12:10:00", True),
    ({"anchor_code": "usIXIC", "est_source": "拟合·盘中(海外)"}, "us", "20260928",
     "2026-09-28T23:00:00", False),
    ({"anchor_code": "usIXIC", "est_source": "拟合·累计·盘中(海外)"}, "us", "20261008",
     "2026-10-08T23:00:00", False),
    ({"anchor_code": "usIXIC", "est_source": "拟合(海外)"}, "us", "20260928",
     "2026-09-29T04:02:00", True),
])
def test_display_after_close_follows_each_market(row, market, target, moment, expected):
    now = datetime.fromisoformat(moment).replace(tzinfo=BJT)
    assert display_evidence._display_market(row) == market
    assert display_evidence._display_after_close(row, market, target, now) is expected


@pytest.mark.parametrize(("anchor", "market"), [
    ("hkHSTECH", "hk"), ("usNDX", "us"), ("sh513010", "cn"), ("sz159792", "cn"),
    ("bj899050", "cn"),   # v1.13.6 北交所指数锚
    (None, "cn"), ("", "cn"),
])
def test_display_market_uses_anchor_family(anchor, market):
    assert display_evidence._display_market({"anchor_code": anchor}) == market


@pytest.mark.parametrize(("row", "target", "moment", "expected"), [
    ({"anchor_code": "sh000905"}, "20261020", "2026-10-20T10:55:00", False),
    ({"anchor_code": "sh000905"}, "20261020", "2026-10-20T15:01:59", False),
    ({"anchor_code": "sh000905"}, "20261020", "2026-10-20T15:02:00", True),
    ({}, "20261020", "2026-10-20T15:02:00", True),
    (None, "20261020", "2026-10-20T15:02:00", True),
    ({"anchor_code": "hkHSI"}, "20261020", "2026-10-20T16:09:00", False),
    ({"anchor_code": "hkHSI"}, "20261020", "2026-10-20T16:10:00", True),
    ({"anchor_code": "hkHSI"}, "20261224", "2026-12-24T12:10:00", True),
    ({"anchor_code": "usIXIC"}, "20261020", "2026-10-20T15:30:00", None),
])
def test_row_market_closed_matches_close_snapshot_rule(row, target, moment, expected):
    """公开入口与 close_snapshot 同一口径；美股锚交给海外分场，返回 None。"""
    now = datetime.fromisoformat(moment).replace(tzinfo=BJT)
    assert display_evidence.row_market_closed(row, target, now) is expected


def test_row_market_closed_requires_aware_clock():
    assert display_evidence.row_market_closed(
        {"anchor_code": "sh000300"}, "20261020", datetime(2026, 10, 20, 15, 30),
    ) is None
    assert display_evidence.row_market_closed({"anchor_code": "sh000300"}, "20261020", None) is None


def test_legacy_latest_without_close_marker_still_pairs(tmp_path, monkeypatch):
    """改版前落盘的待配对样本没有收盘标记，维持旧口径照常配对，不因升级丢样本。"""
    path = tmp_path / "evidence.json"
    path.write_text(json.dumps({"version": 1, "pending": {"A": {"20260928": {
        _DISPLAY_POLICY_VERSION: {
            "latest": {"estimate": 0.2, "source": "混合", "captured_at": "2026-09-28T15:05:00+08:00",
                       "revision": "", "scope": "u1"},
            "close_snapshot": None, "conflicts": [],
        },
    }}}, "history": {}, "diagnostics": {}}), encoding="utf-8")
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", path)
    display_evidence.record_display_batch([{
        "code": "A", "effective_date": "2026-09-28", "est_rate": 0.1, "est_source": "官方",
        "actual": {"date": "2026-09-28", "rate": 0.1, "base_nav": "1"},
    }], display_policy_version=_DISPLAY_POLICY_VERSION, scope="u1")
    rows = _history_for("A", display_policy_version=_DISPLAY_POLICY_VERSION)
    assert rows[0]["estimate"] == 0.2


def test_multi_session_target_is_diagnostic_not_display_sample(tmp_path, monkeypatch):
    path = tmp_path / "display_evidence.json"
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", path)
    display_evidence.record_display_batch([{
        "code": "Q", "effective_date": "2026-10-08", "est_source": "拟合·累计(海外)",
        "est_rate": 1.2, "actual": {"date": "2026-09-30", "rate": 0.0},
    }], display_policy_version=_DISPLAY_POLICY_VERSION)
    display_evidence.record_display_batch([{
        "code": "Q", "effective_date": "2026-10-08", "est_source": "官方",
        "est_rate": 1.0, "actual": {"date": "2026-10-08", "rate": 1.0},
    }], display_policy_version=_DISPLAY_POLICY_VERSION,
        incomparable_dates={"Q": {"20261008"}})

    ledger = display_evidence.load_display_evidence()
    assert _history_for(
        "Q", display_policy_version=_DISPLAY_POLICY_VERSION,
    ) == []
    assert ledger["diagnostics"]["Q"][0]["reason"] == "multi_session_incomparable"


def test_multi_session_block_is_recorded_on_diagnostic_and_counted_by_block(tmp_path, monkeypatch):
    """多场诊断带具体拦截原因：家族计数不变，block 细分单独可读。"""
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", tmp_path / "evidence.json")
    base = {"code": "Q", "effective_date": "2026-09-30"}
    display_evidence.record_display_batch([{
        **base, "est_source": "拟合(海外)", "est_rate": 1.2,
        "actual": {"date": "2026-09-29", "rate": 0.0},
    }], display_policy_version=_DISPLAY_POLICY_VERSION)
    display_evidence.record_display_batch([{
        **base, "est_source": "官方", "est_rate": 1.0,
        "actual": {"date": "2026-09-30", "rate": 1.0},
    }], display_policy_version=_DISPLAY_POLICY_VERSION, incomparable_dates={"Q": {
        "20260930": {"reason": "multi_session_incomparable", "block": "fx_close_recovery"},
    }})

    ledger = display_evidence.load_display_evidence()
    assert ledger["diagnostics"]["Q"] == [{
        "date": "20260930", "display_policy_version": _DISPLAY_POLICY_VERSION,
        "reason": "multi_session_incomparable", "block": "fx_close_recovery",
        "estimate": 1.2, "official": 1.0,
    }]
    assert _history_for("Q", display_policy_version=_DISPLAY_POLICY_VERSION) == []
    assert display_evidence.display_diagnostics(
        display_policy_version=_DISPLAY_POLICY_VERSION,
    ) == {"Q": {"multi_session_incomparable": 1}}
    assert display_evidence.display_incomparable_blocks(
        display_policy_version=_DISPLAY_POLICY_VERSION,
    ) == {"Q": {"fx_close_recovery": 1}}


def test_legacy_diagnostic_rows_without_block_stay_readable(tmp_path, monkeypatch):
    """改版前无 block 的旧行照常计入家族计数，细分归入家族名；其他策略/原因不混入。"""
    path = tmp_path / "evidence.json"
    path.write_text(json.dumps({"version": 1, "pending": {}, "history": {}, "diagnostics": {
        "Q": [
            {"date": "20260925", "display_policy_version": _DISPLAY_POLICY_VERSION,
             "reason": "multi_session_incomparable"},
            {"date": "20260930", "display_policy_version": _DISPLAY_POLICY_VERSION,
             "reason": "multi_session_incomparable", "block": "fx_close_recovery"},
            {"date": "20261008", "display_policy_version": _DISPLAY_POLICY_VERSION,
             "reason": "multi_session_incomparable", "block": ""},
            {"date": "20261009", "display_policy_version": _DISPLAY_POLICY_VERSION,
             "reason": "account_projection_conflict"},
            {"date": "20260924", "display_policy_version": "old_policy",
             "reason": "multi_session_incomparable", "block": "multi_session_target"},
        ],
    }}), encoding="utf-8")
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", path)

    assert display_evidence.display_diagnostics(
        display_policy_version=_DISPLAY_POLICY_VERSION,
    ) == {"Q": {"multi_session_incomparable": 3, "account_projection_conflict": 1}}
    assert display_evidence.display_incomparable_blocks(
        display_policy_version=_DISPLAY_POLICY_VERSION,
    ) == {"Q": {"multi_session_incomparable": 2, "fx_close_recovery": 1}}


def test_valuation_payload_passes_multi_session_block_to_display_diagnostic(tmp_path, monkeypatch):
    """端到端：cache 的 multi_session_diag.block 经 get_valuation_payload 落到展示诊断行。"""
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", tmp_path / "evidence.json")
    store = FakeStore(funds=[{"code": "A", "name": "A", "shares": "0"}])
    row = {"code": "A", "name": "A", "effective_date": "20260930"}
    monkeypatch.setattr("web.services.api_service.get_monitor_result", lambda **_: {"results": [{
        **row, "est_rate": 0.2, "est_source": "混合",
        "actual": {"date": "2026-09-29", "rate": 0.0},
    }], "quote_snapshot": {}})
    monkeypatch.setattr("web.services.api_service._cache_view", lambda: {
        "A": {"pending_estimates": {"20260930": {"rate": 0.2}}},
    })
    assert get_valuation_payload(store)["display_evidence_status"]["persisted"] is True

    monkeypatch.setattr("web.services.api_service.get_monitor_result", lambda **_: {"results": [{
        **row, "est_rate": 0.5, "est_source": "官方",
        "actual": {"date": "2026-09-30", "rate": 0.5},
    }], "quote_snapshot": {}})
    monkeypatch.setattr("web.services.api_service._cache_view", lambda: {"A": {
        "multi_session_diag": [{"date": "2026-09-30", "block": "fx_close_recovery"}],
    }})
    assert get_valuation_payload(store)["display_evidence_status"]["persisted"] is True

    diag = display_evidence.load_display_evidence()["diagnostics"]["A"]
    assert [(r["date"], r["reason"], r.get("block")) for r in diag] == [
        ("20260930", "multi_session_incomparable", "fx_close_recovery"),
    ]


def test_rejected_official_label_is_not_display_sample(tmp_path, monkeypatch):
    path = tmp_path / "display_evidence.json"
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", path)
    display_evidence.record_display_batch([{
        "code": "A", "effective_date": "2026-09-28", "est_source": "混合",
        "est_rate": 0.5, "actual": {"date": "2026-09-27", "rate": 0.0},
    }], display_policy_version=_DISPLAY_POLICY_VERSION)
    display_evidence.record_display_batch([{
        "code": "A", "effective_date": "2026-09-28", "est_source": "官方",
        "est_rate": 9.0, "actual": {"date": "2026-09-28", "rate": 9.0},
    }], display_policy_version=_DISPLAY_POLICY_VERSION,
        incomparable_dates={"A": {"20260928": "official_label_rejected"}})
    assert _history_for(
        "A", display_policy_version=_DISPLAY_POLICY_VERSION,
    ) == []
    assert display_evidence.display_diagnostics(
        display_policy_version=_DISPLAY_POLICY_VERSION,
    )["A"] == {"official_label_rejected": 1}


def test_same_revision_cross_account_conflict_is_diagnostic(tmp_path, monkeypatch):
    path = tmp_path / "display_evidence.json"
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", path)
    base = {
        "code": "A", "effective_date": "2026-09-28", "est_time": "2026-09-28 15:00",
        "est_source": "混合", "actual": {"date": "2026-09-27", "rate": 0.0},
        "_display_revision": "quote:7:1000.0",
    }
    display_evidence.record_display_batch(
        [{**base, "est_rate": 0.2}], display_policy_version=_DISPLAY_POLICY_VERSION, scope="u1",
    )
    display_evidence.record_display_batch(
        [{**base, "est_rate": 0.3}], display_policy_version=_DISPLAY_POLICY_VERSION, scope="u2",
    )
    display_evidence.record_display_batch([{
        **base, "est_rate": 0.1, "est_source": "官方",
        "actual": {"date": "2026-09-28", "rate": 0.1, "base_nav": 1.0},
    }], display_policy_version=_DISPLAY_POLICY_VERSION, scope="u1")
    ledger = display_evidence.load_display_evidence()
    assert _history_for(
        "A", display_policy_version=_DISPLAY_POLICY_VERSION,
    ) == []
    assert ledger["diagnostics"]["A"][0]["reason"] == "account_projection_conflict"


def test_same_scope_same_revision_can_advance_latest(tmp_path, monkeypatch):
    path = tmp_path / "display_evidence.json"
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", path)
    base = {
        "code": "A", "effective_date": "2026-09-28", "_display_revision": "snapshot-1",
        "est_source": "拟合", "actual": {"date": "2026-09-27", "rate": 0.0},
    }
    display_evidence.record_display_batch(
        [{**base, "est_rate": 0.2}], display_policy_version=_DISPLAY_POLICY_VERSION, scope="u1",
    )
    display_evidence.record_display_batch(
        [{**base, "est_rate": 0.4}], display_policy_version=_DISPLAY_POLICY_VERSION, scope="u1",
    )
    display_evidence.record_display_batch([{
        **base, "est_rate": 0.1, "est_source": "官方",
        "actual": {"date": "2026-09-28", "rate": 0.1, "base_nav": 1.0},
    }], display_policy_version=_DISPLAY_POLICY_VERSION, scope="u1")
    rows = _history_for("A", display_policy_version=_DISPLAY_POLICY_VERSION)
    assert rows[0]["estimate"] == 0.4


def test_corrupt_ledger_is_not_overwritten(tmp_path, monkeypatch):
    path = tmp_path / "display_evidence.json"
    path.write_text("{broken", encoding="utf-8")
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", path)
    before = path.read_bytes()
    with pytest.raises(display_evidence.DisplayEvidenceCorruptError):
        display_evidence.record_display_batch([{
            "code": "A", "effective_date": "2026-09-28", "est_rate": 0.2,
            "est_source": "混合", "actual": {},
        }], display_policy_version=_DISPLAY_POLICY_VERSION)
    assert path.read_bytes() == before


@pytest.mark.parametrize("field,bad_value", [
    ("pending", {"A": []}),
    ("pending", {"A": {"20260928": []}}),
    ("history", {"A": {}}),
    ("diagnostics", {"A": {}}),
])
def test_nested_corrupt_ledger_is_not_overwritten(tmp_path, monkeypatch, field, bad_value):
    path = tmp_path / "display_evidence.json"
    payload = {"version": 1, "pending": {}, "history": {}, "diagnostics": {}}
    payload[field] = bad_value
    path.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", path)
    before = path.read_bytes()

    with pytest.raises(display_evidence.DisplayEvidenceCorruptError):
        display_evidence.record_display_batch([{
            "code": "A", "effective_date": "2026-09-28", "est_rate": 0.2,
            "est_source": "混合", "actual": {},
        }], display_policy_version=_DISPLAY_POLICY_VERSION)

    assert path.read_bytes() == before


def test_non_read_only_owner_scope_dedupes_and_excludes_read_only(monkeypatch):
    class Store:
        def __init__(self, username):
            self.username = username

    stores = [Store("admin"), Store("demo_user"), Store("viewer")]
    monkeypatch.setattr(system_fund_scope, "load_auth_config", lambda *_: {"users": {
        "admin": {"role": "admin"},
        "demo_user": {"role": "user"},
        "viewer": {"role": "read_only", "owner": "demo_user"},
    }})
    selected = system_fund_scope.filter_writable_owner_stores(stores)
    assert [store.username for store in selected] == ["admin", "demo_user"]


def test_owner_scope_normalizes_auth_read_failure(monkeypatch):
    monkeypatch.setattr(
        system_fund_scope, "load_auth_config",
        lambda *_: (_ for _ in ()).throw(OSError("permission denied")),
    )

    with pytest.raises(system_fund_scope.SystemFundScopeError):
        system_fund_scope.filter_writable_owner_stores([FakeStore()])


def test_owner_scope_rejects_unregistered_user_directories(monkeypatch):
    monkeypatch.setattr(
        system_fund_scope, "load_auth_config",
        lambda *_: {"users": {"admin": {"role": "admin"}}},
    )

    with pytest.raises(system_fund_scope.SystemFundScopeError):
        system_fund_scope.filter_writable_owner_stores([FakeStore(username="orphan")])


def test_owner_scope_missing_auth_fails_closed_when_user_directory_exists(
        tmp_path, monkeypatch):
    monkeypatch.setattr(system_fund_scope, "DATA_DIR", tmp_path)
    monkeypatch.setattr(system_fund_scope, "load_auth_config", lambda *_: {})

    with pytest.raises(system_fund_scope.SystemFundScopeError):
        system_fund_scope.filter_writable_owner_stores([FakeStore()])
    assert system_fund_scope.filter_writable_owner_stores([]) == []


@pytest.mark.parametrize("failure", ["io", "decode", "structure", "stat"])
def test_partial_system_scope_retries_unchanged_files(tmp_path, monkeypatch, failure):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(system_fund_scope, "DATA_DIR", tmp_path)
    stores = [UserStore("sample_one"), UserStore("sample_two")]
    codes = ["990621", "990622"]
    for store, code in zip(stores, codes):
        store.ensure_dirs()
        with store.lock:
            store.save_funds([{
                "code": code, "name": "示例基金", "shares": "12.50",
                "cost": "2.4000", "total_cost": "30.00",
            }])
    monkeypatch.setattr(system_fund_scope, "writable_owner_stores", lambda: stores)
    target = stores[1].funds_file
    reads = []
    original = type(target).open

    def flaky_open(path, *args, **kwargs):
        if path == target:
            reads.append(path)
            if len(reads) == 1:
                if failure == "io":
                    raise PermissionError("temporary")
                if failure == "decode":
                    return io.StringIO("{")
                if failure == "structure":
                    return io.StringIO('{"funds": 7}')
        return original(path, *args, **kwargs)

    monkeypatch.setattr(type(target), "open", flaky_open)
    if failure == "stat":
        identity = system_fund_scope.file_identity
        def flaky_identity(path):
            if path == target and not reads:
                raise PermissionError("temporary")
            return identity(path)
        monkeypatch.setattr(system_fund_scope, "file_identity", flaky_identity)
    first = system_fund_scope.tracked_funds()
    assert set(first) == (set(codes) if failure == "stat" else {codes[0]})
    assert set(system_fund_scope.tracked_funds()) == set(codes)
    assert set(system_fund_scope.tracked_funds()) == set(codes)
    assert len(reads) == 2


def test_later_snapshot_clears_old_cross_account_conflict(tmp_path, monkeypatch):
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", tmp_path / "evidence.json")
    base = {"code": "A", "effective_date": "2026-09-28", "est_source": "混合",
            "actual": {"date": "2026-09-27", "rate": 0.0}}
    for scope, rate in (("u1", 0.2), ("u2", 0.3)):
        display_evidence.record_display_batch(
            [{**base, "est_rate": rate, "_display_revision": "quote:7:1000"}],
            display_policy_version=_DISPLAY_POLICY_VERSION, scope=scope,
        )
    for scope in ("u1", "u2"):
        display_evidence.record_display_batch(
            [{**base, "est_rate": 0.4, "_display_revision": "quote:8:1010"}],
            display_policy_version=_DISPLAY_POLICY_VERSION, scope=scope,
        )
    display_evidence.record_display_batch([{
        **base, "est_rate": 0.1, "est_source": "官方",
        "actual": {"date": "2026-09-28", "rate": 0.1, "base_nav": 1},
    }], display_policy_version=_DISPLAY_POLICY_VERSION, scope="u1")
    rows = _history_for("A", display_policy_version=_DISPLAY_POLICY_VERSION)
    assert rows[0]["estimate"] == 0.4


def test_get_valuation_captures_true_snapshot_without_private_share_file(monkeypatch, tmp_path):
    """采集只带快照身份与待配对标记；账户份额改为读取时按流水逆推，不再落私有份额文件。"""
    store = FakeStore(root=tmp_path, funds=[{
        "code": "A", "name": "A", "shares": "50",
        "history": [
            {"type": "buy", "date": "2026-09-20", "shares": "100"},
            {"type": "sell", "date": "2026-09-28", "shares": "50"},
        ],
    }])
    monitor = {"results": [{
        "code": "A", "name": "A", "effective_date": "20260928", "est_rate": 0.2,
        "est_source": "混合", "actual": {"date": "2026-09-27", "rate": 0.0},
    }], "quote_snapshot": {"seq": 9, "source": "stream", "published_wall": 1234.5}}
    cache = {"A": {"pending_estimates": {"20260928": {"rate": 0.2}}}}
    captured = []
    monkeypatch.setattr("web.services.api_service.get_monitor_result", lambda **_: monitor)
    monkeypatch.setattr("web.services.api_service._cache_view", lambda: cache)
    monkeypatch.setattr(display_evidence, "record_display_batch",
                        lambda rows, **_: captured.extend(rows) or True)
    get_valuation_payload(store)
    assert captured[0]["_display_revision"] == "quote:9:1234.5"
    assert captured[0]["_display_pending"] is True
    assert "_account_shares" not in captured[0]
    assert not (tmp_path / "display_error_exposure.json").exists()


def test_mixed_snapshot_does_not_claim_cross_account_revision(monkeypatch):
    store = FakeStore(funds=[{"code": "A", "name": "A", "shares": "0"}])
    monitor = {"results": [{
        "code": "A", "name": "A", "effective_date": "20260928", "est_rate": 0.2,
        "est_source": "混合", "actual": {"date": "2026-09-27", "rate": 0.0},
    }], "quote_snapshot": {"seq": 9, "source": "mixed", "published_wall": 1234.5}}
    cache = {"A": {"pending_estimates": {"20260928": {"rate": 0.2}}}}
    captured = []
    monkeypatch.setattr("web.services.api_service.get_monitor_result", lambda **_: monitor)
    monkeypatch.setattr("web.services.api_service._cache_view", lambda: cache)
    monkeypatch.setattr(display_evidence, "record_display_batch",
                        lambda rows, **_: captured.extend(rows) or True)
    get_valuation_payload(store)
    assert captured[0]["_display_revision"] == ""


def test_mixed_two_accounts_with_different_values_are_not_false_conflict(tmp_path, monkeypatch):
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", tmp_path / "evidence.json")
    base = {"code": "A", "effective_date": "2026-09-28", "est_source": "混合",
            "_display_revision": "", "actual": {"date": "2026-09-27", "rate": 0}}
    display_evidence.record_display_batch(
        [{**base, "est_rate": 0.2}], display_policy_version=_DISPLAY_POLICY_VERSION, scope="u1",
    )
    display_evidence.record_display_batch(
        [{**base, "est_rate": 0.3}], display_policy_version=_DISPLAY_POLICY_VERSION, scope="u2",
    )
    display_evidence.record_display_batch([{
        **base, "est_rate": 0.1, "est_source": "官方",
        "actual": {"date": "2026-09-28", "rate": 0.1, "base_nav": 1},
    }], display_policy_version=_DISPLAY_POLICY_VERSION, scope="u1")
    assert _history_for(
        "A", display_policy_version=_DISPLAY_POLICY_VERSION,
    )[0]["estimate"] == 0.3
    assert display_evidence.display_diagnostics(
        display_policy_version=_DISPLAY_POLICY_VERSION,
    ).get("A", {}).get("account_projection_conflict", 0) == 0


def test_strict_lock_failure_does_not_break_valuation(monkeypatch):
    store = FakeStore(funds=[])
    monkeypatch.setattr("web.services.api_service.get_monitor_result",
                        lambda **_: {"results": [], "quote_snapshot": {}})
    monkeypatch.setattr("web.services.api_service._cache_view", lambda: {})
    monkeypatch.setattr(
        display_evidence, "record_display_batch",
        lambda *_, **__: (_ for _ in ()).throw(RuntimeError("strict global lock")),
    )
    payload = get_valuation_payload(store)
    assert payload["display_evidence_status"] == {
        "persisted": False, "reason": "evidence_write_failed",
    }


def test_corrupt_global_ledger_precheck_marks_valuation_unpersisted(tmp_path, monkeypatch):
    path = tmp_path / "display_evidence.json"
    path.write_text("{broken", encoding="utf-8")
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", path)
    monkeypatch.setattr("web.services.api_service.get_monitor_result",
                        lambda **_: {"results": [], "quote_snapshot": {}})
    monkeypatch.setattr("web.services.api_service._cache_view", lambda: {})
    before = path.read_bytes()

    payload = get_valuation_payload(FakeStore(funds=[]))

    assert payload["display_evidence_status"] == {
        "persisted": False, "reason": "evidence_write_failed",
    }
    assert path.read_bytes() == before


def test_nested_corrupt_global_ledger_marks_valuation_unpersisted(tmp_path, monkeypatch):
    path = tmp_path / "display_evidence.json"
    path.write_text(json.dumps({
        "version": 1, "pending": {"A": []}, "history": {}, "diagnostics": {},
    }), encoding="utf-8")
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", path)
    monkeypatch.setattr("web.services.api_service.get_monitor_result",
                        lambda **_: {"results": [], "quote_snapshot": {}})
    monkeypatch.setattr("web.services.api_service._cache_view", lambda: {})
    before = path.read_bytes()

    payload = get_valuation_payload(FakeStore(funds=[]))

    assert payload["display_evidence_status"] == {
        "persisted": False, "reason": "evidence_write_failed",
    }
    assert path.read_bytes() == before


def test_ledger_corruption_after_precheck_marks_valuation_unpersisted(tmp_path, monkeypatch):
    path = tmp_path / "display_evidence.json"
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", path)
    store = FakeStore(funds=[{"code": "A", "name": "A", "shares": "0"}])
    monitor = {"results": [{
        "code": "A", "name": "A", "effective_date": "20260928", "est_rate": 0.2,
        "est_source": "混合", "actual": {"date": "2026-09-27", "rate": 0.0},
    }], "quote_snapshot": {}}
    monkeypatch.setattr("web.services.api_service.get_monitor_result", lambda **_: monitor)
    monkeypatch.setattr("web.services.api_service._cache_view", lambda: {
        "A": {"pending_estimates": {"20260928": {"rate": 0.2}}},
    })

    class CorruptOnEnter:
        def __enter__(self):
            path.write_text("{raced", encoding="utf-8")

        def __exit__(self, exc_type, exc, traceback):
            return False

    monkeypatch.setattr(display_evidence, "state_file_lock", lambda _path: CorruptOnEnter())

    payload = get_valuation_payload(store)

    assert payload["display_evidence_status"] == {
        "persisted": False, "reason": "evidence_write_failed",
    }
    assert path.read_text(encoding="utf-8") == "{raced"


def test_non_admin_error_history_never_projects_other_owner_codes(monkeypatch):
    store = FakeStore(funds=[{"code": "OWN", "name": "自己的", "shares": "0"}])
    monkeypatch.setattr("web.services.error_history_service.load_cache_readonly", lambda: {
        "OWN": {"error_history": []}, "OTHER": {"error_history": []},
    })
    monkeypatch.setattr("web.services.error_history_service.system_tracked_funds",
                        lambda: {"OTHER": {"code": "OTHER", "name": "其他账户"}})
    monkeypatch.setattr(display_evidence, "display_histories", lambda **_: {})
    monkeypatch.setattr(display_evidence, "display_diagnostics", lambda **_: {})
    payload = build_error_history_payload(store, viewer_role="user")
    assert payload["scope"] == "account"
    assert [item["code"] for item in payload["items"]] == ["OWN"]
    assert payload["items"][0]["in_account"] is True


def test_admin_error_history_scope_fallback_is_labeled_account(monkeypatch):
    store = FakeStore(funds=[{"code": "OWN", "name": "自己的", "shares": "0"}])
    monkeypatch.setattr("web.services.error_history_service.load_cache_readonly", lambda: {})
    monkeypatch.setattr(
        "web.services.error_history_service.system_tracked_funds",
        lambda: (_ for _ in ()).throw(system_fund_scope.SystemFundScopeError("认证损坏")),
    )
    monkeypatch.setattr(display_evidence, "display_histories", lambda **_: {})
    monkeypatch.setattr(display_evidence, "display_diagnostics", lambda **_: {})

    payload = build_error_history_payload(store, viewer_role="admin")

    assert payload["scope"] == "account"
    assert [item["code"] for item in payload["items"]] == ["OWN"]


def test_error_history_display_incomparable_reasons_match_family_count(monkeypatch):
    """误差表诊断：细分条数之和恒等于 display_incomparable；细分对不上时退回家族名。"""
    store = FakeStore(funds=[
        {"code": "FX", "name": "FX", "shares": "0"},
        {"code": "RACE", "name": "RACE", "shares": "0"},
        {"code": "NONE", "name": "NONE", "shares": "0"},
    ])
    monkeypatch.setattr("web.services.error_history_service.load_cache_readonly", lambda: {})
    monkeypatch.setattr(display_evidence, "display_histories", lambda **_: {})
    monkeypatch.setattr(display_evidence, "display_diagnostics", lambda **_: {
        "FX": {"multi_session_incomparable": 3, "account_projection_conflict": 1},
        "RACE": {"multi_session_incomparable": 2},
    })
    monkeypatch.setattr(display_evidence, "display_incomparable_blocks", lambda **_: {
        "FX": {"fx_close_recovery": 2, "multi_session_incomparable": 1},
        "RACE": {"fx_close_recovery": 1},
    })

    payload = build_error_history_payload(store, viewer_role="user")
    diag = {item["code"]: item["diagnostics"] for item in payload["items"]}

    assert diag["FX"]["display_incomparable"] == 3
    assert diag["FX"]["display_incomparable_reasons"] == {
        "fx_close_recovery": 2, "multi_session_incomparable": 1,
    }
    assert diag["FX"]["display_conflict"] == 1
    assert diag["RACE"]["display_incomparable"] == 2
    assert diag["RACE"]["display_incomparable_reasons"] == {"multi_session_incomparable": 2}
    assert diag["NONE"]["display_incomparable"] == 0
    assert diag["NONE"]["display_incomparable_reasons"] == {}


def _no_lock(_path):
    raise AssertionError("展示值未变化时不应取锁重读账本")


def test_new_quote_seq_with_same_display_does_not_rewrite_ledger(tmp_path, monkeypatch):
    """热流序号每 5 秒推进；展示值不变时既不取锁也不改写账本。"""
    path = tmp_path / "display_evidence.json"
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", path)
    base = {"code": "A", "effective_date": "2026-09-28", "est_source": "混合",
            "est_rate": 0.2, "actual": {"date": "2026-09-27", "rate": 0.0}}
    assert display_evidence.record_display_batch(
        [{**base, "_display_revision": "quote:1:1000.0"}],
        display_policy_version=_DISPLAY_POLICY_VERSION, scope="u1",
    )
    before = path.read_bytes()
    with monkeypatch.context() as patched:
        patched.setattr(display_evidence, "state_file_lock", _no_lock)
        for seq in range(2, 6):
            assert not display_evidence.record_display_batch(
                [{**base, "_display_revision": f"quote:{seq}:{1000.0 + seq}"}],
                display_policy_version=_DISPLAY_POLICY_VERSION, scope="u1",
            )
    assert path.read_bytes() == before
    assert display_evidence.record_display_batch(
        [{**base, "est_rate": 0.3, "_display_revision": "quote:6:1006.0"}],
        display_policy_version=_DISPLAY_POLICY_VERSION, scope="u1",
    )
    latest = display_evidence.load_display_evidence()["pending"]["A"]["20260928"][
        _DISPLAY_POLICY_VERSION]["latest"]
    assert latest["estimate"] == 0.3
    assert latest["revision"] == "quote:6:1006.0"


def test_cross_account_conflict_detected_without_persisting_every_seq(tmp_path, monkeypatch):
    """序号只在内存推进；同一快照不同账户算出不同展示值仍判冲突，且不进样本。"""
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", tmp_path / "evidence.json")
    base = {"code": "A", "effective_date": "2026-09-28", "est_source": "混合",
            "actual": {"date": "2026-09-27", "rate": 0.0}}
    display_evidence.record_display_batch(
        [{**base, "est_rate": 0.2, "_display_revision": "quote:1:1000"}],
        display_policy_version=_DISPLAY_POLICY_VERSION, scope="u1",
    )
    assert not display_evidence.record_display_batch(
        [{**base, "est_rate": 0.2, "_display_revision": "quote:2:1005"}],
        display_policy_version=_DISPLAY_POLICY_VERSION, scope="u1",
    )
    assert display_evidence.record_display_batch(
        [{**base, "est_rate": 0.3, "_display_revision": "quote:2:1005"}],
        display_policy_version=_DISPLAY_POLICY_VERSION, scope="u2",
    )
    sample = display_evidence.load_display_evidence()["pending"]["A"]["20260928"][
        _DISPLAY_POLICY_VERSION]
    assert sample["latest"]["estimate"] == 0.2
    assert sample["conflicts"] == [
        {"revision": "quote:2:1005", "first_scope": "u1", "other_scope": "u2"},
    ]
    display_evidence.record_display_batch([{
        **base, "est_rate": 0.1, "est_source": "官方",
        "actual": {"date": "2026-09-28", "rate": 0.1, "base_nav": 1},
    }], display_policy_version=_DISPLAY_POLICY_VERSION, scope="u1")
    assert _history_for(
        "A", display_policy_version=_DISPLAY_POLICY_VERSION,
    ) == []
    assert display_evidence.display_diagnostics(
        display_policy_version=_DISPLAY_POLICY_VERSION,
    )["A"] == {"account_projection_conflict": 1}


def test_next_snapshot_clears_conflict_even_when_display_unchanged(tmp_path, monkeypatch):
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", tmp_path / "evidence.json")
    base = {"code": "A", "effective_date": "2026-09-28", "est_source": "混合",
            "actual": {"date": "2026-09-27", "rate": 0.0}}
    for scope, rate in (("u1", 0.2), ("u2", 0.3)):
        display_evidence.record_display_batch(
            [{**base, "est_rate": rate, "_display_revision": "quote:7:1000"}],
            display_policy_version=_DISPLAY_POLICY_VERSION, scope=scope,
        )
    assert display_evidence.record_display_batch(
        [{**base, "est_rate": 0.2, "_display_revision": "quote:8:1005"}],
        display_policy_version=_DISPLAY_POLICY_VERSION, scope="u1",
    )
    sample = display_evidence.load_display_evidence()["pending"]["A"]["20260928"][
        _DISPLAY_POLICY_VERSION]
    assert sample["conflicts"] == []
    display_evidence.record_display_batch([{
        **base, "est_rate": 0.1, "est_source": "官方",
        "actual": {"date": "2026-09-28", "rate": 0.1, "base_nav": 1},
    }], display_policy_version=_DISPLAY_POLICY_VERSION, scope="u1")
    rows = _history_for("A", display_policy_version=_DISPLAY_POLICY_VERSION)
    assert rows[0]["estimate"] == 0.2


def test_unusable_official_rate_settles_only_with_known_block_reason(tmp_path, monkeypatch):
    """官方涨幅不可用：有明确隔离原因才结算为诊断；否则不取锁空转，等待可用官净。"""
    path = tmp_path / "evidence.json"
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", path)
    base = {"code": "A", "effective_date": "2026-09-28", "est_source": "混合",
            "est_rate": 0.2, "actual": {"date": "2026-09-27", "rate": 0.0}}
    display_evidence.record_display_batch(
        [base], display_policy_version=_DISPLAY_POLICY_VERSION, scope="u1",
    )
    unusable = {**base, "est_rate": None, "est_source": "官方",
                "actual": {"date": "2026-09-28", "rate": float("nan")}}
    with monkeypatch.context() as patched:
        patched.setattr(display_evidence, "state_file_lock", _no_lock)
        assert not display_evidence.record_display_batch(
            [unusable], display_policy_version=_DISPLAY_POLICY_VERSION, scope="u1",
        )
    assert display_evidence.record_display_batch(
        [unusable], display_policy_version=_DISPLAY_POLICY_VERSION, scope="u1",
        incomparable_dates={"A": {"20260928": "official_label_unusable"}},
    )
    ledger = display_evidence.load_display_evidence()
    assert "A" not in ledger["pending"]
    assert ledger["diagnostics"]["A"][0]["reason"] == "official_label_unusable"


def test_error_history_exposes_pre_close_diagnostic(monkeypatch):
    store = FakeStore(funds=[{"code": "HK", "name": "港股指数", "shares": "0"}])
    monkeypatch.setattr("web.services.error_history_service.load_cache_readonly", lambda: {})
    monkeypatch.setattr(display_evidence, "display_histories", lambda **_: {})
    monkeypatch.setattr(display_evidence, "display_diagnostics",
                        lambda **_: {"HK": {"display_pre_close": 2}})
    payload = build_error_history_payload(store, viewer_role="user")
    assert payload["items"][0]["diagnostics"]["display_pre_close"] == 2


def _hk_row(rate, *, source="拟合(海外)", actual_date="2026-09-25", official_rate=0.0):
    return {"code": "HK", "effective_date": "2026-09-29", "anchor_code": "hkHSI",
            "est_source": source, "est_rate": rate,
            "actual": {"date": actual_date, "rate": official_rate, "base_nav": "1.2"}}


def test_hk_official_before_close_waits_and_pairs_post_close_display(tmp_path, monkeypatch):
    """官净早于港股收盘到达：不丢待配对，收盘后首次非官方展示到来时再配。"""
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", tmp_path / "evidence.json")
    _at(monkeypatch, "2026-09-29T15:05:00")
    display_evidence.record_display_batch(
        [_hk_row(0.2)], display_policy_version=_DISPLAY_POLICY_VERSION, scope="admin",
    )
    _at(monkeypatch, "2026-09-29T15:30:00")
    assert display_evidence.record_display_batch(
        [_hk_row(0.3, actual_date="2026-09-29", official_rate=-0.6)],
        display_policy_version=_DISPLAY_POLICY_VERSION, scope="admin",
    )
    sample = _pending_sample("HK", "20260929")
    assert sample["official"] == {"date": "20260929", "rate": -0.6, "base_nav": "1.2"}
    assert sample["latest"]["estimate"] == 0.2
    assert display_evidence.display_diagnostics(display_policy_version=_DISPLAY_POLICY_VERSION) == {}

    _at(monkeypatch, "2026-09-29T16:20:00")
    assert display_evidence.record_display_batch(
        [_hk_row(0.5, actual_date="2026-09-29", official_rate=-0.6)],
        display_policy_version=_DISPLAY_POLICY_VERSION, scope="admin",
    )
    rows = _history_for("HK", display_policy_version=_DISPLAY_POLICY_VERSION)
    assert [(r["date"], r["estimate"], r["official"], r["diff"], r["close_estimate"])
            for r in rows] == [("2026-09-29", 0.5, -0.6, 1.1, 0.5)]
    assert rows[0]["official_base_nav"] == "1.2"
    assert "HK" not in display_evidence.load_display_evidence()["pending"]
    assert display_evidence.display_diagnostics(display_policy_version=_DISPLAY_POLICY_VERSION) == {}


def test_hk_official_before_close_finalizes_when_display_turns_official(tmp_path, monkeypatch):
    """收盘后展示已是官方回显：不拿官方值冒充展示，按收盘前展示诊断收尾。"""
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", tmp_path / "evidence.json")
    _at(monkeypatch, "2026-09-29T15:05:00")
    display_evidence.record_display_batch(
        [_hk_row(0.2)], display_policy_version=_DISPLAY_POLICY_VERSION, scope="admin",
    )
    official = _hk_row(-0.6, source="官方", actual_date="2026-09-29", official_rate=-0.6)
    _at(monkeypatch, "2026-09-29T15:30:00")
    display_evidence.record_display_batch(
        [official], display_policy_version=_DISPLAY_POLICY_VERSION, scope="admin",
    )
    with monkeypatch.context() as patched:
        patched.setattr(display_evidence, "state_file_lock", _no_lock)
        _at(patched, "2026-09-29T15:40:00")
        assert not display_evidence.record_display_batch(
            [official], display_policy_version=_DISPLAY_POLICY_VERSION, scope="admin",
        )
    _at(monkeypatch, "2026-09-29T16:20:00")
    assert display_evidence.record_display_batch(
        [official], display_policy_version=_DISPLAY_POLICY_VERSION, scope="admin",
    )
    assert _history_for(
        "HK", display_policy_version=_DISPLAY_POLICY_VERSION,
    ) == []
    assert display_evidence.display_diagnostics(
        display_policy_version=_DISPLAY_POLICY_VERSION,
    )["HK"] == {"display_pre_close": 1}
    assert "HK" not in display_evidence.load_display_evidence()["pending"]


def test_official_after_close_without_post_close_display_settles_immediately(tmp_path, monkeypatch):
    """官净在收盘后才到、之前只有盘中采集：展示已无法再补，立即按收盘前诊断收尾。"""
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", tmp_path / "evidence.json")
    _at(monkeypatch, "2026-09-29T15:05:00")
    display_evidence.record_display_batch(
        [_hk_row(0.2)], display_policy_version=_DISPLAY_POLICY_VERSION, scope="admin",
    )
    _at(monkeypatch, "2026-09-29T19:05:00")
    display_evidence.record_display_batch(
        [_hk_row(-0.6, source="官方", actual_date="2026-09-29", official_rate=-0.6)],
        display_policy_version=_DISPLAY_POLICY_VERSION, scope="admin",
    )
    assert "HK" not in display_evidence.load_display_evidence()["pending"]
    assert display_evidence.display_diagnostics(
        display_policy_version=_DISPLAY_POLICY_VERSION,
    )["HK"] == {"display_pre_close": 1}


def test_official_day_capture_never_creates_pending(tmp_path, monkeypatch):
    """官净日的非官方展示只能补给早到官净的等待样本，不能在官净到达后凭空生成证据。"""
    path = tmp_path / "evidence.json"
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", path)
    _at(monkeypatch, "2026-09-29T16:20:00")
    with monkeypatch.context() as patched:
        patched.setattr(display_evidence, "state_file_lock", _no_lock)
        assert not display_evidence.record_display_batch(
            [_hk_row(0.5, actual_date="2026-09-29", official_rate=-0.6)],
            display_policy_version=_DISPLAY_POLICY_VERSION, scope="admin",
        )
    assert not path.exists()


def test_awaiting_sample_skipped_by_next_official_is_pre_close(tmp_path, monkeypatch):
    """等待收盘后展示的样本被下一官净日越过：记收盘前展示，而不是跳日孤儿。"""
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", tmp_path / "evidence.json")
    _at(monkeypatch, "2026-09-29T15:05:00")
    display_evidence.record_display_batch(
        [_hk_row(0.2)], display_policy_version=_DISPLAY_POLICY_VERSION, scope="admin",
    )
    _at(monkeypatch, "2026-09-29T15:30:00")
    display_evidence.record_display_batch(
        [_hk_row(-0.6, source="官方", actual_date="2026-09-29", official_rate=-0.6)],
        display_policy_version=_DISPLAY_POLICY_VERSION, scope="admin",
    )
    _at(monkeypatch, "2026-09-30T19:05:00")
    display_evidence.record_display_batch([{
        **_hk_row(0.4, source="官方", actual_date="2026-09-30", official_rate=0.4),
        "effective_date": "2026-09-30",
    }], display_policy_version=_DISPLAY_POLICY_VERSION, scope="admin")
    assert display_evidence.display_diagnostics(
        display_policy_version=_DISPLAY_POLICY_VERSION,
    )["HK"] == {"display_pre_close": 1}


def test_corrupt_early_official_marker_is_not_overwritten(tmp_path, monkeypatch):
    path = tmp_path / "evidence.json"
    path.write_text(json.dumps({"version": 1, "pending": {"HK": {"20260929": {
        _DISPLAY_POLICY_VERSION: {"latest": {"estimate": 0.2}, "official": [1]},
    }}}, "history": {}, "diagnostics": {}}), encoding="utf-8")
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", path)
    before = path.read_bytes()
    with pytest.raises(display_evidence.DisplayEvidenceCorruptError):
        display_evidence.record_display_batch(
            [_hk_row(0.2)], display_policy_version=_DISPLAY_POLICY_VERSION, scope="admin",
        )
    assert path.read_bytes() == before


@pytest.mark.parametrize("damage", [
    "multi_session_target", "fx_session_mismatch", "official_gap", "bad_label", "legacy", "inflight", "conflict",
    "missing_verdict", "wrong_day", "unknown_window", "conflicting_window", "mismatched_rate",
])
def test_us_champion_fx_exception_preserves_other_display_guards(tmp_path, monkeypatch, damage):
    """人民币单场展示只可解除原拟合的 L3 限制，旧样本和其他不可比原因仍须拦住。"""
    path = tmp_path / "display_evidence.json"
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", path)
    code, day = "990928", "20261021"
    identity = f"{_DISPLAY_POLICY_VERSION}+lab.us.lab_ov_combo_core@lab_ov_combo_core_w120_l30_v1#s1"
    row = {
        "code": code, "anchor_code": "usIXIC", "est_source": "记账台·组合(海外)",
        "effective_date": "2026-10-21", "est_rate": .7, "_display_identity": identity,
        "_display_revision": "quote:11:20", "actual": {"date": "2026-10-20"},
        "est_accumulation": {"target_nav_date": "2026-10-21", "complete": True, "session_count": 1,
                             "includes_inflight": damage == "inflight", "reference": False},
    }
    if damage == "legacy":
        row.pop("est_accumulation")
    record = display_evidence.record_display_batch
    assert record([row], display_policy_version=_DISPLAY_POLICY_VERSION, scope="a")
    if damage == "conflict":
        assert record([dict(row, est_rate=.6)], display_policy_version=_DISPLAY_POLICY_VERSION, scope="b")
    block = damage if damage in ("multi_session_target", "fx_session_mismatch") else "fx_neutral_reference"
    actual = {"date": "2026-10-21", "rate": 1.2, "nav": 1.518, "base_nav": 1.5}
    if damage == "official_gap":
        actual["official_window"] = {"20261019": .1, day: 1.2}
    if damage == "bad_label":
        actual["rate"] = 99
    if damage == "unknown_window":
        actual["official_window"] = {"20261020": .1}
    if damage in ("conflicting_window", "mismatched_rate"):
        actual["official_window"] = {"20261020": .1, day: None if damage == "conflicting_window" else .2}
    label = display_evidence.us_display_label(code, actual)
    if damage == "wrong_day":
        label["day"] = "20261020"
    official = {"code": code, "est_source": "官方", "actual": official_window.public_actual(actual)}
    if damage != "missing_verdict":
        official["_us_display_label"] = label
    blocked = {code: {day: {"reason": display_evidence.MULTI_SESSION_INCOMPARABLE, "block": block}}}
    assert record([official], display_policy_version=_DISPLAY_POLICY_VERSION, incomparable_dates=blocked)
    ledger = display_evidence.load_display_evidence()
    assert not ledger["history"].get(code)
    diag = ledger["diagnostics"][code][-1]
    if damage == "conflict":
        assert diag["reason"] == "account_projection_conflict"
    elif damage in ("official_gap", "unknown_window"):
        assert diag["block"] == ("official_nav_gap" if damage == "official_gap" else "official_nav_gap_unknown")
    else:
        assert diag["block"] == block


def test_us_label_requires_the_same_public_actual_and_stays_private():
    code = "990928"
    actual = {"date": "2026-11-03", "rate": 1.2, "nav": 1.518, "base_nav": 1.5,
              "official_window": {"20261030": .1, "20261103": 1.2}}
    entry = {"actual": actual, "multi_session_diag": [{"date": "2026-11-03", "block": "fx_neutral_reference"}]}
    row = {"code": code, "name": "合成纳斯达克指数(QDII)", "anchor_code": "usIXIC",
           "est_rate": 1.2, "est_source": "官方", "actual": actual, "is_today_real": True}
    funds, captures, _ = api_service.project_valuation({"results": [row]}, {code: entry}, [])
    assert "official_window" not in funds[0]["actual"] and "_us_display_label" not in funds[0]
    assert captures[0]["_us_display_label"] == {"day": "20261103", "verdict": "official_nav_gap"}
    assert "official_window" not in captures[0]["actual"]
    assert "official_window" in actual
    stale = dict(row, actual=dict(official_window.public_actual(actual), rate=.8))
    _, mismatched, _ = api_service.project_valuation({"results": [stale]}, {code: entry}, [])
    assert "_us_display_label" not in mismatched[0]
