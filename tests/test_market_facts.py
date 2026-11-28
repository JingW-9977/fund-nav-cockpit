"""市场归属的官方证据:正式类型 / 跟踪指数 / 前十大持仓 → 收回名称关键字的误判;没有资料时与改动前一样。"""
import json
from pathlib import Path

import pytest

from core import data as core_data
from core.candidate_lab import overseas, universe
from core.valuation import evidence_ledger, market_facts, profile


def contract(name, strategy, official=None, *extra_labels):
    return evidence_ledger.target_market_contract(
        strategy=strategy, fund_labels=(name, *extra_labels), official=official)


def facts(ftype, index_name="", stocks=None, markets=None):
    holdings = {"stocks": stocks or []}
    if markets is not None:
        holdings["markets"] = markets
    return {"ftype": ftype, "index_name": index_name, "holdings": holdings}


A10 = [[f"60000{i}", 5.0] for i in range(10)]
HK10 = [[f"0070{i}", 5.0] for i in range(10)]
OIL = {"anchor": "sz159697", "algo_id": "INDEX", "desc": "鹏华国证石油天然气ETF跟踪"}
GRID = {"anchor": "sh561380", "algo_id": "INDEX", "desc": "国泰恒生A股电网设备ETF跟踪"}
CN_ETF = {"anchor": "sh510300", "algo_id": "INDEX"}


@pytest.fixture
def profile_file(tmp_path, monkeypatch):
    """把正式分类资料指到 tmp;返回写文件的函数(``{代码: 正式资料}``)。"""
    monkeypatch.setattr(market_facts.config, "DATA_DIR", tmp_path)
    market_facts._reset_cache()

    def write(funds):
        payload = {"schema": 1, "updated_at": "2026-11-17T00:00:00Z", "rules": profile.RULES_VERSION, "funds": {
            code: {"name": code, "facts": body, "fetched_at": "", "allocation_fetched_at": "", "classified_on": "",
                   "result": {"decision": profile.DECISION_PENDING, "dims": {}}} for code, body in funds.items()}}
        (tmp_path / "valuation_profile.json").write_text(json.dumps(payload), encoding="utf-8")
        market_facts._reset_cache()
        return tmp_path / "valuation_profile.json"

    yield write
    market_facts._reset_cache()


# ── 官方证据本身 ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("body,expected", [
    (facts("QDII-普通股票"), ("cross_border", "", "official:type_cross_border")),
    (facts("指数型-海外股票", "恒生科技指数"), ("cross_border", "", "official:type_cross_border")),
    (facts("QDII-FOF"), ("cross_border", "", "official:type_cross_border")),
    (facts("指数型-股票", "国证石油天然气指数"), ("domestic", "", "official:type_domestic")),
    (facts("指数型-股票", "恒生A股电网设备指数"), ("domestic", "cn", "official:index_a_share")),
    (facts("指数型-股票", "中证沪深港黄金产业股票指数"), ("domestic", "cn", "official:index_cn_hk_mixed")),
    (facts("指数型-股票", "标普沪港深中国增强价值指数", A10[:4] + HK10[:6]), ("domestic", "cn", "official:index_cn_hk_mixed")),
    (facts("指数型-股票", "恒生某指数", A10), ("domestic", "cn", "official:holdings_a_share")),
    (facts("指数型-股票", "中证港股通互联网指数", HK10), ("domestic", "", "official:type_domestic")),
    (facts("指数型-股票", "", A10[:6] + HK10[:4]), ("domestic", "", "official:type_domestic")),
    (facts("指数型-股票", "", A10[:4]), ("domestic", "", "official:type_domestic")),
    (facts("FOF-稳健型"), ("domestic", "", "official:type_domestic")),
    (facts("债券型-混合二级"), ("domestic", "", "official:type_domestic")),
])
def test_official_market_from_type_index_and_holdings(body, expected):
    found = market_facts.official_market(body)
    assert (found["kind"], found["pin"], found["source"]) == expected


