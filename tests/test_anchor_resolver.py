"""v1.7.0 自动锚解析测试:
- DataFetcher.fetch_fund_tracking_index / search_index_qt 的解析(mock session,不触网)
- anchor_resolver.resolve_anchor 三层 + domestic 守门 + 缓存 TTL
- monitor 集成:_is_valid_anchor 放宽、_resolve_strategy 解析优先、_init_strategies 自动迁移
"""
import time

import pytest

import core.engine.anchor_resolver as ar
from core import anchor_overrides
from core.data import DataFetcher
from core.engine.monitor import LiveMonitorEngine


# ── fake HTTP ───────────────────────────────────────────────
class _Resp:
    def __init__(self, text):
        self.status_code = 200
        self.text = text
        self.content = text.encode("utf-8")


class _FakeSession:
    def __init__(self, text):
        self._text = text
        self.calls = []

    def get(self, url, **kw):
        self.calls.append((url, kw))
        return _Resp(self._text)


_F10_HTML = (
    '<table class="info w790"><tr><th>基金类型</th><td>指数型-股票</td></tr>'
    '<tr><th>跟踪标的</th><td class="td01">中证银行指数</td>'
    '<th>业绩比较基准</th><td>中证银行指数收益率*95%+活期存款利率*5%</td></tr></table>'
)
_F10_NO_TARGET = (
    '<tr><th>跟踪标的</th><td class="td01">该基金无跟踪标的</td></tr>'
)
# v1.7.6:真实 smartbox v_hint 把中文名编码为**字面 \uXXXX 转义**(非直接中文);ZS 命中段
# 「中证银行」=中证银行。search_index_qt 须解码,否则命中名与真中文跟踪标的比对永远 False。
def _esc(s):
    """把中文转成真实 smartbox v_hint 的字面 unicode 转义形式(模拟未解码响应)。"""
    return s.encode("unicode_escape").decode("ascii")


_SMARTBOX = (
    f'v_hint="sz~399986~{_esc("中证银行")}~zzyh~ZS^'
    f'sz~161121~{_esc("易方达")}~yfd~LOF^'
    f'jj~009860~{_esc("易方达")}~yfd~KJ";'
)
# 防御:smartbox 万一直返直接中文(无 \u 转义),解码守门跳过,原样返回不破坏。
_SMARTBOX_PLAIN = 'v_hint="sz~399986~中证银行~zzyh~ZS";'
_SMARTBOX_NO_ZS = 'v_hint="jj~009860~易方达中证银行ETF联接(LOF)C~yfd~KJ";'
_SMARTBOX_OVERSEAS = 'v_hint="us~IXIC~纳斯达克~nzdk~ZS";'  # 非 sh/sz/bj → 应放弃
# v1.13.6 北交所指数:bj 前缀 ZS 命中收下。按 smartbox 记录格式构造的夹具 —— 2026-11-02 实测
# smartbox 对「北证50」「北证50成份指数」「899050」只回基金 KJ 条目或 N,并未返回这条 ZS 记录。
_SMARTBOX_BJ = f'v_hint="bj~899050~{_esc("北证50")}~bzwl~ZS";'
# 北交所非指数(个股 GP)与非 sh/sz/bj 前缀的 ZS 命中都不收。
_SMARTBOX_BJ_REJECTS = (
    f'v_hint="bj~830799~{_esc("某北交所股")}~bjg~GP^'
    f'nq~899050~{_esc("北证50")}~bzwl~ZS^'
    f'jj~017513~{_esc("广发北证50成份指数C")}~gfbz50cfzsc~KJ";'
)
# v1.8.0:单次响应多条 ZS 命中(2 条 domestic + 1 条海外 + 1 个基金)。candidates 取 2 条 domestic,
# 海外 usIXIC 被 data 层 sh/sz/bj 闸挡,基金 KJ 非 ZS。
_SMARTBOX_MULTI = (
    f'v_hint="sz~399986~{_esc("中证银行")}~zzyh~ZS^'
    f'sz~399987~{_esc("中证银行AH")}~zzyhah~ZS^'
    f'us~IXIC~{_esc("纳斯达克")}~nzdk~ZS^'
    f'jj~009860~{_esc("易方达")}~yfd~KJ";'
)


# ── DataFetcher 解析 ─────────────────────────────────────────
class TestFetchTrackingIndex:
    def test_parse_tracking_target(self):
        f = DataFetcher()
        f.session = _FakeSession(_F10_HTML)
        assert f.fetch_fund_tracking_index("009860") == "中证银行指数"

    def test_no_target_returns_none(self):
        f = DataFetcher()
        f.session = _FakeSession(_F10_NO_TARGET)
        assert f.fetch_fund_tracking_index("009860") is None

    @pytest.mark.parametrize("html", [
        '<th>跟踪标的</th><td>中证银行指数</td>',                       # th/td 标准
        '<td class="td01">跟踪标的</td><td class="td02">中证银行指数</td>',  # 双 td
        '<th>跟踪标的:</th><td> 中证银行指数 </td>',                    # 带冒号 + 空白
        '<th>跟踪标的</th><td><a href="x">中证银行指数</a></td>',        # 值被 a 包裹
        '<th>跟踪标的</th><td><span>中证银行指数</span></td>',          # 值被 span 包裹
    ])
    def test_parse_tolerates_structure_variants(self, html):
        f = DataFetcher()
        f.session = _FakeSession(html)
        assert f.fetch_fund_tracking_index("009860") == "中证银行指数"

    def test_bad_fund_code_rejected_no_network(self):
        f = DataFetcher()
        sess = _FakeSession(_F10_HTML)
        f.session = sess
        assert f.fetch_fund_tracking_index("abc") is None
        assert f.fetch_fund_tracking_index("12345") is None  # 非 6 位
        assert sess.calls == []  # SSRF 守门:非法码不发请求


