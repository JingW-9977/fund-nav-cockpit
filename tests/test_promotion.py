"""v1.8.2 影子锚自动晋升判定纯函数测试(core/valuation/promotion.py)。

覆盖守门矩阵:eligible 正路 + manual/f10 来源拦截 + 镜像别名拦截 + 冷启动拦截 + margin 未达 +
报价 stale 拦截 + 基线样本不足 + shadow_promoted 可再评估。全纯函数,零 IO。
"""
from datetime import date, timedelta

from core.valuation.promotion import PROMOTED_SOURCE, evaluate_promotion
from tests.valuation_fixtures import candidate_rows


def _mk(n, diff, end="2026-06-15"):
    """造 n 条误差样本(date 升序、最后一条 = end),每条 diff 固定 → MAE = |diff|。"""
    d0 = date.fromisoformat(end)
    out = []
    for i in range(n):
        di = d0 - timedelta(days=(n - 1 - i))
        out.append({"date": di.isoformat(), "est": round(1.0 + diff, 4), "official": 1.0, "diff": diff})
    return out


def _eval(**over):
    """默认 = eligible 正路;**over 覆盖单个字段做反例。"""
    kw = dict(
        code="009860", name="易方达中证银行",
        current_anchor="sz399986", current_source="keyword",
        candidate_errors={"fit": candidate_rows('fit', _mk(8, 0.5))},
        shadow_errors={"sz399987": _mk(8, 0.2)},
        candidate_names={"sz399987": "中证银行AH"},
        error_history_n=8, current_name="中证银行",
    )
    kw.update(over)
    return evaluate_promotion(**kw)


def test_missing_candidate_name_gives_none_not_qt_code():
    # T60(v1.10.17):候选名缺失 → to_name=None,不再用 qt_code 顶替(下游据此不合成 desc)
    d = _eval(candidate_names={})
    assert d["eligible"] is True and d["to_anchor"] == "sz399987"
    assert d["to_name"] is None


def test_eligible_happy_path():
    d = _eval()
    assert d["eligible"] is True
    assert d["from_anchor"] == "sz399986" and d["to_anchor"] == "sz399987"
    assert d["to_name"] == "中证银行AH"
    assert d["sample_count"] == 8
    assert d["baseline_mae"] == 0.5 and d["candidate_mae"] == 0.2
    assert d["delta_mae"] == 0.3


def test_manual_not_promoted():
    d = _eval(current_source="manual")
    assert d["eligible"] is False and "manual" in d["skip_reason"]


def test_f10_exact_not_promoted():
    # F10 精确跟踪标的是权威锚,不被影子自动改
    d = _eval(current_source="f10")
    assert d["eligible"] is False and "f10" in d["skip_reason"]


def test_f10_benchmark_is_promotable():
    # 业绩基准近似锚是弱锚,可被实证更优候选替换
    d = _eval(current_source="f10_benchmark")
    assert d["eligible"] is True


def test_shadow_promoted_can_reevaluate():
    # 已晋升锚仍可再评估(若有更优候选)
    d = _eval(current_source=PROMOTED_SOURCE)
    assert d["eligible"] is True


def test_mirror_alias_not_promoted():
    # 候选是当前锚同指数沪深镜像 → 零收益,不晋升
    d = _eval(current_anchor="sh000300", current_name="沪深300",
              shadow_errors={"sz399300": _mk(8, 0.2)},
              candidate_names={"sz399300": "沪深300"})
    assert d["eligible"] is False and "镜像" in d["skip_reason"]


def test_sz399016_is_not_a_mirror_of_sh000016():
    # v1.10.20 T55:sz399016 = 深证创新,不是上证50 的深市镜像(2026-09-18 腾讯 qt 实测名称 / 点位 /
    # 逐日涨跌均不同);原表误列为镜像组会把它从 sh000016 锚基金的影子候选里当零收益别名滤掉。
    from core.valuation.promotion import _MIRROR_GROUPS, _is_mirror

    assert not any({"sh000016", "sz399016"} <= g for g in _MIRROR_GROUPS)
    assert _is_mirror("sh000016", "sz399016", "上证50", "深证创新") is False
    d = _eval(current_anchor="sh000016", current_name="上证50",
              shadow_errors={"sz399016": _mk(8, 0.2)},
              candidate_names={"sz399016": "深证创新"})
    assert d["eligible"] is True and d["to_anchor"] == "sz399016"


def test_remaining_mirror_groups_intact():
    # 其余五组同日实测昨收 / 涨幅逐位一致,镜像语义保留(sz399906 深市中证800 虽为死报价,仍是同指数别名)。
    from core.valuation.promotion import _is_mirror

    for a, b in (("sh000300", "sz399300"), ("sh000905", "sz399905"), ("sh000852", "sz399852"),
                 ("sh000906", "sz399906"), ("sh000903", "sz399903")):
        assert _is_mirror(a, b) is True, (a, b)


def test_mirror_by_name_not_promoted():
    # 不在硬编镜像组,但归一名相等(中证银行 = 中证银行指数)→ 也判镜像
    d = _eval(current_anchor="sz399986", current_name="中证银行",
              shadow_errors={"sz399xxx".replace("xxx", "987"): _mk(8, 0.2)},
              candidate_names={"sz399987": "中证银行指数"})
    assert d["eligible"] is False and "镜像" in d["skip_reason"]


