"""v1.10.20 T77:pending 槽重写时影子快照「算不出不洗掉」(estimate_one 级,镜像 test_nav_day_mode_wiring harness)。

背景:2026-09-04 起 017730(sh513100 代理锚)的 usNDX 影子样本停更 —— 主 fit 不需 FX、槽每轮照常重写,
而 `_shadow_snapshot` 的 us 候选在 FX 不新鲜的轮次(04:02 / 05:02 cron、07:4x 页面刷新)返 {},旧写法
`shadow_out` 空即整键省略,21:35 已入槽的影子被洗掉;白天切 carry 后旧槽不再重写补不回,配对时无 shadow。

锁六件事:
① FX 不可得的重写轮:同 key 旧槽 shadow 逐 key 沿用(槽本身确实重写了,主候选取新值);
② v1.8.16 写入闸拦下的重写轮(us 候选报价还是上一场 session)同样沿用;
③ 部分候选算得出:算得出的取新值、算不出的沿用旧值(whole-or-prev 兜不到这一层);
④ 新值可得时覆盖旧值(不把「保留」做成「冻结」);
⑤ 旧槽 shadow 脏值(串 / bool / 非有限 / 非串 key)不沿用;首轮无旧槽行为不变(无 shadow 键);
⑥ 影子总开关 FC_SHADOW_ANCHORS=0 时不沿用(与 model_shadow「关停即熄火」同款,Review R1 P3-1)。
"""
import time

import pytest

from core.engine.monitor import LiveMonitorEngine
from tests.valuation_fixtures import fx_at_session

FX = {"USDCNH": {"ts": time.time(), "change_pct": 0.2}}
# 016452 在 nav_alignment 显式表里为 same_day:usIXIC session 20260508 → 槽 20260508,与域内主锚
# sh513100 的 A 股日槽 key 对齐(2026-05-07 周四 / 05-08 周五均为 A 股交易日)。
CODE = "016452"


def _cache(anchor="sh513100", act_date="2026-05-07"):
    return {CODE: {
        "strategy": {"algo_id": "INDEX", "anchor": anchor, "desc": "纳指跟踪"},
        "actual": {"rate": 0.0, "nav": 1.5, "base_nav": 1.5, "date": act_date},
        "deviation": {"fit_mae": 0.2},
    }}


def _run(eng, cache, prices, *, fx="aligned", session="20260508"):
    """fx="aligned" → 与 session 同日的新鲜汇率;fx=None → 本轮无 FX(抓取失败 / 不新鲜被抓取层丢弃)。"""
    kw = dict(bond_avg={}, max_price_date="20260508", is_overseas_keys=set(), has_position=True)
    if fx == "aligned":
        with fx_at_session(FX, session) as aligned_fx:
            return eng.estimate_one(CODE, "测试纳斯达克100", cache, prices=prices, fx_rates=aligned_fx, **kw)
    return eng.estimate_one(CODE, "测试纳斯达克100", cache, prices=prices, fx_rates=fx, **kw)


def _engine(cands=("usIXIC",)):
    eng = LiveMonitorEngine()
    eng._cycle_shadow_map = {CODE: list(cands)}
    return eng


def _slot(cache):
    return cache[CODE]["pending_estimates"]["20260508"]


def _seed(cache, eng=None, sh_pct=0.6):
    """首轮:FX 新鲜 + session 对齐 → 影子 usIXIC = -0.5 + 0.2 入槽。返回 engine 供后续轮复用。"""
    eng = eng or _engine()
    _run(eng, cache, {
        "sh513100": {"date": "20260508", "change_pct": sh_pct},
        "usIXIC": {"date": "20260508", "change_pct": -0.5},
    })
    assert _slot(cache)["shadow"]["usIXIC"] == pytest.approx(-0.3)
    return eng


