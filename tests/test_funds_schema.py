"""v1.10.18 T11 第一阶段:funds.json 加载期 schema(core/funds_schema.py)契约。

设计稿 docs/DATA.md。钉住:
- verdict 与 fund_sanitizer 判据逐位一致、views 与 project_fund_list 逐位相同(对照);
- 兼容形态 L1–L12 各一条,只报不改、不含原始值;
- 阻断项定义(文档级损坏 + 隔离行);
- checked():新写入形状自检,fail-closed;
- load_funds_table_at / UserStore.load_funds_table 接线;
- §3.4 b 隔离行保真断言:丢弃 / 改动隔离行 → 拒存;reorder 的 merge_back 仍能存;
- 预检脚本只出计数(原 health `schema` 块随 v1.12.62 删除 /api/health/data 移除)。
"""
import io
import json
import re
import sys
from decimal import Decimal

import pytest

from core import config, fund_sanitizer
from core import funds_schema as fs
from core.user_store import UserStore
from tests.store_helpers import FakeStore


# ── 语料 ──────────────────────────────────────────────────────────────────

def _clean_row(code="005827", **extra):
    row = {"code": code, "name": "易方达蓝筹", "shares": "100.00", "cost": "1.2345",
           "total_cost": "123.45", "created": "2026-01-05",
           "history": [{"type": "buy", "date": "2026-01-05", "shares": "100", "nav": "1.2", "fee_rate": "0.0008"}]}
    row.update(extra)
    return row


DIRTY = [
    _clean_row(),                                                                    # 0 ok
    {"code": "009860", "shares": "坏值", "cost": "1", "total_cost": "0",             # 1 repaired(缺 name)+ 多处 issue
     "history": ["bad", {"type": "x", "date": 20260101, "shares": "1"}],
     "pending_sells": {"a": 1}, "pending_sell": {"sell_shares": "1", "sell_date": "2026-01-01"},
     "strategy": {"anchor": "sh000300"}, "dca": {"amount": "0.001", "freq": "monthly", "day": 40}},
    "not a dict",                                                                    # 2 quarantined
    {"code": 123, "name": "no code"},                                                # 3 quarantined
    {"code": " 005827 ", "name": "dup spaced", "shares": "1", "cost": "1", "total_cost": "1"},  # 4 ok + code_format + 重复
    None,                                                                            # 5 quarantined
]


def _forms(table):
    return {i.form for i in table.issues if i.form}


# ── 1. 对照:verdict / views 与 sanitizer 同源 ──────────────────────────────

class TestParityWithSanitizer:
    def test_verdicts_match_classify_fund_row(self):
        table = fs.validate_rows(DIRTY)
        expect = []
        for row in DIRTY:
            reason = fund_sanitizer.classify_fund_row(row)
            if reason in fund_sanitizer.DROP_REASONS:
                expect.append(fs.VERDICT_QUARANTINED)
            elif reason in fund_sanitizer.REPAIR_REASONS:
                expect.append(fs.VERDICT_REPAIRED)
            else:
                expect.append(fs.VERDICT_OK)
        assert table.verdicts == expect == ["ok", "repaired", "quarantined", "quarantined", "ok", "quarantined"]

    def test_views_identical_to_project_fund_list(self):
        table = fs.validate_rows(DIRTY)
        projected = fund_sanitizer.project_fund_list(DIRTY)
        assert len(table.views) == len(projected) == 3
        for mine, theirs in zip(table.views, projected):
            assert mine == theirs
        # ok 行是**同一对象**(下游就地写入语义不变);repaired 行是浅拷贝 + 标记,原 dict 不动
        assert table.views[0] is DIRTY[0]
        assert table.views[1] is not DIRTY[1] and fund_sanitizer.NAME_REPAIRED_FLAG in table.views[1]
        assert "name" not in DIRTY[1]
        assert table.addressable is table.views
        assert len(table.valid) == len(table.views)

    def test_unregistered_reason_is_quarantined_like_project_fund_list(self, monkeypatch):
        """final_consistency P3-1:新增 REASON 忘登记时两边必须同向 fail-closed(隔离),不能一边 ok 一边跳过。"""
        rows = [_clean_row(), _clean_row(code="009860", name="B")]
        # v1.12.23:判据并入 funds_schema,validate_rows 与 project_fund_list 都按本模块的 classify_fund_row 判
        monkeypatch.setattr(fs, "classify_fund_row",
                            lambda item: "brand_new_reason" if item.get("code") == "009860" else None)
        t = fs.validate_rows(rows)
        assert t.verdicts == ["ok", "quarantined"]
        assert [v["code"] for v in t.views] == ["005827"] == [v["code"] for v in fund_sanitizer.project_fund_list(rows)]
        assert t.blocking_issues()[0].reason == "brand_new_reason"

    def test_rows_untouched(self):
        before = json.dumps(DIRTY, default=str, sort_keys=True)
        fs.validate_rows(DIRTY)
        assert json.dumps(DIRTY, default=str, sort_keys=True) == before

    def test_schema_version_constant_matches_config(self):
        assert fs.SCHEMA_VERSION == config.FUNDS_SCHEMA_VERSION