class TestSearchIndexQt:
    def test_first_zs_hit(self):
        # v1.7.2:返回 (qt_code, 命中指数名)
        f = DataFetcher()
        f.session = _FakeSession(_SMARTBOX)
        assert f.search_index_qt("中证银行指数") == ("sz399986", "中证银行")

    def test_no_zs_returns_none(self):
        f = DataFetcher()
        f.session = _FakeSession(_SMARTBOX_NO_ZS)
        assert f.search_index_qt("中证银行") is None

    def test_overseas_zs_skipped(self):
        # type=ZS 但市场前缀非 sh/sz/bj(海外)→ 放弃(交回关键字/FX 路径)
        f = DataFetcher()
        f.session = _FakeSession(_SMARTBOX_OVERSEAS)
        assert f.search_index_qt("纳斯达克") is None

    def test_plain_chinese_untouched(self):
        # v1.7.6 防御:smartbox 万一直返直接中文(无 unicode 转义)→ 解码守门跳过,原样返回不破坏
        f = DataFetcher()
        f.session = _FakeSession(_SMARTBOX_PLAIN)
        assert f.search_index_qt("中证银行") == ("sz399986", "中证银行")

    def test_bj_index_zs_hit_accepted(self):
        # v1.13.6:北交所指数 bj 前缀与 sh/sz 同口径收下(config.is_domestic_qt 已放行 bj)
        f = DataFetcher()
        f.session = _FakeSession(_SMARTBOX_BJ)
        assert f.search_index_qt("北证50") == ("bj899050", "北证50")

    def test_bj_non_index_and_other_prefix_rejected(self):
        f = DataFetcher()
        f.session = _FakeSession(_SMARTBOX_BJ_REJECTS)
        assert f.search_index_candidates_qt("北证50") == []
        assert f.search_index_qt("北证50") is None


class TestSearchIndexCandidates:
    """v1.8.0:search_index_candidates_qt 单次响应取**全部** A 股 ZS 命中(影子锚候选收割,零新增 HTTP)。"""

    def test_all_domestic_zs_hits(self):
        f = DataFetcher()
        f.session = _FakeSession(_SMARTBOX_MULTI)
        # 2 条 domestic ZS 都收;海外 usIXIC 被 sh/sz/bj 闸挡,基金 KJ 非 ZS 不收
        assert f.search_index_candidates_qt("中证银行") == [("sz399986", "中证银行"), ("sz399987", "中证银行AH")]

    def test_search_index_qt_still_returns_first(self):
        # 薄包装行为不变:热路径解析仍只认首个命中
        f = DataFetcher()
        f.session = _FakeSession(_SMARTBOX_MULTI)
        assert f.search_index_qt("中证银行") == ("sz399986", "中证银行")

    def test_no_zs_empty_list(self):
        f = DataFetcher()
        f.session = _FakeSession(_SMARTBOX_NO_ZS)
        assert f.search_index_candidates_qt("中证银行") == []


# ── resolve_anchor 三层 ──────────────────────────────────────
class _FakeFetcher:
    def __init__(self, tracking=None, qt=None, matched=None, benchmark=None, candidates=None):
        self._tracking = tracking
        self._qt = qt
        self._benchmark = benchmark
        # 默认命中名 = 跟踪名去「指数」(过校验闸);测「截过头命中宽基」时显式传短名
        self._matched = matched if matched is not None else (tracking or "").replace("指数", "")
        # v1.8.0:同次响应里主命中之后的额外 ZS 候选 [(qt, name), ...],供影子锚收割测
        self._candidates = candidates or []

    def fetch_fund_tracking_index(self, code):
        return self._tracking

    def fetch_fund_benchmark(self, code):
        return self._benchmark

    def search_index_candidates_qt(self, name):
        # 主命中在前 + 额外候选;无主命中返 []
        return [(self._qt, self._matched), *self._candidates] if self._qt else []


class TestResolveAnchor:
    def test_full_resolve(self):
        strat = ar.resolve_anchor("009860", fetcher=_FakeFetcher("中证银行指数", "sz399986"))
        assert strat["anchor"] == "sz399986"
        assert strat["algo_id"] == "INDEX"
        assert strat["desc"] == "中证银行指数跟踪"
        assert strat["anchor_source"] == "f10"
        assert strat["tracking"] == "中证银行指数"

    def test_no_tracking_returns_none(self):
        assert ar.resolve_anchor("009860", fetcher=_FakeFetcher(None, "sz399986")) is None

    def test_overseas_qt_rejected(self):
        # 解析到非 domestic(海外)qt → None,回落关键字
        assert ar.resolve_anchor("160213", fetcher=_FakeFetcher("纳斯达克100指数", "usIXIC")) is None

    def test_bj_qt_passes_domestic_gate(self):
        # v1.13.6:F10 跟踪标的与 smartbox 命中名过闸时,bj 指数锚与 sh/sz 一样产出 f10 策略
        strat = ar.resolve_anchor("017513", fetcher=_FakeFetcher("北证50指数", "bj899050"))
        assert strat["anchor"] == "bj899050"
        assert strat["anchor_source"] == "f10"

    def test_bse50_component_name_still_gated_by_name_match(self):


        assert ar.resolve_anchor(
            "017513", fetcher=_FakeFetcher("北证50成份指数", "bj899050", matched="北证50")) is None

    def test_search_miss_returns_none(self):
        assert ar.resolve_anchor("009860", fetcher=_FakeFetcher("某冷门指数", None)) is None

    def test_name_variants_strip_suffix(self):
        assert list(ar._name_variants("中证银行指数")) == ["中证银行指数", "中证银行"]

    def test_name_variants_progressive_truncation(self):
        # 长复合名:原名 → 去尾「指数」→ 逐字截断到 4 字下限,longest-first
        got = list(ar._name_variants("中证人工智能主题指数"))
        assert got == ["中证人工智能主题指数", "中证人工智能主题", "中证人工智能主",
                       "中证人工智能", "中证人工智", "中证人工"]
        assert all(len(v) >= ar._NAME_FLOOR for v in got)  # 不截到「中证」(2 字)

    def test_compound_name_resolves_via_truncation(self):
        # smartbox 只在短核心名「中证人工智能」命中(长名返 N)→ 渐进截断后解析成功;
        # 命中名「中证人工智能」vs 跟踪「中证人工智能主题」前缀 6/8=0.75 ≥0.7 过闸。
        class _Walk:
            def fetch_fund_tracking_index(self, code):
                return "中证人工智能主题指数"

            def search_index_candidates_qt(self, name):
                return [("sz930713", "中证人工智能")] if name == "中证人工智能" else []
        strat = ar.resolve_anchor("012733", fetcher=_Walk())
        assert strat["anchor"] == "sz930713"
        assert strat["tracking"] == "中证人工智能主题指数"  # provenance 保留原全名