class TestPreserveOnTransientMiss:
    def test_fx_unavailable_round_keeps_previous_shadow(self):
        # ① 第二轮 FX 缺席:us 候选 would-be 算不出(_shadow_snapshot 返 {}),主锚 sh513100 不需 FX 照常
        #   重写槽(fit 0.6 → 0.7 证明槽真的重写了),旧 usIXIC 影子沿用而非整键洗掉。
        cache = _cache()
        eng = _seed(cache)
        _run(eng, cache, {
            "sh513100": {"date": "20260508", "change_pct": 0.7},
            "usIXIC": {"date": "20260508", "change_pct": -0.4},
        }, fx=None)
        slot = _slot(cache)
        assert slot["candidates"]["fit"] == pytest.approx(0.7)
        assert slot["shadow"] == {"usIXIC": pytest.approx(-0.3)}

    def test_write_gate_blocked_round_keeps_previous_shadow(self):
        # ② 第二轮 usIXIC 报价还停在上一场 session(20260507 → 归 0507 官净,v1.8.16 闸拦下),
        #   本轮不写错日值,但也不洗掉 0508 槽里已验证过的同日快照。
        cache = _cache()
        eng = _seed(cache)
        _run(eng, cache, {
            "sh513100": {"date": "20260508", "change_pct": 0.7},
            "usIXIC": {"date": "20260507", "change_pct": -0.9},
        }, session="20260507")
        slot = _slot(cache)
        assert slot["candidates"]["fit"] == pytest.approx(0.7)
        assert slot["shadow"] == {"usIXIC": pytest.approx(-0.3)}

    def test_partial_miss_fills_only_missing_candidate(self):
        # ③ 候选 {usIXIC, sz399987}:第二轮 FX 缺席 → 域内 sz399987 取新值 1.3,usIXIC 沿用旧值。
        cache = _cache()
        eng = _engine(("usIXIC", "sz399987"))
        _run(eng, cache, {
            "sh513100": {"date": "20260508", "change_pct": 0.6},
            "usIXIC": {"date": "20260508", "change_pct": -0.5},
            "sz399987": {"date": "20260508", "change_pct": 1.1},
        })
        assert _slot(cache)["shadow"] == {"usIXIC": pytest.approx(-0.3), "sz399987": pytest.approx(1.1)}
        _run(eng, cache, {
            "sh513100": {"date": "20260508", "change_pct": 0.7},
            "usIXIC": {"date": "20260508", "change_pct": -0.4},
            "sz399987": {"date": "20260508", "change_pct": 1.3},
        }, fx=None)
        assert _slot(cache)["shadow"] == {"usIXIC": pytest.approx(-0.3), "sz399987": pytest.approx(1.3)}

    def test_fresh_value_overrides_previous(self):
        # ④ 第二轮 FX 新鲜 + session 对齐:新 would-be(-0.4 + 0.2)覆盖旧值,「保留」不是「冻结」。
        cache = _cache()
        eng = _seed(cache)
        _run(eng, cache, {
            "sh513100": {"date": "20260508", "change_pct": 0.7},
            "usIXIC": {"date": "20260508", "change_pct": -0.4},
        })
        assert _slot(cache)["shadow"] == {"usIXIC": pytest.approx(-0.2)}


class TestNoBogusPreserve:
    def test_dirty_previous_shadow_not_carried(self):
        # ⑤ 旧槽 shadow 脏值:串 / bool / inf / 非串 key 一律不沿用;全脏 → 本轮无 shadow 键(与首轮一致)。
        cache = _cache()
        eng = _seed(cache)
        _slot(cache)["shadow"] = {"usIXIC": "0.5", "sz399987": True, "sz399988": float("inf"), 7: 0.1}
        _run(eng, cache, {
            "sh513100": {"date": "20260508", "change_pct": 0.7},
            "usIXIC": {"date": "20260508", "change_pct": -0.4},
        }, fx=None)
        assert "shadow" not in _slot(cache)

    def test_first_round_without_previous_slot_unchanged(self):
        # 首轮 FX 缺席、无旧槽:行为与 v1.8.16 一致 —— 无 shadow 键,不凭空造值。
        cache = _cache()
        _run(_engine(), cache, {
            "sh513100": {"date": "20260508", "change_pct": 0.6},
            "usIXIC": {"date": "20260508", "change_pct": -0.5},
        }, fx=None)
        assert "shadow" not in _slot(cache)

    def test_shadow_switch_off_does_not_carry(self, monkeypatch):
        # ⑥ 关停后槽重写自然洗键(存量槽另由配对侧剥键兜底),不把关停前的影子继续带着走。
        #   按 prod 形态模拟:关停时 _collect_needed_qt_codes 每轮把 _cycle_shadow_map 置 {}
        #   (test_shadow_anchor::test_flag_off_returns_empty 锁住),FX 保持新鲜 —— 本轮 shadow_out 为空
        #   只因无候选,断言只能靠 shadow_enabled 闸通过(Review R2 P3-A:不借 fx=None 混过)。
        cache = _cache()
        eng = _seed(cache)
        monkeypatch.setenv("FC_SHADOW_ANCHORS", "0")
        eng._cycle_shadow_map = {}
        _run(eng, cache, {
            "sh513100": {"date": "20260508", "change_pct": 0.7},
            "usIXIC": {"date": "20260508", "change_pct": -0.4},
        })
        assert "shadow" not in _slot(cache)
        assert _slot(cache)["candidates"]["fit"] == pytest.approx(0.7)

    def test_previous_slot_non_dict_shadow_ignored(self):
        # 旧槽 shadow 非 dict(脏 cache):按无旧值处理,不抛。
        cache = _cache()
        eng = _seed(cache)
        _slot(cache)["shadow"] = ["usIXIC"]
        _run(eng, cache, {
            "sh513100": {"date": "20260508", "change_pct": 0.7},
            "usIXIC": {"date": "20260508", "change_pct": -0.4},
        }, fx=None)
        assert "shadow" not in _slot(cache)
