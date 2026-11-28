"""首页资金版本与逐日展示隔离诊断的回归契约。"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from core.timeutil import BJT
from core.valuation import display_evidence
from core.valuation.constants import _DISPLAY_POLICY_VERSION
from tests.store_helpers import FakeStore
from web.services import api_service, error_history_service


def _at(monkeypatch, moment):
    """固定账本采集时钟，避开运行日期对收盘门控的影响。"""
    fixed = datetime.fromisoformat(moment).replace(tzinfo=BJT)
    monkeypatch.setattr(display_evidence, "now_bjt", lambda: fixed)


def _item(monkeypatch, store, cache):
    """保留服务层权限判定和账本投影，仅替换量化缓存读取。"""
    monkeypatch.setattr(error_history_service, "load_cache_readonly", lambda: cache)
    return error_history_service.build_error_history_payload(store)["items"][0]


def test_dashboard_funds_revision_tracks_funds_file_only(tmp_path, monkeypatch):
    """空账户可构建；行情变化不改资金版本，资金文件变化则改版本。"""
    store = FakeStore(funds=[], username="revision", root=tmp_path / "revision")
    store.root.mkdir()
    monkeypatch.setattr(api_service, "get_valuation_payload", lambda **_: {"funds": []})
    monkeypatch.setattr(api_service, "get_portfolio_payload", lambda **_: {"positions": []})
    monkeypatch.setattr(api_service, "get_watchlist_payload", lambda **_: {"funds": []})
    monkeypatch.setattr(api_service, "_cache_view", lambda: {})

    def revision(quote):
        return api_service.get_dashboard_payload(
            store, _monitor_data={"results": [], "quote_snapshot": {"seq": quote}},
        )["funds_revision"]

    missing = revision(1)
    assert isinstance(missing, str) and missing
    assert revision(2) == missing
    store.funds = [{"code": "A", "name": "基金A", "shares": "1"}]
    store.funds_file.write_text(json.dumps({"funds": store.funds}), encoding="utf-8")
    present = revision(3)
    assert present != missing
    assert revision(4) == present
    store.funds = [{"code": "A", "name": "基金A", "shares": "12"}]
    store.funds_file.write_text(json.dumps({"funds": store.funds}), encoding="utf-8")
    assert revision(5) != present

    original_stat = Path.stat

    def denied_stat(path, *args, **kwargs):
        if path == store.funds_file:
            raise PermissionError("拒绝访问")
        return original_stat(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", denied_stat)
        assert revision(6) is None


def test_blocked_settlement_is_unpaired_but_keeps_same_day_values(tmp_path, monkeypatch):
    """真实结算记录同日估值与官净，不可比日不能进入 MAE 样本。"""
    path = tmp_path / "display_evidence.json"
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", path)
    display_evidence._LAST_SEEN.clear()
    base = {"code": "A", "effective_date": "2026-09-28", "est_source": "混合",
            "actual": {"date": "2026-09-25", "rate": 0.0}}
    _at(monkeypatch, "2026-09-28T16:20:00")
    assert display_evidence.record_display_batch(
        [{**base, "est_rate": 0.7}], display_policy_version=_DISPLAY_POLICY_VERSION,
        scope="owner",
    )
    assert display_evidence.record_display_batch(
        [{**base, "est_source": "官方", "est_rate": -0.2,
          "actual": {"date": "2026-09-28", "rate": -0.2}}],
        display_policy_version=_DISPLAY_POLICY_VERSION, scope="owner",
        incomparable_dates={"A": {"20260928": {
            "reason": display_evidence.MULTI_SESSION_INCOMPARABLE,
            "block": "multi_session_target",
        }}},
    )
    assert display_evidence.load_display_evidence()["history"].get("A", []) == []
    assert display_evidence.display_diagnostic_rows(
        display_policy_version=_DISPLAY_POLICY_VERSION,
    )["A"] == [{"date": "20260928", "reason": "multi_session_incomparable",
                "block": "multi_session_target", "estimate": 0.7, "official": -0.2}]
    store = FakeStore(funds=[{"code": "A", "name": "基金A", "shares": "1"}],
                      username="owner", root=tmp_path / "owner")
    item = _item(monkeypatch, store, {})
    assert item["display"]["samples"] == 0
    assert item["display"]["mae_20"] is None
    assert item["display_unpaired"] == [{
        "date": "2026-09-28", "estimate": 0.7, "estimate_kind": "display",
        "official": -0.2, "reason": "multi_session_incomparable",
        "block": "multi_session_target",
    }]


def test_unpaired_uses_same_day_and_current_policy(tmp_path, monkeypatch):
    """旧日缺值留空；旧策略行和已配对日不混入逐日诊断。"""
    path = tmp_path / "display_evidence.json"
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", path)
    path.write_text(json.dumps({
        "version": 1, "pending": {},
        "history": {"A": [{"date": "2026-09-27", "estimate": 0.1,
                           "official": 0.0, "diff": 0.1,
                           "display_policy_version": _DISPLAY_POLICY_VERSION}]},
        "diagnostics": {"A": [
            {"date": "20260926", "reason": "display_pre_close",
             "display_policy_version": _DISPLAY_POLICY_VERSION},
            {"date": "20260927", "reason": "display_pre_close",
             "display_policy_version": _DISPLAY_POLICY_VERSION},
            {"date": "20260928", "reason": "display_pre_close",
             "display_policy_version": "old-policy", "estimate": 9.0, "official": 9.0},
        ]},
    }), encoding="utf-8")
    store = FakeStore(funds=[{"code": "A", "name": "基金A", "shares": "1"}],
                      username="owner", root=tmp_path / "owner")
    item = _item(monkeypatch, store, {"A": {
        "actual": {"date": "2026-09-29", "rate": 4.0},
        "multi_session_diag": [{"date": "2026-09-29", "slot_rate": 5.0,
                                "official": 4.0}],
    }})
    assert item["display"]["samples"] == 1
    assert item["display"]["mae_20"] == pytest.approx(0.1)
    assert item["display_unpaired"] == [{
        "date": "2026-09-26", "estimate": None, "estimate_kind": "display",
        "official": None, "reason": "display_pre_close", "block": "",
    }]


@pytest.mark.parametrize("viewer_role, expected_codes", [
    ("user", {"OWN"}), ("read_only", {"OWN"}), ("admin", {"OWN", "OTHER"}),
])
def test_unpaired_respects_account_scope(tmp_path, monkeypatch, viewer_role, expected_codes):
    """全局诊断账本只向当前角色授权的代码投影。"""
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", tmp_path / "absent.json")
    monkeypatch.setattr(display_evidence, "display_diagnostic_rows", lambda **_: {
        code: [{"date": "2026-09-28", "reason": "display_pre_close",
                "estimate": 0.2, "official": 0.1}] for code in ("OWN", "OTHER")
    })
    monkeypatch.setattr(error_history_service, "load_cache_readonly", lambda: {})
    monkeypatch.setattr(error_history_service, "system_tracked_funds", lambda: {
        "OTHER": {"code": "OTHER", "name": "其他账户基金"},
    })
    store = FakeStore(funds=[{"code": "OWN", "name": "自己的基金", "shares": "0"}],
                      username="owner", root=tmp_path / "owner")
    payload = error_history_service.build_error_history_payload(store, viewer_role=viewer_role)
    assert {item["code"] for item in payload["items"]} == expected_codes
    assert all(item["display_unpaired"] for item in payload["items"])
    assert payload["scope"] == ("system" if viewer_role == "admin" else "account")


def test_dirty_diagnostics_and_non_finite_rates_are_safe(tmp_path, monkeypatch):
    """脏诊断容器和非有限值不令整个接口报错或生成无效 JSON。"""
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", tmp_path / "absent.json")
    monkeypatch.setattr(display_evidence, "load_display_evidence", lambda: {
        "diagnostics": {
            "A": [None, ["bad"], {"date": "20260928", "reason": "display_pre_close",
                                   "display_policy_version": _DISPLAY_POLICY_VERSION,
                                   "estimate": float("nan"), "official": float("inf")},
                  {"date": "20260929", "reason": "multi_session_incomparable",
                   "display_policy_version": _DISPLAY_POLICY_VERSION}],
            "B": "bad-container",
        },
    })
    store = FakeStore(funds=[{"code": "A", "name": "基金A", "shares": "1"}],
                      username="owner", root=tmp_path / "owner")
    item = _item(monkeypatch, store, {"A": {
        "multi_session_diag": [None, {"date": "2026-09-29",
                                       "slot_rate": 0.7, "official": -0.2}],
        "official_rate_rejected": {"bad": "container"},
    }})
    assert item["display_unpaired"] == [
        {"date": "2026-09-28", "estimate": None, "estimate_kind": "display",
         "official": None, "reason": "display_pre_close", "block": ""},
        {"date": "2026-09-29", "estimate": 0.7,
         "estimate_kind": "diagnostic_slot", "official": -0.2,
         "reason": "multi_session_incomparable", "block": ""},
    ]
    json.dumps(item, allow_nan=False)
