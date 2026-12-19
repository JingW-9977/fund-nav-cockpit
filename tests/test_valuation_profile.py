"""正式分类(v1.15.2):画像各维度 + 方案 4.2 的 10 步判定;结果文件;刷新脚本(取数全部打桩)。"""
import errno
import importlib.util
import json
import os
import select
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from core.candidate_lab.store import LabStore
from core.valuation import profile, profile_store

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("valuation_profile_script", ROOT / "scripts" / "valuation_profile.py")
vp = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(vp)

AS_OF = date(2026, 11, 12)
NOW = datetime(2026, 11, 12, 1, 0, tzinfo=timezone.utc)


def facts(ftype, name="某某基金", **extra):
    base = {"name": name, "short_name": name, "ftype": ftype, "sgzt": "开放申购", "shzt": "开放赎回", "issue_end": "2015-05-22",
            "latest_nav_date": "2026-11-11", "daily_disclosure": True, "session_family": "cn", "has_anchor": True}
    return {**base, **extra}


def decide(ftype, name="某某基金", **extra):
    result = profile.classify(facts(ftype, name, **extra), AS_OF)
    return result["decision"], result["step"]


class TestTenSteps:
    """下面的类型串都是 2026-11-12 从正式资料接口实测到的取值。"""

    @pytest.mark.parametrize("ftype, name, expected", [
        ("指数型-股票", "易方达沪深300ETF联接A", ("tracking", 5)),
        ("指数型-股票", "招商中证白酒指数(LOF)A", ("tracking", 5)),
        ("指数型-海外股票", "易方达中证海外互联网50ETF联接(QDII)A", ("tracking", 5)),
        ("指数型-固收", "某某中债1-3年国开行债券指数A", ("tracking", 5)),
        ("指数型-其他", "易方达黄金ETF联接C", ("tracking", 5)),
        ("指数型-其他", "某某说不清的指数", ("pending", 2)),
        ("指数型-股票", "景顺长城沪深300指数增强A", ("combination", 6)),
        ("混合型-绝对收益", "华宝量化对冲混合C", ("pending", 7)),
        ("债券型-混合一级", "招商产业债券A", ("fixed_income", 8)),
        ("债券型-混合二级", "汇添富可转换债券A", ("fixed_income", 8)),
        ("混合型-偏债", "某某稳健回报混合", ("fixed_income", 8)),
        ("股票型", "宝盈人工智能股票A", ("combination", 9)),
        ("混合型-偏股", "某某成长混合", ("combination", 9)),
        ("QDII-普通股票", "摩根日本精选股票(QDII)A", ("combination", 9)),
        ("货币型-普通货币", "天弘余额宝货币", ("constant", 4)),
        ("FOF-稳健型", "嘉实领航资产配置混合A", ("fixed_income", 8)),
        ("FOF-进取型", "某某积极养老FOF", ("combination", 9)),
        ("FOF-均衡型", "某某平衡养老FOF", ("pending", 10)),
        ("REITs", "某某产业园REIT", ("pending", 2)),
        ("QDII-REITs", "某某全球房地产", ("pending", 2)),
        ("", "不知道类型的基金", ("pending", 2)),
    ])
    def test_formal_type_decides(self, ftype, name, expected):
        assert decide(ftype, name) == expected

    @pytest.mark.parametrize("share", ["A", "C"])
    def test_passive_sp500_requires_official_identity(self, share):
        formal = dict(full_name="示例标普500发起式证券投资基金(QDII-FOF)",
                      short_name="示例标普500发起(QDII-FOF)" + share, session_family="us")
        assert decide("QDII-FOF", "自定义", **formal) == ("tracking", 5)
        for change in ({"full_name": ""}, {"full_name": "示例全球策略基金(QDII-FOF)"},
                       {"short_name": "示例标普500增强(QDII-FOF)A"}, {"index_name": "其它指数"},
                       {"short_name": "示例标普500发起(QDII-FOF)美元A"}):
            assert decide("QDII-FOF", "标普500指数", **{**formal, **change}) == ("pending", 2)
        assert decide("QDII-FOF", **formal, has_anchor=False) == ("pending", 5)

    def test_fixed_income_requires_unanchored_domestic_passive_bond_index(self):
        opts = dict(has_anchor=False, fixed_income_available=True)
        assert decide("指数型-固收", **opts) == ("fixed_income", 8)
        assert decide("指数型-固收", has_anchor=False) == ("pending", 5)
        assert decide("指数型-固收", fixed_income_available=True) == ("tracking", 5)
        assert decide("指数型-固收", session_family="qdii", **opts) == ("pending", 5)
        assert decide("指数型-固收", "债券指数增强", **opts) == ("pending", 6)
        assert decide("指数型-股票", **opts) == ("pending", 5)
        local = vp.local_facts("990098", "示例债券指数", {"strategy": {"algo_id": "BOND", "anchor": "NONE"}},
                               {}, AS_OF)
        assert local["fixed_income_available"] is True and local["has_anchor"] is False

    def test_closing_funds_are_not_estimated(self):
        assert decide("股票型", sgzt="暂停申购", shzt="基金清盘") == ("none", 1)
        assert decide("股票型", sgzt="已终止") == ("none", 1)
        assert decide("股票型", sgzt="暂停申购") == ("combination", 9), "暂停申购不等于停估"

    def test_unknown_dimensions_wait(self):
        result = profile.classify(facts("股票型", daily_disclosure=None, session_family=""), AS_OF)
        assert result["decision"] == "pending" and result["step"] == 2
        assert set(result["reasons"]) == {"unknown:disclosure", "unknown:region"}
        assert decide("股票型", latest_nav_date="2026-09-30") == ("pending", 2), "净值一个多月没更新,状态不明"
        assert decide("股票型", latest_nav_date="") == ("pending", 2)

    def test_non_daily_disclosure_waits(self):
        assert decide("债券型-长债", daily_disclosure=False) == ("pending", 3)

    def test_flexible_mix_follows_the_quarterly_allocation(self):
        stock = {"date": "2026-09-30", "stock": 78.21, "bond": 20.82}
        bond = {"date": "2026-09-30", "stock": 15.0, "bond": 92.0}
        middle = {"date": "2026-09-30", "stock": 45.0, "bond": 45.0}
        assert decide("混合型-灵活", allocation=stock) == ("combination", 9)
        assert decide("混合型-灵活", allocation=bond) == ("fixed_income", 8)
        assert decide("混合型-灵活", allocation=middle) == ("pending", 10)
        assert decide("混合型-灵活") == ("pending", 10), "没有季报占比"
        assert decide("混合型-灵活", allocation={**stock, "date": "2025-12-31"}) == ("pending", 10), "季报太旧"
        assert decide("混合型-灵活", allocation={**stock, "date": "2027-03-31"}) == ("pending", 10)

    def test_allocation_thresholds_are_frozen(self):
        cases = [((50.0, 0.0), "stock_major"), ((49.99, 30.0), "unknown"), ((39.99, 50.0), "bond_major"),
                 ((40.0, 50.0), "unknown"), ((10.0, 49.99), "unknown"), ((5.0, 130.0), "bond_major")]
        for (stock, bond), expected in cases:
            allocation = {"date": "2026-09-30", "stock": stock, "bond": bond}
            assert profile.allocation_major(allocation, AS_OF) == expected, (stock, bond)
        assert profile.allocation_major({"date": "2026-09-30", "stock": "--", "bond": "--"}, AS_OF) == "unknown"

    def test_a_missing_share_is_not_read_as_zero(self):
        """Review R1-6:接口用「--」表示没有数;缺失不等于 0,债券占比再高也证明不了股票占比低。"""
        for stock, bond, expected in [
            (None, 80.0, "unknown"), ("--", 130.0, "unknown"), (15.0, None, "unknown"), (15.0, "--", "unknown"),
            (60.0, None, "stock_major"),                        # 以股票为主只看股票占比,够了就是
            (0.0, 80.0, "bond_major"), ("0", "80", "bond_major"),  # 明确写 0 才是 0
            (-1.0, 80.0, "unknown"), (10.0, -5.0, "unknown"),
        ]:
            allocation = {"date": "2026-09-30", "stock": stock, "bond": bond}
            assert profile.allocation_major(allocation, AS_OF) == expected, (stock, bond)
        assert decide("混合型-灵活", allocation={"date": "2026-09-30", "stock": None, "bond": 80.0}) == ("pending", 10)
        assert profile.allocation_major(None, AS_OF) == "unknown"

    def test_two_styles_at_once_wait(self):
        assert decide("指数型-股票", "某某沪深300指数对冲") == ("pending", 2)
        result = profile.classify(facts("指数型-股票", "某某沪深300指数对冲"), AS_OF)
        assert result["reasons"] == ["ambiguous_invest_style"]
        assert result["dims"]["invest_styles"] == ["hedge", "passive"]

    def test_quotes_are_checked_after_the_algorithm_is_chosen(self):
        assert decide("指数型-股票", "某某指数A", has_anchor=False) == ("pending", 5)
        assert decide("股票型", has_anchor=False) == ("pending", 9)
        assert decide("债券型-长债", has_anchor=False) == ("fixed_income", 8), "固收型用固定的债券因子"
        assert decide("货币型-普通货币", has_anchor=False) == ("constant", 4), "净值恒定型不需要行情"

    def test_floating_money_fund_is_not_constant(self):
        assert decide("货币型-浮动净值") == ("fixed_income", 8)

    def test_build_up_is_only_a_flag(self):
        result = profile.classify(facts("股票型", issue_end="2026-10-01"), AS_OF)
        assert result["decision"] == "combination" and result["dims"]["build_up"] is True
        assert profile.classify(facts("股票型"), AS_OF)["dims"]["build_up"] is False

    def test_allowed_family(self):
        assert profile.allowed_family({"decision": "tracking"}) == "tracking"
        for decision in ("none", "pending", "constant", "bogus"):
            assert profile.allowed_family({"decision": decision}) == ""
        assert profile.allowed_family(None) == ""


