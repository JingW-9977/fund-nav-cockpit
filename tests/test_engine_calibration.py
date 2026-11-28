"""估值阶梯、待配对槽的日期键、区间与汇率分量的引擎级回归。

v1.16.0:天天基金盘中估值(GSZ)2026-07 下线后再无数据,依赖它的混合权重、硬降级、延迟配对与盘后失真守门
随之删除,对应的用例一并删掉;其余用例改以拟合(锚指数)为模型来源。锁住的契约:
1. `_resolve_estimated_rate` 的阶梯:拟合 → 债基均值 → 回显官方;拟合误差再大也不再「降级」到别的来源;
2. `_estimate_fund` 写 pending_estimates 用**本基金锚的报价日**(真外盘再按净值日映射),不是全局 max_price_date;
   多个净值日的槽并存;
3. 区间(band)、汇率分量(fx)与盘中快照的字段契约。
"""
from unittest.mock import patch
from types import SimpleNamespace

import pytest

from core.engine.monitor import LiveMonitorEngine
from core.timeutil import today_bjt
from core.valuation import nav_alignment
from tests.valuation_fixtures import session_timestamp
from core.valuation.constants import _CANDIDATE_FORMULA_VERSIONS

_FX_TEST_TS = session_timestamp("20260509")


@pytest.fixture(autouse=True)
def fixed_fx_source_clock():
    """本文件 FX 算例的指数日期固定为 5 月 9 日，汇率源时钟与之对齐。"""
    with patch("core.valuation.fx_quality.time", SimpleNamespace(time=lambda: _FX_TEST_TS)):
        yield


class TestResolveEstimatedRateLadder:
    """v1.16.0:阶梯只剩 拟合 → 均值 → 官方。拟合误差大不再换来源(以前会「降级」成纯盘中估值)。"""

    def _resolve(self, fit_rate, fit_mae, is_overseas=False):
        eng = LiveMonitorEngine()
        cache = {"600000": {"deviation": {"fit_mae": fit_mae}}}
        strat = {"algo_id": "INDEX", "anchor": "sh000300", "desc": ""}
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=fit_rate):
            return eng._resolve_estimated_rate(
                "600000", strat, cache, prices={},
                bond_avg={}, is_overseas=is_overseas, nav_date="20260511", act={"rate": 0.7},
            )

    @pytest.mark.parametrize("fit_mae", [0.0, 0.99, 1.0, 1.5, None])
    def test_fit_is_used_whatever_its_recent_error(self, fit_mae):
        rate, src, fx_adj, fx_pair, fx_mode = self._resolve(2.0, fit_mae)
        assert (rate, src) == (2.0, "拟合")
        assert (fx_adj, fx_pair, fx_mode) == (0.0, None, None)

    def test_overseas_suffix_follows_the_fund(self):
        _rate, src, *_ = self._resolve(2.0, 0.2, is_overseas=True)
        assert src == "拟合(海外)"

    def test_no_fit_echoes_the_latest_official_rate(self):
        rate, src, fx_adj, fx_pair, fx_mode = self._resolve(None, 0.2)
        assert (rate, src) == (0.7, "官方")
        assert (fx_adj, fx_pair, fx_mode) == (0.0, None, None)


class TestResolveEstimatedRateBondBranch:
    """M6:债券均值分支的**可用性**必须写进分支条件,不能靠 `.get(code, 0.0)` 兜底。

    `_compute_bond_averages` 抓取失败时该 code 根本不进 bond_avg 表;旧写法把「没抓到」
    呈现成 est_rate=0.0 + est_source="均值",前端渲染「今日 0.00%(均值)」,与真实平盘
    不可区分。修法是 `algo_id == "BOND" and bond_rate is not None`,取不到就落到末尾
    官方分支;合法 0.0 仍走「均值」(0.0 is not None 为真)。
    """

    def _resolve(self, bond_avg, act_rate=1.11):
        eng = LiveMonitorEngine()
        cache = {"000001": {"deviation": {}}}
        strat = {"algo_id": "BOND", "anchor": "NONE", "desc": ""}
        # BOND 无 fit,直接落到 bond/官方兜底两个分支
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=None):
            return eng._resolve_estimated_rate(
                "000001", strat, cache, prices={}, bond_avg=bond_avg, is_overseas=False, nav_date="20260511",
                act={"rate": act_rate},
            )

    def test_bond_avg_hit_uses_mean(self):
        rate, src, _fx, _pair, _fx_mode = self._resolve({"000001": 0.4})
        assert rate == 0.4
        assert src == "均值"

    def test_legit_zero_mean_still_labeled_mean(self):
        # ★ 真平盘:均值算出来就是 0.0 —— 必须保留「均值」标签,不能被当成缺失
        rate, src, _fx, _pair, _fx_mode = self._resolve({"000001": 0.0})
        assert rate == 0.0
        assert src == "均值"

    def test_fetch_failure_falls_back_to_official_not_fake_zero(self):
        # ★ 抓取失败(code 不在表里):不得出现 0.0 + "均值",应落官方 echo
        rate, src, _fx, _pair, _fx_mode = self._resolve({}, act_rate=1.11)
        assert src == "官方", "抓取失败不能伪装成均值"
        assert rate == 1.11
        assert not (rate == 0.0 and src == "均值")

    def test_other_bond_code_present_does_not_leak(self):
        # 表里有别的债基、本 code 缺 → 仍走官方,不借用他人的均值
        rate, src, _fx, _pair, _fx_mode = self._resolve({"000002": 0.4}, act_rate=-0.05)
        assert (rate, src) == (-0.05, "官方")

    def test_non_bond_algo_ignores_bond_avg(self):
        # 非 BOND 策略即便 bond_avg 里有同 code 也不该走均值分支(分支条件仍以 algo_id 为准)
        eng = LiveMonitorEngine()
        cache = {"000001": {"deviation": {}}}
        strat = {"algo_id": "INDEX", "anchor": "sh000300", "desc": ""}
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=None):
            rate, src, _fx, _pair, _fx_mode = eng._resolve_estimated_rate(
                "000001", strat, cache, prices={}, bond_avg={"000001": 0.4}, is_overseas=False, nav_date="20260511",
                act={"rate": 2.22},
            )
        assert (rate, src) == (2.22, "官方")


class TestClassifyConfidenceRetiredLabels:
    def test_retired_downgrade_label_has_no_special_rule(self):
        """「实时(降级)」不再产出,也不再有专门的可信度规则;旧标签读到了按普通在线估值处理,不崩。"""
        level, reason = LiveMonitorEngine._classify_confidence(est_source="实时(降级)", dev={"fit_mae": 1.2})
        assert level == "medium" and "已降级到纯实时估值" not in reason

    def test_stale_official_echo_reason_no_longer_mentions_the_retired_source(self):
        level, reason = LiveMonitorEngine._classify_confidence(est_source="官方", dev=None)
        assert level == "low" and reason == "无可用拟合估值,沿用昨日结算净值"


