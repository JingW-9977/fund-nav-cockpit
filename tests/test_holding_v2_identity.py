"""holding_top10_v2 影子专用的日韩报价身份(2026-10 V2):默认关闭的 opt-in。

锁住:① 共享适配器默认路径(基金详情持仓抽屉同源)逐字段不变,日韩 ``--/--`` 行照旧 fail-closed、
不发日韩报价请求;② 只有显式 ``extra_identity`` 时,``(代码, 简称)`` 精确命中且交易所对为 ``--/--``
的行才改用覆盖身份,报价须过腾讯 [2] 交易所代码 / [1] 英文名校验;③ 取报价与合并重验两处同口径
(端到端从 ``_merge_holding_quotes(mark_fresh=True)`` 断言);④ 覆盖报价单独缓存,不串共享缓存键。
"""
import copy

import pytest

from core.data import (
    HOLDING_V2_IDENTITY_OVERRIDES,
    HOLDING_V2_QUOTE_TIMEOUT,
    STREAM_SESSION,
    DataFetcher,
    _holding_row_identity,
)


def _qt_line(code, *, price, chg, ts, name="X", symbol="", volume=1000):
    parts = [""] * 50
    parts[0] = "1"
    parts[1] = name
    parts[2] = symbol or code[2:]
    parts[3] = str(price)
    parts[6] = str(volume)
    parts[30] = ts
    parts[32] = str(chg)
    return f'v_{code}="' + "~".join(parts) + '";'


REAL = {
    "jp285A": 'v_jp285A="351~Kioxia Holdings Corp.~285A.T~13375~12880~13055~57744400~~~~~~~~~~~~~~~~~~~~~~~~2026-10-16 14:30:00~495~3.84317~13750~12855~~57744400~~~~~~~~~220176.3944~Kioxia Holdings Corp.~~37566.67~2180~~~~~~~~~~~~~~~~~~~~~~";',
    "kr005930": 'v_kr005930="352~Samsung Electronics Co., Ltd.~005930.KS~215500~210000~215000~19141988~~~~~~~~~~~~~~~~~~~~~~~~2026-10-16 14:30:05~5500~2.61905~222500~210500~~19141988~~~~~~~~~13677883.0223~Samsung Electronics Co., Ltd.~~374500~94500~~~~~~~~~~~~~~~~~~~~~~";',
    "kr000660": 'v_kr000660="352~SK hynix Inc.~000660.KS~1272000~1262000~1290000~4705400~~~~~~~~~~~~~~~~~~~~~~~~2026-10-16 14:30:25~10000~0.79239~1325000~1247000~~4705400~~~~~~~~~9029354.2135~SK hynix Inc.~~2987000~449500~~~~~~~~~~~~~~~~~~~~~~";',
}
LINES = {
    **REAL,
    "sh688361": _qt_line("sh688361", price=120.5, chg=1.23, ts="20261016150003"),
    "usAMAT": _qt_line("usAMAT", price=210.0, chg=-0.85, ts="2026-10-16 16:00:02"),
    "hk02513": _qt_line("hk02513", price=88.0, chg=4.5, ts="2026/10/16 16:08:22"),
}

# 2026-06-30 期 018229 / 270023 披露行(字段与 get_fund_holdings 产出同形)
HOLDINGS = [
    {"code": "285A", "name": "KIOXIA", "position_pct": 3.12, "newtexch": "--", "texch": "--"},
    {"code": "688361", "name": "中科飞测", "position_pct": 3.07, "newtexch": "1", "texch": "1"},
    {"code": "AMAT", "name": "应用材料", "position_pct": 2.9, "newtexch": "105", "texch": "7"},
    {"code": "000660", "name": "SK海力士", "position_pct": 2.72, "newtexch": "--", "texch": "--"},
    {"code": "005930", "name": "三星电子", "position_pct": 2.49, "newtexch": "--", "texch": "--"},
    {"code": "02513", "name": "智谱", "position_pct": 9.01, "newtexch": "116", "texch": "5"},
]


class _Resp:
    def __init__(self, text):
        self.text = text


class _FakeSession:
    def __init__(self, lines):
        self.lines = lines
        self.calls = []
        self.timeouts = []

    def get(self, url, timeout=None, **_kwargs):
        codes = url.split("q=", 1)[1].split(",")
        self.calls.append(tuple(codes))
        self.timeouts.append(timeout)
        return _Resp("\n".join(self.lines[c] for c in codes if c in self.lines))


