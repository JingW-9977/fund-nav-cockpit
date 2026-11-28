r"""v1.7.0 自动锚解析:从天天基金 F10「跟踪标的」+ 腾讯指数搜索,自动把每只基金解析成
对口的 anchor qt_code,取代脆弱的「名称关键字 → anchor」人工映射表。

设计要点:
- **带外解析,热路径零网络**:解析走 F10 + smartbox 两次 HTTP,只在带外(后台刷新 /
  加基金 / 部署后)调用,结果落盘 `data/anchor_resolve_cache.json`;monitor 的
  `_init_strategies` 每轮只调用一次 `peek_all_resolved` 读取内存快照(纯读本地,绝不触网),
  单只调用路径仍可用 `peek_resolved_anchor`。
- **仅 A 股 domestic 指数**(`^(sh|sz|bj)\d{6}$`,v1.13.6 起含北交所 bj):银行/保险/AI/sector 等
  被关键字漏判或错配的正是这类;overseas/QDII 已有良好显式 anchor + FX 逻辑,仍走既有路径(smartbox
  返非 sh/sz/bj 前缀即放弃 → 回落关键字)。
- **永不比关键字差**:F10 无跟踪标的 / 非 domestic / 名称校验不过 → 返回 None,调用方
  回落 `get_basic_strategy` 关键字兜底,行为不退化。上游请求失败(离线 / 非 200 / 异常页面)
  不等于「没有」:`resolve_anchor` 抛 `AnchorLookupUnavailable`,`get_resolved_anchor` 保留上次
  有效解析与候选,不把好锚抹成 miss。
- **缓存 TTL**:命中长存(指数标的几乎不变,30 天复核);确认没有短存(1 天)避免反复打 F10;
  请求失败时沿用旧命中并记 `failed_at`,同样 1 天后再试。
- **provenance**:解析出的 strategy 带 `anchor_source="f10"` + `tracking` 原始指数名,便于审计。
"""
from __future__ import annotations

import logging
import math
import re
import time
from threading import Lock

from core import config
from core.config import DATA_DIR, is_domestic_qt, load_json_file, save_json_file
from core.data import FETCHER, AnchorLookupUnavailable

logger = logging.getLogger(__name__)

_CACHE_FILE = DATA_DIR / "anchor_resolve_cache.json"

# 渐进截断下限(字符):smartbox 对长复合名(如「中证人工智能主题指数」)直接返 N,需用更短的
# 核心名才命中;但截过头(到「中证」)会命中过宽/错指数。≥4 字既容下「上证50/沪深300」这类
# 短指数名,又挡住「中证」(2 字)级别的过度截断。
_NAME_FLOOR = 4

# 命中名校验占比下限:截断可能把「沪深300非银行金融指数」截到「沪深300」命中宽基(5/9=0.56)。
# 要求 smartbox 命中指数名与 F10 跟踪标的公共前缀 / 较长名长度 ≥ 此值,丢了显著限定词即拒。
_NAME_MATCH_RATIO = 0.7

# 指数编制方官方资料同时列出全称、简称和代码；仅这些三元关系可越过通用前缀比闸。
# 中证环保: https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/indices/detail/files/zh_CN/000827factsheet.pdf
# 中证农业: https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/indices/detail/files/zh_CN/20231208175430-000949_Index_Methodology_cn.pdf
# 国证钢铁: https://www.cnindex.com.cn/html2pdf/preview/jj_399440.pdf
# 中证医药卫生: https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/indices/detail/files/zh_CN/000933factsheet.pdf
# 中证金融地产: https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/indices/detail/files/zh_CN/000934factsheet.pdf
# 国证粮食: https://www.cnindex.com.cn/docs/gz_399365.pdf
_OFFICIAL_INDEX_ALIASES = frozenset({
    ("中证环保产业", "sh000827", "中证环保"),
    ("中证农业主题", "sh000949", "中证农业"),
    ("国证钢铁行业", "sz399440", "国证钢铁"),
    ("中证医药卫生", "sh000933", "中证医药"),
    ("中证金融地产", "sh000934", "中证金融"),
    ("国证粮食产业", "sz399365", "国证粮食"),
})

# v1.8.0 影子锚候选上限(每只基金):smartbox 单次响应里除主命中外,最多再收 K 个近义指数候选
# 作影子锚锦标赛的试跑对象。零新增 HTTP(同一次响应里多收),K 小防报价池膨胀。
_SHADOW_CANDIDATE_MAX = 3

# 命中复核周期(秒):指数标的几乎不变,30 天足够;失败重试周期 1 天,避免反复打 F10。
_TTL_HIT = 30 * 86400
_TTL_MISS = 86400
# v1.15.3(11-10 审查 P2):已有有效解析时,「正常返回没找到」连续这么久(每天复核一次)才撤销旧解析;
# 在此之前保留旧锚与候选,只记 miss_since / failed_at(1 天后再复核)。
_MISS_REVOKE_AFTER = 14 * 86400


