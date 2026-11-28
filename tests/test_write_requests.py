"""v1.14.3:买入 / 卖出按请求标识去重(真实路由 + service + 记录文件)。

浏览器超时、断网或 5xx 时服务端可能已经记账,客户端没收到回应;重提会再记一笔。带 `Idempotency-Key` 的重试
不再写入;中断在「已登记、未收尾」之间时按 funds.json 是否变过决定放行还是 409,不重复记账、也不谎报成功。
"""
import errno
import io
import json
import os
import shutil
import threading
import zipfile
from datetime import timedelta
from decimal import Decimal

import pytest
from fastapi import HTTPException

from core import purchase_fee, redeem_fee
from core.timeutil import now_bjt, today_bjt
from core.user_store import UserStore
from tests.test_multi_user_e2e import _client, _login, env  # noqa: F401 (env 是 pytest fixture)
from web.routes import fund_routes
from web.schemas import BuyPayload, SellPayload
from web.services import fund_service, ops_service, write_requests

KEY = "retry-key-0123456789abcdef"
OTHER_KEY = "other-key-0123456789abcdef"
BUY = {"shares": "10", "nav": "1.5", "fee_rate": "0.0015"}
SELL = {"percent": "50", "nav": "1.5", "redeem_fee_rate": "0.005"}


@pytest.fixture
def alice(env):  # noqa: F811
    client = _client()
    headers = _login(client, "alice", "alice-pass-123")
    r = client.post("/api/funds", headers=headers, json={"code": "005827", "shares": "100", "cost": "1.2345"})
    assert r.status_code == 200, r.text
    return client, headers, env / "users" / "alice"


def _keyed(headers, key=KEY):
    return {**headers, write_requests.HEADER: key}


def _row(udir):
    return json.loads((udir / "funds.json").read_text(encoding="utf-8"))["funds"][0]


def _records(udir):
    return json.loads((udir / ".fc_write_requests.json").read_text(encoding="utf-8"))["requests"]


def _forgotten(udir):
    return json.loads((udir / ".fc_write_requests.json").read_text(encoding="utf-8"))["forgotten"]


def _buys(udir):
    return [h for h in _row(udir).get("history", []) if h["type"] == "buy"]


def _age_record(udir, key, days):
    path = udir / ".fc_write_requests.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["requests"][key]["at"] = (now_bjt() - timedelta(days=days)).isoformat(timespec="seconds")
    path.write_text(json.dumps(data), encoding="utf-8")


# ── 重试不重复记账 ─────────────────────────────────────────────────────────

def test_buy_retry_with_same_key_records_once(alice, monkeypatch):
    client, headers, udir = alice
    audited = []
    real_audit = fund_routes.audit
    monkeypatch.setattr(fund_routes, "audit", lambda user, action, details=None, **k: (
        audited.append((action, details, k.get("ok", True))), real_audit(user, action, details, **k))[1])

    first = client.post("/api/funds/005827/buy", headers=_keyed(headers), json=BUY)
    assert first.status_code == 200, first.text
    assert "replayed" not in first.json() and first.json()["message"] == "加仓成功"
    after_first = (udir / "funds.json").read_bytes()

    retry = client.post("/api/funds/005827/buy", headers=_keyed(headers), json=BUY)
    assert retry.status_code == 200, retry.text
    body = retry.json()
    assert body["replayed"] is True and body["message"] == write_requests.MESSAGE_REPLAYED
    assert body["pending"] is False and "recorded_count" not in body
    assert (body["fee_rate"], body["fee_basis"]) == (first.json()["fee_rate"], first.json()["fee_basis"])
    assert Decimal(str(body["fund"]["shares"])) == Decimal("110")       # 整行按当前持仓投影
    assert (udir / "funds.json").read_bytes() == after_first            # 第二次没有写入
    assert len(_buys(udir)) == 1 and _row(udir)["shares"] == "110.00"

    record = _records(udir)[KEY]
    assert record["state"] == "done" and record["action"] == "buy" and record["code"] == "005827"
    assert "funds_before" not in record and record["result"]["recorded_count"] == 1
    assert (udir / ".fc_write_requests.json").stat().st_mode & 0o777 == 0o600
    buys = [(details, ok) for action, details, ok in audited if action == "buy"]
    assert [ok for _d, ok in buys] == [True, True]
    assert "replayed" not in buys[0][0] and buys[1][0]["replayed"] is True


def test_pending_buy_retry_enqueues_once(alice):
    client, headers, udir = alice
    body = {"amount": "1000", "date": (today_bjt() - timedelta(days=3)).isoformat(), "fee_rate": "0.0015"}
    for _ in range(3):
        r = client.post("/api/funds/005827/buy", headers=_keyed(headers), json=body)
        assert r.status_code == 200 and r.json()["pending"] is True, r.text
    assert len(_row(udir)["pending_buys"]) == 1


