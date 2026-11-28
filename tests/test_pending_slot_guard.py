"""pending_estimates 同日槽的覆盖规则 单元测试。

历史:v1.9.13 #1 加过一道「盘后降级覆盖守门」——2026-07-21 fundgz 晚间整体 404,盘后轮次盘中估值
(gsz / hybrid)候选枯竭,只剩 fit 的轮次把白天的全候选槽覆盖掉,污染误差样本;守门在「境内 + 新候选
集合是旧槽的真子集 + 行情已定格」时保留旧槽。

v1.16.0:天天基金盘中估值此后再没恢复,gsz / hybrid 两个候选退役,基础候选只剩 fit。新版本自己写的槽只有
fit,「候选集合变小」不会再发生;但旧版本留在盘上的槽可能还带着退役候选,守门原样保留给它们(只按名字认,
不恢复退役候选的计算),保证升级前后对同一份旧状态的处理一致。现在的契约:
1. 同净值日的槽每轮按本轮估值覆盖取最新(境内、海外一样);
2. 旧版本留下、带着退役候选的境内槽:行情已定格(fit 与槽内快照同值)→ 保留旧槽,展示盖章与 `updated_at`
   同步不动;行情还在动 → 照常覆盖;海外不拦;
3. 其它净值日的槽不受影响,各等各的官方净值;
4. 脏 candidates(非 dict / 脏值)不得抛异常拖垮整轮,照常覆盖自愈;旧槽里不认识的键不参与判断;
5. 槽的 `updated_at`:写入即记北京时刻;境内槽内容没变时沿用旧时刻,海外槽逐轮刷新;它不进配对记录。
(另外两种保留旧槽的情形——持仓穿透终态章、汇率保底轮——各有专门的测试文件。)
"""
from unittest.mock import patch

from core.engine.monitor import LiveMonitorEngine


def _make_item_cache(pending, act_date="2026-07-18", act_rate=0.5, name="测试基金"):
    """act_date 取过去日(act-based 配对不命中今日槽),pending 预置今日槽。

    海外判定走 regions.detect_overseas(anchor ∈ _ANCHOR_CURRENCY 或名称关键词,
    v1.6.18 起 style 不再参与)—— 海外用例用名称关键词(如「全球」)触发。
    """
    item = {
        "code": "000001", "name": name, "shares": 100.0, "cost": 1.0,
        "history": [], "pending_sells": [],
    }
    entry = {
        "strategy": {"algo_id": "INDEX", "anchor": "sh000300", "desc": ""},
        "actual": {"rate": act_rate, "nav": 1.5, "base_nav": 1.5, "date": act_date},
        "deviation": {"fit_mae": 0.2},
    }
    if pending is not None:
        entry["pending_estimates"] = pending
    return item, {"000001": entry}


def _run(eng, item, cache, fit, max_price_date="20260721"):
    """跑一轮 _estimate_fund:fit 为 None 表示拟合不可用。"""
    with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=fit):
        eng._estimate_fund(
            item, cache, prices={"sh000300": {"date": max_price_date}},
            bond_avg={}, max_price_date=max_price_date, is_overseas_keys=set(),
        )


# 旧版本(v1.16.0 之前)白天写下的全候选槽:带着已退役的 gsz / hybrid。
LEGACY_FULL_SLOT = {
    "rate": 0.52, "nav_date": "20260721", "source": "混合",
    "key_shifted": False,
    "candidates": {"gsz": 0.5, "fit": 3.06, "hybrid": 0.52},
    "display_rate": 0.48,
}