class TestFitEffectiveDate:
    """v0.5.64 codex P2(P0-1 三轮)反退化:_fit_effective_date 返回纯拟合路径下
    pending_estimates 应使用的 nav_date(本基金 strat 实际参与权重指数 p_date 的最大值)。

    旧逻辑里 _estimate_fund 纯拟合分支直接用全局 max_price_date 当 pending key,
    跨市场错位时(海外 anchor 给 Friday + A 股 prices 给 Monday)会把 QDII 估值
    写到 Monday 槽位,Friday 真 official 公布时 _record_error_history 按 Friday 找 →
    QDII 类基金 error_history 永远积累不起来。
    """

    def test_qdii_pending_key_offset_anchor_path(self):
        # INDEX 单 anchor 路径,is_overseas=True 也应 +1。
        # anchor=usIXIC + p_date=20260513(周三)→ pending key=20260514(周四)。
        eng = LiveMonitorEngine()
        strat = {"algo_id": "INDEX", "anchor": "usIXIC", "desc": ""}
        prices = {"usIXIC": {"date": "20260513", "change_pct": 1.5}}
        assert eng._fit_effective_date(
            strat, "20260512", prices, is_overseas=True,
            us_nav_day_mode=nav_alignment.NAV_DAY_MODE_US_NEXT,
        ) == "20260514"

    def test_qdii_pending_key_anchor_path_no_offset_when_is_overseas_false(self):
        # anchor=usIXIC 但 is_overseas=False(异常调用 / 调用方未识别为海外)→ 不偏移,
        # 保留旧行为(回退 default 一致)。
        eng = LiveMonitorEngine()
        strat = {"algo_id": "INDEX", "anchor": "usIXIC", "desc": ""}
        prices = {"usIXIC": {"date": "20260513", "change_pct": 1.5}}
        assert eng._fit_effective_date(strat, "20260512", prices, is_overseas=False) == "20260513"

    def test_qdii_pending_key_offset_anchor_path_cn_listed_etf(self):
        # INDEX 单 anchor 路径:anchor=sh513100(CN-listed ETF)即便 is_overseas=True 也不偏移。
        eng = LiveMonitorEngine()
        strat = {"algo_id": "INDEX", "anchor": "sh513100", "desc": ""}
        prices = {"sh513100": {"date": "20260513", "change_pct": 1.5}}
        assert eng._fit_effective_date(strat, "20260512", prices, is_overseas=True) == "20260513"

    def test_fit_effective_pair_anchor_path_true_foreign_pre_shift(self):
        # anchor 路径(INDEX 算法)同样要返回 unshifted p_date 作为 pre_shift。
        eng = LiveMonitorEngine()
        strat = {"algo_id": "INDEX", "anchor": "usIXIC", "desc": ""}
        prices = {"usIXIC": {"date": "20260513", "change_pct": 1.2}}
        final, pre_shift = eng._fit_effective_pair(
            strat, "20260512", prices, is_overseas=True,
            us_nav_day_mode=nav_alignment.NAV_DAY_MODE_US_NEXT,
        )
        assert final == "20260514"
        assert pre_shift == "20260513"

    def test_fit_effective_pair_empty_returns_empty_pair(self):
        # BOND / 无匹配 → ("", ""),保证调用方对 pre_shift 守门("falsy → skip pop")
        # 不会被 None 之类的歧义值打破。
        eng = LiveMonitorEngine()
        assert eng._fit_effective_pair({"algo_id": "BOND"}, "20260508", {}) == ("", "")
        # 无匹配 anchor(prices 为空)→ ("", "")(调用方 fallback 到 max_price_date)
        assert eng._fit_effective_pair({"algo_id": "INDEX", "anchor": "usIXIC", "desc": ""}, "20260508", {}) == ("", "")

    def test_next_china_workday_yyyymmdd_helper(self):
        # 直接测 helper:weekday → 次日;Friday → Monday;非法输入回退原值。
        nxt = LiveMonitorEngine._next_china_workday_yyyymmdd
        assert nxt("20260513") == "20260514"  # Wed → Thu
        assert nxt("20260514") == "20260515"  # Thu → Fri
        assert nxt("20260515") == "20260518"  # Fri → Mon(跳周末)
        assert nxt("20260516") == "20260518"  # Sat → Mon(理论场景:p_date 不会落在周末,守门)
        assert nxt("20260517") == "20260518"  # Sun → Mon
        assert nxt("not-a-date") == "not-a-date"  # 异常输入回退

    def test_next_china_workday_skips_legal_holidays(self):
        # v1.8.11:感知法定节假日(chinese_calendar 交易所口径),连休不再产孤儿 pending 槽。
        # 预期值 2026-07-02 用已装 chinese-calendar 实测坐实(元旦 01-01/01-02 连休、国庆休至 10-07)。
        nxt = LiveMonitorEngine._next_china_workday_yyyymmdd
        assert nxt("20251231") == "20260105"  # 元旦连休 + 周末 → 下周一
        assert nxt("20260930") == "20261008"  # 国庆连休 → 10-08(旧 weekday 启发式会错给 10-01)

    def test_next_china_workday_uncovered_year_falls_back_weekend_only(self):
        # chinese_calendar 不覆盖 2099(NotImplementedError)→ 降级只跳周末,不抛异常。
        nxt = LiveMonitorEngine._next_china_workday_yyyymmdd
        assert nxt("20991231") == "21000101"  # Thu → Fri(降级路径,元旦假日不感知属预期)

    def test_index_single_anchor_overseas(self):
        # 非 BOND → 走 anchor 单点路径
        eng = LiveMonitorEngine()
        strat = {"algo_id": "INDEX", "anchor": "usIXIC", "desc": ""}
        prices = {"usIXIC": {"date": "20260508", "change_pct": 1.2}}
        assert eng._fit_effective_date(strat, "20260507", prices) == "20260508"

    def test_index_single_anchor_a_share(self):
        eng = LiveMonitorEngine()
        strat = {"algo_id": "INDEX", "anchor": "sh000300", "desc": ""}
        prices = {"sh000300": {"date": "20260511", "change_pct": 0.4}}
        assert eng._fit_effective_date(strat, "20260508", prices) == "20260511"

    def test_index_anchor_stale_returns_empty(self):
        # anchor p_date 不比 nav_date 新 → 返 ""(让调用方 fallback)
        eng = LiveMonitorEngine()
        strat = {"algo_id": "INDEX", "anchor": "usIXIC", "desc": ""}
        prices = {"usIXIC": {"date": "20260507", "change_pct": 1.2}}
        assert eng._fit_effective_date(strat, "20260508", prices) == ""

    def test_bond_returns_empty(self):
        # BOND 不走拟合 → 返 "",pending key 走 max_price_date 兜底
        eng = LiveMonitorEngine()
        strat = {"algo_id": "BOND", "desc": ""}
        assert eng._fit_effective_date(strat, "20260508", {}) == ""

