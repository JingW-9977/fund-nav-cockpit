"""v1.0 M1.5:estimate_one 单只估值入口契约。

estimate_one 返回 ValuationResult、不依赖持仓份额(has_position 仅影响 anomaly),
是 v1.0 估值内核对外的核心 seam。这里只锁"契约"层面的不变量;具体分支逻辑仍由
test_engine_calibration.py 经 _estimate_fund / _resolve_estimated_rate 覆盖。

v1.16.0:天天基金盘中估值(GSZ)2026-07 下线,依赖它的来源与逻辑已从引擎删除;本文件的模型来源一律是
拟合(锚指数),用 `_fit(...)` 打桩。
"""
import re
from contextlib import ExitStack, contextmanager
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from core.engine.monitor import LiveMonitorEngine
from core.valuation import candidates
from core.valuation.constants import _CANDIDATE_FORMULA_VERSIONS, _DISPLAY_POLICY_VERSION
from core.valuation.models import ValuationResult
from core.valuation.official_window import OFFICIAL_WINDOW_KEY
from tests.valuation_fixtures import candidate_rows, fx_at_session
import time


class TestFitAnchorQuoteTimeV1662:
    """v1.6.62:纯拟合基金 est_time 回退 fit anchor 实时报价时刻(防前端时间列 "—")。"""

    def test_formats_date_and_time(self):
        strat = {"algo_id": "INDEX", "anchor": "sh513800", "desc": "日本东证ETF跟踪"}
        prices = {"sh513800": {"date": "20260617", "time": "1500", "change_pct": 0.5}}
        assert candidates.fit_anchor_quote_time(strat, prices) == "2026-06-17 15:00"

    def test_date_only_when_time_missing(self):
        strat = {"algo_id": "INDEX", "anchor": "sh513800"}
        prices = {"sh513800": {"date": "20260617", "time": ""}}
        assert candidates.fit_anchor_quote_time(strat, prices) == "2026-06-17"

    def test_empty_when_no_price_or_bad_date(self):
        strat = {"algo_id": "INDEX", "anchor": "sh513800"}
        assert candidates.fit_anchor_quote_time(strat, {}) == ""
        assert candidates.fit_anchor_quote_time(strat, {"sh513800": {"date": "bad"}}) == ""

    def test_bond_returns_empty(self):
        strat = {"algo_id": "BOND", "anchor": "sh513800"}
        prices = {"sh513800": {"date": "20260617", "time": "1500"}}
        assert candidates.fit_anchor_quote_time(strat, prices) == ""


_DROP_KEY = object()   # T41 carry 用例:标记「从 carry 里删掉这个键」


def _cache(code="600000"):
    """单只海外基金的最小 cache(纳指跟踪 INDEX 策略 + 昨日官净 + 低 fit_mae)。"""
    return {code: {
        "strategy": {"algo_id": "INDEX", "anchor": "usIXIC", "desc": "纳指跟踪"},
        "actual": {"rate": 0.0, "nav": 1.5, "base_nav": 1.5, "date": "2026-05-08"},
        "deviation": {"fit_mae": 0.2},
    }}


@contextmanager
def _fit(rate, *, traded=True):
    """以拟合为模型来源的桩:锚指数给出 rate;真外盘锚的汇率分量取合格的零涨跌。

    `traded` 固定「锚所在市场今天是否开市」(真实判断读墙上时间与报价日,会让用例随运行日期变);
    传 ... 表示不打这个桩,由用例自己决定。
    """
    with ExitStack() as stack:
        stack.enter_context(patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=rate))
        stack.enter_context(patch.object(LiveMonitorEngine, "_calc_fx_adjustment", return_value=(0.0, "USDCNH")))
        if traded is not ...:
            stack.enter_context(patch.object(LiveMonitorEngine, "_anchor_traded_today", return_value=traded))
        yield


class TestEstimateOneContract:
    def test_returns_valuation_result(self):
        eng = LiveMonitorEngine()
        with _fit(0.5):
            vr = eng.estimate_one(
                "600000", "纳指基金", _cache(), prices={}, bond_avg={}, max_price_date="20260508", is_overseas_keys=set(), has_position=True,
            )
        assert isinstance(vr, ValuationResult)
        assert vr.fund_code == "600000"
        assert vr.name == "纳指基金"
        assert vr.est_source == "拟合(海外)"
        assert vr.est_rate == 0.5
        assert vr.est_nav is not None
        assert vr.region == "US"
        # 估值代表的交易日:锚没有报价日时取 max_price_date(本例与 act.date 同为 5-08)。
        assert vr.effective_date == "20260508"

    def test_effective_date_is_estimate_day_not_stale_actual(self):
        # 官方未发布时 act.date 停在昨日(5-08),但锚报价代表今日(5-21):
        # effective_date 必须 = 估值真正代表的交易日,不能透出 stale 的 act.date。
        # (codex P2:ValuationResult.effective_date contract —— 这正是 M1 引入的回归点)
        eng = LiveMonitorEngine()
        with _fit(0.5):
            vr = eng.estimate_one(
                "600000", "纳指基金", _cache(), prices={"usIXIC": {"date": "20260521"}}, bond_avg={},
                max_price_date="20260521", is_overseas_keys=set(),
            )
        assert vr.est_source == "拟合(海外)"
        assert vr.is_today_real is True
        assert vr.effective_date == "20260521"     # 估值代表的交易日,非 stale act.date(5-08)
        assert vr.effective_date != re.sub(r"\D", "", vr.actual["date"])

    def test_effective_date_is_the_published_day_on_the_official_path(self):
        # 境内基金今日官净已公布(act.date 不早于行情日)→ est_source="官方",effective_date = 官净日。
        eng = LiveMonitorEngine()
        cache = {"000001": {
            "strategy": {"algo_id": "INDEX", "anchor": "sh000300", "desc": "沪深300"},
            "actual": {"rate": 1.0, "nav": 2.0, "base_nav": 1.9802, "date": "2026-05-21"},
            "deviation": {"fit_mae": 0.2},
        }}
        vr = eng.estimate_one(
            "000001", "沪深300ETF", cache, prices={}, bond_avg={}, max_price_date="20260521", is_overseas_keys=set(),
        )
        assert vr.est_source == "官方" and vr.est_rate == 1.0
        assert vr.effective_date == "20260521"

    def test_none_when_no_actual(self):
        eng = LiveMonitorEngine()
        cache = {"600000": {"strategy": {"algo_id": "INDEX", "anchor": "sh000300", "desc": ""}}}
        vr = eng.estimate_one(
            "600000", "x", cache, prices={}, bond_avg={},
            max_price_date="", is_overseas_keys=set(),
        )
        assert vr is None

    def test_shares_independent(self):
        # has_position 只影响 anomaly,不改变估值率 / 源 / band —— 内核对持仓无感。
        eng = LiveMonitorEngine()
        with _fit(0.5):
            held = eng.estimate_one(
                "600000", "纳指基金", _cache(), prices={}, bond_avg={}, max_price_date="20260508", is_overseas_keys=set(), has_position=True,
            )
            unheld = eng.estimate_one(
                "600000", "纳指基金", _cache(), prices={}, bond_avg={}, max_price_date="20260508", is_overseas_keys=set(), has_position=False,
            )
        assert held.est_source == "拟合(海外)" and held.est_rate == 0.5
        assert held.est_rate == unheld.est_rate
        assert held.est_source == unheld.est_source
        assert held.est_rate_band == unheld.est_rate_band

    def test_anomaly_flag_does_not_lower_confidence_end_to_end(self):
        # T47(v1.10.17):v1.9.6 P2-3 拆义的端到端断言 —— 同一份 cache 只把模型估值从 0.5 改成 2.5
        # (与昨日官净 0.0 偏离 >1.5pp → anomaly=True),confidence / adapt_status 必须与不异常
        # 时逐字相同;anomaly 只是展示层波动提示,不是模型质量信号。
        eng = LiveMonitorEngine()
        results = {}
        for label, rate in (("calm", 0.5), ("jump", 2.5)):
            with _fit(rate):
                results[label] = eng.estimate_one(
                    "600000", "纳指基金", _cache(), prices={}, bond_avg={}, max_price_date="20260508", is_overseas_keys=set(), has_position=True,
                )
        calm, jump = results["calm"], results["jump"]
        assert calm.anomaly is False and jump.anomaly is True
        assert jump.confidence == calm.confidence
        assert jump.confidence_reason == calm.confidence_reason
        assert jump.adapt_status == calm.adapt_status
        assert jump.adapt_status != "low_confidence"


class TestQuoteLivenessV193:
    """v1.9.3 #5:报价活性闸 —— volume==0 的死报价/占位行不作 fit 证据(017192 死锚误杀根修)。"""

    DEAD = {"date": "20260710", "time": "0900", "price": 2990.57, "change_pct": 0.0, "volume": 0.0}
    LIVE = {"date": "20260710", "time": "1500", "price": 4780.79, "change_pct": -1.96, "volume": 304130286.0}

    def test_quote_is_live_semantics(self):
        assert candidates.quote_is_live(self.LIVE) is True
        assert candidates.quote_is_live(self.DEAD) is False
        # grandfather:volume 缺失(旧缓存/测试构造)按活处理,不误杀
        assert candidates.quote_is_live({"date": "20260710", "change_pct": 0.5}) is True
        assert candidates.quote_is_live({"volume": "bad"}) is True
        assert candidates.quote_is_live(None) is False

    def test_dead_quote_kills_fit_but_missing_volume_grandfathered(self):
        strat = {"algo_id": "INDEX", "anchor": "sz399930"}
        # 死报价:date 是今日(比 nav_date 新,旧代码 eligible)但 volume=0 → fit None
        assert candidates.calc_fit_rate(strat, "20260708", {"sz399930": self.DEAD}) is None
        # 同报价去掉 volume 键 → grandfather,行为同旧(0.0 照常返回)
        no_vol = {k: v for k, v in self.DEAD.items() if k != "volume"}
        assert candidates.calc_fit_rate(strat, "20260708", {"sz399930": no_vol}) == 0.0
        # pending key / FX 三消费点同源:死报价下 fit_effective_date 同步不合格
        assert candidates.fit_effective_date(strat, "20260708", {"sz399930": self.DEAD}) == ""

    def test_dead_anchor_yields_no_fit_candidate_and_no_training_slot(self):
        # 2026-07-08 017192 实案的锚:死锚 sz399930 的报价恒 0.00(volume=0)。活性闸后 fit=None ——
        # 没有模型估值,回显最近一次官方涨幅;不产生 fit 候选、不开待配对槽(不再攒零样本)。
        eng = LiveMonitorEngine()
        cache = {"017192": {
            "strategy": {"algo_id": "INDEX", "anchor": "sz399930", "desc": "有色金属"},
            "actual": {"rate": 0.5, "nav": 1.0, "base_nav": 0.995, "date": "2026-07-07"},
        }}
        vr = eng.estimate_one(
            "017192", "有色金属基金", cache, prices={"sz399930": dict(self.DEAD)},
            bond_avg={}, max_price_date="20260710",
            is_overseas_keys=set(), has_position=True,
        )
        assert vr.est_source == "官方" and vr.is_today_real is False
        assert vr.est_rate == 0.5                        # 回显官方,不是死锚的 0.00
        assert vr.candidates == []                       # 死报价不产生 fit 候选
        assert not cache["017192"].get("pending_estimates")


