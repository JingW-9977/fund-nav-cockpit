"""scripts/candidate_lab_ov.py 的取数函数与共用模块里为海外实例加的可选参数。用假会话,不碰真实网络。"""
import importlib.util
import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
import requests

from core.candidate_lab import contract, nightly, pairing
from core.candidate_lab import overseas as ov
from core.candidate_lab.store import LabStore

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
NOW = datetime(2026, 11, 11, 8, 0, tzinfo=timezone.utc)


def _load(name):
    spec = importlib.util.spec_from_file_location(f"{name}_fetch_tests", _SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ovs = _load("candidate_lab_ov")
base = ovs.base


class FakeResponse:
    def __init__(self, body=b"", status=200):
        self.body = body if isinstance(body, bytes) else body.encode("utf-8")
        self.status_code = status
        self.closed = False

    def iter_content(self, chunk_size):
        for start in range(0, len(self.body), chunk_size):
            yield self.body[start:start + chunk_size]

    def close(self):
        self.closed = True


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def _next(self, method, url, kwargs):
        self.calls.append((method, url, kwargs))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def get(self, url, **kwargs):
        return self._next("GET", url, kwargs)

    def post(self, url, **kwargs):
        return self._next("POST", url, kwargs)


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(base.time, "sleep", lambda seconds: None)


def _kline_body(symbol, rows, stamp):
    fields = [""] * 40
    fields[3], fields[4], fields[30] = str(rows[-1][1]), str(rows[-2][1]), stamp
    node = {"day": [[d, "1", str(c), "1", "1", "1", {}] for d, c in rows], "qt": {symbol: fields}}
    return json.dumps({"code": 0, "data": {symbol: node}})


def test_fetch_kline_uses_the_market_endpoint_and_the_raw_series():
    us = FakeSession([FakeResponse(_kline_body("usQQQ.OQ", [("2026-11-10", 674.76), ("2026-11-11", 690.38)],
                                               "2026-11-11 16:00:01"))])
    parsed = ovs.fetch_kline(us, "usQQQ", 5)
    method, url, kwargs = us.calls[0]
    assert method == "GET" and "/usfqkline/get?param=usQQQ.OQ,day,,,5,hfq" in url and kwargs["allow_redirects"] is False
    assert parsed["rows"][-1][:2] == ("2026-11-11", 690.38) and parsed["qt"]["time"] == "1600"
    hk = FakeSession([FakeResponse(_kline_body("hkHSI", [("2026-11-10", 24557.04), ("2026-11-11", 24315.92)],
                                               "2026/11/11 16:08:28"))])
    assert ovs.fetch_kline(hk, "hkHSI", 5)["qt"]["date"] == "20261111"
    assert "/hkfqkline/get?param=hkHSI,day,,,5,qfq" in hk.calls[0][1]
    adjusted = json.dumps({"data": {"usQQQ.OQ": {"qfqday": [["2026-11-11", "1", "2"]]}}})
    with pytest.raises(base.InputError, match="复权"):
        ovs.fetch_kline(FakeSession([FakeResponse(adjusted)]), "usQQQ", 5)
    with pytest.raises(base.InputError):
        ovs.fetch_kline(FakeSession([FakeResponse(b"busy", status=501)]), "usQQQ", 5)


def _cfets_body(days):
    return json.dumps({"head": {"rep_code": "200"}, "data": {"head": ["USD/CNY", "HKD/CNY"], "pageTotal": 1},
                       "records": [{"date": day, "values": ["6.7191", "0.85643"]} for day in days]})


def _safe_body(days, usd="671.91"):
    rows = "".join(f"<tr><td>{day}</td><td>{usd}</td><td>85.643</td></tr>" for day in days)
    return f'<table id="InfoTable"><tr><th>日期</th><th>美元</th><th>港元</th></tr>{rows}</table>'


def test_fetch_mid_posts_both_sources_and_tolerates_a_missing_second_source():
    days = ["2026-11-10", "2026-11-11"]
    session = FakeSession([FakeResponse(_cfets_body(days)), FakeResponse(_safe_body(days))])
    cfets, safe = ovs.fetch_mid(session, date(2026, 11, 10), date(2026, 11, 11))
    assert cfets["2026-11-11"]["USD"] == Decimal("6.7191") and safe["2026-11-11"]["HKD"] == Decimal("0.85643")
    (m1, u1, k1), (m2, u2, k2) = session.calls
    assert (m1, m2) == ("POST", "POST") and "chinamoney" in u1 and "safe.gov.cn" in u2
    assert k1["data"]["startDate"] == "2026-11-10" and k2["data"]["queryYN"] == "true" and k1["allow_redirects"] is False

    session = FakeSession([FakeResponse(_cfets_body(days)), FakeResponse(b"", status=503)])
    cfets, safe = ovs.fetch_mid(session, date(2026, 11, 10), date(2026, 11, 11))
    assert cfets and safe is None
    session = FakeSession([FakeResponse(_cfets_body(days)), requests.ConnectionError("down")])
    assert ovs.fetch_mid(session, date(2026, 11, 10), date(2026, 11, 11))[1] is None

    with pytest.raises(base.InputError):
        ovs.fetch_mid(FakeSession([FakeResponse(b"{}")]), date(2026, 11, 10), date(2026, 11, 11))
    # 主来源连不上、超时:同样算「输入不可用」(退出码 2),不让网络异常直接冒出去
    for error in (requests.ConnectionError("down"), requests.Timeout("slow")):
        with pytest.raises(base.InputError, match="中间价接口取不到"):
            ovs.fetch_mid(FakeSession([error]), date(2026, 11, 10), date(2026, 11, 11))


def test_fetch_mid_splits_long_ranges_and_can_skip_the_second_source():
    session = FakeSession([FakeResponse(_cfets_body(["2026-03-06"])), FakeResponse(_cfets_body(["2026-07-01"])),
                           FakeResponse(_cfets_body(["2026-11-11"]))])
    cfets, safe = ovs.fetch_mid(session, date(2026, 3, 1), date(2026, 11, 11), with_safe=False)
    assert sorted(cfets) == ["2026-03-06", "2026-07-01", "2026-11-11"] and safe is None
    assert [call[0] for call in session.calls] == ["POST"] * 3            # 256 天分三段,每段不超过 100 天
    spans = [(date.fromisoformat(call[2]["data"]["startDate"]), date.fromisoformat(call[2]["data"]["endDate"]))
             for call in session.calls]
    assert spans[0][0] == date(2026, 3, 1) and spans[-1][1] == date(2026, 11, 11)
    assert all((b - a).days < 100 for a, b in spans)
    assert all(nxt[0] == prev[1] + timedelta(days=1) for prev, nxt in zip(spans, spans[1:]))


def test_post_keeps_the_same_guards_as_get():
    session = FakeSession([FakeResponse(b"x" * (base._MAX_BYTES + 1))])
    with pytest.raises(base.InputError, match="响应过大"):
        base._get(session, "https://example.invalid/", form={"a": "1"})
    assert session.calls[0][0] == "POST" and session.calls[0][2]["stream"] is True
    with pytest.raises(base.InputError, match="HTTP 302"):
        base._get(FakeSession([FakeResponse(b"", status=302)]), "https://example.invalid/", form={})


# ── 共用模块里为海外实例加的可选参数 ─────────────────────────────────
def test_lab_store_name_selects_an_isolated_instance(tmp_path):
    cn, us = LabStore(tmp_path), LabStore(tmp_path, "candidate_lab_us")
    assert cn.root == tmp_path / "candidate_lab" and us.root == tmp_path / "candidate_lab_us"
    assert us.ledger().mirror == tmp_path / "candidate_lab_us_head.json"
    assert cn.ledger().mirror == tmp_path / "candidate_lab_head.json"
    us.ledger().append([("gap", {"date": "2026-11-11"})], now=NOW)
    assert list(cn.ledger().iter_records()) == [] and not cn.root.exists()
    for bad in ("", "other", "candidate_lab_", "candidate_lab_US", "../candidate_lab_us", "candidate_lab_us/x"):
        with pytest.raises(ValueError):
            LabStore(tmp_path, bad)


def test_publish_snapshot_can_bind_the_overseas_contract(tmp_path):
    lab = ov.LABS["us"]
    store = LabStore(tmp_path, lab.store_name)
    body = {"train_cutoff": "2026-11-10", "funds": {}, "rejected": {}, "inputs": {}}
    snapshot = store.publish_snapshot(body, NOW, contract_digest=ov.contract_digest(lab),
                                      candidates_digest=ov.candidates_digest(lab))
    assert snapshot["candidates_digest"] == ov.candidates_digest(lab) != contract.candidates_digest()
    assert store.load_snapshot()[0] == snapshot
    assert snapshot["contract_version"] == contract.CONTRACT_VERSION        # 不传就是境内合同的版本
    named = store.publish_snapshot(body, NOW, contract_digest=ov.contract_digest(lab),
                                   candidates_digest=ov.candidates_digest(lab), contract_version=ov.OV_CONTRACT_VERSION)
    assert named["contract_version"] == ov.OV_CONTRACT_VERSION != contract.CONTRACT_VERSION
    default = LabStore(tmp_path).publish_snapshot(body, NOW)
    assert default["candidates_digest"] == contract.candidates_digest()
    assert default["contract_version"] == contract.CONTRACT_VERSION


def test_plan_passes_gap_reasons_due_date_and_exclusions_through(tmp_path):
    ledger = LabStore(tmp_path, "candidate_lab_us").ledger()
    prediction = {"schema": 1, "code": "160213", "date": "2026-11-11", "anchor": "usNDX", "anchor_input": "close",
                  "status": "eligible", "reasons": [], "preds": {"lab_ov_track_unit": 1.0, "lab_ov_combo_ext": 1.2},
                  "skipped": {}, "legs": {"lab_ov_track_unit": ["usNDX"], "lab_ov_combo_ext": ["usNDX", "usQQQ"]}}
    ledger.append([("batch", {"target_date": "2026-11-11", "quotes": {}}), ("fund_prediction", prediction)], now=NOW)
    state = nightly.scan(ledger, today=date(2026, 11, 14))
    entries = nightly.plan(
        state, paired={"160213": {"2026-11-11": 1.1}}, latest={"160213": {"2026-11-11": (1.1, pairing.LABEL_WINDOW)}},
        baselines={"160213": {"2026-11-11": {"diff_display": 0.2}}}, new_rows=[["160213", "2026-11-11", 1.1, "w", None]],
        now_ts="2026-11-14T00:00:00.000000Z", today=date(2026, 11, 14), today_closed=True, etf_prev_nav={},
        last_due=date(2026, 11, 12), gap_reason=lambda day: f"why:{day}",
        exclusions={("160213", "2026-11-11"): {"lab_ov_combo_ext": "late_corporate_action:usQQQ"}},
    )
    pair = next(body for kind, body in entries if kind == "fund_pair")
    assert pair["status"] == "eligible" and pair["excluded"] == {"lab_ov_combo_ext": "late_corporate_action:usQQQ"}
    assert set(pair["errors"]) == {"lab_ov_track_unit", "lab_ov_combo_ext"}
    gaps = [(body["date"], body["reason"]) for kind, body in entries if kind == "gap"]
    assert gaps == [("2026-11-12", "why:2026-11-12")]                    # 11-13 还没到期,不算缺口
    # 不传这三个参数时与原来一样:按境内实例的规则算到今天,原因一律是没采到
    plain = nightly.plan(
        state, paired={}, latest={}, baselines={}, new_rows=[], now_ts="x", today=date(2026, 11, 13),
        today_closed=True, etf_prev_nav={},
    )
    assert [(body["date"], body["reason"]) for kind, body in plain if kind == "gap"] == [
        ("2026-11-12", "no_capture_batch"), ("2026-11-13", "no_capture_batch")]


def test_domestic_bar_rates_mark_days_whose_previous_row_is_not_the_previous_trading_day():
    rows = [["2026-11-06", "1", "100"], ["2026-11-09", "1", "101"], ["2026-11-11", "1", "111.1"],
            ["2026-11-12", "1", "112.211"]]                              # 缺 11-10 那一行
    body = json.dumps({"data": {"sh510300": {"qfqday": rows}}})
    rates = base.fetch_kline_rates(FakeSession([FakeResponse(body)]), "sh510300", 10)
    assert set(rates) == {"2026-11-09", "2026-11-11", "2026-11-12"}
    assert rates["2026-11-11"] is None                                   # 这一天的「涨跌」其实是两天的累计:不要
    assert rates["2026-11-09"] == pytest.approx(1.0) and rates["2026-11-12"] == pytest.approx(1.0)
    # 并进历史:已有的值不覆盖;不能用的那一天标成空(以前写过的值就此作废);晚于定稿日的不动
    history = {"2026-11-09": 0.5, "2026-11-11": 10.0, "2026-11-12": 7.0}
    base.merge_kline_rates(history, rates, "2026-11-11")
    assert history == {"2026-11-09": 0.5, "2026-11-11": None, "2026-11-12": 7.0}
    fresh = {}
    base.merge_kline_rates(fresh, rates)
    assert fresh == {"2026-11-09": rates["2026-11-09"], "2026-11-11": None, "2026-11-12": rates["2026-11-12"]}
    # 之后日线里补上了缺的那一行,这一天变得能用:空值可以被填上;已有的真值仍然不覆盖
    base.merge_kline_rates(fresh, {"2026-11-11": 0.9, "2026-11-12": 5.0})
    assert fresh["2026-11-11"] == 0.9 and fresh["2026-11-12"] == rates["2026-11-12"]


def test_fetch_reference_reads_the_forward_adjusted_series_of_the_same_vendor():
    body = json.dumps({"data": {"usQQQ.OQ": {"qfqday": [["2026-11-10", "1", "674.01"], ["2026-11-11", "1", "690.38"]]}}})
    session = FakeSession([FakeResponse(body)])
    assert ovs.fetch_reference(session, "usQQQ", 5) == {"2026-11-10": 674.01, "2026-11-11": 690.38}
    method, url, kwargs = session.calls[0]
    assert method == "GET" and "/usfqkline/get?param=usQQQ.OQ,day,,,5,qfq" in url and kwargs["allow_redirects"] is False
    frozen = FakeSession([FakeResponse(body.replace("usQQQ.OQ", "usOLD.N"))])
    assert ovs.fetch_reference(frozen, "usQQQ", 5, market="us", symbol="usOLD.N")["2026-11-11"] == 690.38
    assert "param=usOLD.N,day,,,5,qfq" in frozen.calls[0][1]
    with pytest.raises(base.InputError, match="前复权"):               # 响应里没有前复权序列
        ovs.fetch_reference(FakeSession([FakeResponse(json.dumps({"data": {"usQQQ.OQ": {"day": []}}}))]), "usQQQ", 5)
    with pytest.raises(base.InputError):                                 # 港股指数、境内代码没有这条对照序列
        ovs.fetch_reference(FakeSession([]), "hkHSI", 5)


def test_an_unrecognised_event_column_survives_the_fetch_and_blocks_the_factor():
    """除权信息那一列有内容但不是认识的结构:从取数、解析到收盘事实一路都当没核清。"""
    fields = [""] * 40
    fields[3], fields[4], fields[30] = "101", "200", "2026-11-11 16:00:01"
    node = {"day": [["2026-11-10", "1", "200", "1", "1", "1", {}], ["2026-11-11", "1", "101", "1", "1", "1", "每1股拆分成2股"]],
            "qt": {"usQQQ.OQ": fields}}
    parsed = ovs.fetch_kline(FakeSession([FakeResponse(json.dumps({"data": {"usQQQ.OQ": node}}))]), "usQQQ", 5)
    assert parsed["rows"][-1] == ("2026-11-11", 101.0, "每1股拆分成2股") and parsed["rows"][0][2] is None
    assert ov.session_fact("usQQQ", parsed, "2026-11-11", "1600")["problem"] == "unknown_corporate_action"
    assert ov.history_rates(parsed["rows"], "us") == {"2026-11-11": None}
