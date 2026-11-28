"""v1.9.23 R3-A2/A3:声明式 anchor catalog 单一真源。

覆盖两件事:
1. **有序 golden cases** —— 锁定重叠关键字的优先级(纳指100 先于纳斯达克、标普500 先于
   标普、港股银行先于港股…);catalog 是 tuple,换序即改行为,这些用例就是那道闸。
2. **反漂移** —— 每条规则至少有一个关键字真能走到(没被前序规则整条遮蔽),
   且 monitor 里不能再冒出第二份规则字面量。
(2026-10 再平衡 policy 与 validate_policy 删除后,原「覆盖度 gate 真会红」一组随之移除。)
"""
from pathlib import Path

import pytest

from core import anchor_catalog
from core.anchor_catalog import CATALOG
from core.engine.monitor import LiveMonitorEngine


def _eng():
    return LiveMonitorEngine()


# ============================================================
# 1. 有序 golden cases(优先级锁)
# ============================================================
# (基金名, 期望 algo_id, 期望 anchor, 期望 anchor_source, 说明)
GOLDEN_CASES = [
    # ── 重叠关键字优先级:具体规则必须先于泛化规则 ──
    ("广发纳斯达克100ETF联接(QDII)A", "INDEX", "sh513100", "keyword", "纳指100 专属 → CN-listed ETF"),
    ("国泰纳指100指数A", "INDEX", "sh513100", "keyword", "「纳指100」同属专属规则"),
    ("易方达纳斯达克综合指数", "INDEX", "usIXIC", "keyword", "含纳斯达克但无 100 → 泛化 usIXIC"),
    ("某某纳指科技联接", "INDEX", "usIXIC", "keyword", "「纳指」泛化"),
    ("博时标普500指数(QDII)A", "INDEX", "sh513500", "keyword", "标普500 专属 → CN-listed ETF"),
    ("易方达S&P500指数", "INDEX", "sh513500", "keyword", "S&P500 同属专属规则"),
    ("广发标普科技股票(QDII)", "INDEX", "usINX", "keyword", "含标普但无 500 → 泛化 usINX"),
    ("华宝标普美国品质消费", "INDEX", "usINX", "keyword", "「标普」泛化"),
    ("华宝标普中国A股红利机会ETF联接C", "INDEX", "sh562060", "keyword", "005125 境内目标 ETF"),
    ("摩根标普港股通低波红利C", "INDEX", "sh513630", "keyword", "005052 同指数港股 ETF 代理"),
    ("某某标普美国红利指数", "INDEX", "usINX", "keyword", "其它标普红利不由 005125 规则猜锚"),
    ("华宝标普油气上游股票人民币C", "INDEX", "usXOP", "keyword", "007844 同指数美股 ETF 代理"),
    ("易方达美国500ETF联接", "INDEX", "usINX", "keyword", "「美国500」走泛化标普"),
    ("泰康香港银行指数A", "INDEX", "sh501025", "keyword", "港股银行专属 → 同指数 CN-listed LOF"),
    ("某某港股银行ETF联接", "INDEX", "sh501025", "keyword", "「港股银行」同属专属规则"),
    ("华夏恒生ETF联接A", "INDEX", "hkHSI", "keyword", "泛化港股 → hkHSI"),
    ("某某港股通消费A", "INDEX", "hkHSI", "keyword", "「港股通」泛化"),
    # ── 固收(整组先于海外/商品/国内行业)──
    ("中银转债增强债券A", "INDEX", "sh000832", "keyword", "转债先于泛化「债」,走中证转债"),
    ("某某可转换债券C", "INDEX", "sh000832", "keyword", "「可转换」同属中证转债规则"),
    ("某某纯债债券A", "BOND", "NONE", "none", "泛化「债」→ BOND 均值,无行情锚"),
    ("华夏现金增利货币", "BOND", "NONE", "none", "货币/现金 → BOND"),
    ("某某现金增利", "BOND", "NONE", "none", "现金类仍归固收"),
    ("某某现金流债券A", "BOND", "NONE", "none", "债券不被现金流排除"),
    ("某某现金流货币A", "BOND", "NONE", "none", "货币仍归固收"),
    ("某某自由现金流指数C", "BASIC", "sh000300", "default", "泛化现金流不猜锚"),
    ("汇添富国证自由现金流ETF联接C", "INDEX", "sz159276", "keyword", "024003 自家目标 ETF"),
    ("上银国证自由现金流指数C", "INDEX", "sz980092", "keyword", "024074 标的指数"),
    # ── 海外其它区域 ──
    ("摩根日本精选股票(QDII)A", "INDEX", "sh513880", "keyword", "日本"),
    ("华夏野村日经225ETF联接", "INDEX", "sh513880", "keyword", "日经"),
    ("天弘越南市场股票A", "INDEX", "sz159526", "keyword", "越南"),
    ("工银印度市场基金", "INDEX", "sz164824", "keyword", "印度"),
    ("华夏韩国MSCI ETF", "INDEX", "sh513520", "keyword", "韩国"),
    ("某某东南亚科技", "INDEX", "sz159687", "keyword", "东南亚"),
    ("华安德国30ETF", "INDEX", "sh513080", "keyword", "德国 → 欧洲"),
    # ── QDII 泛化兜底(排除 纳/标普/日本/港)──
    ("某某全球精选(QDII)A", "INDEX", "usINX", "keyword", "无区域关键字的 QDII → 全球(标普近似)"),
    # ── 商品 ──
    ("华安黄金ETF联接A", "INDEX", "sh518880", "keyword", "黄金"),
    ("南方原油A", "BASIC", "", "default", "原油基准未核实，不用矿业 ETF 或沪深300拟合"),
    ("易方达原油C类人民币", "BASIC", "", "default", "003321 标普高盛原油期货基准未核实"),
    ("广发道琼斯石油指数人民币C", "BASIC", "", "default", "004243 美国油气股票基准未核实"),
    ("某某石油QDII", "BASIC", "", "default", "泛化 QDII 不把油类猜成美国宽基"),
    ("华安标普全球石油指数A", "BASIC", "", "default", "泛化标普不把油类猜成美国宽基"),
    ("鹏华国证石油天然气ETF联接C", "INDEX", "sz159697", "keyword", "019828 目标 ETF"),
    ("易方达石油化工ETF联接C", "INDEX", "sh516570", "keyword", "020105 目标 ETF"),
    ("汇添富中证油气资源ETF发起式联接C", "INDEX", "sz159309", "keyword", "023145 目标 ETF"),
    ("建信易盛郑商所能源化工期货ETF联接C", "INDEX", "sz159981", "keyword", "008828 目标 ETF"),
    # ── 国内行业 ──
    ("东财新能源车C", "INDEX", "sz159637", "keyword", "010806 目标 ETF"),
    ("天弘中证新能源车C", "INDEX", "sz399976", "keyword", "011513 标的指数"),
    ("国泰中证新能源汽车ETF联接C", "INDEX", "sz159806", "keyword", "009068 目标 ETF"),
    ("广发国证新能源车电池ETF联接C", "INDEX", "sz159755", "keyword", "013180 目标 ETF"),
    ("招商中证证券公司指数A", "INDEX", "sz399971", "keyword", "证券 → 非银金融"),
    ("华夏科创50ETF联接A", "INDEX", "sh000688", "keyword", "科创板"),
    ("华夏创业板成长ETF联接A", "INDEX", "sz399006", "keyword", "创业板"),
    ("某某中证500指数A", "INDEX", "sh000905", "keyword", "中证500 → 中小盘"),
    # v1.15.3(11-10 审查 P2):不再把「1000」配成中证500
    ("某某中证1000增强A", "INDEX", "sh000852", "keyword", "中证1000 → 中证1000"),
    # ── 全不命中 → 最终默认策略 ──
    ("华夏成长混合", "BASIC", "sh000300", "default", "无任何关键字 → 沪深300 默认"),
    ("易方达蓝筹精选混合", "BASIC", "sh000300", "default", "无任何关键字 → 沪深300 默认"),
    ("某某新能源车指数", "BASIC", "sh000300", "default", "泛化新能源不推断具体锚"),
    ("某某油气资源ETF", "BASIC", "", "default", "泛化油气显式无锚，不推断具体锚"),
]


