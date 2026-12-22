"""赎回费率表(core/redeem_fee.py + DataFetcher.fetch_redeem_schedule)。

钉住:取证里出现过的全部结构化 time 文本(≤/</≥/>、天 / 年、`≤N` 与 `<N+1` 等价)、阶梯校验(从 0 起连续、末档
开放、费率 ∈ [0, 5%])、自由文本 / 月单位 / 按金额分档一律判失败;不存在的代码(ErrCode=0 但 sh、SHZT 全 null)
取不到;场内 ETF 标 exchange_traded;取表的请求参数与申购原费率请求一致、无重试、64 KB 上限、成功 24 h / 失败
10 分钟缓存、peek 不出网;先进先出批次重放(期初批次、清仓点、舍入容差、缺口回退、等比缩放)与按份额加权、
1e-8 HALF_UP 量化的锁定费率，以及显式 / 场内 / 通用档 / 首笔买入兜底的依据优先级。
"""
from datetime import date as _date
from decimal import Decimal

import pytest

from core import redeem_fee
from core.data import DataFetcher
from core.redeem_fee import (
    BASIS_APPROX_LARGE, BASIS_EXCHANGE_TRADED, BASIS_EXPLICIT, BASIS_FUND_SCHEDULE_FIFO, BASIS_GENERIC_FIFO,
    BASIS_GENERIC_FIRST_BUY, LOTS_APPROX_LARGE, LOTS_EXACT, RedeemFee, RedeemSchedule, RedeemTier, audit_parts,
    fee_note, parse_redeem_schedule, parse_redeem_tiers, rate_for_days, replay_fifo_lots, resolve_redeem_fee,
    single_lot,
)

D = Decimal


def _row(time, rate, money=""):
    return {"money": money, "time": time, "source": "", "rate": rate}


# ── 单档文本 ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize(("text", "bounds"), [
    ("持有期限 < 7天", (0, 7)),
    ("持有期限 ≤ 6天", (0, 7)),
    ("7天 ≤ 持有期限 < 30天", (7, 30)),
    ("7天 ≤ 持有期限 ≤ 29天", (7, 30)),
    ("7天 ≤ 持有期限 ≤ 30天", (7, 31)),
    ("30天 < 持有期限 ≤ 180天", (31, 181)),
    ("持有期限 > 180天", (181, None)),
    ("7天 ≤ 持有期限 ≤ 364天", (7, 365)),
    ("7天 ≤ 持有期限 < 365天", (7, 365)),
    ("7天 ≤ 持有期限 ≤ 365天", (7, 366)),
    ("持有期限 ≥ 366天", (366, None)),
    ("365天 ≤ 持有期限 < 730天", (365, 730)),
    ("365天 ≤ 持有期限 ≤ 729天", (365, 730)),
    ("730天 ≤ 持有期限 < 1095天", (730, 1095)),
    ("持有期限 ≥ 1095天", (1095, None)),
    ("30天 ≤ 持有期限 < 90天", (30, 90)),
    ("30天 ≤ 持有期限 ≤ 179天", (30, 180)),
    ("180天 ≤ 持有期限 < 365天", (180, 365)),
    ("持有期限 ≥ 7天", (7, None)),
    ("7天 ≤ 持有期限 < 1年", (7, 365)),
    ("1年 ≤ 持有期限 < 2年", (365, 730)),
    ("持有期限 ≥ 2年", (730, None)),
    ("持有期限 ≥ 1年", (365, None)),
    ("7日≤持有期限<30日", (7, 30)),
])
def test_tier_text_bounds(text, bounds):
    assert redeem_fee._parse_bounds(text) == bounds


@pytest.mark.parametrize("text", [
    "本基金不收取赎回费用。",
    "持有期限 < 3个月",
    "持有期限 < 6月",
    "持有期限",
    "7天 ≤ 持有期限 ≥ 30天",
    "持有期限 < 0天",
    "30天 ≤ 持有期限 < 7天",
    "7天 <= 持有期限 < 30天",
    "持有期限不少于7天",
    "",
    None,
    7,
])
def test_tier_text_rejected(text):
    assert redeem_fee._parse_bounds(text) is None


# ── 整张阶梯 ────────────────────────────────────────────────────────────────