@pytest.mark.parametrize("body", [None, {}, {"ftype": ""}, {"ftype": 7}, facts("基金"), facts("REITs"), "junk"])
def test_no_official_type_means_no_verdict(body):
    assert market_facts.official_market(body) is None


def test_exchange_counts_beat_code_shape_when_present():
    korean_like = [[f"00593{i}", 5.0] for i in range(10)]                    # 六位数字,老资料里与深市同形
    assert market_facts.official_market(facts("指数型-股票", "", korean_like))["pin"] == "cn"
    with_exchange = facts("指数型-股票", "", korean_like, {"cn": 0, "hk": 0, "us": 0, "other": 10})
    assert market_facts.official_market(with_exchange)["pin"] == ""
    assert market_facts.official_market(
        facts("指数型-股票", "", HK10, {"cn": 10, "hk": 0, "us": 0, "other": 0}))["pin"] == "cn"
    assert market_facts.official_market(
        facts("指数型-股票", "", A10, {"cn": 6, "hk": 4, "us": 0, "other": 0}))["pin"] == ""
    assert market_facts.official_market(
        facts("指数型-股票", "", A10, {"cn": True, "hk": 0, "us": 0, "other": 0}))["pin"] == "cn", "只数读不懂退回看代码"


def test_exchange_table_matches_the_quote_adapter():
    """持仓交易所编号的认法与行情适配器(core/data.py)同一张表。"""
    assert set(market_facts._EXCHANGE_MARKETS) == set(core_data._KNOWN_HOLDING_EXCHANGE_PAIRS)
    rows = [{"GPDM": "600519", "NEWTEXCH": "1", "TEXCH": "1"}, {"GPDM": "000001", "NEWTEXCH": 0, "TEXCH": 2},
            {"GPDM": "00700", "NEWTEXCH": "116", "TEXCH": "5"}, {"GPDM": "AAPL", "NEWTEXCH": "105", "TEXCH": "7"},
            {"GPDM": "005930", "NEWTEXCH": "--", "TEXCH": "--"}, {"GPDM": "", "NEWTEXCH": "1", "TEXCH": "1"}, "junk"]
    assert market_facts.stock_markets(rows) == {"cn": 2, "hk": 1, "us": 1, "other": 1}
    assert market_facts.stock_markets(None) == {"cn": 0, "hk": 0, "us": 0, "other": 0}


# ── 市场归属合同 ─────────────────────────────────────────────────────────────

def test_keyword_overseas_is_pulled_back_when_the_official_type_is_domestic():
    """019828 鹏华国证石油天然气:名称 / desc 里的「石油」判成海外,正式类型是境内指数。"""
    name = "鹏华国证石油天然气ETF联接C"
    before = contract(name, OIL)
    assert (before["session_family"], before["bucket"]) == ("qdii", "qdii")
    after = contract(name, OIL, market_facts.official_market(facts("指数型-股票", "国证石油天然气指数")))
    assert (after["session_family"], after["session_family_source"], after["bucket"]) == (
        "cn", "official:type_domestic", "domestic")


def test_hk_keyword_needs_a_share_evidence_to_be_pulled_back():
    """名称含「恒生」:跟踪恒生A股电网设备指数的收回境内;真正的港股通基金只凭「正式类型是境内」不动。"""
    name = "广发恒生A股电网设备ETF发起式联接C"
    assert contract(name, GRID)["session_family"] == "hk"
    pinned = contract(name, GRID, market_facts.official_market(facts("指数型-股票", "恒生A股电网设备指数")))
    assert (pinned["session_family"], pinned["session_family_source"]) == ("cn", "official:index_a_share")
    connect = contract("富国中证港股通互联网ETF发起式联接C", {"anchor": "sz159792", "algo_id": "INDEX"},
                       market_facts.official_market(facts("指数型-股票", "中证港股通互联网指数", HK10)))
    assert connect["session_family"] == "hk"
    by_holdings = contract("汇丰晋信恒生龙头指数C", CN_ETF, market_facts.official_market(facts("指数型-股票", "", A10)))
    assert (by_holdings["session_family"], by_holdings["session_family_source"]) == ("cn", "official:holdings_a_share")
    mixed = contract("易方达黄金股指数发起式C(沪深港)", CN_ETF,
                     market_facts.official_market(facts("指数型-股票", "中证沪深港黄金产业股票指数")))
    assert (mixed["session_family"], mixed["session_family_source"]) == ("cn", "official:index_cn_hk_mixed")