class TestPendingEstimatesTradingDate:
    """pending_estimates[nav_date] 用 *本基金* 真实基准日(锚指数的报价日,真外盘再按净值日映射),
    不是全局 max_price_date,且按 nav_date 多槽存储。锚没有报价日时才回退 max_price_date。
    (v1.16.0 之前这个日期还可能来自盘中估值 GSZ 的时间戳;GSZ 移除后只由锚报价决定。)
    """

    @pytest.fixture(autouse=True)
    def qualified_zero_fx(self, monkeypatch):
        """日期键单测使用已合格的零涨跌汇率；源资格由 FX 回归独立覆盖。"""
        monkeypatch.setattr(LiveMonitorEngine, "_calc_fx_adjustment", lambda *a, **k: (0.0, "USDCNH"))

    def _make_item_cache(self, fit_mae=0.2, pending=None, act_date="2026-05-08"):
        # act_date 默认 5-08(昨日 NAV),让 _resolve_official_rate 不走"官方"早返,
        # 测试才能跑到拟合估值分支检查 pending_estimates 写入。
        item = {
            "code": "000001", "name": "测试基金", "shares": 100.0, "cost": 1.0,
            "history": [], "pending_sells": [],
        }
        entry = {
            "strategy": {"algo_id": "INDEX", "anchor": "sh000300", "desc": ""},
            "actual": {"rate": 0.0, "nav": 1.5, "base_nav": 1.5, "date": act_date},
            "deviation": {"fit_mae": fit_mae},
        }
        if pending is not None:
            entry["pending_estimates"] = pending
        return item, {"000001": entry}

    def test_anchor_quote_date_wins_over_global_max_price_date(self):
        """跨市场 / 节假日错位:本基金的锚停在 5-09,别的市场已经走到 5-11 —— 槽挂在锚自己的报价日。"""
        eng = LiveMonitorEngine()
        item, cache = self._make_item_cache()
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=2.0):
            eng._estimate_fund(
                item, cache, prices={"sh000300": {"date": "20260509"}}, bond_avg={}, max_price_date="20260511", is_overseas_keys=set(),
            )
        pending = cache["000001"]["pending_estimates"]
        assert "20260509" in pending, "用锚的报价日"
        assert "20260511" not in pending, "max_price_date 不应优先于本基金锚的报价日"
        assert pending["20260509"]["source"] == "拟合"
        assert pending["20260509"]["candidates"] == {"fit": 2.0}

    def test_fit_only_path_falls_back_to_max_price_date(self):
        # 锚没有报价日可参考 → 回退 max_price_date。
        eng = LiveMonitorEngine()
        item, cache = self._make_item_cache()
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=0.3):
            eng._estimate_fund(
                item, cache, prices={}, bond_avg={}, max_price_date="20260511", is_overseas_keys=set(),
            )
        pending = cache["000001"]["pending_estimates"]
        assert "20260511" in pending, "锚无报价日时 max_price_date 兜底"
        assert pending["20260511"]["source"] == "拟合"

    def test_multi_day_pending_slots_coexist(self):
        """P2 三轮核心反退化:同一基金多日估值各占独立 nav_date 槽位,
        新一日 monitor 不应 overwrite 上一日的待结算估值(QDII 等延迟基金场景)。
        """
        eng = LiveMonitorEngine()
        # day1:已有 5-09 的待结算估值(模拟之前那一轮 monitor 写下来的)
        pre_existing = {"20260509": {"rate": 0.30, "nav_date": "20260509", "source": "拟合(海外)"}}
        item, cache = self._make_item_cache(pending=pre_existing)
        # day2:新 monitor 写入 5-10 的估值(锚报价日 5-10)
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=2.0):
            eng._estimate_fund(
                item, cache, prices={"sh000300": {"date": "20260510"}}, bond_avg={}, max_price_date="20260510", is_overseas_keys=set(),
            )
        pending = cache["000001"]["pending_estimates"]
        # 两个 nav_date 槽位都在,5-09 没被 overwrite
        assert "20260509" in pending
        assert pending["20260509"]["rate"] == 0.30, "上一日待结算估值不能被新一日 overwrite"
        assert "20260510" in pending
        assert pending["20260510"]["source"] == "拟合"

    @pytest.mark.parametrize("residual", [
        {"rate": 0.22, "nav_date": "20260508", "source": "拟合"},
        "junk", None, ["20260508", 0.22],
    ])
    def test_residual_last_est_ignored_not_migrated(self, residual):
        """v1.12.7 起删除旧单槽 last_est → pending_estimates 迁移:旧 cache 若仍残留该键
        (任意形态),_estimate_fund 必须原样忽略 —— 不报错、不迁回 pending、不与 act.rate
        配对成误差样本,也不删改该键;本轮正常估值槽照写。"""
        eng = LiveMonitorEngine()
        item, cache = self._make_item_cache()  # act_date 默认 5-08, act.rate=0.0
        cache["000001"]["last_est"] = residual
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=2.0):
            eng._estimate_fund(
                item, cache, prices={}, bond_avg={}, max_price_date="20260510", is_overseas_keys=set(),
            )
        entry = cache["000001"]
        assert entry["last_est"] == residual, "残留键原样保留,不再被 pop"
        assert entry.get("error_history", []) == [], "残留 last_est 不得被配对成误差样本"
        pending = entry.get("pending_estimates", {})
        assert "20260508" not in pending, "残留 last_est 不再迁回 pending_estimates"
        assert "20260510" in pending, "本轮估值槽照常写入"

    def test_stale_official_fallback_skips_offset(self):
        """P2 五轮反退化:_resolve_estimated_rate 末尾兜底走 est_source="官方" 时,
        est_rate 只是 echo act.rate(沿用昨日结算)。error_offset 是基于"模型估值 vs official"
        学出的 bias,套用到 echo act.rate 上会让显示数字与 confidence_reason "沿用昨日结算"
        矛盾,数据中断时显示假修正"今日估值"误导用户。必须 skip offset。
        """
        eng = LiveMonitorEngine()
        item, cache = self._make_item_cache()
        # 历史里已有 0.3pp 的偏移(模型常年高估 0.3pp)
        cache["000001"]["error_offset"] = 0.3
        # fit 失效 → _resolve_estimated_rate 末尾 fallback est_source="官方",
        # est_rate = act["rate"] = 0.5(模拟昨日 NAV 的回报)
        cache["000001"]["actual"]["rate"] = 0.5
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=None):
            row = eng._estimate_fund(
                item, cache, prices={}, bond_avg={}, max_price_date="20260511", is_overseas_keys=set(),
            )
        # est_rate 应原样 echo act.rate=0.5,不被 offset=0.3 拉到 0.2
        assert row["est_source"] == "官方"
        assert row["est_rate"] == 0.5, "stale '官方' echo 不被 model-bias offset 拖偏"
        # row 透出的 error_offset 是"本次实际应用的偏移",未应用就是 0
        assert row["error_offset"] == 0.0
        # 也不应该把 echo 写进 pending_estimates 队列(老规则保留)
        assert "pending_estimates" not in cache["000001"]

    def test_stale_bond_mean_fallback_skips_offset(self):
        """同 stale 官方 fallback:BOND 策略缺数据走 est_source="均值" 时,
        est_rate 是 bond 板块均值兜底,同样不应被模型 bias 学出的 offset 拖偏。
        """
        eng = LiveMonitorEngine()
        item, cache = self._make_item_cache()
        cache["000001"]["error_offset"] = 0.2
        cache["000001"]["strategy"]["algo_id"] = "BOND"
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=None):
            row = eng._estimate_fund(
                item, cache, prices={}, bond_avg={"000001": 0.4}, max_price_date="20260511", is_overseas_keys=set(),
            )
        assert row["est_source"] == "均值"
        assert row["est_rate"] == 0.4, "stale '均值' 不被 model-bias offset 拖偏"
        assert row["error_offset"] == 0.0

    def test_real_model_estimate_applies_offset_after_forward_gate(self):
        """同源历史前向证据过闸后，真模型路径仍应用 offset。"""
        eng = LiveMonitorEngine()
        item, cache = self._make_item_cache()
        cache["000001"]["error_offset"] = 0.3
        cache["000001"]["error_history"] = [
            {"candidate_versions": dict(_CANDIDATE_FORMULA_VERSIONS),
                "date": f"2026-04-{day:02d}",
                "diff": 0.3,
                "source": "拟合",
            }
            for day in range(1, 31)
        ]
        # fit 可用 → 走「拟合」路径(真模型估值)
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=0.6):
            row = eng._estimate_fund(
                item, cache, prices={"sh000300": {"date": "20260509"}}, bond_avg={}, max_price_date="20260509", is_overseas_keys=set(),
            )
        assert row["est_source"] == "拟合"
        assert row["est_rate_raw"] == 0.6
        # 30 条稳定同源历史中有 20 个严格前向评分日，过闸后减 0.3。
        assert row["est_rate"] == 0.3
        assert row["error_offset"] == 0.3

    def test_pure_fit_overseas_uses_anchor_date_not_global_max(self):
        """v0.5.64 codex P2(P0-1 三轮)核心反退化:
        QDII 海外基金走纯拟合路径;此时 strat anchor 给 Friday US 收盘,
        但 monitor 同时拉了 A 股 prices(Monday)→ max_price_date=Monday。
        旧逻辑写到 pending["20260511"] (Monday),T+N 后 Friday official 公布时
        _record_error_history 按 Friday 找 → 永远配不上 → QDII 类 error_history 永远 0。
        修后 pending key 必须取 anchor 自己的 p_date = Friday。
        """
        eng = LiveMonitorEngine()
        item, cache = self._make_item_cache(act_date="2026-05-07")
        cache["000001"]["strategy"] = {
            "algo_id": "INDEX", "anchor": "usIXIC", "desc": "",
        }
        # 模拟跨市场错位:US 指数 Friday(2026-05-08),A 股 prices Tuesday(2026-05-12)
        prices = {
            "usIXIC": {"date": "20260508", "change_pct": 1.2},
            "sh000300": {"date": "20260512", "change_pct": 0.3},
        }
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=1.2):
            eng._estimate_fund(
                item, cache, prices=prices, bond_avg={}, max_price_date="20260512", is_overseas_keys=set(),
            )
        pending = cache["000001"]["pending_estimates"]
        # v1.9.3 #6:名称无关键词但锚 usIXIC → anchor 优先判海外,QDII 净值日映射照常生效
        # (旧口径漏判 → key 停在 unshifted Friday,正是本测试此前锁死的分叉行为)。
        # 默认 us_same_day:Friday session → Friday(20260508)。
        assert "20260508" in pending, (
            "pure-fit 海外 anchor 必须用 anchor 自己的 p_date 映射出的净值日(us_same_day →"
            " Friday)当 pending key,不是全局 max_price_date(Tuesday)"
        )
        assert "20260512" not in pending, "max_price_date 不应优先于 anchor 真实日"
        assert "20260511" not in pending, "默认同日不应把真外盘 QDII 推到下一工作日"
        assert pending["20260508"]["source"] == "拟合(海外)"   # anchor 优先判海外 → 带后缀

    def test_pure_fit_a_share_anchor_uses_p_date(self):
        # 纯 A 股纯拟合:anchor p_date 与 max_price_date 等价时仍走 _fit_effective_date,
        # 行为兼容老路径(不破现状)。
        eng = LiveMonitorEngine()
        item, cache = self._make_item_cache(act_date="2026-05-08")
        cache["000001"]["strategy"] = {
            "algo_id": "INDEX", "anchor": "sh000300", "desc": "",
        }
        prices = {"sh000300": {"date": "20260511", "change_pct": 0.4}}
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=0.4):
            eng._estimate_fund(
                item, cache, prices=prices, bond_avg={}, max_price_date="20260511", is_overseas_keys=set(),
            )
        pending = cache["000001"]["pending_estimates"]
        assert "20260511" in pending
        assert pending["20260511"]["source"] == "拟合"

    def test_pure_fit_no_anchor_in_prices_falls_back_to_max_price_date(self):
        """anchor 在 prices 里不存在(被 _calc_fit_rate 强制返回某值的测试场景)→
        _fit_effective_date 返 "" → fallback 到 max_price_date(老兼容路径)。
        """
        eng = LiveMonitorEngine()
        item, cache = self._make_item_cache(act_date="2026-05-08")
        cache["000001"]["strategy"] = {
            "algo_id": "INDEX", "anchor": "usIXIC", "desc": "",
        }
        # prices 里没 usIXIC → _fit_effective_date 返 "" → 兜底 max_price_date
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=0.5):
            eng._estimate_fund(
                item, cache, prices={}, bond_avg={}, max_price_date="20260511", is_overseas_keys=set(),
            )
        pending = cache["000001"]["pending_estimates"]
        assert "20260511" in pending, "anchor 不在 prices 时 fallback 到 max_price_date"

    def test_v0_5_66_unshifted_pending_migrated_to_shifted_t_plus_1(self, monkeypatch):
        """v0.5.67 codex P2 三轮反退化:v0.5.66→v0.5.67 升级窗口期,pending 里残留的
        v0.5.66 旧版 unshifted T 孤儿 slot 必须在新版写 shifted T+1 时被 pop,避免
        旧 slot 与新 slot 双配对同一 NAV。

        场景:用户从 v0.5.66 升级到 v0.5.67,pending["20260513"](美股 T,旧版写,
        三字段无 key_shifted schema 标记)还在;服务在 NAV 公布前再次跑 monitor →
        新版按真外盘 QDII 路径写 pending["20260514"](中国 T+1)。旧 unshifted slot
        无 schema 标记 → 被识别为 v0.5.66 旧物 → pop 掉。
        """
        monkeypatch.setitem(nav_alignment._FUND_US_NAV_DAY_CONFIG, "000001", {
            "mode": nav_alignment.NAV_DAY_MODE_US_NEXT,
            "changed_at": "2026-09-28T00:00:00Z",
        })
        eng = LiveMonitorEngine()
        item, cache = self._make_item_cache(
            act_date="2026-05-12",
            # v0.5.66 旧物:三字段,无 key_shifted schema 标记
            pending={"20260513": {"rate": 0.42, "nav_date": "20260513", "source": "拟合(海外)"}},
        )
        item["name"] = "纳指QDII基金"  # 触发 _detect_overseas
        cache["000001"]["strategy"] = {
            "algo_id": "INDEX", "anchor": "usIXIC", "desc": "",
        }
        # 纯拟合路径:usIXIC p_date=20260513 真外盘 → shift 到 20260514
        prices = {"usIXIC": {"date": "20260513", "change_pct": 1.0}}
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=1.0):
            eng._estimate_fund(
                item, cache, prices=prices, bond_avg={}, max_price_date="20260513",
                is_overseas_keys={"NASDAQ"},
            )
        pending = cache["000001"]["pending_estimates"]
        assert "20260513" not in pending, (
            "v0.5.66 写下的 unshifted T 孤儿 slot 必须在 v0.5.67 写 T+1 时被 pop,"
            "避免旧 T 与新 T+1 双配对同一 NAV"
        )
        assert "20260514" in pending, "v0.5.67 shifted T+1 slot 应被写入"
        assert pending["20260514"].get("key_shifted") is True, (
            "v0.5.67 真外盘 shift 路径写的 slot 必须带 key_shifted=True 标记"
        )

    def test_v0_5_67_lag_offline_preserves_legitimate_shifted_pre_shift_slot(self, monkeypatch):
        """v0.5.67 codex P2 四轮反退化:稳态运行中 NAV lag / app offline 场景。

        前一日(US T-1=5-12 close)v0.5.67 已 shift 写 pending[20260513](中国 T,
        带 key_shifted=True)。NAV endpoint lag / 服务离线一日 未消化该 slot →
        slot 滞留。今天(US T=5-13)新 close,fit_date_pre_shift=20260513,
        fit_date=20260514。pending[20260513] 有 key_shifted 标记 → 识别为合法
        v0.5.67 物 → 不被 pop,等待 NAV lag 恢复后正常配对。否则:lag 越久越多
        合法 calibration 样本被本守门误删,error_offset 学不出。
        """
        monkeypatch.setitem(nav_alignment._FUND_US_NAV_DAY_CONFIG, "000001", {
            "mode": nav_alignment.NAV_DAY_MODE_US_NEXT,
            "changed_at": "2026-09-28T00:00:00Z",
        })
        eng = LiveMonitorEngine()
        item, cache = self._make_item_cache(
            act_date="2026-05-12",
            # 前一日 v0.5.67 写下的合法 shifted slot(带 schema 标记)
            pending={"20260513": {
                "rate": 0.35, "nav_date": "20260513",
                "source": "拟合(海外)", "key_shifted": True,
            }},
        )
        item["name"] = "纳指QDII基金"
        cache["000001"]["strategy"] = {
            "algo_id": "INDEX", "anchor": "usIXIC", "desc": "",
        }
        prices = {"usIXIC": {"date": "20260513", "change_pct": 1.0}}
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=1.0):
            eng._estimate_fund(
                item, cache, prices=prices, bond_avg={}, max_price_date="20260513",
                is_overseas_keys={"NASDAQ"},
            )
        pending = cache["000001"]["pending_estimates"]
        assert "20260513" in pending, (
            "前一日 v0.5.67 写的合法 shifted slot(带 key_shifted 标记)不能被本日"
            "新 shift 写入 pop —— 否则 lag/offline 期合法 calibration 样本永久丢失"
        )
        assert pending["20260513"]["rate"] == 0.35, "前一日 slot 内容保持不变"
        assert "20260514" in pending, "本日新 shifted T+1 slot 同时被写入"
        assert pending["20260514"].get("key_shifted") is True

    def test_pending_unrelated_sibling_not_popped_when_no_shift(self):
        """反退化:CN-listed ETF 代理路径无 shift(pre_shift == final),迁移 pop 分支必须
        天然 falsy 跳过,不能误删其他合法相邻日 pending slot。
        """
        eng = LiveMonitorEngine()
        # pending 里有一条 5-10 的合法估值(其他基金日的待结算)
        item, cache = self._make_item_cache(
            act_date="2026-05-12",
            pending={"20260510": {"rate": 0.30, "nav_date": "20260510", "source": "拟合(海外)"}},
        )
        item["name"] = "纳指ETF联接基金"
        cache["000001"]["strategy"] = {
            "algo_id": "INDEX", "anchor": "sh513100", "desc": "",
        }
        # CN-listed ETF 代理 p_date 已是 A 股交易日 → 不 shift
        prices = {"sh513100": {"date": "20260513", "change_pct": 1.0}}
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=1.0):
            eng._estimate_fund(
                item, cache, prices=prices, bond_avg={}, max_price_date="20260513",
                is_overseas_keys={"eNASDAQ"},
            )
        pending = cache["000001"]["pending_estimates"]
        assert "20260510" in pending, "无 shift 时其他日期合法 pending 不应被误删"
        assert "20260513" in pending, "ETF 代理路径写 unshifted A 股交易日"


