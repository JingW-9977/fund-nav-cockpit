"""锚解析把上游请求失败当成「确实没有」（审查 #22）。

旧行为：F10 / smartbox 请求异常、非 200 或异常页面时 fetcher 返回 None / []，resolver 当成
「无跟踪标的」写 miss，把之前解析好的锚和影子候选抹掉。现在 fetcher 抛 AnchorLookupUnavailable，
get_resolved_anchor 保留有效旧解析并按 failed_at 退避 1 天；没有旧解析时照旧写 miss；上游明确
答复「没有」仍按原逻辑覆盖。全部不触网。
"""
import math

import pytest
import requests

import core.engine.anchor_resolver as ar
from core.data import AnchorLookupUnavailable, DataFetcher

_CODE = "009860"
_T0 = 1000.0
_EXPIRED = _T0 + ar._TTL_HIT + 1


# ── fetcher 层:失败与「没有」分开 ─────────────────────────────
class _Resp:
    def __init__(self, text, status=200, content=None):
        self.status_code = status
        self.text = text
        self.content = content if content is not None else text.encode("utf-8")


class _Session:
    def __init__(self, resp=None, exc=None):
        self.resp = resp
        self.exc = exc

    def get(self, url, **kw):
        if self.exc is not None:
            raise self.exc
        return self.resp


def _fetcher(**kw):
    fetcher = DataFetcher()
    fetcher.session = _Session(**kw)
    return fetcher


class _RoutingSession:
    """按 URL 主机名返回不同响应(F10 与 smartbox 各一)。"""

    def __init__(self, routes):
        self.routes = routes

    def get(self, url, **kw):
        for host, resp in self.routes.items():
            if host in url:
                return resp
        raise AssertionError(f"未预期的请求 {url}")


_TRACKING_ONLY = '<tr><th>跟踪标的</th><td>中证银行指数</td></tr>'
_BENCHMARK_ONLY = '<tr><th>业绩比较基准</th><td>沪深300指数收益率*80%+中债总指数收益率*20%</td></tr>'
_BUSY_PAGE = "<html><body>系统繁忙，请稍后再试</body></html>"
_HTML_WITH_ATTR = '<html><body><div class="error">系统繁忙</div></body></html>'
_F10_FAILURES = [
    {"exc": requests.ConnectionError("down")},
    {"resp": _Resp("", status=503)},
    {"resp": _Resp("x", content=b"x" * (DataFetcher._F10_MAX_BYTES + 1))},
    {"resp": _Resp(_BUSY_PAGE)},
]
_F10_FAILURE_IDS = ["request_error", "http_503", "oversized", "abnormal_page"]


class TestFetcherFailureIsNotNone:
    @pytest.mark.parametrize("method", ["fetch_fund_tracking_index", "fetch_fund_benchmark"])
    @pytest.mark.parametrize("kw", _F10_FAILURES, ids=_F10_FAILURE_IDS)
    def test_f10_failures_raise(self, method, kw):
        with pytest.raises(AnchorLookupUnavailable):
            getattr(_fetcher(**kw), method)(_CODE)

    def test_normal_page_without_tracking_row_is_none(self):
        assert _fetcher(resp=_Resp(_BENCHMARK_ONLY)).fetch_fund_tracking_index(_CODE) is None

    def test_normal_page_without_benchmark_row_is_none(self):
        assert _fetcher(resp=_Resp(_TRACKING_ONLY)).fetch_fund_benchmark(_CODE) is None

    @pytest.mark.parametrize("kw", [
        {"exc": requests.Timeout("slow")},
        {"resp": _Resp("", status=502)},
        {"resp": _Resp("<html>oops</html>")},
        # 带引号属性的 HTML 错误页：旧的宽松匹配会把 class="error" 读成「无命中」并覆盖旧锚
        {"resp": _Resp(_HTML_WITH_ATTR)},
        {"resp": _Resp('v_hint="sz~399986~\\u4e2d')},
        {"resp": _Resp('v_hint="sz~399986";')},
        {"resp": _Resp('v_hint="";')},
    ], ids=["timeout", "http_502", "no_v_hint", "html_with_attr", "truncated", "short_record", "empty"])
    def test_smartbox_failures_raise(self, kw):
        with pytest.raises(AnchorLookupUnavailable):
            _fetcher(**kw).search_index_candidates_qt("中证银行")

    @pytest.mark.parametrize("text", ['v_hint="N";', 'v_hint="N";\n'])
    def test_smartbox_no_hit_is_empty(self, text):
        assert _fetcher(resp=_Resp(text)).search_index_candidates_qt("某冷门指数") == []

    def test_smartbox_real_hit_format_without_semicolon(self):
        # 实测命中响应结尾没有分号，名称为字面 \uXXXX 转义
        text = 'v_hint="sz~399986~\\u4e2d\\u8bc1\\u94f6\\u884c~zzyh~ZS^sz~161121~x~yfd~LOF"'
        assert _fetcher(resp=_Resp(text)).search_index_candidates_qt("中证银行") == [("sz399986", "中证银行")]

    def test_search_index_qt_wrapper_keeps_none_contract(self):
        assert _fetcher(exc=requests.ConnectionError("down")).search_index_qt("中证银行") is None