class TestNameMatchGate:
    """v1.7.2:命中名校验闸 — 截断过头命中宽基(沪深300非银行金融 → 沪深300)被拒,回落关键字。"""

    def test_overshoot_to_broad_index_rejected(self):
        # 000950 真实翻车点:跟踪「沪深300非银行金融指数」截到「沪深300」命中宽基 sh000300
        class _Over:
            def fetch_fund_tracking_index(self, code):
                return "沪深300非银行金融指数"

            def search_index_candidates_qt(self, name):
                # 只有截到「沪深300」才命中(宽基),命中名远短于跟踪名 → 应被闸拒
                return [("sh000300", "沪深300")] if name == "沪深300" else []
        assert ar.resolve_anchor("000950", fetcher=_Over()) is None  # 拒 → 回落关键字

    def test_exact_match_accepted(self):
        assert ar._index_name_matches("中证银行指数", "中证银行")
        assert ar._index_name_matches("创业板指数(价格)", "创业板指数")
        assert ar._index_name_matches("中证500指数收益率", "中证500")

    def test_prefix_high_overlap_accepted(self):
        # 中证人工智能(命中)vs 中证人工智能主题(跟踪)→ 6/8=0.75 ≥0.7
        assert ar._index_name_matches("中证人工智能主题指数", "中证人工智能")

    def test_low_overlap_rejected(self):
        assert not ar._index_name_matches("沪深300非银行金融指数", "沪深300")  # 5/9=0.56
        assert not ar._index_name_matches("中证全指证券公司指数", "中证全指")    # 4/8=0.5

    def test_prefix_ending_in_digit_rejected(self):

        assert not ar._index_name_matches("中证A50指数", "中证A500")
        assert not ar._index_name_matches("中证2000指数", "中证200")
        assert not ar._index_name_matches("中证100指数", "中证1000")
        assert not ar._index_name_matches("沪深300运输指数", "沪深300")
        assert not ar._index_name_matches("上证50AH优选指数", "上证50")

    def test_digit_names_still_match_when_equal_or_short_alias(self):
        """数字结尾的名字完全相等照旧命中;前缀不止于数字的官方简称(国证新能)不受影响。"""
        assert ar._index_name_matches("中证A500指数", "中证A500")
        assert ar._index_name_matches("中证1000指数", "中证1000")
        assert ar._index_name_matches("创业板50指数", "创业板50")
        assert ar._index_name_matches("国证新能源指数", "国证新能")
        assert ar._index_name_matches("创业板指数(价格)", "创业板指")

    def test_digit_boundary_rejection_falls_back_to_keyword(self):
        """解析命中「中证A500」但跟踪「中证A50」→ 主锚 None(回落关键字),不再静默锚到 A500。"""
        f = _FakeFetcher("中证A50指数", "sh000510", matched="中证A500")
        assert ar.resolve_anchor("021207", fetcher=f) is None

    def test_norm_index_name_strips_suffixes(self):
        assert ar._norm_index_name("创业板指数(价格)") == "创业板"
        assert ar._norm_index_name("中证银行指数收益率") == "中证银行"


class TestShadowCandidateHarvest:
    """v1.8.0:resolve_anchor 同次响应顺手收影子锚候选(零新增 HTTP)——domestic + 去主锚 + capped。"""

    def test_candidates_collected_excluding_primary(self):
        f = _FakeFetcher("中证银行指数", "sz399986",
                         candidates=[("sz399987", "中证银行AH"), ("sh000300", "沪深300")])
        strat = ar.resolve_anchor("009860", fetcher=f)
        assert strat["anchor"] == "sz399986"
        assert strat["candidates"] == ["sz399987", "sh000300"]   # 主锚不在候选内
        assert strat["candidate_names"] == {"sz399987": "中证银行AH", "sh000300": "沪深300"}

    def test_candidate_names_persisted_and_peeked(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "ar.json")
        f = _FakeFetcher("中证银行指数", "sz399986", candidates=[("sz399987", "中证银行AH")])
        ar.get_resolved_anchor("009860", fetcher=f)
        assert ar.peek_all_shadow_candidate_names().get("009860", {}) == {"sz399987": "中证银行AH"}
        assert ar.peek_all_shadow_candidate_names()["009860"] == {"sz399987": "中证银行AH"}

    def test_primary_excluded_even_if_echoed_in_hits(self):
        f = _FakeFetcher("中证银行指数", "sz399986",
                         candidates=[("sz399986", "中证银行"), ("sz399987", "x")])
        assert ar.resolve_anchor("009860", fetcher=f)["candidates"] == ["sz399987"]

    def test_non_domestic_candidate_filtered(self):
        f = _FakeFetcher("中证银行指数", "sz399986", candidates=[("usIXIC", "纳指")])
        assert ar.resolve_anchor("009860", fetcher=f)["candidates"] == []

    def test_capped_at_max(self):
        extra = [(f"sz39900{i}", f"指数{i}") for i in range(5)]
        f = _FakeFetcher("中证银行指数", "sz399986", candidates=extra)
        cands = ar.resolve_anchor("009860", fetcher=f)["candidates"]
        assert len(cands) == ar._SHADOW_CANDIDATE_MAX

    def test_persisted_and_peeked(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "ar.json")
        f = _FakeFetcher("中证银行指数", "sz399986", candidates=[("sz399987", "中证银行AH")])
        ar.get_resolved_anchor("009860", fetcher=f)
        assert ar.peek_all_shadow_candidates().get("009860", []) == ["sz399987"]

    def test_peek_excludes_applied_anchor(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "ar.json")
        f = _FakeFetcher("中证银行指数", "sz399986",
                         candidates=[("sz399987", "x"), ("sh000300", "沪深300")])
        ar.get_resolved_anchor("009860", fetcher=f)
        # 当前已迁到 sz399987 → peek 把它从候选里剔掉
        assert ar.peek_all_shadow_candidates({"009860": "sz399987"}).get("009860", []) == ["sh000300"]
        allc = ar.peek_all_shadow_candidates(applied={"009860": "sz399987"})
        assert allc["009860"] == ["sh000300"]

    def test_miss_clears_stale_candidates(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "ar.json")
        ar.get_resolved_anchor("009860",
                               fetcher=_FakeFetcher("中证银行指数", "sz399986", candidates=[("sz399987", "x")]))
        assert ar.peek_all_shadow_candidates().get("009860", []) == ["sz399987"]
        # v1.15.3:再解析 miss(force 重解、无命中)先保留旧锚与候选;连续 14 天都没找到才撤销并清空候选
        t0 = time.time()
        ar.get_resolved_anchor("009860", fetcher=_FakeFetcher("某冷门指数", None), force=True, now=t0)
        assert ar.peek_all_shadow_candidates().get("009860", []) == ["sz399987"]
        ar.get_resolved_anchor("009860", fetcher=_FakeFetcher("某冷门指数", None), force=True,
                               now=t0 + ar._MISS_REVOKE_AFTER)
        assert ar.peek_all_shadow_candidates().get("009860", []) == []


