'v0.5.55 估值可信度 + 待结算详情字段回归。'
from datetime import timedelta

from core.engine.monitor import LiveMonitorEngine, PENDING_SELL_MAX_RETRY
from tests.store_helpers import FakeStore
from core.money import D
from core.timeutil import today_bjt
from core.valuation.anchor_adapt import VERIFYING_SAMPLE_FLOOR
from core.valuation.constants import _BAND_MAX_PP, _BAND_MIN_SAMPLES


class TestConfidenceClassification:
    """_classify_confidence 短路顺序与各分支阈值。"""

    def test_empty_source_is_low(self):
        # est_source == "" 表示走了 act["rate"] 兜底,前端必须能看到"沿用昨日"提示
        level, reason = LiveMonitorEngine._classify_confidence("", None)
        assert level == "low"
        assert "估值源缺失" in reason

    def test_pure_fit_with_high_mae_is_low(self):
        # 纯"拟合"路径(QDII GSZ 停更场景)+ fit_mae >= 0.5 → low
        level, reason = LiveMonitorEngine._classify_confidence("拟合", {"fit_mae": 0.6})
        assert level == "low"
        assert "MAE=0.60" in reason

    def test_mixed_with_high_mae_stays_medium(self):
        # 混合路径 GSZ 主导,fit_mae 大不该单独降级 — 否则海外混合都被打成 low
        level, _ = LiveMonitorEngine._classify_confidence("混合(海外)", {"fit_mae": 0.8})
        assert level == "medium"

    def test_official_source_is_high(self):
        # 真"官方"路径:_resolve_official_rate 返回 → is_official_published=True
        level, reason = LiveMonitorEngine._classify_confidence(
            "官方", {"fit_mae": 0.4}, is_official_published=True
        )
        assert level == "high"
        assert "官方已公布" in reason

    def test_official_fallback_is_low(self):
        # P2 修正:_resolve_estimated_rate 末尾兜底也返回 "官方",但实际是 echo 昨日 act.rate;
        # is_official_published 默认 False,confidence 必须是 low 而不是 high
        level, reason = LiveMonitorEngine._classify_confidence("官方", {"fit_mae": 0.4})
        assert level == "low"
        assert "沿用昨日" in reason

    def test_official_published_overrides_bad_model_quality(self):
        # codex P2 第二轮:今日官方净值已发布时展示值来自官方,与模型质量无关 →
        # 即便中选源残差 / 拟合 MAE 都很差也必须保持 high。
        level, reason = LiveMonitorEngine._classify_confidence(
            "官方", {"fit_mae": 3.0}, is_official_published=True, selected_residual_mae=2.0,
        )
        assert level == "high"
        assert "官方已公布" in reason

    def test_bond_average_is_medium(self):
        level, reason = LiveMonitorEngine._classify_confidence("均值", None)
        assert level == "medium"
        assert "债券" in reason

    def test_realtime_no_dev_is_medium(self):
        # 纯实时 GSZ,无 fit 历史 → medium 且 reason 含 est_source
        level, reason = LiveMonitorEngine._classify_confidence("实时", None)
        assert level == "medium"
        assert "实时" in reason

    def test_error_driven_selected_residual_can_mark_realtime_low(self):
        # round-9:anomaly 拆义后,实时/混合 winner 仍须由共同窗校正后残差质量兜底。
        level, reason = LiveMonitorEngine._classify_confidence(
            "实时", {"fit_mae": 3.0}, selected_residual_mae=0.6,
        )
        assert level == "low"
        assert "中选源校正后 MAE=0.60pp" in reason

    def test_error_driven_selected_residual_below_threshold_stays_medium(self):
        level, _reason = LiveMonitorEngine._classify_confidence(
            "混合", {"fit_mae": 3.0}, selected_residual_mae=0.49,
        )
        assert level == "medium"