class TestFitRateChangePctValidation:
    """eligible 报价缺有效涨跌幅时不得伪造 0% fit 候选。"""

    STRAT = {"algo_id": "INDEX", "anchor": "sh000300"}

    @pytest.mark.parametrize(
        "quote",
        [
            {"date": "20260710", "volume": 1.0},
            {"date": "20260710", "volume": 1.0, "change_pct": None},
            {"date": "20260710", "volume": 1.0, "change_pct": "bad"},
            {"date": "20260710", "volume": 1.0, "change_pct": float("nan")},
            {"date": "20260710", "volume": 1.0, "change_pct": float("inf")},
            {"date": "20260710", "volume": 1.0, "change_pct": float("-inf")},
        ],
        ids=("missing", "none", "non-numeric", "nan", "positive-inf", "negative-inf"),
    )
    def test_invalid_change_pct_returns_none(self, quote):
        assert candidates.calc_fit_rate(self.STRAT, "20260709", {"sh000300": quote}) is None

    @pytest.mark.parametrize("change_pct", [0.0, "0.0"])
    def test_zero_change_pct_remains_valid(self, change_pct):
        quote = {"date": "20260710", "volume": 1.0, "change_pct": change_pct}
        assert candidates.calc_fit_rate(self.STRAT, "20260709", {"sh000300": quote}) == 0.0


class TestOfficialEstNavNoDoubleCountV193:
    """v1.9.3 #1:官方 rate 已含在 act_nav 里时 est_nav 不得再乘一次(双算回归)。

    双算实测:act.nav=1.10(当日净值)+ 官方涨幅 10% → 旧代码输出 est_nav=1.21,正确值 1.10。
    (v1.16.0 之前还有「已结算的盘中估值比 act 新一天、要前滚」的第三种形态,随 GSZ 移除不存在。)
    """

    def test_nav_current_path_a_no_double_count(self):
        # 路径 A(act 即当日 NAV,域内):published_date == act.date → est_nav = act_nav 原样。
        eng = LiveMonitorEngine()
        cache = {"000001": {
            "strategy": {"algo_id": "INDEX", "anchor": "sh000300", "desc": "沪深300"},
            "actual": {"rate": 10.0, "nav": 1.10, "base_nav": 1.0, "date": "2026-05-21"},
        }}
        vr = eng.estimate_one(
            "000001", "沪深300ETF", cache, prices={}, bond_avg={}, max_price_date="20260521", is_overseas_keys=set(),
        )
        assert vr.est_source == "官方"
        assert vr.est_rate == 10.0
        assert float(vr.est_nav) == pytest.approx(1.10)   # 旧代码错给 1.21

    def test_stale_official_echo_fallback_no_double_count(self):
        # _resolve_estimated_rate 末尾兜底(无拟合,echo act.rate):act.rate 就是
        # act.date 那天的涨幅、act_nav 已含 → est_nav = act_nav(旧代码把昨日涨幅再乘一次)。
        eng = LiveMonitorEngine()
        cache = {"000001": {
            "strategy": {"algo_id": "INDEX", "anchor": "sh000300", "desc": "沪深300"},
            "actual": {"rate": 1.0, "nav": 2.0, "base_nav": 1.9802, "date": "2026-05-08"},
        }}
        vr = eng.estimate_one(
            "000001", "沪深300ETF", cache, prices={}, bond_avg={}, max_price_date="20260521", is_overseas_keys=set(),
        )
        assert vr.est_source == "官方"
        assert vr.is_today_real is False          # stale echo,非真今日
        assert float(vr.est_nav) == pytest.approx(2.0)


class TestFitMaeLiveSourceV193:
    """v1.9.3 #2:fit_mae 真源切到 candidate_errors['fit'] 实测 —— 置信度 / band
    兜底不再依赖已无生产者的 deviation.fit_mae(24h TTL,prod 稳态恒缺 → 全部休眠)。
    v1.16.0:实测误差再大也不换来源(以前 ≥1pp 会「硬降级」成纯盘中估值),只如实标低可信度。"""

    @staticmethod
    def _cache_with_fit_errors(diff=2.0, n=8):
        # 无 deviation 键(prod 稳态形态),只有活的 candidate_errors['fit'] 实测表。
        return {"000001": {
            "strategy": {"algo_id": "INDEX", "anchor": "sh000300", "desc": "沪深300"},
            "actual": {"rate": 0.0, "nav": 2.0, "base_nav": 2.0, "date": "2026-05-08"},
            "candidate_errors": {"fit": candidate_rows('fit', [
                {"date": f"2026-06-{10 + i:02d}", "est": 1.0, "official": 1.0 - diff, "diff": diff}
                for i in range(n)
            ])},
            # ≥5 条配对样本:冷启动保护不介入,confidence 保持 classify 原档(medium)。
            "error_history": [
                {"date": f"2026-06-{10 + i:02d}", "est_raw": 0.5, "official": 0.4, "diff": 0.1}
                for i in range(5)
            ],
        }}

    def test_live_fit_mae_lowers_confidence_without_changing_the_source(self):
        # 实测 fit MAE=2.0:来源仍是拟合,透出实测值,可信度标低。
        eng = LiveMonitorEngine()
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=0.3):
            vr = eng.estimate_one(
                "000001", "沪深300ETF", self._cache_with_fit_errors(), prices={"sh000300": {"date": "20260521"}},
                bond_avg={}, max_price_date="20260521", is_overseas_keys=set(),
            )
        assert vr.est_source == "拟合"
        assert vr.est_rate_raw == 0.3
        assert vr.fit_mae == 2.0                   # 透出的是实测值
        assert vr.confidence == "low" and "2.00" in vr.confidence_reason

    def test_deviation_fallback_still_works(self):
        # candidate_errors 缺失时回退 deviation.fit_mae(既有测试构造 / 残存缓存兼容)。
        eng = LiveMonitorEngine()
        cache = {"000001": {
            "strategy": {"algo_id": "INDEX", "anchor": "sh000300", "desc": "沪深300"},
            "actual": {"rate": 0.0, "nav": 2.0, "base_nav": 2.0, "date": "2026-05-08"},
            "deviation": {"fit_mae": 1.5},
        }}
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=0.3):
            vr = eng.estimate_one(
                "000001", "沪深300ETF", cache, prices={"sh000300": {"date": "20260521"}},
                bond_avg={}, max_price_date="20260521", is_overseas_keys=set(),
            )
        assert vr.est_source == "拟合"
        assert vr.fit_mae == 1.5