_REFRESH_FETCH_DELAY = 5.0

# 锚缓存会同时被 web 后台刷新与独立维护脚本写。仅进程内 RLock 无法防两个进程各自
# load→mutate→save 后互相覆盖；按动态 _CACHE_FILE 注册同型 RLock+flock 事务锁。
# 动态取路径是为了测试 monkeypatch _CACHE_FILE 时锁文件也落 tmp_path,绝不碰真实 data/。
_RESOLVE_LOCKS_GUARD = Lock()
_RESOLVE_LOCKS: dict[str, config._InterProcessRLock] = {}


def _resolve_lock() -> config._InterProcessRLock:
    lock_path = _CACHE_FILE.with_name(_CACHE_FILE.name + ".lock")
    key = str(lock_path.resolve())
    with _RESOLVE_LOCKS_GUARD:
        lock = _RESOLVE_LOCKS.get(key)
        if lock is None:
            lock = config._InterProcessRLock(lock_path)
            _RESOLVE_LOCKS[key] = lock
        return lock


# 脏缓存告警去重键(进程级)。`_load` 每轮 monitor 被调 N 次(per-fund peek),脏条目是持久
# 状态,不去重会刷出每轮 N 条同样的 warning。只按「根节点 / 条目」两类各告警一次,集合恒 ≤2
# (多线程并发首读时极小概率重复一条,无害,不值得为它加锁)。
_DIRTY_CACHE_WARNED: set[str] = set()


def _warn_dirty_cache_once(kind, msg, *args):
    if kind in _DIRTY_CACHE_WARNED:
        return
    _DIRTY_CACHE_WARNED.add(kind)
    logger.warning(msg, *args)


def _load():
    """读锚解析缓存,**保证返回 `{code: dict}`**(容器级守门,v1.9.24 round-7 codex P2)。

    该文件可被手工编辑 / 外部维护脚本(`reresolve_anchors.py` 等)写坏,而下游是 monitor
    热路径:根节点非 dict(写成 list)让 `.items()` / `.get()` 抛 AttributeError;条目非 dict
    (`{"888888": 123}`)让 `ent.get("anchor")` 抛 AttributeError —— 两者都打崩整轮
    `_init_strategies`。字段级脏值(脏 anchor / 脏 candidates 元素)round-6 已守,这里补
    **容器形态**这一层,并作为本模块唯一收口:其余 peek_* 与写路径都经此取表。

    脏条目只在本次读取的派生结果里被丢弃;`get_resolved_anchor` 写路径下一次 `_save` 会顺带
    把它们清出磁盘 —— 这是缓存自愈(锚可重新解析),不是数据丢失。根节点整体损坏时本次按空表
    处理,下一次写入即重建全表;重解走 `refresh_holdings_anchors` 的串行限速(`_REFRESH_FETCH_DELAY`),
    不会突发打 F10/smartbox 限流。
    """
    raw = load_json_file(_CACHE_FILE, {})
    if not isinstance(raw, dict):
        _warn_dirty_cache_once(
            "root", "锚解析缓存根节点非 dict(%s),本次按空表处理", type(raw).__name__)
        return {}
    out, dropped = {}, []
    for code, ent in raw.items():
        if isinstance(ent, dict):
            out[code] = ent
        else:
            dropped.append(f"{code}→{type(ent).__name__}")
    if dropped:
        _warn_dirty_cache_once(
            "entry", "锚解析缓存 %d 条条目非 dict 已跳过(%s);下一次解析写盘会清掉",
            len(dropped), ",".join(dropped[:5]))
    return out


def _save(data):
    save_json_file(_CACHE_FILE, data)


# ══ 脏缓存不变量(v1.9.25 先写死判据,再写守门)══════════════════════════════
# `anchor_resolve_cache.json` 是**可被手工编辑 / 外部脚本写坏**的派生缓存,而它直通 monitor
# 热路径。本模块对外只暴露 `peek_*` 与 `get_resolved_anchor`,它们必须同时满足四条:
#
#   ① **不崩** —— 任何 JSON 可表示的值(含 10**309 这种超大整数、Infinity、嵌套容器)
#      都不得让调用方抛异常。
#   ② **不伪造权威** —— 脏条目不得产出比真实来源更强的 provenance。`anchor_source` 决定
#      「只升级不降级」的迁移判据与 F10 权威换锚,把非法值兜成 `f10` 等于给篡改过的条目
#      发权威身份;宁可整条判不可用返 None(调用方回落关键字),也不返回「看起来合法」的 strategy。
#   ③ **不自锁** —— 脏条目不得阻止自动修复。TTL 命中判定必须以「该条目确实能产出合法
#      strategy」为前提,否则一条坏条目会把重解析挡在门外整个 TTL(命中 30 天)。
#   ④ **不静默** —— 丢弃 / 拒绝要留 log(去重后)。
#
# round-6~9 反复被扫出问题的根因就是先写守门、没写不变量:每层各判各的,判据互相不一致。
# 新增字段时先回答这四条,再写代码。
# ═══════════════════════════════════════════════════════════════════════