def _fetcher(lines=None):
    """默认腿与 v2 覆盖身份腿各走各的会话;这里共用一个假会话,便于断言全部请求。"""
    f = DataFetcher()
    f.session = _FakeSession(dict(LINES if lines is None else lines))
    f.holding_v2_quote_session = f.session
    return f


def _strip_ts(rows):
    return [{k: v for k, v in row.items() if k != "_quote_refresh_ts"} for row in rows]


DEFAULT_EXPECTED = [
    dict(HOLDINGS[0]),
    {**HOLDINGS[1], "market": "CN", "quote_code": "sh688361", "currency": "CNY",
     "change_pct": 1.23, "change_today": 1.23, "price_today": 120.5,
     "quote_date": "20261016", "quote_time": "1500", "_quote_refreshed": True},
    {**HOLDINGS[2], "market": "US", "quote_code": "usAMAT", "currency": "USD",
     "change_pct": -0.85, "change_today": -0.85, "price_today": 210.0,
     "quote_date": "20261016", "quote_time": "1600", "_quote_refreshed": True},
    dict(HOLDINGS[3]),
    dict(HOLDINGS[4]),
    {**HOLDINGS[5], "market": "HK", "quote_code": "hk02513", "currency": "HKD",
     "change_pct": 4.5, "change_today": 4.5, "price_today": 88.0,
     "quote_date": "20261016", "quote_time": "1608", "_quote_refreshed": True},
]


def test_default_merge_path_is_field_by_field_unchanged():
    f = _fetcher()
    stocks = copy.deepcopy(HOLDINGS)
    f._merge_holding_quotes(stocks, mark_fresh=True)
    assert _strip_ts(stocks) == DEFAULT_EXPECTED
    requested = {c for call in f.session.calls for c in call}
    assert requested == {"sh688361", "usAMAT", "hk02513"}
    for qt in ("jp285A", "kr000660", "kr005930"):
        assert f._stock_quote_cache.get(f"stock_quote_v2:{qt}") is None
        assert f._stock_quote_cache.get(f"stock_quote:{qt}") is None


def test_v2_merge_path_adds_jp_kr_quotes_and_keeps_other_rows():
    f = _fetcher()
    stocks = copy.deepcopy(HOLDINGS)
    f._merge_holding_quotes(stocks, mark_fresh=True, extra_identity=HOLDING_V2_IDENTITY_OVERRIDES)
    rows = _strip_ts(stocks)
    for idx in (1, 2, 5):
        assert rows[idx] == DEFAULT_EXPECTED[idx]
    jp, sk, samsung = rows[0], rows[3], rows[4]
    assert jp["market"] == "JP" and jp["quote_code"] == "jp285A" and jp["currency"] == "JPY"
    assert jp["change_pct"] == 3.84 and jp["price_today"] == 13375.0
    assert jp["quote_date"] == "20261016" and jp["quote_time"] == "1430"
    assert jp["_quote_refreshed"] is True
    assert sk["market"] == "KR" and sk["quote_code"] == "kr000660" and sk["change_pct"] == 0.79
    assert samsung["market"] == "KR" and samsung["quote_code"] == "kr005930"
    assert samsung["change_pct"] == 2.62
    assert f._stock_quote_cache.get("stock_quote_v2:jp285A") is not None
    assert f._stock_quote_cache.get("stock_quote:jp285A") is None
    # 覆盖身份单独一请求;共享路径请求里不出现日韩码
    assert any(set(call) == {"jp285A", "kr000660", "kr005930"} for call in f.session.calls)
    assert all(
        not ({"jp285A", "kr000660", "kr005930"} & set(call))
        for call in f.session.calls if "sh688361" in call
    )


@pytest.mark.parametrize("code,bad_line", [
    ("kr000660", REAL["kr000660"].replace("SK hynix Inc.", "Other Corp.")),
    ("jp285A", REAL["jp285A"].replace("285A.T", "285A.OS")),
])
def test_identity_check_rejects_mismatched_tencent_rows(code, bad_line):
    f = _fetcher({**LINES, code: bad_line})
    stocks = copy.deepcopy(HOLDINGS)
    f._merge_holding_quotes(stocks, mark_fresh=True, extra_identity=HOLDING_V2_IDENTITY_OVERRIDES)
    row = next(s for s in stocks if s.get("quote_code") == code or s["code"] in code)
    assert "change_pct" not in row and "_quote_refreshed" not in row
    # 校验未过 → 同 TTL 负缓存:下一轮不再为它出网,该腿继续缺报价
    assert f._stock_quote_cache.get(f"stock_quote_v2:{code}")["data"] is None
    calls_before = len(f.session.calls)
    again = copy.deepcopy(HOLDINGS)
    f._merge_holding_quotes(again, mark_fresh=True, extra_identity=HOLDING_V2_IDENTITY_OVERRIDES)
    assert all(code not in call for call in f.session.calls[calls_before:])
    row = next(s for s in again if s.get("quote_code") == code or s["code"] in code)
    assert "change_pct" not in row