class TestResolveCache:
    def test_transaction_lock_follows_monkeypatched_cache_path(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "ar.json")
        lock = ar._resolve_lock()
        assert lock is ar._resolve_lock()  # 同进程同文件复用同一把 RLock
        assert lock._lock_path == tmp_path / "ar.json.lock"

    def test_cache_hit_skips_network(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "ar.json")
        f = _FakeFetcher("中证银行指数", "sz399986")
        s1 = ar.get_resolved_anchor("009860", fetcher=f, now=1000.0)
        assert s1["anchor"] == "sz399986"
        # peek 纯读盘命中,不需 fetcher
        assert ar.peek_resolved_anchor("009860")["anchor"] == "sz399986"
        # 未过期:换一个会返回不同结果的 fetcher,仍命中旧缓存
        s2 = ar.get_resolved_anchor("009860", fetcher=_FakeFetcher("X", "sz000001"), now=1000.0 + 10)
        assert s2["anchor"] == "sz399986"

    def test_miss_cached_short_and_retried(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "ar.json")
        # 首次无跟踪标的 → 缓存 None(miss),peek 返 None
        ar.get_resolved_anchor("009860", fetcher=_FakeFetcher(None, None), now=1000.0)
        assert ar.peek_resolved_anchor("009860") is None
        # 超过 miss TTL(1d)后重试,这次解析成功
        s = ar.get_resolved_anchor("009860", fetcher=_FakeFetcher("中证银行指数", "sz399986"),
                                   now=1000.0 + ar._TTL_MISS + 1)
        assert s["anchor"] == "sz399986"


class TestPeekAllResolved:
    """v1.7.9:整表纯读 + domestic 守门(codex P3-2)——
    缓存被手工污染(非 domestic / 脏 qt)时不让无效锚冒充「值得切到 X」。"""

    def test_returns_only_valid_domestic(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "ar.json")
        # 手工污染缓存:1 个有效 domestic、1 个非 domestic(脏)、1 个 miss(anchor=None)
        ar._save({
            "good": {"anchor": "sz399986", "desc": "中证银行", "tracking": "中证银行",
                     "anchor_source": "f10", "ts": 1000.0},
            "dirty": {"anchor": "usINX", "desc": "标普", "tracking": "标普",
                      "anchor_source": "f10", "ts": 1000.0},
            "miss": {"anchor": None, "desc": None, "tracking": None,
                     "anchor_source": None, "ts": 1000.0},
        })
        out = ar.peek_all_resolved()
        assert set(out) == {"good"}           # 仅 domestic 入选;脏锚 / miss 都被守门挡掉
        assert out["good"]["anchor"] == "sz399986"

    def test_empty_cache(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "ar.json")
        assert ar.peek_all_resolved() == {}


class TestRefreshRatelimit:
    """v1.7.6:批量刷新触网后限速,防全批 TTL 过期一次性突发打 F10/smartbox 限流。"""

    def test_sleeps_only_on_real_fetch(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "ar.json")
        slept = []
        monkeypatch.setattr(ar.time, "sleep", lambda d: slept.append(d))
        f = _FakeFetcher("中证银行指数", "sz399986")
        funds = [{"code": "009860", "name": "x"}, {"code": "007464", "name": "y"}]
        # 首轮全 miss → 2 只都触网 → 各限速一次
        ar.refresh_holdings_anchors(funds, fetcher=f, now=1000.0, delay=5.0)
        assert slept == [5.0, 5.0]
        # 再刷:缓存命中(未过期)→ 不触网不限速
        slept.clear()
        ar.refresh_holdings_anchors(funds, fetcher=f, now=1000.0 + 10, delay=5.0)
        assert slept == []

    def test_delay_zero_skips_sleep(self, tmp_path, monkeypatch):
        # delay=0(测试 / 加基金单只急用)即便触网也不限速
        monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "ar.json")
        slept = []
        monkeypatch.setattr(ar.time, "sleep", lambda d: slept.append(d))
        ar.refresh_holdings_anchors([{"code": "009860", "name": "x"}],
                                    fetcher=_FakeFetcher("中证银行指数", "sz399986"),
                                    now=1000.0, delay=0)
        assert slept == []


# ── monitor 集成 ─────────────────────────────────────────────
def _eng():
    return LiveMonitorEngine()


@pytest.fixture
def override_table(monkeypatch):
    """v1.9.0:显式手动锚注入通道 = 全局 anchor_overrides 表(monkeypatch 成内存表)。"""
    table = {}
    monkeypatch.setattr(anchor_overrides, "load_overrides", lambda: table)
    return table


class TestIsValidAnchorRelaxed:
    def test_domestic_index_code_accepted(self):
        assert _eng()._is_valid_anchor("sz399986")  # 不在 IDX_TO_QT 也接受(domestic 形态)
        assert _eng()._is_valid_anchor("sh000300")

    def test_overseas_still_via_pool(self):
        assert _eng()._is_valid_anchor("usIXIC")  # IDX_TO_QT 成员
        assert _eng()._is_valid_anchor("usNDX")
        assert _eng()._is_valid_anchor("hkHSI")

    def test_garbage_rejected(self):
        assert not _eng()._is_valid_anchor("bogusXYZ")
        assert not _eng()._is_valid_anchor("sz39998")   # 5 位
        assert not _eng()._is_valid_anchor("")

    def test_bj_index_code_accepted(self):
        assert _eng()._is_valid_anchor("bj899050")      # v1.13.6 北交所指数
        assert not _eng()._is_valid_anchor("bj89905")   # 5 位照旧拒


