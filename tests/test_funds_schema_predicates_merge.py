"""T11 第⑤组(v1.12.23):行级 / 容器级判据并入 `core.funds_schema`,两个 `fund_sanitizer` 收缩为转发薄壳。

钉住：
- 薄壳零实现，所有旧 import 名字与 `core.funds_schema` 是同一对象(同一张告警限频表);
- `is_dropped(reason)` 是「业务视图剔除」的唯一判据 —— 未登记的新原因在 addressable / 投影 / FundTable /
  身份比较 / 整表补回 / config 隔离行登记 / 扫描计数里一律剔除(此前前四处有白名单式放行);
- user_cache 守门 token 的投影与 `FundTable.views` 逐位相同(共用 `view_row`)。
"""
import ast
import json
from pathlib import Path

import pytest

from core import config, fund_sanitizer, funds_schema as fs, user_cache_guard
from web import fund_sanitizer as web_shell

ROOT = Path(__file__).resolve().parent.parent
_PUBLIC = [
    "CONTAINER_FIELDS", "DROP_REASONS", "FIELD_FAILED_PENDING", "FIELD_FAILED_PENDING_BUYS", "FIELD_HISTORY",
    "FIELD_LEGACY_PENDING_SELL", "FIELD_PENDING_BUYS", "FIELD_PENDING_SELLS", "NAME_REPAIRED_FLAG", "REASONS",
    "REASON_BAD_CODE", "REASON_BAD_NAME", "REASON_NOT_DICT", "REPAIR_REASONS", "UNKNOWN_FUND_DISPLAY",
    "WARN_MIN_INTERVAL_SEC", "addressable_codes", "addressable_rows", "addressable_rows_with_index",
    "canonical_code", "classify_fund_row", "container_entries", "display_name_or_code", "history_rows",
    "is_canonical_code", "is_dropped", "is_name_repaired", "legacy_pending_sell_row", "matching_cache_keys",
    "merge_back_dropped", "pending_buy_rows", "pending_sell_rows", "project_fund_list", "reset_warn_state",
    "rows_of", "sanitize_fund_list", "sanitize_fund_list_with_report", "scan_container_fields", "scan_fund_list",
    "view_row", "warn_if_dirty",
]


class TestShells:
    @pytest.mark.parametrize("name", _PUBLIC)
    def test_core_shell_reexports_funds_schema_objects(self, name):
        assert getattr(fund_sanitizer, name) is getattr(fs, name)

    def test_web_shell_follows(self):
        for name in ("classify_fund_row", "project_fund_list", "sanitize_fund_list", "is_dropped",
                     "warn_if_dirty", "reset_warn_state", "container_entries"):
            assert getattr(web_shell, name) is getattr(fs, name), name

    def test_core_shell_has_no_implementation(self):
        tree = ast.parse((ROOT / "core" / "fund_sanitizer.py").read_text(encoding="utf-8"))
        body = [n for n in tree.body if not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant))]
        assert body and all(isinstance(n, ast.ImportFrom) and n.module == "core.funds_schema" for n in body)


class TestIsDropped:
    @pytest.mark.parametrize("reason, dropped", [
        (None, False), (fs.REASON_BAD_NAME, False),
        (fs.REASON_NOT_DICT, True), (fs.REASON_BAD_CODE, True), ("brand_new_reason", True),
    ])
    def test_contract(self, reason, dropped):
        assert fs.is_dropped(reason) is dropped

    def test_known_drop_reasons_agree_with_constant(self):
        assert {r for r in fs.REASONS if fs.is_dropped(r)} == set(fs.DROP_REASONS)


def _row(code, name="基金"):
    return {"code": code, "name": name, "shares": "100", "cost": "1.0000", "total_cost": "100.00",
            "created": "2026-01-05"}


@pytest.fixture
def unknown_reason(monkeypatch):
    """模拟新增判据忘了登记：009860 被判成一个 REASONS / REPAIR_REASONS 都没有的新原因。"""
    real = fs.classify_fund_row

    def classify(item):
        return "brand_new_reason" if isinstance(item, dict) and item.get("code") == "009860" else real(item)

    monkeypatch.setattr(fs, "classify_fund_row", classify)
    monkeypatch.setattr(config, "classify_fund_row", classify)   # config 顶层 from-import 的本地绑定
    return classify


def test_unregistered_reason_is_dropped_everywhere(unknown_reason):
    rows = [_row("005827"), _row("009860"), _row("110011")]
    kept = ["005827", "110011"]
    assert [r["code"] for r in fs.addressable_rows(rows)] == kept
    assert [i for i, _r in fs.addressable_rows_with_index(rows)] == [0, 2]
    assert fs.addressable_codes(rows) == set(kept)
    assert [r["code"] for r in fs.project_fund_list(rows)] == kept
    table = fs.validate_rows(rows)
    assert table.verdicts == ["ok", "quarantined", "ok"]
    assert [r["code"] for r in table.views] == kept == [r["code"] for r in table.writable]
    assert fs.canonical_code(rows[1]) is None
    # 整表补回：被剔除的行按原下标回到写盘列表;kept 里混进它则拒绝
    merged = fs.merge_back_dropped(rows, [rows[2], rows[0]])
    assert merged == [rows[2], rows[1], rows[0]]
    with pytest.raises(ValueError):
        fs.merge_back_dropped(rows, rows)
    # 扫描计数：不 KeyError,计入 dropped
    report = fs.scan_fund_list(rows)
    assert report["by_reason"]["brand_new_reason"] == 1 and report["dropped"] == 1 and report["indices"] == [1]
    # config 隔离行登记(保真断言的依据)同样把它算作隔离行
    fl = config._decimalize_rows(json.loads(json.dumps(rows)))
    assert [item["code"] for item, _fp in fl.quarantined_rows] == ["009860"]


def test_guard_projection_equals_fundtable_views():
    rows = [_row("005827"), {"code": "110011", "shares": "0", "cost": "0"}, "not-a-row", {"code": "  "}, _row(" 161725 ")]
    views = fs.validate_rows(rows).views
    assert fs.project_fund_list(rows) == views
    assert user_cache_guard.projected_fund_state_token(rows) == user_cache_guard.fund_state_token(views)