# ── 条目字段级清洗(v1.9.24 round-8 codex P2)────────────────────────────────
# round-7 只守到「容器形态」,条目**内部字段**仍原样采用,而它们直通到用户可见处:
#   - `tracking` 非字符串 → `_entry_to_strategy` 合成出 desc="{'polluted': True}跟踪",
#     且 dict 本体经 monitor 的 `tracking_name=strat.get("tracking")` 进 payload,
#     `EstimateDecisionSection.tsx` 把它当 React child 渲染 → 详情抽屉崩;
#     更糟的是脏 strategy 会**落盘进全局共享的 quant_engine_cache.json**;
#   - `candidate_names` 的**值**非字符串 → `promotion._norm_index_name` 的 `.strip()`
#     抛 AttributeError,打崩晋升评估;
#   - `anchor_source` 被手改成 "manual" 之类 → strategy 冒充更强 provenance,
#     那是跨用户可见的假事实(provenance 决定「只升级不降级」与前端来源标签)。

# 解析缓存里合法的 anchor_source:只有 `resolve_anchor` 写这个字段,取值就这两个
# (f10 = F10 跟踪标的,f10_benchmark = F10 业绩比较基准提主指数腿)。
# **缺字段 / None / 空串**按老 schema 当 f10;**有值但不在表内**= 被改过 → 整条条目判不可用。
# (round-9 原注释写的「其余一律按 f10 处理」已与实现相反,round-11 codex P3 指出,一并改正。)
_VALID_ENTRY_SOURCES = frozenset({"f10", "f10_benchmark"})

# ts 允许的未来容差(秒):容下机器间小幅时钟漂移,超出即判脏 —— 手改成远期时间戳会让
# 旧缓存**永久命中**(带外刷新永不触网),Infinity 同理且还会让 reresolve 判「盘上更新」拒覆盖。
_TS_FUTURE_TOLERANCE = 86400


def _clean_str(v):
    """脏值清洗:非空字符串 → 去首尾空白后返回;其余(含 None / 非字符串 / 纯空白)→ None。"""
    return v.strip() if isinstance(v, str) and v.strip() else None


def _entry_ts(ent, now):
    """条目 ts → 可比较的 float;脏值 → None(调用方按「已过期 / 无更新」处理)。

    拒:非数字、bool(`True` 会被 isinstance(int) 放过)、非有限数(Infinity/NaN)、
    超出 `_TS_FUTURE_TOLERANCE` 的未来时间。负数与过去的极小值不拒 —— 它们只会被判过期,
    结果是重解一次,无害。

    ★ v1.9.25 codex round-9 P3:**必须先 `float()` 再 `isfinite`** —— `math.isfinite(10**309)`
    自己就抛 OverflowError(310 位整数,`json.load` 完全能解析出来),守门又一次成了崩点。
    Python 的 int 无上限而 float 有,任何「拿 JSON 整数当浮点用」的地方都有这个坎。
    """
    return _entry_time(ent, "ts", now)


def _entry_time(ent, field, now):
    """条目里的时间字段(`ts` / `failed_at`)→ float;判据同 `_entry_ts`,脏值 → None。

    `failed_at` 同受「不自锁」约束:远期或非有限值若被当真,会让旧结果永远处在失败退避里、
    挡住重新解析,所以与 ts 一样按未来容差拒收。
    """
    raw = ent.get(field) if isinstance(ent, dict) else None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    try:
        ts = float(raw)
    except (OverflowError, ValueError, TypeError):
        return None
    if not math.isfinite(ts) or ts > now + _TS_FUTURE_TOLERANCE:
        return None
    return ts


def _name_variants(name):
    """指数名命中变体,longest-first 产出(调用方取首个 ZS 命中 = 最具体前缀匹配 = 正确)。

    smartbox 对长复合名(如「中证人工智能主题指数」)直接返 N,需更短的核心名才命中。策略:
    原名 → 去尾「指数」→ 从尾部逐字截断,到 `_NAME_FLOOR` 字止(防过度截断到「中证」等过宽词)。
    例:中证人工智能主题指数 → 中证人工智能主题 → 中证人工智能主 → 中证人工智能(命中✓)→ …
    去重保序;短名(如「中证银行指数」)前一两个变体即命中,不会跑满。"""
    name = (name or "").strip()
    core = name[:-2] if name.endswith("指数") else name
    cands = [name, core]
    t = core
    while len(t) > _NAME_FLOOR:
        t = t[:-1]
        cands.append(t)
    seen = set()
    for c in cands:
        c = c.strip()
        if len(c) >= _NAME_FLOOR and c not in seen:
            seen.add(c)
            yield c