def test_sell_retry_with_same_key_sells_once(alice):
    client, headers, udir = alice
    first = client.post("/api/funds/005827/sell", headers=_keyed(headers), json=SELL)
    assert first.status_code == 200, first.text
    retry = client.post("/api/funds/005827/sell", headers=_keyed(headers), json=SELL)
    assert retry.status_code == 200, retry.text
    assert _row(udir)["shares"] == "50.00"                               # 没有再卖掉一半
    assert [h["type"] for h in _row(udir)["history"]] == ["sell"]
    one, two = first.json(), retry.json()
    assert two["replayed"] is True and "fee_lots" not in two
    for field in ("pending", "pnl", "fee_rate", "fee_basis", "fee_note"):
        assert two[field] == one[field], field


def test_pending_sell_retry_enqueues_once(alice):
    client, headers, udir = alice
    body = {"shares": "20", "redeem_fee_rate": "0.005"}
    for _ in range(2):
        r = client.post("/api/funds/005827/sell", headers=_keyed(headers), json=body)
        assert r.status_code == 200 and r.json()["pending"] is True, r.text
    assert len(_row(udir)["pending_sells"]) == 1 and _row(udir)["shares"] == "80.00"


def test_concurrent_same_key_writes_once(alice):
    _client_unused, _headers, udir = alice
    store = UserStore("alice")
    barrier = threading.Barrier(4)
    results, errors = [], []

    def run():
        try:
            barrier.wait(timeout=5)
            results.append(fund_service.buy_fund_entry("005827", BuyPayload(**BUY), store=store, request_key=KEY))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    assert not errors
    assert sorted(bool(r.get("replayed")) for r in results) == [False, True, True, True]
    assert len(_buys(udir)) == 1


# ── 不带标识 / 不同标识:行为不变 ────────────────────────────────────────────

def test_without_key_nothing_changes(alice):
    client, headers, udir = alice
    for _ in range(2):
        r = client.post("/api/funds/005827/buy", headers=headers, json=BUY)
        assert r.status_code == 200 and "replayed" not in r.json(), r.text
    assert len(_buys(udir)) == 2
    assert not (udir / ".fc_write_requests.json").exists()


def test_different_keys_are_different_submissions(alice):
    client, headers, udir = alice
    for key in (KEY, OTHER_KEY):
        assert client.post("/api/funds/005827/buy", headers=_keyed(headers, key), json=BUY).status_code == 200
    assert len(_buys(udir)) == 2 and set(_records(udir)) == {KEY, OTHER_KEY}


# ── 拒绝的情况 ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("key", ["short", "x" * 65, "has space 0123456789abc", "中文标识0123456789abcdef", ""])
def test_malformed_key_is_rejected(alice, key):
    client, headers, udir = alice
    before = (udir / "funds.json").read_bytes()
    r = client.post("/api/funds/005827/buy", headers={**headers, write_requests.HEADER: key.encode("utf-8")}, json=BUY)
    assert r.status_code == 400 and r.json()["detail"] == write_requests.DETAIL_INVALID_KEY, r.text
    assert (udir / "funds.json").read_bytes() == before


def test_same_key_with_changed_content_after_success_is_refused(alice):
    client, headers, udir = alice
    assert client.post("/api/funds/005827/buy", headers=_keyed(headers), json=BUY).status_code == 200
    before = (udir / "funds.json").read_bytes()
    for changed, path in (({**BUY, "shares": "20"}, "buy"), (SELL, "sell")):
        r = client.post(f"/api/funds/005827/{path}", headers=_keyed(headers), json=changed)
        assert r.status_code == 409 and r.json()["detail"] == write_requests.DETAIL_CONTENT_CHANGED, r.text
    assert (udir / "funds.json").read_bytes() == before


def test_rejected_submission_leaves_no_record_and_can_be_corrected(alice):
    client, headers, udir = alice
    too_many = {"shares": "500", "nav": "1.5", "redeem_fee_rate": "0.005"}
    r = client.post("/api/funds/005827/sell", headers=_keyed(headers), json=too_many)
    assert 400 <= r.status_code < 500, r.text
    assert not (udir / ".fc_write_requests.json").exists()
    r = client.post("/api/funds/005827/sell", headers=_keyed(headers), json={**too_many, "shares": "40"})
    assert r.status_code == 200 and "replayed" not in r.json(), r.text
    assert _row(udir)["shares"] == "60.00"


def test_replay_after_fund_deleted_is_404(alice):
    client, headers, _udir = alice
    assert client.post("/api/funds/005827/buy", headers=_keyed(headers), json=BUY).status_code == 200
    assert client.delete("/api/funds/005827", headers=headers).status_code == 200
    assert client.post("/api/funds/005827/buy", headers=_keyed(headers), json=BUY).status_code == 404


# ── 中断在「已登记、未收尾」之间 ─────────────────────────────────────────────

def _buy(store, key=KEY, **override):
    return fund_service.buy_fund_entry("005827", BuyPayload(**{**BUY, **override}), store=store, request_key=key)