class TestColdStartGuard:
    """v1.7.5 #9 _apply_cold_start_guard:盘后实测样本 < VERIFYING_SAMPLE_FLOOR(=5)时
    confidence 降一档 + band 放宽 + reason 标「验证中」;>= floor 原样直通。只降不升。"""

    def test_floor_matches_band_min_samples(self):
        # ★ 口径钉死:冷启动门槛 = band 走实测 std 门槛 = adapt_status verifying 门槛,三处同为 5。
        #   任一漂移会让 confidence 降档 / band 放宽 / verifying 徽章三者口径脱节。
        assert VERIFYING_SAMPLE_FLOOR == _BAND_MIN_SAMPLES

    def test_high_downgraded_to_medium(self):
        conf, reason, band = LiveMonitorEngine._apply_cold_start_guard("high", "在线估值(实时)", 0.20, 0)
        assert conf == "medium"
        assert "验证中" in reason and "0/5" in reason

    def test_medium_downgraded_to_low(self):
        conf, _, _ = LiveMonitorEngine._apply_cold_start_guard("medium", "r", 0.20, 3)
        assert conf == "low"

    def test_low_stays_low(self):
        # 已是最低档,不能再降(避免产出非法档位);但 reason 仍标注样本不足
        conf, reason, _ = LiveMonitorEngine._apply_cold_start_guard("low", "r", 0.20, 1)
        assert conf == "low"
        assert "1/5" in reason

    def test_band_inflated_by_factor(self):
        _, _, band = LiveMonitorEngine._apply_cold_start_guard("high", "r", 0.20, 2)
        assert band == 0.3  # 0.20 × 1.5

    def test_band_clamped_to_max(self):
        # 1.20 × 1.5 = 1.80 → clamp 到 _BAND_MAX_PP=1.50
        _, _, band = LiveMonitorEngine._apply_cold_start_guard("high", "r", 1.20, 2)
        assert band == _BAND_MAX_PP

    def test_band_none_untouched(self):
        _, _, band = LiveMonitorEngine._apply_cold_start_guard("high", "r", None, 0)
        assert band is None

    def test_at_floor_passthrough(self):
        # n == 5 即样本充足:confidence/reason/band 原样返回(不降档/不放宽/不加文案)
        out = LiveMonitorEngine._apply_cold_start_guard("high", "原文案", 0.20, 5)
        assert out == ("high", "原文案", 0.20)

    def test_above_floor_passthrough(self):
        out = LiveMonitorEngine._apply_cold_start_guard("medium", "原文案", 0.20, 9)
        assert out == ("medium", "原文案", 0.20)

    def test_empty_reason_only_note(self):
        # reason 为空时不留前导分号
        _, reason, _ = LiveMonitorEngine._apply_cold_start_guard("high", "", 0.20, 0)
        assert reason.startswith("盘后实测仅 0/5")