# ── 2. 兼容形态 L1–L12 ──────────────────────────────────────────────────────

class TestCompatForms:
    def _one(self, row):
        return fs.validate_rows([row])

    def test_l1_legacy_pending_sell(self):
        t = self._one(_clean_row(pending_sell={"sell_shares": "1", "sell_date": "2026-01-01"}))
        assert fs.FORM_L1_LEGACY_PENDING_SELL in _forms(t) and t.verdicts == ["ok"]
        t2 = self._one(_clean_row(pending_sell=42))
        assert any(i.form == fs.FORM_L1_LEGACY_PENDING_SELL and i.severity == "error" for i in t2.issues)

    def test_l2_strategy_residue_is_info(self):
        t = self._one(_clean_row(strategy={"anchor": "sh000300"}))
        assert [i for i in t.issues if i.form == fs.FORM_L2_STRATEGY_RESIDUE][0].severity == "info"

    def test_l3_container_not_list_including_explicit_null(self):
        for bad in (None, {}, 1, "x"):
            t = self._one(_clean_row(pending_buys=bad))
            hit = [i for i in t.issues if i.form == fs.FORM_L3_CONTAINER_NOT_LIST]
            assert hit and hit[0].field == "pending_buys" and hit[0].severity == "error"
            assert t.valid[0].pending_buys == []           # 视图按空队列(= container_entries 语义)
            assert t.verdicts == ["ok"]                     # 容器坏不隔离整行

    def test_l4_money_unparseable_or_out_of_contract(self):
        for bad in ("坏值", "NaN", "1e99", -1, True, ""):
            t = self._one(_clean_row(shares=bad))
            hit = [i for i in t.issues if i.form == fs.FORM_L4_MONEY and i.field == "shares"]
            assert hit and hit[0].severity == "error", bad
            assert t.verdicts == ["ok"]                     # 金额脏不隔离整行(R14 槽位级)
        # 嵌套金额路径
        t = self._one(_clean_row(history=[{"type": "buy", "date": "2026-01-05", "shares": "1", "nav": "0"}]))
        assert any(i.field == "history[0].nav" and i.form == fs.FORM_L4_MONEY for i in t.issues)

    def test_l5_name_missing_is_repaired_not_dropped(self):
        row = _clean_row()
        del row["name"]
        t = self._one(row)
        assert t.verdicts == ["repaired"]
        hit = [i for i in t.issues if i.form == fs.FORM_L5_NAME_MISSING]
        assert hit and hit[0].severity == "warning" and t.views[0]["name"] == "005827"

    def test_l6_code_format_warning_only(self):
        t = self._one(_clean_row(code=" 005827 "))
        assert t.verdicts == ["ok"]
        assert [i for i in t.issues if i.form == fs.FORM_L6_CODE_FORMAT][0].field == "code_format"

    def test_l7_duplicate_code_reported_on_later_row(self):
        t = fs.validate_rows([_clean_row(), _clean_row(code=" 005827 ")])
        dup = [i for i in t.issues if i.form == fs.FORM_L7_DUPLICATE_CODE]
        assert len(dup) == 1 and dup[0].index == 1 and dup[0].severity == "warning"

    def test_l8_schema_version_via_document(self):
        t = fs.validate_document({"_schema_version": "0", "funds": [_clean_row()]})
        assert t.issues[0].form == fs.FORM_L8_SCHEMA_VERSION and t.issues[0].index == -1
        assert t.extra["schema_version"] == "0" and t.ok

    def test_l9_document_broken_is_blocking(self):
        for payload in ([1], "x", None, {"funds": 42}):
            t = fs.validate_document(payload)
            assert not t.ok and t.status == "list_invalid"
            assert t.issues[0].form == fs.FORM_L9_DOCUMENT_BROKEN and t.blocking_issues()
        t = fs.validate_rows([], status="decode_error")
        assert t.status == "decode_error" and t.issues[0].field == "document" and not t.ok

    def test_l10_entry_shape(self):
        t = self._one(_clean_row(history=["bad", {"type": "x", "date": 20260105, "shares": "1"},
                                          {"type": "buy", "date": "20260105", "shares": "1"}]))
        fields = {i.field: (i.severity, i.form) for i in t.issues}
        assert fields["history[0]"] == ("error", fs.FORM_L10_ENTRY_SHAPE)
        assert fields["history[1].type"] == ("error", fs.FORM_L10_ENTRY_SHAPE)
        assert fields["history[1].date"] == ("info", fs.FORM_L10_ENTRY_SHAPE)     # 遗留八位 int 可解析(P2-3)
        assert fields["history[2].date"] == ("info", fs.FORM_L10_ENTRY_SHAPE)     # 遗留 YYYYMMDD 串可解析
        assert len(t.valid[0].history) == 2                                       # 非 dict 条目不进视图
        for bad in (True, 20261301, 123, "2026/01/05"):
            t2 = self._one(_clean_row(history=[{"type": "buy", "date": bad, "shares": "1"}]))
            assert any(i.field == "history[0].date" and i.severity == "error" for i in t2.issues), bad
        # 新写入自检同一契约:遗留 int 日期不拒(info),非法日期拒
        fs.checked(fs.HistoryRow, {"type": "buy", "date": 20260105, "shares": "1"})

    def test_l11_dca_shape(self):
        t = self._one(_clean_row(dca={"amount": "0.001", "freq": "monthly", "day": 40}))
        paths = {i.field for i in t.issues if i.form == fs.FORM_L11_DCA_SHAPE}
        assert paths == {"dca.amount", "dca.day"}
        t2 = self._one(_clean_row(dca="x"))
        assert any(i.field == "dca" and i.form == fs.FORM_L11_DCA_SHAPE for i in t2.issues)
        t3 = self._one(_clean_row(dca={"amount": 500, "freq": "weekly", "day": 3}))
        assert not [i for i in t3.issues if i.form == fs.FORM_L11_DCA_SHAPE]

    def test_dca_prev_segments(self):
        """v1.15.5:改定投计划时留下的旧计划段纳入校验,判据与对账脚本读它时一致。"""
        good = [{"amount": "500.00", "freq": "weekly", "day": 3, "until": "2026-10-09"}, {"until": "2026-10-20"}]
        assert not [i for i in self._one(_clean_row(dca_prev=good)).issues if i.form == fs.FORM_L11_DCA_SHAPE]
        assert not [i for i in self._one(_clean_row(dca_prev=None)).issues if i.field.startswith("dca_prev")]
        bad = [{"amount": "0.001", "freq": "monthly", "day": 40, "until": "2026-10-09"}, "x",
               {"until": "2026/10/10"}, {"until": "2026-10-01"}, {"freq": "yearly", "until": "2026-11-01"}]
        t = self._one(_clean_row(dca_prev=bad))
        issues = {i.field: (i.severity, i.form) for i in t.issues if i.field.startswith("dca_prev")}
        assert issues == {
            "dca_prev[0].amount": ("error", fs.FORM_L11_DCA_SHAPE), "dca_prev[0].day": ("error", fs.FORM_L11_DCA_SHAPE),
            "dca_prev[1]": ("error", fs.FORM_L11_DCA_SHAPE), "dca_prev[2].until": ("error", fs.FORM_L11_DCA_SHAPE),
            "dca_prev[3].until": ("error", fs.FORM_L11_DCA_SHAPE), "dca_prev[4].amount": ("error", fs.FORM_L11_DCA_SHAPE),
            "dca_prev[4].freq": ("error", fs.FORM_L11_DCA_SHAPE),
        }
        t2 = self._one(_clean_row(dca_prev={"until": "2026-10-09"}))
        assert any(i.field == "dca_prev" and i.severity == "error" for i in t2.issues)
        blob = json.dumps([i._asdict() for i in t.issues], ensure_ascii=False)
        assert "0.001" not in blob and "2026/10/10" not in blob, "问题清单不带原始值"

    def test_history_applied_date(self):
        """v1.15.5:顺延成交流水的原定成交日纳入校验(与 date 同一套日期规则);新写入自检同一契约。"""
        row = {"type": "buy", "date": "2026-10-08", "shares": "1", "applied_date": "2026-10-06"}
        assert not [i for i in self._one(_clean_row(history=[row])).issues if i.field.startswith("history[0].applied")]
        t = self._one(_clean_row(history=[dict(row, applied_date="2026/10/06")]))
        assert any(i.field == "history[0].applied_date" and i.severity == "error" for i in t.issues)
        fs.checked(fs.HistoryRow, row)
        with pytest.raises(fs.SchemaWriteError):
            fs.checked(fs.HistoryRow, dict(row, applied_date="坏日期"))

    def test_l12_created_missing_is_info(self):
        row = _clean_row()
        del row["created"]
        t = self._one(row)
        assert [i for i in t.issues if i.form == fs.FORM_L12_CREATED_MISSING][0].severity == "info"

    def test_issue_carries_no_raw_values(self):
        t = fs.validate_rows(DIRTY)
        blob = json.dumps([i._asdict() for i in t.issues], ensure_ascii=False)
        for secret in ("易方达蓝筹", "坏值", "1.2345", "sh000300", "dup spaced", "no code"):
            assert secret not in blob

    def test_clean_corpus_has_no_issues(self):
        t = fs.validate_rows([_clean_row(), _clean_row(code="009860", name="银行ETF联接",
                                                        dca={"amount": 100, "freq": "daily"})])
        assert t.issues == [] and t.ok and t.verdicts == ["ok", "ok"]