def test_save_failed_before_landing_then_retry_goes_through(alice, monkeypatch):
    _c, _h, udir = alice
    store = UserStore("alice")
    real_save = fund_service._save
    monkeypatch.setattr(fund_service, "_save", lambda *a, **k: (_ for _ in ()).throw(OSError("磁盘写入失败")))
    with pytest.raises(OSError):
        _buy(store)
    assert _records(udir)[KEY]["state"] == "pending" and not _buys(udir)

    monkeypatch.setattr(fund_service, "_save", real_save)
    result = _buy(store)                          # funds.json 与登记时相同:那次没写进去,照常处理
    assert "replayed" not in result and len(_buys(udir)) == 1
    assert _records(udir)[KEY]["state"] == "done"
    assert _buy(store)["replayed"] is True and len(_buys(udir)) == 1


def test_landed_but_not_finished_retry_is_refused_not_duplicated(alice, monkeypatch):
    _c, _h, udir = alice
    store = UserStore("alice")
    real_save = write_requests._save
    calls = []

    def flaky_save(target, entries, forgotten, lost_at=None):
        calls.append(1)
        if len(calls) == 2:                       # 第 1 次是登记,第 2 次是收尾
            raise OSError("收尾落盘失败")
        real_save(target, entries, forgotten, lost_at)

    monkeypatch.setattr(write_requests, "_save", flaky_save)
    first = _buy(store)                           # 资金写入已落盘:这次请求照常成功
    assert "replayed" not in first and len(_buys(udir)) == 1
    assert _records(udir)[KEY]["state"] == "pending"

    monkeypatch.setattr(write_requests, "_save", real_save)
    with pytest.raises(HTTPException) as exc:
        _buy(store)
    assert exc.value.status_code == 409 and exc.value.detail == write_requests.DETAIL_UNCERTAIN
    assert len(_buys(udir)) == 1                  # 不重复记账,也不谎报「已记录」


def test_not_landed_but_funds_changed_elsewhere_is_refused(alice, monkeypatch):
    """登记后没写进去,但 funds.json 之后被别的写入改过:分不清,保守拒绝(可能是误报,不会是重复记账)。"""
    _c, _h, udir = alice
    store = UserStore("alice")
    real_save = fund_service._save
    monkeypatch.setattr(fund_service, "_save", lambda *a, **k: (_ for _ in ()).throw(OSError("磁盘写入失败")))
    with pytest.raises(OSError):
        _buy(store)
    monkeypatch.setattr(fund_service, "_save", real_save)
    _buy(store, key=None)                         # 别处的一笔写入
    with pytest.raises(HTTPException) as exc:
        _buy(store)
    assert exc.value.status_code == 409 and exc.value.detail == write_requests.DETAIL_UNCERTAIN
    assert len(_buys(udir)) == 1


def test_claim_failure_blocks_the_write(alice, monkeypatch):
    _c, _h, udir = alice
    store = UserStore("alice")
    before = (udir / "funds.json").read_bytes()
    monkeypatch.setattr(write_requests, "_save", lambda *a, **k: (_ for _ in ()).throw(OSError("登记失败")))
    with pytest.raises(OSError):
        _buy(store)
    assert (udir / "funds.json").read_bytes() == before      # 记不下来就不写这笔


# ── 记录文件本身 ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("garbage", [b"{not json", b"\xff\xfe\x00bad", b"[1, 2]", b'{"requests": [1]}',
                                     b'{"requests": {}, "forgotten": "' + KEY.encode() + b'"}',
                                     b'{"requests": {"' + KEY.encode() + b'": "oops"}}'])
def test_unreadable_record_file_is_treated_as_empty(alice, garbage):
    client, headers, udir = alice
    (udir / ".fc_write_requests.json").write_bytes(garbage)
    r = client.post("/api/funds/005827/buy", headers=_keyed(headers), json=BUY)
    assert r.status_code == 200 and "replayed" not in r.json(), r.text
    assert _records(udir)[KEY]["state"] == "done" and len(_buys(udir)) == 1


def test_prune_keeps_recent_entries_and_current_key():
    now = now_bjt()
    stamp = lambda delta: (now - delta).isoformat(timespec="seconds")  # noqa: E731
    entries = {f"recent-{i:04d}-0123456789": {"at": stamp(timedelta(minutes=i))} for i in range(write_requests.MAX_ENTRIES + 20)}
    entries["expired-0123456789abcdef"] = {"at": stamp(timedelta(days=write_requests.TTL_DAYS, minutes=1))}
    entries["no-time-0123456789abcdef"] = {}
    entries["bad-time-0123456789abcde"] = {"at": "昨天"}
    entries["naive-time-0123456789abc"] = {"at": "2026-11-10T10:00:00"}
    entries["current-0123456789abcdef"] = {"at": stamp(timedelta(days=30))}
    kept, dropped = write_requests._pruned(entries, now, "current-0123456789abcdef")
    assert len(kept) == write_requests.MAX_ENTRIES and "current-0123456789abcdef" in kept
    unreadable = {"expired-0123456789abcdef", "no-time-0123456789abcdef", "bad-time-0123456789abcde",
                  "naive-time-0123456789abc"}
    assert not unreadable & set(kept) and unreadable <= set(dropped)
    assert set(kept) | set(dropped) == set(entries) and not set(kept) & set(dropped)      # 清掉的一个不漏地交出去
    assert "recent-0000-0123456789" in kept and f"recent-{write_requests.MAX_ENTRIES + 19:04d}-0123456789" not in kept


