"""core.data 借自 x2rr/funds 思路新增的两个接口的解析层测试。

锁住的不变量:
- search_funds:空关键字短路 [],上游 Datas 缺/非列表时安全返回 [],只收场外可申购基金,取 limit 条
- get_fund_holdings:校验 6 位数字代码,字段映射(GPDM/GPJC/JZBL/PCTNVCHG/INDEXNAME/
  NEWTEXCH/TEXCH),
  上游 Success=false 不缓存空响应,正常响应日级缓存命中。
- iPhone UA + appType=ttjj 的请求拼装(实测要点,以防未来误改回 Chrome UA 触发风控)
"""

import pytest

from core.data import FETCHER, _holding_stock_quote_identity


class _FakeResp:
    def __init__(self, payload, status_code=200):
        import json as _json
        self._payload = payload
        self.status_code = status_code
        # 在解析前 data.py 会先看 r.content 的长度做 256KB 上限挡;给真实长度
        self.content = _json.dumps(payload).encode("utf-8")
        self.text = _json.dumps(payload, ensure_ascii=False)

    def json(self):
        return self._payload


# ─── search_funds ───────────────────────────────────────────────


class TestSearchFunds:
    def test_empty_keyword_short_circuits(self, monkeypatch):
        called = {"hit": False}

        def _spy(*a, **kw):
            called["hit"] = True
            return _FakeResp({"Datas": []})

        monkeypatch.setattr(FETCHER.session, "get", _spy)
        assert FETCHER.search_funds("") == []
        assert FETCHER.search_funds("   ") == []
        assert called["hit"] is False, "空关键字必须短路,不能打上游"

    @staticmethod
    def _fund(code, name, *, ftype="指数型-海外股票", minsg="10.0", dwjz=None, fsrq=None):
        """上游基金条目(按 2026-10 实测字段):场外基金有 MINSG,场内 ETF 为空串;
        DWJZ / FSRQ 为最新单位净值与净值日(实测 DWJZ 为数字)。"""
        return {"CODE": code, "NAME": name, "CATEGORY": 700, "CATEGORYDESC": "基金",
                "FundBaseInfo": {"FCODE": code, "FTYPE": ftype, "MINSG": minsg, "DWJZ": dwjz, "FSRQ": fsrq}}

    def test_parses_results_and_respects_limit(self, monkeypatch):
        payload = {"Datas": [
            self._fund("270042", "广发纳斯达克100ETF联接人民币(QDII)A"),
            self._fund("008971", "大成纳斯达克100ETF联接(QDII)C"),
            self._fund("160213", "国泰纳斯达克100指数"),
        ]}
        monkeypatch.setattr(FETCHER.session, "get", lambda *a, **kw: _FakeResp(payload))
        out = FETCHER.search_funds("纳指", limit=2)
        assert len(out) == 2
        assert out[0] == {"code": "270042", "name": "广发纳斯达克100ETF联接人民币(QDII)A",
                          "category": "指数型-海外股票"}

    def test_excludes_exchange_only_funds_but_keeps_lof_and_otc(self, monkeypatch):

        payload = {"Datas": [
            self._fund("513100", "纳指ETF国泰", minsg=""),
            self._fund("159941", "纳指ETF广发", minsg=""),
            self._fund("158042", "恒生科技ETF富国", minsg=""),
            self._fund("520570", "恒生科技ETF南方", minsg=""),
            self._fund("160213", "国泰纳斯达克100指数"),                  # 深市 LOF,可场外申购
            self._fund("501025", "鹏华中证香港银行指数(LOF)A", ftype="指数型-股票"),
            self._fund("022005", "广发恒生科技ETF联接(QDII)F", minsg="1.0"),
        ]}
        monkeypatch.setattr(FETCHER.session, "get", lambda *a, **kw: _FakeResp(payload))
        out = FETCHER.search_funds("纳指", limit=3)
        assert [item["code"] for item in out] == ["160213", "501025", "022005"]

    def test_excludes_non_fund_results(self, monkeypatch):
        """股票 / 债券 / 期权与基金同码时上游一并返回(如 002963 豪尔赛),没有 FundBaseInfo。"""
        payload = {"Datas": [
            self._fund("002963", "易方达黄金ETF联接C", ftype="指数型-其他"),
            {"CODE": "002963", "NAME": "豪尔赛", "CATEGORY": 1, "CATEGORYDESC": "沪深A股", "FundBaseInfo": None},
            {"CODE": "10012348", "NAME": "500ETF购10月7500", "CATEGORYDESC": "期权"},
        ]}
        monkeypatch.setattr(FETCHER.session, "get", lambda *a, **kw: _FakeResp(payload))
        out = FETCHER.search_funds("002963")
        assert out == [{"code": "002963", "name": "易方达黄金ETF联接C", "category": "指数型-其他"}]

    def test_carries_latest_official_nav_only_when_valid(self, monkeypatch):
        """加持仓按持有金额折算份额要用最新官方净值:透传上游 DWJZ / FSRQ,非法值不带。"""
        payload = {"Datas": [
            self._fund("160719", "嘉实黄金", ftype="QDII-商品", dwjz=1.82, fsrq="2026-10-08"),
            self._fund("000929", "博时黄金D", dwjz="1.2345", fsrq="2026-10-09"),
            self._fund("270042", "缺净值日", dwjz=1.5, fsrq=None),
            self._fund("008971", "非法净值", dwjz="abc", fsrq="2026-10-09"),
            self._fund("160213", "非正净值", dwjz=0, fsrq="2026-10-09"),
            self._fund("501025", "布尔净值", dwjz=True, fsrq="2026-10-09"),
            self._fund("022005", "非有限净值", dwjz=float("nan"), fsrq="2026-10-09"),
            self._fund("000001", "日期格式不符", dwjz=1.1, fsrq="10/09/2026"),
        ]}
        monkeypatch.setattr(FETCHER.session, "get", lambda *a, **kw: _FakeResp(payload))
        out = FETCHER.search_funds("黄金", limit=10)
        assert out[0] == {"code": "160719", "name": "嘉实黄金", "category": "QDII-商品",
                          "nav": "1.82", "nav_date": "2026-10-08"}
        assert (out[1]["nav"], out[1]["nav_date"]) == ("1.2345", "2026-10-09")
        assert len(out) == 8 and all("nav" not in item and "nav_date" not in item for item in out[2:])

    def test_non_string_upstream_fields_do_not_break_search(self, monkeypatch):
        """fable 终审 P3-2:上游字段偶发返回数字时按字符串处理，不让整次搜索失败。"""
        payload = {"Datas": [
            {**self._fund("270042", "广发纳斯达克100ETF联接人民币(QDII)A"), "CODE": 270042},
            {"CODE": "160213", "NAME": 160213, "CATEGORYDESC": 700,
             "FundBaseInfo": {"FCODE": "160213", "FTYPE": None, "MINSG": "10.0"}},
        ]}
        monkeypatch.setattr(FETCHER.session, "get", lambda *a, **kw: _FakeResp(payload))
        out = FETCHER.search_funds("纳指")
        assert [(item["code"], item["name"], item["category"]) for item in out] == [
            ("270042", "广发纳斯达克100ETF联接人民币(QDII)A", "指数型-海外股票"),
            ("160213", "160213", "700"),
        ]

    def test_drops_items_missing_code_or_name(self, monkeypatch):
        payload = {"Datas": [
            {**self._fund("", "无代码"), "CODE": ""},
            {**self._fund("123456", ""), "NAME": ""},
            self._fund("270042", "广发纳斯达克100ETF联接人民币(QDII)A"),
        ]}
        monkeypatch.setattr(FETCHER.session, "get", lambda *a, **kw: _FakeResp(payload))
        out = FETCHER.search_funds("test")
        assert len(out) == 1 and out[0]["code"] == "270042"

    @pytest.mark.parametrize("payload", [["unexpected"], "oops", 7, True, {"Datas": "bad"}, {"Datas": None}])
    def test_non_object_upstream_payload_returns_empty(self, monkeypatch, payload):
        """fable 复审 P3-A:上游 JSON 顶层不是对象或 Datas 不是列表时返回空，不让整次搜索失败。"""
        monkeypatch.setattr(FETCHER.session, "get", lambda *a, **kw: _FakeResp(payload))
        assert FETCHER.search_funds("纳指") == []

    def test_upstream_exception_returns_empty(self, monkeypatch):
        def _boom(*a, **kw):
            raise RuntimeError("network down")
        monkeypatch.setattr(FETCHER.session, "get", _boom)
        assert FETCHER.search_funds("any") == []