class TestEstimateBandRow:
    """v0.5.64 P1-4:_estimate_fund row 透出 band 字段(est_rate_band /
    est_rate_band_source / est_rate_band_n / est_rate_low / est_rate_high)。
    """

    def _make_item_cache(self, fit_mae=0.4, error_history=None, error_offset=0.0, act_date="2026-05-08"):
        item = {
            "code": "000001", "name": "测试基金", "shares": 100.0, "cost": 1.0,
            "history": [], "pending_sells": [],
        }
        entry = {
            "strategy": {"algo_id": "INDEX", "anchor": "sh000300", "desc": ""},
            "actual": {"rate": 0.0, "nav": 1.5, "base_nav": 1.5, "date": act_date},
            "deviation": {"fit_mae": fit_mae},
            "error_offset": error_offset,
        }
        if error_history is not None:
            entry["error_history"] = error_history
        return item, {"000001": entry}

    def test_real_model_estimate_emits_band_from_history(self):
        # 5 条 history.diff,std 用于 band;低限上限内的正常值
        history = [{"candidate_versions": dict(_CANDIDATE_FORMULA_VERSIONS), "date": f"2026-05-{i:02d}", "diff": d, "est_raw": 0.0, "official": 0.0, "source": "拟合"}
                   for i, d in enumerate([0.1, -0.2, 0.3, -0.1, 0.2], start=1)]
        eng = LiveMonitorEngine()
        item, cache = self._make_item_cache(error_history=history)
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=0.5):
            row = eng._estimate_fund(
                item, cache, prices={"sh000300": {"date": "20260511"}}, bond_avg={}, max_price_date="20260509", is_overseas_keys=set(),
            )
        assert row["est_source"] == "拟合"
        assert row["est_rate_band"] is not None
        assert row["est_rate_band_source"] == "error_history_resid"
        assert row["est_rate_band_n"] == 5
        # low/high 围绕 est_rate 对称
        assert abs(row["est_rate_low"] - (row["est_rate"] - row["est_rate_band"])) < 1e-9
        assert abs(row["est_rate_high"] - (row["est_rate"] + row["est_rate_band"])) < 1e-9
        # v1.7.5 #9 对照:样本 n=5 已达门槛,冷启动 guard 不触发 —— confidence 不降(拟合=medium)、
        # adapt_status 走 approximate(keyword)非 verifying、band 仍是实测 std 未被放宽、reason 无验证中。
        assert row["confidence"] == "medium"
        assert "验证中" not in row["confidence_reason"]
        assert row["adapt_status"] == "approximate"

    def test_real_model_estimate_falls_back_to_fit_mae(self):
        # history 不足 5 条 → band 退 fit_mae=0.4 兜底;v1.7.5 #9 起冷启动 guard 叠加:band 放宽
        # ×1.5 → 0.6、confidence 降档、adapt_status=verifying。band_source/band_n 仍反映兜底来源。
        history = [{"candidate_versions": dict(_CANDIDATE_FORMULA_VERSIONS), "date": f"2026-05-0{i}", "diff": 0.2, "est_raw": 0.0, "official": 0.0, "source": "拟合"}
                   for i in range(1, 4)]
        eng = LiveMonitorEngine()
        item, cache = self._make_item_cache(fit_mae=0.4, error_history=history)
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=0.5):
            row = eng._estimate_fund(
                item, cache, prices={"sh000300": {"date": "20260511"}}, bond_avg={}, max_price_date="20260509", is_overseas_keys=set(),
            )
        assert row["est_rate_band_source"] == "fit_mae_cold_start"  # P3:冷启动放宽 → source 加标
        assert row["est_rate_band_n"] == 0                # 实测 std 样本仍 0
        assert row["est_rate_band"] == 0.6                # v1.7.5 #9:0.4 × 1.5 放宽
        # 冷启动:拟合估值本是 medium,盘后样本 3<5 被降一档 → low + reason 标验证中
        assert row["confidence"] == "low"
        assert "验证中" in row["confidence_reason"] and "3/5" in row["confidence_reason"]
        assert row["adapt_status"] == "verifying"         # keyword 锚 + 样本没攒够

    def test_cold_start_exact_anchor_verifying_not_low_confidence(self):
        # v1.7.5 #9 两层正交回归:精确锚(anchor_source=f10)但盘后样本不足 → 透出 confidence 被
        # guard 降档,但 adapt_status 应仍是 verifying(样本没攒够),不应因降档后的 low 翻成
        # low_confidence(后者只由实测质量驱动)。守的是 derive_adapt_status 用 confidence_raw。
        history = [{"candidate_versions": dict(_CANDIDATE_FORMULA_VERSIONS), "date": f"2026-05-0{i}", "diff": 0.2, "est_raw": 0.0, "official": 0.0, "source": "拟合"}
                   for i in range(1, 3)]  # 2 条 < 5
        eng = LiveMonitorEngine()
        item, cache = self._make_item_cache(fit_mae=0.3, error_history=history)
        cache["000001"]["strategy"]["anchor_source"] = "f10"  # 精确锚(F10 跟踪标的解析)
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=0.5):
            row = eng._estimate_fund(
                item, cache, prices={}, bond_avg={}, max_price_date="20260509", is_overseas_keys=set(),
            )
        assert row["anchor_source"] == "f10"
        assert row["confidence"] == "low"             # 拟合 medium 被冷启动降一档
        assert "验证中" in row["confidence_reason"]
        assert row["adapt_status"] == "verifying"     # ★ 不是 low_confidence、也不是 exact
        assert row["est_rate_band"] == 0.45           # 0.3 × 1.5 放宽
        assert row["est_rate_band_source"] == "fit_mae_cold_start"  # P3:放宽来源标注

    def test_stale_official_fallback_no_band(self):
        # _resolve_estimated_rate 末尾兜底走 est_source="官方"(echo act.rate),
        # 不是真模型估值 → band 字段必须 None,前端整列不展示。
        eng = LiveMonitorEngine()
        item, cache = self._make_item_cache(fit_mae=0.4)
        cache["000001"]["actual"]["rate"] = 0.5
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=None):
            row = eng._estimate_fund(
                item, cache, prices={}, bond_avg={}, max_price_date="20260511", is_overseas_keys=set(),
            )
        assert row["est_source"] == "官方"
        assert row["est_rate_band"] is None
        assert row["est_rate_band_source"] is None
        assert row["est_rate_band_n"] == 0
        assert row["est_rate_low"] is None
        assert row["est_rate_high"] is None

    def test_no_data_sources_emits_null_band(self):
        # 真模型估值 + history 空 + fit_mae 缺失 → band 字段全 None
        eng = LiveMonitorEngine()
        item, cache = self._make_item_cache(fit_mae=None)
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=0.5):
            row = eng._estimate_fund(
                item, cache, prices={"sh000300": {"date": "20260511"}}, bond_avg={}, max_price_date="20260509", is_overseas_keys=set(),
            )
        assert row["est_source"] == "拟合"
        assert row["est_rate_band"] is None
        assert row["est_rate_band_source"] is None
        assert row["est_rate_low"] is None
        assert row["est_rate_high"] is None