def test_official_cross_border_type_marks_funds_with_no_overseas_keyword():
    """002880 / 007976:名称里没有海外关键字,正式类型是 QDII。"""
    cross = market_facts.official_market(facts("QDII-纯债"))
    bond = contract("华夏大中华信用债C", {"algo_id": "BOND"})
    assert (bond["session_family"], bond["bucket"]) == ("cn", "bond_fof")
    bond_after = contract("华夏大中华信用债C", {"algo_id": "BOND"}, cross)
    assert (bond_after["session_family"], bond_after["session_family_source"], bond_after["bucket"]) == (
        "qdii", "official:type_cross_border", "qdii")
    gold = contract("易方达黄金主题人民币C", {"anchor": "sh518880", "algo_id": "INDEX"}, cross)
    assert gold["session_family"] == "qdii"


def test_real_overseas_anchor_and_existing_overseas_keywords_are_not_touched():
    domestic = market_facts.official_market(facts("指数型-股票", "恒生A股电网设备指数"))
    cross = market_facts.official_market(facts("QDII-普通股票"))
    assert contract("某基金", {"anchor": "usNDX"}, domestic)["session_family_source"] == "anchor:us"
    assert contract("某基金", {"anchor": "hkHSI"}, domestic)["session_family_source"] == "anchor:hk"
    for name, strategy in (("国泰纳斯达克100指数", CN_ETF), ("天弘恒生科技ETF联接C", CN_ETF), ("摩根日本精选股票(QDII)A", CN_ETF)):
        assert contract(name, strategy, cross) == contract(name, strategy)


def test_manual_overseas_setting_wins_over_the_official_type():
    """用户手动把市场归属设成海外时,调用方追加标签 "QDII":手动设置优先。"""
    domestic = market_facts.official_market(facts("指数型-股票", "国证石油天然气指数"))
    manual = contract("鹏华国证石油天然气ETF联接C", OIL, domestic, "QDII")
    assert manual == contract("鹏华国证石油天然气ETF联接C", OIL, None, "QDII")
    assert manual["session_family"] == "qdii"


@pytest.mark.parametrize("name,strategy", [
    ("易方达沪深300ETF联接A", CN_ETF), ("鹏华国证石油天然气ETF联接C", OIL), ("国泰纳斯达克100指数", {"anchor": "usIXIC"}),
    ("南方全天候策略(FOF)C", {"algo_id": "FOF"}), ("某债券A", {"algo_id": "BOND"}), ("", {}), ("无锚基金", {}),
])
def test_without_official_evidence_nothing_changes(name, strategy):
    plain = evidence_ledger.target_market_contract(strategy=strategy, fund_labels=(name,) if name else ())
    assert contract(name, strategy, None) == plain if name else True
    assert evidence_ledger.target_market_contract(strategy=strategy, fund_labels=(name,) if name else (),
                                                  official={}) == plain
    assert evidence_ledger.target_market_contract(strategy=strategy, fund_labels=(name,) if name else (),
                                                  official="junk") == plain


def test_domestic_bond_and_fof_keep_their_bucket_when_pulled_back():
    domestic = market_facts.official_market(facts("债券型-混合二级"))
    found = contract("某全球配置债券A", {"algo_id": "BOND"}, domestic)
    assert (found["session_family"], found["session_family_source"], found["bucket"]) == (
        "cn", "official:type_domestic", "bond_fof")
    assert found["bucket_source"] == "algo_id:BOND"


