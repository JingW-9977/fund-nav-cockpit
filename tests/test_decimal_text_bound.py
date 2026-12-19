"""v1.14.1:小数输入的位数闸与序列化兜底(「特殊数字撑爆内存」)。

`0E-999999999` 数值为 0,能通过全部范围校验;`format(d, "f")` 会把它展开成近 1 GB 的定点串,
落盘、审计、响应三处都走这个展开。覆盖三层:

- core.money:展开长度的算术计算、接口输入闸、序列化兜底;
- web.schemas:每一个小数字段(自动枚举,新增字段漏标 `BoundedDecimal` 会在这里失败);
- 真实路由:创建 / 改持仓 / 买入 / 卖出带畸形值一律 422,资金文件不变。

用例里的畸形值只构造、不展开 —— 哪一处真去展开,用例会因内存或耗时直接暴露。
"""
import typing
from decimal import Decimal

import pytest
from pydantic import BaseModel, ValidationError

from core import config, money
from core.money import (
    MAX_DECIMAL_INPUT_LEN,
    MAX_DECIMAL_TEXT_LEN,
    DecimalOverflowError,
    decimal_default,
    decimal_fixed_len,
    decimal_input_bounded,
    decimal_over_text_limit,
    persisted_form,
)
from tests.test_multi_user_e2e import _client, _login, env  # noqa: F401 (env 是 pytest fixture)
from web import audit as audit_mod
from web import schemas

TINY_ZERO = "0E-999999999"        # 数值 0:过 ge=0 与 [0, 1]
TINY_POSITIVE = "1E-999999999"    # 数值 > 0:过 gt=0 与各字段上界
BLOATED = (TINY_ZERO, TINY_POSITIVE, "0E+999999999", "0E-63", "1E-63", "1E+64", "0E+65")


# ── core.money:展开长度 ─────────────────────────────────────────────────────

@pytest.mark.parametrize("text", [
    "0", "100", "-1.5", "0.0", "123.4500", "0.00012", "1E+3", "1E+15", "0E-5", "-0E+3", "0E+40",
    "1.50E-3", "9" * 40 + ".5", "1E-63", "-0.000001", "1000000000000000000000000.00000000",
])
def test_fixed_len_equals_real_format_length(text):
    d = Decimal(text)
    assert decimal_fixed_len(d) == len(format(d, "f"))


def test_fixed_len_of_bloated_value_is_computed_without_expanding():
    assert decimal_fixed_len(Decimal(TINY_ZERO)) == 999_999_999 + 2
    assert decimal_fixed_len(Decimal(TINY_POSITIVE)) == 999_999_999 + 2
    assert decimal_fixed_len(Decimal("0E+999999999")) == 1


@pytest.mark.parametrize("text", [
    "0", "0.0015", "1e15", "1E+24", "1000000000000000000000000.00000000", "0E-8", "0E-62", "5E-62",
    "9" * 63 + ".", "-0.01",
])
def test_input_gate_accepts_everything_inside_the_money_contract(text):
    assert decimal_input_bounded(Decimal(text))


@pytest.mark.parametrize("text", [*BLOATED, "NaN", "Infinity", "-Infinity", "9" * 65])
def test_input_gate_rejects_bloated_or_non_finite(text):
    assert not decimal_input_bounded(Decimal(text))


# ── core.money:序列化兜底 ───────────────────────────────────────────────────

def test_default_still_renders_ordinary_and_merely_large_values():
    assert decimal_default(Decimal("123.4500")) == "123.4500"
    assert decimal_default(Decimal("0E-8")) == "0.00000000"
    huge = Decimal(10 ** 310)            # 溢出探针口径:311 位整数照常渲染成定点串
    assert decimal_default(huge) == format(huge, "f")
    tiny = Decimal("5E-324")             # float 最小正数转来的 Decimal
    assert decimal_default(tiny) == format(tiny, "f")
    edge = Decimal(f"1E-{MAX_DECIMAL_TEXT_LEN}")
    assert len(decimal_default(edge)) == MAX_DECIMAL_TEXT_LEN + 2
    assert decimal_default(Decimal("NaN")) == "0"   # 非有限值的既有兜底不变