class TestFxPctForAnchor:
    """v0.5.64 P0-1:_fx_pct_for_anchor 查表纯函数,锁住 anchor → FX pair 映射 +
    clamp / 数据缺失降级行为。"""

    def test_us_anchor_maps_to_usdcnh(self):
        fx_rates = {"USDCNH": {"ts": _FX_TEST_TS, "change_pct": 0.12}, "HKDCNH": {"ts": _FX_TEST_TS, "change_pct": -0.05}}
        pct, pair = LiveMonitorEngine._fx_pct_for_anchor("usIXIC", fx_rates)
        assert pair == "USDCNH"
        assert pct == 0.12

    def test_hk_anchor_maps_to_hkdcnh(self):
        fx_rates = {"USDCNH": {"ts": _FX_TEST_TS, "change_pct": 0.12}, "HKDCNH": {"ts": _FX_TEST_TS, "change_pct": -0.05}}
        pct, pair = LiveMonitorEngine._fx_pct_for_anchor("hkHSTECH", fx_rates)
        assert pair == "HKDCNH"
        assert pct == -0.05

    def test_cn_listed_etf_anchor_returns_none(self):
        # 域内 ETF(sh513*/sz159*)在 A 股市场以 CNY 报价,不调整
        for anchor in ("sh513100", "sh513500", "sz159526", "sh000300", "sh518880"):
            assert LiveMonitorEngine._fx_pct_for_anchor(anchor, {"USDCNH": {"ts": _FX_TEST_TS, "change_pct": 0.5}}) == (None, None)

    def test_empty_fx_rates_returns_none(self):
        assert LiveMonitorEngine._fx_pct_for_anchor("usIXIC", {}) == (None, None)
        assert LiveMonitorEngine._fx_pct_for_anchor("usIXIC", None) == (None, None)

    def test_missing_pair_data_returns_none(self):
        # 部分 pair 抓失败时其他 anchor 仍能用各自 pair
        fx_rates = {"USDCNH": {"ts": _FX_TEST_TS, "change_pct": 0.1}}  # HKDCNH 缺失
        assert LiveMonitorEngine._fx_pct_for_anchor("hkHSI", fx_rates) == (None, None)

    def test_non_numeric_change_pct_returns_none(self):
        fx_rates = {"USDCNH": {"ts": _FX_TEST_TS, "change_pct": "bad"}}
        assert LiveMonitorEngine._fx_pct_for_anchor("usIXIC", fx_rates) == (None, None)

    def test_change_pct_exceeds_clamp_returns_none(self):
        # 单日 FX |1.5%|+ 视为业务异常(QDII 估值本身已不可靠),不叠加
        fx_rates = {"USDCNH": {"ts": _FX_TEST_TS, "change_pct": 2.0}}
        assert LiveMonitorEngine._fx_pct_for_anchor("usIXIC", fx_rates) == (None, None)
        fx_rates = {"USDCNH": {"ts": _FX_TEST_TS, "change_pct": -1.6}}
        assert LiveMonitorEngine._fx_pct_for_anchor("usIXIC", fx_rates) == (None, None)