def test_override_needs_unknown_pair_and_exact_name():
    extra = HOLDING_V2_IDENTITY_OVERRIDES
    sz_row = {"code": "000660", "name": "SK海力士", "newtexch": "0", "texch": "2"}
    assert _holding_row_identity(sz_row, extra)[0]["quote_code"] == "sz000660"
    legacy = {"code": "000660", "name": "SK海力士"}
    assert _holding_row_identity(legacy, extra)[0]["quote_code"] == "sz000660"
    wrong_name = {"code": "285A", "name": "Kioxia", "newtexch": "--", "texch": "--"}
    assert _holding_row_identity(wrong_name, extra) == (None, None)
    ok = {"code": "285A", "name": "KIOXIA", "newtexch": "--", "texch": "--"}
    ident, spec = _holding_row_identity(ok, extra)
    assert ident == {"market": "JP", "quote_code": "jp285A", "currency": "JPY"}
    assert spec["quote_symbol"] == "285A.T"
    assert _holding_row_identity(ok, None) == (None, None)


def test_fresh_holdings_entry_has_no_v2_opt_in():
    # Review R1 P2-1:raw 入口回到接 v2 前的签名与行为,日韩行照旧 fail-closed
    f = _fetcher()
    f.get_fund_holdings = lambda code: {"stocks": copy.deepcopy(HOLDINGS), "fetch_status": "ok"}
    plain = f.get_fund_holdings_fresh("018229")
    assert "market" not in plain["stocks"][0] and plain["fetch_status"] == "ok"
    with pytest.raises(TypeError):
        f.get_fund_holdings_fresh("018229", extra_identity=HOLDING_V2_IDENTITY_OVERRIDES)


def _raw_rows(f):
    """raw 本轮行:默认路径合并过行情的披露行拷贝(与 get_fund_holdings_fresh 产出同形)。"""
    rows = copy.deepcopy(HOLDINGS)
    f._merge_holding_quotes(rows, mark_fresh=True)
    return rows


def test_identity_overlay_reuses_raw_quotes_and_fetches_only_overrides():
    f = _fetcher()
    raw = _raw_rows(f)
    raw_snapshot = copy.deepcopy(raw)
    calls_before = len(f.session.calls)
    rows = f.holding_rows_with_identity_overrides(raw, HOLDING_V2_IDENTITY_OVERRIDES)
    assert raw == raw_snapshot                                  # 入参不被修改
    for idx in (1, 2, 5):                                       # 默认腿逐字段沿用 raw(含新鲜度戳)
        assert rows[idx] == raw[idx]
    assert [rows[i]["market"] for i in (0, 3, 4)] == ["JP", "KR", "KR"]
    assert rows[0]["_quote_refreshed"] is True
    new_calls = f.session.calls[calls_before:]
    assert [set(call) for call in new_calls] == [{"jp285A", "kr000660", "kr005930"}]   # 只一次覆盖请求
    assert f.session.timeouts[-1] == HOLDING_V2_QUOTE_TIMEOUT


def test_identity_overlay_without_override_rows_is_zero_network():
    f = _fetcher()
    raw = [row for row in _raw_rows(f) if row["code"] not in ("285A", "000660", "005930")]
    calls_before = len(f.session.calls)
    rows = f.holding_rows_with_identity_overrides(raw, HOLDING_V2_IDENTITY_OVERRIDES)
    assert rows == raw and rows is not raw
    assert f.session.calls[calls_before:] == []
    assert f.holding_rows_with_identity_overrides(None, HOLDING_V2_IDENTITY_OVERRIDES) == []


def test_v2_quote_session_is_bounded_and_retry_free():
    # 覆盖身份请求不走带 Retry(total=3) 的共享 SESSION
    f = DataFetcher()
    assert f.holding_v2_quote_session is STREAM_SESSION
    adapter = STREAM_SESSION.get_adapter("https://qt.gtimg.cn/")
    assert adapter.max_retries.total == 0
    assert HOLDING_V2_QUOTE_TIMEOUT == (3.05, 4)