_SH_990101 = [_row("持有期限 < 7天", "1.50%"), _row("7天 ≤ 持有期限 < 365天", "0.50%"),
              _row("365天 ≤ 持有期限 < 730天", "0.25%"), _row("持有期限 ≥ 730天", "0.00%")]
_SH_270023 = [_row("持有期限 < 7天", "1.50%"), _row("7天 ≤ 持有期限 < 1年", "0.50%"),
              _row("1年 ≤ 持有期限 < 2年", "0.30%"), _row("持有期限 ≥ 2年", "0.00%")]
_SH_007464 = [_row("持有期限 < 7天", "1.50%"), _row("7天 ≤ 持有期限 ≤ 30天", "0.30%"),
              _row("30天 < 持有期限 ≤ 180天", "0.10%"), _row("持有期限 > 180天", "0.00%")]
_SH_011608 = [_row("持有期限 ≤ 6天", "1.50%"), _row("7天 ≤ 持有期限 ≤ 29天", "0.50%"),
              _row("30天 ≤ 持有期限 ≤ 179天", "0.10%"), _row("持有期限 ≥ 180天", "0.00%")]
_SH_217002 = [_row("持有期限 < 7天", "1.50%"), _row("7天 ≤ 持有期限 ≤ 365天", "0.10%"),
              _row("持有期限 ≥ 366天", "0.00%")]
_SH_017192 = [_row("持有期限 < 7天", "1.50%"), _row("7天 ≤ 持有期限 < 30天", "0.30%"),
              _row("持有期限 ≥ 30天", "0.05%")]


def test_parse_990101():
    assert parse_redeem_tiers(_SH_990101) == (
        RedeemTier(0, 7, D("0.015")), RedeemTier(7, 365, D("0.005")),
        RedeemTier(365, 730, D("0.0025")), RedeemTier(730, None, D("0")),
    )


@pytest.mark.parametrize(("sh", "days", "rate"), [
    (_SH_990101, 0, "0.015"), (_SH_990101, 6, "0.015"), (_SH_990101, 7, "0.005"), (_SH_990101, 364, "0.005"),
    (_SH_990101, 365, "0.0025"), (_SH_990101, 729, "0.0025"), (_SH_990101, 730, "0"), (_SH_990101, 5000, "0"),
    (_SH_270023, 364, "0.005"), (_SH_270023, 365, "0.003"), (_SH_270023, 729, "0.003"), (_SH_270023, 730, "0"),
    (_SH_007464, 30, "0.003"), (_SH_007464, 31, "0.001"), (_SH_007464, 180, "0.001"), (_SH_007464, 181, "0"),
    (_SH_011608, 6, "0.015"), (_SH_011608, 7, "0.005"), (_SH_011608, 29, "0.005"), (_SH_011608, 30, "0.001"),
    (_SH_011608, 179, "0.001"), (_SH_011608, 180, "0"),
    (_SH_217002, 365, "0.001"), (_SH_217002, 366, "0"),
    (_SH_017192, 29, "0.003"), (_SH_017192, 30, "0.0005"), (_SH_017192, 3000, "0.0005"),
])
def test_rate_for_days_boundaries(sh, days, rate):
    assert rate_for_days(parse_redeem_tiers(sh), days) == D(rate)


def test_rate_for_negative_days_is_none():
    assert rate_for_days(parse_redeem_tiers(_SH_990101), -1) is None


def test_unordered_rows_are_sorted():
    assert parse_redeem_tiers(list(reversed(_SH_990101))) == parse_redeem_tiers(_SH_990101)