@pytest.mark.parametrize("name,algo_id,anchor,source,why", GOLDEN_CASES,
                         ids=[c[0] for c in GOLDEN_CASES])
def test_golden_basic_strategy(name, algo_id, anchor, source, why):
    strat = _eng().get_basic_strategy("000000", name)
    assert strat["anchor"] == anchor, f"{name}: {why}"
    assert strat["algo_id"] == algo_id, f"{name}: {why}"
    assert strat["anchor_source"] == source, f"{name}: {why}"
    assert strat["desc"], "desc 是 cache.strategy 的硬 key,不能空"


@pytest.mark.parametrize("name,algo_id,anchor,source,why", GOLDEN_CASES,
                         ids=[c[0] for c in GOLDEN_CASES])
def test_golden_catalog_matches_monitor(name, algo_id, anchor, source, why):
    """catalog 直调与 monitor 委托必须给出同一结果(证明 monitor 真的在消费 catalog)。"""
    assert anchor_catalog.basic_strategy(name) == _eng().get_basic_strategy("000000", name)


def test_catalog_is_ordered_tuple():
    """CATALOG 必须是有序 tuple —— 换成 set/dict 会丢掉「具体先于泛化」的优先级语义。"""
    assert isinstance(CATALOG, tuple)
    assert isinstance(anchor_catalog.OVERSEAS_RULES, tuple)
    # 四组按 固收 → 海外 → 商品 → 国内行业 首尾相接(= 重构前 checker 元组的遍历顺序)
    assert CATALOG == (
        anchor_catalog.FIXED_INCOME_RULES
        + anchor_catalog.OVERSEAS_RULES
        + anchor_catalog.COMMODITY_RULES
        + anchor_catalog.DOMESTIC_SECTOR_RULES
    )