# ── 读正式分类资料 ───────────────────────────────────────────────────────────

def test_lookup_reads_the_profile_file_and_follows_changes(profile_file):
    assert market_facts.lookup("019828") is None, "没有资料文件"
    path = profile_file({"019828": facts("指数型-股票", "国证石油天然气指数"), "000001": {"ftype": ""}})
    assert market_facts.lookup("019828")["source"] == "official:type_domestic"
    assert market_facts.lookup("000001") is None and market_facts.lookup("999999") is None
    assert market_facts.lookup(None) is None and market_facts.lookup("") is None
    profile_file({"019828": facts("QDII-商品")})
    assert market_facts.lookup("019828")["kind"] == "cross_border"
    path.write_text("{broken", encoding="utf-8")
    market_facts._reset_cache()
    assert market_facts.lookup("019828") is None, "读不懂:沿用锚与名称关键字"
    path.unlink()
    assert market_facts.lookup("019828") is None


def _write_profile(directory, funds):
    directory.mkdir(parents=True, exist_ok=True)
    payload = {"schema": 1, "updated_at": "2026-11-17T00:00:00Z", "rules": profile.RULES_VERSION, "funds": {
        code: {"name": code, "facts": body, "fetched_at": "", "allocation_fetched_at": "", "classified_on": "",
               "result": {"decision": profile.DECISION_PENDING, "dims": {}}} for code, body in funds.items()}}
    (directory / "valuation_profile.json").write_text(json.dumps(payload), encoding="utf-8")


def test_use_data_dir_reads_the_callers_directory_not_the_process_default(profile_file, tmp_path):
    """离线脚本指定了数据目录:官方证据只从那个目录读,不受进程默认目录里另一份资料影响;出了这一段恢复原样。"""
    profile_file({"019828": facts("指数型-股票", "国证石油天然气指数")})       # 进程默认目录:没有 028663
    offline = tmp_path / "offline"
    _write_profile(offline, {"028663": facts("指数型-股票", "恒生A股电网设备指数")})
    name = "广发恒生A股电网设备ETF发起式联接C"

    def family():
        return evidence_ledger.target_market_contract_for("028663", strategy=GRID, fund_labels=(name,))["session_family"]

    assert market_facts.lookup("028663") is None and family() == "hk"
    with market_facts.use_data_dir(offline):
        assert market_facts.lookup("028663")["pin"] == "cn" and family() == "cn"
        assert market_facts.lookup("019828") is None, "默认目录里的资料在这一段里不可见"
        assert universe.applicable(universe.profile("028663", name, {"strategy": GRID})), "进境内候选名单"
        with market_facts.use_data_dir(None):          # None = 不改,仍是外层指定的目录
            assert family() == "cn"
        assert family() == "cn"
    assert market_facts.lookup("028663") is None and family() == "hk"
    assert market_facts.lookup("019828") is not None


def test_bound_to_data_dir_follows_the_keyword_argument(profile_file, tmp_path):
    profile_file({})
    offline = tmp_path / "offline"
    _write_profile(offline, {"028663": facts("指数型-股票", "恒生A股电网设备指数")})

    @market_facts.bound_to_data_dir
    def probe(code, *, data_dir=None):
        return market_facts.lookup(code)

    assert probe("028663") is None
    assert probe("028663", data_dir=offline)["pin"] == "cn"
    assert probe("028663", data_dir=str(offline))["pin"] == "cn", "字符串路径同样可用"
    assert probe("028663") is None


def test_a_read_that_failed_this_once_is_not_remembered(profile_file, monkeypatch):
    """文件在、这一次读不出来(I/O 错误):本次按没有资料处理,但不能把空表钉进缓存 —— 下一次要重读。"""
    from core.valuation import profile_store

    profile_file({"028663": facts("指数型-股票", "恒生A股电网设备指数")})
    real, calls = profile_store.read_payload, []

    def flaky(path):
        calls.append(path)
        if len(calls) == 1:
            raise OSError("EIO")
        return real(path)

    monkeypatch.setattr(profile_store, "read_payload", flaky)
    assert market_facts.lookup("028663") is None
    assert market_facts.lookup("028663")["pin"] == "cn", "文件没变,第二次仍去读"
    assert market_facts.lookup("028663")["pin"] == "cn" and len(calls) == 2, "读成功后才按文件身份缓存"