# ── resolver 层:失败保留有效旧解析 ─────────────────────────────
class _Good:
    def __init__(self, anchor="sz399986", candidates=(("sz399987", "中证银行AH"),)):
        self.anchor = anchor
        self.candidates = list(candidates)
        self.calls = 0

    def fetch_fund_tracking_index(self, code):
        self.calls += 1
        return "中证银行指数"

    def fetch_fund_benchmark(self, code):
        return None

    def search_index_candidates_qt(self, name):
        return [(self.anchor, "中证银行"), *self.candidates]


class _Failing:
    def __init__(self):
        self.calls = 0

    def fetch_fund_tracking_index(self, code):
        self.calls += 1
        raise AnchorLookupUnavailable("F10 不可用")

    def fetch_fund_benchmark(self, code):
        raise AnchorLookupUnavailable("F10 不可用")

    def search_index_candidates_qt(self, name):
        raise AnchorLookupUnavailable("smartbox 不可用")


class _Confirmed:
    """上游正常答复：没有跟踪标的、基准也提不出指数。"""

    def fetch_fund_tracking_index(self, code):
        return None

    def fetch_fund_benchmark(self, code):
        return None

    def search_index_candidates_qt(self, name):
        return []


@pytest.fixture
def cache_file(tmp_path, monkeypatch):
    path = tmp_path / "anchor_resolve_cache.json"
    monkeypatch.setattr(ar, "_CACHE_FILE", path)
    return path


def _seed_good():
    strat = ar.get_resolved_anchor(_CODE, fetcher=_Good(), now=_T0)
    assert strat["anchor"] == "sz399986"
    return ar._load()[_CODE]


class TestResolverKeepsPrevious:
    def test_expired_failure_keeps_anchor_and_candidates(self, cache_file):
        before = _seed_good()
        strat = ar.get_resolved_anchor(_CODE, fetcher=_Failing(), now=_EXPIRED)
        assert strat["anchor"] == "sz399986" and strat["anchor_source"] == "f10"
        after = ar._load()[_CODE]
        assert {k: v for k, v in after.items() if k != "failed_at"} == before
        assert after["failed_at"] == _EXPIRED
        assert ar.peek_resolved_anchor(_CODE)["anchor"] == "sz399986"
        assert ar.peek_all_shadow_candidates()[_CODE] == ["sz399987"]

    def test_failure_backoff_one_day_then_retry(self, cache_file):
        _seed_good()
        ar.get_resolved_anchor(_CODE, fetcher=_Failing(), now=_EXPIRED)
        probe = _Failing()
        assert ar.get_resolved_anchor(_CODE, fetcher=probe, now=_EXPIRED + 3600)["anchor"] == "sz399986"
        assert probe.calls == 0  # 退避期内不触网
        good = _Good(anchor="sz399987", candidates=())
        strat = ar.get_resolved_anchor(_CODE, fetcher=good, now=_EXPIRED + ar._TTL_MISS + 1)
        assert good.calls == 1 and strat["anchor"] == "sz399987"
        assert "failed_at" not in ar._load()[_CODE]  # 成功复核后失败标记随新条目清掉

    def test_force_refresh_failure_keeps_previous(self, cache_file):
        _seed_good()
        strat = ar.get_resolved_anchor(_CODE, fetcher=_Failing(), now=_T0 + 1, force=True)
        assert strat["anchor"] == "sz399986"
        assert ar._load()[_CODE]["anchor"] == "sz399986"

    def test_force_failure_retries_after_one_day_even_if_hit_ttl_fresh(self, cache_file):
        _seed_good()
        ar.get_resolved_anchor(_CODE, fetcher=_Failing(), now=_T0 + 10, force=True)
        probe = _Failing()
        assert ar.get_resolved_anchor(_CODE, fetcher=probe, now=_T0 + 10 + 3600)["anchor"] == "sz399986"
        assert probe.calls == 0
        later = _T0 + 10 + ar._TTL_MISS + 1
        assert later - _T0 < ar._TTL_HIT  # 原 30 天命中 TTL 远未到期，失败退避过后仍要重试
        good = _Good(anchor="sz399987", candidates=())
        assert ar.get_resolved_anchor(_CODE, fetcher=good, now=later)["anchor"] == "sz399987"
        assert good.calls == 1 and "failed_at" not in ar._load()[_CODE]

    def test_smartbox_html_error_page_keeps_previous(self, cache_file):
        """端到端：F10 正常、smartbox 回带 class 属性的 HTML 错误页，旧锚与候选不被覆盖。"""
        before = _seed_good()
        fetcher = DataFetcher()
        fetcher.session = _RoutingSession({
            "fundf10.eastmoney.com": _Resp(_TRACKING_ONLY),
            "smartbox.gtimg.cn": _Resp(_HTML_WITH_ATTR),
        })
        assert ar.get_resolved_anchor(_CODE, fetcher=fetcher, now=_EXPIRED)["anchor"] == "sz399986"
        after = ar._load()[_CODE]
        assert after["candidates"] == before["candidates"] and after["failed_at"] == _EXPIRED

    def test_refresh_holdings_returns_previous_on_failure(self, cache_file):
        _seed_good()
        out = ar.refresh_holdings_anchors([{"code": _CODE, "name": "x"}], fetcher=_Failing(),
                                          now=_EXPIRED, delay=0)
        assert out[_CODE]["anchor"] == "sz399986"