def test_strategy_returns_fresh_dict():
    """调用方会把返回的 strategy 写进 user_cache 并原地补字段,不能共享同一对象。"""
    a = anchor_catalog.basic_strategy("某某纯债债券A")
    b = anchor_catalog.basic_strategy("某某纯债债券A")
    assert a == b and a is not b
    a["anchor"] = "TAINTED"
    assert anchor_catalog.basic_strategy("某某纯债债券A")["anchor"] == "NONE"
    d1, d2 = anchor_catalog.default_strategy(), anchor_catalog.default_strategy()
    assert d1 == d2 and d1 is not d2


# ============================================================
# 2. 反漂移:每条规则都可达,monitor 不持有第二份规则表
# ============================================================
def test_every_rule_is_reachable():
    """把 catalog 每条规则的每个关键字都真跑一遍 get_basic_strategy:每条规则至少有一个
    关键字能真正走到它的 anchor(没被前序规则整条遮蔽,否则那条规则永远产不出来)。"""
    eng = _eng()
    for rule in CATALOG:
        reachable = any(
            eng.get_basic_strategy("000000", kw)["anchor"] == rule.anchor
            for kw in rule.keywords
        )
        assert reachable, (
            f"规则 {rule.keywords} → {rule.anchor} 被前序规则整条遮蔽,任何关键字都走不到它"
        )


def test_catalog_still_produces_historically_missed_anchors():

    anchors = {rule.anchor for rule in CATALOG}
    assert {"sh513500", "sh501025", "sh000832", "NONE"} <= anchors


def test_monitor_holds_no_second_rule_table():
    """monitor 不得再持有第二份规则字面量(v1.9.23 前的 _OVERSEAS_KEYWORD_MAP)。"""
    assert not hasattr(LiveMonitorEngine, "_OVERSEAS_KEYWORD_MAP")


def test_catalog_import_is_lightweight():
    """catalog 必须能被轻量 import:只依赖标准库,
    不得把 core.engine.monitor 的线程池 / 网络 fetcher 拖进来。"""
    src = (Path(anchor_catalog.__file__)).read_text(encoding="utf-8")
    for line in src.splitlines():
        s = line.strip()
        if s.startswith("import ") or s.startswith("from "):
            assert "core." not in s and "web." not in s, f"catalog 不应依赖重模块: {s}"