class TestCandidateSnapshot:
    @pytest.fixture(autouse=True)
    def _explicit_next_day_fixture(self, monkeypatch):
        from core.valuation import nav_alignment
        monkeypatch.setitem(nav_alignment._FUND_US_NAV_DAY_CONFIG, "600000", {
            "mode": nav_alignment.NAV_DAY_MODE_US_NEXT,
            "changed_at": "2026-07-06T00:00:00Z",
        })

    """M2:估值时候选快照写入 pending + vr.candidates 透出(method/rate/近窗口 MAE)。"""

    @pytest.fixture(autouse=True)
    def qualified_zero_fx(self, monkeypatch):
        """候选数值测试注入合格零涨跌汇率，与 fit 叶子 mock 配套。"""
        monkeypatch.setattr(LiveMonitorEngine, "_calc_fx_adjustment", lambda *a, **k: (0.0, "USDCNH"))

    def test_pending_carries_candidate_snapshot(self):
        # 模型估值路径:候选 raw 快照随 pending 槽存档。
        # 锚报价日 5-20(本类把这只基金钉成次日净值)→ 槽键 5-21 ≠ act.date(5-08),pending 才真正写入。
        eng = LiveMonitorEngine()
        cache = _cache()
        with _fit(0.5):
            vr = eng.estimate_one(
                "600000", "纳指基金", cache, prices={"usIXIC": {"date": "20260520"}}, bond_avg={}, max_price_date="20260508", is_overseas_keys=set(),
            )
        slot = cache["600000"]["pending_estimates"]["20260521"]
        assert slot["candidates"] == {"fit": 0.5}   # 基础候选只有 fit
        assert slot["source"] == "拟合(海外)"
        # v1.9.3 #6(codex P1-2):收尾盖章的最终展示值(本例无后处理,= est_rate)
        assert slot["display_rate"] == vr.est_rate

    def test_pending_slot_display_rate_is_final_shown_value(self):
        # v1.9.3 #6(codex P1-2):偏差校正生效时,display_rate = 修正后的最终展示值
        # (rate 仍是 raw;两者之差即本轮实际应用的 offset)。
        eng = LiveMonitorEngine()
        cache = {"000001": {
            "strategy": {"algo_id": "INDEX", "anchor": "sh000300", "desc": "沪深300"},
            "actual": {"rate": 0.0, "nav": 1.5, "base_nav": 1.5, "date": "2026-05-08"},
            "deviation": {"fit_mae": 0.2},
            "error_offset": 0.3,
            # 30 条稳定同源历史 → 严格前向回放过闸,本轮减 0.3
            "error_history": [
                {"candidate_versions": dict(_CANDIDATE_FORMULA_VERSIONS), "date": f"2026-04-{day:02d}",
                 "diff": 0.3, "source": "拟合"}
                for day in range(1, 31)
            ],
        }}
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=0.5):
            vr = eng.estimate_one(
                "000001", "沪深300ETF", cache, prices={"sh000300": {"date": "20260521"}}, bond_avg={},
                max_price_date="20260521", is_overseas_keys=set(),
            )
        slot = cache["000001"]["pending_estimates"]["20260521"]
        assert abs(slot["rate"] - 0.5) < 1e-9                    # rate 仍是 raw
        assert abs(slot["display_rate"] - 0.2) < 1e-9            # 0.5 − offset 0.3
        assert abs(vr.est_rate - slot["display_rate"]) < 1e-9    # 盖章值 == 用户看到的

    def test_market_closed_slot_has_no_display_rate(self):
        # codex P1-2:休市归零后当日展示不可归因 —— 槽位不得携带 display_rate
        # (预置的今晨盖章也要被摘除),配对侧不产出展示误差。
        eng = LiveMonitorEngine()
        cache = _cache()
        cache["600000"]["actual"]["date"] = "2026-05-06"
        # 模拟今晨早轮(休市定判前)已盖章的槽
        # v1.9.27:展示字段是**一组**(display_rate + display_source + fit_amp_beta),
        # 预置整组以锁住「摘章要摘干净」—— 只摘 display_rate 会留下「无展示值、却有
        # 校准标签和 β」的半组残骸(codex review 指出原 fixture 只预置了 display_rate)。
        cache["600000"]["pending_estimates"] = {
            "20260508": {"rate": 0.5, "nav_date": "20260508", "source": "拟合(海外)",
                         "key_shifted": False, "display_rate": 0.5,
                         "display_source": "拟合·校准(海外)", "fit_amp_beta": 0.9},
        }
        with patch("core.engine.monitor.today_bjt", return_value=date(2026, 5, 25)), \
             patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=0.5), \
             patch.object(LiveMonitorEngine, "_anchor_traded_today", return_value=False):
            vr = eng.estimate_one(
                "600000", "纳指基金", cache, prices={}, bond_avg={}, max_price_date="20260508", is_overseas_keys=set(),
            )
        assert vr.market_closed_today == "美股" and vr.is_today_real is False
        slot = cache["600000"]["pending_estimates"]["20260508"]
        assert "display_rate" not in slot        # 归零日展示不可归因,盖章被摘除且不重写
        # v1.9.27:同组的另外两个展示字段必须一并摘除,不留半组残骸
        assert "display_source" not in slot
        assert "fit_amp_beta" not in slot
        assert slot["rate"] == 0.5 and slot["source"] == "拟合(海外)"  # raw 训练口径不动

    def test_carry_replay_stamps_carry_value_not_live_raw(self):
        # codex P1-2 探针回归:隔夜 carry 回放窗内页面显示今晨快照(0.5),live 路径同轮把
        # raw 9.9 写进同键槽 —— display_rate 必须是 0.5(用户看到的),不是 9.9。
        eng = LiveMonitorEngine()
        bjt_now = datetime.now(timezone(timedelta(hours=8)))
        today = bjt_now.strftime("%Y%m%d")
        cache = _cache()
        cache["600000"]["actual"] = {"rate": 0.0, "nav": 1.5, "base_nav": 1.5, "date": "2026-05-08"}
        cache["600000"]["intraday_carry"] = {
            "date": today, "est_rate": 0.5, "est_rate_raw": 0.5, "error_offset": 0.0,
            "est_source": "拟合(海外)", "display_source": "拟合(海外)", "est_time": "04:00", "effective_date": today,
            "display_policy_version": _DISPLAY_POLICY_VERSION,
            "band": None, "band_src": None, "band_n": 0,
            "est_rate_low": None, "est_rate_high": None,
            "fx_pp": 0.0, "fx_pair": None,
            "confidence": "medium", "confidence_reason": "x", "anomaly": False,
            "candidates": [],
        }
        # live 路径:今晚新一盘,est_trading_date = today → 同键槽写 raw 9.9
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=9.9), \
             patch.object(LiveMonitorEngine, "_anchor_traded_today", return_value=True), \
             patch.object(LiveMonitorEngine, "_is_overnight_carry_window", return_value=True):
            vr = eng.estimate_one(
                "600000", "纳指基金", cache, prices={}, bond_avg={}, max_price_date=today, is_overseas_keys=set(),
            )
        assert vr.est_rate == 0.5                        # 页面显示 carry 快照
        slot = cache["600000"]["pending_estimates"][today]
        assert abs(slot["rate"] - 9.9) < 1e-9            # 配对用 raw 仍是 live 值
        assert abs(slot["display_rate"] - 0.5) < 1e-9    # 展示归因 = 用户看到的 0.5

    def _carry_replay_vr(self, carry_extra=None, replay_window=True, history_n=8):
        """v1.9.6 P2-5 共用装置(codex R3-#6 重构):live 路径走拟合 + 近窗实测
        fit_mae=0.6(candidate_errors['fit'],effective_deviation 真源)→ classify「拟合 +
        MAE≥0.5」必判 low —— 不再借 anomaly 途径:P2-3 拆义后 anomaly 不参与 confidence,
        旧构造 live 本就 medium、断言恒过失去保护(codex 进程内移除回放赋值仍全绿坐实)。
        carry 快照 medium;replay_window=False 供对照用例自证 live 途径确实 low。"""
        eng = LiveMonitorEngine()
        bjt_now = datetime.now(timezone(timedelta(hours=8)))
        today = bjt_now.strftime("%Y%m%d")
        cache = _cache()
        # 默认 n=8 ≥ VERIFYING_SAMPLE_FLOOR → 非 verifying,adapt_status 全看 confidence_raw。
        # round-9 边界用例可传 history_n=5,模拟快照 4 条后本轮刚增长到 5 条。
        cache["600000"]["error_history"] = [
            {"date": f"2026-05-{d:02d}", "diff": 0.1} for d in range(1, history_n + 1)
        ]
        # live low 途径:单 fit 候选(select 不够资格,不走误差驱动)+ 实测 fit_mae 0.6
        cache["600000"]["candidate_errors"] = {
            "fit": candidate_rows('fit', [{"date": f"2026-05-{d:02d}", "diff": 0.6} for d in range(1, 9)]),
        }
        carry = {
            "date": today, "est_rate": 0.5, "est_rate_raw": 0.5, "error_offset": 0.0,
            "est_source": "拟合(海外)", "display_source": "拟合(海外)", "est_time": "04:00", "effective_date": today,
            "display_policy_version": _DISPLAY_POLICY_VERSION,
            "band": None, "band_src": None, "band_n": 0,
            "est_rate_low": None, "est_rate_high": None,
            "fx_pp": 0.0, "fx_pair": None,
            "confidence": "medium", "confidence_reason": "x", "anomaly": False,
            "candidates": [],
        }
        carry.update(carry_extra or {})
        for _k in [k for k, v in carry.items() if v is _DROP_KEY]:
            carry.pop(_k)                      # T41 用例:模拟手改 cache 删掉必需键
        cache["600000"]["intraday_carry"] = carry
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=0.5), \
             patch.object(LiveMonitorEngine, "_anchor_traded_today", return_value=True), \
             patch.object(LiveMonitorEngine, "_is_overnight_carry_window", return_value=replay_window):
            return eng.estimate_one(
                "600000", "纳指基金", cache, prices={}, bond_avg={}, max_price_date=today, is_overseas_keys=set(),
                has_position=True,
            )

    def test_carry_nested_candidates_are_cleaned_not_fatal(self):
        # Review P1-2:候选元素 {} / 缺 rate / rate 非数 / 缺 method 不能让 Candidate(**c) 抛 TypeError 打断整轮;
        # 逐条净化,无效候选丢弃,carry 主值照常回放
        vr = self._carry_replay_vr({"candidates": [
            {}, {"method": "fit"}, {"bogus": 1}, {"method": "gsz", "rate": "junk"},
            {"method": "", "rate": 0.1}, {"method": "hybrid", "rate": 10 ** 309},
            {"method": "fit", "rate": 0.5, "error_recent": {"a": 1}, "weight": "x", "sample_n": -3, "selected": 1},
        ]})
        assert vr.est_rate == 0.5 and vr.confidence == "medium"          # 主值仍是今晨快照
        assert [(c.method, c.rate) for c in vr.candidates] == [("fit", None), ("fit", 0.5)]
        cleaned = vr.candidates[1]
        assert cleaned.error_recent is None and cleaned.sample_n == 0 and cleaned.selected is True
        assert not hasattr(cleaned, "weight"), "旧 carry 里的 weight 键略过(该字段 v1.16.0 已删)"

    def test_carry_written_by_an_older_version_drops_retired_candidates(self):
        # v1.16.0:旧版本写下的 carry 主来源是拟合(合法,可回放),候选明细里还列着已退役的 gsz / hybrid
        # (取不到盘中估值时是 rate=None 的占位,也可能带着数值)。回放照常,接口不再给出退役候选。
        vr = self._carry_replay_vr({"candidates": [
            {"method": "gsz", "rate": None, "error_recent": 0.3, "sample_n": 5},
            {"method": "fit", "rate": 0.5, "selected": True, "sample_n": 8},
            {"method": "hybrid", "rate": 0.4, "weight": 0.6},
            {"method": "holding_top10", "rate": 0.45},
        ]})
        assert vr.est_rate == 0.5 and vr.est_source == "拟合(海外)"
        assert [(c.method, c.rate, c.selected) for c in vr.candidates] == [
            ("fit", 0.5, True), ("holding_top10", 0.45, False),
        ]

    def test_carry_optional_numeric_fields_are_sanitized(self):
        # Review P1-2:fit_amp_beta / fit_amp_mae / band 三元组 / anomaly 来自可手改 cache,dict / 非法串不得进 round()
        vr = self._carry_replay_vr({
            "fit_amp_beta": {"a": 1}, "fit_amp_mae": "junk", "fit_amp_n": 3,
            "band": "junk", "band_src": {"a": 1}, "band_n": "x", "est_rate_low": [1], "est_rate_high": 10 ** 309,
            "anomaly": "junk",
        })
        assert vr.est_rate == 0.5 and vr.confidence == "medium"
        assert vr.fit_amp_beta is None and vr.fit_amp_mae is None
        assert (vr.est_rate_band, vr.est_rate_band_source, vr.est_rate_band_n) == (None, None, 0)
        assert vr.est_rate_low is None and vr.est_rate_high is None
        assert vr.anomaly is True

    def test_carry_band_triple_replays_as_a_group(self):
        vr = self._carry_replay_vr({"band": 0.3, "band_src": "error_history_resid", "band_n": 8,
                                    "est_rate_low": 0.2, "est_rate_high": 0.8})
        assert (vr.est_rate_band, vr.est_rate_band_source, vr.est_rate_band_n, vr.est_rate_low, vr.est_rate_high) == (0.3, "error_history_resid", 8, 0.2, 0.8)
        # 三元组缺一(low 非有限)→ 整组 None,不出「值是快照的、区间只剩一半」
        vr2 = self._carry_replay_vr({"band": 0.3, "band_src": "error_history_resid", "band_n": 8,
                                     "est_rate_low": float("nan"), "est_rate_high": 0.8})
        assert (vr2.est_rate_band, vr2.est_rate_band_source, vr2.est_rate_band_n, vr2.est_rate_low, vr2.est_rate_high) == (None, None, 0, None, None)
        # Review R2 P2-1:band_src 非「非空 str」/ band_n 非「非负 int」同样整组 None ——
        # 不出「有区间、无来源」或「样本数被归零」的半套数据(T51 契约:任一不可用整组 None)
        for src, n in ((None, 8), ("", 8), ({"a": 1}, 8), ("error_history_resid", -1),
                       ("error_history_resid", "8"), ("error_history_resid", True), ("error_history_resid", 8.0)):
            vr3 = self._carry_replay_vr({"band": 0.3, "band_src": src, "band_n": n,
                                         "est_rate_low": 0.2, "est_rate_high": 0.8})
            assert vr3.est_rate == 0.5, (src, n)                               # 主值照常回放
            assert (vr3.est_rate_band, vr3.est_rate_band_source, vr3.est_rate_band_n,
                    vr3.est_rate_low, vr3.est_rate_high) == (None, None, 0, None, None), (src, n)
        # fit_mae 兜底口径 n=0 合法,整组保留
        vr4 = self._carry_replay_vr({"band": 0.3, "band_src": "fit_mae", "band_n": 0,
                                     "est_rate_low": 0.2, "est_rate_high": 0.8})
        assert (vr4.est_rate_band, vr4.est_rate_band_source, vr4.est_rate_band_n) == (0.3, "fit_mae", 0)

    def test_carry_bad_shape_is_dropped_and_live_path_used(self):
        # T41(v1.10.17):缺键 / est_rate 系非有限数 / effective_date 非 str 的 carry 不回放。
        # 装置的 live 路径必判 low(见 test_carry_live_path_without_replay_is_low),回放则 medium。
        bad_cases = [
            {"est_rate": 10 ** 309},
            {"est_rate": "junk"},
            {"est_rate": {"a": 1}},
            {"est_rate_raw": {"a": 1}},
            {"error_offset": float("inf")},
            {"effective_date": {"a": 1}},
            {"est_source": {"a": 1}},
            {"confidence": ["medium"]},
            # Review R2 P1:来源身份脏 / 空 → 不可证明 raw 还是 calibrated,整份不回放
            {"display_source": {"a": 1}},
            {"display_source": ["拟合·校准(海外)"]},
            {"display_source": ""},
            # Review R3 P1:类型合法、语义非法 —— 未知串 / 与 est_source「拟合(海外)」不成对的校准标签 / 不成对的 raw 词
            {"display_source": "corrupt"},
            {"display_source": "持仓穿透·校准(海外)"},
            {"display_source": "拟合"},
            {"est_source": "corrupt", "display_source": "corrupt"},
            {"est_source": "实时·校准(海外)", "display_source": "实时·校准(海外)"},
            # v1.16.0:已退役来源的标签(盘中估值 / 混合)引擎不再产出,带着它们的 carry 不回放
            {"est_source": "实时(海外)", "display_source": "实时(海外)"},
            {"est_source": "混合(海外)", "display_source": "混合(海外)"},
            {"est_source": "实时(降级)(海外)", "display_source": "实时(降级)(海外)"},
        ]
        for extra in bad_cases:
            vr = self._carry_replay_vr(extra)
            assert vr.confidence == "low", extra
            assert vr.adapt_status == "low_confidence", extra

    def test_carry_optional_labels_are_sanitized_not_fatal(self):
        # Review P1-2:可选串标签脏类型只净化(est_time / fx_pair None、confidence_reason 空串),carry 主值
        # 照常回放。display_source 不在此列 —— 它是来源身份,脏即整份不回放(R2 P1,见 bad_shape 用例)。
        vr = self._carry_replay_vr({"est_time": {"a": 1}, "fx_pair": ["USDCNH"], "confidence_reason": {"x": 1}})
        assert vr.est_rate == 0.5 and vr.confidence == "medium"
        assert vr.est_source == "拟合(海外)" and vr.fx_pair is None and vr.confidence_reason == ""

    def test_carry_missing_required_key_is_dropped(self):
        for key in ("effective_date", "band", "fx_pp", "confidence", "est_rate_raw", "display_source"):
            vr = self._carry_replay_vr({key: _DROP_KEY})
            assert vr.confidence == "low", key

    def test_carry_candidates_missing_or_malformed_replays_without_details(self):
        # T56(v1.10.17):carry.candidates 缺失 / 非 list / 元素非 dict 都不能打断回放
        for extra in (
            {"candidates": None},
            {"candidates": "junk"},
            {"candidates": ["junk", 1, None, {"method": "fit", "rate": 0.5, "bogus": 1}]},
        ):
            vr = self._carry_replay_vr(extra)
            assert vr.est_rate == 0.5, extra                  # 仍回放今晨快照
            assert vr.confidence == "medium", extra
            methods = [c.method for c in vr.candidates]
            assert methods == (["fit"] if isinstance(extra["candidates"], list) else []), extra

    def test_carry_live_path_without_replay_is_low(self):
        # 保护能力自证(codex R3-#6):同一构造关掉回放窗 → live 值直出,confidence 必须是
        # low(纯拟合 + fit_mae 0.6)且 adapt_status=low_confidence。此用例红 = 下面两个
        # 回放用例的 live-low 前提失效(即再次退化成恒过的空断言),必须重修构造。
        vr = self._carry_replay_vr(replay_window=False)
        assert vr.confidence == "low"
        assert vr.adapt_status == "low_confidence"

    def test_carry_replay_restores_confidence_raw_for_adapt_status(self):
        # v1.9.6 P2-5(codex):carry 含 confidence_raw → adapt_status 按快照派生。
        # 修复前 confidence_raw 留本轮被隐藏 live 值(anomaly→low),出「显示 medium/
        # 无异常、适配态却 low_confidence」矛盾组合。
        vr = self._carry_replay_vr({"confidence_raw": "medium"})
        assert vr.confidence == "medium" and vr.anomaly is False   # 展示 = 快照
        assert vr.adapt_status != "low_confidence"                 # 适配态与展示同快照

    def test_previous_display_policy_carry_is_not_replayed(self):
        vr = self._carry_replay_vr({
            "display_policy_version": "display_policy_v1",
            "error_offset": 0.2,
            "confidence_raw": "medium",
        })

        assert vr.confidence == "low"
        assert vr.adapt_status == "low_confidence"

    def test_zero_offset_previous_policy_carry_preserves_frozen_slot(self):
        vr = self._carry_replay_vr({
            "display_policy_version": "display_policy_v1",
            "error_offset": 0.0,
            "confidence_raw": "medium",
        })

        assert vr.est_rate == 0.5
        assert vr.confidence == "medium"
        assert vr.adapt_status != "low_confidence"

    def test_zero_offset_v3_carry_is_not_replayed_after_v4_bump(self):
        """v1.10.16 C 批 bump v4:零 offset 例外只给 v1 grandfather,升级前的 v3 carry 不跨段回放。"""
        vr = self._carry_replay_vr({
            "display_policy_version": "display_policy_v3",
            "error_offset": 0.0,
            "confidence_raw": "medium",
        })

        assert vr.confidence == "low"
        assert vr.adapt_status == "low_confidence"

    def test_carry_replay_legacy_carry_without_confidence_raw(self):
        # 老 carry(v1.9.6 前落盘)无 confidence_raw 键 → 回退同快照 confidence(medium),
        # 仍不得用 live 的 low;至多保守一档,过渡一天。
        vr = self._carry_replay_vr()
        assert vr.confidence == "medium" and vr.anomaly is False
        assert vr.adapt_status != "low_confidence"

    def test_carry_replay_keeps_snapshot_sample_maturity(self):
        # round-9:今晨快照只有 4 条,晚间 live 配对已把当前 history 推到 5 条。回放必须让
        # confidence reason / error_history_n / adapt_status 同属今晨快照,不能拼成 4/5 + approximate。
        vr = self._carry_replay_vr({
            "confidence": "low",
            "confidence_reason": "在线估值;盘后实测仅 4/5 期,估值验证中",
            "confidence_raw": "medium",
            "error_history_n": 4,
        }, history_n=5)
        assert vr.confidence == "low"
        assert "4/5" in vr.confidence_reason
        assert vr.error_history_n == 4
        assert vr.adapt_status == "verifying"

    def test_vr_candidates_populated_no_error_table(self):
        # vr.candidates 含 fit(rate=0.5);无 candidate_errors → error_recent=None。
        eng = LiveMonitorEngine()
        with _fit(0.5):
            vr = eng.estimate_one(
                "600000", "纳指基金", _cache(), prices={}, bond_avg={}, max_price_date="20260508", is_overseas_keys=set(),
            )
        by_method = {c.method: c for c in vr.candidates}
        assert set(by_method) == {"fit"}                 # 已退役的 gsz / hybrid 不再列出
        assert by_method["fit"].rate == 0.5
        assert by_method["fit"].error_recent is None
        assert by_method["fit"].selected is True

    def test_vr_candidate_error_recent_from_table(self):
        # candidate_errors[fit] 满 min 样本 → error_recent = 近窗口 abs(diff) 均值。
        # 缓存里残留的退役候选旧表(gsz)不参与、不列出。
        eng = LiveMonitorEngine()
        cache = _cache()
        cache["600000"]["candidate_errors"] = {
            "fit": candidate_rows('fit', [{"diff": 0.1}] * 8),
            "gsz": [{"diff": 0.01, "formula_version": "fundgz_gsz_v2"}] * 8,
        }
        with _fit(0.5):
            vr = eng.estimate_one(
                "600000", "纳指基金", cache, prices={}, bond_avg={}, max_price_date="20260508", is_overseas_keys=set(),
            )
        by_method = {c.method: c for c in vr.candidates}
        assert set(by_method) == {"fit"}
        assert by_method["fit"].error_recent == 0.1
        assert len(cache["600000"]["candidate_errors"]["gsz"]) == 8, "旧表原样留在缓存里"

    def test_no_candidates_on_official_path(self):
        # 官方已公布路径(非模型估值)→ candidate_rates 为空 → vr.candidates=[]。
        eng = LiveMonitorEngine()
        cache = {"000001": {
            "strategy": {"algo_id": "INDEX", "anchor": "sh000300", "desc": "沪深300"},
            "actual": {"rate": 1.0, "nav": 2.0, "base_nav": 1.9802, "date": "2026-05-21"},
            "deviation": {"fit_mae": 0.2},
        }}
        vr = eng.estimate_one(
            "000001", "沪深300ETF", cache, prices={}, bond_avg={}, max_price_date="20260521", is_overseas_keys=set(),
        )
        assert vr.est_source == "官方"
        assert vr.candidates == []