@pytest.mark.parametrize("text", [
    TINY_ZERO, TINY_POSITIVE, "0E+999999999",
    f"1E-{MAX_DECIMAL_TEXT_LEN + 1}", f"1E+{MAX_DECIMAL_TEXT_LEN + 1}", f"-1E-{MAX_DECIMAL_TEXT_LEN + 1}",
])
def test_default_refuses_to_expand_bloated_exponent(text):
    with pytest.raises(DecimalOverflowError):
        decimal_default(Decimal(text))


@pytest.mark.parametrize(("text", "over"), [
    ("0", False), ("123.45", False), ("1E+310", False), ("5E-324", False),
    (f"1E-{MAX_DECIMAL_TEXT_LEN}", False), (f"1E+{MAX_DECIMAL_TEXT_LEN}", False),
    (f"1E-{MAX_DECIMAL_TEXT_LEN + 1}", True), (f"1E+{MAX_DECIMAL_TEXT_LEN + 1}", True),
    (TINY_ZERO, True), (TINY_POSITIVE, True), ("0E+999999999", True),
])
def test_over_text_limit_is_exactly_the_default_hook_refusal(text, over):
    d = Decimal(text)
    assert decimal_over_text_limit(d) is over
    if over:
        with pytest.raises(DecimalOverflowError):
            decimal_default(d)
    else:
        assert decimal_default(d) == format(d, "f")


def test_persisted_form_fails_instead_of_expanding():
    with pytest.raises(ValueError):
        persisted_form({"fee_rate": Decimal(TINY_ZERO)})
    # 无法序列化按「不同」处理(same_persisted 的既有约定),不会为了比较去展开
    assert money.same_persisted({"a": Decimal(TINY_POSITIVE)}, {"a": Decimal("0")}) is False


def test_json_write_is_refused_and_previous_file_survives(tmp_path):
    target = tmp_path / "state.json"
    config.save_json_file(target, {"fee_rate": Decimal("0.0015")})
    before = target.read_bytes()
    with pytest.raises(DecimalOverflowError):
        config.save_json_file(target, {"fee_rate": Decimal(TINY_ZERO)})
    assert target.read_bytes() == before
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []


def test_audit_drops_the_record_instead_of_expanding(monkeypatch):
    lines = []

    class _Capture:
        def info(self, message):
            lines.append(message)

    monkeypatch.setattr(audit_mod, "_audit_logger", _Capture())
    audit_mod.audit("alice", "buy", {"fee_rate": Decimal("0.0015")})
    assert len(lines) == 1 and '"fee_rate": "0.0015"' in lines[0]
    audit_mod.audit("alice", "buy", {"fee_rate": Decimal(TINY_ZERO)})   # 不抛、不展开、不落这一行
    assert len(lines) == 1


# ── web.schemas:每个小数字段 ────────────────────────────────────────────────

def _mentions_decimal(annotation) -> bool:
    if annotation is Decimal:
        return True
    return any(_mentions_decimal(arg) for arg in typing.get_args(annotation))


def _decimal_fields():
    found = []
    for obj in vars(schemas).values():
        if (isinstance(obj, type) and issubclass(obj, BaseModel) and obj is not BaseModel
                and obj.__module__ == schemas.__name__):
            found.extend((obj, name) for name, field in obj.model_fields.items()
                         if _mentions_decimal(field.annotation))
    return found


DECIMAL_FIELDS = _decimal_fields()
_FIELD_IDS = [f"{model.__name__}.{name}" for model, name in DECIMAL_FIELDS]


def test_decimal_field_inventory():
    assert set(_FIELD_IDS) == {
        "FundCreatePayload.shares", "FundCreatePayload.cost", "FundCreatePayload.total_cost",
        "FundUpdatePayload.shares", "FundUpdatePayload.cost", "FundUpdatePayload.total_cost",
        "BuyPayload.shares", "BuyPayload.nav", "BuyPayload.amount", "BuyPayload.fee_rate",
        "SellPayload.shares", "SellPayload.percent", "SellPayload.nav", "SellPayload.redeem_fee_rate",
        "MutualRedeemTier.rate", "MutualPendingCorrectionPayload.redeem_fee_rate",
    }


@pytest.mark.parametrize(("model", "name"), DECIMAL_FIELDS, ids=_FIELD_IDS)
@pytest.mark.parametrize("text", BLOATED)
def test_every_decimal_field_rejects_bloated_text(model, name, text):
    with pytest.raises(ValidationError) as ei:
        model.model_validate({name: text})
    assert [e for e in ei.value.errors() if e["loc"] == (name,)], ei.value.errors()