class TestCalcFxAdjustment:
    """_calc_fx_adjustment 与 _calc_fit_rate 同拓扑遍历,锁住返回的 (fx_adj_pp, fx_pair)。"""

    def _eng(self):
        return LiveMonitorEngine()

    def test_single_us_anchor_returns_pair_pct(self):
        strat = {"algo_id": "INDEX", "anchor": "usIXIC"}
        prices = {"usIXIC": {"change_pct": 1.0, "date": "20260509"}}
        fx_rates = {"USDCNH": {"ts": _FX_TEST_TS, "change_pct": 0.2}}
        adj, pair = self._eng()._calc_fx_adjustment(strat, "20260508", prices, fx_rates)
        assert pair == "USDCNH"
        assert adj == 0.2

    def test_single_anchor_overseas_date_guard(self):
        # 海外 anchor 要求 nav_date <= p_date 才贡献(QDII 净值落后 1 天)
        strat = {"algo_id": "INDEX", "anchor": "usIXIC"}
        prices = {"usIXIC": {"change_pct": 1.0, "date": "20260508"}}
        fx_rates = {"USDCNH": {"ts": _FX_TEST_TS, "change_pct": 0.2}}
        # nav_date(20260509) > p_date(20260508) → 跳过,无 FX 贡献
        adj, pair = self._eng()._calc_fx_adjustment(strat, "20260509", prices, fx_rates)
        assert adj == 0.0
        assert pair is None

    def test_cn_listed_etf_anchor_no_adjustment(self):
        # sh513100 是 CN-listed Nasdaq ETF,价格已 CNY,不调整
        strat = {"algo_id": "INDEX", "anchor": "sh513100"}
        prices = {"sh513100": {"change_pct": 1.0, "date": "20260509"}}
        fx_rates = {"USDCNH": {"ts": _FX_TEST_TS, "change_pct": 0.2}}
        adj, pair = self._eng()._calc_fx_adjustment(strat, "20260508", prices, fx_rates)
        assert adj == 0.0
        assert pair is None

    def test_a_share_anchor_no_adjustment(self):
        strat = {"algo_id": "INDEX", "anchor": "sh000300"}
        prices = {"sh000300": {"change_pct": 0.5, "date": "20260509"}}
        fx_rates = {"USDCNH": {"ts": _FX_TEST_TS, "change_pct": 0.2}}
        adj, pair = self._eng()._calc_fx_adjustment(strat, "20260508", prices, fx_rates)
        assert adj == 0.0
        assert pair is None

    def test_bond_strategy_no_adjustment(self):
        strat = {"algo_id": "BOND", "anchor": "NONE"}
        fx_rates = {"USDCNH": {"ts": _FX_TEST_TS, "change_pct": 0.2}}
        adj, pair = self._eng()._calc_fx_adjustment(strat, "20260508", {}, fx_rates)
        assert adj == 0.0
        assert pair is None

    def test_fx_rates_empty_returns_zero(self):
        strat = {"algo_id": "INDEX", "anchor": "usIXIC"}
        prices = {"usIXIC": {"change_pct": 1.0, "date": "20260509"}}
        adj, pair = self._eng()._calc_fx_adjustment(strat, "20260508", prices, {})
        assert adj == 0.0
        assert pair is None


class TestResolveEstimatedRateFxIntegration:
    """v0.5.64 P0-1:_resolve_estimated_rate 返回的 fx_adjustment_pp 与 est_rate 一致:
    FX 整份叠在 fit_rate 上;回显官方 / 均值时不叠。
    """

    def _setup(self, fit_mae=0.2, is_overseas=True):
        eng = LiveMonitorEngine()
        cache = {"600000": {"deviation": {"fit_mae": fit_mae}}}
        strat = {"algo_id": "INDEX", "anchor": "usIXIC", "desc": ""}
        return eng, cache, strat

    def test_pure_fit_path_adds_full_fx(self):
        # 纯拟合路径,fx_adjustment_pp == fx_adj_raw
        eng, cache, strat = self._setup()
        prices = {"usIXIC": {"change_pct": 1.0, "date": "20260509"}}
        fx_rates = {"USDCNH": {"ts": _FX_TEST_TS, "change_pct": 0.3}}
        rate, src, fx_adj, fx_pair, _fx_mode = eng._resolve_estimated_rate(
            "600000", strat, cache, prices=prices, bond_avg={}, is_overseas=True, nav_date="20260508",
            act={"rate": 0.0}, fx_rates=fx_rates,
        )
        assert src == "拟合(海外)"
        assert abs(rate - 1.3) < 1e-9, "fit_rate=1.0 + fx=0.3 → 1.3"
        assert abs(fx_adj - 0.3) < 1e-9
        assert fx_pair == "USDCNH"

    def test_official_fallback_no_fx_applied(self):
        # 末尾兜底 echo act.rate → est_source="官方"/"均值",FX 不应叠加
        eng, cache, strat = self._setup()
        strat = {"algo_id": "INDEX", "anchor": "sh000300", "desc": ""}
        fx_rates = {"USDCNH": {"ts": _FX_TEST_TS, "change_pct": 0.3}}
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=None):
            rate, src, fx_adj, fx_pair, _fx_mode = eng._resolve_estimated_rate(
                "600000", strat, cache, prices={}, bond_avg={}, is_overseas=False, nav_date="20260508",
                act={"rate": 0.42}, fx_rates=fx_rates,
            )
        assert src == "官方"
        assert rate == 0.42
        assert fx_adj == 0.0
        assert fx_pair is None

    def test_no_fx_rates_uses_official_fallback(self):
        # 缺汇率时外币拟合不冒充人民币候选；只回显既有官方值。
        eng, cache, strat = self._setup()
        prices = {"usIXIC": {"change_pct": 1.0, "date": "20260509"}}
        rate_none, _src_none, fx_adj_none, _, _fx_mode = eng._resolve_estimated_rate(
            "600000", strat, cache, prices=prices, bond_avg={}, is_overseas=True, nav_date="20260508",
            act={"rate": 0.0}, fx_rates=None,
        )
        rate_empty, _src_empty, fx_adj_empty, _, _fx_mode = eng._resolve_estimated_rate(
            "600000", strat, cache, prices=prices, bond_avg={}, is_overseas=True, nav_date="20260508",
            act={"rate": 0.0}, fx_rates={},
        )
        assert rate_none == rate_empty == 0.0
        assert _src_none == _src_empty == "官方"
        assert fx_adj_none == 0.0
        assert fx_adj_empty == 0.0