class TestResolverWithoutPrevious:
    def test_failure_writes_backoff_miss(self, cache_file):
        assert ar.get_resolved_anchor(_CODE, fetcher=_Failing(), now=_T0) is None
        ent = ar._load()[_CODE]
        assert ent["anchor"] is None and ent["ts"] == _T0 and ent["failed_at"] == _T0
        probe = _Failing()
        assert ar.get_resolved_anchor(_CODE, fetcher=probe, now=_T0 + 3600) is None
        assert probe.calls == 0

    def test_confirmed_none_keeps_previous_until_revoke_window(self, cache_file):
        """v1.15.3(11-10 审查 P2):正常返回「没找到」不再立刻清掉有效旧解析;
        连续 14 天每次复核都没找到才撤销。"""
        _seed_good()
        kept = ar.get_resolved_anchor(_CODE, fetcher=_Confirmed(), now=_EXPIRED)
        assert kept["anchor"] == "sz399986"
        ent = ar._load()[_CODE]
        assert ent["anchor"] == "sz399986" and ent["miss_since"] == _EXPIRED and ent["failed_at"] == _EXPIRED
        # 1 天内不再触网
        probe = _Confirmed()
        assert ar.get_resolved_anchor(_CODE, fetcher=probe, now=_EXPIRED + 3600)["anchor"] == "sz399986"
        # 每天复核仍没找到:首次落空时刻不变,满 14 天才撤销
        day = _EXPIRED + ar._TTL_MISS + 1
        assert ar.get_resolved_anchor(_CODE, fetcher=_Confirmed(), now=day)["anchor"] == "sz399986"
        assert ar._load()[_CODE]["miss_since"] == _EXPIRED
        assert ar.get_resolved_anchor(_CODE, fetcher=_Confirmed(),
                                      now=_EXPIRED + ar._MISS_REVOKE_AFTER) is None
        ent = ar._load()[_CODE]
        assert ent["anchor"] is None and ent["candidates"] == [] and "failed_at" not in ent

    def test_success_after_miss_clears_miss_marker(self, cache_file):
        _seed_good()
        ar.get_resolved_anchor(_CODE, fetcher=_Confirmed(), now=_EXPIRED)
        good = _Good(anchor="sz399987", candidates=())
        got = ar.get_resolved_anchor(_CODE, fetcher=good, now=_EXPIRED + ar._TTL_MISS + 1)
        assert got["anchor"] == "sz399987"
        assert "miss_since" not in ar._load()[_CODE]


class TestDirtyFailedAt:
    @pytest.mark.parametrize("bad", ["2026-10-12", True, _EXPIRED + 30 * 86400],
                             ids=["string", "bool", "far_future"])
    def test_dirty_failed_at_does_not_block_refresh(self, cache_file, bad):
        ent = _seed_good()
        ar._save({_CODE: {**ent, "failed_at": bad}})
        good = _Good(anchor="sz399987", candidates=())
        assert ar.get_resolved_anchor(_CODE, fetcher=good, now=_EXPIRED)["anchor"] == "sz399987"
        assert good.calls == 1

    def test_dirty_failed_at_with_fresh_ts_keeps_normal_hit(self, cache_file):
        ent = _seed_good()
        ar._save({_CODE: {**ent, "failed_at": "bad"}})
        probe = _Failing()
        assert ar.get_resolved_anchor(_CODE, fetcher=probe, now=_T0 + 3600)["anchor"] == "sz399986"
        assert probe.calls == 0  # 脏标记回到常规 30 天命中 TTL,不会因此触网

    @pytest.mark.parametrize("bad", [math.inf, math.nan, 10 ** 400, "x", None])
    def test_entry_time_rejects_dirty_values(self, bad):
        assert ar._entry_time({"failed_at": bad}, "failed_at", _T0) is None