class TestPendingDetail:
    """_build_pending_detail 4 种状态文案 + 数值字段。"""

    @staticmethod
    def _act(date_str):
        return {"date": date_str, "base_nav": D("1.0"), "nav": D("1.05"), "rate": 0.5}

    def test_no_pending_returns_empty(self):
        item = {"code": "X", "name": "无挂单"}
        assert LiveMonitorEngine._build_pending_detail(item, self._act("2026-05-09")) == []

    def test_today_pending_waiting_post_market(self):
        # sell_date == today_bjt → "今日刚提交,等待盘后净值"
        today_str = str(today_bjt())
        item = {
            "code": "X", "name": "今卖",
            "pending_sells": [{"sell_date": today_str, "sell_shares": "10", "old_cost": "1.0"}],
        }
        out = LiveMonitorEngine._build_pending_detail(item, self._act("2026-05-08"))
        assert len(out) == 1
        assert "今日刚提交" in out[0]["reason"]
        assert out[0]["sell_shares"] == 10.0
        assert out[0]["pending_days"] == 0
        assert out[0]["retry_count"] is None  # 未异常时不显示

    def test_past_pending_waiting_nav(self):
        # sell_date < today_bjt, nav_date < sell_date → "等待 X 净值发布"
        sell_d = today_bjt() - timedelta(days=1)
        item = {
            "code": "X", "name": "等净值",
            "pending_sells": [{"sell_date": str(sell_d), "sell_shares": "10", "old_cost": "1.0"}],
        }
        nav_old = (sell_d - timedelta(days=1)).isoformat()
        out = LiveMonitorEngine._build_pending_detail(item, self._act(nav_old))
        assert "等待" in out[0]["reason"]
        assert "净值发布" in out[0]["reason"]
        assert out[0]["pending_days"] == 1

    def test_long_pending_flagged_as_anomaly(self):
        # 已挂 > 7 天且 nav_date 已追上 → "已挂 N 天未结算,可能净值缺失"
        sell_d = today_bjt() - timedelta(days=10)
        item = {
            "code": "X", "name": "僵尸挂单",
            "pending_sells": [{"sell_date": str(sell_d), "sell_shares": "10", "old_cost": "1.0"}],
        }
        # nav_date 比 sell_date 新,正常应该结算了 → 走 "已挂 N 天" 分支
        out = LiveMonitorEngine._build_pending_detail(item, self._act(str(today_bjt())))
        assert "10 天未结算" in out[0]["reason"]

    def test_retry_error_carries_last_error(self):
        # retry_count > 0 且 last_error 存在 → "结算异常重试 N/MAX:错误"
        item = {
            "code": "X", "name": "异常",
            "pending_sells": [{
                "sell_date": "2026-04-01", "sell_shares": "BAD", "old_cost": "1.0",
                "retry_count": 3, "last_error": "InvalidOperation: 严格解析失败",
            }],
        }
        out = LiveMonitorEngine._build_pending_detail(item, self._act("2026-05-09"))
        assert f"3/{PENDING_SELL_MAX_RETRY}" in out[0]["reason"]
        assert "InvalidOperation" in out[0]["reason"]
        assert out[0]["retry_count"] == 3
        assert out[0]["sell_shares"] is None  # "BAD" → float 失败 → None

    def test_non_dict_pending_reports_data_error(self):
        # _settle_pending_sells 会归档非 dict 条目,这里独立锁住:
        # 若由于竞态在归档前被读到,前端能看到"条目数据异常"提示
        item = {"code": "X", "name": "脏数据", "pending_sells": ["我是字符串"]}
        out = LiveMonitorEngine._build_pending_detail(item, self._act("2026-05-09"))
        assert "数据异常" in out[0]["reason"]
        assert out[0]["sell_date"] is None

    def test_legacy_pending_sell_dict_picked_up(self):
        # 旧 schema:item.pending_sell 是单 dict,_build_pending_detail 同 _settle 逻辑
        # 兼容这条也要算进 detail 列表
        today_str = str(today_bjt())
        item = {
            "code": "X", "name": "旧 schema",
            "pending_sell": {"sell_date": today_str, "sell_shares": "5", "old_cost": "1.0"},
        }
        out = LiveMonitorEngine._build_pending_detail(item, self._act("2026-05-09"))
        assert len(out) == 1
        assert out[0]["sell_shares"] == 5.0

    def test_try_settle_clears_legacy_after_migration(self, monkeypatch):
        # codex P2 第三轮根因测试:_try_settle_pending merge 路径必须清掉 in-memory
        # 残留的 legacy pending_sell。否则 _settle_pending_sells 在 fresh 里把 legacy
        # 迁移到 pending_sells 后,merge 只同步 pending_sells 而 in-memory legacy 不删 →
        # _build_pending_detail 同时读两者就双计同一笔。
        sell_date_far = "2099-12-31"  # 远未来,settle 必走 remaining 分支
        legacy_entry = {"sell_date": sell_date_far, "sell_shares": "5", "old_cost": "1.0"}
        item = {"code": "C9", "name": "merge 测试", "pending_sell": dict(legacy_entry)}
        fund_list = [item]
        store = FakeStore()                                       # T57:结算读写走 store
        monkeypatch.setattr(store, "load_funds",
                            lambda: [{"code": "C9", "name": "merge 测试", "pending_sell": dict(legacy_entry)}])
        monkeypatch.setattr(store, "save_funds", lambda fl: None)
        cache = {"C9": {"actual": {"date": "2099-12-30", "base_nav": D("1.0"), "nav": D("1.0"), "rate": 0.0}}}

        engine = LiveMonitorEngine()
        engine._try_settle_pending(fund_list, cache, store=store)

        assert "pending_sell" not in item, f"legacy 字段残留会导致下游双计: {item}"
        assert item.get("pending_sells") and len(item["pending_sells"]) == 1

    def test_legacy_and_new_coexist_no_double_count(self):
        # codex P2 第三轮:_try_settle_pending merge 路径修复前,in-memory item 可能
        # 同时残留 pending_sell(legacy)和 pending_sells(fresh 迁移结果),指向同一单。
        # _build_pending_detail 必须只算一次,不能让前端看到 "待结算 2" 假象。
        # 防御层:pending_sells 非空时 legacy 被忽略。
        today_str = str(today_bjt())
        sell_entry = {"sell_date": today_str, "sell_shares": "5", "old_cost": "1.0"}
        item = {
            "code": "X", "name": "merge 残留",
            "pending_sell": sell_entry,
            "pending_sells": [sell_entry],
        }
        out = LiveMonitorEngine._build_pending_detail(item, self._act("2026-05-09"))
        assert len(out) == 1, f"应只算一笔,实际 {len(out)} 笔: {out}"

    def test_retry_count_corrupt_does_not_crash(self):
        # retry_count 是 "bad" 的脏数据(v0.5.54 已防 settle 路径,这里防 detail 路径)
        item = {
            "code": "X", "name": "脏 retry",
            "pending_sells": [{
                "sell_date": "2026-04-01", "sell_shares": "10", "old_cost": "1.0",
                "retry_count": "bad",
            }],
        }
        out = LiveMonitorEngine._build_pending_detail(item, self._act("2026-05-09"))
        # 脏 retry 当 0 → 不显示 retry_count,reason 走"等待"分支(无 last_error)
        assert out[0]["retry_count"] is None

    def test_waiting_nav_date_iso_format(self):
        # waiting_nav_date 必须返回 ISO YYYY-MM-DD,前端不需要再格式化
        today_str = str(today_bjt())
        item = {
            "code": "X", "name": "格式",
            "pending_sells": [{"sell_date": today_str, "sell_shares": "1", "old_cost": "1.0"}],
        }
        out = LiveMonitorEngine._build_pending_detail(item, self._act("2026-05-08"))
        assert out[0]["waiting_nav_date"] == "2026-05-08"