# ── 3. 摘要 / 阻断 ─────────────────────────────────────────────────────────

class TestSummary:
    def test_blocking_is_document_or_row_level_only(self):
        t = fs.validate_rows(DIRTY)
        assert [i.index for i in t.blocking_issues()] == [2, 3, 5]
        s = t.summary()
        assert s["by_verdict"] == {"ok": 2, "repaired": 1, "quarantined": 3}
        assert s["blocking"] == 3 and s["rows"] == 6 and s["status"] == "ok"
        assert s["by_field"]["history"] == 1 and s["by_field"]["history.type"] == 1    # 去下标聚合
        assert set(s["by_form"]) == set(fs.FORMS)
        assert not t.ok


# ── 4. checked():新写入形状自检 ───────────────────────────────────────────

class TestChecked:
    def test_canonical_constructors_pass_unchanged(self):
        row = {"code": "005827", "name": "x", "shares": Decimal("0.00"), "cost": Decimal("0.0000"), "created": "2026-09-16"}
        assert fs.checked(fs.FundRow, row) is row
        hist = {"type": "buy", "date": "2026-09-16", "shares": Decimal("10.00"), "nav": Decimal("1.2000"), "fee_rate": Decimal("0.0008")}
        assert fs.checked(fs.HistoryRow, hist) is hist
        sell = {"type": "sell", "date": "2026-09-16", "shares": Decimal("1"), "nav": Decimal("1.1"), "pnl": Decimal("0.1"), "fee_rate": Decimal("0")}
        assert fs.checked(fs.HistoryRow, sell) is sell
        ps = {"sell_shares": Decimal("1"), "old_shares": Decimal("10"), "old_cost": Decimal("1.2"), "sell_date": "2026-09-16",
              "submitted_at": "2026-09-16T10:00:00", "is_clear": False, "fee_rate": Decimal("0"), "cutoff_mode": None}
        assert fs.checked(fs.PendingSell, ps) is ps
        pb = {"buy_amount": Decimal("1000.00"), "fee_rate": Decimal("0"), "buy_date": "2026-09-16",
              "submitted_at": "2026-09-16T10:00:00", "retry_count": 0, "last_error": None, "src": "dca_prediction"}
        assert fs.checked(fs.PendingBuy, pb) is pb

    @pytest.mark.parametrize("model, payload, path", [
        (fs.HistoryRow, {"type": "buy", "date": "bad", "shares": "1"}, "date"),
        (fs.HistoryRow, {"type": "swap", "date": "2026-01-01", "shares": "1"}, "type"),
        (fs.PendingBuy, {"buy_amount": "0", "buy_date": "2026-01-01"}, "buy_amount"),
        (fs.PendingSell, {"sell_shares": "x", "sell_date": "2026-01-01"}, "sell_shares"),
        (fs.FundRow, {"code": "005827", "name": "x", "shares": "NaN", "cost": "1"}, "shares"),
    ])
    def test_malformed_raises_with_path_only(self, model, payload, path):
        with pytest.raises(fs.SchemaWriteError) as ei:
            fs.checked(model, payload, what="t")
        assert path in str(ei.value) and "2026" not in str(ei.value) and "005827" not in str(ei.value)
        with pytest.raises(fs.SchemaWriteError):
            fs.checked(model, "not a dict")