class TestCandidateWinnerV13:
    @pytest.fixture(autouse=True)
    def _explicit_next_day_fixture(self, monkeypatch):
        from core.valuation import nav_alignment
        monkeypatch.setitem(nav_alignment._FUND_US_NAV_DAY_CONFIG, "600000", {
            "mode": nav_alignment.NAV_DAY_MODE_US_NEXT,
            "changed_at": "2026-07-06T00:00:00Z",
        })

    """v1.3.0:估值时给候选标 winner。est_source→method 映射(strip "(海外)"):
    拟合→fit、持仓穿透→holding_top10;官方/均值→无 winner。详见 docs/LOGIC.md §十.7。
    (v1.16.0:混合权重随 hybrid 退役不再产出,候选的 weight 恒为 None。)
    """

    @pytest.fixture(autouse=True)
    def qualified_zero_fx(self, monkeypatch):
        monkeypatch.setattr(LiveMonitorEngine, "_calc_fx_adjustment", lambda *a, **k: (0.0, "USDCNH"))

    def test_model_path_marks_fit_as_the_winner_without_weights(self):
        """模型估值路径:恰有一个 selected=True,就是 fit;候选不再带 weight(行里也没有这个键)。"""
        eng = LiveMonitorEngine()
        with _fit(0.5):
            vr = eng.estimate_one(
                "600000", "纳指基金", _cache(), prices={"usIXIC": {"date": "20260520"}}, bond_avg={}, max_price_date="20260508", is_overseas_keys=set(),
            )
        assert vr.est_source == "拟合(海外)"
        winners = [c for c in vr.candidates if c.selected]
        assert [c.method for c in winners] == ["fit"]
        assert [c.method for c in vr.candidates] == ["fit"]
        with _fit(0.5):
            row = eng._estimate_fund(
                {"code": "600000", "name": "纳指基金", "shares": "100", "cost": "1.5"}, _cache(),
                prices={"usIXIC": {"date": "20260520"}}, bond_avg={}, max_price_date="20260508", is_overseas_keys=set(),
            )
        assert [c["method"] for c in row["candidates"]] == ["fit"] and row["candidates"][0]["selected"] is True
        assert all("weight" not in c for c in row["candidates"]), "混合权重随 hybrid 退役,行里不再有 weight 键"

    def test_official_path_no_winner(self):
        """官方已公布路径 → vr.candidates=[] → 无 winner;投影到 row 后 candidates 仍为空。"""
        eng = LiveMonitorEngine()
        cache = {"000001": {
            "strategy": {"algo_id": "INDEX", "anchor": "sh000300", "desc": "沪深300"},
            "actual": {"rate": 1.0, "nav": 2.0, "base_nav": 1.9802, "date": "2026-05-21"},
            "deviation": {"fit_mae": 0.2},
        }}
        vr = eng.estimate_one(
            "000001", "沪深300ETF", cache, prices={}, bond_avg={}, max_price_date="20260521", is_overseas_keys=set(),
        )
        assert vr.est_source == "官方"
        assert vr.candidates == []
        assert "pending_estimates" not in cache["000001"]
        # 投影到 row 后也不该有任何 selected=True
        row = eng._estimate_fund(
            {"code": "000001", "name": "沪深300ETF", "shares": "100", "cost": "1.5"},
            cache, prices={}, bond_avg={}, max_price_date="20260521",
            is_overseas_keys=set(),
        )
        assert row["candidates"] == []

    def test_bond_average_path_no_winner(self):
        """BOND 均值兜底路径 → est_source='均值' → candidates=[] → 无 winner。
        需 max_price_date > act.date 让 _resolve_official_rate 早返 fallback,
        否则 act_date==nav_date 且 nav_date>=max_price_date 会被判"官方"。"""
        eng = LiveMonitorEngine()
        cache = {"700000": {
            "strategy": {"algo_id": "BOND", "anchor": "sh000300", "desc": "债基均值"},
            "actual": {"rate": 0.0, "nav": 1.0, "base_nav": 1.0, "date": "2026-05-08"},
            "deviation": {"fit_mae": None},
        }}
        # max_price_date=20260520 > nav_date=20260508 → _resolve_official_rate 不命中官方,
        # 无 GSZ + 无 prices → resolve_estimated_rate 走 BOND 分支 → "均值"。
        vr = eng.estimate_one(
            "700000", "债基", cache, prices={}, bond_avg={"700000": 0.05}, max_price_date="20260520", is_overseas_keys=set(),
        )
        assert vr.est_source == "均值"
        assert vr.is_today_real is False
        assert vr.candidates == []
        slot = cache["700000"]["pending_estimates"]["20260520"]
        assert slot["rate"] == pytest.approx(0.05)
        assert slot["source"] == "均值"
        assert slot["display_rate"] == pytest.approx(vr.est_rate)
        assert slot["display_source"] == "均值"
        assert slot["display_policy_version"] == _DISPLAY_POLICY_VERSION
        assert slot["display_status"] == "recorded"
        # selected 数 == 0(无候选可标)
        winners = [c for c in vr.candidates if c.selected]
        assert winners == []

        # 下一轮官净到达后，同日 pending 必须配出最终展示误差；raw 与 display
        # 各走自己的字段，不能用 raw diff 伪造 display。
        cache["700000"]["actual"] = {
            "rate": 0.02, "nav": 1.0002, "base_nav": 1.0, "date": "2026-05-20",
        }
        eng.estimate_one(
            "700000", "债基", cache, prices={}, bond_avg={"700000": 0.06}, max_price_date="20260521", is_overseas_keys=set(),
        )
        paired = next(row for row in cache["700000"]["error_history"] if row["date"] == "2026-05-20")
        assert paired["source"] == "均值"
        assert paired["est_raw"] == pytest.approx(0.05)
        assert paired["est_display"] == pytest.approx(0.05)
        assert paired["diff_display"] == pytest.approx(0.03)
        assert paired["display_status"] == "recorded"

    def test_bond_average_on_closed_day_does_not_open_or_stamp_slot(self):
        eng = LiveMonitorEngine()
        old_slot = {
            "rate": 0.8, "nav_date": "20260517", "source": "拟合",
            "display_rate": 0.7, "display_source": "拟合", "display_status": "recorded",
        }
        cache = {"700000": {
            "strategy": {"algo_id": "BOND", "anchor": "sh000300", "desc": "债基均值"},
            "actual": {"rate": 0.0, "nav": 1.0, "base_nav": 1.0, "date": "2026-05-15"},
            "deviation": {"fit_mae": None},
            "pending_estimates": {"20260517": dict(old_slot)},
        }}

        vr = eng.estimate_one(
            "700000", "债基", cache, prices={}, bond_avg={"700000": 0.05}, max_price_date="20260517", is_overseas_keys=set(),
        )

        assert vr.est_source == "均值"
        assert vr.is_today_real is False
        assert vr.effective_date == "20260517"
        assert cache["700000"]["pending_estimates"]["20260517"] == old_slot

    def test_bond_average_rewrites_same_day_model_slot_before_display_stamp(self):
        eng = LiveMonitorEngine()
        cache = {"700000": {
            "strategy": {"algo_id": "BOND", "anchor": "sh000300", "desc": "债基均值"},
            "actual": {"rate": 0.0, "nav": 1.0, "base_nav": 1.0, "date": "2026-05-08"},
            "deviation": {"fit_mae": None},
            "pending_estimates": {"20260520": {
                "rate": 0.9, "nav_date": "20260520", "source": "混合",
                "display_rate": 0.8, "display_source": "混合", "display_status": "recorded",
                "candidates": {"gsz": 0.5, "fit": 1.1, "hybrid": 0.9},
            }},
        }}

        eng.estimate_one(
            "700000", "债基", cache, prices={}, bond_avg={"700000": 0.05}, max_price_date="20260520", is_overseas_keys=set(),
        )

        slot = cache["700000"]["pending_estimates"]["20260520"]
        assert slot["source"] == slot["display_source"] == "均值"
        assert slot["rate"] == slot["display_rate"] == pytest.approx(0.05)
        assert slot["candidates"] == {}
        assert slot["display_status"] == "recorded"

    def test_known_official_day_mean_does_not_rewrite_or_stamp_old_slot(self):
        eng = LiveMonitorEngine()
        old_slot = {
            "rate": 0.8, "nav_date": "20260520", "source": "拟合",
            "display_status": "unattributed",
        }
        cache = {"700000": {
            "strategy": {"algo_id": "BOND", "anchor": "sh000300", "desc": "债基均值"},
            "actual": {
                "rate": 0.0, "nav": 1.0, "base_nav": 1.0, "date": "2026-05-08",
                OFFICIAL_WINDOW_KEY: {"20260508": 0.0, "20260520": None},
            },
            "deviation": {"fit_mae": None},
            "pending_estimates": {"20260520": dict(old_slot)},
        }}

        vr = eng.estimate_one(
            "700000", "债基", cache, prices={}, bond_avg={"700000": 0.05}, max_price_date="20260520", is_overseas_keys=set(),
        )

        assert vr.est_source == "均值"
        assert cache["700000"]["pending_estimates"]["20260520"] == old_slot

    def test_bond_average_unknown_calendar_year_does_not_open_slot(self, monkeypatch):
        monkeypatch.setattr("core.engine.monitor.today_bjt", lambda: date(2027, 5, 20))
        eng = LiveMonitorEngine()
        cache = {"700000": {
            "strategy": {"algo_id": "BOND", "anchor": "sh000300", "desc": "债基均值"},
            "actual": {"rate": 0.0, "nav": 1.0, "base_nav": 1.0, "date": "2027-05-08"},
            "deviation": {"fit_mae": None},
        }}
        monkeypatch.setattr(
            "core.engine.monitor.trading_calendar.is_trading_day",
            lambda _day: (_ for _ in ()).throw(NotImplementedError("calendar uncovered")),
        )

        vr = eng.estimate_one(
            "700000", "债基", cache, prices={}, bond_avg={"700000": 0.05}, max_price_date="20270520", is_overseas_keys=set(),
        )

        assert vr.est_source == "均值"
        assert "pending_estimates" not in cache["700000"]


