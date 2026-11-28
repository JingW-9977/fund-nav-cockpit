"""V5.19 Decision Layer 算法回归:region / anomaly / market_status / summary / contribution。

锁住的语义:
- 4 区域分类(A/HK/US/QDII)按 _OVERSEAS_NAME_KEYS 子集划分
- anomaly 阈值 1.5pp,官方/空仓/无 actual.rate 不参与
- market_status 5 档边界(±0.1, ±0.5)
- compute_summary 数学不变量:Σ row.daily_est_pnl ≡ summary.total_est_pnl
- decorate_contribution:total≈0 时全部 None;否则 Σ contribution ≈ 1
"""
from decimal import Decimal

from core.engine.monitor import LiveMonitorEngine

D = Decimal


class TestClassifyRegion:
    def test_a_share_default(self):
        assert LiveMonitorEngine._classify_region("华安创业板50指数A") == "A"
        assert LiveMonitorEngine._classify_region("中证500ETF联接") == "A"

    def test_hk_keywords(self):
        assert LiveMonitorEngine._classify_region("华夏恒生科技ETF") == "HK"
        assert LiveMonitorEngine._classify_region("易方达港股通A") == "HK"
        assert LiveMonitorEngine._classify_region("某H股精选") == "HK"

    def test_us_keywords(self):
        assert LiveMonitorEngine._classify_region("华夏纳斯达克100ETF") == "US"
        assert LiveMonitorEngine._classify_region("博时标普500ETF") == "US"
        assert LiveMonitorEngine._classify_region("某美股精选") == "US"

    def test_qdii_other_overseas(self):
        # 这些关键词都在 _OVERSEAS_NAME_KEYS 里,严格子集判定通过
        assert LiveMonitorEngine._classify_region("华夏野村日本") == "QDII"
        assert LiveMonitorEngine._classify_region("国泰原油基金") == "QDII"
        assert LiveMonitorEngine._classify_region("华安欧洲精选") == "QDII"
        assert LiveMonitorEngine._classify_region("XX QDII全球") == "QDII"

    def test_nikkei_and_asian_overseas_keys(self):
        # v1.9.6 P3(外部 review,原 test_known_gap_nikkei_alone 缺口关闭):_OVERSEAS_NAME_KEYS
        # 补 日经/东证/越南/印度/韩国,纯「日经」名不再落 A 桶。五词均为白天市场(亚洲时段),
        # 只进 OVERSEAS、不进 _OVERNIGHT_NAME_KEYS(隔夜 echo 判定不变),归 QDII。
        assert LiveMonitorEngine._classify_region("华安日经225ETF") == "QDII"
        assert LiveMonitorEngine._classify_region("XX东证指数基金") == "QDII"
        assert LiveMonitorEngine._classify_region("天弘越南市场") == "QDII"
        assert LiveMonitorEngine._classify_region("工银印度基金") == "QDII"
        assert LiveMonitorEngine._classify_region("华泰柏瑞韩国精选") == "QDII"
        # codex R3-#5:裸「东证」撞境内券商资管品牌 —— 已收紧「东证指数」,东证融汇系归 A
        assert LiveMonitorEngine._classify_region("东证融汇成长优选混合A") == "A"

    def test_empty_name(self):
        assert LiveMonitorEngine._classify_region("") == "A"
        assert LiveMonitorEngine._classify_region(None) == "A"

    def test_hk_takes_priority_over_qdii(self):
        # 名字同时含 港 + 全球(理论冲突场景)→ HK 优先(严格子集顺序判定)
        assert LiveMonitorEngine._classify_region("华夏港股全球精选") == "HK"


class TestAnomalyFlag:
    def _act(self, rate):
        return {"rate": rate}

    def test_within_threshold(self):
        # |0.5 - 0.3| = 0.2 < 1.5
        assert LiveMonitorEngine._anomaly_flag(0.5, self._act(0.3), "实时", D("100")) is False

    def test_exceeds_threshold(self):
        # |2.0 - 0.3| = 1.7 > 1.5
        assert LiveMonitorEngine._anomaly_flag(2.0, self._act(0.3), "实时", D("100")) is True

    def test_at_threshold_not_anomaly(self):
        # |1.8 - 0.3| = 1.5,不严格大于,不算异常
        assert LiveMonitorEngine._anomaly_flag(1.8, self._act(0.3), "实时", D("100")) is False

    def test_official_skip(self):
        # 官方 == act.rate by definition,不可能异常,直接跳过
        assert LiveMonitorEngine._anomaly_flag(99.0, self._act(0.0), "官方", D("100")) is False

    def test_empty_source_skip(self):
        # 海外节假日 GSZ 过期,est_source="" 时 est_rate 是 0 占位,不参与
        assert LiveMonitorEngine._anomaly_flag(0.0, self._act(2.0), "", D("100")) is False

    def test_zero_shares_skip(self):
        assert LiveMonitorEngine._anomaly_flag(5.0, self._act(0.0), "实时", D("0")) is False

    def test_act_rate_none(self):
        # 净值接口刚启动还没拿到 actual,跳过判定
        assert LiveMonitorEngine._anomaly_flag(2.0, {"rate": None}, "实时", D("100")) is False

    def test_act_none(self):
        assert LiveMonitorEngine._anomaly_flag(2.0, None, "实时", D("100")) is False