@pytest.mark.parametrize("sh", [
    [],                                                                         # 空
    None,
    "持有期限 < 7天",
    [_row("持有期限 < 7天", "1.50%"), _row("30天 ≤ 持有期限 < 365天", "0.50%"),
     _row("持有期限 ≥ 365天", "0.00%")],                                         # 7–29 天缺口
    [_row("持有期限 < 7天", "1.50%"), _row("5天 ≤ 持有期限 < 365天", "0.50%"),
     _row("持有期限 ≥ 365天", "0.00%")],                                         # 重叠
    [_row("持有期限 < 7天", "1.50%"), _row("7天 ≤ 持有期限 < 365天", "0.50%")],  # 末档不开放
    [_row("7天 ≤ 持有期限 < 365天", "0.50%"), _row("持有期限 ≥ 365天", "0.00%")],  # 不从 0 起
    [_row("持有期限 < 7天", "6.00%"), _row("持有期限 ≥ 7天", "0.00%")],         # 费率越界
    [_row("持有期限 < 7天", "-1.00%"), _row("持有期限 ≥ 7天", "0.00%")],
    [_row("持有期限 < 7天", "1.50"), _row("持有期限 ≥ 7天", "0.00%")],          # 费率文本非法
    [_row("持有期限 < 7天", "--"), _row("持有期限 ≥ 7天", "0.00%")],
    [_row("持有期限 < 3个月", "1.50%"), _row("持有期限 ≥ 3个月", "0.00%")],     # 月单位
    [_row("持有期限 < 7天", "1.50%", money="赎回金额 < 100万"), _row("持有期限 ≥ 7天", "0.00%")],  # 按金额分档
    [_row("本基金不收取赎回费用。", "0.00%")],                                    # 货币基金自由文本
    ["not a dict"],
])
def test_bad_ladders_rejected(sh):
    assert parse_redeem_tiers(sh) is None


# ── Datas → RedeemSchedule ──────────────────────────────────────────────────

def test_schedule_from_datas():
    assert parse_redeem_schedule({"SHZT": "开放赎回", "sh": _SH_990101}) == RedeemSchedule(
        parse_redeem_tiers(_SH_990101))


def test_nonexistent_code_is_none():
    # 999999 实测:ErrCode=0、Datas 37 键，但 SGZT / SHZT / sh 全为 null
    assert parse_redeem_schedule({"SGZT": None, "SHZT": None, "sh": None, "sg": None}) is None


def test_exchange_traded_etf():
    # 518880(华安黄金 ETF):SGZT / SHZT 为「场内交易」、sh 为空
    schedule = parse_redeem_schedule({"SGZT": "场内交易", "SHZT": "场内交易", "sh": []})
    assert schedule == RedeemSchedule((), exchange_traded=True)


@pytest.mark.parametrize(("raw", "expected"), [
    ("1", 1), ("2", 2), ("3", 3), (" 2 ", 2), (0, 0), (2, 2),      # 取证：A 股基金 '1'、QDII '2'、FOF '3'
    ("", None), (None, None), ("T+1", None), ("11", None), (-1, None), (True, None), ("²", None), (1.0, None),
])
def test_parse_confirm_days(raw, expected):
    assert redeem_fee.parse_confirm_days(raw) == expected


def test_schedule_carries_confirm_days():
    schedule = parse_redeem_schedule({"SHZT": "开放赎回", "sh": _SH_270023, "SSBCFMDATA": "2"})
    assert schedule == RedeemSchedule(parse_redeem_tiers(_SH_270023), confirm_days=2)
    assert parse_redeem_schedule({"SHZT": "开放赎回", "sh": _SH_990101, "SSBCFMDATA": ""}).confirm_days is None


@pytest.mark.parametrize("datas", [
    None, [], "x",
    {"SHZT": "开放赎回", "sh": []},                                # 场外却没有阶梯
    {"SHZT": "开放赎回", "sh": None},
    {"SHZT": "开放赎回", "sh": [_row("本基金不收取赎回费用。", "0.00%"),
                                 _row("出现以下情形之一…征收1%的强制赎回费用", "1.00%")]},   # 000198 货币基金
    {"SHZT": "开放赎回", "sh": {"time": "持有期限 < 7天"}},
])
def test_schedule_unusable(datas):
    assert parse_redeem_schedule(datas) is None


# ── 取表：请求、缓存与失败边界 ───────────────────────────────────────────────

class _Resp:
    def __init__(self, body=None, status=200, content=None):
        self._body = body
        self.status_code = status
        self.content = content if content is not None else b"x" * 100

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class _Session:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _ok(sh=None, status="开放赎回"):
    return _Resp({"Datas": {"SHZT": status, "sh": _SH_990101 if sh is None else sh}, "ErrCode": 0,
                  "ErrMsg": None, "TotalCount": 1, "Expansion": None})