def test_fingerprint_covers_action_code_and_filled_fields():
    base = write_requests.fingerprint("buy", "005827", BuyPayload(**BUY))
    assert base == write_requests.fingerprint("buy", "005827", BuyPayload(**BUY, date=None))
    assert base != write_requests.fingerprint("buy", "005828", BuyPayload(**BUY))
    assert base != write_requests.fingerprint("buy", "005827", BuyPayload(**{**BUY, "nav": "1.6"}))
    sell = SellPayload(shares="10", nav="1.5")
    assert write_requests.fingerprint("sell", "005827", sell) != write_requests.fingerprint("buy", "005827", sell)


def test_forgotten_keys_are_deduplicated_and_capped():
    keys = [f"key-{i:05d}-0123456789" for i in range(write_requests.FORGOTTEN_MAX + 5)]
    capped = write_requests._capped([*keys, keys[-1], keys[10]])
    assert len(capped) == write_requests.FORGOTTEN_MAX and len(set(capped)) == len(capped)
    assert capped[-1] == keys[-1] and keys[0] not in capped


# ── first_full 的 P3 ────────────────────────────────────────────────────────

def test_replay_is_answered_before_fetching_fees(alice, monkeypatch):
    """P3-1:重放命中后不再出网取默认申购费率 / 赎回费率表。"""
    client, headers, udir = alice
    calls = {"buy": 0, "sell": 0}

    def fake_buy_fee(code):
        calls["buy"] += 1
        return {"fee_rate": Decimal("0.0012"), "basis": "cmb_discount"}

    def fake_schedule(code, **_kwargs):
        calls["sell"] += 1
        return None

    monkeypatch.setattr(purchase_fee, "default_buy_fee", fake_buy_fee)
    monkeypatch.setattr(redeem_fee, "fetch_schedule", fake_schedule)
    for _ in range(3):
        r = client.post("/api/funds/005827/buy", headers=_keyed(headers), json={"shares": "10", "nav": "1.5"})
        assert r.status_code == 200, r.text
        r = client.post("/api/funds/005827/sell", headers=_keyed(headers, OTHER_KEY), json={"shares": "20", "nav": "1.5"})
        assert r.status_code == 200, r.text
    assert calls == {"buy": 1, "sell": 1}
    assert len(_buys(udir)) == 1 and _row(udir)["shares"] == "90.00"


def test_replay_refused_after_funds_rolled_back_by_hand(alice):
    """P3-2:人工把 funds.json 换回更早的版本后,旧记录指向的那笔已经不在 —— 不谎报「已记录」,也不擅自重记。"""
    client, headers, udir = alice
    before_buy = udir / "before-buy.json"
    shutil.copyfile(udir / "funds.json", before_buy)
    assert client.post("/api/funds/005827/buy", headers=_keyed(headers), json=BUY).status_code == 200
    shutil.copyfile(before_buy, udir / "funds.json")
    rolled_back = (udir / "funds.json").read_bytes()
    assert not _buys(udir)

    r = client.post("/api/funds/005827/buy", headers=_keyed(headers), json=BUY)
    assert r.status_code == 409 and r.json()["detail"] == write_requests.DETAIL_UNCERTAIN, r.text
    assert (udir / "funds.json").read_bytes() == rolled_back


def test_replay_refused_after_fund_removed_and_added_again(alice):
    client, headers, udir = alice
    assert client.post("/api/funds/005827/buy", headers=_keyed(headers), json=BUY).status_code == 200
    assert client.delete("/api/funds/005827", headers=headers).status_code == 200
    r = client.post("/api/funds", headers=headers, json={"code": "005827", "shares": "100", "cost": "1.2345"})
    assert r.status_code == 200, r.text
    r = client.post("/api/funds/005827/buy", headers=_keyed(headers), json=BUY)
    assert r.status_code == 409 and r.json()["detail"] == write_requests.DETAIL_UNCERTAIN, r.text
    assert not _buys(udir)


def test_replay_still_answers_after_later_transactions(alice):
    client, headers, udir = alice
    assert client.post("/api/funds/005827/buy", headers=_keyed(headers), json=BUY).status_code == 200
    assert client.post("/api/funds/005827/buy", headers=headers, json=BUY).status_code == 200
    assert client.post("/api/funds/005827/sell", headers=headers,
                       json={"shares": "20", "redeem_fee_rate": "0.005"}).status_code == 200
    r = client.post("/api/funds/005827/buy", headers=_keyed(headers), json=BUY)
    assert r.status_code == 200 and r.json()["replayed"] is True, r.text
    assert len(_buys(udir)) == 2