class TestEstimateFundFxRow:
    """v0.5.64 P0-1:_estimate_fund 透出 row.fx_adjustment_pp / fx_pair,端到端契约。"""

    def _make_item_cache(self, fit_mae=0.2, anchor="usIXIC", act_date="2026-05-08"):
        item = {
            "code": "000001", "name": "纳指基金", "shares": 100.0, "cost": 1.0,
            "history": [], "pending_sells": [],
        }
        entry = {
            "strategy": {"algo_id": "INDEX", "anchor": anchor, "desc": "纳指跟踪"},
            "actual": {"rate": 0.0, "nav": 1.5, "base_nav": 1.5, "date": act_date},
            "deviation": {"fit_mae": fit_mae},
        }
        return item, {"000001": entry}

    def test_us_fund_pure_fit_row_has_fx_fields(self):
        eng = LiveMonitorEngine()
        item, cache = self._make_item_cache(anchor="usIXIC")
        prices = {"usIXIC": {"change_pct": 1.0, "date": "20260509"}}
        fx_rates = {"USDCNH": {"ts": _FX_TEST_TS, "change_pct": 0.3}}
        # v1.6.21:本测试验"开市 US 拟合行有 fx 字段"。_anchor_traded_today 用真实时间 + stale prices(20260509)
        #   在周末/假日会判休市 → est_rate/fx 归零,令测试 env-dependent(flaky)。patch 成 None(市场未知,不
        #   归零)固定为开市场景;休市归零由 TestMarketClosedDailyEstPnlZeroV1621 专测。
        with patch.object(LiveMonitorEngine, "_anchor_traded_today", return_value=None):
            row = eng._estimate_fund(
                item, cache, prices=prices, bond_avg={}, max_price_date="20260509",
                is_overseas_keys={"NASDAQ"}, fx_rates=fx_rates,
            )
        assert row is not None
        assert row["fx_pair"] == "USDCNH"
        assert abs(row["fx_adjustment_pp"] - 0.3) < 1e-9
        assert "拟合" in row["est_source"]
        assert abs(float(row["est_rate"]) - 1.3) < 1e-9

    def test_cn_listed_etf_row_has_zero_fx(self):
        # sh513100 是 CN-listed Nasdaq ETF,不调整 FX
        eng = LiveMonitorEngine()
        item, cache = self._make_item_cache(anchor="sh513100")
        prices = {"sh513100": {"change_pct": 1.0, "date": "20260509"}}
        fx_rates = {"USDCNH": {"ts": _FX_TEST_TS, "change_pct": 0.3}}
        row = eng._estimate_fund(
            item, cache, prices=prices, bond_avg={}, max_price_date="20260509",
            is_overseas_keys={"eNASDAQ"}, fx_rates=fx_rates,
        )
        assert row["fx_adjustment_pp"] == 0.0
        assert row["fx_pair"] is None
        assert abs(float(row["est_rate"]) - 1.0) < 1e-9

    def test_no_fx_rates_row_has_zero_fx(self):
        # 不传 fx_rates,保留 v0.5.64 之前行为
        eng = LiveMonitorEngine()
        item, cache = self._make_item_cache(anchor="usIXIC")
        prices = {"usIXIC": {"change_pct": 1.0, "date": "20260509"}}
        row = eng._estimate_fund(
            item, cache, prices=prices, bond_avg={}, max_price_date="20260509",
            is_overseas_keys={"NASDAQ"},
        )
        assert row["fx_adjustment_pp"] == 0.0
        assert row["fx_pair"] is None

    def test_official_published_row_has_zero_fx(self):
        # 真今日官方发布(非海外路径,nav_date>=max_price_date 触发 _resolve_official_rate "官方")
        # → 跳过估值分支,FX 不参与。这里只验"官方"分支
        # 早返不调用 _resolve_estimated_rate 的契约。
        eng = LiveMonitorEngine()
        item, cache = self._make_item_cache(anchor="sh000300", act_date="2026-05-09")
        item["name"] = "沪深300基金"  # 非海外,走 _resolve_official_rate 早返
        cache["000001"]["actual"]["rate"] = 0.42
        prices = {"sh000300": {"change_pct": 0.5, "date": "20260509"}}
        fx_rates = {"USDCNH": {"ts": _FX_TEST_TS, "change_pct": 0.3}}
        row = eng._estimate_fund(
            item, cache, prices=prices, bond_avg={}, max_price_date="20260509",
            is_overseas_keys=set(), fx_rates=fx_rates,
        )
        assert row["est_source"] == "官方"
        assert row["fx_adjustment_pp"] == 0.0
        assert row["fx_pair"] is None


class TestPortfolioNeedsFx:
    """v0.5.64 codex P2(P0-1 四轮)反退化:_portfolio_needs_fx 守门,纯 A 股 / BOND /
    CNY ETF portfolio 不应为无需求的汇率等待主源与备用源。
    """

    def test_pure_a_share_returns_false(self):
        # 纯 A 股 anchor:不需要 FX
        fund_list = [{"code": "000001"}, {"code": "000002"}]
        cache = {
            "000001": {"strategy": {"algo_id": "INDEX", "anchor": "sh000300"}},
            "000002": {"strategy": {"algo_id": "INDEX", "anchor": "sz399001"}},
        }
        assert LiveMonitorEngine._portfolio_needs_fx(fund_list, cache) is False

    def test_pure_bond_returns_false(self):
        fund_list = [{"code": "100001"}]
        cache = {"100001": {"strategy": {"algo_id": "BOND"}}}
        assert LiveMonitorEngine._portfolio_needs_fx(fund_list, cache) is False

    def test_any_us_anchor_returns_true(self):
        # 任一 INDEX anchor 命中 _ANCHOR_CURRENCY → True
        fund_list = [{"code": "000001"}, {"code": "000002"}]
        cache = {
            "000001": {"strategy": {"algo_id": "INDEX", "anchor": "sh000300"}},
            "000002": {"strategy": {"algo_id": "INDEX", "anchor": "usIXIC"}},
        }
        assert LiveMonitorEngine._portfolio_needs_fx(fund_list, cache) is True

    def test_any_hk_anchor_returns_true(self):
        fund_list = [{"code": "000001"}]
        cache = {"000001": {"strategy": {"algo_id": "INDEX", "anchor": "hkHSI"}}}
        assert LiveMonitorEngine._portfolio_needs_fx(fund_list, cache) is True

    def test_cn_listed_etf_anchor_returns_false(self):
        # eNASDAQ → sh513100 是 CN-listed ETF,已经 CNY 口径,不在 _ANCHOR_CURRENCY
        fund_list = [{"code": "000001"}]
        cache = {"000001": {"strategy": {"algo_id": "INDEX", "anchor": "sh513100"}}}
        assert LiveMonitorEngine._portfolio_needs_fx(fund_list, cache) is False

    def test_missing_strategy_returns_true_conservative(self):
        # strategy 未初始化(首次 monitor 还在 _init_strategies 之后才有) → 保守抓
        fund_list = [{"code": "000001"}]
        cache = {"000001": {}}
        assert LiveMonitorEngine._portfolio_needs_fx(fund_list, cache) is True

    def test_missing_cache_entry_returns_true_conservative(self):
        # cache 里完全没这只基金 → 保守
        fund_list = [{"code": "000001"}]
        cache = {}
        assert LiveMonitorEngine._portfolio_needs_fx(fund_list, cache) is True

    def test_empty_fund_list_returns_false(self):
        assert LiveMonitorEngine._portfolio_needs_fx([], {}) is False

    def test_mixed_a_share_and_us_returns_true(self):
        # 多只基金里只要一只命中就 True
        fund_list = [{"code": "000001"}, {"code": "000002"}, {"code": "100001"}]
        cache = {
            "000001": {"strategy": {"algo_id": "INDEX", "anchor": "sh000300"}},
            "000002": {"strategy": {"algo_id": "INDEX", "anchor": "usDJI"}},
            "100001": {"strategy": {"algo_id": "BOND"}},
        }
        assert LiveMonitorEngine._portfolio_needs_fx(fund_list, cache) is True

    def test_unknown_idx_name_skipped(self):
        # anchor 是未登记代码 → 不命中 _ANCHOR_CURRENCY,不抛错
        fund_list = [{"code": "000001"}]
        cache = {
            "000001": {"strategy": {"algo_id": "INDEX", "anchor": "NOTREAL"}},
        }
        assert LiveMonitorEngine._portfolio_needs_fx(fund_list, cache) is False