def _norm_index_name(s):
    """归一指数名:去尾缀「(价格)/（价格）/收益率/指数」(F10 跟踪标的常带,smartbox 命中名常不带),
    便于跟踪标的与命中名对齐比较。"""
    s = (s or "").strip()
    suffixes = ("（价格）", "(价格)", "收益率", "指数")
    while s:
        for suf in suffixes:
            if s.endswith(suf):
                s = s[: -len(suf)].strip()
                break
        else:
            break
    return s


def _index_name_matches(tracking, matched, ratio=_NAME_MATCH_RATIO):
    'smartbox 命中指数名是否与 F10 跟踪标的足够一致(防截断过头命中宽基)。'
    a = _norm_index_name(tracking)
    b = _norm_index_name(matched)
    if not a or not b:
        return False
    if a == b:
        return True
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    if n and a[n - 1].isdigit():
        return False
    return n / max(len(a), len(b)) >= ratio


def _official_index_alias_matches(tracking, qt_code, matched):
    """只接受官方文件核实过的指数全称、行情代码、简称三元组。"""
    return (_norm_index_name(tracking), qt_code, _norm_index_name(matched)) in _OFFICIAL_INDEX_ALIASES


def _pick_primary(tracking, hits):
    """v1.15.3(11-10 审查 P2):从同一次 smartbox 命中里定主锚,优先精确身份。

    ① 归一名与跟踪标的完全相同的命中(同一指数的沪深两个代码按返回顺序取第一个);
    ② 官方核实过的三元别名;
    ③ 都没有时才用公共前缀比例闸,且只认第一条命中(与旧口径相同);若另有一条**名字不同**的命中也过闸,
       说明有兄弟指数,判为歧义 → None(调用方按没找到处理,已有的锚保留)。"""
    target = _norm_index_name(tracking)
    for qt, nm in hits:
        if target and _norm_index_name(nm) == target:
            return qt
    for qt, nm in hits:
        if _official_index_alias_matches(tracking, qt, nm):
            return qt
    first_qt, first_name = hits[0]
    if not _index_name_matches(tracking, first_name):
        return None
    first_norm = _norm_index_name(first_name)
    if any(_norm_index_name(nm) != first_norm and _index_name_matches(tracking, nm) for _qt, nm in hits[1:]):
        return None
    return first_qt


def _resolve_index_name(tracking, fetcher):
    """渐进截断变体逐个查 smartbox;**首个有 ZS 命中的变体**定主锚 + 顺手收影子候选。

    返回 `(primary_qt | None, candidate_qts)`:
    - primary:首条命中过名称闸或官方三元别名 → qt;命中但名不符(截过头命中宽基)→ None。
    - candidate_qts:**同一次响应**里全部 A 股 domestic ZS 命中(去主锚、capped),供影子锚锦标赛
      试跑。零新增 HTTP —— 复用产出主锚那一次 smartbox 响应,只是不提前 break。
    主锚 miss(名不符)时不退更短变体(更短只会命中更宽指数);候选也只取这次响应的。
    """
    for q in _name_variants(tracking):
        hits = fetcher.search_index_candidates_qt(q)
        if not hits:
            continue
        primary = _pick_primary(tracking, hits)
        domestic = [(qt, nm) for qt, nm in hits if is_domestic_qt(qt)]
        candidates = [(qt, nm) for qt, nm in domestic if qt != primary][:_SHADOW_CANDIDATE_MAX]
        return primary, candidates
    return None, []


# 业绩比较基准复合表达式里的「非指数腿」黑名单(现金/利率/债券腿,不能当指数锚)。
_BENCHMARK_NOISE = ("存款", "利率", "现金", "债")
# 主指数名前后装饰词(剥掉再喂 smartbox);不剥「指数」尾缀(交 _norm_index_name 处理)。
_BENCHMARK_STRIP = ("人民币计价的", "（价格）", "(价格)", "总收益", "收益率")
# 权益主腿占比下限:主腿是债/现金 或 权益主腿 < 此值(债/现金主导、权益太分散)→ None,回 BOND/default。
_BENCHMARK_PRIMARY_MIN = 50.0