@pytest.mark.parametrize(("model", "name"), DECIMAL_FIELDS, ids=_FIELD_IDS)
def test_value_inside_every_range_fails_only_on_length(model, name):
    # 1E-999999999 > 0 且不超过任何字段上界:范围校验全部放行,只能靠位数闸拦下。
    with pytest.raises(ValidationError) as ei:
        model.model_validate({name: TINY_POSITIVE})
    messages = [e["msg"] for e in ei.value.errors() if e["loc"] == (name,)]
    assert messages and all("数值位数超出允许范围" in m for m in messages), messages


def test_ordinary_inputs_are_unaffected():
    buy = schemas.BuyPayload.model_validate({"amount": "1000.50", "fee_rate": "0.0015"})
    assert buy.amount == Decimal("1000.50") and buy.fee_rate == Decimal("0.0015")
    buy = schemas.BuyPayload.model_validate({"shares": 100.5, "nav": 1.2345, "fee_rate": 0.0015})
    assert buy.shares == Decimal("100.50") and buy.fee_rate == Decimal("0.0015")
    sell = schemas.SellPayload.model_validate({"percent": "33.3333", "redeem_fee_rate": "0.005"})
    assert sell.percent == Decimal("33.3333") and sell.redeem_fee_rate == Decimal("0.005")
    created = schemas.FundCreatePayload.model_validate({"code": "000001", "shares": "1e15", "cost": "1e9"})
    assert created.shares == Decimal("1e15") and created.cost == Decimal("1e9")
    updated = schemas.FundUpdatePayload.model_validate(
        {"shares": "1000.12", "total_cost": "1000000000000000000000000.00000000"})
    assert updated.total_cost == Decimal("1e24")
    assert schemas.BuyPayload.model_validate({"amount": "100", "fee_rate": "0"}).fee_rate == Decimal("0")


def test_dict_borne_amounts_are_quantized_or_rejected():
    updated = schemas.FundUpdatePayload.model_validate(
        {"cash_dividend": {"amount": TINY_ZERO, "date": "2026-01-05"}})
    assert updated.cash_dividend["amount"] == Decimal("0")
    assert decimal_fixed_len(updated.cash_dividend["amount"]) <= MAX_DECIMAL_INPUT_LEN   # 已量化到 8 位
    for amount in (TINY_ZERO, TINY_POSITIVE):
        with pytest.raises(ValidationError):
            schemas.FundUpdatePayload.model_validate({"dca": {"amount": amount, "freq": "daily"}})


# ── 真实路由:422 且资金文件不变 ──────────────────────────────────────────────

def test_routes_reject_bloated_decimals_and_leave_funds_file_alone(env):  # noqa: F811
    client = _client()
    headers = _login(client, "alice", "alice-pass-123")
    r = client.post("/api/funds", headers=headers, json={"code": "005827", "shares": "100", "cost": "1.2345"})
    assert r.status_code == 200, r.text
    funds_file = env / "users" / "alice" / "funds.json"
    before = funds_file.read_bytes()

    attempts = [
        ("post", "/api/funds", {"code": "009860", "shares": TINY_ZERO, "cost": "1"}),
        ("post", "/api/funds", {"code": "009860", "shares": "1", "cost": TINY_ZERO}),
        ("put", "/api/funds/005827", {"shares": TINY_ZERO}),
        ("put", "/api/funds/005827", {"total_cost": TINY_ZERO}),
        ("post", "/api/funds/005827/buy", {"shares": "10", "nav": "1.5", "fee_rate": TINY_ZERO}),
        ("post", "/api/funds/005827/buy", {"amount": "1000", "fee_rate": TINY_ZERO}),
        ("post", "/api/funds/005827/sell", {"percent": TINY_POSITIVE, "nav": "1.5"}),
        ("post", "/api/funds/005827/sell", {"shares": "10", "nav": "1.5", "redeem_fee_rate": TINY_ZERO}),
    ]
    for method, url, body in attempts:
        r = getattr(client, method)(url, headers=headers, json=body)
        assert r.status_code == 422, (url, body, r.status_code, r.text[:200])
        assert len(r.content) < 4096, (url, body, len(r.content))     # 响应里也没有被展开的值

    assert funds_file.read_bytes() == before
    codes = {f["code"] for f in client.get("/api/funds").json()["funds"]}
    assert codes == {"005827"}