class TestStore:
    def _payload(self, decision="tracking", rules=profile.RULES_VERSION):
        row = {"name": "x", "facts": {}, "fetched_at": "t", "allocation_fetched_at": "t", "classified_on": "2026-11-12",
               "result": {"decision": decision, "step": 5, "reasons": [], "dims": {}, "rules": rules}}
        return {"schema": 1, "updated_at": "t", "rules": profile.RULES_VERSION, "funds": {"110020": row}}

    def test_missing_file_is_empty_and_families_follow_the_decision(self, tmp_path):
        path = tmp_path / "valuation_profile.json"
        assert profile_store.allowed_families(path) == {}
        profile_store.write_payload(self._payload(), path)
        assert profile_store.allowed_families(path) == {"110020": "tracking"}
        assert oct(path.stat().st_mode & 0o777) == "0o600"
        profile_store.write_payload(self._payload("pending"), path)
        assert profile_store.allowed_families(path) == {"110020": ""}

    def test_results_from_older_rules_count_as_pending(self, tmp_path):
        path = tmp_path / "valuation_profile.json"
        profile_store.write_payload(self._payload(rules="profile_rules_v0"), path)
        assert profile_store.allowed_families(path) == {"110020": ""}

    @pytest.mark.parametrize("mutate", [
        lambda p: p.update(schema=2),
        lambda p: p.update(extra=1),
        lambda p: p["funds"]["110020"]["result"].update(decision="guess"),
        lambda p: p["funds"]["110020"].pop("facts"),
        lambda p: p["funds"]["110020"].update(name=None),
    ])
    def test_unreadable_file_is_refused(self, tmp_path, mutate):
        payload = self._payload()
        mutate(payload)
        path = tmp_path / "valuation_profile.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(profile_store.ProfileFormatError):
            profile_store.allowed_families(path)
        with pytest.raises(profile_store.ProfileFormatError):
            profile_store.write_payload(payload, tmp_path / "other.json")


class FakeResponse:
    def __init__(self, payload, status=200):
        self.status_code, self._body = status, json.dumps(payload).encode("utf-8")

    def iter_content(self, chunk_size=65536):
        yield self._body

    def close(self):
        pass


class FakeSession:
    """按代码给基本资料、资产配置与产品档案;记下每个请求。"""

    def __init__(self, base, allocation=None, broken=(), busy=(), detail=None, holdings=None):
        self.base, self.allocation, self.broken, self.busy = base, allocation or {}, set(broken), set(busy)
        self.detail, self.holdings = detail or {}, holdings or {}
        self.calls, self.headers = [], []

    def get(self, url, params=None, headers=None, **_kwargs):
        code = params["FCODE"]
        self.calls.append((url.rsplit("/", 1)[-1], code))
        self.headers.append(dict(headers or {}))
        if code in self.broken:
            return FakeResponse({}, status=500)
        if "FundBaseTypeInformation" in url:
            return FakeResponse({"Datas": self.base.get(code), "ErrCode": 0, "Success": True})
        if "FundMNInverstPosition" in url:
            report = self.holdings.get(code, {"date": "2026-09-30"})
            body = {"fundStocks": report.get("stocks", []), "fundboods": report.get("bonds", []),
                    "fundfofs": report.get("funds", []), "ETFCODE": report.get("etf"), "ETFSHORTNAME": None}
            return FakeResponse({"Datas": body, "Expansion": report.get("date"), "ErrCode": 0, "Success": True})
        if "FundMNDetailInformation" in url:
            body = {"FCODE": code, "FULLNAME": f"测试证券投资基金{code}", "JJGSID": "80000229",
                    "INDEXCODE": "--", "INDEXNAME": "--", **self.detail.get(code, {})}
            return FakeResponse({"Datas": body, "ErrCode": 0, "Success": True})
        if code in self.busy:                                # 2026-11-12 实测到的「网络繁忙」正文
            return FakeResponse({"Datas": None, "ErrCode": 61136403, "Success": False, "ErrMsg": "网络繁忙，请稍后重试！"})
        return FakeResponse({"Datas": self.allocation.get(code, []), "ErrCode": 0, "Success": True})


def _args(data_dir, **overrides):
    values = {"data_dir": Path(data_dir), "execute": True, "max": 120, "no_network": False}
    return type("Args", (), {**values, **overrides})()


def _seed(data_dir, funds):
    user = data_dir / "users" / "u1"
    user.mkdir(parents=True)
    (user / "funds.json").write_text(json.dumps({"funds": [
        {"code": code, "name": name, "shares": "1", "cost": "1"} for code, name, _anchor, _algo in funds
    ]}), encoding="utf-8")
    cache = {code: {"strategy": {"algo_id": algo, "anchor": anchor}} for code, _name, anchor, algo in funds}
    (data_dir / "quant_engine_cache.json").write_text(json.dumps(cache), encoding="utf-8")
    history = {}
    recent = vp.universe.trading_days_before(date(2026, 11, 12), 40)
    for code, _name, _anchor, _algo in funds:
        history[code] = {day: 0.1 for day in recent}
    LabStore(data_dir).save_nav_history(history, NOW)


BASE_INFO = {
    "110020": {"FCODE": "110020", "FTYPE": "指数型-股票", "SGZT": "开放申购", "SHZT": "开放赎回",
               "ISSEDATE": "2009-08-21 15:00:00", "FSRQ": "2026-11-11", "SHORTNAME": "易方达沪深300ETF联接A"},
    "000001": {"FCODE": "000001", "FTYPE": "混合型-灵活", "SGZT": "开放申购", "SHZT": "开放赎回",
               "ISSEDATE": "2001-12-12 15:00:00", "FSRQ": "2026-11-11", "SHORTNAME": "华夏成长混合"},
}
ALLOCATION = {"000001": [{"FSRQ": "2026-09-30", "GP": "78.21", "ZQ": "20.82", "JJ": "--"}]}
FUNDS = [("110020", "易方达沪深300ETF联接A", "sh510300", "INDEX"), ("000001", "华夏成长混合", "sh000300", "INDEX")]