def extract_primary_index_from_benchmark(text):
    """从 F10 业绩比较基准复合表达式提取**主权重腿**主指数名(v1.7.4 补充源)。

    例:沪深300指数收益率*50%+中证香港300指数收益率*30%+中债总指数收益率*20% → 沪深300指数。
    规则(codex P1 修正):按 + 分段取**全部段**权重(*NN%,缺省 100)→ 取权重最高段;
    **主权重腿是债/现金,或权益主腿占比 < 50% → None**(债基 / 低权益基金回 BOND/default,
    不硬取少数权益腿,如 中债*80%+沪深300*20% → None 而非沪深300)→ 否则剥权重 + 装饰返回主指数名。
    提取名仍过 _resolve_index_name 的 smartbox + domestic 守门 + 命中名校验,坏名自然被拒。"""
    if not text:
        return None
    norm = text.replace("＋", "+").replace("×", "*").replace("✕", "*")
    best_seg, best_weight = None, -1.0
    for seg in norm.split("+"):
        seg = seg.strip()
        if not seg:
            continue
        m = re.search(r"\*?\s*([\d.]+)\s*%", seg)
        weight = float(m.group(1)) if m else 100.0
        if weight > best_weight:
            best_seg, best_weight = seg, weight
    if best_seg is None:
        return None
    # 主权重腿是债/现金,或权益主腿占比不足 → None(债/现金主导,不硬取权益腿)
    # 现金流指数是权益腿；只从噪声检测中剥该因子词，仍拒绝真实现金/债/利率腿。
    noise_text = best_seg.replace("现金流", "")
    if any(k in noise_text for k in _BENCHMARK_NOISE) or best_weight < _BENCHMARK_PRIMARY_MIN:
        return None
    nm = re.sub(r"\*?\s*[\d.]+\s*%.*$", "", best_seg).strip()
    for w in _BENCHMARK_STRIP:
        nm = nm.replace(w, "")
    return nm.strip() or None


def resolve_anchor(code, name="", *, fetcher=None):
    """解析单只基金的对口 anchor(纯解析,**不读写缓存**,会触网)。返回 strategy dict 或 None。

    分层:F10 跟踪标的 → (miss)F10 业绩比较基准提主指数 → smartbox → domestic 守门。
    None = 无跟踪标的且无可用基准 / 非 A 股 domestic / 命中名校验不过 → 调用方回落关键字兜底。
    任一上游请求失败时 fetcher 抛 `AnchorLookupUnavailable`,这里原样上抛,由调用方决定保留旧结果。
    """
    fetcher = fetcher or FETCHER
    source = "f10"
    tracking = fetcher.fetch_fund_tracking_index(code)
    if not tracking:
        # v1.7.4:跟踪标的缺失(主动型基金)→ 退抓业绩比较基准,提主指数腿作补充源。
        tracking = extract_primary_index_from_benchmark(fetcher.fetch_fund_benchmark(code))
        source = "f10_benchmark"
        if not tracking:
            return None
    qt, candidate_pairs = _resolve_index_name(tracking, fetcher)
    if not is_domestic_qt(qt):
        return None
    pairs = [(c, nm) for c, nm in candidate_pairs if c != qt]
    return {
        "algo_id": "INDEX",
        "anchor": qt,
        "desc": f"{tracking}跟踪",
        "anchor_source": source,
        "tracking": tracking,
        # v1.8.0:同次响应顺手收的影子锚候选(去主锚、domestic);落盘供锦标赛试跑,不入热路径 strategy。
        "candidates": [c for c, _ in pairs],            # qt 列表(进报价池)
        "candidate_names": {c: nm for c, nm in pairs},  # qt→命中名(「值得切到 X」显示名)
    }