def test_fetch_request_matches_purchase_rate_request(monkeypatch):
    monkeypatch.setattr("core.data.time.time", lambda: 1_000_000.0)
    rate_session = _Session(_ok())
    DataFetcher().fetch_redeem_schedule("990101", session=rate_session)
    base_session = _Session(_Resp({"Datas": {"FCODE": "990101", "SOURCERATE": "1.20%"}}))
    DataFetcher().fetch_purchase_source_rate("990101", session=base_session)
    (rate_url, rate_kw), (_base_url, base_kw) = rate_session.calls[0], base_session.calls[0]
    assert rate_url == "https://fundmobapi.eastmoney.com/FundMApi/FundRateInfo.ashx"
    assert rate_kw["params"] == base_kw["params"]
    assert rate_kw["headers"] == base_kw["headers"]
    assert rate_kw["timeout"] == base_kw["timeout"] == (3.05, 4)


def test_fetch_parses_and_caches_24h(monkeypatch):
    clock = {"now": 1_000_000.0}
    monkeypatch.setattr("core.data.time.time", lambda: clock["now"])
    fetcher = DataFetcher()
    session = _Session(_ok(), _ok(sh=_SH_270023))
    first = fetcher.fetch_redeem_schedule("990101", session=session)
    assert first == RedeemSchedule(parse_redeem_tiers(_SH_990101))
    clock["now"] += DataFetcher.REDEEM_SCHEDULE_TTL_SECONDS - 1
    assert fetcher.fetch_redeem_schedule("990101", session=session) == first
    assert len(session.calls) == 1
    clock["now"] += 2
    assert fetcher.fetch_redeem_schedule("990101", session=session) == RedeemSchedule(
        parse_redeem_tiers(_SH_270023))
    assert len(session.calls) == 2


def test_fetch_exchange_traded(monkeypatch):
    monkeypatch.setattr("core.data.time.time", lambda: 1_000_000.0)
    session = _Session(_ok(sh=[], status="场内交易"))
    assert DataFetcher().fetch_redeem_schedule("518880", session=session) == RedeemSchedule(
        (), exchange_traded=True)


@pytest.mark.parametrize("response", [
    _Resp({"Datas": {"SGZT": None, "SHZT": None, "sh": None}, "ErrCode": 0}),   # 不存在的代码
    _Resp({"Datas": None, "ErrCode": 1}),
    _Resp({"Datas": {"SHZT": "开放赎回", "sh": _SH_990101}, "ErrCode": 1}),     # ErrCode ≠ 0
    _Resp({"Datas": {"SHZT": "开放赎回", "sh": _SH_990101}}),                    # 缺 ErrCode
    _Resp({"Datas": {"SHZT": "开放赎回", "sh": [_row("本基金不收取赎回费用。", "0.00%")]}, "ErrCode": 0}),
    _Resp(["not", "a", "dict"]),
    _Resp(ValueError("bad json")),
    _Resp({"Datas": {"SHZT": "开放赎回", "sh": _SH_990101}, "ErrCode": 0}, status=502),
    _Resp({"Datas": {"SHZT": "开放赎回", "sh": _SH_990101}, "ErrCode": 0}, content=b"x" * (64 * 1024 + 1)),
    ConnectionError("down"),
])
def test_fetch_failures_return_none_and_cache_briefly(monkeypatch, response):
    clock = {"now": 2_000_000.0}
    monkeypatch.setattr("core.data.time.time", lambda: clock["now"])
    fetcher = DataFetcher()
    session = _Session(response, _ok())
    assert fetcher.fetch_redeem_schedule("990101", session=session) is None
    assert fetcher.fetch_redeem_schedule("990101", session=session) is None   # 失败短缓存内不出网
    assert len(session.calls) == 1
    clock["now"] += DataFetcher.REDEEM_SCHEDULE_MISS_TTL_SECONDS
    assert fetcher.fetch_redeem_schedule("990101", session=session) is not None
    assert len(session.calls) == 2


@pytest.mark.parametrize("code", ["abc", "9901011", "00746", "", None, 7466])
def test_fetch_rejects_bad_codes_without_request(code):
    session = _Session()
    assert DataFetcher().fetch_redeem_schedule(code, session=session) is None
    assert session.calls == []