class TestResolveStrategyPriority:
    def test_resolved_beats_keyword(self, monkeypatch):
        # 解析缓存命中 → 优先于名称关键字(否则 009860「银行」掉兜底 sh000300)
        monkeypatch.setattr("core.engine.monitor.peek_resolved_anchor",
                            lambda code: {"anchor": "sz399986", "desc": "中证银行指数跟踪"})
        strat = _eng()._resolve_strategy("009860", {"code": "009860", "name": "易方达中证银行ETF联接(LOF)C"})
        assert strat["anchor"] == "sz399986"
        assert strat["desc"] == "中证银行指数跟踪"

    def test_explicit_still_wins_over_resolved(self, monkeypatch):
        monkeypatch.setattr("core.engine.monitor.peek_resolved_anchor",
                            lambda code: {"anchor": "sz399986", "desc": "x"})
        strat = _eng()._resolve_strategy(
            "009860", {"code": "009860", "name": "x"}, {"anchor": "sh000300"})
        assert strat["anchor"] == "sh000300"  # 用户显式 anchor 最高优先

    def test_no_resolved_falls_back_to_keyword(self, monkeypatch):
        monkeypatch.setattr("core.engine.monitor.peek_resolved_anchor", lambda code: None)
        strat = _eng()._resolve_strategy("007474", {"code": "007474", "name": "华夏创业板成长ETF联接A"})
        assert strat["anchor"] == "sz399006"  # 关键字兜底不变


class TestAutoMigrateExisting:
    def _entry(self, anchor):
        return {
            "strategy": {"algo_id": "INDEX", "anchor": anchor, "desc": "沪深300拟合"},
            "strategy_ts": 1.0,
            "error_history": [{"date": "2026-05-28", "diff": 0.5}],
            "candidate_errors": {"fit": [{"date": "2026-05-28", "diff": 0.5}]},
            "error_offset": 0.3,
            "pending_estimates": {"20260601": {"rate": 1.0}},
            "actual": {"rate": 0.1}, "actual_ts": 100.0,
        }

    def test_resolved_migrates_and_clears(self, monkeypatch):
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved",
                            lambda: {"009860": {"anchor": "sz399986", "desc": "中证银行指数跟踪"}})
        c = {"009860": self._entry("sh000300")}
        _eng()._init_strategies([{"code": "009860", "name": "易方达中证银行ETF联接(LOF)C"}], c)
        ent = c["009860"]
        assert ent["strategy"]["anchor"] == "sz399986"
        assert ent["strategy_ts"] != 1.0  # 刷新
        for k in ("error_history", "candidate_errors", "error_offset", "pending_estimates", "actual"):
            assert k not in ent, f"{k} 应被清(换 anchor 非等价变更)"

    def test_resolved_same_as_current_idempotent(self, monkeypatch):
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved",
                            lambda: {"009860": {"anchor": "sz399986", "desc": "x"}})
        c = {"009860": self._entry("sz399986")}
        _eng()._init_strategies([{"code": "009860", "name": "x"}], c)
        ent = c["009860"]
        assert ent["strategy_ts"] == 1.0  # 未刷新
        assert "error_history" in ent  # 未清(幂等)

    def test_explicit_anchor_blocks_auto_migrate(self, monkeypatch, override_table):
        # 全局 anchor_overrides 有显式手动锚 → 走显式路径,解析自动迁移不介入
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved",
                            lambda: {"009860": {"anchor": "sz399986", "desc": "x"}})
        c = {"009860": self._entry("sh000300")}
        override_table["009860"] = {"anchor": "sh000300"}
        _eng()._init_strategies([{"code": "009860", "name": "x"}], c)
        ent = c["009860"]
        assert ent["strategy"]["anchor"] == "sh000300"  # 显式与现值一致 → 幂等,不被解析迁移
        assert "error_history" in ent

    def test_no_resolved_leaves_untouched(self, monkeypatch):
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved", lambda: {})
        c = {"009860": self._entry("sh000300")}
        _eng()._init_strategies([{"code": "009860", "name": "易方达中证银行ETF联接(LOF)C"}], c)
        ent = c["009860"]
        assert ent["strategy"]["anchor"] == "sh000300"  # 无解析 → 不动历史 cache
        assert "error_history" in ent

    def test_init_reads_resolver_snapshot_once_and_uses_canonical_code(self, monkeypatch):
        calls = []

        def _peek_all():
            calls.append(1)
            return {"009860": {"anchor": "sz399986", "desc": "中证银行指数跟踪"}}

        monkeypatch.setattr("core.engine.monitor.peek_all_resolved", _peek_all)
        monkeypatch.setattr(
            "core.engine.monitor.peek_resolved_anchor",
            lambda code: pytest.fail(f"不应逐只读取解析缓存: {code}"),
        )
        cache = {}
        _eng()._init_strategies(
            [{"code": " 009860 ", "name": "易方达中证银行ETF联接(LOF)C"}], cache)

        assert calls == [1]
        assert cache[" 009860 "]["strategy"]["anchor"] == "sz399986"


class TestAnchorSourceProvenance:
    """v1.7.3:strategy 生成点 anchor_source 打标(各路径来源 + f10 带 tracking)。"""

    def test_resolved_marks_f10_with_tracking(self, monkeypatch):
        monkeypatch.setattr("core.engine.monitor.peek_resolved_anchor",
                            lambda code: {"anchor": "sz399986", "desc": "中证银行指数跟踪", "tracking": "中证银行指数"})
        strat = _eng()._resolve_strategy("009860", {"code": "009860", "name": "易方达中证银行ETF联接(LOF)C"})
        assert strat["anchor_source"] == "f10"
        assert strat["tracking"] == "中证银行指数"

    def test_explicit_marks_manual(self, monkeypatch):
        monkeypatch.setattr("core.engine.monitor.peek_resolved_anchor", lambda code: None)
        strat = _eng()._resolve_strategy(
            "009860", {"code": "009860", "name": "x"}, {"anchor": "sh000300"})
        assert strat["anchor_source"] == "manual"

    def test_keyword_fallback_marks_keyword(self, monkeypatch):
        monkeypatch.setattr("core.engine.monitor.peek_resolved_anchor", lambda code: None)
        strat = _eng()._resolve_strategy("007474", {"code": "007474", "name": "华夏创业板成长ETF联接A"})
        assert strat["anchor"] == "sz399006"
        assert strat["anchor_source"] == "keyword"

    def test_default_marks_default(self, monkeypatch):
        monkeypatch.setattr("core.engine.monitor.peek_resolved_anchor", lambda code: None)
        strat = _eng()._resolve_strategy("000001", {"code": "000001", "name": "华夏成长混合"})
        assert strat["anchor"] == "sh000300"
        assert strat["anchor_source"] == "default"

    def test_bond_marks_none(self):
        strat = _eng().get_basic_strategy("000001", "某某纯债债券A")
        assert strat["algo_id"] == "BOND"
        assert strat["anchor_source"] == "none"

    def test_convertible_marks_keyword_not_default(self):
        # 转债用中证转债对口锚,关键字识别出来的 → keyword(approximate),不是 default
        strat = _eng().get_basic_strategy("163816", "中银转债增强债券A")
        assert strat["algo_id"] == "INDEX"
        assert strat["anchor"] == "sh000832"
        assert strat["desc"] == "中证转债跟踪"
        assert strat["anchor_source"] == "keyword"