def _entry_to_strategy(ent):
    """缓存条目 → strategy dict(**逐字段清洗**)。条目非 dict / 无有效锚 → None。

    v1.9.24 round-7:`not ent` 只挡 None 与空表,非 dict 会在下一行 `.get` 抛 AttributeError。
    `_load` 已在入口滤掉非 dict 条目,这里仍守 —— 本函数也被 `get_resolved_anchor` 与测试
    直接喂条目,守门放在函数自身才是可复用的契约(容器级守门三层之二)。
    round-8:字段级清洗补齐(见上方 `_clean_str` 段注释)。**anchor 不做 strip** —— 它是身份键,
    带空白的锚本就该被判非法回落,strip 反而会把它「洗成合法」;desc / tracking 是展示与名称
    比较用,strip 无副作用(下游 `_norm_index_name` 本就要 strip)。
    round-10:anchor 补 **domestic fullmatch**(见下方注释)。
    """
    if not isinstance(ent, dict):
        return None
    anchor = ent.get("anchor")
    # ★ v1.9.25 codex round-10 P2:只判「非空字符串」不够 —— 本模块**通篇承诺只产 A 股
    # domestic 锚**(`resolve_anchor` 自己就是 `if not is_domestic_qt(qt): return None`),
    # 所以缓存里出现非 domestic 锚只可能是被改过。原写法把 `usINX` / `hkHSI` 放行,实测:
    # `get_resolved_anchor` 零触网按 30 天真命中返回,monitor 收下并**自动换锚、还标成权威 f10**;
    # 连 `bogus` 这种 monitor 会拒的串也照样把后台重解析挡住 30 天(不变量③)。
    if not is_domestic_qt(anchor):
        # 不变量④「不静默」:拒绝要留 log(去重后,`_load` 每轮被调 N 次)。
        # anchor 缺失 / None 是**正常解析 miss**(写 miss 时明确落 `"anchor": None`),不告警。
        if anchor is not None:
            _warn_dirty_cache_once(
                "anchor", "锚解析缓存 anchor 非 A 股 domestic 码(%r),该条目按不可用处理", anchor)
        return None
    tracking = _clean_str(ent.get("tracking"))
    # isinstance 必须先行:`{} in frozenset` 会抛 TypeError(unhashable),守门自己成崩点 ——
    # 与本轮其余脏值同一课,集合成员检查对「不可哈希的脏值」并不安全。
    source = ent.get("anchor_source")
    if source is None or source == "":
        # **只有**缺字段 / None / 空串算老 schema 条目(该字段是 anchor_source 上线后才写的),
        # 按既有默认当 f10 —— 这是本函数一直以来的行为,不改。
        # ★ round-10 P2:原写法 `if not source` 用了泛化 truthiness,把 False / 0 / [] / {}
        # 一起当成「缺字段」放行 —— 实测这四种值同样被改标成 f10 并触发换锚。falsy ≠ 缺失。
        source = "f10"
    elif not (isinstance(source, str) and source in _VALID_ENTRY_SOURCES):


        _warn_dirty_cache_once(
            "source", "锚解析缓存 anchor_source 非法(%r),该条目按不可用处理", source)
        return None
    return {
        "algo_id": "INDEX",
        "anchor": anchor,
        "desc": _clean_str(ent.get("desc")) or f"{tracking or anchor}跟踪",
        "anchor_source": source,
        "tracking": tracking,
    }


def peek_resolved_anchor(code):
    """纯读缓存,**绝不触网**(monitor 热路径 `_resolve_strategy` 专用)。返回 strategy 或 None。"""
    return _entry_to_strategy(_load().get(code))


def peek_all_resolved():
    """一次性读全表(纯读缓存,**绝不触网**)。返回 {code: strategy},只含已解析出有效锚的条目。

    v1.7.9:web 聚合层批量用;monitor 策略初始化也每轮读取一次本快照 —— 两者都需给多只
    基金判定解析锚,避免 per-fund `peek_resolved_anchor` 多次读盘(`_load` 每次读文件)。
    **domestic 守门**:正常写入路径已只落 A 股 domestic 锚,但这里再过一道 `is_domestic_qt`——
    缓存被手工污染(写入非 domestic / 脏 qt)时不让无效锚冒充「值得切到 X」建议。

    v1.9.24 round-6 扫同类:该守门声称防「缓存被手工污染」,但 `or ""` 只挡 falsy ——
    脏类型 qt 会让 `re.match` 抛 TypeError,守门本身成了崩点(与 `monitor._is_valid_anchor`
    同根因)。故先 isinstance。
    """
    out = {}
    for code, ent in _load().items():
        strat = _entry_to_strategy(ent)
        if strat is None:
            continue
        anchor = strat.get("anchor")
        if is_domestic_qt(anchor):
            out[code] = strat
    return out


def _entry_candidates(ent, *, exclude=None):
    """从缓存条目取影子锚候选:domestic 守门 + 去重 + 排除当前已应用锚(exclude)。纯派生,无 IO。

    v1.9.24 round-6:candidates 同样来自可手改的缓存文件,**元素** isinstance 先行(同上一函数)。
    round-7:**容器本身**也可能脏 —— `{"candidates": 123}` 让 for 抛 TypeError、条目非 dict 让
    `.get` 抛 AttributeError。故先判 list/tuple;str 也不放行(逐字符迭代会静默产出垃圾候选)。
    """
    cands = ent.get("candidates") if isinstance(ent, dict) else None
    if not isinstance(cands, (list, tuple)):
        return []
    out = []
    seen = set()
    for qt in cands:
        if is_domestic_qt(qt) and qt != exclude and qt not in seen:
            seen.add(qt)
            out.append(qt)
    return out