def _fail_profile_reads(monkeypatch, times):
    """从真正读文件的那一层注入故障:``valuation_profile.json`` 接下来 ``times`` 次 read_bytes 抛 I/O 错误。"""
    real, state = Path.read_bytes, {"left": times, "attempts": 0}

    def flaky(self):
        if self.name == "valuation_profile.json":
            state["attempts"] += 1
            if state["left"] > 0:
                state["left"] -= 1
                raise OSError("temporary I/O failure")
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", flaky)
    return state


def test_a_real_file_read_failure_is_not_cached_either(profile_file, monkeypatch, caplog):
    """复审 B:底层 read_bytes 的 I/O 错误被 read_payload 包成 ProfileUnreadableError;同样不缓存、下次重读,
    连续失败只告警一次。"""
    from core.valuation import profile_store

    path = profile_file({"028663": facts("指数型-股票", "恒生A股电网设备指数")})
    with pytest.raises(profile_store.ProfileUnreadableError):
        _fail_profile_reads(monkeypatch, 1)
        profile_store.read_payload(path)
    assert issubclass(profile_store.ProfileUnreadableError, profile_store.ProfileFormatError), "老调用方照旧接得住"

    state = _fail_profile_reads(monkeypatch, 3)
    with caplog.at_level("WARNING", logger="core.valuation.market_facts"):
        assert [market_facts.lookup("028663") for _ in range(3)] == [None, None, None]
        assert state["attempts"] == 3, "每次都重读,没有把失败当成结论记住"
        assert market_facts.lookup("028663") == {"kind": "domestic", "pin": "cn", "source": "official:index_a_share"}
        assert market_facts.lookup("028663")["pin"] == "cn" and state["attempts"] == 4, "读成功后才按文件身份缓存"
    assert len([record for record in caplog.records if "读不出来" in record.getMessage()]) == 1


def test_content_that_cannot_be_parsed_is_still_cached_as_no_evidence(profile_file, monkeypatch):
    """内容坏了(不是读不出来)与以前一样:按没有资料处理,并跟着文件身份缓存,不每次重读。"""
    path = profile_file({"028663": facts("指数型-股票", "恒生A股电网设备指数")})
    path.write_text("{not json", encoding="utf-8")
    market_facts._reset_cache()
    state = _fail_profile_reads(monkeypatch, 0)
    assert market_facts.lookup("028663") is None and market_facts.lookup("028663") is None
    assert state["attempts"] == 1


def test_generation_counts_every_change_of_the_evidence_in_use(profile_file, monkeypatch):
    """证据的「版次」:读进新资料、资料没了、刚开始读不出来各算一次;一直用同一份(或同一份文件持续读不出来)不动。
    把分组结果存下来的构建靠它判断「这一段里用的是不是同一份证据」。"""
    grid = facts("指数型-股票", "恒生A股电网设备指数")
    path = profile_file({"028663": grid})
    start = market_facts.generation()
    assert market_facts.lookup("028663")["pin"] == "cn"
    loaded = market_facts.generation()
    assert loaded == start + 1
    for _ in range(3):
        market_facts.lookup("028663")
        market_facts.evidence_identity(["028663"])
        market_facts.table()
    assert market_facts.generation() == loaded, "一直用同一份:不动"

    profile_file({"028663": grid, "007976": facts("QDII-商品")})        # 资料更新(这只基金的证据没变)
    state = _fail_profile_reads(monkeypatch, 2)
    assert market_facts.lookup("028663") is None and market_facts.lookup("028663") is None
    assert state["attempts"] == 2
    failing = market_facts.generation()
    assert failing == loaded + 1, "刚开始读不出来算一次,同一份文件持续读不出来不重复计"
    assert market_facts.lookup("028663")["pin"] == "cn"
    recovered = market_facts.generation()
    assert recovered == failing + 1, "读到了:又换一版"

    path.unlink()
    assert market_facts.lookup("028663") is None and market_facts.lookup("028663") is None
    assert market_facts.generation() == recovered + 1, "资料没了算一次,一直没有不重复计"
    market_facts._reset_cache()
    assert market_facts.generation() == recovered + 1, "只增不减,清缓存也不动"