class TestDailyProfileRefresh:
    @staticmethod
    def row(nav_age, fetched_days=10):
        stamp = vp.format_ts(NOW - timedelta(days=fetched_days))
        return {**{key: stamp for _, key, _ in vp.SOURCES},
                "facts": {"latest_nav_date": (AS_OF - timedelta(days=nav_age)).isoformat()}}

    def test_nav_date_has_a_head_start_without_changing_the_cutoff(self):
        row = self.row(25)
        assert vp.due_sources(row, NOW) == []
        # 北京零点进入第 26 天,基本资料的抓取时间还远没到 28 天。
        midnight = NOW.replace(hour=16)
        assert vp.due_sources(row, midnight - timedelta(seconds=1)) == []
        assert vp.due_sources(row, midnight) == ["base"]
        for age in (26, 29, 30, 31):
            row = self.row(age)
            assert vp.due_sources(row, NOW) == ["base"]
            assert decide("股票型", **row["facts"])[0] == ("combination" if age <= 30 else "pending")
        assert vp.due_sources({**row, "result": {"decision": "none"}}, NOW) == []

    def test_nearest_expiry_first_and_daily_batches_drain_a_cluster(self):
        rows = {"990001": self.row(26), "990002": self.row(30), "990003": self.row(31),
                "990004": self.row(28), "990005": self.row(10)}
        rows["990005"]["allocation_fetched_at"] = vp.format_ts(NOW - timedelta(days=101))
        assert vp.due_order(rows, rows, NOW) == ["990002", "990004", "990001", "990003", "990005"]
        # 同一天到期的四批资料,首日整批失败后仍有四次机会。
        rows = {str(990000 + n): self.row(26) for n in range(4 * vp.DEFAULT_MAX_FUNDS)}
        for day in range(1, 5):
            now = NOW + timedelta(days=day)
            due = vp.due_order(rows, rows, now)
            assert len(due) == (5 - day) * vp.DEFAULT_MAX_FUNDS
            for code in due[:vp.DEFAULT_MAX_FUNDS]:
                rows[code]["facts"]["latest_nav_date"] = now.date().isoformat()
                rows[code]["fetched_at"] = vp.format_ts(now)
        assert vp.due_order(rows, rows, NOW + timedelta(days=5)) == []

    @pytest.mark.parametrize("value", ["", "不是日期", "2026-09-01"])
    def test_old_reply_waits_for_the_next_local_day(self, value):
        row = self.row(29, fetched_days=0)
        row["facts"]["latest_nav_date"] = value
        assert vp.due_sources(row, NOW + timedelta(hours=14)) == []
        assert vp.due_sources(row, NOW + timedelta(hours=15)) == ["base"]

    @pytest.mark.parametrize("failure", ["stale", "never", "blank", "holdings"])
    def test_failed_funds_do_not_displace_routine_work(self, failure):
        retry = {str(990000 + i): self.row(92, fetched_days=90) for i in range(120)}
        if failure == "never":
            retry = {c: {"fetched_at": "", "classified_on": "2026-11-11"} for c in retry}
        if failure == "blank":
            for row in retry.values():
                row["facts"]["latest_nav_date"] = ""
        if failure == "holdings":
            retry = {c: {**self.row(8), "holdings_fetched_at": vp.format_ts(NOW - timedelta(days=90))}
                     for c in retry}
        normal = {str(991000 + i): self.row(8) for i in range(51)}
        for row in normal.values():
            row["holdings_fetched_at"] = vp.format_ts(NOW - timedelta(days=29))
        rows = {**retry, **normal}
        today = vp.due_order(rows, rows, NOW)
        assert today == vp.due_order(dict(reversed(list(rows.items()))), rows, NOW)
        tomorrow = vp.due_order(rows, rows, NOW + timedelta(days=1))
        assert set(today[:51]) == set(tomorrow[:51]) == set(normal)
        assert set(today[51:120]) | set(tomorrow[51:120]) == set(retry)

    @pytest.mark.parametrize("size", [0, 1, 2, 3, 7, 119, 120, 121])
    def test_retry_order_covers_every_code_with_one_slot_and_with_half(self, size):
        codes = list(range(size))
        orders = [vp._retry_order(codes, AS_OF + timedelta(days=i)) for i in range(size + 1)]
        assert all(sorted(order) == codes for order in orders)
        assert orders[-1] == orders[0]
        assert sorted(order[0] for order in orders[:-1]) == codes
        half = (size + 1) // 2
        assert all(set(a[:half] + b[:half]) == set(codes) for a, b in zip(orders, orders[1:]))

    def test_variable_budget_changes_only_the_length_of_the_retry_prefix(self):
        rows = {str(990000 + i): {"fetched_at": "", "classified_on": "2026-11-11"} for i in range(120)}
        reference = vp.due_order(rows, rows, NOW)
        for limit in (0, 1, 2, 3, 59, 60, 61, 119, 120):
            order, stats = vp._refresh_plan(rows, rows, NOW, limit)
            assert order == reference and stats["by_priority"]["retry"]["picked"] == limit
        # 名单不变,即使每天只有 1～3 个名额,连续 120 天内每只至少轮到一次。
        seen = set()
        for day in range(len(rows)):
            limit = 1 + day % 3
            order, _ = vp._refresh_plan(rows, rows, NOW + timedelta(days=day), limit)
            seen.update(order[:limit])
        assert seen == set(rows)
        assert vp.due_order(rows, rows, NOW + timedelta(hours=14)) == reference
        assert vp.due_order(rows, rows, NOW + timedelta(hours=15)) == vp.due_order(rows, rows, NOW + timedelta(days=1))

    def test_same_day_old_replies_still_count_without_duplicate_requests(self, tmp_path, capsys):
        codes = ["990031", "990032", "990033"]
        _seed(tmp_path, [(c, "测试指数", "sh000300", "INDEX") for c in codes])
        response = {c: {"FCODE": c, "FTYPE": "指数型-股票", "SHORTNAME": "测试指数",
                        "FSRQ": (AS_OF - timedelta(days=age)).isoformat()}
                    for c, age in zip(codes, (35, 35, 200))}
        session = FakeSession(response)

        def run(at, limit):
            session.calls.clear()
            assert vp.cmd_refresh(_args(tmp_path, max=limit), clock=lambda: at, session=session,
                                  sleep=lambda _: None) == 0
            return json.loads(capsys.readouterr().out)

        run(NOW - timedelta(days=1), 3)
        first = run(NOW, 2)
        assert first["expired_total"] == first["due"] == 3 and first["picked"] == 2
        second = run(NOW, 120)
        assert second["expired_total"] == 3 and second["due"] == second["picked"] == 1
        assert session.calls == [("FundBaseTypeInformation.ashx", codes[2])]
        third = run(NOW, 120)
        assert third["expired_total"] == 3 and third["due"] == 0 and not session.calls
        assert sum(group["due"] for group in third["by_priority"].values()) == 0

    def test_deadlines_and_counts_use_the_same_selection(self):
        rows = {str(990000 + i): self.row(age)
                for i, age in enumerate([30, 26, 31, 60, 61, 200, 29, 29, 29, 8])}
        for i, value in enumerate(["", None, "坏日期"], 6):
            rows[str(990000 + i)]["facts"]["latest_nav_date"] = value
        rows["990009"]["detail_fetched_at"] = vp.format_ts(NOW - timedelta(days=102))
        rows["990010"] = {"fetched_at": "", "classified_on": "2026-11-11"}
        names = {**rows, "990011": {}}
        order, stats = vp._refresh_plan(names, rows, NOW, 3)
        assert order[:6] == ["990000", "990001", "990002", "990003", "990011", "990009"]
        assert stats["expired_total"] == 4 and stats["never_fetched"] == 2
        counts = stats["by_priority"]
        assert counts["expiring"] == {"due": 2, "picked": 2, "deferred": 0}
        assert counts["expired"] == {"due": 2, "picked": 1, "deferred": 1}
        assert counts["initial"] == counts["routine"] == {"due": 1, "picked": 0, "deferred": 1}
        assert counts["retry"] == {"due": 6, "picked": 0, "deferred": 6}
        assert len(set(order)) == len(names) == sum(v["due"] for v in counts.values())

    def test_waiter_reads_updated_file_after_process_lock(self, tmp_path, monkeypatch, capsys):
        """另一个进程持锁发布新资料。明确测到锁冲突后才放行,不用耗时猜先后顺序。"""
        fcntl = pytest.importorskip("fcntl")
        code = "990021"
        _seed(tmp_path, [(code, "测试指数", "sh000300", "INDEX")])
        response = {code: {"FCODE": code, "FTYPE": "指数型-股票", "SHORTNAME": "测试指数",
                           "FSRQ": "2026-11-11"}}
        vp.cmd_refresh(_args(tmp_path), clock=lambda: NOW, session=FakeSession(response), sleep=lambda _: None)
        capsys.readouterr()
        path = tmp_path / "valuation_profile.json"
        lock = tmp_path / "valuation_profile.json.lock"
        staged = tmp_path / "fresh.json"
        path.replace(staged)
        holder = """
import fcntl, select, sys
from pathlib import Path
lock, staged, target = map(Path, sys.argv[1:])
with lock.open("a+b") as stream:
    fcntl.flock(stream, fcntl.LOCK_EX)
    sys.stdout.write("ready\\n")
    sys.stdout.flush()
    if not select.select([sys.stdin], [], [], 10)[0] or sys.stdin.read(1) != "1":
        raise SystemExit(1)
    staged.replace(target)
"""
        session = FakeSession(response)
        flock = fcntl.flock
        contended = []
        with subprocess.Popen([sys.executable, "-I", "-B", "-c", holder, lock, staged, path],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
            assert select.select([process.stdout], [], [], 10)[0]
            assert process.stdout.readline() == b"ready\n"

            def probe(fd, mode):
                if mode == fcntl.LOCK_EX and os.fstat(fd).st_ino == lock.stat().st_ino:
                    with pytest.raises(BlockingIOError):
                        flock(fd, mode | fcntl.LOCK_NB)
                    contended.append(True)
                    process.stdin.write(b"1")
                    process.stdin.flush()
                return flock(fd, mode)

            monkeypatch.setattr(fcntl, "flock", probe)
            assert vp.cmd_refresh(_args(tmp_path), clock=lambda: NOW, session=session) == 0
            assert process.wait(timeout=10) == 0
        assert contended == [True] and session.calls == []
        assert json.loads(capsys.readouterr().out)["due"] == 0
        assert profile_store.read_payload(path)["funds"][code]["facts"]["latest_nav_date"] == "2026-11-11"

    def test_retry_after_restart_only_fetches_the_missing_source(self, tmp_path, capsys):
        codes = ["990011", "990012"]
        _seed(tmp_path, [(code, "测试指数", "sh000300", "INDEX") for code in codes])
        base = {code: {"FCODE": code, "FTYPE": "指数型-股票", "SHORTNAME": "测试指数",
                       "FSRQ": (AS_OF - timedelta(days=2)).isoformat()} for code in codes}
        path = tmp_path / "valuation_profile.json"
        vp.cmd_refresh(_args(tmp_path), clock=lambda: NOW, session=FakeSession(base), sleep=lambda _: None)
        capsys.readouterr()
        before = profile_store.read_payload(path)["funds"]
        later = NOW + timedelta(days=24)
        failed = FakeSession(base, broken={codes[0]})
        vp.cmd_refresh(_args(tmp_path, max=1), clock=lambda: later, session=failed, sleep=lambda _: None)
        result = json.loads(capsys.readouterr().out)
        assert result["deferred"] == 1 and list(result["failed"]) == [codes[0]]
        assert result["by_priority"]["expiring"] == {"due": 2, "picked": 1, "deferred": 1}
        assert failed.calls == [("FundBaseTypeInformation.ashx", codes[0])]
        for code, row in profile_store.read_payload(path)["funds"].items():
            assert row["fetched_at"] == before[code]["fetched_at"]
            assert row["facts"]["latest_nav_date"] == base[code]["FSRQ"]
        # 新进程只靠落盘的成功时间与净值日续跑,不需要内存中的失败队列。
        updated = {code: {**base[code], "FSRQ": later.date().isoformat()} for code in codes}
        retry = FakeSession(updated)
        vp.cmd_refresh(_args(tmp_path), clock=lambda: later + timedelta(days=1),
                       session=retry, sleep=lambda _: None)
        result = json.loads(capsys.readouterr().out)
        assert result["fetched"] == 2 and result["deferred"] == 0
        assert retry.calls == [("FundBaseTypeInformation.ashx", code) for code in codes]
        for code, row in profile_store.read_payload(path)["funds"].items():
            assert row["facts"]["latest_nav_date"] == later.date().isoformat()
            assert row["holdings_fetched_at"] == before[code]["holdings_fetched_at"]

    def test_lock_failure_stops_before_fetching_or_rewriting(self, tmp_path, capsys):
        path = tmp_path / "valuation_profile.json"
        path.write_bytes(b"{}")
        (tmp_path / "valuation_profile.json.lock").mkdir()
        assert vp.main(["--data-dir", str(tmp_path), "refresh", "--execute"]) == vp.EXIT_INPUT
        error = capsys.readouterr().err
        assert "加锁" in error and f"errno={errno.EISDIR}" in error
        assert path.read_bytes() == b"{}"

    def test_save_error_reports_errno_and_unexpected_errors_propagate(self, tmp_path, monkeypatch, capsys):
        _seed(tmp_path, [("990022", "测试指数", "sh000300", "INDEX")])
        args = ["--data-dir", str(tmp_path), "refresh", "--execute", "--no-network"]

        def full(*_args):
            raise OSError(errno.ENOSPC, "空间不足")

        monkeypatch.setattr(profile_store, "write_payload", full)
        assert vp.main(args) == vp.EXIT_INPUT
        message = capsys.readouterr().err
        assert "保存" in message and f"errno={errno.ENOSPC}" in message and "空间不足" in message

        def bug(*_args):
            raise NotImplementedError("未覆盖的逻辑")

        monkeypatch.setattr(profile_store, "write_payload", bug)
        with pytest.raises(NotImplementedError, match="未覆盖的逻辑"):
            vp.main(args)


class TestRefreshScript:
    def test_dry_run_neither_fetches_nor_writes(self, tmp_path, capsys):
        _seed(tmp_path, FUNDS)
        session = FakeSession(BASE_INFO, ALLOCATION)
        code = vp.cmd_refresh(_args(tmp_path, execute=False), clock=lambda: NOW, session=session, sleep=lambda s: None)
        out = json.loads(capsys.readouterr().out)
        assert code == 0 and out["result"] == "dry_run" and out["due"] == 2 and out["would_fetch"] == ["000001", "110020"]
        assert out["by_priority"]["initial"] == {"due": 2, "picked": 2, "deferred": 0}
        assert session.calls == [] and not (tmp_path / "valuation_profile.json").exists()
        assert not (tmp_path / "valuation_profile.json.lock").exists()

    def test_execute_fetches_classifies_and_writes(self, tmp_path, capsys):
        _seed(tmp_path, FUNDS)
        session, naps = FakeSession(BASE_INFO, ALLOCATION), []
        code = vp.cmd_refresh(_args(tmp_path), clock=lambda: NOW, session=session, sleep=naps.append)
        out = json.loads(capsys.readouterr().out)
        assert code == 0 and out["result"] == "written" and out["fetched"] == 2 and out["failed"] == {}
        assert out["decisions"] == {"combination": 1, "tracking": 1}
        assert len(session.calls) == 8 and len(naps) == 7 and set(naps) == {vp.REQUEST_SPACING_SECONDS}
        assert out["requests"] == 8
        families = profile_store.allowed_families(tmp_path / "valuation_profile.json")
        assert families == {"110020": "tracking", "000001": "combination"}
        row = profile_store.read_payload(tmp_path / "valuation_profile.json")["funds"]["000001"]
        assert row["facts"]["allocation"] == {"date": "2026-09-30", "stock": 78.21, "bond": 20.82, "fund": None}
        assert row["facts"]["daily_disclosure"] is True and row["facts"]["has_anchor"] is True

    def test_fresh_rows_are_not_refetched_and_budget_is_respected(self, tmp_path, capsys):
        _seed(tmp_path, FUNDS)
        session = FakeSession(BASE_INFO, ALLOCATION)
        vp.cmd_refresh(_args(tmp_path, max=1), clock=lambda: NOW, session=session, sleep=lambda s: None)
        first = json.loads(capsys.readouterr().out)
        assert first["picked"] == 1 and first["unprofiled"] == 1 and {call[1] for call in session.calls} == {"000001"}
        vp.cmd_refresh(_args(tmp_path, max=1), clock=lambda: NOW, session=session, sleep=lambda s: None)
        second = json.loads(capsys.readouterr().out)
        assert second["picked"] == 1 and {call[1] for call in session.calls} == {"000001", "110020"}
        session.calls.clear()
        vp.cmd_refresh(_args(tmp_path), clock=lambda: NOW, session=session, sleep=lambda s: None)
        assert json.loads(capsys.readouterr().out)["due"] == 0 and session.calls == []

    def test_failed_fetch_keeps_the_fund_pending_and_the_rest_going(self, tmp_path, capsys):
        _seed(tmp_path, FUNDS)
        session = FakeSession(BASE_INFO, ALLOCATION, broken={"000001"})
        vp.cmd_refresh(_args(tmp_path), clock=lambda: NOW, session=session, sleep=lambda s: None)
        out = json.loads(capsys.readouterr().out)
        assert out["fetched"] == 1 and list(out["failed"]) == ["000001"]
        assert profile_store.allowed_families(tmp_path / "valuation_profile.json") == {"110020": "tracking", "000001": ""}

    def test_a_busy_endpoint_is_a_failure_not_an_empty_answer(self, tmp_path, capsys):
        """接口回「网络繁忙」不能当成「这只基金没有季报」记下来——那样要 100 天后才会重取。"""
        _seed(tmp_path, FUNDS)
        session = FakeSession(BASE_INFO, ALLOCATION, busy={"000001"})
        vp.cmd_refresh(_args(tmp_path), clock=lambda: NOW, session=session, sleep=lambda s: None)
        out = json.loads(capsys.readouterr().out)
        assert list(out["failed"]) == ["000001"] and "61136403" in out["failed"]["000001"]
        row = profile_store.read_payload(tmp_path / "valuation_profile.json")["funds"]["000001"]
        assert row["fetched_at"] and row["allocation_fetched_at"] == "", "基本资料取到了,占比没取到:下次还要取"
        assert row["result"]["decision"] == "pending"
        session.busy.clear()
        vp.cmd_refresh(_args(tmp_path), clock=lambda: NOW, session=session, sleep=lambda s: None)
        assert json.loads(capsys.readouterr().out)["picked"] == 1
        assert profile_store.allowed_families(tmp_path / "valuation_profile.json")["000001"] == "combination"

    def test_requests_use_a_generic_client_header(self, tmp_path, capsys):
        _seed(tmp_path, FUNDS[:1])
        session = FakeSession(BASE_INFO, ALLOCATION)
        vp.cmd_refresh(_args(tmp_path), clock=lambda: NOW, session=session, sleep=lambda s: None)
        capsys.readouterr()
        assert all(h == {"User-Agent": "Mozilla/5.0", "Referer": "https://fund.eastmoney.com/"} for h in session.headers)

    def test_a_fund_without_any_quarterly_report_is_remembered_as_such(self, tmp_path, capsys):
        _seed(tmp_path, FUNDS[:1])
        session = FakeSession(BASE_INFO, {})
        vp.cmd_refresh(_args(tmp_path), clock=lambda: NOW, session=session, sleep=lambda s: None)
        capsys.readouterr()
        row = profile_store.read_payload(tmp_path / "valuation_profile.json")["funds"]["110020"]
        assert row["allocation_fetched_at"] and "allocation" not in row["facts"]

    def test_wrong_fund_in_the_response_is_refused(self, tmp_path, capsys):
        _seed(tmp_path, FUNDS[:1])
        session = FakeSession({"110020": {**BASE_INFO["110020"], "FCODE": "999999"}})
        vp.cmd_refresh(_args(tmp_path), clock=lambda: NOW, session=session, sleep=lambda s: None)
        assert list(json.loads(capsys.readouterr().out)["failed"]) == ["110020"]

    def test_funds_no_longer_tracked_are_dropped(self, tmp_path, capsys):
        _seed(tmp_path, FUNDS)
        session = FakeSession(BASE_INFO, ALLOCATION)
        vp.cmd_refresh(_args(tmp_path), clock=lambda: NOW, session=session, sleep=lambda s: None)
        (tmp_path / "users" / "u1" / "funds.json").write_text(json.dumps({"funds": [
            {"code": "110020", "name": "易方达沪深300ETF联接A", "shares": "1", "cost": "1"}]}), encoding="utf-8")
        vp.cmd_refresh(_args(tmp_path, no_network=True), clock=lambda: NOW, session=session, sleep=lambda s: None)
        capsys.readouterr()
        assert set(profile_store.read_payload(tmp_path / "valuation_profile.json")["funds"]) == {"110020"}

    def test_daily_disclosure_rule(self):
        recent = vp.universe.trading_days_before(date(2026, 11, 12), 40)
        assert vp.daily_disclosure({day: 0.1 for day in recent[:15]}, date(2026, 11, 12)) is True
        weekly = {day: 0.1 for day in recent[::5]}
        assert vp.daily_disclosure({**weekly, **{f"2025-0{m}-01": 0.1 for m in range(1, 10)},
                                    **{f"2024-0{m}-01": 0.1 for m in range(1, 10)}}, date(2026, 11, 12)) is False
        assert vp.daily_disclosure({day: 0.1 for day in recent[:10]}, date(2026, 11, 12)) is None
        assert vp.daily_disclosure(None, date(2026, 11, 12)) is None

    def test_unreadable_profile_file_stops_the_refresh(self, tmp_path, capsys):
        _seed(tmp_path, FUNDS)
        (tmp_path / "valuation_profile.json").write_text("{broken", encoding="utf-8")
        assert vp.main(["--data-dir", str(tmp_path), "refresh", "--execute", "--no-network"]) == 3
        assert (tmp_path / "valuation_profile.json").read_text(encoding="utf-8") == "{broken"
        capsys.readouterr()


class TestBuildUp:
    """Review R1-7:建仓期 = 募集结束后 90 个自然日;这一天之前的净值与样本不进训练、不计入晋升资格。"""

    def test_floor_is_ninety_days_after_the_offering_ends(self):
        assert profile.build_up_floor({"issue_end": "2026-08-18"}) == "2026-11-16"
        assert profile.build_up_floor({"issue_end": "2026-08-18 15:00:00"}) == "2026-11-16"
        for facts in ({}, {"issue_end": ""}, {"issue_end": "--"}, None):
            assert profile.build_up_floor(facts) == ""

    def test_store_lists_floors_only_for_funds_with_a_usable_date(self, tmp_path):
        payload = TestStore()._payload()
        code = next(iter(payload["funds"]))
        payload["funds"][code]["facts"] = {"issue_end": "2026-08-18"}
        payload["funds"]["000002"] = {**payload["funds"][code], "facts": {}}
        path = tmp_path / "valuation_profile.json"
        profile_store.write_payload(payload, path)
        assert profile_store.build_up_floors(path) == {code: "2026-11-16"}
        assert profile_store.build_up_floors(tmp_path / "absent.json") == {}

    def test_training_never_sees_build_up_rows_and_does_not_chain_from_them(self):
        from core.candidate_lab import build_up
        nav = {"A": {"2026-11-13": 0.1, "2026-11-16": 0.2, "2026-11-17": 0.3}, "B": {"2026-11-13": 0.5}}
        floors = {"A": "2026-11-16"}
        masked = build_up.masked_nav(nav, floors)
        assert masked == {"A": {"2026-11-16": 0.2, "2026-11-17": 0.3}, "B": {"2026-11-13": 0.5}}
        assert nav["A"]["2026-11-13"] == 0.1, "落盘用的那份不改"
        assert build_up.summary(nav, floors) == {"funds": 1, "rows": 1}
        assert build_up.masked_nav(nav, {}) is nav and build_up.masked_nav(nav, {"B": "2026-01-01"}) is nav
        previous = {"generation": 3, "funds": {
            "A": {"lab_combo_core": {"weights": {"x": 1.0}, "first": "2026-08-20"},
                  "lab_track_beta": {"beta": 0.9, "first": "2026-11-16"}},
            "B": {"lab_combo_core": {"weights": {"x": 1.0}, "first": "2026-01-05"}}},
            "rejected": {"A": {"lab_combo_ext": {"rejected": ["cap"], "first": "2026-08-20"}}}}
        cleaned = build_up.clean_previous(previous, floors)
        assert cleaned["funds"]["A"] == {"lab_track_beta": {"beta": 0.9, "first": "2026-11-16"}}, \
            "含建仓期数据学出来的参数不当起点;建仓期之后学的照用"
        assert cleaned["rejected"]["A"] == {} and cleaned["funds"]["B"] == previous["funds"]["B"]
        assert cleaned["generation"] == 3 and "lab_combo_core" in previous["funds"]["A"], "不改传入的那份"
        assert build_up.clean_previous(previous, {}) is previous and build_up.clean_previous(None, floors) is None

    def test_nightly_training_inputs_follow_the_profile_file(self, tmp_path):
        import importlib.util
        spec = importlib.util.spec_from_file_location("lab_script_for_build_up", ROOT / "scripts" / "candidate_lab.py")
        lab = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(lab)
        nav = {"110020": {"2026-11-13": 0.1, "2026-11-17": 0.3}}
        same_nav, same_prev, info = lab.train_inputs(tmp_path, nav, None)
        assert same_nav is nav and same_prev is None and info == {"profile": "missing", "funds": 0, "rows": 0}
        payload = TestStore()._payload()
        payload["funds"] = {"110020": {**next(iter(payload["funds"].values())), "facts": {"issue_end": "2026-08-18"}}}
        profile_store.write_payload(payload, tmp_path / "valuation_profile.json")
        masked, _prev, info = lab.train_inputs(tmp_path, nav, None)
        assert masked == {"110020": {"2026-11-17": 0.3}} and info == {"profile": "ok", "funds": 1, "rows": 1}
        (tmp_path / "valuation_profile.json").write_text("{broken", encoding="utf-8")
        same_nav, _prev, info = lab.train_inputs(tmp_path, nav, None)
        assert same_nav is nav and info["profile"] == "unreadable", "读不懂:不遮,照实写进汇总"


class TestReadErrors:
    def test_a_path_that_cannot_be_read_counts_as_unreadable(self, tmp_path):
        """Review R1-11:路径是个目录、没有权限这类读取错误,与读不懂同样处理,不让异常漏出去。"""
        path = tmp_path / "valuation_profile.json"
        path.mkdir()
        for reader in (profile_store.read_payload, profile_store.allowed_families, profile_store.build_up_floors):
            with pytest.raises(profile_store.ProfileFormatError):
                reader(path)


class TestPerSourceRefresh:
    """Review R1-12:基本资料 28 天、季报占比 100 天,各到各的期、各取各的。"""

    def _fresh(self, tmp_path, capsys):
        _seed(tmp_path, FUNDS)
        vp.cmd_refresh(_args(tmp_path), clock=lambda: NOW, session=FakeSession(BASE_INFO, ALLOCATION),
                       sleep=lambda s: None)
        capsys.readouterr()

    def test_only_the_expired_source_is_fetched(self, tmp_path, capsys):
        self._fresh(tmp_path, capsys)
        later = NOW + timedelta(days=29)
        session = FakeSession(BASE_INFO, ALLOCATION)
        vp.cmd_refresh(_args(tmp_path), clock=lambda: later, session=session, sleep=lambda s: None)
        out = json.loads(capsys.readouterr().out)
        assert {call[0] for call in session.calls} == {"FundBaseTypeInformation.ashx", "FundMNInverstPosition"}, \
            "季报占比与产品档案还没到 100 天,不取;基本资料与披露持仓 28 天到期"
        assert out["requests"] == 4 and out["fetched"] == 2
        row = profile_store.read_payload(tmp_path / "valuation_profile.json")["funds"]["000001"]
        assert row["fetched_at"] != row["allocation_fetched_at"], "只更新取到的那一类的时间"
        much_later = NOW + timedelta(days=101)
        session = FakeSession(BASE_INFO, ALLOCATION)
        vp.cmd_refresh(_args(tmp_path), clock=lambda: much_later, session=session, sleep=lambda s: None)
        capsys.readouterr()
        assert sorted({call[0] for call in session.calls}) == [
            "FundBaseTypeInformation.ashx", "FundMNAssetAllocationNew", "FundMNDetailInformation",
            "FundMNInverstPosition"]

    def test_one_failed_source_does_not_refetch_the_fresh_one(self, tmp_path, capsys):
        _seed(tmp_path, FUNDS)
        vp.cmd_refresh(_args(tmp_path), clock=lambda: NOW, session=FakeSession(BASE_INFO, ALLOCATION, busy={"000001"}),
                       sleep=lambda s: None)
        first = json.loads(capsys.readouterr().out)
        assert first["failed"] == {"000001": "allocation: 资产配置接口报错(ErrCode=61136403)"}
        row = profile_store.read_payload(tmp_path / "valuation_profile.json")["funds"]["000001"]
        assert row["fetched_at"] and row["allocation_fetched_at"] == "", "基本资料取到了:时间照记;季报没取到:不记"
        session = FakeSession(BASE_INFO, ALLOCATION)
        vp.cmd_refresh(_args(tmp_path), clock=lambda: NOW + timedelta(hours=1), session=session, sleep=lambda s: None)
        capsys.readouterr()
        assert session.calls == [("FundMNAssetAllocationNew", "000001")], "下次只补取失败的那一类"

    def test_due_sources_and_order(self):
        fresh = {"fetched_at": vp.format_ts(NOW), "allocation_fetched_at": vp.format_ts(NOW),
                 "detail_fetched_at": vp.format_ts(NOW), "holdings_fetched_at": vp.format_ts(NOW)}
        everything = ["base", "allocation", "detail", "holdings"]
        assert vp.due_sources(fresh, NOW + timedelta(days=27)) == []
        assert vp.due_sources(fresh, NOW + timedelta(days=28)) == ["base", "holdings"]
        assert vp.due_sources(fresh, NOW + timedelta(days=100)) == everything
        assert vp.due_sources({}, NOW) == everything and vp.due_sources(None, NOW) == everything
        legacy = {key: value for key, value in fresh.items() if key != "detail_fetched_at"}
        assert vp.due_sources(legacy, NOW) == ["detail"], "产品档案从没取过:只补这一类"
        funds = {"A": fresh, "B": {**fresh, "allocation_fetched_at": ""},
                 "C": {**fresh, "fetched_at": vp.format_ts(NOW - timedelta(days=40))}}
        names = {"A": "a", "B": "b", "C": "c", "D": "d"}
        assert vp.due_order(names, funds, NOW) == ["B", "D", "C"], "从没取过的在前,再按到期资料的新旧"


class TestMoreDimensions:
    """方案 4.1 的其余维度:计价与对冲、披露时滞、份额关系(补做清单 ⑥)。"""

    def test_share_currency_reads_the_suffix_of_the_official_short_name(self):
        for name, currency in [
            ("华夏全球精选股票(QDII)(美元现汇)", "USD"), ("广发纳斯达克100ETF联接(QDII)美元A", "USD"),
            ("南方亚洲美元债(QDII)A(美元现钞)", "USD"), ("某某恒生指数(QDII)港币份额", "HKD"),
            ("南方亚洲美元债债券(QDII)A(人民币)", "CNY"), ("某某美元债A", "CNY"), ("易方达沪深300ETF联接A", "CNY"),
            ("某某港币货币A", "CNY"),
        ]:
            assert profile.share_currency(name) == currency, name
        assert profile.share_currency("") == "unknown"

    def test_foreign_currency_and_hedged_shares_wait(self):
        usd = decide("QDII-普通股票", name="某某全球股票(QDII)美元现汇", session_family="us", anchor="usINX")
        assert usd == ("pending", 2)
        fund = facts("指数型-海外股票", name="某某纳斯达克100指数(QDII)人民币A", session_family="us")
        assert profile.classify(fund, AS_OF)["decision"] == "tracking"
        hedged = profile.classify({**fund, "short_name": "某某纳斯达克100指数(QDII)A(人民币对冲)"}, AS_OF)
        assert (hedged["decision"], hedged["reasons"]) == ("pending", ["fx_hedged_share"])
        assert hedged["dims"]["fx_hedged"] is True and hedged["dims"]["currency"] == "CNY"
        full = profile.classify({**fund, "full_name": "某某纳斯达克100指数证券投资基金(汇率对冲)"}, AS_OF)
        assert full["decision"] == "pending"
        # 境内的「量化对冲」是投资方式,不是汇率对冲;走的是第 7 步
        domestic = profile.classify(facts("混合型-绝对收益", name="某某量化对冲混合A"), AS_OF)
        assert domestic["dims"]["fx_hedged"] is False and (domestic["decision"], domestic["step"]) == ("pending", 7)
        foreign = profile.classify({**fund, "short_name": "某某纳斯达克100指数(QDII)美元A"}, AS_OF)
        assert foreign["reasons"] == ["foreign_currency_share"] and foreign["dims"]["currency"] == "USD"

    def test_official_short_name_wins_over_the_local_name(self):
        fund = facts("指数型-海外股票", name="我自己起的名字", session_family="us")
        assert profile.classify({**fund, "short_name": "某某标普500(QDII)美元现汇"}, AS_OF)["decision"] == "pending"
        # Review 第二轮 P2-5:没有正式简称就是未知(待核),不拿本机的展示名推断成人民币份额
        for missing in ({key: value for key, value in fund.items() if key != "short_name"},
                        {**fund, "short_name": "", "name": "自选基金"}):
            result = profile.classify(missing, AS_OF)
            assert result["dims"]["currency"] == "unknown" and result["decision"] == "pending"
            assert "unknown:currency" in result["reasons"]

    def test_disclosure_lag_is_recorded_but_never_decides(self):
        base = facts("指数型-股票")
        for lag, label in [(0, "same_day"), (1, "t1"), (2, "t2"), (None, "unknown"), (3, "unknown"), (True, "unknown")]:
            result = profile.classify({**base, "disclosure_lag": lag}, AS_OF)
            assert result["dims"]["disclosure_lag"] == label and result["decision"] == "tracking"

    def test_share_key_needs_both_the_manager_and_the_legal_name(self):
        facts = {"company_id": "80000229", "full_name": "易方达沪深300交易型开放式指数发起式证券投资基金联接基金"}
        assert profile.share_key(facts) == "80000229|易方达沪深300交易型开放式指数发起式证券投资基金联接基金"
        assert profile.share_key({**facts, "company_id": ""}) == "" and profile.share_key({"full_name": "x"}) == ""
        assert profile.share_key(None) == ""

    def test_share_groups_come_from_the_product_file_not_from_name_suffixes(self, tmp_path):
        row = next(iter(TestStore()._payload()["funds"].values()))
        same = {"company_id": "80000229", "full_name": "某某沪深300联接基金"}
        payload = {"schema": 1, "updated_at": "t", "rules": profile.RULES_VERSION, "funds": {
            "110020": {**row, "facts": same}, "007339": {**row, "facts": same},
            "000001": {**row, "facts": {"company_id": "80000222", "full_name": "另一只基金"}},
            "000002": {**row, "name": "某某沪深300联接C", "facts": {}},        # 名字像,但资料没取到:不归组
        }}
        path = tmp_path / "valuation_profile.json"
        profile_store.write_payload(payload, path)
        assert profile_store.share_groups(path) == {"80000229|某某沪深300联接基金": ["007339", "110020"]}
        assert profile_store.portfolio_of(path) == {"007339": "007339", "110020": "007339"}
        assert profile_store.share_groups(tmp_path / "absent.json") == {}

    def test_optional_detail_stamp_is_accepted_and_typed(self, tmp_path):
        payload = TestStore()._payload()
        code = next(iter(payload["funds"]))
        payload["funds"][code]["detail_fetched_at"] = "t"
        profile_store.write_payload(payload, tmp_path / "a.json")
        payload["funds"][code]["detail_fetched_at"] = 5
        with pytest.raises(profile_store.ProfileFormatError):
            profile_store.parse(payload)
        payload["funds"][code]["detail_fetched_at"] = "t"
        payload["funds"][code]["other"] = "x"
        with pytest.raises(profile_store.ProfileFormatError):
            profile_store.parse(payload)

    def test_refresh_stores_the_product_file_and_reports_share_groups(self, tmp_path, capsys):
        funds = [*FUNDS, ("007339", "易方达沪深300ETF联接C", "sh510300", "INDEX")]
        _seed(tmp_path, funds)
        base_info = {**BASE_INFO, "007339": {**BASE_INFO["110020"], "FCODE": "007339", "SHORTNAME": "易方达沪深300ETF联接C"}}
        same = {"FULLNAME": "易方达沪深300交易型开放式指数发起式证券投资基金联接基金", "JJGSID": "80000229",
                "INDEXCODE": "000300", "INDEXNAME": "沪深300指数"}
        session = FakeSession(base_info, ALLOCATION, detail={"110020": same, "007339": same})
        vp.cmd_refresh(_args(tmp_path), clock=lambda: NOW, session=session, sleep=lambda s: None)
        out = json.loads(capsys.readouterr().out)
        assert out["share_groups"] == 1 and out["failed"] == {}
        path = tmp_path / "valuation_profile.json"
        row = profile_store.read_payload(path)["funds"]["110020"]
        assert row["facts"]["index_code"] == "000300" and row["facts"]["company_id"] == "80000229"
        assert row["detail_fetched_at"] and row["result"]["dims"]["share_key"].startswith("80000229|")
        assert profile_store.share_groups(path) == {
            "80000229|易方达沪深300交易型开放式指数发起式证券投资基金联接基金": ["007339", "110020"]}

    def test_disclosure_lag_comes_from_the_booking_ledger_and_the_official_type(self, tmp_path):
        """v1.16.0:披露时滞读入账账本、看一眼记录与正式类型(``core/disclosure_timing.py``),不再读旧的攒样本文件。"""
        from core import disclosure_timing

        def tables():
            return disclosure_timing.offline_tables(tmp_path, AS_OF)

        assert vp.disclosure_lag(tables(), "110020") is None, "什么依据都没有"
        assert vp.disclosure_lag(tables(), "110020", {"ftype": "指数型-股票"}, "易方达沪深300ETF联接A") == 0
        assert vp.disclosure_lag(tables(), "270042", {"ftype": "指数型-海外股票", "index_name": "纳斯达克100指数"}) == 1
        assert vp.disclosure_lag(tables(), "005216", {"ftype": "FOF-稳健型"}) is None, "基金中基金不给起步档"
        (tmp_path / "disclosure_lag.json").write_text("{broken", encoding="utf-8")
        assert vp.disclosure_lag(tables(), "110020") is None, "看一眼记录读不懂,按没有处理"
        days = [date(2026, 11, d) for d in (3, 4, 5, 6, 9, 10, 11)]
        events = [{"nav_date": a.isoformat(), "booked_date": b.isoformat()} for a, b in zip(days, days[2:])]
        (tmp_path / "nav_confirm_log.json").write_text(
            json.dumps({"funds": {"005216": {"events": events}}}), encoding="utf-8")
        assert vp.disclosure_lag(tables(), "005216", {"ftype": "FOF-稳健型"}) == 2, "入账账本五条都是隔两个交易日"
        assert vp.disclosure_lag("junk", "005216") is None, "表读不出不抛错"


class TestHoldings:
    """每季持仓刷新与持仓指纹(方案 8.1,补做清单 ⑦)。"""

    STOCKS = [{"GPDM": "300308", "GPJC": "中际旭创", "JZBL": "5.26"}, {"GPDM": "688361", "GPJC": "中科飞测", "JZBL": "5.1"},
              {"GPDM": "", "JZBL": "1"}, {"GPDM": "600519", "JZBL": "--"}, "junk"]

    def test_fingerprint_changes_with_the_report_the_names_or_the_weights(self):
        base = profile.holdings_fingerprint("2026-09-30", [["300308", 5.26], ["688361", 5.1]], [], [["019827", 7.36]])
        assert len(base) == 16
        assert base == profile.holdings_fingerprint("2026-09-30 00:00:00", [["688361", 5.1], ["300308", 5.26]], [],
                                                    [["019827", 7.36]]), "顺序、日期后面的时分秒不影响"
        for other in (
            profile.holdings_fingerprint("2026-12-31", [["300308", 5.26], ["688361", 5.1]], [], [["019827", 7.36]]),
            profile.holdings_fingerprint("2026-09-30", [["300308", 5.26], ["600519", 5.1]], [], [["019827", 7.36]]),
            profile.holdings_fingerprint("2026-09-30", [["300308", 5.27], ["688361", 5.1]], [], [["019827", 7.36]]),
            profile.holdings_fingerprint("2026-09-30", [["300308", 5.26], ["688361", 5.1]], [["006829", 10.0]], []),
        ):
            assert other != base
        assert profile.holdings_fingerprint("2026-09-30", [["x", "bad"], "junk", ["", 1.0]], None, None) == \
            profile.holdings_fingerprint("2026-09-30", [], [], [])

    def test_fetch_keeps_the_top_ten_and_the_target_etf(self):
        session = FakeSession({}, holdings={"110020": {"date": "2026-09-30", "stocks": self.STOCKS, "etf": "510310",
                                                        "funds": [{"TZJJDM": "006829", "ZJZBL": "10.26"}]}})
        got = vp.fetch_holdings(session, "110020")
        assert got["date"] == "2026-09-30" and got["etf_code"] == "510310"
        assert got["stocks"] == [["300308", 5.26], ["688361", 5.1]] and got["funds"] == [["006829", 10.26]]
        assert got["fingerprint"] == profile.holdings_fingerprint("2026-09-30", got["stocks"], got["funds"], [])
        assert vp.fetch_holdings(FakeSession({}, holdings={"110020": {"date": None}}), "110020") is None

    def test_fetch_records_where_the_top_ten_stocks_trade_without_touching_the_fingerprint(self):
        """v1.16.0:前十大股票在各交易所的只数(官方市场证据);不进持仓指纹,老资料没有这项也不算换了一版。"""
        plain = [{"GPDM": "300308", "JZBL": "5.26"}, {"GPDM": "00700", "JZBL": "5.1"}]
        tagged = [{"GPDM": "300308", "JZBL": "5.26", "NEWTEXCH": "0", "TEXCH": "2"},
                  {"GPDM": "00700", "JZBL": "5.1", "NEWTEXCH": "116", "TEXCH": "5"},
                  {"GPDM": "005930", "JZBL": "--", "NEWTEXCH": "--", "TEXCH": "--"}]
        old = vp.fetch_holdings(FakeSession({}, holdings={"110020": {"date": "2026-09-30", "stocks": plain}}), "110020")
        new = vp.fetch_holdings(FakeSession({}, holdings={"110020": {"date": "2026-09-30", "stocks": tagged}}), "110020")
        assert new["markets"] == {"cn": 1, "hk": 1, "us": 0, "other": 1}
        assert old["markets"] == {"cn": 0, "hk": 0, "us": 0, "other": 2}, "接口没给交易所编号:都记认不出,不猜"
        assert new["fingerprint"] == old["fingerprint"] and new["stocks"] == old["stocks"]

    @pytest.mark.parametrize("key", ["stocks", "funds", "bonds"])
    def test_fetch_rejects_a_holdings_list_that_is_not_a_list(self, key):
        """Review B-4:上游把持仓明细回成对象 / 字符串时,记成这只基金取数失败(原先在切片处抛 KeyError,整批刷新中断)。"""
        for junk in ({"unexpected": "object"}, "junk", 7):
            session = FakeSession({}, holdings={"110020": {"date": "2026-09-30", key: junk}})
            with pytest.raises(vp.base.InputError):
                vp.fetch_holdings(session, "110020")
        got = vp.fetch_holdings(FakeSession({}, holdings={"110020": {"date": "2026-09-30", key: None}}), "110020")
        assert got["stocks"] == [] and got["markets"] == {"cn": 0, "hk": 0, "us": 0, "other": 0}, "没有这一项按空处理"

    def test_refresh_survives_one_fund_with_a_malformed_holdings_reply(self, tmp_path, capsys):
        """Review B-4:一只基金的持仓回包异常,只记这一只失败、保留它的旧资料,其余基金照常刷新并落盘。"""
        _seed(tmp_path, FUNDS)
        codes = sorted(row[0] for row in FUNDS)
        good = {code: {"date": "2026-06-30", "stocks": self.STOCKS[:1]} for code in codes}
        vp.cmd_refresh(_args(tmp_path), clock=lambda: NOW, session=FakeSession(BASE_INFO, ALLOCATION, holdings=good),
                       sleep=lambda s: None)
        capsys.readouterr()
        path = tmp_path / "valuation_profile.json"
        before = profile_store.read_payload(path)["funds"]
        victim = codes[0]
        later = NOW + timedelta(days=29)
        bad = {code: {"date": "2026-09-30", "stocks": self.STOCKS[:2]} for code in codes}
        bad[victim] = {"date": "2026-09-30", "stocks": {"unexpected": "object"}}
        vp.cmd_refresh(_args(tmp_path), clock=lambda: later, session=FakeSession(BASE_INFO, ALLOCATION, holdings=bad),
                       sleep=lambda s: None)
        summary = json.loads(capsys.readouterr().out)
        after = profile_store.read_payload(path)["funds"]
        assert victim in summary["failed"] and "fundStocks" in summary["failed"][victim]
        assert after[victim]["facts"]["holdings"] == before[victim]["facts"]["holdings"], "旧资料保留"
        others = [code for code in codes if code != victim]
        assert others and all(after[code]["facts"]["holdings"]["date"] == "2026-09-30" for code in others)

    def test_a_new_report_records_the_change_and_keeps_it_until_the_next_one(self):
        first = {"date": "2026-06-30", "fingerprint": "a" * 16}
        second = {"date": "2026-09-30", "fingerprint": "b" * 16}
        assert vp.merge_holdings(None, first, AS_OF) == first
        assert vp.merge_holdings(first, dict(first), AS_OF) == first, "没变:不记变化"
        changed = vp.merge_holdings(first, second, AS_OF)
        assert changed == {**second, "previous_fingerprint": "a" * 16, "changed_on": AS_OF.isoformat()}
        later = vp.merge_holdings(changed, dict(second), date(2026, 12, 1))
        assert later == changed, "同一期再取一次:上一版的指纹与发现变化的日子原样带着"

    def test_refresh_stores_holdings_and_reports_changes(self, tmp_path, capsys):
        _seed(tmp_path, FUNDS)
        old = {"000001": {"date": "2026-06-30", "stocks": self.STOCKS[:1]}}
        vp.cmd_refresh(_args(tmp_path), clock=lambda: NOW, session=FakeSession(BASE_INFO, ALLOCATION, holdings=old),
                       sleep=lambda s: None)
        first = json.loads(capsys.readouterr().out)
        assert first["holdings_changed"] == []
        path = tmp_path / "valuation_profile.json"
        row = profile_store.read_payload(path)["funds"]["000001"]
        assert row["facts"]["holdings"]["date"] == "2026-06-30" and row["holdings_fetched_at"]
        assert row["result"]["dims"]["holdings_fingerprint"] == row["facts"]["holdings"]["fingerprint"]
        new = {"000001": {"date": "2026-09-30", "stocks": self.STOCKS[:2]}}
        later = NOW + timedelta(days=29)
        vp.cmd_refresh(_args(tmp_path), clock=lambda: later, session=FakeSession(BASE_INFO, ALLOCATION, holdings=new),
                       sleep=lambda s: None)
        second = json.loads(capsys.readouterr().out)
        assert second["holdings_changed"] == ["000001"]
        holdings = profile_store.read_payload(path)["funds"]["000001"]["facts"]["holdings"]
        assert holdings["previous_fingerprint"] == row["facts"]["holdings"]["fingerprint"]
        assert holdings["changed_on"] == later.astimezone(timezone(timedelta(hours=8))).date().isoformat()
        plain = profile.classify(facts("混合型-偏股"), AS_OF)
        with_holdings = profile.classify(facts("混合型-偏股", holdings=holdings), AS_OF)
        assert with_holdings["decision"] == plain["decision"] == "combination", "持仓与指纹不参与判定"
        assert with_holdings["dims"]["holdings_fingerprint"] == holdings["fingerprint"]


def test_mutual_ready_profile_only_uses_admin_classification(tmp_path, capsys):
    code = "968997"
    _seed(tmp_path, [(code, "示例人民币", "usNDX", "INDEX")])
    cache_path = tmp_path / "quant_engine_cache.json"
    cache = json.loads(cache_path.read_text())
    cache[code]["strategy"].update(anchor_source="manual", fx_hedged=True)
    cache[code]["actual"] = {"date": "2026-11-11", "official_source": "hk_mutual", "nav": "1.12"}
    path = tmp_path / "valuation_profile.json"
    # 境内实例保留改登记前的完整历史。新登记的实例缺历史时，不能借用旧实例。
    previous = LabStore(tmp_path).load_nav_history()
    us = LabStore(tmp_path, vp.overseas.LABS["us"].store_name)
    for family, history_ready in ((None, False), ("combination", False), ("combination", True)):
        if history_ready:
            us.save_nav_history(previous, NOW)
        cache[code]["strategy"]["mutual_family"] = family
        cache_path.write_text(json.dumps(cache))
        vp.cmd_refresh(_args(tmp_path), clock=lambda: NOW, session=FakeSession({}, {}), sleep=lambda s: None)
        summary = json.loads(capsys.readouterr().out)
        assert summary["classified"] == 1 and not summary["picked"]
        row = profile_store.read_payload(path)["funds"][code]
        assert row["result"]["decision"] == (family if history_ready else profile.DECISION_PENDING)
        assert row["result"]["dims"]["fx_hedged"] is True


def test_nav_only_excluded_from_refresh_without_erasing_old_profile(tmp_path, capsys):
    code = "968998"
    _seed(tmp_path, [*FUNDS, (code, "示例分派", "", "")])
    path = tmp_path / "valuation_profile.json"
    session = FakeSession(BASE_INFO, ALLOCATION)
    vp.cmd_refresh(_args(tmp_path), clock=lambda: NOW, session=session, sleep=lambda s: None)
    result = json.loads(capsys.readouterr().out)
    assert result["funds"] == len(FUNDS) and code not in result["failed"]
    payload = profile_store.read_payload(path)
    assert code not in payload["funds"]
    original = payload["funds"][FUNDS[0][0]]
    payload["funds"][code] = original
    profile_store.write_payload(payload, path)
    vp.cmd_refresh(_args(tmp_path, no_network=True), clock=lambda: NOW, session=session, sleep=lambda s: None)
    assert json.loads(capsys.readouterr().out)["classified"] == len(FUNDS)
    assert profile_store.read_payload(path)["funds"][code] == original