# ─── get_fund_holdings ─────────────────────────────────────────


class TestFundHoldings:
    def setup_method(self):
        # 每个测试前清掉 holdings 缓存,避免 setup 命中前一个 test 的写入
        codes_to_clear = [k for k in list(FETCHER._holdings_cache._d.keys()) if k.startswith("holdings:")]
        for k in codes_to_clear:
            del FETCHER._holdings_cache[k]
        quote_keys = [k for k in list(FETCHER._stock_quote_cache._d.keys()) if k.startswith("stock_quote:")]
        for k in quote_keys:
            del FETCHER._stock_quote_cache[k]

    @pytest.fixture(autouse=True)
    def _stub_prices(self, monkeypatch):
        # holdings 现在合并实时行情(get_prices),要让 spy 只算 holdings 接口的 RT,
        # 把 get_prices 短路成空 dict;否则 calls 计数会被 gtimg 调用污染。
        monkeypatch.setattr(FETCHER, "get_prices", lambda codes: {})

    def test_invalid_code_short_circuits(self, monkeypatch):
        called = {"hit": False}
        monkeypatch.setattr(FETCHER.session, "get", lambda *a, **kw: (called.__setitem__("hit", True), _FakeResp({"Datas": {}}))[1])
        # v1.9.40:非法代码从没打上游 → unavailable(与"上游给了 0 行"的 ok 区分)
        unavailable = {"stocks": [], "fetch_status": "unavailable", "source_count": 0, "parsed_count": 0}
        assert FETCHER.get_fund_holdings("abc") == unavailable
        assert FETCHER.get_fund_holdings("12345") == unavailable  # 5 位
        assert FETCHER.get_fund_holdings("") == unavailable
        assert called["hit"] is False, "非 6 位数字必须短路,挡 SSRF 拼接面"

    def test_request_uses_iphone_ua_and_apptype(self, monkeypatch):
        captured = {}

        def _capture(url, **kwargs):
            captured["url"] = url
            captured["params"] = kwargs.get("params")
            captured["headers"] = kwargs.get("headers")
            return _FakeResp({"Datas": {"fundStocks": []}})

        monkeypatch.setattr(FETCHER.session, "get", _capture)
        FETCHER.get_fund_holdings("161725")
        assert "FundMNInverstPosition" in captured["url"]
        assert captured["params"]["appType"] == "ttjj"
        assert "iPhone" in captured["headers"]["User-Agent"], "必须用 iPhone UA,Chrome UA 会被风控拒"

    def test_parses_stocks_with_pctnvchg(self, monkeypatch):
        payload = {"Expansion": "2026-06-30", "Datas": {"fundStocks": [
            {"GPDM": "600519", "GPJC": "贵州茅台", "JZBL": "18.33", "PCTNVCHG": "2.95", "PCTNVCHGTYPE": "增持", "INDEXNAME": "食品饮料", "NEWTEXCH": "1", "TEXCH": "1"},
            {"GPDM": "000858", "GPJC": "五粮液", "JZBL": "16.14", "PCTNVCHG": "-1.49", "PCTNVCHGTYPE": "减持", "INDEXNAME": "食品饮料", "NEWTEXCH": 0, "TEXCH": 2},
        ]}}
        monkeypatch.setattr(FETCHER.session, "get", lambda *a, **kw: _FakeResp(payload))
        out = FETCHER.get_fund_holdings("161725")
        assert len(out["stocks"]) == 2
        assert out["report_date"] == "2026-06-30"
        assert (out["fetch_status"], out["source_count"], out["parsed_count"]) == ("ok", 2, 2)
        assert out["stocks"][0] == {
            "code": "600519", "name": "贵州茅台", "industry": "食品饮料",
            "position_pct": 18.33, "change": 2.95, "change_type": "增持",
            "newtexch": "1", "texch": "1",
            "market": "CN", "quote_code": "sh600519", "currency": "CNY",
        }
        assert out["stocks"][1]["change"] == -1.49
        assert out["stocks"][1]["newtexch"] == "0"
        assert out["stocks"][1]["quote_code"] == "sz000858"

    def test_parser_preserves_unknown_exchange_and_does_not_guess_cn(self, monkeypatch):
        payload = {"Expansion": "2026-06-30", "Datas": {"fundStocks": [
            {
                "GPDM": "000660", "GPJC": "SK海力士", "JZBL": "2.72",
                "PCTNVCHG": "0", "PCTNVCHGTYPE": "持平", "INDEXNAME": "半导体",
                "NEWTEXCH": "--", "TEXCH": "--",
            },
        ]}}
        monkeypatch.setattr(FETCHER.session, "get", lambda *a, **kw: _FakeResp(payload))

        stock = FETCHER.get_fund_holdings("018229")["stocks"][0]

        assert stock["newtexch"] == "--" and stock["texch"] == "--"
        assert "market" not in stock
        assert "quote_code" not in stock
        assert "currency" not in stock

    def _payload_with_pairs(self, pairs):
        rows = []
        for i, (newt, tex) in enumerate(pairs):
            rows.append({
                "GPDM": f"00066{i}", "GPJC": f"股票{i}", "JZBL": "2.0", "PCTNVCHG": "0",
                "PCTNVCHGTYPE": "持平", "INDEXNAME": "半导体", "NEWTEXCH": newt, "TEXCH": tex,
            })
        return {"Expansion": "2026-06-30", "Datas": {"fundStocks": rows}}

    def test_all_exchange_pairs_unknown_warns_once_and_flags(self, monkeypatch, caplog):
        """T49(v1.10.17):披露非空但全部 pair 为空 / 未知 → 节流 warning + exchange_meta_missing 标记;
        取值不变(仍 fail-closed,不猜 A 股)。"""
        import logging
        from core import data as data_mod
        data_mod._HOLDING_EXCHANGE_META_WARN_TS.clear()
        payload = self._payload_with_pairs([("--", "--"), ("", ""), (None, None)])
        monkeypatch.setattr(FETCHER.session, "get", lambda *a, **kw: _FakeResp(payload))
        with caplog.at_level(logging.WARNING, logger="core.data"):
            res = FETCHER.get_fund_holdings("018229")
        assert res["exchange_meta_missing"] is True and res["parsed_count"] == 3
        assert all("market" not in stk for stk in res["stocks"])          # 仍不猜 A 股
        warns = [r for r in caplog.records if "市场元数据可能整批缺失" in r.getMessage()]
        assert len(warns) == 1 and "018229" in warns[0].getMessage()
        # 6h 内同一基金再取(清缓存重打)不再告警;另一只基金独立计
        del FETCHER._holdings_cache["holdings:018229"]
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="core.data"):
            FETCHER.get_fund_holdings("018229")
            FETCHER.get_fund_holdings("018230")
        msgs = [r.getMessage() for r in caplog.records if "市场元数据可能整批缺失" in r.getMessage()]
        assert len(msgs) == 1 and "018230" in msgs[0]

    def test_partial_unknown_pairs_do_not_warn(self, monkeypatch, caplog):
        """一行认得(沪市)就不算整批缺失:韩股 / 债券单行未知属正常。"""
        import logging
        from core import data as data_mod
        data_mod._HOLDING_EXCHANGE_META_WARN_TS.clear()
        payload = self._payload_with_pairs([("--", "--"), ("1", "1")])
        monkeypatch.setattr(FETCHER.session, "get", lambda *a, **kw: _FakeResp(payload))
        with caplog.at_level(logging.WARNING, logger="core.data"):
            res = FETCHER.get_fund_holdings("018231")
        assert "exchange_meta_missing" not in res
        assert not [r for r in caplog.records if "市场元数据可能整批缺失" in r.getMessage()]

    def test_empty_disclosure_does_not_warn(self, monkeypatch, caplog):
        import logging
        payload = {"Expansion": "2026-06-30", "Datas": {"fundStocks": []}}
        monkeypatch.setattr(FETCHER.session, "get", lambda *a, **kw: _FakeResp(payload))
        with caplog.at_level(logging.WARNING, logger="core.data"):
            res = FETCHER.get_fund_holdings("018232")
        assert "exchange_meta_missing" not in res and res["fetch_status"] == "ok"
        assert not [r for r in caplog.records if "市场元数据可能整批缺失" in r.getMessage()]

    def test_upstream_throttle_returns_empty_no_cache(self, monkeypatch):
        # 上游限流场景:Success=false。不能缓存空响应,留待下次重试
        calls = {"n": 0}

        def _resp(*a, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                return _FakeResp({"Datas": None, "Success": False, "ErrMsg": "网络繁忙"})
            return _FakeResp({"Datas": {"fundStocks": [
                {"GPDM": "600519", "GPJC": "贵州茅台", "JZBL": "10", "PCTNVCHG": "0", "PCTNVCHGTYPE": "持平", "INDEXNAME": "食品饮料"},
            ]}})

        monkeypatch.setattr(FETCHER.session, "get", _resp)
        first = FETCHER.get_fund_holdings("161725")
        # v1.9.40:限流与"本期没披露"必须能分开 —— 前者 throttled,后者 ok + 0 行
        assert first == {"stocks": [], "fetch_status": "throttled", "source_count": 0, "parsed_count": 0}
        # 第二次应该再打上游(没缓存住失败响应),拿到正常数据
        second = FETCHER.get_fund_holdings("161725")
        assert len(second["stocks"]) == 1
        assert calls["n"] == 2, "失败响应不能进缓存"

    def test_empty_disclosure_is_ok_not_failure(self, monkeypatch):
        """v1.9.40:上游正常应答但本期 0 行 → fetch_status=ok、source_count=0。

        与 throttled/unavailable 区分开,UI 才能说"本期未披露到个股"而不是"没取到"。
        """
        monkeypatch.setattr(FETCHER.session, "get", lambda *a, **kw: _FakeResp({"Datas": {"fundStocks": []}}))
        out = FETCHER.get_fund_holdings("161725")
        assert out == {"stocks": [], "fetch_status": "ok", "source_count": 0, "parsed_count": 0}

    def test_parsed_count_below_source_count_when_rows_dropped(self, monkeypatch):
        """缺代码/缺简称的行会被丢弃 —— parsed_count < source_count 让 UI 说得出"解析丢失"。"""
        payload = {"Datas": {"fundStocks": [
            {"GPDM": "600519", "GPJC": "贵州茅台", "JZBL": "10", "PCTNVCHG": "0", "PCTNVCHGTYPE": "持平", "INDEXNAME": "食品饮料"},
            {"GPDM": "", "GPJC": "缺代码", "JZBL": "5"},
            {"GPDM": "000858", "GPJC": "", "JZBL": "4"},
            "不是 dict",
        ]}}
        monkeypatch.setattr(FETCHER.session, "get", lambda *a, **kw: _FakeResp(payload))
        out = FETCHER.get_fund_holdings("161725")
        assert out["source_count"] == 4
        assert out["parsed_count"] == 1
        assert len(out["stocks"]) == 1

    def test_non_list_fundstocks_is_unavailable(self, monkeypatch):
        """核心列表结构错不能冒充"本期正常 0 行",应给 UI 可重试的 unavailable。"""
        monkeypatch.setattr(FETCHER.session, "get", lambda *a, **kw: _FakeResp({"Datas": {"fundStocks": {"oops": 1}}}))
        out = FETCHER.get_fund_holdings("161725")
        assert out == {"stocks": [], "fetch_status": "unavailable", "source_count": 0, "parsed_count": 0}

    @pytest.mark.parametrize("payload", [[], "oops", {"Datas": []}])
    def test_malformed_response_container_is_unavailable(self, monkeypatch, payload):
        monkeypatch.setattr(FETCHER.session, "get", lambda *a, **kw: _FakeResp(payload))
        out = FETCHER.get_fund_holdings("161725")
        assert out["fetch_status"] == "unavailable"

    def test_empty_disclosure_is_cached(self, monkeypatch):
        calls = {"n": 0}

        def _resp(*_a, **_kw):
            calls["n"] += 1
            return _FakeResp({"Datas": {"fundStocks": []}})

        monkeypatch.setattr(FETCHER.session, "get", _resp)
        assert FETCHER.get_fund_holdings("161725")["fetch_status"] == "ok"
        assert FETCHER.get_fund_holdings("161725")["fetch_status"] == "ok"
        assert calls["n"] == 1

    def test_fresh_entry_carries_disclosure_meta(self, monkeypatch):
        """get_fund_holdings_fresh 只重合并行情,披露计数/状态必须原样沿用 base。"""
        payload = {"Expansion": "2026-06-30", "Datas": {"fundStocks": [
            {"GPDM": "600519", "GPJC": "贵州茅台", "JZBL": "10", "PCTNVCHG": "0", "PCTNVCHGTYPE": "持平", "INDEXNAME": "食品饮料"},
        ]}}
        monkeypatch.setattr(FETCHER.session, "get", lambda *a, **kw: _FakeResp(payload))
        out = FETCHER.get_fund_holdings_fresh("161725")
        assert (out["fetch_status"], out["source_count"], out["parsed_count"]) == ("ok", 1, 1)
        assert out["report_date"] == "2026-06-30"

    def test_fresh_entry_tolerates_legacy_payload_without_meta(self, monkeypatch):
        """旧进程 24h 缓存里的 payload 没有这三个键 —— 不许自己编一个出来。"""
        monkeypatch.setattr(
            type(FETCHER), "get_fund_holdings",
            lambda self, code: {"stocks": [{"code": "600519", "name": "贵州茅台"}]},
        )
        monkeypatch.setattr(FETCHER, "_merge_holding_quotes", lambda *a, **kw: None)
        out = FETCHER.get_fund_holdings_fresh("161725")
        assert "fetch_status" not in out
        assert "source_count" not in out
        assert "parsed_count" not in out

    def test_success_response_is_cached(self, monkeypatch):
        payload = {"Datas": {"fundStocks": [
            {"GPDM": "600519", "GPJC": "贵州茅台", "JZBL": "10", "PCTNVCHG": "0", "PCTNVCHGTYPE": "持平", "INDEXNAME": "食品饮料"},
        ]}}
        calls = {"n": 0}

        def _spy(*a, **kw):
            calls["n"] += 1
            return _FakeResp(payload)

        monkeypatch.setattr(FETCHER.session, "get", _spy)
        FETCHER.get_fund_holdings("161725")
        FETCHER.get_fund_holdings("161725")
        assert calls["n"] == 1, "正常响应应被日级缓存,第二次不再打上游"


class TestHoldingStockQuoteIdentity:
    def test_a_share_mapping(self):
        assert _holding_stock_quote_identity("600519") == {"market": "CN", "quote_code": "sh600519", "currency": "CNY"}
        assert _holding_stock_quote_identity("000858") == {"market": "CN", "quote_code": "sz000858", "currency": "CNY"}

    def test_hk_mapping(self):
        assert _holding_stock_quote_identity("700") == {"market": "HK", "quote_code": "hk00700", "currency": "HKD"}
        assert _holding_stock_quote_identity("HK9988") == {"market": "HK", "quote_code": "hk09988", "currency": "HKD"}

    def test_us_mapping_strips_zero_padding(self):
        assert _holding_stock_quote_identity("00NVDA") == {"market": "US", "quote_code": "usNVDA", "currency": "USD"}
        assert _holding_stock_quote_identity("NASDAQ:MSFT") == {"market": "US", "quote_code": "usMSFT", "currency": "USD"}
        assert _holding_stock_quote_identity("USB") == {"market": "US", "quote_code": "usUSB", "currency": "USD"}

    def test_unknown_mapping_returns_none(self):
        assert _holding_stock_quote_identity("") is None
        assert _holding_stock_quote_identity("12A") is None

    @pytest.mark.parametrize(
        ("code", "hint", "expected"),
        [
            ("688361", ("1", "1"), {"market": "CN", "quote_code": "sh688361", "currency": "CNY"}),
            ("300408", (0, 2), {"market": "CN", "quote_code": "sz300408", "currency": "CNY"}),
            ("02513", ("116", "5"), {"market": "HK", "quote_code": "hk02513", "currency": "HKD"}),
            ("00AMAT", ("105", "7"), {"market": "US", "quote_code": "usAMAT", "currency": "USD"}),
            ("GLW", ("106", "7"), {"market": "US", "quote_code": "usGLW", "currency": "USD"}),
        ],
    )
    def test_exchange_metadata_is_authoritative(self, code, hint, expected):
        assert _holding_stock_quote_identity(code, exchange_hint=hint) == expected

    @pytest.mark.parametrize(
        ("code", "hint"),
        [
            ("000660", ("--", "--")),   # SK 海力士,不可按深市代码形状猜
            ("005930", ("--", "--")),   # 三星电子,同上
            ("285A", ("--", "--")),     # KIOXIA
            ("000660", ("", "")),       # 字段存在但为空同样 fail closed
            ("AMAT", ("105", "5")),     # 冲突的市场组合
            ("688361", ("0", "2")),     # 深市标记与代码形状冲突
        ],
    )
    def test_unknown_or_conflicting_exchange_metadata_fails_closed(self, code, hint):
        assert _holding_stock_quote_identity(code, exchange_hint=hint) is None


class TestHoldingStockQuotes:
    def test_merges_quotes_with_budget_and_cache(self, monkeypatch):
        calls = {"codes": []}

        def fake_prices(codes):
            calls["codes"].append(tuple(codes))
            return {
                "sh600519": {"price": 100.0, "change_pct": 1.2, "date": "20260626", "time": "1500"},
                "hk00700": {"price": 300.0, "change_pct": -0.5, "date": "20260626", "time": "1600"},
            }

        monkeypatch.setattr(FETCHER, "get_prices", fake_prices)
        stocks = [{"code": "600519"}, {"code": "700"}, {"code": "00NVDA"}]
        out = FETCHER.get_holding_stock_quotes(stocks, max_quotes=2, ttl_seconds=300)
        assert out["600519"]["change_pct"] == 1.2
        assert out["600519"]["quote_date"] == "20260626"
        assert out["700"]["market"] == "HK"
        assert out["00NVDA"]["quote_status"] == "budget_exceeded"
        assert calls["codes"] == [("sh600519", "hk00700")]

    def test_explicit_unknown_exchange_never_requests_a_share_quote(self, monkeypatch):
        calls = []

        def fake_prices(codes):
            calls.extend(codes)
            return {
                "sh688361": {
                    "price": 100.0, "change_pct": 1.0,
                    "date": "20260731", "time": "1200",
                },
            }

        monkeypatch.setattr(FETCHER, "get_prices", fake_prices)
        stocks = [
            {"code": "688361", "newtexch": "1", "texch": "1"},
            {"code": "000660", "newtexch": "--", "texch": "--"},
            {"code": "005930", "newtexch": "--", "texch": "--"},
        ]
        out = FETCHER.get_holding_stock_quotes(stocks)
        assert calls == ["sh688361"]
        assert set(out) == {"688361"}

    def test_same_raw_code_collision_cannot_quote_unknown_exchange(self, monkeypatch):
        def fake_prices(codes):
            assert codes == ["sz000660"]
            return {
                "sz000660": {
                    "price": 2.38, "change_pct": 1.0,
                    "date": "20260731", "time": "1200",
                },
            }

        monkeypatch.setattr(FETCHER, "get_prices", fake_prices)
        stocks = [
            {"code": "000660", "name": "SK海力士", "newtexch": "--", "texch": "--"},
            {"code": "000660", "name": "深市同码", "newtexch": "0", "texch": "2"},
        ]
        FETCHER._merge_holding_quotes(stocks)
        assert "quote_code" not in stocks[0]
        assert "change_pct" not in stocks[0]
        assert stocks[1]["quote_code"] == "sz000660"
        assert stocks[1]["change_pct"] == 1.0


# ─── get_prices volume 解析(v1.9.3 #5)───────────────────────────


class _FakeTextResp:
    def __init__(self, text):
        self.text = text
        self.status_code = 200


class TestGetPricesVolume:
    """v1.9.3 #5:parts[6] 成交量入 prices dict —— 报价活性(quote_is_live)的数据来源。
    死锚合成行 volume=0、活指数 >0(hkHSI 为小数);字段缺/坏 → None(grandfather 按活)。"""


    _LINE_DEAD = 'v_sz399930="51~中证工业~399930~2990.57~2990.57~0.00~0~0~0~0.00' + "~0" * 20 + '~20260710090000~0.00~0.00~0.00";'
    _LINE_LIVE = 'v_sh000300="1~沪深300~000300~4780.79~4876.31~4887.54~304130286~0~0~0.00' + "~0" * 20 + '~20260710160008~-95.52~-1.96~4906.49";'

    def test_volume_parsed_dead_zero_live_positive(self, monkeypatch):
        monkeypatch.setattr(FETCHER.session, "get",
                            lambda *a, **kw: _FakeTextResp(self._LINE_DEAD + "\n" + self._LINE_LIVE))
        out = FETCHER.get_prices(["sz399930", "sh000300"])
        assert out["sz399930"]["volume"] == 0.0
        assert out["sz399930"]["change_pct"] == 0.0
        assert out["sz399930"]["date"] == "20260710"
        assert out["sh000300"]["volume"] == 304130286.0
        assert out["sh000300"]["change_pct"] == -1.96

    def test_bad_volume_field_stored_none(self, monkeypatch):
        bad = self._LINE_LIVE.replace("~304130286~", "~~")
        monkeypatch.setattr(FETCHER.session, "get", lambda *a, **kw: _FakeTextResp(bad))
        out = FETCHER.get_prices(["sh000300"])
        assert out["sh000300"]["volume"] is None   # 解析失败按活处理(quote_is_live 兜底)