def test_evidence_identity_lists_only_funds_with_evidence(profile_file):
    profile_file({"028663": facts("指数型-股票", "恒生A股电网设备指数"), "007976": facts("QDII-商品")})
    assert market_facts.evidence_identity(["007976", "999999", "028663", "028663", None, ""]) == (
        ("007976", "cross_border", ""), ("028663", "domestic", "cn"))
    profile_file({"007976": facts("QDII-商品")})
    assert market_facts.evidence_identity(["007976", "028663"]) == (("007976", "cross_border", ""),)
    assert market_facts.evidence_identity([]) == ()


def test_daily_snapshot_marker_follows_the_official_grouping(profile_file):
    """复审 B:当日市场快照的「今日已完成」标记只比持仓文件的话,正式资料改了归属、今日点还留在旧桶。
    指纹带上解析后的分组:持仓一个字没变,归属变了指纹就变。"""
    from web.services.snapshot_service import _funds_fingerprint

    grid = "广发恒生A股电网设备ETF发起式联接C"
    funds = [{"code": "028663", "name": grid, "shares": 100, "cost": 1.0, "created": "2026-01-01"},
             {"code": "510300", "name": "沪深300ETF联接A", "shares": 50, "cost": 1.0, "created": "2026-01-01"}]
    profile_file({})
    before = _funds_fingerprint(funds)
    assert _funds_fingerprint(funds) == before
    profile_file({"028663": facts("指数型-股票", "恒生A股电网设备指数")})
    after = _funds_fingerprint(funds)
    assert after != before, "官方证据把 028663 从海外改回 A股"
    profile_file({"028663": facts("指数型-股票", "恒生A股电网设备指数"), "510300": facts("指数型-股票", "沪深300指数")})
    assert _funds_fingerprint(funds) == after, "资料更新但分组没变:指纹不变,不白白重算"
    manual = [{**funds[0], "market_group": "海外"}, funds[1]]
    assert _funds_fingerprint(manual) != after, "手动设置照旧进指纹"
    for dirty in ([{"code": 1, "name": None}], [{"name": ["x"], "code": {"a": 1}, "market_group": 3}]):
        _funds_fingerprint(dirty)                        # 脏行不得抛异常