class TestSameDaySlotIsOverwritten:
    def test_slot_follows_the_latest_estimate(self):
        eng = LiveMonitorEngine()
        item, cache = _make_item_cache({"20260721": {
            "rate": 2.88, "nav_date": "20260721", "source": "拟合",
            "key_shifted": False, "candidates": {"fit": 2.88}, "display_rate": 2.88,
        }})
        _run(eng, item, cache, fit=3.06)
        slot = cache["000001"]["pending_estimates"]["20260721"]
        assert slot["source"] == "拟合" and slot["rate"] == 3.06
        assert slot["candidates"] == {"fit": 3.06}
        assert slot["display_rate"] == 3.06, "展示盖章跟着本轮"

    def test_same_value_fit_only_slot_is_rewritten_not_preserved(self):
        """新版本自己写的槽只有 fit:候选集合相等,守门不命中,照常重写(内容相同)。"""
        eng = LiveMonitorEngine()
        item, cache = _make_item_cache({"20260721": {
            "rate": 3.06, "nav_date": "20260721", "source": "拟合",
            "key_shifted": False, "candidates": {"fit": 3.06}, "display_rate": 9.99,
        }})
        _run(eng, item, cache, fit=3.06)
        slot = cache["000001"]["pending_estimates"]["20260721"]
        assert slot["display_rate"] == 3.06, "没有被保留:展示盖章按本轮重写"

    def test_legacy_slot_without_candidates_overwritten(self):
        """旧缓存槽无 candidates 键 → 照旧覆盖。"""
        eng = LiveMonitorEngine()
        legacy_slot = {"rate": 0.9, "nav_date": "20260721", "source": "混合"}
        item, cache = _make_item_cache({"20260721": legacy_slot})
        _run(eng, item, cache, fit=3.06)
        slot = cache["000001"]["pending_estimates"]["20260721"]
        assert slot["source"] == "拟合"
        assert slot["candidates"] == {"fit": 3.06}

    def test_overseas_slot_overwritten_too(self):
        """海外基金同样覆盖(凌晨美股尾盘捕捉依赖同槽覆盖)。"""
        eng = LiveMonitorEngine()
        item, cache = _make_item_cache(
            {"20260721": dict(LEGACY_FULL_SLOT)}, name="测试全球精选(QDII)",
        )
        cache["000001"]["strategy"]["anchor"] = "sh513100"
        _run(eng, item, cache, fit=1.62)
        slot = cache["000001"]["pending_estimates"]["20260721"]
        assert slot["source"] == "拟合(海外)"
        assert slot["candidates"] == {"fit": 1.62}

    def test_other_nav_date_slots_untouched(self):
        """覆盖只作用于同 nav_date 槽;其他日期槽照旧各等各的 official。"""
        eng = LiveMonitorEngine()
        old_slot = {
            "rate": 1.53, "nav_date": "20260720", "source": "拟合",
            "key_shifted": False, "candidates": {"fit": 1.53},
        }
        item, cache = _make_item_cache({
            "20260720": dict(old_slot), "20260721": dict(LEGACY_FULL_SLOT),
        })
        _run(eng, item, cache, fit=3.10)
        pend = cache["000001"]["pending_estimates"]
        assert pend["20260720"] == old_slot, "异日槽不受影响"
        assert pend["20260721"]["candidates"] == {"fit": 3.1}

    def test_no_model_estimate_leaves_the_slot_alone(self):
        """拟合不可用的轮次只回显官方,不是模型估值:不写槽,也不动已有的槽。"""
        eng = LiveMonitorEngine()
        kept = {"rate": 3.06, "nav_date": "20260721", "source": "拟合",
                "key_shifted": False, "candidates": {"fit": 3.06}, "display_rate": 3.06}
        item, cache = _make_item_cache({"20260721": dict(kept)})
        _run(eng, item, cache, fit=None)
        assert cache["000001"]["pending_estimates"]["20260721"] == kept