def _entry_candidate_names(ent):
    """从缓存条目取影子候选 `{qt: 命中名}`,**只保留 domestic qt → 非空字符串**。纯派生,无 IO。

    v1.9.24 round-7:原先批量版与单基金版(后者已于 2026-10 删除)两个 peek 各写一遍且口径不一,
    单基金版遇脏类型(`{"candidate_names": 123}`)抛 TypeError。合并到此单一真源(容器级守门三层之三)。
    round-8:值也要清洗 —— 脏值经 `promotion` 的 `candidate_names.get(qt) or qt` 进
    `_norm_index_name`,`.strip()` 抛 AttributeError 打崩晋升评估。键按 `_entry_candidates`
    同口径过 domestic 正则(名只可能来自 `resolve_anchor` 的 domestic 候选,两处必须一致)。
    """
    names = ent.get("candidate_names") if isinstance(ent, dict) else None
    if not isinstance(names, dict):
        return {}
    out = {}
    for qt, nm in names.items():
        nm = _clean_str(nm)
        if nm and is_domestic_qt(qt):
            out[qt] = nm
    return out


def peek_all_shadow_candidate_names():
    """一次性读全表的影子候选 `{code: {qt: 命中名}}`(**绝不触网**)。web 聚合层批量给「值得切到 X」
    填显示名,避免 per-fund 读盘。无 candidate_names 的条目不进结果。"""
    out = {}
    for code, ent in _load().items():
        names = _entry_candidate_names(ent)
        if names:
            out[code] = names
    return out


def peek_all_shadow_candidates(applied=None):
    """一次性读全表的影子锚候选(**绝不触网**)。返回 `{code: [qt, ...]}`,只含有候选的条目。

    applied:`{code: 当前已应用锚}`,逐只把当前锚从候选里剔掉(避免「试跑当前锚」无意义)。
    monitor 热路径 / web 聚合批量用,避免 per-fund 多次读盘。
    """
    applied = applied or {}
    out = {}
    for code, ent in _load().items():
        cands = _entry_candidates(ent, exclude=applied.get(code))
        if cands:
            out[code] = cands
    return out


def get_resolved_anchor(code, name="", *, fetcher=None, now=None, force=False, delay=0.0):
    """读缓存优先;miss / 过期则带外解析并落盘。返回 strategy dict 或 None。

    上游请求失败(`AnchorLookupUnavailable`)时不覆盖有效旧解析:返回旧 strategy、记 `failed_at`
    退避 1 天,之后不论原命中 TTL 是否到期都重试;没有有效旧解析才写 miss。确认没有(返回 None)
    仍按原逻辑写 miss、清空候选。

    **会触网**——给带外 refresh / 加基金用,monitor 热路径勿调(用 `peek_resolved_anchor`)。
    网络在锁外执行,避免长持跨进程事务锁。
    delay:真触网后 sleep 秒数(缓存命中提前 return 不等),供批量限速,默认 0 不限速。
    """
    now = time.time() if now is None else now
    if not force:
        with _resolve_lock():
            ent = _load().get(code)
        if ent:
            # ★ v1.9.25 codex round-9 P2(不变量③「不自锁」):命中判定必须**后验** ——
            # 原写法先按原始 `ent["anchor"]` 的 truthy 选 TTL、再返回可能是 None 的
            # `_entry_to_strategy(ent)`。脏但非空的 anchor(dict/list/int/非法 source)
            # 会被当成 30 天 hit 却产不出策略:返回 None、触网 0 次,**自动修复被这条坏
            # 条目锁死整整一个 TTL**。改成先算 strategy,再据其决定命中语义:
            #   strat 非 None            → 真命中,长 TTL(_TTL_HIT)
            #   strat None 且 anchor 为空 → 正常解析 miss,短 TTL(_TTL_MISS,24h 内不重试)
            #   strat None 但 anchor 非空 → 脏条目,一律不认命中 → 立刻走下面重解覆盖
            strat = _entry_to_strategy(ent)
            # round-10 P2:正常 miss **只认 anchor 缺失 / None**(`get_resolved_anchor` 写 miss
            # 时明确落 `"anchor": None`)。原写法 `not ent.get("anchor")` 又是泛化 truthiness,
            # 会把 "" / 0 / False / [] 这些篡改痕迹当成正常 miss、白等 24h 才修。
            # 上次复核时上游失败、沿用了旧结果:有效 failed_at 优先于命中 TTL —— 1 天内不再触网,
            # 过了就重试,哪怕原 30 天 TTL 还没到(force 复核失败即是此情形);成功写回新条目即清除。
            # 脏 failed_at 由 `_entry_time` 判 None,回到下面的常规 TTL。
            failed_at = _entry_time(ent, "failed_at", now) if strat is not None else None
            if failed_at is not None:
                if now - failed_at < _TTL_MISS:
                    return strat
            elif strat is not None or ent.get("anchor") is None:
                ttl = _TTL_HIT if strat is not None else _TTL_MISS
                # ts 同样来自可手改文件:脏类型让 `now - ts` 抛 TypeError、Infinity 让
                # `now - inf < ttl` 恒真而永久命中,判据统一收在 `_entry_ts`。
                ts = _entry_ts(ent, now)
                if ts is not None and now - ts < ttl:
                    return strat
    # 缓存 miss 后解析可能已触网；即使解析或落盘抛异常也必须完成限速。
    # 命中缓存的路径已在上方返回，不会在这里空等。
    try:
        try:
            strat = resolve_anchor(code, name, fetcher=fetcher)  # 锁外触网
        except AnchorLookupUnavailable as exc:
            return _keep_after_lookup_failure(code, now, exc)
        with _resolve_lock():
            cache = _load()
            if strat is None:
                kept = _keep_after_confirmed_miss(cache, code, now)
                if kept is not None:
                    return kept
            cache[code] = {
                "anchor": strat["anchor"] if strat else None,
                "desc": strat["desc"] if strat else None,
                "tracking": strat.get("tracking") if strat else None,
                "anchor_source": strat.get("anchor_source") if strat else None,
                # v1.8.0:影子锚候选(同次响应顺手收);解析 miss 时清空,不留陈旧候选。
                "candidates": strat.get("candidates") or [] if strat else [],
                "candidate_names": strat.get("candidate_names") or {} if strat else {},
                "ts": now,
            }
            _save(cache)
        return strat
    finally:
        if delay:
            time.sleep(delay)  # 触网路径无论解析/写盘成败，均先限速再交给上层重试。