class TestSingleBaseCandidateStaysOnTheLadder:
    """v1.16.0:基础候选只剩 fit,基础候选之间不再有误差驱动择源(那需要至少两个候选互相比较)。
    fit 自己的误差表再满也只走现状阶梯;缓存里残留的退役候选旧表(gsz / hybrid)不参评。"""

    def test_full_error_tables_do_not_trigger_error_driven_selection(self):
        eng = LiveMonitorEngine()
        cache = _cache()
        cache["600000"]["error_offset"] = 0.3            # 全局 offset 只作诊断,不无条件套用
        cache["600000"]["candidate_errors"] = {
            "fit": candidate_rows('fit', [{"date": f"2026-05-{i:02d}", "diff": 0.5} for i in range(1, 9)]),
            # 退役候选的旧表:当年的公式版本、样本也够 —— 以前会被选中并用它的 bias 自校正
            "gsz": [{"date": f"2026-05-{i:02d}", "diff": 0.1, "formula_version": "fundgz_gsz_v2"} for i in range(1, 9)],
            "hybrid": [{"date": f"2026-05-{i:02d}", "diff": 0.2, "formula_version": "hybrid_gsz_fit_fx_nav_v3"}
                       for i in range(1, 9)],
        }
        with _fit(0.3):
            vr = eng.estimate_one(
                "600000", "纳指基金", cache, prices={"usIXIC": {"date": "20260520"}}, bond_avg={}, max_price_date="20260508", is_overseas_keys=set(),
            )
        assert vr.est_source == "拟合(海外)"
        assert vr.est_rate_raw == 0.3
        assert vr.est_rate == 0.3 and vr.error_offset == 0.0     # 没有 winner bias 自校正,也不套全局 offset
        assert vr.est_rate_band_source != "winner_errors_resid"
        assert [c.method for c in vr.candidates] == ["fit"]