class TestLegacySlotDegradeGuard:
    """旧版本留下的全候选槽(带退役的 gsz / hybrid):v1.9.13 #1 的降级覆盖守门对它们原样有效。

    升级前后等价:退役前的代码在盘中估值取不到(2026-07 起一直如此)时,本轮候选也只有 fit,
    遇到这样的旧槽就是按下面的规则处理的。
    """

    def test_static_quotes_keep_the_legacy_full_slot(self):
        """行情已定格(fit 与槽内快照同值):保留旧槽,展示盖章也不回写。"""
        eng = LiveMonitorEngine()
        item, cache = _make_item_cache({"20260721": dict(LEGACY_FULL_SLOT)})
        _run(eng, item, cache, fit=3.06)
        slot = cache["000001"]["pending_estimates"]["20260721"]
        assert slot == LEGACY_FULL_SLOT, "旧槽一个字段都不动"

    def test_moving_quotes_overwrite_the_legacy_slot(self):
        """行情还在动(新 fit ≠ 槽内 fit):照常覆盖取最新,不冻结早盘快照;退役候选不带进新槽。"""
        eng = LiveMonitorEngine()
        morning = {**LEGACY_FULL_SLOT, "candidates": {"gsz": 0.38, "fit": 2.88, "hybrid": 0.40}}
        item, cache = _make_item_cache({"20260721": morning})
        _run(eng, item, cache, fit=3.06)
        slot = cache["000001"]["pending_estimates"]["20260721"]
        assert slot["source"] == "拟合" and slot["rate"] == 3.06
        assert slot["candidates"] == {"fit": 3.06}
        assert slot["display_rate"] == 3.06

    def test_preserved_legacy_slot_keeps_its_updated_at(self):
        eng = LiveMonitorEngine()
        item, cache = _make_item_cache({"20260721": {**LEGACY_FULL_SLOT, "updated_at": "2026-07-21 10:05"}})
        with TestPendingSlotUpdatedAtV11014._frozen("2026-07-21 22:37"):
            _run(eng, item, cache, fit=3.06)
        slot = cache["000001"]["pending_estimates"]["20260721"]
        assert slot["source"] == "混合"
        assert slot["updated_at"] == "2026-07-21 10:05"

    def test_other_days_slot_untouched_while_today_is_preserved(self):
        eng = LiveMonitorEngine()
        old_slot = {"rate": 1.53, "nav_date": "20260720", "source": "拟合",
                    "key_shifted": False, "candidates": {"fit": 1.53}}
        item, cache = _make_item_cache({"20260720": dict(old_slot), "20260721": dict(LEGACY_FULL_SLOT)})
        _run(eng, item, cache, fit=3.06)
        pend = cache["000001"]["pending_estimates"]
        assert pend["20260720"] == old_slot
        assert pend["20260721"] == LEGACY_FULL_SLOT

    def test_unknown_keys_do_not_take_part_in_the_decision(self):
        """旧槽混入不认识的候选键(foo):只被忽略,合法候选定格时仍保留。"""
        eng = LiveMonitorEngine()
        dirty = {**LEGACY_FULL_SLOT, "candidates": {**LEGACY_FULL_SLOT["candidates"], "foo": 9.9, 1: 2}}
        item, cache = _make_item_cache({"20260721": dirty})
        _run(eng, item, cache, fit=3.06)
        assert cache["000001"]["pending_estimates"]["20260721"]["source"] == "混合"

    def test_one_retired_candidate_is_enough_to_be_a_superset(self):
        eng = LiveMonitorEngine()
        partial = {**LEGACY_FULL_SLOT, "source": "实时", "candidates": {"gsz": 0.5, "fit": 3.06}}
        item, cache = _make_item_cache({"20260721": partial})
        _run(eng, item, cache, fit=3.06)
        assert cache["000001"]["pending_estimates"]["20260721"]["source"] == "实时"

    def test_retired_only_slot_without_fit_is_overwritten(self):
        """旧槽里没有 fit 快照:本轮的 fit 不是它的子集,也谈不上定格 → 覆盖。"""
        eng = LiveMonitorEngine()
        item, cache = _make_item_cache({"20260721": {**LEGACY_FULL_SLOT, "candidates": {"gsz": 0.5}}})
        _run(eng, item, cache, fit=3.06)
        assert cache["000001"]["pending_estimates"]["20260721"]["candidates"] == {"fit": 3.06}


class TestDirtyCandidatesResilience:
    """review round-1 P2-2:脏 candidates(非 dict / 脏值)不得抛异常拖垮整轮 monitor;照常覆盖,脏槽自愈。"""

    def _dirty_slot(self, candidates):
        return {
            "rate": 0.5, "nav_date": "20260721", "source": "混合",
            "key_shifted": False, "candidates": candidates,
        }

    def test_non_dict_candidates_no_crash_and_self_heal(self):
        for dirty in (["gsz"], "gsz", 3):
            eng = LiveMonitorEngine()
            item, cache = _make_item_cache({"20260721": self._dirty_slot(dirty)})
            _run(eng, item, cache, fit=3.06)
            slot = cache["000001"]["pending_estimates"]["20260721"]
            assert slot["source"] == "拟合", f"脏 candidates({type(dirty).__name__})应被覆盖自愈"
            assert slot["candidates"] == {"fit": 3.06}

    def test_dirty_candidate_values_and_unknown_keys_overwritten(self):
        for dirty in ({"gsz": 0.5, "fit": "x", "hybrid": 0.52},
                      {"gsz": 0.5, "fit": True, "hybrid": 0.52},
                      {"gsz": 0.5, "fit": 10 ** 400, "hybrid": 0.52},
                      {"fit": {"a": 1}}, {1: 2}, {"foo": 9.9}):
            eng = LiveMonitorEngine()
            item, cache = _make_item_cache({"20260721": self._dirty_slot(dirty)})
            _run(eng, item, cache, fit=3.06)
            slot = cache["000001"]["pending_estimates"]["20260721"]
            assert slot["source"] == "拟合", dirty
            assert slot["candidates"] == {"fit": 3.06}, dirty


