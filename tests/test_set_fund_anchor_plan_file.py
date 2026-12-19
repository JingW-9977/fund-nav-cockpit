"""v1.12.25 换锚计划文件(`--plan-file`):严格解析、与代码内计划同一条守门路径、展示文案随 override 登记。"""
import importlib.util
import json
import logging
import os
from pathlib import Path

import pytest

import core.config as cfg
from core import anchor_overrides

_ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("set_fund_anchor_plan_file", _ROOT / "scripts" / "set_fund_anchor.py")
sfa = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sfa)


def _entry(code="990201", target="sz159997", name="示例电子指数联接C", **over):
    entry = {"code": code, "target": target, "name": name, "old_anchor": "sh000300", "old_desc": "沪深300拟合",
             "quote_names": ["示例电子ETF"], "desc": "中证电子ETF跟踪", "relation": "核证目标ETF"}
    entry.update(over)
    return entry


def _doc(entries=None, **over):
    doc = {"schema_version": 1, "plan": "default-batch2-test", "old_kind": ["BASIC", "default"],
           "any_watchlist_account": True,
           "entries": entries if entries is not None else [
               _entry(),
               _entry("001630", "sz159998", "示例计算机指数联接C", quote_names=["示例计算机ETF"],
                      desc="中证计算机主题ETF跟踪"),
           ]}
    doc.update(over)
    return doc