def _keep_after_confirmed_miss(cache, code, now):
    """v1.15.3(11-10 审查 P2):解析正常返回「没找到」时的撤销条件。持锁调用。

    已有有效旧解析 → 保留旧锚、来源与影子候选,记 `miss_since`(首次落空时刻)与 `failed_at`(1 天后再复核),
    返回旧 strategy;只有从首次落空起连续 `_MISS_REVOKE_AFTER`(14 天)每次复核都没找到,才返回 None 让调用方写 miss。
    smartbox 偶发搜不到、F10 一时没给跟踪标的,都不该把已经解析好的具体锚清掉。"""
    ent = cache.get(code)
    previous = _entry_to_strategy(ent)
    if previous is None:
        return None
    miss_since = _entry_time(ent, "miss_since", now)
    if miss_since is None:
        miss_since = now
    if now - miss_since >= _MISS_REVOKE_AFTER:
        logger.warning("锚解析连续 %d 天没找到(%s),撤销上次解析 %s", _MISS_REVOKE_AFTER // 86400,
                       code, previous["anchor"])
        return None
    kept = dict(ent)
    kept["miss_since"] = miss_since
    kept["failed_at"] = now
    if _entry_ts(ent, now) is None:
        kept["ts"] = now        # 顺手修掉脏 ts(非数字 / 非有限 / 远期),不让它留在盘上
    cache[code] = kept
    _save(cache)
    logger.warning("锚解析这次没找到(%s),保留上次有效解析 %s(首次落空 %s 起满 %d 天才撤销)", code,
                   previous["anchor"], time.strftime("%Y-%m-%d", time.localtime(miss_since)),
                   _MISS_REVOKE_AFTER // 86400)
    return previous


def _keep_after_lookup_failure(code, now, exc):
    """上游请求失败不等于确认没有跟踪标的。已有有效解析时原样保留锚、来源与影子候选,只记
    `failed_at` 供 1 天退避,并返回旧 strategy;没有有效旧解析时照旧写 miss(同样 1 天后重试)。"""
    with _resolve_lock():
        cache = _load()
        ent = cache.get(code)
        previous = _entry_to_strategy(ent)
        if previous is not None:
            kept = dict(ent)
            kept["failed_at"] = now
            cache[code] = kept
        else:
            cache[code] = {
                "anchor": None, "desc": None, "tracking": None, "anchor_source": None,
                "candidates": [], "candidate_names": {}, "ts": now, "failed_at": now,
            }
        _save(cache)
    if previous is not None:
        logger.warning("锚解析上游失败(%s),保留上次有效解析 %s:%s", code, previous["anchor"], exc)
    else:
        logger.info("锚解析上游失败(%s),暂无有效旧解析,按 miss 退避:%s", code, exc)
    return previous


def refresh_holdings_anchors(fund_list, *, fetcher=None, now=None, force=False, delay=_REFRESH_FETCH_DELAY):
    '带外批量刷新持仓 anchor 解析缓存。返回 {code: strategy|None}。'
    out = {}
    for item in fund_list:
        code = item.get("code")
        if not code:
            continue
        out[code] = get_resolved_anchor(
            code, item.get("name", ""), fetcher=fetcher, now=now, force=force, delay=delay
        )
    return out
