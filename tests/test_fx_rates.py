"""v0.5.64 P0-1 QDII 汇率因子:fx_rates 解析层单元测试。

锁住契约:
1. _parse_fx_response 用 f43 / f60 / f59 自算 change_pct(不依赖 f170/f171);
2. 字段缺失 / 非数字 / pair 不匹配 / |change_pct| 超 sanity → None;
3. 60s TTL 命中时不重发请求;
4. force_refresh 绕过 TTL。
"""
import threading
import time
from contextlib import ExitStack, contextmanager
from unittest.mock import Mock, patch

import requests

from core.engine import fx_rates
from core.timeutil import now_bjt


def _good_payload(pair="USDCNH", f43=71035, f60=71019, f59=4, ts=None):
    """构造一个合法的东财 push2 stock/get 返回 payload。"""
    return {
        "rc": 0,
        "data": {"f43": f43, "f57": pair, "f59": f59, "f60": f60, "f86": int(time.time()) if ts is None else ts},
    }


class TestParseFxResponse:
    def test_happy_path_self_computed_pct(self):
        # 7.1035 vs 7.1019 → diff 0.0016 / 7.1019 * 100 = 0.02252%
        out = fx_rates._parse_fx_response(_good_payload(), "USDCNH")
        assert out is not None
        assert out["pair"] == "USDCNH"
        assert abs(out["price"] - 7.1035) < 1e-6
        assert abs(out["prev_close"] - 7.1019) < 1e-6
        assert abs(out["change_pct"] - 0.0225) < 1e-3

    def test_negative_change_pct(self):
        # 跌:7.1010 < 7.1100 → pct 约 -0.1266%
        out = fx_rates._parse_fx_response(_good_payload(f43=71010, f60=71100), "USDCNH")
        assert out is not None
        assert out["change_pct"] < 0
        assert abs(out["change_pct"] + 0.1266) < 1e-3

    def test_missing_f43_returns_none(self):
        payload = {"rc": 0, "data": {"f57": "USDCNH", "f59": 4, "f60": 71019}}
        assert fx_rates._parse_fx_response(payload, "USDCNH") is None

    def test_missing_data_returns_none(self):
        assert fx_rates._parse_fx_response({"rc": 0}, "USDCNH") is None
        assert fx_rates._parse_fx_response({"rc": 0, "data": None}, "USDCNH") is None

    def test_non_numeric_f43_returns_none(self):
        payload = {"rc": 0, "data": {"f43": "abc", "f59": 4, "f60": 71019, "f57": "USDCNH"}}
        assert fx_rates._parse_fx_response(payload, "USDCNH") is None

    def test_zero_or_negative_prev_close_returns_none(self):
        # f60=0 会导致除零,必须先 None 保护
        payload_zero = {"rc": 0, "data": {"f43": 71035, "f59": 4, "f60": 0, "f57": "USDCNH"}}
        assert fx_rates._parse_fx_response(payload_zero, "USDCNH") is None
        payload_neg = {"rc": 0, "data": {"f43": 71035, "f59": 4, "f60": -1, "f57": "USDCNH"}}
        assert fx_rates._parse_fx_response(payload_neg, "USDCNH") is None

    def test_pair_mismatch_returns_none(self):
        # 接口降级 / secid 串了 → 拒绝把不同 pair 数据当成请求 pair
        payload = _good_payload(pair="HKDCNH")
        assert fx_rates._parse_fx_response(payload, "USDCNH") is None

    def test_pair_field_missing_still_accepted(self):
        # f57 缺失不强制拒绝(老接口字段降级)—— 兼容性,字段不在不抛错
        payload = {"rc": 0, "data": {"f43": 71035, "f59": 4, "f60": 71019, "f86": 0}}
        out = fx_rates._parse_fx_response(payload, "USDCNH")
        assert out is not None
        assert out["pair"] == "USDCNH"

    def test_sanity_ceiling_clamps_extreme_pct(self):
        # 单日 USDCNH 10% 必是接口异常,丢弃
        out = fx_rates._parse_fx_response(_good_payload(f43=78000, f60=71000), "USDCNH")
        assert out is None

    def test_invalid_f59_returns_none(self):
        # f59 越界 → 拒绝(防止 10^9 这种荒谬 divisor)
        bad = {"rc": 0, "data": {"f43": 71035, "f59": 9, "f60": 71019, "f57": "USDCNH"}}
        assert fx_rates._parse_fx_response(bad, "USDCNH") is None
        bad_neg = {"rc": 0, "data": {"f43": 71035, "f59": -1, "f60": 71019, "f57": "USDCNH"}}
        assert fx_rates._parse_fx_response(bad_neg, "USDCNH") is None

    def test_hkdcnh_typical(self):
        # HKDCNH 实测档位约 0.91,8678 / 10000 = 0.8678 也合理(接口快照不同期)
        out = fx_rates._parse_fx_response(_good_payload(pair="HKDCNH", f43=9100, f60=9095), "HKDCNH")
        assert out is not None
        assert abs(out["price"] - 0.91) < 1e-6

    def test_malformed_f86_does_not_raise(self):
        # v0.5.64 codex P2:f86 是可选时间戳,接口异常时可能塞字符串。
        # 解析器契约是"单 pair 异常只丢该 pair",必须捕异常默认 0,不能让 int()
        # 抛出后冒到 fetch_fx_rates 外把整轮 FX 抓取废掉。
        payload = {"rc": 0, "data": {"f43": 71035, "f57": "USDCNH", "f59": 4, "f60": 71019, "f86": "not-a-number"}}
        out = fx_rates._parse_fx_response(payload, "USDCNH")
        assert out is not None, "f86 脏数据不应让解析失败,其他字段都正常时仍返回有效记录"
        assert out["ts"] == 0
        assert abs(out["price"] - 7.1035) < 1e-6

    def test_source_key_marks_push2(self):
        """v1.10.23:push2 路径打 source=push2;既有键一个不动。"""
        out = fx_rates._parse_fx_response(_good_payload(), "USDCNH")
        assert out["source"] == "push2"
        assert set(out) == {"pair", "price", "prev_close", "change_pct", "ts", "source"}

    def test_missing_f86_defaults_to_zero(self):
        # f86 字段整个缺失也应默认 0,不抛异常
        payload = {"rc": 0, "data": {"f43": 71035, "f57": "USDCNH", "f59": 4, "f60": 71019}}
        out = fx_rates._parse_fx_response(payload, "USDCNH")
        assert out is not None
        assert out["ts"] == 0


