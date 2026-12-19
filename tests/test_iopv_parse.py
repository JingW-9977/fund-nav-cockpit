'行情解析器的 A 股 ETF / LOF IOPV 影子字段。'
import math

import pytest

from core.data import _parse_price_line

# Synthetic quotes. Only fields exercised by the parser have values.
def _synthetic_quote(code, name, price, kind, premium="", iopv="", nav=""):
    fields = [""] * 88
    fields[0:4] = ["1", name, code[2:], str(price)]
    fields[6], fields[30], fields[32] = "100", "20260112150000", "1.00"
    fields[61], fields[77], fields[78], fields[81] = kind, premium, iopv, nav
    return f'v_{code}="' + "~".join(fields) + '";'


_QUOTES = [
    ("sh513100", "示例跨境ETF", 2.20, "ETF", "10.00", "2.00", "1.99"),
    ("sh512070", "示例ETF", 1.21, "ETF", "0.83", "1.20", "1.19"),
    ("sh501025", "示例LOF", 1.01, "LOF", "1.00", "", "1.00"),
    ("sh511360", "示例债券ETF", 100.00, "ETF", "0.00", "", "100.00"),
    ("sh000300", "示例指数", 3000.0, "ZS", "", "", ""),
    ("hk00700", "Demo", 100.0, "INDEX", "", "", ""),
    ("usAAPL", "Demo", 100.0, "INDEX", "", "", ""),
    ("jp285A", "Demo", 100.0, "INDEX", "", "", ""),
    ("kr000660", "Demo", 100.0, "INDEX", "", "", ""),
    ("bj899050", "北证50", 900.0, "ZS", "", "", ""),
]
LINES = {row[0]: _synthetic_quote(*row) for row in _QUOTES}
FIVE_KEYS = {
    row[0]: dict(price=row[2], change_pct=1.0, date="20260112", time="1500", volume=100.0)
    for row in _QUOTES
}
_IOPV_KEYS = {"iopv", "ref_nav", "premium_pct", "premium_basis", "etf_prev_close"}


def _with_field(code, index, value):
    head, body = LINES[code].split('="', 1)
    parts = body.split("~")
    parts[index] = value
    return head + '="' + "~".join(parts)


@pytest.mark.parametrize("code", sorted(LINES))
def test_original_five_keys_unchanged(code):
    qt, quote = _parse_price_line(LINES[code])
    assert qt == code
    assert {k: quote[k] for k in FIVE_KEYS[code]} == FIVE_KEYS[code]
    assert set(quote) - set(FIVE_KEYS[code]) <= _IOPV_KEYS


@pytest.mark.parametrize("code", ["sh000300", "hk00700", "usAAPL", "jp285A", "kr000660", "bj899050"])
def test_non_etf_rows_add_no_keys(code):
    _, quote = _parse_price_line(LINES[code])
    assert quote == FIVE_KEYS[code]


def test_exchange_reference_price_is_only_for_etf_guard():
    _, quote = _parse_price_line(_with_field("sh512070", 4, "1.112"))
    assert quote["etf_prev_close"] == 1.112
    assert quote["change_pct"] == 1.0
    for code in ("sh501025", "sh000300", "usAAPL"):
        assert "etf_prev_close" not in _parse_price_line(_with_field(code, 4, "1.112"))[1]
    for value in ("nan", "inf", "0", "-1", "bad"):
        assert "etf_prev_close" not in _parse_price_line(_with_field("sh512070", 4, value))[1]


def test_etf_with_iopv_reports_iopv_basis():
    _, quote = _parse_price_line(LINES["sh513100"])
    assert quote["iopv"] == 2.00
    assert quote["ref_nav"] == 1.99
    assert quote["premium_pct"] == 10.00
    assert quote["premium_basis"] == "iopv"
    # [77] 与 [3]/[78] 自洽(取证 168 行最大偏差 0.005pp)
    assert quote["premium_pct"] == pytest.approx((quote["price"] / quote["iopv"] - 1) * 100, abs=0.01)


@pytest.mark.parametrize("code,ref_nav,premium", [
    ("sh501025", 1.00, 1.00),
    ("sh511360", 100.00, 0.0),
])
def test_rows_without_iopv_use_nav_basis(code, ref_nav, premium):
    _, quote = _parse_price_line(LINES[code])
    assert "iopv" not in quote
    assert quote["ref_nav"] == ref_nav
    assert quote["premium_pct"] == premium
    assert quote["premium_basis"] == "nav"


@pytest.mark.parametrize("bad", ["nan", "inf", "-inf", "0", "-1.2", "", "abc"])
def test_invalid_iopv_never_emits_key(bad):
    _, quote = _parse_price_line(_with_field("sh512070", 78, bad))
    assert "iopv" not in quote
    assert quote["ref_nav"] == 1.19
    assert quote["premium_basis"] == "nav"
    assert {k: quote[k] for k in FIVE_KEYS["sh512070"]} == FIVE_KEYS["sh512070"]


def test_invalid_iopv_and_nav_drop_premium_too():
    line = _with_field("sh512070", 78, "nan")
    head, body = line.split('="', 1)
    parts = body.split("~")
    parts[81] = "0"
    _, quote = _parse_price_line(head + '="' + "~".join(parts))
    assert not (_IOPV_KEYS & set(quote))


def test_non_finite_premium_only_drops_premium():
    _, quote = _parse_price_line(_with_field("sh512070", 77, "nan"))
    assert quote["iopv"] == 1.20 and quote["ref_nav"] == 1.19
    assert "premium_pct" not in quote and "premium_basis" not in quote
    assert all(math.isfinite(quote[k]) for k in ("iopv", "ref_nav"))


def test_type_guard_rejects_non_fund_type_with_same_layout():
    # 同为 88 段的 A 股行,[61] 不是 ETF / LOF(如个股 GP-A)→ 不读 77/78/81。
    _, quote = _parse_price_line(_with_field("sh512070", 61, "GP-A"))
    assert quote == FIVE_KEYS["sh512070"]


@pytest.mark.parametrize("prefix", ["hk", "bj"])
def test_prefix_guard_rejects_non_a_share_codes(prefix):
    # bj 放行为境内锚(v1.13.6)不扩大 IOPV 影子:该影子只认沪深 ETF / LOF 行。
    line = LINES["sh512070"].replace("v_sh512070", f"v_{prefix}512070", 1)
    qt, quote = _parse_price_line(line)
    assert qt == f"{prefix}512070"
    assert quote == FIVE_KEYS["sh512070"]
