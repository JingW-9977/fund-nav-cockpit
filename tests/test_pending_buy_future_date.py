"""v1.14.2:盘后 / 休市日录入的待结算买入(真实路由)。

买入弹窗在 15:00 后或休市日按交易日历算出成交日并明确带上日期;此前请求体 schema 一律拒绝未来日期,
这类买入全部 422。现在未来日期只要是服务端交易日历算出的目标就入队,其余未来日期仍拒绝。
"""
import json
from datetime import timedelta

from core.timeutil import today_bjt
from tests.test_multi_user_e2e import _client, _login, env  # noqa: F401 (env 是 pytest fixture)
from web.services.calendar_service import find_workday_payload


def test_pending_buy_on_next_trading_day_is_accepted_and_others_rejected(env):  # noqa: F811
    client = _client()
    headers = _login(client, "alice", "alice-pass-123")
    r = client.post("/api/funds", headers=headers, json={"code": "005827", "shares": "100", "cost": "1.2345"})
    assert r.status_code == 200, r.text
    funds_file = env / "users" / "alice" / "funds.json"
    today = today_bjt()
    next_session = find_workday_payload(today.isoformat(), 1)["date"]
    assert next_session > today.isoformat()

    r = client.post("/api/funds/005827/buy", headers=headers, json={
        "amount": "1000", "date": next_session, "cutoff_mode": "after15", "fee_rate": "0.0015"})
    assert r.status_code == 200, r.text
    assert r.json()["pending"] is True
    stored = json.loads(funds_file.read_text(encoding="utf-8"))["funds"][0]
    assert [(p["buy_date"], p["cutoff_mode"]) for p in stored["pending_buys"]] == [(next_session, "after15")]
    assert stored["shares"] == "100.00"          # 待结算买入不动份额
    before = funds_file.read_bytes()

    far = (today + timedelta(days=30)).isoformat()
    rejected = [
        # 不是交易日历算出的目标
        ({"amount": "1000", "date": far, "cutoff_mode": "after15", "fee_rate": "0.0015"}, 400),
        ({"amount": "1000", "date": far, "fee_rate": "0.0015"}, 400),
        # 即时买入不接受未来日期
        ({"shares": "10", "nav": "1.5", "date": next_session, "fee_rate": "0.0015"}, 422),
    ]
    for body, status in rejected:
        r = client.post("/api/funds/005827/buy", headers=headers, json=body)
        assert r.status_code == status, (body, r.status_code, r.text[:200])
    assert funds_file.read_bytes() == before