def test_recorded_count_covers_every_container_and_settlement_keeps_it():
    item = {"history": [{}, {}], "pending_buys": [{}], "pending_sells": [], "failed_pending": [{}],
            "failed_pending_buys": [{}, {}, {}], "pending_sell": {"sell_shares": "1"}}
    assert fund_service._recorded_count(item) == 8
    assert fund_service._recorded_count({"history": "oops", "pending_sell": None, "shares": "1"}) == 0
    # 结算:一笔在途买入落进流水、一笔在途卖出归档,笔数不变
    queued = {"history": [{}], "pending_buys": [{}, {}], "pending_sells": [{}]}
    settled = {"history": [{}, {}], "pending_buys": [{}], "failed_pending": [{}]}
    assert fund_service._recorded_count(queued) == fund_service._recorded_count(settled) == 4
    # 在途的定投预判不算(扣款日休市时会被撤掉);它结算进流水、或因重试超限归档之后才计入
    prediction = {"src": "dca_prediction", "buy_date": "2026-08-06", "buy_amount": "100"}
    manual = {"buy_date": "2026-08-06", "buy_amount": "100"}
    assert fund_service._recorded_count({"history": [{}], "pending_buys": [prediction, manual]}) == 2
    assert fund_service._recorded_count({"history": [{}], "pending_buys": [manual]}) == 2            # 预判被撤掉:不变
    assert fund_service._recorded_count({"history": [{}, {}], "pending_buys": [manual]}) == 3        # 预判结算了:加一
    assert fund_service._recorded_count({"history": [{}], "pending_buys": "oops"}) == 1


def test_expired_record_still_answers_until_pruned_then_is_refused(alice):
    """P3-3:过期的标识不再被当成新的一笔。"""
    client, headers, udir = alice
    assert client.post("/api/funds/005827/buy", headers=_keyed(headers), json=BUY).status_code == 200
    _age_record(udir, KEY, write_requests.TTL_DAYS + 1)
    r = client.post("/api/funds/005827/buy", headers=_keyed(headers), json=BUY)
    assert r.status_code == 200 and r.json()["replayed"] is True, r.text          # 过期但还没清:照常认得

    assert client.post("/api/funds/005827/buy", headers=_keyed(headers, OTHER_KEY), json=BUY).status_code == 200
    assert set(_records(udir)) == {OTHER_KEY} and _forgotten(udir) == [KEY]       # 新的登记顺带清掉过期记录
    before = (udir / "funds.json").read_bytes()
    r = client.post("/api/funds/005827/buy", headers=_keyed(headers), json=BUY)
    assert r.status_code == 409 and r.json()["detail"] == write_requests.DETAIL_FORGOTTEN, r.text
    assert (udir / "funds.json").read_bytes() == before and len(_buys(udir)) == 2


def test_record_pushed_out_by_capacity_is_refused(alice, monkeypatch):
    client, headers, udir = alice
    monkeypatch.setattr(write_requests, "MAX_ENTRIES", 1)
    assert client.post("/api/funds/005827/buy", headers=_keyed(headers), json=BUY).status_code == 200
    assert client.post("/api/funds/005827/buy", headers=_keyed(headers, OTHER_KEY), json=BUY).status_code == 200
    assert _forgotten(udir) == [KEY]
    r = client.post("/api/funds/005827/buy", headers=_keyed(headers), json=BUY)
    assert r.status_code == 409 and r.json()["detail"] == write_requests.DETAIL_FORGOTTEN, r.text
    assert len(_buys(udir)) == 2


def test_restore_backup_turns_records_into_refusals(alice):
    client, headers, udir = alice
    assert client.post("/api/funds/005827/buy", headers=_keyed(headers), json=BUY).status_code == 200
    ops_service.restore_from_uploaded_bytes("funds.json", (udir / "funds.json").read_bytes(), UserStore("alice"))
    assert _records(udir) == {} and _forgotten(udir) == [KEY]
    before = (udir / "funds.json").read_bytes()
    # 恢复后的 funds.json 未必含那笔:旧标识既不认作「已记录」,也不当作新的一笔
    r = client.post("/api/funds/005827/buy", headers=_keyed(headers), json=BUY)
    assert r.status_code == 409 and r.json()["detail"] == write_requests.DETAIL_FORGOTTEN, r.text
    assert (udir / "funds.json").read_bytes() == before
    r = client.post("/api/funds/005827/buy", headers=_keyed(headers, OTHER_KEY), json=BUY)
    assert r.status_code == 200 and "replayed" not in r.json(), r.text


# ── 记录丢了之后的重试(fix_incremental:去重记录损坏后重复记账) ─────────────────

RETRY = {write_requests.RETRY_HEADER: "1"}


def _lost_at(udir):
    return json.loads((udir / ".fc_write_requests.json").read_text(encoding="utf-8")).get("lost_at")