def _setup(monkeypatch, tmp_path, doc):
    """数据目录同 test_set_fund_anchor_verified_plan 的 `_fixture`:已有一条 override、自动锚空、分片为默认锚旧签名、
    admin 零份额自选行;计划文件写到 tmp_path/plan.json(doc 为 str 时原样写入)。"""
    monkeypatch.setattr(cfg, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(cfg, "CACHE_FILE", str(tmp_path / "quant_engine_cache.json"))
    monkeypatch.setattr(sfa.anchor_resolver, "_CACHE_FILE", tmp_path / "anchor_resolve_cache.json")
    monkeypatch.setattr(sfa, "_verify_target_quotes", lambda plan, log, **kw: None)
    override = tmp_path / "anchor_overrides.json"
    override.write_text(json.dumps({"_schema_version": "1.0", "overrides": {"023918": {"anchor": "sz159201"}}}),
                        encoding="utf-8")
    (tmp_path / "anchor_resolve_cache.json").write_text("{}", encoding="utf-8")
    entries = tmp_path / "quant_cache" / "entries"
    entries.mkdir(parents=True)
    (entries.parent / "_manifest.json").write_text(json.dumps({
        "layout": 6, "entry_schema": "5.1", "tombstones": {},
    }), encoding="utf-8")
    admin = tmp_path / "users" / "admin"
    admin.mkdir(parents=True)
    rows = doc.get("entries") if isinstance(doc, dict) else None
    funds = []
    for entry in rows if isinstance(rows, list) else []:
        if not isinstance(entry, dict) or not isinstance(entry.get("code"), str):
            continue
        funds.append({"code": entry["code"], "name": entry.get("name"), "shares": "0", "cost": "0"})
        (entries / f"{entry['code']}.json").write_text(json.dumps({"version": 7, "entry": {"strategy": {
            "algo_id": "BASIC", "anchor": entry.get("old_anchor"), "anchor_source": "default",
            "desc": entry.get("old_desc"),
        }}}, ensure_ascii=False), encoding="utf-8")
    (admin / "funds.json").write_text(json.dumps({"_schema_version": "1.1", "funds": funds}, ensure_ascii=False),
                                      encoding="utf-8")
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(doc if isinstance(doc, str) else json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    return override, plan_path


def _snapshot(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_synthetic_plan_round_trip(tmp_path):
    path = tmp_path / "example.json"
    data = _doc()
    path.write_text(json.dumps(data), encoding="utf-8")
    name, plan, options, descs, relations, tickers, digest = sfa.load_plan_file(path)
    assert name == data["plan"] and len(digest) == 64
    assert set(plan) == {item["code"] for item in data["entries"]}
    assert all(descs.values()) and all(relations.values())


def test_bj_target_passes_anchor_check_and_quote_guard(monkeypatch, tmp_path):
    """v1.13.6:北交所指数码 bj899050 可作计划目标锚;行情守门按去前缀原码核 ticker、按实名核 quote_names。"""
    from tests.test_iopv_parse import LINES
    assert sfa._valid_anchor("bj899050")
    entry = _entry("017513", "bj899050", "广发北证50成份指数C", quote_names=["北证50"], desc="北证50拟合",
                   relation="同指数(跟踪指数本身)")
    path = tmp_path / "bj.json"
    path.write_text(json.dumps(_doc(entries=[entry]), ensure_ascii=False), encoding="utf-8")
    _name, plan, _options, descs, *_rest = sfa.load_plan_file(path)
    assert plan["017513"][0] == "bj899050" and descs == {"017513": "北证50拟合"}

    class Response:
        encoding = None
        text = LINES["bj899050"]

        def raise_for_status(self):
            return None

    seen = []
    monkeypatch.setattr(sfa.FETCHER.session, "get", lambda url, **kw: seen.append(url) or Response())
    sfa._verify_target_quotes(plan, logging.getLogger("test"))
    assert seen == ["https://qt.gtimg.cn/q=bj899050"]
    drifted = {"017513": ("bj899050", "x", "sh000300", "沪深300拟合", ("北证专精特新",))}
    with pytest.raises(ValueError, match="行情实名漂移"):
        sfa._verify_target_quotes(drifted, logging.getLogger("test"))


def test_plan_file_dry_run_is_read_only(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path, _doc())
    before = _snapshot(tmp_path)
    assert sfa.main(["--plan-file", str(tmp_path / "plan.json")]) == 0
    assert _snapshot(tmp_path) == before


def test_plan_file_execute_registers_desc_backs_up_and_is_idempotent(monkeypatch, tmp_path):
    _override, plan_path = _setup(monkeypatch, tmp_path, _doc())
    assert sfa.main(["--plan-file", str(plan_path), "--execute"]) == 0
    written = anchor_overrides.load_overrides()
    assert written["023918"] == {"anchor": "sz159201"}
    assert written["990201"] == {"anchor": "sz159997", "desc": "中证电子ETF跟踪"}
    assert written["001630"] == {"anchor": "sz159998", "desc": "中证计算机主题ETF跟踪"}
    backups = list(tmp_path.rglob("*.verified-anchor-bak-*"))
    assert len(backups) == 3 and all(p.stat().st_mode & 0o777 == 0o600 for p in backups)
    assert sfa.main(["--plan-file", str(plan_path), "--execute"]) == 0
    assert list(tmp_path.rglob("*.verified-anchor-bak-*")) == backups


def test_plan_file_entry_without_desc_registers_anchor_only(monkeypatch, tmp_path):
    entry = _entry()
    del entry["desc"]
    _override, plan_path = _setup(monkeypatch, tmp_path, _doc(entries=[entry]))
    assert sfa.main(["--plan-file", str(plan_path), "--execute"]) == 0
    assert anchor_overrides.load_overrides()["990201"] == {"anchor": "sz159997"}


_TICKER_A = _entry(target="usXOP", quote_tickers=["XOP.N"], desc="标普油气上游ETF代理")
_TICKER_B = _entry("001630", "usXOP", "示例计算机指数联接C", quote_tickers=["XOP.AM"], desc="标普油气上游ETF代理")


@pytest.mark.parametrize("doc", [
    "{", "[]", "[" * 200000 + "]" * 200000,
    _doc(extra=1), _doc(schema_version=2), _doc(schema_version=True), _doc(plan="Bad Name"), _doc(entries=[]),
    _doc(entries=[_entry(), _entry()]),
    _doc(entries=[_entry(code="1618")]),
    _doc(entries=[{k: v for k, v in _entry().items() if k != "quote_names"}]),
    _doc(entries=[_entry(extra="x")]),
    _doc(entries=[_entry(target="sz15999")]),
    _doc(entries=[_entry(old_anchor="bogus")]),
    _doc(entries=[_entry(name=" ")]),
    _doc(entries=[_entry(quote_names=[])]),
    _doc(entries=[_entry(desc="sz159997 拟合")]),
    _doc(entries=[_entry(desc="159997跟踪")]),
    _doc(entries=[_entry(target="bj899050", quote_names=["北证50"], desc="北证50(899050)拟合")]),   # v1.13.6 bj 同样不许直显
    _doc(entries=[_entry(target="bj89905", quote_names=["北证50"], desc="北证50拟合")]),
    _doc(entries=[_entry(desc="长" * 41)]),
    _doc(entries=[_entry(desc="中证\n电子")]),
    _doc(entries=[_entry(desc=" 中证电子ETF跟踪")]),
    _doc(old_kind=["BASIC"]),
    _doc(any_watchlist_account="yes"),
    _doc(entries=[_TICKER_A, _TICKER_B]),
    _doc(replace_auto="yes"),
    _doc(replace_auto=True),                                    # old_kind 来源 default 不可能是自动锚
    _doc(replace_auto=True, old_kind=["INDEX", "keyword"]),
], ids=lambda d: (d if isinstance(d, str) else json.dumps(d, ensure_ascii=False))[:60])
def test_invalid_plan_file_is_rejected_before_any_write(monkeypatch, tmp_path, doc):
    override, plan_path = _setup(monkeypatch, tmp_path, doc)
    before = override.read_bytes()
    assert sfa.main(["--plan-file", str(plan_path), "--execute"]) == 1
    assert override.read_bytes() == before
    assert not list(tmp_path.rglob("*.verified-anchor-bak-*"))


def test_mutual_share_is_refused_with_a_pointer_to_the_page(monkeypatch, tmp_path, caplog):
    """互认份额的登记要带对冲方式、撤销另有标记：脚本明说不支持，不落到「旧 strategy 偏离」上。"""
    doc = _doc(entries=[_entry(), _entry("968998", "usNDX", "示例环球人民币对冲", old_anchor="", old_desc="无",
                                         quote_names=["示例指数"], desc="示例参照")])
    override, plan_path = _setup(monkeypatch, tmp_path, doc)
    before = _snapshot(tmp_path)
    with caplog.at_level(logging.ERROR):
        assert sfa.main(["--plan-file", str(plan_path), "--execute"]) == 1
    assert "968998 是香港互认份额" in caplog.text and "页面" in caplog.text
    # 同一份计划里的普通基金也不写：整份拒绝。
    assert _snapshot(tmp_path) == before
    with pytest.raises(sfa.PlanFileError, match="互认份额"):
        sfa.load_plan_file(plan_path)


def test_symlink_or_missing_plan_file_is_rejected(monkeypatch, tmp_path):
    override, plan_path = _setup(monkeypatch, tmp_path, _doc())
    link = tmp_path / "link.json"
    os.symlink(plan_path, link)
    before = override.read_bytes()
    assert sfa.main(["--plan-file", str(link), "--execute"]) == 1
    assert sfa.main(["--plan-file", str(tmp_path / "absent.json"), "--execute"]) == 1
    assert override.read_bytes() == before


def test_plan_and_plan_file_are_mutually_exclusive(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path, _doc())
    with pytest.raises(SystemExit) as exc:
        sfa.main(["--plan", "not-a-public-plan", "--plan-file", str(tmp_path / "plan.json")])
    assert exc.value.code == 2


def test_plan_file_rejects_force(monkeypatch, tmp_path):
    override, plan_path = _setup(monkeypatch, tmp_path, _doc())
    before = override.read_bytes()
    assert sfa.main(["--plan-file", str(plan_path), "--execute", "--force"]) == 1
    assert override.read_bytes() == before


def test_plan_file_still_runs_the_full_guard(monkeypatch, tmp_path):
    """守门不因计划来自文件而放宽:任一账户非零持仓即整批拒绝。"""
    override, plan_path = _setup(monkeypatch, tmp_path, _doc())
    other = tmp_path / "users" / "demo_user"
    other.mkdir()
    (other / "funds.json").write_text(json.dumps({"_schema_version": "1.1", "funds": [
        {"code": "990201", "name": "示例电子指数联接C", "shares": "5", "cost": "1"},
    ]}, ensure_ascii=False), encoding="utf-8")
    before = override.read_bytes()
    assert sfa.main(["--plan-file", str(plan_path), "--execute"]) == 1
    assert override.read_bytes() == before
    assert not list(tmp_path.rglob("*.verified-anchor-bak-*"))


def test_plan_file_without_options_keeps_default_guard(monkeypatch, tmp_path):
    """缺 old_kind / any_watchlist_account 时沿用通用默认(INDEX/keyword、唯一 admin 行):默认锚旧签名被拒。"""
    doc = _doc()
    del doc["old_kind"]
    del doc["any_watchlist_account"]
    override, plan_path = _setup(monkeypatch, tmp_path, doc)
    before = override.read_bytes()
    assert sfa.main(["--plan-file", str(plan_path), "--execute"]) == 1
    assert override.read_bytes() == before


def test_quote_guard_uses_plan_file_ticker_override(monkeypatch):
    def response(ticker):
        class Response:
            encoding = None
            text = ('v_usXOP="200~油气开采ETF-SPDR~' + ticker + '~120.5~x~x~110585~'
                    + '~'.join(["x"] * 30) + '";')

            def raise_for_status(self):
                return None
        return Response()

    plan = {"990201": ("usXOP", "x", "sh000300", "沪深300拟合", ("油气开采ETF-SPDR",))}
    log = logging.getLogger("test")
    monkeypatch.setattr(sfa.FETCHER.session, "get", lambda *a, **k: response("XOP.N"))
    sfa._verify_target_quotes(plan, log, tickers={"usXOP": ("XOP.N",)})
    with pytest.raises(ValueError, match="无可用正价格"):
        sfa._verify_target_quotes(plan, log)   # 默认口径只认 XOP / XOP.AM


def test_plan_file_tickers_reach_quote_guard(monkeypatch, tmp_path):
    """计划文件的 quote_tickers 经 runner 传到行情守门(不止 load_plan_file 解析得出)。"""
    _override, plan_path = _setup(monkeypatch, tmp_path, _doc(entries=[_entry(quote_tickers=["159997"])]))
    seen = {}
    monkeypatch.setattr(sfa, "_verify_target_quotes", lambda plan, log, **kw: seen.update(kw))
    assert sfa.main(["--plan-file", str(plan_path)]) == 0
    assert seen == {"tickers": {"sz159997": ("159997",)}}


@pytest.mark.parametrize("path", ["", "   "])
def test_empty_plan_file_path_never_falls_back_to_legacy(monkeypatch, tmp_path, path):
    """空路径不能按假值回落 legacy 历史六码(v1.12.25 Review P1):夹具基线可写，回落即真写。"""
    _setup(monkeypatch, tmp_path, _doc())
    before = _snapshot(tmp_path)
    assert sfa.main(["--plan-file", path, "--execute"]) == 1
    assert _snapshot(tmp_path) == before
    with pytest.raises(SystemExit) as exc:
        sfa.main(["--plan", "not-a-public-plan", "--plan-file", path])
    assert exc.value.code == 2


@pytest.mark.parametrize("existing, rc", [
    ({"anchor": "sz159997"}, 1),                                # 同锚但缺文案:漂移
    ({"anchor": "sz159997", "desc": "旧文案"}, 1),               # 同锚文案不一致:漂移
    ({"anchor": "sz159997", "desc": "中证电子ETF跟踪"}, 0),      # 同锚同文案:已完成，跳过
])
def test_same_anchor_override_requires_matching_desc(monkeypatch, tmp_path, existing, rc):
    """计划带文案时，同锚已登记也要文案一致才算完成(v1.12.25 Review P2);两种结果都不改盘、不备份。"""
    override, plan_path = _setup(monkeypatch, tmp_path, _doc(entries=[_entry()]))
    raw = json.loads(override.read_text())
    raw["overrides"]["990201"] = existing
    override.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    before = override.read_bytes()
    assert sfa.main(["--plan-file", str(plan_path), "--execute"]) == rc
    assert override.read_bytes() == before
    assert not list(tmp_path.rglob("*.verified-anchor-bak-*"))


def test_same_anchor_without_plan_desc_still_skips(monkeypatch, tmp_path):
    """计划不带文案时维持原语义:同锚已登记即跳过，不比对文案。"""
    entry = _entry()
    del entry["desc"]
    override, plan_path = _setup(monkeypatch, tmp_path, _doc(entries=[entry]))
    raw = json.loads(override.read_text())
    raw["overrides"]["990201"] = {"anchor": "sz159997", "desc": "任意旧文案"}
    override.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    before = override.read_bytes()
    assert sfa.main(["--plan-file", str(plan_path), "--execute"]) == 0
    assert override.read_bytes() == before


# ── replace_auto(v1.12.27):专换解析错或不对口的自动锚 ─────────────────────────────────────────
def _auto_doc(source="f10", **over):
    return _doc(entries=[_entry("021178", "sh560350", "摩根中证A50ETF发起式联接C", old_anchor="sh000510",
                                old_desc="中证A50指数跟踪", quote_names=["中证A50ETF摩根"], desc="中证A50ETF跟踪")],
                old_kind=["INDEX", source], replace_auto=True, **over)


def _seed_auto(tmp_path, code="021178", strategy_source="f10", auto=None):
    """分片旧策略改成 INDEX/自动来源，并写自动锚缓存条目(None 表示不写该码)。"""
    entry = tmp_path / "quant_cache" / "entries" / f"{code}.json"
    entry.write_text(json.dumps({"version": 7, "entry": {"strategy": {
        "algo_id": "INDEX", "anchor": "sh000510", "anchor_source": strategy_source, "desc": "中证A50指数跟踪",
    }}}, ensure_ascii=False), encoding="utf-8")
    cache = {} if auto is None else {code: auto}
    (tmp_path / "anchor_resolve_cache.json").write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")


@pytest.mark.parametrize("source", ["f10", "f10_benchmark"])
def test_replace_auto_execute_registers_override_and_keeps_auto_cache(monkeypatch, tmp_path, source):
    """自动锚与计划旧锚 / 来源一致时写 override(带文案);自动锚缓存原样保留，monitor 由 override 优先生效。"""
    _override, plan_path = _setup(monkeypatch, tmp_path, _auto_doc(source))
    _seed_auto(tmp_path, strategy_source=source, auto={"anchor": "sh000510", "anchor_source": source,
                                                       "desc": "中证A50指数跟踪", "tracking": "中证A50指数"})
    name, _plan, options, *_rest = sfa.load_plan_file(plan_path)
    assert options == {"old_kind": ("INDEX", source), "any_watchlist_account": True, "replace_auto": True}
    auto_before = (tmp_path / "anchor_resolve_cache.json").read_bytes()
    assert sfa.main(["--plan-file", str(plan_path)]) == 0           # dry-run 只读
    assert "021178" not in anchor_overrides.load_overrides()
    assert sfa.main(["--plan-file", str(plan_path), "--execute"]) == 0
    assert anchor_overrides.load_overrides()["021178"] == {"anchor": "sh560350", "desc": "中证A50ETF跟踪"}
    assert (tmp_path / "anchor_resolve_cache.json").read_bytes() == auto_before
    assert sfa.main(["--plan-file", str(plan_path), "--execute"]) == 0   # 同锚同文案:幂等跳过


def test_replace_auto_legacy_entry_without_source_counts_as_f10(monkeypatch, tmp_path):
    """与 resolver 同口径:老 schema 条目缺 anchor_source 按 f10。"""
    _override, plan_path = _setup(monkeypatch, tmp_path, _auto_doc("f10"))
    _seed_auto(tmp_path, auto={"anchor": "sh000510"})
    assert sfa.main(["--plan-file", str(plan_path), "--execute"]) == 0
    assert anchor_overrides.load_overrides()["021178"]["anchor"] == "sh560350"


@pytest.mark.parametrize("auto", [
    None,                                                          # 无自动锚条目
    {"anchor": None, "anchor_source": None},                       # 解析 miss
    {"anchor": "sh000016", "anchor_source": "f10"},                # 自动锚已漂到别的码
    {"anchor": "sh000510", "anchor_source": "f10_benchmark"},      # 来源与 old_kind 不符
    {"anchor": "sh000510", "anchor_source": {"x": 1}},             # 脏来源不可哈希也不能崩
    ["sh000510"],                                                  # 条目结构异常
], ids=["absent", "miss", "drift", "source", "dirty-source", "non-dict"])
def test_replace_auto_drift_rejects_whole_plan_before_write(monkeypatch, tmp_path, auto):
    override, plan_path = _setup(monkeypatch, tmp_path, _auto_doc("f10"))
    _seed_auto(tmp_path, auto=auto)
    before = override.read_bytes()
    assert sfa.main(["--plan-file", str(plan_path), "--execute"]) == 1
    assert override.read_bytes() == before
    assert not list(tmp_path.rglob("*.verified-anchor-bak-*"))


@pytest.mark.parametrize("flag", [None, False], ids=["absent", "false"])
def test_without_replace_auto_existing_auto_anchor_is_still_refused(monkeypatch, tmp_path, flag):
    """缺省 / 显式 false 仍拒绝覆盖一切自动锚(行为不变)。"""
    doc = _auto_doc("f10")
    if flag is None:
        del doc["replace_auto"]
    else:
        doc["replace_auto"] = flag
    override, plan_path = _setup(monkeypatch, tmp_path, doc)
    _seed_auto(tmp_path, auto={"anchor": "sh000510", "anchor_source": "f10"})
    before = override.read_bytes()
    assert sfa.main(["--plan-file", str(plan_path), "--execute"]) == 1
    assert override.read_bytes() == before


def test_replace_auto_still_checks_old_strategy_signature(monkeypatch, tmp_path):
    """自动锚一致但分片旧策略来源已变(如已被手动改过)仍整批拒绝。"""
    override, plan_path = _setup(monkeypatch, tmp_path, _auto_doc("f10"))
    _seed_auto(tmp_path, strategy_source="manual", auto={"anchor": "sh000510", "anchor_source": "f10"})
    before = override.read_bytes()
    assert sfa.main(["--plan-file", str(plan_path), "--execute"]) == 1
    assert override.read_bytes() == before


def test_replace_auto_same_anchor_registers_desc_only_override(monkeypatch, tmp_path):
    """v1.12.28 015001:目标锚等于旧锚(回测证明误解析恰好落在更优宽基),只为纠正误写文案登记同锚 override;
    monitor 走同锚 provenance 升级，不清误差样本。"""
    doc = _doc(entries=[_entry("015001", "sh000300", "工银物流产业股票C", old_anchor="sh000300",
                               old_desc="沪深300运输指数跟踪", quote_names=["沪深300"], desc="沪深300拟合")],
               old_kind=["BASIC", "f10_benchmark"], replace_auto=True)
    _override, plan_path = _setup(monkeypatch, tmp_path, doc)
    (tmp_path / "quant_cache" / "entries" / "015001.json").write_text(json.dumps({"version": 7, "entry": {"strategy": {
        "algo_id": "BASIC", "anchor": "sh000300", "anchor_source": "f10_benchmark", "desc": "沪深300运输指数跟踪",
    }}}, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "anchor_resolve_cache.json").write_text(json.dumps(
        {"015001": {"anchor": "sh000300", "anchor_source": "f10_benchmark"}}), encoding="utf-8")
    assert sfa.main(["--plan-file", str(plan_path), "--execute"]) == 0
    assert anchor_overrides.load_overrides()["015001"] == {"anchor": "sh000300", "desc": "沪深300拟合"}


# ── replace_override / admin_sample_holdings(v1.13.2):换已登记手动锚、admin 样本持仓 ─────────────────
_RO_OLD = {"anchor": "sz159528", "desc": "中证国有企业改革ETF跟踪"}
_SAMPLE_ROW = {"code": "012873", "name": "易方达中证国企改革(LOF)C", "shares": "13998.32", "cost": "1.4287",
               "total_cost": "20000.00", "created": "2026-10-20"}


def _ro_doc(**over):
    doc = _doc(entries=[_entry("012873", "sz399974", "易方达中证国企改革(LOF)C", old_anchor="sz159528",
                               old_desc="中证国有企业改革ETF跟踪", quote_names=["国企改革"], desc="中证国企改革指数跟踪",
                               relation="同指数(指数本身)")],
               old_kind=["INDEX", "manual"], any_watchlist_account=False, replace_override=True,
               admin_sample_holdings=True)
    doc.update(over)
    return doc


def _seed_manual(tmp_path, override=_RO_OLD, strategy=None, admin_row=None, others=None):
    """012873 已登记手动锚 sz159528(monitor 已迁成 INDEX/manual)、admin 为 2 万样本持仓;others={账户: 行}。"""
    raw = json.loads((tmp_path / "anchor_overrides.json").read_text())
    if override is not None:
        raw["overrides"]["012873"] = override
    (tmp_path / "anchor_overrides.json").write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "quant_cache" / "entries" / "012873.json").write_text(json.dumps({"version": 7, "entry": {
        "strategy": strategy or {"algo_id": "INDEX", "anchor": "sz159528", "desc": "中证国有企业改革ETF跟踪",
                                 "anchor_source": "manual"}}}, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "users" / "admin" / "funds.json").write_text(json.dumps(
        {"_schema_version": "1.1", "funds": [admin_row or dict(_SAMPLE_ROW)]}, ensure_ascii=False), encoding="utf-8")
    for account, row in (others or {}).items():
        (tmp_path / "users" / account).mkdir()
        (tmp_path / "users" / account / "funds.json").write_text(json.dumps(
            {"_schema_version": "1.1", "funds": [row]}, ensure_ascii=False), encoding="utf-8")


def _assert_refused(tmp_path, plan_path):
    override = tmp_path / "anchor_overrides.json"
    before = override.read_bytes()
    assert sfa.main(["--plan-file", str(plan_path), "--execute"]) == 1
    assert override.read_bytes() == before
    assert not list(tmp_path.rglob("*.verified-anchor-bak-*"))


def test_replace_override_on_admin_sample_holding_dry_run_execute_and_idempotent(monkeypatch, tmp_path):
    _override, plan_path = _setup(monkeypatch, tmp_path, _ro_doc())
    _seed_manual(tmp_path)
    _name, _plan, options, *_rest = sfa.load_plan_file(plan_path)
    assert options == {"old_kind": ("INDEX", "manual"), "any_watchlist_account": False,
                       "replace_override": True, "admin_sample_holdings": True}
    before = _snapshot(tmp_path)
    assert sfa.main(["--plan-file", str(plan_path)]) == 0              # dry-run 只读
    assert _snapshot(tmp_path) == before
    assert sfa.main(["--plan-file", str(plan_path), "--execute"]) == 0
    written = anchor_overrides.load_overrides()
    assert written["012873"] == {"anchor": "sz399974", "desc": "中证国企改革指数跟踪"}   # 整条替换，旧文案不残留
    assert written["023918"] == {"anchor": "sz159201"}
    backups = list(tmp_path.rglob("*.verified-anchor-bak-*"))
    assert len(backups) == 2 and all(p.stat().st_mode & 0o777 == 0o600 for p in backups)
    assert sfa.main(["--plan-file", str(plan_path), "--execute"]) == 0   # 已是目标锚同文案:跳过，不再备份
    assert list(tmp_path.rglob("*.verified-anchor-bak-*")) == backups


@pytest.mark.parametrize("override", [
    None,                                                                      # 没有待换的手动锚
    {"anchor": "sz159528"},                                                    # 缺文案
    {"anchor": "sz159528", "desc": "别的文案"},                                 # 文案漂移
    {"anchor": "sh000300", "desc": "中证国有企业改革ETF跟踪"},                  # 锚漂移
    {"anchor": "sz159528", "desc": "中证国有企业改革ETF跟踪", "restore_auto": True},   # 恢复自动哨兵不是手动锚
    {"anchor": "sz159528", "desc": "中证国有企业改革ETF跟踪", "note": "x"},     # 多余键
    {"anchor": "sz399974", "desc": "旧文案"},                                   # 已是目标锚但文案不符
    {"anchor": "sz399974", "desc": "中证国企改革指数跟踪", "promoted_at": "x"},  # 目标锚同文案但带多余键(R1 P2)
], ids=["absent", "no-desc", "desc-drift", "anchor-drift", "restore-auto", "extra-key", "target-desc-drift",
        "target-extra-key"])
def test_replace_override_drift_rejects_before_write(monkeypatch, tmp_path, override):
    _override, plan_path = _setup(monkeypatch, tmp_path, _ro_doc())
    _seed_manual(tmp_path, override=override)
    _assert_refused(tmp_path, plan_path)


def test_replace_override_requires_migrated_manual_strategy(monkeypatch, tmp_path):
    """override 吻合但 monitor 尚未迁锚(分片仍是旧默认锚)时整批拒绝，不叠加未完成的迁移。"""
    _override, plan_path = _setup(monkeypatch, tmp_path, _ro_doc())
    _seed_manual(tmp_path, strategy={"algo_id": "BASIC", "anchor": "sh000300", "desc": "沪深300拟合",
                                     "anchor_source": "default"})
    _assert_refused(tmp_path, plan_path)


def test_replace_override_still_refuses_existing_auto_anchor(monkeypatch, tmp_path):
    _override, plan_path = _setup(monkeypatch, tmp_path, _ro_doc())
    _seed_manual(tmp_path)
    (tmp_path / "anchor_resolve_cache.json").write_text(json.dumps(
        {"012873": {"anchor": "sz399974", "anchor_source": "f10"}}), encoding="utf-8")
    _assert_refused(tmp_path, plan_path)


@pytest.mark.parametrize("row", [
    {**_SAMPLE_ROW, "pending_buy": [{"amount": "1000"}]},     # 在途
    {**_SAMPLE_ROW, "dca": {"amount": "100"}},                # 定投
    {**_SAMPLE_ROW, "group": "宽基"},                          # 白名单外任何键都不算纯样本
    {**_SAMPLE_ROW, "shares": "-1"},                          # 负额
    {**_SAMPLE_ROW, "cost": "abc"},                           # 非法金额
    {**_SAMPLE_ROW, "name": "易方达中证国企改革(LOF)A"},        # 产品身份
], ids=["pending", "dca", "group", "negative", "invalid", "name"])
def test_admin_sample_holdings_only_accepts_pure_sample_rows(monkeypatch, tmp_path, row):
    _override, plan_path = _setup(monkeypatch, tmp_path, _ro_doc())
    _seed_manual(tmp_path, admin_row=row)
    _assert_refused(tmp_path, plan_path)


@pytest.mark.parametrize("flag", [None, False], ids=["absent", "false"])
def test_without_admin_sample_holdings_nonzero_admin_row_is_still_refused(monkeypatch, tmp_path, flag):
    doc = _ro_doc()
    if flag is None:
        del doc["admin_sample_holdings"]
    else:
        doc["admin_sample_holdings"] = flag
    _override, plan_path = _setup(monkeypatch, tmp_path, doc)
    _seed_manual(tmp_path)
    _assert_refused(tmp_path, plan_path)


@pytest.mark.parametrize("shares, rc", [("5", 1), ("0", 0)], ids=["nonzero", "zero"])
def test_admin_sample_holdings_does_not_relax_other_accounts(monkeypatch, tmp_path, shares, rc):
    """只放行 admin 样本行;其他账户同码行仍须零份额自选。"""
    _override, plan_path = _setup(monkeypatch, tmp_path, _ro_doc(any_watchlist_account=True))
    _seed_manual(tmp_path, others={"demo_user": {"code": "012873", "name": "易方达中证国企改革(LOF)C",
                                             "shares": shares, "cost": "0"}})
    if rc:
        _assert_refused(tmp_path, plan_path)
    else:
        assert sfa.main(["--plan-file", str(plan_path), "--execute"]) == 0
        assert anchor_overrides.load_overrides()["012873"]["anchor"] == "sz399974"


@pytest.mark.parametrize("flag", [None, False], ids=["absent", "false"])
def test_without_replace_override_existing_manual_override_is_still_refused(monkeypatch, tmp_path, flag):
    doc = _ro_doc()
    if flag is None:
        del doc["replace_override"]
    else:
        doc["replace_override"] = flag
    _override, plan_path = _setup(monkeypatch, tmp_path, doc)
    _seed_manual(tmp_path)
    _assert_refused(tmp_path, plan_path)


def _ro_entry(**over):
    return _ro_doc()["entries"][0] | over


@pytest.mark.parametrize("doc", [
    _ro_doc(replace_override="yes"),
    _ro_doc(admin_sample_holdings=1),
    _ro_doc(old_kind=["INDEX", "f10"]),                       # 旧来源不是 manual
    _ro_doc(replace_auto=True),                               # 与 replace_auto 互斥
    _ro_doc(entries=[{k: v for k, v in _ro_entry().items() if k != "desc"}]),   # 须带新文案
    _ro_doc(entries=[_ro_entry(old_anchor="")]),             # 须写旧手动锚
], ids=["ro-type", "sample-type", "ro-source", "ro-with-auto", "ro-no-desc", "ro-no-old"])
def test_invalid_replace_override_plan_file_is_rejected(monkeypatch, tmp_path, doc):
    _override, plan_path = _setup(monkeypatch, tmp_path, doc)
    _seed_manual(tmp_path)
    _assert_refused(tmp_path, plan_path)
    with pytest.raises(sfa.PlanFileError):
        sfa.load_plan_file(plan_path)


@pytest.mark.parametrize("watchlist", [True, False])
def test_generic_plan_preview_has_no_writes(monkeypatch, tmp_path, watchlist):
    doc = _doc(any_watchlist_account=watchlist)
    _, path = _setup(monkeypatch, tmp_path, doc)
    before = _snapshot(tmp_path)
    assert sfa.main(["--plan-file", str(path)]) == 0
    assert _snapshot(tmp_path) == before


def test_plan_refused_if_auto_resolver_has_moved(monkeypatch, tmp_path):
    doc = _doc()
    _, path = _setup(monkeypatch, tmp_path, doc)
    code = doc["entries"][0]["code"]
    (tmp_path / "anchor_resolve_cache.json").write_text(json.dumps({
        code: {"anchor": "bj899050", "anchor_source": "f10", "desc": "北证50成份指数跟踪"}
    }), encoding="utf-8")
    before = _snapshot(tmp_path)
    assert sfa.main(["--plan-file", str(path)]) == 1
    assert _snapshot(tmp_path) == before


_HA_NAME = "示例电子指数联接C"
_HA_ADMIN_SAMPLE = {"code": "990201", "name": _HA_NAME, "shares": "16000.00", "cost": "1.2500",
                    "total_cost": "20000.00", "created": "2026-10-20"}

_HA_REAL_ROW = {"code": "990201", "name": _HA_NAME, "shares": "4037.12", "cost": "1.2345",
                "total_cost": "4983.83", "group": "科技", "dca": {"amount": "100"},
                "trades": [{"type": "buy", "amount": "5000"}]}


def _ha_doc(**over):
    doc = _doc(entries=[_entry()], any_watchlist_account=True, admin_sample_holdings=True,
               holding_accounts=["demo_user"])
    doc.update(over)
    return doc


def _seed_accounts(tmp_path, admin_row=None, others=None):
    """覆盖 _setup 的 admin 零份额行;others={账户: 行}。返回 users/*/funds.json 原字节快照。"""
    (tmp_path / "users" / "admin" / "funds.json").write_text(json.dumps(
        {"_schema_version": "1.1", "funds": [admin_row or dict(_HA_ADMIN_SAMPLE)]}, ensure_ascii=False),
        encoding="utf-8")
    for account, row in (others or {}).items():
        (tmp_path / "users" / account).mkdir(exist_ok=True)
        (tmp_path / "users" / account / "funds.json").write_text(json.dumps(
            {"_schema_version": "1.1", "funds": [row]}, ensure_ascii=False), encoding="utf-8")
    return {p: p.read_bytes() for p in sorted((tmp_path / "users").glob("*/funds.json"))}


def test_holding_accounts_releases_listed_real_holding_and_never_touches_funds(monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="set_fund_anchor")
    _override, plan_path = _setup(monkeypatch, tmp_path, _ha_doc())
    funds_before = _seed_accounts(tmp_path, others={
        "demo_user": dict(_HA_REAL_ROW),
        "peer_demo": {"code": "990201", "name": _HA_NAME, "shares": "0", "cost": "0"},
    })
    _name, _plan, options, *_rest = sfa.load_plan_file(plan_path)
    assert options == {"old_kind": ("BASIC", "default"), "any_watchlist_account": True,
                       "admin_sample_holdings": True, "holding_accounts": ("demo_user",)}
    before = _snapshot(tmp_path)
    assert sfa.main(["--plan-file", str(plan_path)]) == 0                 # dry-run 只读
    assert _snapshot(tmp_path) == before
    assert "990201 demo_user 持仓账户放行：份额 4037.12" in caplog.text        # 日志带账户与份额
    assert "admin/demo_user/peer_demo含持仓账户" in caplog.text
    assert sfa.main(["--plan-file", str(plan_path), "--execute"]) == 0
    assert anchor_overrides.load_overrides()["990201"] == {"anchor": "sz159997", "desc": "中证电子ETF跟踪"}
    assert {p: p.read_bytes() for p in funds_before} == funds_before        # 各账户 funds.json 字节不变
    assert not [p for p in tmp_path.rglob("*.verified-anchor-bak-*") if "users" in p.parts]


def test_holding_accounts_without_admin_sample_allows_zero_admin_row(monkeypatch, tmp_path):
    doc = _ha_doc()
    del doc["admin_sample_holdings"]
    _override, plan_path = _setup(monkeypatch, tmp_path, doc)
    funds_before = _seed_accounts(tmp_path, admin_row={"code": "990201", "name": _HA_NAME, "shares": "0", "cost": "0"},
                                  others={"demo_user": dict(_HA_REAL_ROW)})
    assert sfa.main(["--plan-file", str(plan_path), "--execute"]) == 0
    assert anchor_overrides.load_overrides()["990201"]["anchor"] == "sz159997"
    assert {p: p.read_bytes() for p in funds_before} == funds_before


@pytest.mark.parametrize("holding_accounts", [["demo_user"], ["demo_user", "lily"]], ids=["listed-other", "two-listed"])
def test_holding_accounts_unlisted_nonzero_account_still_refuses_whole_plan(monkeypatch, tmp_path, caplog,
                                                                           holding_accounts):
    _override, plan_path = _setup(monkeypatch, tmp_path, _ha_doc(holding_accounts=holding_accounts))
    _seed_accounts(tmp_path, others={"demo_user": dict(_HA_REAL_ROW),
                                     "peer_demo": {"code": "990201", "name": _HA_NAME, "shares": "5", "cost": "0"}})
    before = _snapshot(tmp_path)
    assert sfa.main(["--plan-file", str(plan_path)]) == 1
    assert _snapshot(tmp_path) == before
    assert "990201 已非零持仓，拒绝按本轮自选计划处理" in caplog.text        # 原错误文案
    _assert_refused(tmp_path, plan_path)


def test_without_holding_accounts_real_holding_is_still_refused(monkeypatch, tmp_path):
    doc = _ha_doc()
    del doc["holding_accounts"]
    _override, plan_path = _setup(monkeypatch, tmp_path, doc)
    _seed_accounts(tmp_path, others={"demo_user": dict(_HA_REAL_ROW)})
    _assert_refused(tmp_path, plan_path)


@pytest.mark.parametrize("row", [
    {**_HA_REAL_ROW, "shares": "-1"},                     # 份额为负
    {**_HA_REAL_ROW, "shares": "abc"},                    # 不可解析
    {k: v for k, v in _HA_REAL_ROW.items() if k != "shares"},   # 缺份额
    {**_HA_REAL_ROW, "cost": "NaN"},                      # 成本不可用
    {**_HA_REAL_ROW, "total_cost": None},                 # 总成本键在但不可解析
    {**_HA_REAL_ROW, "name": "天弘中证电子ETF联接A"},       # 产品身份漂移
], ids=["negative", "invalid", "missing", "cost-nan", "total-none", "name"])
def test_holding_accounts_still_checks_identity_and_parsable_amounts(monkeypatch, tmp_path, row):
    _override, plan_path = _setup(monkeypatch, tmp_path, _ha_doc())
    _seed_accounts(tmp_path, others={"demo_user": row})
    _assert_refused(tmp_path, plan_path)


def test_holding_accounts_does_not_relax_admin_sample_rules(monkeypatch, tmp_path):
    """admin 行仍只按样本持仓放行:带交易等字段的 admin 持仓即使计划列了别的持仓账户也拒绝。"""
    _override, plan_path = _setup(monkeypatch, tmp_path, _ha_doc())
    _seed_accounts(tmp_path, admin_row={**_HA_ADMIN_SAMPLE, "trades": []}, others={"demo_user": dict(_HA_REAL_ROW)})
    _assert_refused(tmp_path, plan_path)


@pytest.mark.parametrize("over", [
    {"holding_accounts": ["admin"]},
    {"holding_accounts": ["demo_user", "admin"]},
    {"holding_accounts": ["demo_user", "demo_user"]},
    {"holding_accounts": ["DEMO_USER"]},
    {"holding_accounts": ["demo-user"]},
    {"holding_accounts": ["../demo_user"]},
    {"holding_accounts": [""]},
    {"holding_accounts": ["a" * 33]},
    {"holding_accounts": [1]},
    {"holding_accounts": []},
    {"holding_accounts": "demo_user"},
    {"holding_accounts": ["a1", "a2", "a3", "a4", "a5"]},
    {"holding_accounts": ["demo_user"], "any_watchlist_account": False},
    {"holding_accounts": ["demo_user"], "any_watchlist_account": None},
], ids=["admin", "with-admin", "dup", "upper", "hyphen", "path", "empty-name", "too-long", "non-str", "empty",
        "not-list", "too-many", "watchlist-false", "watchlist-null"])
def test_invalid_holding_accounts_plan_file_is_rejected(monkeypatch, tmp_path, over):
    _override, plan_path = _setup(monkeypatch, tmp_path, _ha_doc(**over))
    _seed_accounts(tmp_path, others={"demo_user": dict(_HA_REAL_ROW)})
    with pytest.raises(sfa.PlanFileError):
        sfa.load_plan_file(plan_path)
    _assert_refused(tmp_path, plan_path)


def test_invalid_holding_accounts_without_watchlist_key_is_rejected(monkeypatch, tmp_path):
    doc = _ha_doc()
    del doc["any_watchlist_account"]
    _override, plan_path = _setup(monkeypatch, tmp_path, doc)
    with pytest.raises(sfa.PlanFileError, match="any_watchlist_account"):
        sfa.load_plan_file(plan_path)


def test_pending_guard_rejects_holding_accounts_without_watchlist():
    """代码路径直调同样守门(计划文件之外的调用方不能单开 holding_accounts)。"""
    with pytest.raises(ValueError, match="any_watchlist_account"):
        sfa._verified_keyword_pending(logging.getLogger("t"), {}, holding_accounts=("demo_user",))