# ── 5. 接线:load_funds_table_at / UserStore.load_funds_table ──────────────

@pytest.fixture
def tmp_store(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "FUNDS_FILE", tmp_path / "funds.json")
    monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "quant_engine_cache.json")
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    store = UserStore("tester")
    store.ensure_dirs()
    return store


def _write(store, rows):
    store.funds_file.write_text(json.dumps({"_schema_version": fs.SCHEMA_VERSION, "funds": rows}, ensure_ascii=False,
                                           default=str), encoding="utf-8")


class TestLoadTable:
    def test_table_over_business_loader(self, tmp_store):
        _write(tmp_store, [_clean_row(), "junk", {"code": "", "name": "n"}])
        table = tmp_store.load_funds_table()
        assert isinstance(table.rows, config.FundList)
        assert table.verdicts == ["ok", "quarantined", "quarantined"]
        assert table.rows[0]["shares"] == Decimal("100.00")           # 业务视图已 Decimal 化
        assert [r for r, _snap in table.rows.quarantined_rows] == [table.rows[1], table.rows[2]]
        assert table.status == "ok" and len(table.views) == 1

    def test_broken_document_status_passthrough(self, tmp_store):
        tmp_store.funds_file.write_text("{not json", encoding="utf-8")
        table = tmp_store.load_funds_table()
        assert table.status == "decode_error" and not table.ok and table.rows == []