class TestOverseasOvernightCarry:
    """v1.1.1:美股盘跨北京零点 → 海外当日收益隔夜冻结回"今晨那笔"。

    晚间(北京 21:30~24:00)开的美股新盘要到次日凌晨才收,本质属于"明天"的当日收益;
    此窗口内海外基金当日估值冻结回今晨快照,过零点 live 接管 —— "当天收益固定在当天,
    0 点后再显示美股/海外"。
    """

    def test_window_evening_us_trading(self):
        # 北京晚间 22:00 + 美股今天交易 + 盘中 → 命中冻结窗
        assert LiveMonitorEngine._is_overnight_carry_window(
            True, True, now_bjt=datetime(2026, 5, 25, 22, 0)) is True

    def test_window_early_morning_not_frozen(self):
        # 北京凌晨 02:00(hour<12,虽美股仍盘中)→ 该盘当日即收,不冻结,live 接管
        assert LiveMonitorEngine._is_overnight_carry_window(
            True, True, now_bjt=datetime(2026, 5, 26, 2, 0)) is False

    def test_window_afternoon_preopen_not_frozen(self):
        # codex 六轮:北京下午(hour>=12 但美股盘前 us_in_session=False)→ 不冻结,不 replay 今晨快照
        assert LiveMonitorEngine._is_overnight_carry_window(
            True, False, now_bjt=datetime(2026, 5, 25, 14, 0)) is False

    def test_window_us_holiday_not_frozen(self):
        # 北京晚间但美股今天休市(Memorial Day 等)→ us_is_trading=False → 不冻结
        assert LiveMonitorEngine._is_overnight_carry_window(
            False, True, now_bjt=datetime(2026, 5, 25, 22, 0)) is False

    def test_window_no_us_signal_not_frozen(self):
        # 无美股指数数据(_us_has_today_quote 返 None)→ 保守不冻结,降级 live
        assert LiveMonitorEngine._is_overnight_carry_window(
            None, True, now_bjt=datetime(2026, 5, 25, 22, 0)) is False

    def test_us_has_today_quote_trading_day(self):
        # 纳指/标普最新行情日 == 今天美东 → 美股今天交易
        prices = {"usIXIC": {"date": "20260526"}, "usINX": {"date": "20260526"}}
        assert LiveMonitorEngine._us_has_today_quote(
            prices, now_us=datetime(2026, 5, 26, 10, 0)) is True

    def test_us_has_today_quote_holiday_stale(self):
        # Memorial Day(今天美东周一 05-25),指数停在上周五 05-22 → 判非交易日(本次 bug 现场)
        prices = {"usIXIC": {"date": "20260522"}, "usINX": {"date": "20260522"}}
        assert LiveMonitorEngine._us_has_today_quote(
            prices, now_us=datetime(2026, 5, 25, 10, 0)) is False


class TestAnchorTradedTodayV1621:
    """v1.6.21:per-anchor "anchor 市场今天开过盘吗" —— 休市当日收益归零的判定基元。
    只有真外盘 us*/hk* anchor 才查;CN-listed ETF / A 股 anchor 恒 True(不被美股休市误杀)。"""

    def test_us_anchor_holiday_postopen_false(self):
        # 美股 anchor + 指数停在上周五(Memorial Day)+ 美东已过开盘缓冲(10:00)仍无今日行情 → 整日休市 False
        prices = {"usIXIC": {"date": "20260522"}, "usINX": {"date": "20260522"}}
        assert LiveMonitorEngine._anchor_traded_today(
            {"anchor": "usINX"}, prices, now_us=datetime(2026, 5, 25, 11, 0)) is False

    def test_us_anchor_preopen_not_closed_none(self):
        # ★ codex P1:正常交易日北京白天 = 美股盘前(美东 02:00),指数仍停在上一交易日,但这是合法
        #   T+1 估值不能归零 → 返 None(盘前无法判定),不被误标休市。
        prices = {"usIXIC": {"date": "20260522"}, "usINX": {"date": "20260522"}}
        assert LiveMonitorEngine._anchor_traded_today(
            {"anchor": "usINX"}, prices, now_us=datetime(2026, 5, 26, 2, 0)) is None

    def test_us_anchor_weekend_morning_closed_false(self):
        # ★ codex P2:周末(美东周六 2026-05-23 02:00,10:00 前)整日无盘且无即将到来的盘 →
        #   不给盘前 grace,直接 False;否则 stale 周五行情会被当盘前显示成周末当日 PnL。
        prices = {"usIXIC": {"date": "20260522"}, "usINX": {"date": "20260522"}}
        assert LiveMonitorEngine._anchor_traded_today(
            {"anchor": "usINX"}, prices, now_us=datetime(2026, 5, 23, 2, 0)) is False

    def test_us_anchor_trading_day_true(self):
        prices = {"usIXIC": {"date": "20260526"}, "usINX": {"date": "20260526"}}
        assert LiveMonitorEngine._anchor_traded_today(
            {"anchor": "usIXIC"}, prices, now_us=datetime(2026, 5, 26, 10, 0)) is True

    def test_us_anchor_cold_start_none(self):
        # 无美股指数数据(冷启动)→ None,调用方按未知降级,不归零(即便已过开盘时刻)
        assert LiveMonitorEngine._anchor_traded_today(
            {"anchor": "usINX"}, {}, now_us=datetime(2026, 5, 25, 11, 0)) is None

    def test_cn_listed_etf_anchor_always_true(self):
        # 追欧洲/油/金的 CN-listed ETF anchor 不在 _ANCHOR_CURRENCY → 恒 True,美股休市不误杀
        assert LiveMonitorEngine._anchor_traded_today({"anchor": "sh518880"}, {}) is True  # 黄金 ETF
        assert LiveMonitorEngine._anchor_traded_today({"anchor": "sh000300"}, {}) is True  # A 股

    def test_hk_anchor_holiday_postopen_false(self):
        # hkHSI 停在远期过去日 + 北京已过 10:00 → 港股整日休市 False
        assert LiveMonitorEngine._anchor_traded_today(
            {"anchor": "hkHSI"}, {"hkHSI": {"date": "20200101"}}, now_bjt=datetime(2026, 5, 25, 11, 0)) is False

    def test_hk_anchor_preopen_not_closed_none(self):
        # 港股盘前(北京 09:00,开盘 9:30 前)+ 指数停在上一交易日 → None 不归零
        assert LiveMonitorEngine._anchor_traded_today(
            {"anchor": "hkHSI"}, {"hkHSI": {"date": "20200101"}}, now_bjt=datetime(2026, 5, 25, 9, 0)) is None

    def test_hk_anchor_weekend_morning_closed_false(self):
        # ★ codex P2:港股周末(北京周六 2026-05-23 09:00,盘前时段)整日无盘 → 直接 False,不给 grace。
        assert LiveMonitorEngine._anchor_traded_today(
            {"anchor": "hkHSI"}, {"hkHSI": {"date": "20200101"}}, now_bjt=datetime(2026, 5, 23, 9, 0)) is False

    def test_hk_anchor_traded_true(self):
        with patch("core.engine.monitor.today_bjt", return_value=date(2026, 5, 25)):
            assert LiveMonitorEngine._anchor_traded_today(
                {"anchor": "hkHSI"}, {"hkHSI": {"date": "20260525"}}) is True


class TestMarketTimesHolidayV1621:
    """v1.6.21:_compute_market_times us/hk 假日感知 —— 美股 Memorial Day 不再误标"交易中"。"""

    @staticmethod
    def _fake_now(fixed_us, fixed_bjt, fixed_jp):
        def fake_now(tz=None):
            s = str(tz)
            if "New_York" in s:
                return fixed_us
            if "Tokyo" in s:
                return fixed_jp
            return fixed_bjt
        return fake_now

    def test_us_closed_on_holiday(self):
        # Memorial Day 周一 05-25:美东盘中钟点 + 周中,但指数停在上周五 0522 → 美股「已休市」
        prices = {
            "usIXIC": {"price": 1.0, "change_pct": 0.0, "date": "20260522"},
            "usINX": {"price": 1.0, "change_pct": 0.0, "date": "20260522"},
            "sh000001": {"price": 1.0, "change_pct": 0.0, "date": "20260525"},
        }
        fn = self._fake_now(datetime(2026, 5, 25, 10, 0), datetime(2026, 5, 25, 22, 0), datetime(2026, 5, 25, 23, 0))
        with patch("core.engine.monitor.datetime") as mdt:
            mdt.now.side_effect = fn
            mt = LiveMonitorEngine._compute_market_times(prices)
        assert mt["us"]["status"] == "已休市"
        assert mt["us"]["text"] == "已休市"

    def test_us_open_on_trading_day(self):
        # 非回归:指数 == 今天美东 → 「交易中」
        prices = {
            "usIXIC": {"price": 1.0, "change_pct": 0.0, "date": "20260526"},
            "usINX": {"price": 1.0, "change_pct": 0.0, "date": "20260526"},
            "sh000001": {"price": 1.0, "change_pct": 0.0, "date": "20260526"},
        }
        fn = self._fake_now(datetime(2026, 5, 26, 10, 0), datetime(2026, 5, 26, 22, 0), datetime(2026, 5, 26, 23, 0))
        with patch("core.engine.monitor.datetime") as mdt:
            mdt.now.side_effect = fn
            mt = LiveMonitorEngine._compute_market_times(prices)
        assert mt["us"]["status"] == "交易中"

    def test_us_open_grace_early_session(self):
        # ★ codex P3:正常交易日刚开盘(美东 09:35,< 10:00 grace)行情还没抓到、指数仍停在上一交易日 →
        #   不立刻标休市,给开盘 grace 仍显「交易中」(否则刚开盘那几分钟误标已休市)。
        prices = {
            "usIXIC": {"price": 1.0, "change_pct": 0.0, "date": "20260525"},  # stale 上一交易日
            "usINX": {"price": 1.0, "change_pct": 0.0, "date": "20260525"},
            "sh000001": {"price": 1.0, "change_pct": 0.0, "date": "20260526"},
        }
        fn = self._fake_now(datetime(2026, 5, 26, 9, 35), datetime(2026, 5, 26, 21, 35), datetime(2026, 5, 26, 22, 35))
        with patch("core.engine.monitor.datetime") as mdt:
            mdt.now.side_effect = fn
            mt = LiveMonitorEngine._compute_market_times(prices)
        assert mt["us"]["status"] == "交易中"

    def test_hk_open_grace_early_session(self):
        # ★ codex P3:港股刚开盘(北京 09:35,< 10:00 grace)hkHSI 仍停在上一交易日 → 给 grace 显「交易中」。
        prices = {
            "hkHSI": {"price": 1.0, "change_pct": 0.0, "date": "20260525"},  # stale 上一交易日
            "sh000001": {"price": 1.0, "change_pct": 0.0, "date": "20260526"},
        }
        fn = self._fake_now(datetime(2026, 5, 25, 21, 35), datetime(2026, 5, 26, 9, 35), datetime(2026, 5, 26, 10, 35))
        with patch("core.engine.monitor.datetime") as mdt:
            mdt.now.side_effect = fn
            mt = LiveMonitorEngine._compute_market_times(prices)
        assert mt["hk"]["status"] == "交易中"