class TestRawFallbackDoesNotLeak:
    """v1.10.13 独立 Review 提示 3:训练率非有限时 `est_rate_raw` 兜底成 0.0,
    那个 0.0 **不是**「今天涨 0%」,不得流向 pending 槽(将来会配成 error_history
    训练样本)与 intraday 快照。

    可达性不是理论:行情接口的涨跌幅只做 `float(...)` —— JSON 浮点字面量 `1e400` 解析即 `inf`
    且不抛,模型分支就可能拿到非有限 rate。
    """

    def _run(self, fit_rate):
        today = today_bjt().strftime("%Y%m%d")
        eng = LiveMonitorEngine()
        cache = {"004253": {
            "strategy": {"algo_id": "INDEX", "anchor": "sh000300", "desc": ""},
            "actual": {"rate": 0.0, "nav": 3.3, "base_nav": 3.3, "date": "2026-05-08"},
            "deviation": {"fit_mae": 0.2},
        }}
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=fit_rate):
            vr = eng.estimate_one(
                "004253", "国泰黄金ETF联接C", cache,
                prices={"sh000300": {"date": today}}, bond_avg={}, max_price_date=today, is_overseas_keys=set(),
                has_position=True,
            )
        return vr, cache["004253"], today

    def test_clean_path_writes_pending_and_marks_nothing(self):
        vr, entry, today = self._run(0.18)
        assert vr.est_rate_raw_fallback is False
        assert vr.est_rate_raw == 0.18
        assert list(entry["pending_estimates"]) == [today]
        assert entry["pending_estimates"][today]["rate"] == 0.18

    def test_non_finite_model_rate_opens_no_pending_slot(self):
        # v1.10.17 T42:非有限候选在 _model_inputs 就按「不可用」剔除 → 走官方 echo,
        # 根本到不了 raw 兜底;raw 是真实官方 rate(0.0),不再标 fallback。核心断言不变:不开槽。
        vr, entry, _today = self._run(float("inf"))
        assert vr.est_source == "官方"
        assert vr.est_rate_raw_fallback is False, "官方 echo 的 raw 是真值,不是兜底"
        assert vr.est_rate_raw == 0.0, "row 级仍是 float(消费面含 round / Decimal 链)"
        # ★ 核心断言:不开槽 —— 否则官净落账时会配出一条「模型当天估 0%」的假训练样本。
        assert not entry.get("pending_estimates")

    def test_fallback_marked_row_keeps_raw_out_of_the_snapshot(self):
        # T42 后 inf 候选走不到 raw 兜底;这里直接构造「已标 fallback」的行,守住快照侧契约本身
        _vr, _entry, today = self._run(0.5)
        row = {"est_rate": 0.0, "est_rate_raw": 0.0,
               "est_source": "拟合",
               "est_rate_raw_fallback": True}
        snap = LiveMonitorEngine._build_intraday_pnl_snapshot({}, row, today)
        assert "est_rate_raw" not in snap and snap["method"] == "fit"


class TestIntradaySnapshotRawFields:
    """v1.10.13 W4:快照的 est_rate_raw / method 两个可选键。"""

    def test_raw_and_method_written_from_row(self):
        snap = LiveMonitorEngine._build_intraday_pnl_snapshot(
            {}, {"est_rate": -1.15, "est_rate_raw": -2.303,
                 "est_source": "拟合·校准(海外)", "est_time": "2026-06-22 13:00"},
            "20260622",
        )
        assert snap["est_rate"] == -1.15
        assert snap["est_rate_raw"] == -2.303
        assert snap["method"] == "fit"

    @pytest.mark.parametrize("retired", ["实时", "实时(海外)", "实时(降级)(海外)", "混合", "混合(海外)"])
    def test_retired_source_labels_no_longer_map_to_a_method(self, retired):
        """v1.16.0:gsz / hybrid 退役,这些标签引擎不再产出;万一读到了也不再认成某个候选。"""
        snap = LiveMonitorEngine._build_intraday_pnl_snapshot(
            {}, {"est_rate": 0.2, "est_rate_raw": 0.2, "est_source": retired}, "20260622",
        )
        assert "method" not in snap and snap["est_rate_raw"] == 0.2

    def test_takeover_rounds_no_longer_store_the_guard_identity(self):
        """v1.16.0:盘后失真守门已删,专供它的 guard_source / guard_method 两个键不再写。"""
        snap = LiveMonitorEngine._build_intraday_pnl_snapshot(
            {}, {"est_rate": 0.2, "est_rate_raw": 0.3, "est_source": "记账台·跟踪",
                 "base_display_source": "拟合"}, "20260622",
        )
        assert "guard_source" not in snap and "guard_method" not in snap

    def test_unusable_raw_is_omitted_not_zero_filled(self):
        """写一个假的 0.0 raw 比缺键更坏。"""
        for dirty in (None, float("inf"), 10**309, "x"):
            snap = LiveMonitorEngine._build_intraday_pnl_snapshot(
                {}, {"est_rate": 0.5, "est_rate_raw": dirty, "est_source": "拟合"},
                "20260622",
            )
            assert "est_rate_raw" not in snap, dirty

    def test_lifecycle_sources_have_no_method_key(self):
        for source in ("官方", "均值", ""):
            snap = LiveMonitorEngine._build_intraday_pnl_snapshot(
                {}, {"est_rate": 0.1, "est_rate_raw": 0.1, "est_source": source},
                "20260622",
            )
            assert "method" not in snap, source

    def test_bool_raw_is_not_written(self):
        """提示 2:raw 写入侧与读取侧同一把尺 —— bool 不是数,不落盘。"""
        for flag in (True, False):
            snap = LiveMonitorEngine._build_intraday_pnl_snapshot(
                {}, {"est_rate": 0.5, "est_rate_raw": flag, "est_source": "拟合"},
                "20260622",
            )
            assert "est_rate_raw" not in snap, flag

    def test_fallback_marked_raw_is_not_written(self):
        """提示 3:row 级 est_rate_raw 恒为 float,兜底 0.0 靠 `est_rate_raw_fallback`
        标记识别 —— 标记为真时快照不写 raw。"""
        row = {"est_rate": 0.0, "est_rate_raw": 0.0, "est_source": "拟合",
               "est_rate_raw_fallback": True}
        snap = LiveMonitorEngine._build_intraday_pnl_snapshot({}, row, "20260622")
        assert "est_rate_raw" not in snap
        assert snap["method"] == "fit", "method 照常写,只有 raw 被拒"
        # 对照:同一行去掉标记 → 0.0 是真值,照常落盘。
        clean = dict(row)
        clean.pop("est_rate_raw_fallback")
        assert LiveMonitorEngine._build_intraday_pnl_snapshot({}, clean, "20260622")[
            "est_rate_raw"] == 0.0