def test_peek_never_requests(monkeypatch):
    clock = {"now": 3_000_000.0}
    monkeypatch.setattr("core.data.time.time", lambda: clock["now"])
    fetcher = DataFetcher()
    assert fetcher.peek_redeem_schedule("990101") == (False, None)
    session = _Session(_ok())
    schedule = fetcher.fetch_redeem_schedule("990101", session=session)
    assert fetcher.peek_redeem_schedule("990101") == (True, schedule)
    clock["now"] += DataFetcher.REDEEM_SCHEDULE_TTL_SECONDS
    assert fetcher.peek_redeem_schedule("990101") == (False, None)
    assert fetcher.peek_redeem_schedule("abc") == (False, None)
    assert len(session.calls) == 1


def test_fetch_schedule_wrapper_swallows_errors():
    class Boom:
        def fetch_redeem_schedule(self, code):
            raise RuntimeError("boom")

    class Ok:
        def fetch_redeem_schedule(self, code):
            return RedeemSchedule((), exchange_traded=True)

    assert redeem_fee.fetch_schedule("990101", fetcher=Boom()) is None
    assert redeem_fee.fetch_schedule("518880", fetcher=Ok()) == RedeemSchedule((), exchange_traded=True)


# ── 先进先出批次与加权费率(纯函数)────────────────────────────────────────────

_S990101 = RedeemSchedule(parse_redeem_tiers(_SH_990101))
_TOL = D("0.05")


def _d(text):
    return _date.fromisoformat(text)


def _never():
    raise AssertionError("首笔买入兜底不应被调用")


def test_replay_buys_only_exact():
    lots = replay_fifo_lots([(_d("2026-09-21"), "buy", D("100")), (_d("2026-10-13"), "buy", D("50"))],
                            current=D("150"), tolerance=_TOL)
    assert lots.quality == LOTS_EXACT and lots.residual == 0
    assert [(lot.day, lot.shares, lot.origin) for lot in lots.lots] == [
        (_d("2026-09-21"), D("100"), "buy"), (_d("2026-10-13"), D("50"), "buy")]


def test_replay_opening_lot_and_fifo_sells():
    # 期初 100 份放在锚点日;卖出先吃期初，再吃最早的买入
    lots = replay_fifo_lots(
        [(_d("2026-08-01"), "buy", D("40")), (_d("2026-09-01"), "sell", D("120")), (_d("2026-10-01"), "buy", D("30"))],
        current=D("50"), tolerance=_TOL, opening_shares=D("100"), anchor=_d("2026-01-01"))
    assert [(lot.day, lot.shares) for lot in lots.lots] == [(_d("2026-08-01"), D("20")), (_d("2026-10-01"), D("30"))]
    assert lots.quality == LOTS_EXACT


def test_replay_clearance_resets_lots():
    lots = replay_fifo_lots(
        [(_d("2026-01-05"), "buy", D("100")), (_d("2026-03-01"), "sell", D("100")),
         (_d("2026-10-10"), "buy", D("50"))],
        current=D("50"), tolerance=_TOL)
    assert [(lot.day, lot.shares) for lot in lots.lots] == [(_d("2026-10-10"), D("50"))]


def test_replay_opening_needs_anchor():
    assert replay_fifo_lots([], current=D("10"), tolerance=_TOL, opening_shares=D("10")) is None


def test_replay_uncovered_sell_returns_none():
    # 卖出 105 份时只有 100 份批次，缺口 5 份远超舍入 → 不猜
    assert replay_fifo_lots(
        [(_d("2026-06-01"), "buy", D("100")), (_d("2026-07-22"), "sell", D("105")),
         (_d("2026-07-22"), "buy", D("20"))],
        current=D("15"), tolerance=_TOL) is None


def test_replay_shortfall_within_rounding_is_tolerated():
    lots = replay_fifo_lots(
        [(_d("2026-06-01"), "buy", D("100")), (_d("2026-07-01"), "sell", D("100.01")),
         (_d("2026-08-01"), "buy", D("10"))],
        current=D("10"), tolerance=_TOL)
    assert [(lot.day, lot.shares) for lot in lots.lots] == [(_d("2026-08-01"), D("10"))]