@pytest.mark.parametrize("garbage", [b"{not json", b"\xff\xfe\x00bad", b"", b"[1, 2]", b'{"requests": [1]}',
                                     b'{"requests": {"some-other-key-0123456789": "oops"}}',
                                     b'{"requests": {}, "forgotten": {"a": 1}}'])
def test_retry_is_refused_while_records_are_unreadable(alice, garbage):
    """这个标识此前发过,而记录读不出:那次有没有写进去无从核对 —— 不当作新的一笔。"""
    client, headers, udir = alice
    (udir / ".fc_write_requests.json").write_bytes(garbage)
    before = (udir / "funds.json").read_bytes()
    r = client.post("/api/funds/005827/buy", headers={**_keyed(headers), **RETRY}, json=BUY)
    assert r.status_code == 409 and r.json()["detail"] == write_requests.DETAIL_UNCERTAIN, r.text
    assert (udir / "funds.json").read_bytes() == before
    assert (udir / ".fc_write_requests.json").read_bytes() == garbage            # 拒绝的请求不动记录文件
    # 首次提交(不带重试标记)照常写入,并重建记录
    r = client.post("/api/funds/005827/buy", headers=_keyed(headers, OTHER_KEY), json=BUY)
    assert r.status_code == 200 and "replayed" not in r.json(), r.text
    assert set(_records(udir)) == {OTHER_KEY} and _lost_at(udir)


def test_retry_of_unknown_key_is_refused_for_a_while_after_records_were_rebuilt(alice):
    client, headers, udir = alice
    (udir / ".fc_write_requests.json").write_bytes(b"{not json")
    assert client.post("/api/funds/005827/buy", headers=_keyed(headers, OTHER_KEY), json=BUY).status_code == 200
    before = (udir / "funds.json").read_bytes()
    # 丢失之前发出的标识带着重试标记回来:记录里没有它,但记录刚重建过
    r = client.post("/api/funds/005827/buy", headers={**_keyed(headers), **RETRY}, json=BUY)
    assert r.status_code == 409 and r.json()["detail"] == write_requests.DETAIL_UNCERTAIN, r.text
    assert (udir / "funds.json").read_bytes() == before
    # 重建之后登记的标识照常重放;不带重试标记的新标识照常写入
    r = client.post("/api/funds/005827/buy", headers={**_keyed(headers, OTHER_KEY), **RETRY}, json=BUY)
    assert r.status_code == 200 and r.json()["replayed"] is True, r.text
    third = "third-key-0123456789abcdef"
    assert client.post("/api/funds/005827/buy", headers=_keyed(headers, third), json=BUY).status_code == 200
    assert _lost_at(udir) and len(_buys(udir)) == 2

    # 过了保留期:客户端不会再有丢失之前的标识,重试标记不再拦,下一次登记顺带去掉 lost_at
    path = udir / ".fc_write_requests.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["lost_at"] = (now_bjt() - timedelta(days=write_requests.TTL_DAYS, minutes=1)).isoformat(timespec="seconds")
    path.write_text(json.dumps(data), encoding="utf-8")
    r = client.post("/api/funds/005827/buy", headers={**_keyed(headers), **RETRY}, json=BUY)
    assert r.status_code == 200 and "replayed" not in r.json(), r.text
    assert _lost_at(udir) is None and len(_buys(udir)) == 3


def test_retry_flag_changes_nothing_while_records_are_intact(alice):
    client, headers, udir = alice
    # 首次请求没到服务端(记录里没有):带重试标记也照常写入
    r = client.post("/api/funds/005827/buy", headers={**_keyed(headers), **RETRY}, json=BUY)
    assert r.status_code == 200 and "replayed" not in r.json(), r.text
    r = client.post("/api/funds/005827/buy", headers={**_keyed(headers), **RETRY}, json=BUY)
    assert r.status_code == 200 and r.json()["replayed"] is True, r.text
    # 标记只认 "1"
    r = client.post("/api/funds/005827/buy", headers={**_keyed(headers, OTHER_KEY), write_requests.RETRY_HEADER: "yes"}, json=BUY)
    assert r.status_code == 200 and len(_buys(udir)) == 2 and _lost_at(udir) is None


def test_restore_keeps_the_lost_marker_and_handles_unreadable_records(alice):
    client, headers, udir = alice
    (udir / ".fc_write_requests.json").write_bytes(b"{not json")
    ops_service.restore_from_uploaded_bytes("funds.json", (udir / "funds.json").read_bytes(), UserStore("alice"))
    assert _records(udir) == {} and _forgotten(udir) == [] and _lost_at(udir)
    r = client.post("/api/funds/005827/buy", headers={**_keyed(headers), **RETRY}, json=BUY)
    assert r.status_code == 409 and r.json()["detail"] == write_requests.DETAIL_UNCERTAIN, r.text


@pytest.mark.parametrize("lost_at", ["昨天", "", "2026-11-10T10:00:00", 1794240000, ["2026-11-10"], {"at": 1}, True,
                                     "9999-01-01T00:00:00+08:00", None])