class TestBackfillAnchorSource:
    """v1.7.3:存量 strategy(无 anchor_source)就地补判,不动 anchor/不刷 ts/不清表。"""

    def _entry(self, anchor, desc, algo="INDEX"):
        return {"strategy": {"algo_id": algo, "anchor": anchor, "desc": desc},
                "strategy_ts": 1.0, "error_history": [{"date": "2026-05-28", "diff": 0.5}]}

    def test_backfill_f10_from_cache(self, monkeypatch):
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved",
                            lambda: {"009860": {"anchor": "sz399986", "tracking": "中证银行指数"}})
        c = {"009860": self._entry("sz399986", "中证银行指数跟踪")}
        _eng()._init_strategies([{"code": "009860", "name": "x"}], c)
        s = c["009860"]["strategy"]
        assert s["anchor_source"] == "f10"
        assert s["tracking"] == "中证银行指数"
        assert c["009860"]["strategy_ts"] == 1.0   # 补字段不刷 ts
        assert "error_history" in c["009860"]       # 补字段不清表

    def test_backfill_keyword_from_name(self, monkeypatch):
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved", lambda: {})
        c = {"007474": self._entry("sz399006", "创业板跟踪")}
        _eng()._init_strategies([{"code": "007474", "name": "华夏创业板成长ETF联接A"}], c)
        assert c["007474"]["strategy"]["anchor_source"] == "keyword"

    def test_backfill_default(self, monkeypatch):
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved", lambda: {})
        c = {"000001": self._entry("sh000300", "沪深300拟合", algo="BASIC")}
        _eng()._init_strategies([{"code": "000001", "name": "华夏成长混合"}], c)
        assert c["000001"]["strategy"]["anchor_source"] == "default"

    def test_backfill_explicit_manual(self, monkeypatch, override_table):
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved", lambda: {})
        c = {"009860": self._entry("sh513800", "日经225跟踪")}
        override_table["009860"] = {"anchor": "sh513800"}
        _eng()._init_strategies([{"code": "009860", "name": "x"}], c)
        assert c["009860"]["strategy"]["anchor_source"] == "manual"

    def test_backfill_explicit_same_anchor_adopts_desc(self, monkeypatch, override_table):
        # codex round-3 P2:存量无 anchor_source + 显式同锚 + 手写 desc → desc 也采用
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved", lambda: {})
        c = {"007474": {"strategy": {"algo_id": "INDEX", "anchor": "sz399006", "desc": "旧desc"},
                        "strategy_ts": 1.0, "error_history": [{"date": "2026-05-28", "diff": 0.5}]}}
        override_table["007474"] = {"anchor": "sz399006", "desc": "我的自定义"}
        _eng()._init_strategies([{"code": "007474", "name": "x"}], c)
        s = c["007474"]["strategy"]
        assert s["anchor_source"] == "manual"
        assert s["desc"] == "我的自定义"            # 手写 desc 采用(P2 修复)
        assert "error_history" in c["007474"]        # 不清表

    def test_backfill_skips_when_already_present(self, monkeypatch):
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved", lambda: {})
        e = self._entry("sz399986", "x")
        e["strategy"]["anchor_source"] = "f10"
        c = {"009860": e}
        _eng()._init_strategies([{"code": "009860", "name": "x"}], c)
        assert c["009860"]["strategy"]["anchor_source"] == "f10"   # 已有不被覆盖


class TestF10ProvenanceUpgrade:
    """codex P1:F10 解析到与现值【相同】anchor 时,把 keyword/default provenance 升级到 f10
    (anchor 没变 → 不刷 ts/不清误差表),否则真 F10 精确命中会一直显示 unresolved/approximate。"""

    def _entry(self, anchor, source, algo="INDEX"):
        return {"strategy": {"algo_id": algo, "anchor": anchor, "desc": "原desc", "anchor_source": source},
                "strategy_ts": 1.0, "error_history": [{"date": "2026-05-28", "diff": 0.5}]}

    def test_default_same_anchor_upgrades_to_f10(self, monkeypatch):
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved",
                            lambda: {"110011": {"anchor": "sh000300", "desc": "沪深300跟踪", "tracking": "沪深300"}})
        c = {"110011": self._entry("sh000300", "default", algo="BASIC")}
        _eng()._init_strategies([{"code": "110011", "name": "x"}], c)
        s = c["110011"]["strategy"]
        assert s["anchor_source"] == "f10"          # default → f10(洞修复)
        assert s["tracking"] == "沪深300"
        assert s["desc"] == "沪深300跟踪"            # desc 也上浮
        assert c["110011"]["strategy_ts"] == 1.0    # 同锚不刷 ts
        assert "error_history" in c["110011"]        # 同锚不清误差表

    def test_keyword_same_anchor_upgrades_to_f10(self, monkeypatch):
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved",
                            lambda: {"007474": {"anchor": "sz399006", "tracking": "创业板指"}})
        c = {"007474": self._entry("sz399006", "keyword")}
        _eng()._init_strategies([{"code": "007474", "name": "x"}], c)
        assert c["007474"]["strategy"]["anchor_source"] == "f10"   # keyword → f10
        assert "error_history" in c["007474"]        # 不清表

    def test_already_f10_idempotent(self, monkeypatch):
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved",
                            lambda: {"009860": {"anchor": "sz399986", "tracking": "中证银行"}})
        c = {"009860": self._entry("sz399986", "f10")}
        _eng()._init_strategies([{"code": "009860", "name": "x"}], c)
        assert c["009860"]["strategy"]["anchor_source"] == "f10"
        assert c["009860"]["strategy_ts"] == 1.0    # 已是 f10 → 幂等不动

    def test_explicit_manual_not_overwritten(self, monkeypatch, override_table):
        # 显式 manual + F10 同 anchor → 上游 _has_explicit 拦住,manual 不被 F10 覆盖
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved",
                            lambda: {"110011": {"anchor": "sh000300", "tracking": "沪深300"}})
        c = {"110011": self._entry("sh000300", "manual")}
        override_table["110011"] = {"anchor": "sh000300"}
        _eng()._init_strategies([{"code": "110011", "name": "x"}], c)
        assert c["110011"]["strategy"]["anchor_source"] == "manual"  # 显式不被覆盖