class TestNextSessionStartTsV1813:
    """v1.8.13:_next_session_start_ts —— 前端盘后档「开盘/午休恢复」对齐唤醒的边界时刻。

    只按钟点 + 工作日推、不预测节假日(假日醒一次拿新 ts 再睡,自愈)。
    2026-06-30 是周二;2026-07-04 周六;2026-07-06 周一。6 月美东为 EDT(UTC-4)。
    """

    BJT = timezone(timedelta(hours=8))

    def _expect(self, *args):
        return int(datetime(*args, tzinfo=self.BJT).timestamp())

    def test_premarket_next_is_jp_open(self):
        # 周二 07:00 BJT → 最近开始 = 日股 09:00 JST(= 08:00 BJT),早于 A股 09:30
        now = datetime(2026, 6, 30, 7, 0, tzinfo=self.BJT)
        assert LiveMonitorEngine._next_session_start_ts(now) == self._expect(2026, 6, 30, 8, 0)

    def test_cn_lunch_next_is_cn_pm_resume(self):
        # 周二 12:00 BJT(A股午休;JP 下午场 12:30 JST=11:30 BJT 已开)→ 13:00 BJT 午休恢复
        now = datetime(2026, 6, 30, 12, 0, tzinfo=self.BJT)
        assert LiveMonitorEngine._next_session_start_ts(now) == self._expect(2026, 6, 30, 13, 0)

    def test_evening_next_is_us_open(self):
        # 周二 21:00 BJT(A股/JP 已收)→ 美股 09:30 EDT = 21:30 BJT 当晚
        now = datetime(2026, 6, 30, 21, 0, tzinfo=self.BJT)
        assert LiveMonitorEngine._next_session_start_ts(now) == self._expect(2026, 6, 30, 21, 30)

    def test_weekend_skips_to_monday_jp(self):
        # 周六 06:00 BJT(美股周五盘 04:00 BJT 已收)→ 周一日股 09:00 JST = 周一 08:00 BJT
        now = datetime(2026, 7, 4, 6, 0, tzinfo=self.BJT)
        assert LiveMonitorEngine._next_session_start_ts(now) == self._expect(2026, 7, 6, 8, 0)

    def test_strictly_future_at_exact_boundary(self):
        # 恰在 09:30 BJT 边界上 → 不返回当下,给 JP 午休恢复 12:30 JST = 11:30 BJT
        now = datetime(2026, 6, 30, 9, 30, tzinfo=self.BJT)
        assert LiveMonitorEngine._next_session_start_ts(now) == self._expect(2026, 6, 30, 11, 30)

    def test_default_now_returns_future_int(self):
        got = LiveMonitorEngine._next_session_start_ts()
        assert isinstance(got, int)
        assert got > datetime.now(timezone.utc).timestamp()

    def test_compute_market_times_carries_field(self):
        mt = LiveMonitorEngine._compute_market_times({})
        assert isinstance(mt.get("next_trading_ts"), int)

    def test_compute_market_times_as_of_is_status_clock(self):
        """v1.12.22:as_of 透出计算 status / next_trading_ts 的同一份 now_bjt(到秒),供前端与同轮行情快照配对。"""
        bjt = timezone(timedelta(hours=8))
        fixed = datetime(2026, 10, 13, 11, 29, 50, 123456, tzinfo=bjt)
        with patch("core.engine.monitor.datetime") as mdt:
            mdt.now.side_effect = lambda tz=None: fixed.astimezone(tz) if tz is not None else fixed
            mt = LiveMonitorEngine._compute_market_times({})
        assert mt["as_of"] == "2026-10-13T11:29:50+08:00"
        assert mt["next_trading_ts"] == LiveMonitorEngine._next_session_start_ts(fixed)


class TestMarketClosedDailyEstPnlZeroV1621:
    """v1.6.21 P0(codex):休市基金 monitor row 的 daily_est_pnl 必须归零 —— 否则 compute_summary
    (不变量 Σ daily_est_pnl ≡ total_est_pnl)及任何直接消费 monitor row(非 daily_pnl_service)的
    路径仍会显示虚构休市收益。"""

    def _row(self, *, market_closed):
        eng = LiveMonitorEngine()
        vr = ValuationResult(
            fund_code="050025", name="博时标普500", effective_date="20260525",
            est_rate=1.4, est_nav=1.514, est_source="拟合(海外)",
            region="QDII", is_today_real=not market_closed,
            market_closed_today="美股" if market_closed else None,
            actual={"nav": "1.5", "base_nav": "1.5", "rate": 0.0, "date": "2026-05-22"},
        )
        item = {"code": "050025", "name": "博时标普500", "shares": "100", "cost": "1.0"}
        with patch.object(LiveMonitorEngine, "estimate_one", return_value=vr), \
             patch.object(LiveMonitorEngine, "_today_sell_pnl_adj", return_value=(0, 0)), \
             patch.object(LiveMonitorEngine, "_build_pending_detail", return_value=None):
            return eng._estimate_fund(item, {}, {}, {}, "", set())

    def test_closed_fund_daily_est_pnl_zeroed(self):
        row = self._row(market_closed=True)
        assert row["daily_est_pnl"] == 0          # 100*1.5*1.4/100=2.1 本应非零,休市归零
        assert row["market_closed_today"] == "美股"
        assert row["is_today_real"] is False

    def test_open_fund_daily_est_pnl_nonzero(self):
        # 非回归:未休市 daily_est_pnl = 100*1.5*1.4/100 = 2.1(不被误杀)
        row = self._row(market_closed=False)
        assert row["daily_est_pnl"] != 0
        assert row["market_closed_today"] is None

    def test_us_has_today_quote_no_data(self):
        # prices 无美股指数 → None(交调用方降级 live)
        assert LiveMonitorEngine._us_has_today_quote(
            {}, now_us=datetime(2026, 5, 25, 10, 0)) is None

    def _run(self, eng, cache, fit):
        with _fit(fit, traded=...):
            return eng.estimate_one(
                "600000", "纳指基金", cache, prices={}, bond_avg={}, max_price_date="20260508", is_overseas_keys=set(),
            )

    def test_non_window_writes_carry(self):
        # 非冻结窗口 + 真模型估值 → 落 intraday_carry 快照(date=今日 + est_rate),live 正常透出
        eng = LiveMonitorEngine()
        cache = _cache()
        with patch("core.engine.monitor.today_bjt", return_value=date(2026, 5, 25)), \
             patch.object(LiveMonitorEngine, "_is_overnight_carry_window", return_value=False):
            vr = self._run(eng, cache, fit=0.5)
        carry = cache["600000"]["intraday_carry"]
        assert carry["date"] == "20260525"
        assert carry["est_rate"] == 0.5
        assert carry["est_source"] == vr.est_source
        assert carry["error_history_n"] == vr.error_history_n == 0
        assert vr.est_rate == 0.5

    def test_closed_market_skips_carry_replay(self):
        # ★ codex P2:已确判休市的基金(market_closed_today 设),即便今日有 intraday_carry + 冻结窗口触发,
        #   也不被 US-session 驱动的 carry replay 复活 —— is_today_real 保持 False、休市标保持、est_rate 不取
        #   carry 值。守 estimate_one 的 `if is_overseas and not market_closed_today` guard(HK 假日 + 美股盘中场景)。
        eng = LiveMonitorEngine()
        cache = _cache()
        cache["600000"]["intraday_carry"] = {"date": "20260525", "est_rate": 9.9}  # 故意放今日 carry
        with patch("core.engine.monitor.today_bjt", return_value=date(2026, 5, 25)), \
             patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=0.5), \
             patch.object(LiveMonitorEngine, "_calc_fx_adjustment", return_value=(0.0, "USDCNH")), \
             patch.object(LiveMonitorEngine, "_anchor_traded_today", return_value=False), \
             patch.object(LiveMonitorEngine, "_is_overnight_carry_window", return_value=True), \
             patch.object(LiveMonitorEngine, "_us_has_today_quote", return_value=True), \
             patch.object(LiveMonitorEngine, "_us_in_session", return_value=True):
            vr = eng.estimate_one(
                "600000", "纳指基金", cache, prices={}, bond_avg={}, max_price_date="20260508", is_overseas_keys=set(),
            )
        assert vr.is_today_real is False          # carry 没复活
        assert vr.market_closed_today == "美股"     # 休市标保持
        assert vr.est_rate != 9.9                  # 没用 carry 的 est_rate

    def test_closed_zeroing_not_gated_by_name_is_overseas(self):
        # ★ review HIGH:名称不含海外关键词(detect_overseas=False)但 anchor=usIXIC(∈_ANCHOR_CURRENCY)的
        #   基金(如「易方达美国500」「工银H股指数」),休市日仍须归零 —— 门只看 anchor 精确信号,不叠
        #   名称启发式 is_overseas(否则这类基金漏归零,P0 子集)。
        eng = LiveMonitorEngine()
        cache = _cache()
        cache["600000"]["actual"]["date"] = "2026-05-06"  # 官方 NAV 滞后(< max_price_date)→ 不走官方路径,
        #   走估值/拟合路径(休市日海外基金的真实形态:今日官方未出)→ is_today_real=True → 进休市门。
        with patch("core.engine.monitor.today_bjt", return_value=date(2026, 5, 25)), \
             patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=0.5), \
             patch.object(LiveMonitorEngine, "_calc_fx_adjustment", return_value=(0.0, "USDCNH")), \
             patch.object(LiveMonitorEngine, "_anchor_traded_today", return_value=False):
            # name「易方达美国500ETF」→ get_basic_strategy 给 anchor=usINX(∈_ANCHOR_CURRENCY),但
            # detect_overseas=False(名称无「标普/纳/港」等 _OVERSEAS_NAME_KEYS 关键词)—— 正是发散场景。
            vr = eng.estimate_one(
                "600000", "易方达美国500ETF", cache, prices={}, bond_avg={}, max_price_date="20260508", is_overseas_keys=set(),
            )
        assert vr.market_closed_today == "美股"   # 名称启发式 is_overseas=False 也照样归零(门只看 anchor)
        assert vr.is_today_real is False
        # review 簇:展示用估值也归零 —— est_rate=0 / est_nav=act_nav(无变动)/ est_rate_raw=0,
        #   让卡片/表/移动/涨跌家数/抽屉净值/原始估值 6 处都不再露 stale 周五回声。
        assert vr.est_rate == 0.0
        assert float(vr.est_nav) == 1.5          # act_nav,无变动
        assert vr.est_rate_raw == 0.0
        assert vr.est_rate_low is None and vr.est_rate_high is None   # band 随 is_today_real=False 置 None

    def test_us_in_session_hours(self):
        # 美东 09:30~16:00 盘中 True;盘前/盘后 False(纯钟点,假日由 _us_has_today_quote 管)
        assert LiveMonitorEngine._us_in_session(now_us=datetime(2026, 5, 26, 10, 0)) is True
        assert LiveMonitorEngine._us_in_session(now_us=datetime(2026, 5, 26, 8, 0)) is False
        assert LiveMonitorEngine._us_in_session(now_us=datetime(2026, 5, 26, 16, 30)) is False

    def test_non_window_us_in_session_skips_carry(self):
        # codex:凌晨段美股仍在盘中(unfinished)→ 不写快照,防傍晚 replay 冻结到盘中途中值
        eng = LiveMonitorEngine()
        cache = _cache()
        with patch("core.engine.monitor.today_bjt", return_value=date(2026, 5, 25)), \
             patch.object(LiveMonitorEngine, "_is_overnight_carry_window", return_value=False), \
             patch.object(LiveMonitorEngine, "_us_has_today_quote", return_value=True), \
             patch.object(LiveMonitorEngine, "_us_in_session", return_value=True):
            self._run(eng, cache, fit=0.5)
        assert "intraday_carry" not in cache["600000"]

    def test_non_window_us_closed_writes_carry(self):
        # 美股隔夜盘已收盘(北京白天,非盘中)→ 正常写今晨快照
        eng = LiveMonitorEngine()
        cache = _cache()
        with patch("core.engine.monitor.today_bjt", return_value=date(2026, 5, 25)), \
             patch.object(LiveMonitorEngine, "_is_overnight_carry_window", return_value=False), \
             patch.object(LiveMonitorEngine, "_us_has_today_quote", return_value=True), \
             patch.object(LiveMonitorEngine, "_us_in_session", return_value=False):
            self._run(eng, cache, fit=0.5)
        assert cache["600000"]["intraday_carry"]["date"] == "20260525"

    def test_window_freezes_to_carry(self):
        # 冻结窗口 + 今晨快照存在 → est_rate 冻结回快照,无视 live 新盘(fit=9.9)
        eng = LiveMonitorEngine()
        cache = _cache()
        cache["600000"]["intraday_carry"] = {
            "date": "20260525", "est_rate": 0.5, "est_rate_raw": 0.5, "error_offset": 0.0,
            "est_source": "拟合(海外)", "display_source": "拟合(海外)",
            "est_time": "2026-05-25 04:00", "effective_date": "20260522",
            "display_policy_version": _DISPLAY_POLICY_VERSION,
            "band": None, "band_src": None, "band_n": 0,
            "est_rate_low": None, "est_rate_high": None, "fx_pp": 0.0, "fx_pair": None,
            "confidence": "medium", "confidence_reason": "海外今晨估值", "anomaly": False,
            "candidates": [{"method": "fit", "rate": 0.5, "error_recent": None}],
        }
        with patch("core.engine.monitor.today_bjt", return_value=date(2026, 5, 25)), \
             patch.object(LiveMonitorEngine, "_is_overnight_carry_window", return_value=True):
            vr = self._run(eng, cache, fit=9.9)
        assert vr.est_rate == 0.5                 # 冻结回今晨,而非 live 新盘 9.9
        assert vr.is_today_real is True           # 仍计入当日收益
        assert vr.est_source == "拟合(海外)"
        assert vr.est_time == "2026-05-25 04:00"
        assert vr.effective_date == "20260522"

    def test_window_no_carry_degrades_to_live(self):
        # 冻结窗口但无今晨快照(盘后冷启动)→ 降级 live,不崩、窗口内不写快照
        eng = LiveMonitorEngine()
        cache = _cache()
        with patch("core.engine.monitor.today_bjt", return_value=date(2026, 5, 25)), \
             patch.object(LiveMonitorEngine, "_is_overnight_carry_window", return_value=True):
            vr = self._run(eng, cache, fit=9.9)
        assert vr.est_rate == 9.9
        assert vr.is_today_real is True
        assert "intraday_carry" not in cache["600000"]

    def test_window_stale_carry_ignored(self):
        # 隔日 stale 快照(date != 今日)→ 不采用,降级 live
        eng = LiveMonitorEngine()
        cache = _cache()
        cache["600000"]["intraday_carry"] = {"date": "20200101", "est_rate": 0.5}
        with patch("core.engine.monitor.today_bjt", return_value=date(2026, 5, 25)), \
             patch.object(LiveMonitorEngine, "_is_overnight_carry_window", return_value=True):
            vr = self._run(eng, cache, fit=9.9)
        assert vr.est_rate == 9.9

    def test_roundtrip_write_then_freeze(self):
        # 端到端:run1 非窗口写快照(0.5)→ run2 窗口冻结,即便 live 变 9.9 仍显 0.5
        eng = LiveMonitorEngine()
        cache = _cache()
        with patch("core.engine.monitor.today_bjt", return_value=date(2026, 5, 25)):
            with patch.object(LiveMonitorEngine, "_is_overnight_carry_window", return_value=False):
                self._run(eng, cache, fit=0.5)
            with patch.object(LiveMonitorEngine, "_is_overnight_carry_window", return_value=True):
                vr2 = self._run(eng, cache, fit=9.9)
        assert vr2.est_rate == 0.5
        assert vr2.est_source.startswith("拟合")