def test_unreadable_lost_marker_does_not_let_retries_through(alice, lost_at):
    """fix_incremental 第二轮 P2:`lost_at` 在却读不出时,不能当作「记录没丢过」放行带重试标记的请求。"""
    client, headers, udir = alice
    path = udir / ".fc_write_requests.json"
    path.write_text(json.dumps({"_schema_version": 1, "requests": {}, "forgotten": [], "lost_at": lost_at}),
                    encoding="utf-8")
    before = (udir / "funds.json").read_bytes()
    r = client.post("/api/funds/005827/buy", headers={**_keyed(headers), **RETRY}, json=BUY)
    assert r.status_code == 409 and r.json()["detail"] == write_requests.DETAIL_UNCERTAIN, r.text
    assert (udir / "funds.json").read_bytes() == before
    # 首次提交照常写入;重建后的 lost_at 是读得出的时刻,之后的重试标记继续被拦到保留期结束
    assert client.post("/api/funds/005827/buy", headers=_keyed(headers, OTHER_KEY), json=BUY).status_code == 200
    rebuilt = _lost_at(udir)
    assert write_requests._lost_time(rebuilt, now_bjt()) is not None
    r = client.post("/api/funds/005827/buy", headers={**_keyed(headers), **RETRY}, json=BUY)
    assert r.status_code == 409 and len(_buys(udir)) == 1


def _aside(udir):
    return udir / ".fc_write_requests.unreadable"


def test_unreadable_records_are_set_aside_before_being_rebuilt(alice):
    """旧版本审查 P2 的余项:读不出的原文件在重建之前另存一份,不直接覆盖。"""
    client, headers, udir = alice
    garbage = b'{"requests": {"' + KEY.encode() + b'": {"state": "done"'         # 写到一半的原文件
    (udir / ".fc_write_requests.json").write_bytes(garbage)
    # 被拒绝的重试不动任何文件
    r = client.post("/api/funds/005827/buy", headers={**_keyed(headers), **RETRY}, json=BUY)
    assert r.status_code == 409 and not _aside(udir).exists()
    # 首次提交重建记录:原件先另存
    assert client.post("/api/funds/005827/buy", headers=_keyed(headers, OTHER_KEY), json=BUY).status_code == 200
    assert _aside(udir).read_bytes() == garbage
    assert _aside(udir).stat().st_mode & 0o777 == 0o600
    assert set(_records(udir)) == {OTHER_KEY} and _lost_at(udir)
    assert not [p.name for p in udir.iterdir() if p.name.endswith(".tmp")]
    # 记录读得出时不再动那份另存
    third = "third-key-0123456789abcdef"
    assert client.post("/api/funds/005827/buy", headers=_keyed(headers, third), json=BUY).status_code == 200
    assert _aside(udir).read_bytes() == garbage
    # 又坏了一次:只留最近一份
    (udir / ".fc_write_requests.json").write_bytes(b"[1, 2]")
    fourth = "fourth-key-0123456789abcdef"
    assert client.post("/api/funds/005827/buy", headers=_keyed(headers, fourth), json=BUY).status_code == 200
    assert _aside(udir).read_bytes() == b"[1, 2]" and set(_records(udir)) == {fourth}
    # 另存的原件不进备份 zip
    _name, blob = ops_service.build_backup_zip(UserStore("alice"))
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        assert not [n for n in archive.namelist() if "write_requests" in n]


def test_restore_sets_unreadable_records_aside_too(alice):
    client, headers, udir = alice
    (udir / ".fc_write_requests.json").write_bytes(b"{not json")
    ops_service.restore_from_uploaded_bytes("funds.json", (udir / "funds.json").read_bytes(), UserStore("alice"))
    assert _aside(udir).read_bytes() == b"{not json" and _lost_at(udir)


def test_intact_records_are_never_set_aside(alice):
    client, headers, udir = alice
    assert client.post("/api/funds/005827/buy", headers=_keyed(headers), json=BUY).status_code == 200
    ops_service.restore_from_uploaded_bytes("funds.json", (udir / "funds.json").read_bytes(), UserStore("alice"))
    assert client.post("/api/funds/005827/buy", headers=_keyed(headers, OTHER_KEY), json=BUY).status_code == 200
    assert not _aside(udir).exists()