def test_replay_current_not_explained_returns_none():
    assert replay_fifo_lots([(_d("2026-06-01"), "buy", D("100"))], current=D("130"), tolerance=_TOL) is None


def test_replay_small_over_explained_scales_exact():
    lots = replay_fifo_lots([(_d("2026-06-01"), "buy", D("100")), (_d("2026-07-01"), "buy", D("100.03"))],
                            current=D("200"), tolerance=_TOL)
    assert lots.quality == LOTS_EXACT and lots.residual == D("-0.03")
    assert sum(lot.shares for lot in lots.lots) == D("200")


def test_replay_large_over_explained_scales_approx():
    lots = replay_fifo_lots([(_d("2026-06-01"), "buy", D("100")), (_d("2026-07-01"), "buy", D("100"))],
                            current=D("150"), tolerance=_TOL)
    assert lots.quality == LOTS_APPROX_LARGE and lots.residual == D("-50")
    assert [lot.shares for lot in lots.lots] == [D("75"), D("75")]     # 等比缩放，不从头 / 尾截


def test_fee_weighted_by_fifo_parts_synthetic():
    # 四批处于普通费率档，三批处于短期档；周五成交在次一交易日确认。
    buys = [
        ('2026-08-24', '17.25'),
        ('2026-08-25', '24.50'),
        ('2026-09-01', '31.75'),
        ('2026-09-11', '42.50'),
        ('2026-09-15', '13.25'),
        ('2026-09-17', '26.50'),
        ('2026-09-18', '38.25'),
    ]
    current = sum(D(s) for _, s in buys)
    lots = replay_fifo_lots([(_d(day), "buy", D(s)) for day, s in buys], current=current, tolerance=_TOL)
    fee = resolve_redeem_fee(explicit=None, schedule=_S990101, lots=lots, sell_shares=current,
                             sell_date=_d("2026-09-21"), first_buy_rate=_never)
    expected = (D("116.00") * D("0.005") + D("78.00") * D("0.015")) / current
    assert fee.basis == BASIS_FUND_SCHEDULE_FIFO
    assert fee.fee_rate == expected.quantize(D("0.00000001"))
    assert fee.fee_rate == D("0.00902062")
    assert [p.days for p in fee.parts] == [27, 26, 19, 7, 5, 3, 0]
    assert fee.parts[3].confirm_day == _d("2026-09-14")


def test_partial_sell_takes_oldest_first():
    lots = replay_fifo_lots([(_d("2026-09-21"), "buy", D("100")), (_d("2026-10-15"), "buy", D("100"))],
                            current=D("200"), tolerance=_TOL)
    fee = resolve_redeem_fee(explicit=None, schedule=_S990101, lots=lots, sell_shares=D("150"),
                             sell_date=_d("2026-10-19"), first_buy_rate=_never)
    assert [(p.lot_day, p.shares, p.rate) for p in fee.parts] == [
        (_d("2026-09-21"), D("100"), D("0.005")), (_d("2026-10-15"), D("50"), D("0.015"))]
    assert fee.fee_rate == D("0.00833333")       # (100×0.5% + 50×1.5%)/150 = 0.008333… → 1e-8 HALF_UP


def test_fee_rate_rounding_half_up_and_plain():
    lots = single_lot(_d("2026-01-01"), D("3"))
    # 1 份 1.5%:(1 × 0.015)/3 = 0.005 整 → 去尾随零
    fee = resolve_redeem_fee(explicit=None, schedule=_S990101, lots=lots, sell_shares=D("3"),
                             sell_date=_d("2026-01-02"), first_buy_rate=_never)
    assert fee.fee_rate == D("0.015") and format(fee.fee_rate, "f") == "0.015"
    lots = replay_fifo_lots([(_d("2026-01-01"), "buy", D("1")), (_d("2026-06-01"), "buy", D("2"))],
                            current=D("3"), tolerance=_TOL)
    fee = resolve_redeem_fee(explicit=None, schedule=_S990101, lots=lots, sell_shares=D("3"),
                             sell_date=_d("2026-06-02"), first_buy_rate=_never)
    # (1×0.5% + 2×1.5%)/3 = 0.0116666… → 0.01166667(HALF_UP)
    assert fee.fee_rate == D("0.01166667")