@contextmanager
def _mock_fx_get(**kwargs):
    get = Mock(**kwargs)
    with ExitStack() as stack:
        for session in (*fx_rates._PRIMARY_SESSIONS.values(), fx_rates._TENCENT_SESSION):
            stack.enter_context(patch.object(session, "get", get))
        yield get


class TestFetchFxRatesCache:
    def _reset_cache(self):
        fx_rates._FX_CACHE["data"] = {}
        fx_rates._FX_CACHE["ts"] = 0.0
        fx_rates._FX_CACHE["last_fail_ts"] = 0.0

    def test_returns_dict_keyed_by_pair_on_success(self):
        self._reset_cache()

        class MockResp:
            def __init__(self, pair):
                self._pair = pair

            def json(self):
                return _good_payload(pair=self._pair)

        def mock_get(url, **kwargs):
            for pair in ("USDCNH", "HKDCNH", "EURCNH", "JPYCNH"):
                if f"secid=133.{pair}" in url:
                    return MockResp(pair)
            raise RuntimeError(f"unexpected url: {url}")

        with _mock_fx_get(side_effect=mock_get):
            out = fx_rates.fetch_fx_rates(force_refresh=True)
        assert set(out.keys()) == {"USDCNH", "HKDCNH", "EURCNH", "JPYCNH"}
        assert all("change_pct" in v for v in out.values())

    def test_ttl_cache_hits_within_window(self):
        self._reset_cache()
        # 预填 cache,ts=now → 应该命中
        fx_rates._FX_CACHE["data"] = {"USDCNH": {"price": 7.1, "change_pct": 0.1, "ts": time.time()}}
        fx_rates._FX_CACHE["ts"] = time.time()
        # session.get 不该被调用
        with _mock_fx_get() as mock_get:
            out = fx_rates.fetch_fx_rates()
        mock_get.assert_not_called()
        assert "USDCNH" in out

    def test_force_refresh_bypasses_cache(self):
        self._reset_cache()
        fx_rates._FX_CACHE["data"] = {"USDCNH": {"price": 7.1, "change_pct": 0.1, "ts": time.time()}}
        fx_rates._FX_CACHE["ts"] = time.time()

        class MockResp:
            def json(self):
                return _good_payload(pair="USDCNH")

        with _mock_fx_get(return_value=MockResp()) as mock_get:
            fx_rates.fetch_fx_rates(force_refresh=True)
        # v1.8.14:4 路 push2(仅 USDCNH 解析成功,其余 pair 不匹配)+ 1 次腾讯兜底补缺失对
        assert mock_get.call_count == len(fx_rates._FX_PAIRS) + 1

    def test_all_endpoints_failing_returns_empty(self):
        self._reset_cache()

        def fail_get(*args, **kwargs):
            raise RuntimeError("network down")

        with _mock_fx_get(side_effect=fail_get):
            out = fx_rates.fetch_fx_rates(force_refresh=True)
        assert out == {}

    def test_partial_failure_returns_subset(self):
        self._reset_cache()

        class MockResp:
            def __init__(self, pair):
                self._pair = pair

            def json(self):
                return _good_payload(pair=self._pair)

        def mock_get(url, **kwargs):
            # 只让 USDCNH 通过,其他抛错
            if "secid=133.USDCNH" in url:
                return MockResp("USDCNH")
            raise RuntimeError("simulated other-pair failure")

        with _mock_fx_get(side_effect=mock_get):
            out = fx_rates.fetch_fx_rates(force_refresh=True)
        assert "USDCNH" in out
        assert "HKDCNH" not in out

    def test_all_failure_sets_negative_cache_skips_next_call(self):
        # v0.5.65 codex review #1:全失败后 60s 内的下一次调用应直接返 {},
        # 冷却期内不重复请求主源和备用源。
        self._reset_cache()

        def fail_get(*args, **kwargs):
            raise RuntimeError("network down")

        with _mock_fx_get(side_effect=fail_get) as mock_get:
            out1 = fx_rates.fetch_fx_rates()
            assert out1 == {}
            first_call_count = mock_get.call_count
            # v1.8.14:4 路 push2 + 1 次腾讯兜底(缺失对合并一个 GET)
            assert first_call_count == len(fx_rates._FX_PAIRS) + 1, "首次失败应试完主源全部 pair + 一次兜底"
            # 第二次调用(非 force_refresh):负缓存命中,不该再发请求
            out2 = fx_rates.fetch_fx_rates()
            assert out2 == {}
            assert mock_get.call_count == first_call_count, "负缓存未命中,session.get 被重复调用"

    def test_force_refresh_bypasses_negative_cache(self):
        # force_refresh=True 应同时绕过 TTL 和负缓存(测试 / 调试用)。
        self._reset_cache()
        fx_rates._FX_CACHE["last_fail_ts"] = time.time()

        def fail_get(*args, **kwargs):
            raise RuntimeError("still down")

        with _mock_fx_get(side_effect=fail_get) as mock_get:
            out = fx_rates.fetch_fx_rates(force_refresh=True)
        assert out == {}
        # v1.8.14:4 路 push2 + 1 次腾讯兜底
        assert mock_get.call_count == len(fx_rates._FX_PAIRS) + 1, "force_refresh 应绕过负缓存重试"

    def test_success_clears_negative_cache(self):
        # 故障期 last_fail_ts 已记;恢复后第一次成功调用必须清掉 last_fail_ts,
        # 否则下一次失败 + 上次成功的混合场景会错误命中残留冷却。
        self._reset_cache()
        fx_rates._FX_CACHE["last_fail_ts"] = time.time() - 1.0  # 1 秒前刚失败过

        class MockResp:
            def __init__(self, pair):
                self._pair = pair

            def json(self):
                return _good_payload(pair=self._pair)

        def mock_get(url, **kwargs):
            for pair in fx_rates._FX_PAIRS:
                if f"secid=133.{pair}" in url:
                    return MockResp(pair)
            raise RuntimeError("unknown url")

        with _mock_fx_get(side_effect=mock_get):
            out = fx_rates.fetch_fx_rates(force_refresh=True)
        assert out
        assert fx_rates._FX_CACHE["last_fail_ts"] == 0.0