def test_records_are_not_rebuilt_when_the_original_cannot_be_set_aside(alice):
    """fix_incremental 第三轮 P2:另存不成还照样重建,读不出的原文件(损坏之前那些登记的唯一一份)就没了。"""
    _client_unused, _headers, udir = alice
    store = UserStore("alice")
    (udir / ".fc_write_requests.json").write_bytes(b"{not json")
    _aside(udir).mkdir()                                   # 另存的目标被一个非空目录占着:替换必然失败
    (_aside(udir) / "keep").write_text("x", encoding="utf-8")
    before = (udir / "funds.json").read_bytes()
    with pytest.raises(OSError):
        _buy(store)
    assert (udir / "funds.json").read_bytes() == before                     # 这笔不写
    assert (udir / ".fc_write_requests.json").read_bytes() == b"{not json"    # 原文件原样留着
    assert not [p.name for p in udir.iterdir() if p.name.endswith(".tmp")]
    # 上传恢复照常完成,记录作废那一步只记日志;原文件仍在,带重试标记的请求照旧被拦
    ops_service.restore_from_uploaded_bytes("funds.json", before, store)
    assert (udir / ".fc_write_requests.json").read_bytes() == b"{not json"
    with pytest.raises(HTTPException) as refused:
        fund_service.buy_fund_entry("005827", BuyPayload(**BUY), store=store, request_key=KEY, request_retry=True)
    assert refused.value.status_code == 409 and refused.value.detail == write_requests.DETAIL_UNCERTAIN
    # 目标让出来之后:另存、重建、写入都正常
    shutil.rmtree(_aside(udir))
    _buy(store)
    assert _aside(udir).read_bytes() == b"{not json" and _records(udir)[KEY]["state"] == "done" and _lost_at(udir)
    assert len(_buys(udir)) == 1


def _fd_path(fd):
    """fd 对应的文件路径:Linux 读 /proc/self/fd;macOS 没有 /proc,用 fcntl F_GETPATH。"""
    if os.path.isdir("/proc/self/fd"):
        return os.readlink(f"/proc/self/fd/{fd}")
    import fcntl
    return os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b"\0", 1)[0])


def _fail_sync_of_the_copy(monkeypatch):
    """只让「另存副本」那一次同步落盘(fsync)报 EIO,别的文件照常;返回被拦下的那些调用。"""
    real_fsync = os.fsync
    hits = []

    def fsync(fd):
        if ".fc_write_requests.unreadable." in _fd_path(fd):
            hits.append(fd)
            raise OSError(errno.EIO, "Input/output error")
        return real_fsync(fd)

    monkeypatch.setattr(write_requests.os, "fsync", fsync)
    return hits


def test_records_are_not_rebuilt_when_the_copy_is_not_confirmed_on_disk(alice, monkeypatch):
    """fix_incremental 第四轮 P2:副本同步落盘(fsync)报错曾被吞掉、照样重建 —— 副本靠不靠得住还没确认,原件已经被盖掉。"""
    _client_unused, _headers, udir = alice
    store = UserStore("alice")
    (udir / ".fc_write_requests.json").write_bytes(b"{not json")
    before = (udir / "funds.json").read_bytes()
    with monkeypatch.context() as broken_disk:
        hits = _fail_sync_of_the_copy(broken_disk)
        with pytest.raises(OSError) as failed:
            _buy(store)                                                         # claim:抛出,这笔不写
        assert failed.value.errno == errno.EIO and len(hits) == 1
        assert (udir / "funds.json").read_bytes() == before
        ops_service.restore_from_uploaded_bytes("funds.json", before, store)    # forget_all:只记日志,恢复照常完成
        pending = write_requests.WriteRequest(store, KEY, action="buy", code="005827", payload=BuyPayload(**BUY))
        pending.finish({})                                                      # finish:只记日志
        assert len(hits) == 3
        assert (udir / ".fc_write_requests.json").read_bytes() == b"{not json"    # 三处都没有重建,原文件原样留着
        assert not _aside(udir).exists()
        assert not [p.name for p in udir.iterdir() if p.name.endswith(".tmp")]
    # 磁盘恢复之后:另存、重建、写入都正常
    _buy(store)
    assert _aside(udir).read_bytes() == b"{not json" and _records(udir)[KEY]["state"] == "done" and _lost_at(udir)
    assert len(_buys(udir)) == 1


@pytest.mark.parametrize("ahead, readable", [(timedelta(hours=23), True), (timedelta(hours=25), False)])
def test_lost_marker_may_run_ahead_of_the_clock_by_less_than_a_day(alice, ahead, readable):
    """`lost_at` 比现在晚不到一天仍算读得出(时钟回拨不至于把整表判作损坏),晚一天以上才按读不出处理。"""
    client, headers, udir = alice
    stamp = (now_bjt() + ahead).isoformat(timespec="seconds")
    (udir / ".fc_write_requests.json").write_text(
        json.dumps({"_schema_version": 1, "requests": {}, "forgotten": [], "lost_at": stamp}), encoding="utf-8")
    assert client.post("/api/funds/005827/buy", headers=_keyed(headers), json=BUY).status_code == 200
    assert (_lost_at(udir) == stamp) is readable and _aside(udir).exists() is not readable


def test_valid_lost_marker_is_kept_as_is(alice):
    client, headers, udir = alice
    stamp = (now_bjt() - timedelta(days=1)).isoformat(timespec="seconds")
    (udir / ".fc_write_requests.json").write_text(
        json.dumps({"_schema_version": 1, "requests": {}, "forgotten": [], "lost_at": stamp}), encoding="utf-8")
    assert client.post("/api/funds/005827/buy", headers=_keyed(headers), json=BUY).status_code == 200
    assert _lost_at(udir) == stamp