def test_offline_scripts_bind_market_evidence_to_their_data_dir():
    """带 --data-dir 又会判市场归属的离线脚本,都得把官方证据绑到这个目录(漏一个,分析结果就受本机另一份资料影响)。"""
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    market_words = ("target_market_contract", "universe.", "overseas.", "_session_family", "fund_bucket(")
    unbound = []
    for path in sorted(scripts.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "--data-dir" not in text or not any(word in text for word in market_words):
            continue
        if "use_data_dir(" not in text and "bound_to_data_dir" not in text:
            unbound.append(path.name)
    assert unbound == []
    for name in ("candidate_lab.py", "candidate_lab_ov.py", "band_coverage_report.py", "replay_dynamic_valuation.py",
                 "valuation_profile.py", "valuation_champion.py", "valuation_offline.py", "valuation_weekly.py",
                 "a1_shadow_preflight.py"):
        text = (scripts / name).read_text(encoding="utf-8")
        assert "use_data_dir(" in text or "bound_to_data_dir" in text, name


def test_every_consumer_sees_the_same_corrected_market(profile_file):
    """留证入口、境内记账台、海外记账台对同一只基金给出同一个归属。"""
    profile_file({"028663": facts("指数型-股票", "恒生A股电网设备指数"),
                  "019828": facts("指数型-股票", "国证石油天然气指数"),
                  "007976": facts("QDII-商品")})
    name = "广发恒生A股电网设备ETF发起式联接C"
    entry = {"strategy": GRID}
    assert evidence_ledger.target_market_contract_for("028663", strategy=GRID, fund_labels=(name,))["session_family"] == "cn"
    domestic = universe.profile("028663", name, entry)
    assert (domestic["session_family"], domestic["session_family_source"]) == ("cn", "official:index_a_share")
    assert universe.applicable(domestic), "回到境内记账台"
    assert overseas.profile("028663", name, entry)["lab"] == "", "不再进港股实例"
    oil = universe.profile("019828", "鹏华国证石油天然气ETF联接C", {"strategy": OIL})
    assert oil["session_family"] == "cn" and universe.applicable(oil)
    gold = universe.profile("007976", "易方达黄金主题人民币C", {"strategy": {"anchor": "sh518880", "algo_id": "INDEX"}})
    assert gold["session_family"] == "qdii" and universe.applicable(gold) == [], "QDII 不进境内记账台"
    unknown = universe.profile("999999", name, entry)
    assert unknown["session_family"] == "hk", "没有正式资料的基金与改动前一样"


def test_page_grouping_follows_the_same_evidence(profile_file):
    """「A股 / 海外」分组:手动设置优先;有官方证据的按同一份合同;没有正式资料的照旧按名称。"""
    from web.fund_ops import resolve_market_group
    profile_file({"028663": facts("指数型-股票", "恒生A股电网设备指数"),
                  "019828": facts("指数型-股票", "国证石油天然气指数"),
                  "014674": facts("指数型-股票", "中证港股通互联网指数", HK10),
                  "007976": facts("QDII-商品"), "160213": facts("QDII-普通股票")})
    grid, oil = "广发恒生A股电网设备ETF发起式联接C", "鹏华国证石油天然气ETF联接C"
    assert resolve_market_group(grid) == "海外" and resolve_market_group(grid, None, "028663") == "A股"
    assert resolve_market_group("某石油基金") == "海外" and resolve_market_group(oil, None, "019828") == "A股"
    assert resolve_market_group("富国中证港股通互联网ETF发起式联接C", None, "014674") == "海外", "真港股通基金不动"
    assert resolve_market_group("易方达黄金主题人民币C") == "A股"
    assert resolve_market_group("易方达黄金主题人民币C", None, "007976") == "海外"
    assert resolve_market_group("国泰纳斯达克100指数", None, "160213") == "海外"
    assert resolve_market_group(grid, "海外", "028663") == "海外", "手动设置优先"
    assert resolve_market_group("国泰纳斯达克100指数", "A股", "160213") == "A股"
    assert resolve_market_group(grid, None, "999999") == "海外", "没有正式资料:照旧按名称"
    assert resolve_market_group(None, None, "028663") == "A股" and resolve_market_group("", None, None) == "A股"


def test_every_page_bucket_uses_the_same_grouping_as_the_list(profile_file):
    """Review B-2:收益曲线分桶、详情页「自动」的当前值与持仓列表必须是同一个判定(都带基金代码)。"""
    from tests.store_helpers import FakeStore
    from web.fund_ops import resolve_market_group
    from web.services import fund_service, portfolio_returns_service as returns
    profile_file({"028663": facts("指数型-股票", "恒生A股电网设备指数"), "007976": facts("QDII-商品")})
    grid, gold = "广发恒生A股电网设备ETF发起式联接C", "易方达黄金主题人民币C"
    listed = {"028663": resolve_market_group(grid, None, "028663"), "007976": resolve_market_group(gold, None, "007976")}
    assert listed == {"028663": "A股", "007976": "海外"}
    for code, name in (("028663", grid), ("007976", gold)):
        assert returns._fund_scope({"code": code, "name": name}) == returns._MARKET_TO_SCOPE[listed[code]]
        assert returns._fund_scope({"code": code, "name": name, "market_group": "海外"}) == returns.SCOPE_OVERSEAS, "手动设置优先"
        store = FakeStore([{"code": code, "name": name, "shares": "0", "cost": "0", "history": []}])
        assert fund_service.get_fund_detail(code, store)["fund"]["market_group_auto"] == listed[code]


def test_no_page_grouping_call_site_drops_the_fund_code():
    """Review B-2:web 层凡是分「A股 / 海外」的地方都走 resolve_market_group 且传基金代码;
    漏传会退回只按名称,同一页面里列表与曲线就统计了不同的基金。"""
    import ast
    from pathlib import Path
    root = Path(__file__).resolve().parents[1] / "web"
    calls, name_only = [], []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            called = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
            where = f"{path.relative_to(root.parent)}:{node.lineno}"
            if called == "resolve_market_group":
                has_code = len(node.args) >= 3 or any(keyword.arg == "code" for keyword in node.keywords)
                calls.append((where, has_code))
            elif called == "classify_market_group":
                name_only.append(where)
    assert len(calls) >= 6, "列表两处、每日市场快照两处、收益曲线、详情页"
    assert [where for where, has_code in calls if not has_code] == []
    assert [where for where in name_only if not where.startswith("web/fund_ops.py")] == [], \
        "只按名称的分类函数只允许 resolve_market_group 自己在没有正式资料时兜底调用"


# ── 归属纠正后,旧样本留在旧身份下 ───────────────────────────────────────────

def test_official_reattribution_reports_only_real_changes(profile_file):
    """离线回放靠它认出「官方证据改过归属」的基金:改了给出改前 / 改后,没改或没资料给 None。"""
    profile_file({"028663": facts("指数型-股票", "恒生A股电网设备指数"),
                  "007976": facts("QDII-商品"),
                  "510300": facts("指数型-股票", "沪深300指数")})
    grid = ("广发恒生A股电网设备ETF发起式联接C",)
    gold = {"anchor": "sh518880", "algo_id": "INDEX"}
    assert evidence_ledger.official_reattribution("028663", strategy=GRID, fund_labels=grid) == ("hk", "cn")
    assert evidence_ledger.official_reattribution("007976", strategy=gold, fund_labels=("易方达黄金主题人民币C",)) \
        == ("cn", "qdii")
    assert evidence_ledger.official_reattribution("510300", strategy=CN_ETF, fund_labels=("沪深300ETF联接",)) is None
    assert evidence_ledger.official_reattribution("999999", strategy=GRID, fund_labels=grid) is None, "没有正式资料"
    assert evidence_ledger.official_reattribution("028663", strategy=GRID, fund_labels=(*grid, "QDII")) is None, \
        "手动设成海外的不受官方证据影响"


def test_rows_recorded_under_the_old_market_do_not_join_the_new_one():
    """已有样本原样保留:行上记着当时的归属,纠正后不并入新归属,也不需要改写旧行。"""
    def row(family):
        return {"candidate": "fit", "formula_version": "", "candidate_family": "", "candidate_variant": "",
                "session_family": family, "alignment_mode": evidence_ledger.alignment_mode_for("028663", family)}

    old, new = row("hk"), row("cn")
    assert evidence_ledger.row_target_identity_matches(old, code="028663", target_session_family="hk")
    assert not evidence_ledger.row_target_identity_matches(old, code="028663", target_session_family="cn")
    assert evidence_ledger.row_target_identity_matches(new, code="028663", target_session_family="cn")
    qdii_row = row("qdii")
    assert evidence_ledger.alignment_mode_for("019828", "qdii") != evidence_ledger.alignment_mode_for("019828", "cn")
    assert not evidence_ledger.row_target_identity_matches(qdii_row, code="019828", target_session_family="cn")