def test_no_schedule_uses_generic_tiers_per_lot():
    lots = replay_fifo_lots([(_d("2026-09-01"), "buy", D("100")), (_d("2026-10-15"), "buy", D("100"))],
                            current=D("200"), tolerance=_TOL)
    fee = resolve_redeem_fee(explicit=None, schedule=None, lots=lots, sell_shares=D("200"),
                             sell_date=_d("2026-10-19"), first_buy_rate=_never)
    # 48 天 → 通用 0.25%;4 天 → 1.5%
    assert fee.basis == BASIS_GENERIC_FIFO
    assert fee.fee_rate == D("0.00875")
    assert fee_note(fee) == "未取到本基金赎回费率表，按通用费率档估算"


def test_approx_large_basis_and_note():
    lots = replay_fifo_lots([(_d("2026-06-01"), "buy", D("100")), (_d("2026-07-01"), "buy", D("100"))],
                            current=D("150"), tolerance=_TOL)
    fee = resolve_redeem_fee(explicit=None, schedule=_S990101, lots=lots, sell_shares=D("10"),
                             sell_date=_d("2026-10-19"), first_buy_rate=_never)
    assert fee.basis == BASIS_APPROX_LARGE
    assert "按比例缩放" in fee_note(fee)
    generic = resolve_redeem_fee(explicit=None, schedule=None, lots=lots, sell_shares=D("10"),
                                 sell_date=_d("2026-10-19"), first_buy_rate=_never)
    assert generic.basis == BASIS_GENERIC_FIFO
    assert fee_note(generic) == ("未取到本基金赎回费率表，按通用费率档估算；"
                                 "买入流水合计多于当前份额，批次已按比例缩放，赎回费为近似估算")


def test_explicit_and_exchange_traded_take_priority():
    lots = single_lot(_d("2026-10-18"), D("10"))
    assert resolve_redeem_fee(explicit=D("0.012"), schedule=_S990101, lots=lots, sell_shares=D("10"),
                              sell_date=_d("2026-10-19"), first_buy_rate=_never) == RedeemFee(D("0.012"), BASIS_EXPLICIT)
    fee = resolve_redeem_fee(explicit=None, schedule=RedeemSchedule((), exchange_traded=True), lots=None,
                             sell_shares=D("10"), sell_date=_d("2026-10-19"), first_buy_rate=_never)
    assert fee == RedeemFee(D("0"), BASIS_EXCHANGE_TRADED)
    assert fee_note(fee) == "场内交易份额不收赎回费，按 0 计"
    assert fee_note(RedeemFee(D("0.012"), BASIS_EXPLICIT)) is None


@pytest.mark.parametrize(("lots", "sell_date"), [
    (None, _date(2026, 10, 19)),                                         # 批次对不上
    (single_lot(_date(2026, 10, 1), D("10")), None),                       # 成交日读不出
    (single_lot(_date(2026, 10, 20), D("10")), _date(2026, 10, 19)),       # 批次晚于成交日(补录过去日期)
    (single_lot(_date(2026, 10, 1), D("5")), _date(2026, 10, 19)),         # 卖出份额超出批次
])
def test_falls_back_to_first_buy_rule(lots, sell_date):
    fee = resolve_redeem_fee(explicit=None, schedule=_S990101, lots=lots, sell_shares=D("10"),
                             sell_date=sell_date, first_buy_rate=lambda: D("0.0025"))
    assert fee == RedeemFee(D("0.0025"), BASIS_GENERIC_FIRST_BUY)
    assert fee_note(fee) == "买入流水无法与当前份额逐批对应，按首笔买入日与通用费率档计算，赎回费为近似估算"


def test_sell_within_epsilon_of_lots_is_absorbed():
    fee = resolve_redeem_fee(explicit=None, schedule=_S990101, lots=single_lot(_d("2026-10-01"), D("10")),
                             sell_shares=D("10.0005"), sell_date=_d("2026-10-19"), first_buy_rate=_never)
    assert fee.basis == BASIS_FUND_SCHEDULE_FIFO
    assert sum(p.shares for p in fee.parts) == D("10.0005")