# ── 6. §3.4 b:隔离行保真断言 ───────────────────────────────────────────────

class TestQuarantinePreservation:
    def test_intact_save_passes_and_keeps_rows_verbatim(self, tmp_store):
        _write(tmp_store, [_clean_row(), "junk", {"code": None, "name": "n", "shares": "坏值"}])
        with tmp_store.lock:
            fl = tmp_store.load_funds()
            assert len(fl.quarantined_rows) == 2
            fl[0]["group"] = "核心仓"                 # 正常写入者只改可寻址行
            tmp_store.save_funds(fl)
        on_disk = json.loads(tmp_store.funds_file.read_text(encoding="utf-8"))["funds"]
        assert on_disk[1] == "junk" and on_disk[2] == {"code": None, "name": "n", "shares": "坏值"}
        assert on_disk[0]["group"] == "核心仓"

    def test_dropping_quarantined_row_is_refused_before_touching_disk(self, tmp_store):
        _write(tmp_store, [_clean_row(), "junk"])
        before = tmp_store.funds_file.read_bytes()
        n0 = config.quarantine_violation_count()
        with tmp_store.lock:
            fl = tmp_store.load_funds()
            trimmed = config.carry_dirty_money_slots(fl, [fl[0]])       # 整表替换但把隔离行弄丢了
            with pytest.raises(config.QuarantineViolationError, match="丢失 1 行"):
                tmp_store.save_funds(trimmed)
        assert tmp_store.funds_file.read_bytes() == before
        assert not tmp_store.funds_file.with_name("funds.json.bak").exists()   # 备份轮转也没发生
        assert config.quarantine_violation_count() == n0 + 1

    def test_mutating_quarantined_row_is_refused(self, tmp_store):
        _write(tmp_store, [_clean_row(), {"code": None, "name": "n"}])
        with tmp_store.lock:
            fl = tmp_store.load_funds()
            fl[1]["name"] = "changed"
            with pytest.raises(config.QuarantineViolationError, match="改动 1 行"):
                tmp_store.save_funds(fl)

    def test_carry_keeps_registry_across_full_table_rebuild(self, tmp_store):
        _write(tmp_store, [_clean_row(), "junk"])
        with tmp_store.lock:
            fl = tmp_store.load_funds()
            rebuilt = config.carry_dirty_money_slots(fl, list(reversed(fl)))   # 只换顺序,隔离行还在
            assert rebuilt.quarantined_rows == fl.quarantined_rows
            tmp_store.save_funds(rebuilt)
        assert json.loads(tmp_store.funds_file.read_text(encoding="utf-8"))["funds"][0] == "junk"

    def test_unchanged_nan_quarantined_row_still_saves(self, tmp_store):
        """Review R1 P2-2:JSON 裸 NaN 行是隔离行;`nan != nan` 曾把未改动的它判成「改动」,阻断所有合法保存。"""
        tmp_store.funds_file.write_text(
            f'{{"_schema_version": "{fs.SCHEMA_VERSION}", "funds": [{{"code": "005827", "name": "A", "shares": "1", "cost": "1", "total_cost": "1"}}, NaN]}}',
            encoding="utf-8")
        with tmp_store.lock:
            fl = tmp_store.load_funds()
            fl[0]["group"] = "g"
            tmp_store.save_funds(fl)                                     # 未改动的 NaN 行不阻断
            fl2 = tmp_store.load_funds()
            fl2[1] = float("nan")                                       # 真实替换(新对象)仍拒存
            with pytest.raises(config.QuarantineViolationError, match="丢失 1 行"):
                tmp_store.save_funds(fl2)
        assert json.loads(tmp_store.funds_file.read_text(encoding="utf-8"))["funds"][0]["group"] == "g"

    def test_in_place_same_text_cross_type_rewrite_is_refused(self, tmp_store):
        """Review R2 P2:无 code 的隔离 dict 行,shares="bad" 加载洗成 DirtyDecimal(0);写入者原地赋 "0" /
        Decimal("0")(文本同为 0)必须拒存,盘上原值 "bad" 不能被永久改写。"""
        tmp_store.funds_file.write_text(
            f'{{"_schema_version": "{fs.SCHEMA_VERSION}", "funds": [{{"code": "005827", "name": "A", "shares": "1", "cost": "1", "total_cost": "1"}},'
            ' {"shares": "bad"}]}', encoding="utf-8")
        before = tmp_store.funds_file.read_bytes()
        for replacement in ("0", Decimal("0"), 0):
            with tmp_store.lock:
                fl = tmp_store.load_funds()
                assert str(fl[1]["shares"]) == "0"                    # 已洗成 DirtyDecimal(0)
                fl[1]["shares"] = replacement
                with pytest.raises(config.QuarantineViolationError, match="改动 1 行"):
                    tmp_store.save_funds(fl)
            assert tmp_store.funds_file.read_bytes() == before, replacement
        # 未改动时(DirtyDecimal 对象原样在位)照常保存,且盘上原值 "bad" 经 R14 还原
        with tmp_store.lock:
            fl = tmp_store.load_funds()
            fl[0]["group"] = "g"
            tmp_store.save_funds(fl)
        on_disk = json.loads(tmp_store.funds_file.read_text(encoding="utf-8"))["funds"]
        assert on_disk[1] == {"shares": "bad"} and on_disk[0]["group"] == "g"

    def test_fingerprint_is_type_sensitive_and_nan_stable(self):
        fp = config._row_fingerprint
        assert fp({"a": "0"}) != fp({"a": Decimal("0")}) != fp({"a": 0}) != fp({"a": 0.0})
        assert fp({"a": True}) != fp({"a": 1})
        assert fp(float("nan")) == fp(float("nan")) and fp([float("inf")]) == fp([float("inf")])
        assert fp({"k": [1, {"x": None}]}) == fp({"k": [1, {"x": None}]})
        dd = config.DirtyDecimal(0)
        assert fp({"a": dd}) == fp({"a": dd}) and fp({"a": dd}) != fp({"a": config.DirtyDecimal(0)})

    def test_plain_list_writers_are_not_gated(self, tmp_store):
        """恢复链之类的 verbatim 写入者传普通 list(无登记表)→ 原样放行(不猜)。"""
        with tmp_store.lock:
            tmp_store.save_funds([_clean_row()])
        assert json.loads(tmp_store.funds_file.read_text(encoding="utf-8"))["funds"][0]["code"] == "005827"

    def test_reorder_merge_back_keeps_quarantined_rows(self, tmp_store, monkeypatch):

        from web.services import fund_service
        monkeypatch.setattr(fund_service, "invalidate_read_cache", lambda *a, **k: None)
        monkeypatch.setattr(fund_service, "invalidate_today_snapshot", lambda *a, **k: None)
        monkeypatch.setattr(fund_service, "normalize_fund", lambda it, **kw: {"code": it.get("code")})
        _write(tmp_store, [_clean_row(), "junk", _clean_row(code="009860", name="B")])
        r = fund_service.reorder_funds(["009860", "005827"], store=tmp_store)
        assert r["ok"] is True
        on_disk = json.loads(tmp_store.funds_file.read_text(encoding="utf-8"))["funds"]
        assert [x if isinstance(x, str) else x["code"] for x in on_disk] == ["009860", "junk", "005827"]   # merge_back 把隔离行留在原位

    def test_service_maps_violation_to_409(self):
        from fastapi import HTTPException
        from web.services import fund_service
        store = FakeStore([_clean_row()])
        store.save_funds.side_effect = config.QuarantineViolationError("整表写入丢失 1 行")
        with pytest.raises(HTTPException) as ei:
            fund_service._save(store, [])
        assert ei.value.status_code == 409 and "丢失 1 行" in ei.value.detail

    def test_service_maps_incomplete_total_cost_to_409(self):
        from fastapi import HTTPException
        from web.services import fund_service
        store = FakeStore([_clean_row()])
        store.save_funds.side_effect = config.FundsSchemaIncompleteError("缺少 total_cost")
        with pytest.raises(HTTPException) as ei:
            fund_service._save(store, [])
        assert ei.value.status_code == 409 and "缺少 total_cost" in ei.value.detail