class TestPendingSlotUpdatedAtV11014:
    """v1.10.14:pending 槽新增可选 `updated_at`(本槽最后一次写入的北京时刻)。

    只服务估值列在途分支的「截至 HH:MM」——槽里没有别的时间戳,而 row 的 est_time 在
    北京 21:30~24:00 被隔夜 carry 冻结回今晨快照,拿它当「截至」会给出假时刻。
    本类同时锁住「多这一个键不进配对/证据契约」。
    """

    @staticmethod
    def _frozen(hhmm="2026-07-21 22:37"):
        from datetime import datetime
        return patch("core.engine.monitor._now_bjt",
                     return_value=datetime.strptime(hhmm, "%Y-%m-%d %H:%M"))

    def test_new_slot_carries_beijing_updated_at(self):
        eng = LiveMonitorEngine()
        item, cache = _make_item_cache(None)
        with self._frozen():
            _run(eng, item, cache, fit=3.06)
        slot = cache["000001"]["pending_estimates"]["20260721"]
        assert slot["updated_at"] == "2026-07-21 22:37"

    def test_overwrite_refreshes_updated_at(self):
        """同 nav_date 再估值、内容变了就覆盖 → 时刻随之前进。"""
        eng = LiveMonitorEngine()
        item, cache = _make_item_cache({"20260721": {
            "rate": 2.88, "nav_date": "20260721", "source": "拟合", "key_shifted": False,
            "candidates": {"fit": 2.88},
            "updated_at": "2026-07-21 10:05",
        }})
        with self._frozen("2026-07-21 22:37"):
            _run(eng, item, cache, fit=3.06)
        assert cache["000001"]["pending_estimates"]["20260721"]["updated_at"] == "2026-07-21 22:37"

    def test_updated_at_never_enters_the_pairing_record(self):
        """配对侧按白名单另建 record dict —— 多这一个键不改 error_history 的任何字段。"""
        from core.valuation import evaluation
        base_slot = {
            "rate": 1.16, "nav_date": "20260911", "source": "拟合(海外)",
            "key_shifted": True, "candidates": {"fit": 1.16},
        }
        with_ts = {**base_slot, "updated_at": "2026-09-11 23:41"}
        results = []
        for slot in (base_slot, with_ts):
            entry = {"pending_estimates": {"20260911": dict(slot)}}
            assert evaluation.record_error_history(entry, "20260911", 1.0, "拟合(海外)") is True
            results.append(entry["error_history"][-1])
        assert "updated_at" not in results[1]
        assert results[0] == results[1]


class TestDomesticSlotUpdatedAtD17:
    """v1.12.23 D17:境内槽本轮重建后与旧槽同一份估值内容(不计收尾盖章键)→ 沿用旧 updated_at。

    收盘后估值定格，每分钟翻一次的 updated_at 会让值没变的分片整片重写。境内槽的 updated_at 不进页面
    (「截至 HH:MM」只取海外在途槽),海外槽照旧逐轮刷新。
    """

    _frozen = staticmethod(TestPendingSlotUpdatedAtV11014._frozen)

    def _two_rounds(self, name="测试基金", second=3.06):
        eng = LiveMonitorEngine()
        item, cache = _make_item_cache(None, name=name)
        with self._frozen("2026-07-21 15:10"):
            _run(eng, item, cache, fit=3.06)
        first = dict(cache["000001"]["pending_estimates"]["20260721"])
        with self._frozen("2026-07-21 16:20"):
            _run(eng, item, cache, fit=second)
        return first, cache["000001"]["pending_estimates"]["20260721"]

    def test_unchanged_domestic_slot_keeps_updated_at_and_content(self):
        first, slot = self._two_rounds()
        assert first["updated_at"] == "2026-07-21 15:10"
        assert slot == first

    def test_changed_domestic_estimate_refreshes_updated_at(self):
        _first, slot = self._two_rounds(second=3.10)
        assert slot["updated_at"] == "2026-07-21 16:20"

    def test_overseas_slot_still_refreshes_every_round(self):
        _first, slot = self._two_rounds(name="测试全球基金")
        assert slot["updated_at"] == "2026-07-21 16:20"