class TestMarketStatus:
    def test_strong(self):
        assert LiveMonitorEngine._market_status(0.5) == "strong"
        assert LiveMonitorEngine._market_status(1.2) == "strong"

    def test_mild_up(self):
        assert LiveMonitorEngine._market_status(0.1) == "mild_up"
        assert LiveMonitorEngine._market_status(0.49) == "mild_up"

    def test_neutral(self):
        assert LiveMonitorEngine._market_status(0.0) == "neutral"
        assert LiveMonitorEngine._market_status(0.05) == "neutral"
        assert LiveMonitorEngine._market_status(-0.09) == "neutral"

    def test_mild_down(self):
        assert LiveMonitorEngine._market_status(-0.1) == "mild_down"
        assert LiveMonitorEngine._market_status(-0.49) == "mild_down"

    def test_weak(self):
        assert LiveMonitorEngine._market_status(-0.5) == "weak"
        assert LiveMonitorEngine._market_status(-2.0) == "weak"

    def test_garbage_falls_back_neutral(self):
        assert LiveMonitorEngine._market_status(None) == "neutral"
        assert LiveMonitorEngine._market_status("abc") == "neutral"


class TestComputeSummary:
    def _row(self, region, pnl, mv):
        return {"region": region, "daily_est_pnl": D(pnl), "market_val": D(mv)}

    def test_invariant_sum_equals_total(self):
        rows = [
            self._row("A", "100.5", "10000"),
            self._row("HK", "-30", "5000"),
            self._row("US", "20", "3000"),
        ]
        s = LiveMonitorEngine.compute_summary(rows)
        assert s["total_est_pnl"] == sum((r["daily_est_pnl"] for r in rows), D("0"))

    def test_dominant_a_share(self):
        rows = [
            self._row("A", "580", "100000"),
            self._row("HK", "-98", "20000"),
        ]
        s = LiveMonitorEngine.compute_summary(rows)
        assert s["dominant_factor"] == "A股"
        assert s["dominant_pnl"] == D("580")
        assert s["lagging_pnl"] == D("-98")

    def test_dominant_overseas(self):
        rows = [
            self._row("A", "10", "100000"),
            self._row("HK", "200", "20000"),
            self._row("US", "300", "30000"),
        ]
        s = LiveMonitorEngine.compute_summary(rows)
        assert s["dominant_factor"] == "海外"
        assert s["dominant_pnl"] == D("500")
        assert s["lagging_pnl"] == D("10")

    def test_market_status_field(self):
        # total_pnl=100, total_mv=10000 → rate = 1.0% → strong
        rows = [self._row("A", "100", "10000")]
        s = LiveMonitorEngine.compute_summary(rows)
        assert s["market_status"] == "strong"

    def test_empty_rows(self):
        s = LiveMonitorEngine.compute_summary([])
        assert s["total_est_pnl"] == D("0")
        assert s["total_est_rate"] == 0.0
        assert s["market_status"] == "neutral"

    def test_zero_market_val(self):
        # 全部空仓:total_market_val=0,rate 退化为 0
        rows = [{"region": "A", "daily_est_pnl": D("0"), "market_val": D("0")}]
        s = LiveMonitorEngine.compute_summary(rows)
        assert s["total_est_rate"] == 0.0


class TestDecorateContribution:
    def test_normal_distribution(self):
        rows = [
            {"daily_est_pnl": D("100")},
            {"daily_est_pnl": D("-30")},
            {"daily_est_pnl": D("30")},
        ]
        LiveMonitorEngine.decorate_contribution(rows, D("100"))
        assert rows[0]["contribution"] == 1.0
        assert rows[1]["contribution"] == -0.3
        assert rows[2]["contribution"] == 0.3
        # 不变量:Σ contribution ≈ 1
        assert abs(sum(r["contribution"] for r in rows) - 1.0) < 1e-9

    def test_zero_total_falls_back_none(self):
        rows = [{"daily_est_pnl": D("50")}, {"daily_est_pnl": D("-50")}]
        LiveMonitorEngine.decorate_contribution(rows, D("0"))
        assert rows[0]["contribution"] is None
        assert rows[1]["contribution"] is None

    def test_none_total_falls_back_none(self):
        rows = [{"daily_est_pnl": D("50")}]
        LiveMonitorEngine.decorate_contribution(rows, None)
        assert rows[0]["contribution"] is None


class TestDetectOverseasAnchorFirstV193:
    """v1.9.3 #6:海外判定 anchor 优先(us*/hk* ∈ _ANCHOR_CURRENCY 直接海外)、名称兜底。"""

    def test_us_anchor_without_keyword_name_is_overseas(self):
        # 「易方达美国500」无 _OVERSEAS_NAME_KEYS 词,旧纯名称口径漏判 → anchor 精确信号补上
        from core.valuation import regions
        strat = {"algo_id": "INDEX", "anchor": "usINX"}
        assert regions.detect_overseas({"name": "易方达美国500ETF"}, strat) is True
        strat_hk = {"algo_id": "INDEX", "anchor": "hkHSI"}
        assert regions.detect_overseas({"name": "工银H股指数"}, strat_hk) is True

    def test_cn_proxy_anchor_falls_back_to_name(self):
        # CN-listed ETF 代理锚(sh513100)不进 _ANCHOR_CURRENCY → 仍靠名称关键字
        from core.valuation import regions
        strat = {"algo_id": "INDEX", "anchor": "sh513100"}
        assert regions.detect_overseas({"name": "广发纳指100"}, strat) is True    # 名称命中「纳」
        assert regions.detect_overseas({"name": "某某科技先锋"}, strat) is False  # 双缺 → 域内

    def test_domestic_anchor_domestic_name_false(self):
        from core.valuation import regions
        strat = {"algo_id": "INDEX", "anchor": "sh000300"}
        assert regions.detect_overseas({"name": "华夏沪深300ETF联接"}, strat) is False

    def test_bond_always_false_even_with_us_anchor(self):
        from core.valuation import regions
        strat = {"algo_id": "BOND", "anchor": "usIXIC"}
        assert regions.detect_overseas({"name": "美元债QDII"}, strat) is False
