"""名称关键字 → anchor 兜底策略的**声明式单一真源**(v1.9.23 R3-A2)。

## 为什么存在

历史上「关键字 → anchor」这份名单活在 `core/engine/monitor.py` 的 `_OVERSEAS_KEYWORD_MAP`
+ 四组 `_strategy_for_*` 静态方法里,另有一份校验脚本手抄的硬编码名单,两份靠人手同步、
实测漂移过。本模块把规则收成唯一真源;2026-10 再平衡 policy 与其校验脚本删除后,
这里只剩估值关键字兜底这一个消费方(`get_basic_strategy`)。

## 硬约束

- **纯数据 + 纯函数,零副作用**:只 import 标准库。`core.engine.monitor` 依赖很重
  (线程池 / 网络 fetcher / 全局缓存,实测 import 约 1.8~4.8s),本模块必须能被轻量 import。
- **有序声明**:`CATALOG` 是 tuple,顺序 = 匹配优先级,**不能换成无序 dict**。
  具体规则先于泛化规则(见下面 `OVERSEAS_RULES` 里纳指100 / 标普500 / 港股银行三处
  注释),换序即改行为。
- **依赖方向**:core 不 import web(项目红线),本模块也不 import core 内任何
  重模块,保持叶子。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

# 关键字规则未命中时的最终默认策略(原 monitor.get_basic_strategy 末尾那条 return)。
DEFAULT_ALGO_ID = "BASIC"
DEFAULT_ANCHOR = "sh000300"
DEFAULT_DESC = "沪深300拟合"
DEFAULT_ANCHOR_SOURCE = "default"


@dataclass(frozen=True)
class AnchorRule:
    """一条「名称关键字 → 策略」声明。

    匹配语义与重构前的 `any(k in name for k in keywords)` 逐字等价:
    命中 `keywords` 任一子串即算命中;`exclude_keywords` 非空时,命中其中任一
    子串则**否决**本条。原 QDII 兜底按「纳/标普/日本/港」排除；
    油类未核实隔离又把泛化标普/QDII 中的原油关键词排除。
    """

    keywords: tuple[str, ...]
    anchor: str
    desc: str
    algo_id: str = "INDEX"
    anchor_source: str = "keyword"
    exclude_keywords: tuple[str, ...] = ()
    # 归组仅用于可读性 / 分组消费,不影响匹配语义(匹配只看 CATALOG 的整体顺序)。
    group: str = ""

    def matches(self, name: str) -> bool:
        if not any(k in name for k in self.keywords):
            return False
        return not any(k in name for k in self.exclude_keywords)

    def strategy(self) -> dict:
        """返回**新** dict —— 调用方(monitor `_init_strategies` 等)会把它写进
        user_cache 并原地补字段,绝不能共享同一个对象。"""
        return {
            "algo_id": self.algo_id,
            "anchor": self.anchor,
            "desc": self.desc,
            "anchor_source": self.anchor_source,
        }


# ============================================================
# ① 固收 / 转债(原 monitor._strategy_for_fixed_income)
# ============================================================
FIXED_INCOME_RULES: tuple[AnchorRule, ...] = (


    AnchorRule(("转债", "可转换"), "sh000832", "中证转债跟踪",
               algo_id="INDEX", group="fixed_income"),
    AnchorRule(("债", "理财", "货币"), "NONE", "固收类",
               algo_id="BOND", anchor_source="none", group="fixed_income"),
    # 现金流是股票选股因子；只排除现金这一条，真实债基/货币基金仍走固收。
    AnchorRule(("现金",), "NONE", "固收类", exclude_keywords=("现金流",),
               algo_id="BOND", anchor_source="none", group="fixed_income"),
)

# ============================================================
# ② 海外(原 monitor._OVERSEAS_KEYWORD_MAP + QDII 泛化兜底)
# ============================================================
# ⚠️ 契约(codex v1.6.50 P1 折叠):catalog 各组都是「名称关键字 → anchor」的**冷启动默认**,
# monitor._init_strategies 只在 cache 无 strategy 时用一次。**改本表 / 新增规则不会迁移
# cache 已有 strategy 的现有基金** —— _init_strategies 对无显式 anchor 的基金故意不回写
# cache(防启发式改版回头抖动历史)。现有基金换锚走全局 anchor_overrides 显式 anchor:
# _init_strategies 检测到显式 anchor≠cache 即覆盖 + 清 4 张误差表
# (error_history/candidate_errors/error_offset/pending_estimates)forward 重攒
# (= codex 建议的 explicit-persisted-override 机制,v1.6.32 起就在)。即:普通 deploy
# 不自动迁移现有基金;迁移 = 部署时写显式 anchor 那一步。
OVERSEAS_RULES: tuple[AnchorRule, ...] = (
    # 005125 的「标普中国A股」是境内红利指数；目标 ETF 为上交所 562060。
    # 专有产品名须先于泛化「标普」。
    AnchorRule(("华宝标普中国A股红利机会",), "sh562060",
               "华宝标普中国A股红利机会ETF跟踪", group="overseas"),
    # 005052 的标的是标普港股通低波红利指数；513630 为同指数上市 ETF 代理锚，
    # 不是联接目标，仍归 keyword 近似，后续用同日误差检验折溢价和时延。
    AnchorRule(("摩根标普港股通低波红利",), "sh513630",
               "标普港股低波红利ETF代理", group="overseas"),
    # 007844 的标普油气上游股票跟踪同一 S&P 指数；XOP 是美国上市 ETF
    # 代理（美元价格，不含分红和折溢价），仍归 keyword 近似而非指数 exact。
    AnchorRule(("华宝标普油气上游股票",), "usXOP",
               "标普油气上游ETF代理", group="overseas"),
    # 纳指100 专属规则须先于泛化「纳斯达克」—— 首条命中即返回。
    # ★ 历史背景(v1.6.49 时代结论,v1.9.1 已反转):当年「sh513100 远优于 usIXIC
    # (误差 ~1.8~2.4pp)」实为 us* 净值适用日错配(next_day 默认)所致;v1.8.16 same-day
    # 实证 + v1.9.1 起 016452/539001/160213/050025 已显式切 usIXIC/usINX(anchor_overrides
    # + nav_alignment per-fund same-day,15 日回测误差约减半)。本关键字默认**保持 sh513100**:
    # 冷启动新基金无 per-fund nav-day 实证配置,us* 直锚需配套 same-day 对表后人工切,不自动。
    AnchorRule(("纳斯达克100", "纳指100"), "sh513100", "纳指100ETF跟踪", group="overseas"),
    AnchorRule(("纳斯达克", "纳指", "纳斯"), "usIXIC", "纳指跟踪", group="overseas"),
    # 标普500 同理须先于泛化「标普」—— 纯标普500 QDII 用 CN-listed 标普500 ETF(sh513500,
    # CNY 计价免 FX、口径精确)优于离岸 usINX(叠 USDCNH FX + 隔夜 cutoff)。泛化「标普」
    # (标普科技/红利等 sector)仍落 usINX；石油类标的不明时排除并进入未核实态。(v1.6.50:050025 博时标普500联接 原误走 usINX)
    AnchorRule(("标普500", "S&P500"), "sh513500", "标普500ETF跟踪",
               exclude_keywords=("原油", "石油", "天然气", "油气"), group="overseas"),
    AnchorRule(("标普", "美国500", "S&P"), "usINX", "标普跟踪",
               exclude_keywords=("原油", "石油", "天然气", "油气"), group="overseas"),
    # codex R3-#5:裸「东证」撞境内券商资管品牌(东证融汇系),收紧「东证指数」(与 regions 同批)。
    AnchorRule(("日本", "日经", "东证指数"), "sh513880", "日股跟踪", group="overseas"),
    # 港股银行专属须先于泛化港股 —— 纯港股银行用同指数 CN-listed LOF(sh501025,跟踪中证香港
    # 银行 930792,CNY 免FX)优于大盘恒生 hkHSI(离岸+FX+宽基不对口)。(v1.6.50:006809 泰康香港银行)
    AnchorRule(("香港银行", "港股银行", "H股银行"), "sh501025", "港股银行LOF跟踪", group="overseas"),
    AnchorRule(("恒生", "港股", "H股", "香港", "港股通"), "hkHSI", "港股跟踪", group="overseas"),
    AnchorRule(("越南",), "sz159526", "越南跟踪", group="overseas"),
    AnchorRule(("印度",), "sz164824", "印度跟踪", group="overseas"),
    AnchorRule(("韩国",), "sh513520", "韩国跟踪", group="overseas"),
    AnchorRule(("东南亚", "亚太"), "sz159687", "东南亚跟踪", group="overseas"),
    AnchorRule(("法国", "欧洲", "德国"), "sh513080", "欧洲跟踪", group="overseas"),
    # QDII 泛化兜底:上面所有具体区域都没命中,且名字里没有
    # 「纳/标普/日本/港」；油类产品亦先隔离，不用美股宽基猜原油期货。
    AnchorRule(("QDII",), "usINX", "全球QDII(标普近似)",
               exclude_keywords=("纳", "标普", "日本", "港", "原油", "石油", "天然气", "油气"),
               group="overseas"),
)

# ============================================================
# ③ 商品(原 monitor._strategy_for_commodity)
# ============================================================
COMMODITY_RULES: tuple[AnchorRule, ...] = (
    AnchorRule(("黄金", "金ETF", "上海金"), "sh518880", "黄金跟踪", group="commodity"),
    # 管理人文件和交易所上市公告确认目标 ETF，只按专有产品名匹配。
    AnchorRule(("鹏华国证石油天然气ETF联接",), "sz159697",
               "鹏华国证石油天然气ETF跟踪", group="commodity"),
    AnchorRule(("易方达中证石化产业ETF联接", "易方达石油化工ETF联接"),
               "sh516570", "易方达中证石化产业ETF跟踪", group="commodity"),
    AnchorRule(("汇添富中证油气资源ETF",), "sz159309", "中证油气资源ETF跟踪",
               group="commodity"),
    AnchorRule(("建信易盛郑商所能源化工期货ETF",), "sz159981", "能源化工期货ETF跟踪",
               group="commodity"),
    # 159690 实为有色矿业 ETF；原油期货、油气股票和石化产品不能共用一个锚。
    # 空 anchor 显式阻止 sh000300 默认拟合；这类基金没有模型估值，回显最近一次官方涨幅。
    AnchorRule(("原油", "石油", "天然气", "油气"), "", "油气基准未核实",
               algo_id="BASIC", anchor_source="default", group="commodity"),
)

# ============================================================
# ④ 国内行业(原 monitor._strategy_for_domestic_sector)
# ============================================================
DOMESTIC_SECTOR_RULES: tuple[AnchorRule, ...] = (
    # 管理人报告核证：联接取自家 ETF，直接指数基金取标的；只用于冷启动。
    AnchorRule(("汇添富国证自由现金流",), "sz159276", "汇添富自由现金流ETF跟踪",
               group="domestic_sector"),
    AnchorRule(("上银国证自由现金流",), "sz980092", "国证自由现金流指数跟踪",
               group="domestic_sector"),
    # 仅匹配已从管理人报告确认标的的具体产品，不拿泛化「新能源」猜锚。
    AnchorRule(("东财新能源车", "东财中证新能源车ETF"), "sz159637", "东财新能源车ETF跟踪",
               group="domestic_sector"),
    AnchorRule(("天弘中证新能源车", "天弘中证新能源汽车"), "sz399976", "中证新能源汽车指数跟踪",
               group="domestic_sector"),
    AnchorRule(("国泰中证新能源汽车ETF",), "sz159806", "国泰新能源汽车ETF跟踪",
               group="domestic_sector"),
    AnchorRule(("广发国证新能源车电池ETF",), "sz159755", "国证新能源车电池ETF跟踪",
               group="domestic_sector"),
    AnchorRule(("证券保险", "证券", "保险", "非银", "券商"), "sz399971", "非银金融跟踪",
               group="domestic_sector"),
    AnchorRule(("科创",), "sh000688", "科创板跟踪", group="domestic_sector"),
    AnchorRule(("创业板", "创业"), "sz399006", "创业板跟踪", group="domestic_sector"),
    # v1.15.3(11-10 审查 P2):原先裸数字「1000」也配到中证500(sh000905),中证1000 / 国证1000 都被锚错;
    # 拆成两条、各认自己的全称与 ETF 名,不再匹配裸数字。只影响冷启动(已有策略不回头改,见 monitor._init_strategies)。
    AnchorRule(("中证500", "500ETF"), "sh000905", "中小盘跟踪", group="domestic_sector"),
    AnchorRule(("中证1000", "1000ETF"), "sh000852", "中证1000跟踪", group="domestic_sector"),
)

# ★ 全目录 = 四组按此顺序首尾相接。顺序 = 优先级:固收 → 海外 → 商品 → 国内行业,
# 与重构前 monitor.get_basic_strategy 里 checker 元组的遍历顺序逐字一致。
CATALOG: tuple[AnchorRule, ...] = (
    FIXED_INCOME_RULES + OVERSEAS_RULES + COMMODITY_RULES + DOMESTIC_SECTOR_RULES
)


def default_strategy() -> dict:
    """全不命中时的最终默认策略(每次返回新 dict,理由同 AnchorRule.strategy)。"""
    return {
        "algo_id": DEFAULT_ALGO_ID,
        "anchor": DEFAULT_ANCHOR,
        "desc": DEFAULT_DESC,
        "anchor_source": DEFAULT_ANCHOR_SOURCE,
    }


def match_strategy(rules: Iterable[AnchorRule], name: str) -> dict | None:
    """在给定规则序列里取**首条**命中的策略;全不命中返回 None。"""
    for rule in rules:
        if rule.matches(name):
            return rule.strategy()
    return None


def basic_strategy(name: str) -> dict:
    """名称关键字兜底策略:全目录首条命中,否则最终默认。"""
    return match_strategy(CATALOG, name) or default_strategy()