def test_four_primary_requests_overlap_and_only_missing_pairs_use_fallback(monkeypatch):
    pairs = fx_rates._FX_PAIRS
    barrier = threading.Barrier(len(pairs))
    missing = [pairs[0], pairs[2]]
    completed = set()

    def primary(url, **kwargs):
        pair = next(p for p in pairs if f"133.{p}&" in url)
        barrier.wait(timeout=5)
        completed.add(pair)
        if pair in missing:
            raise requests.ReadTimeout()
        return Mock(json=lambda: _good_payload(pair=pair))

    def fallback(requested):
        assert completed == set(pairs)
        assert requested == missing
        return {}

    for session in fx_rates._PRIMARY_SESSIONS.values():
        monkeypatch.setattr(session, "get", primary)
    monkeypatch.setattr(fx_rates, "_fetch_tencent_fx", fallback)
    monkeypatch.setattr(fx_rates, "_FX_CACHE", {"data": {}, "ts": 0.0, "last_fail_ts": 0.0})
    rates = fx_rates.fetch_fx_rates()
    assert list(rates) == [p for p in pairs if p not in missing]


class TestTencentFallbackV1814:
    'v1.8.14 M3-1:push2 封数据中心 IP 段。'

    LINE = ('v_whUSDCNY="310~美元人民币~USDCNY~6.7826~0~20260703180935~6.7840~6.7800'
            '~6.7833~6.7779~6.7825~6.7831~-0.0014~-0.02~-0.22~0.19~0.12~-1.47~-2.92'
            '~7.2139~6.7553~2026-07-03";')

    def test_parse_line_happy_path(self):
        from core.engine.fx_rates import _parse_tencent_fx_line
        out = _parse_tencent_fx_line(self.LINE, "USDCNH", "whUSDCNY")
        assert out["pair"] == "USDCNH"          # 输出键回原 pair 名,消费方零改动
        assert out["price"] == 6.7826
        assert out["prev_close"] == 6.7840
        assert out["change_pct"] == round((6.7826 - 6.7840) / 6.7840 * 100, 4)
        assert out["ts"] > 0

    def test_parse_rejects_code_mismatch_and_garbage(self):
        from core.engine.fx_rates import _parse_tencent_fx_line
        bad = self.LINE.replace("~USDCNY~", "~HKDCNY~")
        assert _parse_tencent_fx_line(bad, "USDCNH", "whUSDCNY") is None
        assert _parse_tencent_fx_line("v_pv_none_match=1", "USDCNH", "whUSDCNY") is None
        assert _parse_tencent_fx_line('v_whUSDCNY="310~x~USDCNY~abc~0~t~6.78";', "USDCNH", "whUSDCNY") is None

    def test_parse_rejects_insane_pct(self):
        from core.engine.fx_rates import _parse_tencent_fx_line
        crazy = self.LINE.replace("~6.7826~", "~9.9999~")   # +47% 单日,超 sanity
        assert _parse_tencent_fx_line(crazy, "USDCNH", "whUSDCNY") is None

    def test_parse_line_marks_source_tencent(self):
        """v1.10.23:腾讯路径打 source=tencent(L2 回补要求不跨来源拼接)。"""
        from core.engine.fx_rates import _parse_tencent_fx_line
        out = _parse_tencent_fx_line(self.LINE, "USDCNH", "whUSDCNY")
        assert out["source"] == "tencent"

    def test_fallback_fills_missing_pairs_when_push2_dead(self, monkeypatch):
        import core.engine.fx_rates as fx

        class _Resp:
            def __init__(self, text=""):
                self.text = text
            def json(self):
                raise ValueError("empty reply")  # push2 空回等价

        line = self.LINE.replace("20260703180935", now_bjt().strftime("%Y%m%d%H%M%S"))
        tencent_body = line + "\n" + line.replace("USDCNY", "HKDCNY").replace("6.7826", "0.8645").replace("6.7840", "0.8648")

        def fake_get(url, **kw):
            if "push2" in url:
                raise ConnectionError("Remote end closed connection without response")
            assert "qt.gtimg.cn" in url
            return _Resp(tencent_body)

        monkeypatch.setattr(fx, "_FX_CACHE", {"data": {}, "ts": 0.0, "last_fail_ts": 0.0})
        with _mock_fx_get(side_effect=fake_get):
            out = fx.fetch_fx_rates(force_refresh=True)
        assert "USDCNH" in out and "HKDCNH" in out
        assert out["USDCNH"]["change_pct"] == round((6.7826 - 6.7840) / 6.7840 * 100, 4)