# ── 6b. SchemaWriteError 在 HTTP 边界 → 409(final_consistency P3-2)────────────

class TestSchemaWriteErrorHttp:
    def test_maps_to_409_with_path_only(self, monkeypatch):
        from fastapi.testclient import TestClient
        from web.auth import current_user_store, verify_csrf, verify_session
        from web.main import app
        from web.routes import fund_routes

        def boom(payload, store):
            raise fs.SchemaWriteError("新持仓行 不符合磁盘 schema: shares")

        monkeypatch.setattr(fund_routes, "create_fund_entry", boom)
        app.dependency_overrides[verify_session] = lambda: "test-user"
        app.dependency_overrides[current_user_store] = lambda: FakeStore()
        app.dependency_overrides[verify_csrf] = lambda: None
        try:
            r = TestClient(app).post("/api/funds", json={"code": "005827", "name": "x"})
        finally:
            app.dependency_overrides.pop(verify_session, None)
            app.dependency_overrides.pop(current_user_store, None)
            app.dependency_overrides.pop(verify_csrf, None)
        assert r.status_code == 409 and "shares" in r.json()["detail"]


# ── 7. 预检脚本:只出计数 ───────────────────────────────────────────────────

class TestPreflightScript:
    def _run(self, monkeypatch, data_dir, *argv):
        from scripts import preflight_funds_schema as pf
        out = io.StringIO()
        # `--data-dir` 会直接改写 config.DATA_DIR **与 config.FUNDS_FILE** 且不还原:先登记原值,用例结束由 monkeypatch 恢复,
        # 否则同一 xdist 进程里排在后面、按这些路径派生的用例会随机失败(v1.12.47 Gate 前发现 DATA_DIR;
        # v1.13.8:FUNDS_FILE 漏登记 → 之后同 worker 的 test_build_process_real 把泄漏路径交给 builder 子进程做资金锁,
        # 主进程按会话锁路径试锁「未被挡住」,v1.12.58 / v1.13.5 / v1.13.7 三次 Gate 首轮偶发均由此而来)。
        monkeypatch.setattr(config, "DATA_DIR", config.DATA_DIR)
        monkeypatch.setattr(config, "FUNDS_FILE", config.FUNDS_FILE)
        monkeypatch.setattr(config, "CACHE_FILE", config.CACHE_FILE)
        monkeypatch.setattr(sys, "argv", ["preflight", "--data-dir", str(data_dir), *argv])
        monkeypatch.setattr(sys, "stdout", out)
        code = pf.main()
        return code, out.getvalue()

    def test_dirty_users_dir_exits_1_without_leaking_values(self, tmp_path, monkeypatch):
        users = tmp_path / "users"
        (users / "alice").mkdir(parents=True)
        (users / "alice" / "funds.json").write_text(json.dumps({"_schema_version": fs.SCHEMA_VERSION, "funds": DIRTY},
                                                                ensure_ascii=False, default=str), encoding="utf-8")
        (users / "bob").mkdir()
        (users / "bob" / "funds.json").write_text("{broken", encoding="utf-8")
        code, text = self._run(monkeypatch, tmp_path)
        assert code == 1
        assert "user#1" in text and "user#2" in text and "alice" not in text and "bob" not in text
        for secret in ("易方达蓝筹", "坏值", "005827", "dup spaced"):
            assert secret not in text
        assert "quarantined=3" in text and "decode_error" in text and "有阻断项" in text
        code_json, text_json = self._run(monkeypatch, tmp_path, "--json")
        blob = json.loads(text_json)
        assert code_json == 1 and blob["total_blocking"] == 4 and blob["by_form"]["L9_document_broken"] == 1

    def test_clean_dir_exits_0(self, tmp_path, monkeypatch):
        users = tmp_path / "users"
        (users / "u1").mkdir(parents=True)
        (users / "u1" / "funds.json").write_text(json.dumps({"_schema_version": fs.SCHEMA_VERSION, "funds": [_clean_row()]},
                                                             ensure_ascii=False), encoding="utf-8")
        code, text = self._run(monkeypatch, tmp_path, "--legacy")
        assert code == 0 and "★ 无阻断项" in text and re.search(r"legacy\s+status=missing", text)

    def test_no_users_exits_2(self, tmp_path, monkeypatch):
        code, _ = self._run(monkeypatch, tmp_path)
        assert code == 2