class TestManualProvenanceUpgrade:
    """codex round-2 P1:用户显式写了与现值【相同】anchor 时,把 keyword/default/f10 升级到
    manual(手动是唯一来源事实),不刷 ts/不清表,从 f10 转 manual 时清掉 tracking。"""

    def _entry(self, anchor, source, tracking=None):
        s = {"algo_id": "INDEX", "anchor": anchor, "desc": "原desc", "anchor_source": source}
        if tracking:
            s["tracking"] = tracking
        return {"strategy": s, "strategy_ts": 1.0, "error_history": [{"date": "2026-05-28", "diff": 0.5}]}

    def test_keyword_same_anchor_explicit_upgrades_manual(self, monkeypatch, override_table):
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved", lambda: {})
        c = {"007474": self._entry("sz399006", "keyword")}
        override_table["007474"] = {"anchor": "sz399006"}
        _eng()._init_strategies([{"code": "007474", "name": "x"}], c)
        s = c["007474"]["strategy"]
        assert s["anchor_source"] == "manual"       # keyword → manual(洞修复)
        assert c["007474"]["strategy_ts"] == 1.0    # 同锚不刷 ts
        assert "error_history" in c["007474"]        # 不清表

    def test_f10_to_manual_drops_tracking(self, monkeypatch, override_table):
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved", lambda: {})
        c = {"009860": self._entry("sz399986", "f10", tracking="中证银行")}
        override_table["009860"] = {"anchor": "sz399986"}
        _eng()._init_strategies([{"code": "009860", "name": "x"}], c)
        s = c["009860"]["strategy"]
        assert s["anchor_source"] == "manual"
        assert "tracking" not in s                   # manual 清掉 F10 tracking

    def test_explicit_desc_adopted(self, monkeypatch, override_table):
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved", lambda: {})
        c = {"007474": self._entry("sz399006", "keyword")}
        override_table["007474"] = {"anchor": "sz399006", "desc": "我的自定义"}
        _eng()._init_strategies([{"code": "007474", "name": "x"}], c)
        assert c["007474"]["strategy"]["desc"] == "我的自定义"   # 手写 desc 采用

    def test_already_manual_idempotent(self, monkeypatch, override_table):
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved", lambda: {})
        c = {"007474": self._entry("sz399006", "manual")}
        override_table["007474"] = {"anchor": "sz399006"}
        _eng()._init_strategies([{"code": "007474", "name": "x"}], c)
        assert c["007474"]["strategy"]["anchor_source"] == "manual"
        assert c["007474"]["strategy_ts"] == 1.0    # 已 manual 幂等


class TestBenchmarkExtraction:
    """v1.7.4:业绩比较基准提取主指数腿(权重最高段 + 滤现金/债腿 + 剥装饰)。"""

    def test_single_index_strip_weight(self):
        assert ar.extract_primary_index_from_benchmark(
            "中证银行指数收益率*95%+银行活期存款利率(税后)*5%") == "中证银行指数"

    def test_cashflow_equity_leg_and_real_cash_or_bond(self):
        assert ar.extract_primary_index_from_benchmark(
            "国证自由现金流指数收益率*95%+银行活期存款利率(税后)*5%") == "国证自由现金流指数"
        assert ar.extract_primary_index_from_benchmark("现金收益率*95%+国证自由现金流指数*5%") is None
        assert ar.extract_primary_index_from_benchmark("国证自由现金流股债指数收益率*95%") is None

    def test_multi_index_picks_highest_weight(self):
        # 三指数复合:沪深300=50% 权重最高(港股 30% / 中债 20% 被压过/滤掉)
        assert ar.extract_primary_index_from_benchmark(
            "沪深300指数收益率*50%+中证香港300指数收益率*30%+中债总指数收益率*20%") == "沪深300指数"

    def test_full_width_operators(self):
        # ＋/× 全角乘加号归一 + 食品饮料
        assert ar.extract_primary_index_from_benchmark(
            "中证食品饮料指数收益率×95%＋银行活期存款利率(税后)×5%") == "中证食品饮料指数"

    def test_qdii_strip_decoration(self):
        # 剥「人民币计价的/总收益/收益率」装饰(提取出的海外名后续被 domestic 守门挡)
        assert ar.extract_primary_index_from_benchmark(
            "人民币计价的纳斯达克100总收益指数收益率") == "纳斯达克100指数"

    def test_all_noise_returns_none(self):
        assert ar.extract_primary_index_from_benchmark("银行活期存款利率(税后)") is None

    def test_bond_dominant_returns_none(self):
        # codex P1:主权重腿是债 → None(不硬取少数权益腿),债基回 BOND/default
        assert ar.extract_primary_index_from_benchmark("中债综合指数收益率*80%+沪深300指数收益率*20%") is None
        assert ar.extract_primary_index_from_benchmark("中证综合债指数*80%+沪深300指数*20%") is None

    def test_low_equity_primary_returns_none(self):
        # 权益主腿占比 < 50%(债/现金主导或权益太分散)→ None
        assert ar.extract_primary_index_from_benchmark(
            "沪深300指数收益率*40%+中证500指数收益率*35%+中证1000指数收益率*25%") is None

    def test_empty_or_none(self):
        assert ar.extract_primary_index_from_benchmark("") is None
        assert ar.extract_primary_index_from_benchmark(None) is None