def test_audit_parts_shape():
    # 批次日 10-01 在国庆长假内：顺延到首个交易日 10-08,T+1 确认 10-09,到 10-19 持有 10 天
    fee = resolve_redeem_fee(explicit=None, schedule=_S990101, lots=single_lot(_d("2026-10-01"), D("10")),
                             sell_shares=D("3.333333"), sell_date=_d("2026-10-19"), first_buy_rate=_never)
    assert audit_parts(fee) == [["2026-10-01", "3.3333", 10, "0.005", "2026-10-09"]]
    many = RedeemFee(D("0.005"), BASIS_FUND_SCHEDULE_FIFO,
                     tuple(redeem_fee.FeePart(_d("2026-10-01"), D("1"), 18, D("0.005")) for _ in range(150)))
    assert len(audit_parts(many)) == 100
    assert audit_parts(many)[0][-1] == ""          # 无确认日的旧形态不报错


# ── 持有天数自份额确认日(T+N)起算 ──────────────────────────────────────────────

def _weekday_calendar(day):
    """测试注入：只排除周末与 2026-10-01~07(国庆)的确定性日历。"""
    return day.weekday() < 5 and not (_d("2026-10-01") <= day <= _d("2026-10-07"))


@pytest.mark.parametrize(("trade", "n", "confirm"), [
    ("2026-10-15", 1, "2026-10-16"),   # 周四 T+1 → 周五
    ("2026-10-16", 1, "2026-10-19"),   # 周五 T+1 → 下周一
    ("2026-10-15", 2, "2026-10-19"),   # 周四 T+2(QDII)→ 下周一
    ("2026-10-17", 1, "2026-10-20"),   # 周六下单：顺延到周一为 T,T+1 → 周二
    ("2026-09-30", 1, "2026-10-08"),   # 跨国庆长假
    ("2026-10-15", 0, "2026-10-15"),   # T+0
])
def test_share_confirm_day(trade, n, confirm):
    assert redeem_fee.share_confirm_day(_d(trade), n, is_trading_day=_weekday_calendar) == _d(confirm)


def test_qdii_t_plus_2_moves_lot_into_short_tier():
    # 270023 形态(QDII,SSBCFMDATA=2):10-15(周四)买、10-22(周四)卖 —— 按成交日算 7 天会落 0.5%,
    # 按份额确认日 10-19 算只持有 3 天，应在 <7 天 1.5% 档
    schedule = RedeemSchedule(parse_redeem_tiers(_SH_270023), confirm_days=2)
    fee = resolve_redeem_fee(explicit=None, schedule=schedule, lots=single_lot(_d("2026-10-15"), D("100")),
                             sell_shares=D("100"), sell_date=_d("2026-10-22"), first_buy_rate=_never,
                             is_trading_day=_weekday_calendar)
    assert [(p.confirm_day, p.days, p.rate) for p in fee.parts] == [(_d("2026-10-19"), 3, D("0.015"))]
    # 未取到 SSBCFMDATA 时按 T+1:确认 10-16,持有 6 天，仍在 <7 天档
    fallback = resolve_redeem_fee(explicit=None, schedule=_S990101, lots=single_lot(_d("2026-10-15"), D("100")),
                                  sell_shares=D("100"), sell_date=_d("2026-10-22"), first_buy_rate=_never,
                                  is_trading_day=_weekday_calendar)
    assert [(p.days, p.rate) for p in fallback.parts] == [(6, D("0.015"))]


def test_sell_before_confirmation_counts_zero_days():
    # QDII 周五(10-16)买、T+2 要到 10-20 才确认，周一(10-19)就卖：卖出日早于确认日 → 按持有 0 天、<7 天档
    fee = resolve_redeem_fee(explicit=None, schedule=RedeemSchedule(parse_redeem_tiers(_SH_270023), confirm_days=2),
                             lots=single_lot(_d("2026-10-16"), D("10")), sell_shares=D("10"),
                             sell_date=_d("2026-10-19"), first_buy_rate=_never, is_trading_day=_weekday_calendar)
    assert [(p.confirm_day, p.days, p.rate) for p in fee.parts] == [(_d("2026-10-20"), 0, D("0.015"))]
    assert fee.basis == BASIS_FUND_SCHEDULE_FIFO