def test_coldstart_not_promoted():
    d = _eval(error_history_n=3)
    assert d["eligible"] is False and "冷启动" in d["skip_reason"]


def test_margin_not_met():
    # 候选 0.4 vs 基线 0.5,delta 0.1 < 0.15 → 无人达门槛
    d = _eval(shadow_errors={"sz399987": _mk(8, 0.4)})
    assert d["eligible"] is False and "margin" in d["skip_reason"]


def test_stale_candidate_not_promoted():
    # 候选停报价:与基线仍有 8 个共同日期(05-25~06-01,MAE 达标),但候选最新样本 06-01
    # 比基线最新 06-15 落后 14 天 > 7 → 报价 stale 拦截。v1.9.3 #3 后共同日期窗口对
    # 「窗口停在旧共同日期仍达标」结构性免疫不了,守门 #7 仍是必要防线。
    d = _eval(candidate_errors={"fit": candidate_rows('fit', _mk(30, 0.5, end="2026-06-15"))},
              shadow_errors={"sz399987": _mk(8, 0.2, end="2026-06-01")})
    assert d["eligible"] is False and "stale" in d["skip_reason"]


def test_disjoint_dates_not_comparable():
    # 候选最新样本不 stale(落后 5 天 ≤7)但与基线日期完全不重叠 → 无共同日期,
    # 统一窗口建不起来 → margin/共同样本门槛拦截(v1.9.3 #3)。
    d = _eval(candidate_errors={"fit": candidate_rows('fit', _mk(5, 0.5, end="2026-06-15"))},      # 06-11 ~ 06-15
              shadow_errors={"sz399987": _mk(8, 0.2, end="2026-06-10")})    # 06-03 ~ 06-10
    assert d["eligible"] is False and "margin" in d["skip_reason"]


def test_winner_not_decided_by_qt_code_order():
    # codex round-2 P2 探针:A/B 各自与基线都有 8 个共同日(合格、不 stale),互相仅 1 个
    # 共同日 → 无统一窗口 = 不可比 skip;交换两份历史挂码,结论必须相同(旧版按字典序
    # 淘汰一个再排名,winner 随代码名改变 = 用代码名丢掉一份合格证据)。
    base = {"fit": candidate_rows('fit', _mk(16, 0.5, end="2026-06-16"))}                    # 06-01 ~ 06-16
    hist_x = _mk(8, 0.0, end="2026-06-09")                            # 06-02 ~ 06-09,落后 7 天不 stale
    hist_y = _mk(8, 0.2, end="2026-06-16")                            # 06-09 ~ 06-16
    d1 = _eval(candidate_errors=base,
               shadow_errors={"sh000001": hist_x, "sz399999": hist_y},
               candidate_names={"sh000001": "甲指数", "sz399999": "乙指数"})
    d2 = _eval(candidate_errors=base,
               shadow_errors={"sh000001": hist_y, "sz399999": hist_x},
               candidate_names={"sh000001": "甲指数", "sz399999": "乙指数"})
    assert d1["eligible"] is False and "margin" in d1["skip_reason"]
    assert d2["eligible"] is False and "margin" in d2["skip_reason"]


def test_stale_old_window_candidate_does_not_block_recent_winner():
    # codex round-1 P1 探针回归:旧窗候选 MAE=0(自己那扇旧窗里完美)但停报价 14 天;
    # 近期候选 MAE=0.2、改善 0.3。旧序会先选中旧窗候选再被 stale 守门毙掉**直接退出**,
    # 近期合格候选被挡;新序排名前滤 stale → 近期候选正常晋升。
    d = _eval(candidate_errors={"fit": candidate_rows('fit', _mk(30, 0.5, end="2026-06-15"))},
              shadow_errors={
                  "sz399900": _mk(8, 0.0, end="2026-06-01"),   # 旧窗完美但 stale(落后 14 天)
                  "sz399987": _mk(8, 0.2, end="2026-06-15"),   # 近期合格
              })
    assert d["eligible"] is True
    assert d["to_anchor"] == "sz399987"
    assert d["candidate_mae"] == 0.2


def test_insufficient_baseline_samples():
    # 基线仅 5 条 → 与候选的共同日期 5 < 8,在 #4 共同样本门槛拦截(v1.9.3 #3:
    # 「基线样本不足」与「候选样本不足」统一收敛为「共同样本不足」)。
    d = _eval(candidate_errors={"fit": candidate_rows('fit', _mk(5, 0.5))})
    assert d["eligible"] is False and "共同样本" in d["skip_reason"]


def test_missing_baseline_table():
    # fit 表整个缺失 → #3 基线守门拦截。
    d = _eval(candidate_errors={})
    assert d["eligible"] is False and "基线" in d["skip_reason"]
    d = _eval(candidate_errors=None)
    assert d["eligible"] is False and "基线" in d["skip_reason"]


def test_insufficient_candidate_samples():
    # 候选仅 7 条 < 8 → 无达门槛候选
    d = _eval(shadow_errors={"sz399987": _mk(7, 0.2)})
    assert d["eligible"] is False and "margin" in d["skip_reason"]


def test_overseas_anchor_not_promoted():
    d = _eval(current_anchor="usINX")
    assert d["eligible"] is False and "domestic" in d["skip_reason"]