class TestBenchmarkResolveFallback:
    """v1.7.4:跟踪标的 miss → 退业绩比较基准提主指数,source=f10_benchmark;海外腿被 domestic 守门挡。"""

    class _Fetcher:
        def __init__(self, tracking, benchmark, qt):
            self._t, self._b, self._qt = tracking, benchmark, qt

        def fetch_fund_tracking_index(self, code):
            return self._t

        def fetch_fund_benchmark(self, code):
            return self._b

        def search_index_candidates_qt(self, name):
            return [self._qt] if self._qt else []

    def test_benchmark_fallback_when_tracking_miss(self):
        f = self._Fetcher(None, "沪深300指数收益率*80%+中债总指数*20%", ("sh000300", "沪深300"))
        strat = ar.resolve_anchor("110011", fetcher=f)
        assert strat["anchor"] == "sh000300"
        assert strat["anchor_source"] == "f10_benchmark"

    def test_cashflow_benchmark_fallback(self):
        f = self._Fetcher(None, "国证自由现金流指数收益率*95%+活期存款利率*5%",
                          ("sz980092", "国证自由现金流指数"))
        strat = ar.resolve_anchor("024074", fetcher=f)
        assert strat["anchor"] == "sz980092"
        assert strat["anchor_source"] == "f10_benchmark"

    def test_tracking_present_skips_benchmark(self):
        # 有跟踪标的 → 不退基准,source 仍 f10
        f = self._Fetcher("中证银行指数", "不该被用到", ("sz399986", "中证银行"))
        strat = ar.resolve_anchor("009860", fetcher=f)
        assert strat["anchor_source"] == "f10"

    def test_benchmark_overseas_leg_rejected(self):
        # 基准提取出海外指数 → smartbox 无 domestic 命中 → None(不污染)
        f = self._Fetcher(None, "人民币计价的纳斯达克100总收益指数收益率", None)
        assert ar.resolve_anchor("270042", fetcher=f) is None

    def test_benchmark_source_persisted_and_peeked(self, tmp_path, monkeypatch):
        # f10_benchmark 落盘后 peek 保留(不被 _entry_to_strategy 硬编回 f10)
        monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "anchor.json")
        f = self._Fetcher(None, "沪深300指数收益率*100%", ("sh000300", "沪深300"))
        ar.get_resolved_anchor("110011", fetcher=f)
        peeked = ar.peek_resolved_anchor("110011")
        assert peeked["anchor_source"] == "f10_benchmark"


class TestBenchmarkProvenancePreserved:
    """v1.7.4:benchmark 锚(f10_benchmark)经 _resolve_strategy/_init_strategies 迁移不被写回 f10
    (否则 adapt_status 错变 exact)。修 3 处硬编 f10。"""

    def test_resolve_strategy_preserves_benchmark_source(self, monkeypatch):
        monkeypatch.setattr("core.engine.monitor.peek_resolved_anchor",
                            lambda code: {"anchor": "sh000300", "desc": "沪深300跟踪",
                                          "anchor_source": "f10_benchmark", "tracking": "沪深300"})
        strat = _eng()._resolve_strategy("110011", {"code": "110011", "name": "某主动基金"})
        assert strat["anchor_source"] == "f10_benchmark"

    def test_init_migrate_preserves_benchmark_source(self, monkeypatch):
        # 换锚自动迁移:keyword → f10_benchmark(不硬写 f10)
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved",
                            lambda: {"110011": {"anchor": "sh000300", "anchor_source": "f10_benchmark", "tracking": "沪深300"}})
        c = {"110011": {"strategy": {"algo_id": "INDEX", "anchor": "sz399006", "desc": "x", "anchor_source": "keyword"},
                        "strategy_ts": 1.0, "error_history": []}}
        _eng()._init_strategies([{"code": "110011", "name": "x"}], c)
        assert c["110011"]["strategy"]["anchor_source"] == "f10_benchmark"

    def test_init_same_anchor_upgrades_to_benchmark(self, monkeypatch):
        # 同锚 provenance 升级:keyword → f10_benchmark(不刷 ts、不硬写 f10)
        monkeypatch.setattr("core.engine.monitor.peek_all_resolved",
                            lambda: {"110011": {"anchor": "sh000300", "anchor_source": "f10_benchmark", "tracking": "沪深300"}})
        c = {"110011": {"strategy": {"algo_id": "INDEX", "anchor": "sh000300", "desc": "x", "anchor_source": "keyword"},
                        "strategy_ts": 1.0, "error_history": [{"date": "x", "diff": 0.1}]}}
        _eng()._init_strategies([{"code": "110011", "name": "x"}], c)
        s = c["110011"]["strategy"]
        assert s["anchor_source"] == "f10_benchmark"
        assert c["110011"]["strategy_ts"] == 1.0   # 同锚不刷 ts


class TestPickPrimaryPrefersExactIdentity:
    """v1.15.3(11-10 审查 P2):精确同名优先;兄弟指数同时过前缀闸时判歧义、不取第一条。"""

    def test_exact_name_beats_first_hit(self):
        hits = [("sh000300", "沪深300"), ("sz399300", "沪深300指数")]
        assert ar._pick_primary("沪深300指数", hits) == "sh000300"
        hits = [("sh000852", "中证1000"), ("sh000905", "中证500")]
        assert ar._pick_primary("中证500指数", hits) == "sh000905"

    def test_sibling_names_passing_prefix_gate_are_ambiguous(self):
        hits = [("sz399975", "中证全指证券公司"), ("sz399976", "中证全指证券公司A")]
        assert ar._pick_primary("中证全指证券公司B", hits) is None

    def test_unique_fuzzy_first_hit_still_accepted(self):
        hits = [("sz399986", "中证银行"), ("sh000001", "上证指数")]
        assert ar._pick_primary("中证银行指数(价格)", hits) == "sz399986"

    def test_first_hit_failing_gate_is_rejected(self):
        hits = [("sh000300", "沪深300"), ("sh000016", "上证50")]
        assert ar._pick_primary("沪深300非银行金融", hits) is None


class TestKeyword1000Rule:
    """v1.15.3(11-10 审查 P2):「1000」不再被配成中证500。"""

    def test_csi1000_maps_to_csi1000(self):
        from core import anchor_catalog
        assert anchor_catalog.basic_strategy("南方中证1000ETF联接A")["anchor"] == "sh000852"
        assert anchor_catalog.basic_strategy("华夏中证500ETF联接A")["anchor"] == "sh000905"

    def test_bare_1000_no_longer_matches_csi500(self):
        from core import anchor_catalog
        assert anchor_catalog.basic_strategy("某某国证1000指数增强")["anchor"] != "sh000905"