class TestAnchorDayContextConsistencyV1814:
    """v1.8.14:calc_fit_rate / fit_effective_pair / calc_fx_adjustment 的日期资格
    收敛到 _anchor_day_context 单一真源后,三函数对同一输入的"资格"结论必须一致:
    fit 为 None ⟺ pair 为 ("","");FX 只在「资格成立 + 真外盘锚」时非零。
    用例矩阵覆盖 BOND / 域内(<、==)/ 真外盘 usIXIC(==、>)/ CN-listed 海外 ETF
    sh513100 / 缺报价 / 缺 algo_id(统一 .get 语义)。"""

    FX = {"USDCNH": {"ts": time.time(), "change_pct": 0.30}}

    @staticmethod
    def _trio(strat, nav_date, prices, fx=None):
        fit = candidates.calc_fit_rate(strat, nav_date, prices)
        pair = candidates.fit_effective_pair(strat, nav_date, prices, is_overseas=True)
        day = (prices.get(strat.get("anchor")) or {}).get("date") or "20260702"
        with fx_at_session(fx or {}, day) as aligned_fx:
            fx_adj = candidates.calc_fx_adjustment(strat, nav_date, prices, aligned_fx)
        return fit, pair, fx_adj

    def test_bond_all_ineligible(self):
        strat = {"algo_id": "BOND", "anchor": "sh000300"}
        prices = {"sh000300": {"date": "20260703", "change_pct": 1.0}}
        fit, pair, fx_adj = self._trio(strat, "20260702", prices, self.FX)
        assert fit is None and pair == ("", "") and fx_adj == (0.0, None)

    def test_domestic_eligible_no_fx(self):
        strat = {"algo_id": "INDEX", "anchor": "sh000300"}
        prices = {"sh000300": {"date": "20260703", "change_pct": 1.2}}
        fit, pair, fx_adj = self._trio(strat, "20260702", prices, self.FX)
        assert fit == 1.2
        assert pair == ("20260703", "20260703")
        assert fx_adj == (0.0, None)  # 域内锚不叠 FX

    def test_domestic_same_day_ineligible(self):
        strat = {"algo_id": "INDEX", "anchor": "sh000300"}
        prices = {"sh000300": {"date": "20260703", "change_pct": 1.2}}
        fit, pair, fx_adj = self._trio(strat, "20260703", prices, self.FX)
        assert fit is None and pair == ("", "") and fx_adj == (0.0, None)

    def test_true_overseas_same_day_eligible_with_fx_and_shift(self):
        strat = {"algo_id": "INDEX", "anchor": "usIXIC"}
        prices = {"usIXIC": {"date": "20260702", "change_pct": -0.8}}
        fit, pair, fx_adj = self._trio(strat, "20260702", prices, self.FX)
        assert fit == -0.8
        # 真外盘默认 same-day：session 直接归属同日官净。
        assert pair == ("20260702", "20260702")
        assert fx_adj == (0.30, "USDCNH")

    def test_true_overseas_nav_ahead_ineligible(self):
        strat = {"algo_id": "INDEX", "anchor": "usIXIC"}
        prices = {"usIXIC": {"date": "20260702", "change_pct": -0.8}}
        fit, pair, fx_adj = self._trio(strat, "20260703", prices, self.FX)
        assert fit is None and pair == ("", "") and fx_adj == (0.0, None)

    def test_cn_listed_overseas_etf_no_shift_no_fx(self):
        strat = {"algo_id": "INDEX", "anchor": "sh513100"}
        prices = {"sh513100": {"date": "20260703", "change_pct": 0.6}}
        fit, pair, fx_adj = self._trio(strat, "20260703", prices, self.FX)
        assert fit == 0.6
        # CN-listed ETF 属海外集(nav_date <= p_date 资格)但不在 _ANCHOR_CURRENCY:不 shift、不 FX
        assert pair == ("20260703", "20260703")
        assert fx_adj == (0.0, None)

    def test_missing_quote_all_ineligible(self):
        strat = {"algo_id": "INDEX", "anchor": "sh000300"}
        fit, pair, fx_adj = self._trio(strat, "20260702", {}, self.FX)
        assert fit is None and pair == ("", "") and fx_adj == (0.0, None)

    def test_missing_algo_id_treated_as_non_bond(self):
        # v1.8.14 统一 .get:缺 algo_id 不再 KeyError(原 calc_fit_rate 硬取),按非 BOND 处理
        strat = {"anchor": "sh000300"}
        prices = {"sh000300": {"date": "20260703", "change_pct": 1.2}}
        fit, pair, fx_adj = self._trio(strat, "20260702", prices, self.FX)
        assert fit == 1.2 and pair == ("20260703", "20260703") and fx_adj == (0.0, None)


@pytest.mark.parametrize("hour,minute,live", [(12, 59, True), (13, 0, False), (13, 30, False)])
def test_early_close_matches_inflight_clock(hour, minute, live):
    assert LiveMonitorEngine._us_in_session(datetime(2026, 12, 24, hour, minute)) is live
