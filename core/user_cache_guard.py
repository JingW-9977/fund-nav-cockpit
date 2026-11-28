"""user_cache.json 整体覆盖写的**陈旧 writer 守门** + fail-closed 可观测计数(v1.9.23 R4)。

## 为什么需要这一层

`UserStore.save_user_cache` 是**整体覆盖写**(见其 docstring:「文件小、单用户串行,不做 merge」)。
两条 writer 路径都是「读旧视图 → 中间做几百毫秒到数秒的网络 IO → 整体覆盖写」:

    core/engine/monitor.py::run_monitor
        with CACHE_LOCK:
            cache = load_cache()
            overlay_user_cache(cache, store.load_user_cache())   # ← 读旧 user_cache,此刻不持 store.lock
        prices = self._fetch_all_data(...)                       # ← 锁外网络往返
        user_map = self._save_cache_scrubbed(cache, store)        # ← 全局 entry 版本校验与提交
        save_user_cache_guarded(store, user_map, token)          # ← 用户锁内重读 funds 后整体覆盖

    web/fund_ops.py::_prefetch_buy_ljjz_locked
        cache = _overlaid_cache(store)                           # ← 读旧 user_cache(锁外)
        ... extract_user_fields(cache) ...                       # ← LJJZ 网络抓取在调用方、更早
        with store.lock: store.save_user_cache(user_map)         # ← 整体覆盖

其余两个 `save_user_cache` 调用点**不需要**守门,已逐个核过:
  - `web.fund_ops.invalidate_intraday_pnl_snapshot`:读-改-写全在 `store.lock` 内、中间无 IO,
    本身就是原子事务;
  - `core.migrate_multi_user._split_user_private_cache`:一次性迁移,serve 前 / 脚本入口单线程跑
    (锁序注释见 `monitor.run_monitor`),且用 `setdefault` 合并而非整体替换。

读在 `store.lock` **外**、写是**整体覆盖**,中间隔着全部网络往返。于是有两类丢更新:

1. **删除复活**:窗口期内用户删了基金 + 清了它的 user_cache entry,在途 writer 手上的旧
   user_map 仍含该 code,整体覆盖把它写回来 —— 「删了又回来」。
2. **字段级丢更新(更隐蔽,且用户可见错金额)**:窗口期内用户加仓/减仓,
   `web.fund_ops.invalidate_intraday_pnl_snapshot` 删掉该基金的 `intraday_pnl_snapshot`;
   code 仍然存在,任何「按当前 code 过滤」的守门都会放行;在途 writer 把旧快照整体覆盖回来。
   旧快照冻结的是**变动前份额**下的当日预估收益绝对值,`/api/portfolio` 会照它展示
   「一个你已不再持有那么多份的金额」(该风险由 `invalidate_intraday_pnl_snapshot` 的
   docstring 自己写明)。

所以守门**不能只按 code 过滤**,必须比对「我读视图那一刻的 funds 完整状态」与「我要落盘这一刻
磁盘上的 funds 完整状态」——不一致就整轮放弃(fail-closed),把这一轮的旧 user_map 丢掉,
等下一轮用新视图重算。放弃的只是 user_cache 那一次写;全局 cache(误差表等)在
`_save_cache_scrubbed` 里已先行落盘,不受影响。

3. **对方字段被旧视图冲掉(v1.12.58)**:funds 没变、token 一致时，两条 writer 仍会互相覆盖对方在窗口期
   写入的字段(monitor 的旧视图冲掉预取刚落的 `div_events`)。故整体覆盖时只采用本 writer 负责的字段
   (`WRITER_OWNED_FIELDS`),其余字段在 `store.lock` 内取磁盘当前值。

## 与 web.services.monitor_service._fund_list_key 的关系(**不是**双真源)

两者**不同命名、不同契约,故意各自独立**:

- `_fund_list_key`(web):问「上次算的 monitor 结果还能不能复用」。它只含 (code, shares, cost),
  因为读缓存复用只关心这三个量。
- `fund_state_token`(core,本模块):问「我手上的这份视图是否已经过期」。
  `web.fund_ops._collect_buy_dates` 实际依赖 `history[].date/type/shares`、`created`、`shares`、
  以及 pending/failed/legacy 卖出字段 —— history 增删一条而总份额不变时,窄指纹**纹丝不动**,
  陈旧 prefetch 照样覆盖。所以这里必须是**完整状态**指纹。

web 侧那个保持原样,不要改、不要互相复用。

## ★ 投影对齐:两侧必须是同一份 funds 视图(v1.9.23 R5 codex 第一轮修复)

writer 手上的 `fund_list` 是 **加载边界的读取视图**(`FundTable.views`,v1.12.23 前为 `sanitize_fund_list` 净化视图,两者逐位相同)(web 三个 service 的读取
入口都过 `sanitize_fund_list`),而守门在锁内重读的 `store.load_funds()` 是**磁盘原始视图**。
两者是不同投影:只要盘上存在一条脏行(缺 name 被兜底成 code / 非 dict 或坏 code 被过滤),
token 必然不等 → **每轮**都判成并发变化 → `intraday_pnl_snapshot` 与 `buy_ljjz`
**永久** stale_state_skip 写不进去,且 health 连续三轮后会把原因误报成「并发持仓变化」,
排障直接被带偏。

所以 capture 侧与锁内重读侧都走 `projected_fund_state_token`(内部调
`core.funds_schema.project_fund_list`,**同一个函数、同一份投影**,不各写一份;它与 `FundTable.views` 共用 `view_row`,
逐位相同由构造保证)。
投影幂等,所以调用方是否已净化都不影响结果。要注意保住的能力:

  - 用户把 name 真填对 / 把坏 code 修好 → 投影结果变 → token 变 → 照常保护(修复也是变化);
  - shares / cost / history / created / pending 任何变化 → 投影原样透传 → token 变;
  - 只有「同一份脏数据的确定性变换」不再制造假变化 —— 那正是这次要消掉的东西。

## token 语义(deep-freeze 规则,逐条有实测依据)

    bool           -> ("bool", 原值)      # 带类型标签 + 保留原值
    int            -> ("num", Decimal(v))
    有限 float     -> ("num", Decimal(str(v)))
    有限 Decimal   -> ("num", v)
    str            -> ("str", v)          # 数字字符串**不**自动数值化
    None           -> ("none",)
    NaN / Inf      -> FundStateTokenError(fail-closed)
    dict           -> ("dict", 按 key 排序后递归冻结的 tuple)
    list           -> ("list", 保持顺序递归冻结的 tuple)
    其他运行时类型 -> FundStateTokenError(fail-closed)

**为什么必须带类型标签,而不是「统一丢给 core.money.D()」**(实测):

- `Decimal("100") == Decimal("100.00")` → True(hash 也一致)。所以数值统一成 Decimal
  能消掉「磁盘往返带来的尾随零差异」这种假变化。
- `Decimal("0.1") == 0.1` → **False**。所以 float 必须归一成 `Decimal(str(v))`,不能保留原类型。
- `True == Decimal("1")` → **True**。所以 bool 必须带 `"bool"` 标签隔离,否则 True 与 1 撞。
- `core.money.D(True)` 与 `D(False)` **都返回 Decimal("0")**(D 显式排除 bool)。所以 bool 必须
  **保留原值**,不能「加个标签再过 D()」—— 那样 True/False 会互相碰撞。
- `D()` 还会把 NaN/Inf/非法字符串/未知类型**静默兜底成 0**(只 log 不抛),与本 token 的
  fail-closed 契约正相反。所以不能把值直接丢给 `D()`,必须按上面的规则分类。

**不做无差别量化**:`config.load_funds_at` 只对金额域键表列名的字段转 Decimal 且**不统一量化**,
`monitor` 里 `D(item.get("shares"))` 也不传 `PLACES_SHARES` —— 旧数据的额外精度**目前实际参与计算**。
若 token 把 100.001 和 100.00 都量化成 100.00,反而会漏掉真实的状态变化。故一律保留原精度。

## fail-closed 的可观测性

守门本身也要被守:token 若有假阳性,每轮都放弃 → `intraday_pnl_snapshot` 永不更新 →
v1.5.0 那个「官方净值公布后仍能显示盘中预估收益」的功能**静默失效且不报任何错**。
所以本模块按 用户(scope) × writer × 原因 维护计数(`stats_snapshot` 可读)。按连续次数升级告警的逻辑原在
`web.services.health_service`,已随 v1.12.62 删除 /api/health/data 移除;现无在线消费方,计数保留供排障与测试,
告警只有 `_warn` 的按时间限频。
计数只有数字与时间戳,**不含 token、diff、基金代码或任何原始基金数据**。
"""
import logging
import math
import time
from decimal import Decimal
from threading import Lock
from typing import Any

from core.config import FUNDS_STATUS_OK
from core.funds_schema import addressable_codes, matching_cache_keys, project_fund_list
from core.money import is_dirty_zero
from core.user_store import USER_PRIVATE_CACHE_FIELDS, require_store

logger = logging.getLogger(__name__)

# ── writer 维度 ────────────────────────────────────────────────────────────
WRITER_MONITOR = "monitor"      # core.engine.monitor.run_monitor 尾部整体覆盖
WRITER_PREFETCH = "prefetch"    # web.fund_ops._prefetch_buy_ljjz_locked 整体覆盖
WRITER_DELETE = "delete"        # web.services.fund_service 删除后的 user_cache 清理
WRITERS = (WRITER_MONITOR, WRITER_PREFETCH, WRITER_DELETE)

# v1.12.58:两条整体覆盖 writer 各自只负责一部分私有字段 —— monitor 写盘中快照，预取写买入日累计净值与
# 持有期分红记录。落盘时只采用本 writer 负责的字段，其余字段在 store.lock 内取磁盘当前值：否则 writer
# 开头读到的旧视图会冲掉对方期间写入的新值(分红记录被旧 monitor 视图覆盖 → 下一轮重取 → 首页金额依据
# 来回变化)。未登记的 writer 维持整体覆盖。两组合起来须恰为 USER_PRIVATE_CACHE_FIELDS(测试钉住)。
WRITER_OWNED_FIELDS = {
    WRITER_MONITOR: ("intraday_pnl_snapshot",),
    WRITER_PREFETCH: ("buy_ljjz_map", "buy_ljjz_info", "div_events"),
}

# ── 放弃/失败原因(三类,互斥)──────────────────────────────────────────────
REASON_STALE_STATE = "stale_state_skip"        # 发现真实并发变化,正常保护(单次不算故障)
REASON_TOKEN_ERROR = "token_error"             # token 构造失败,立即 warning
REASON_WRITE_ERROR = "user_cache_write_error"  # 落盘(或落盘前读权威 funds)失败,立即 warning
REASONS = (REASON_STALE_STATE, REASON_TOKEN_ERROR, REASON_WRITE_ERROR)

OUTCOME_SAVED = "saved"

# 嵌套深度上限:funds.json 真实结构最深约 3~4 层(fund → history → row → 值)。
# 给到 32 远超真实需要,只用于把病态结构变成 FundStateTokenError 而不是 RecursionError。
_MAX_DEPTH = 32

# 同 key 的重复 warning 最短间隔(秒)。首次触发一定立即打,之后限频防刷屏。
WARN_MIN_INTERVAL_SEC = 300.0

_NONE_TOKEN = ("none",)


class FundStateTokenError(ValueError):
    """token 构造失败(NaN/Inf、未知运行时类型、非 str 的 dict 键、嵌套过深)。

    调用方一律 fail-closed:放弃本轮 user_cache 整体覆盖写,而不是「猜一个 token 继续写」。
    """


class _TokenUnavailable:
    """`capture_fund_state_token` 构造失败时返回的哨兵(已计数 + 已 warning)。

    单独一个类型而不是 None:None 在比较里太容易被误当成「合法 token」,哨兵能让
    `save_user_cache_guarded` 用 `is` 精确识别并直接 fail-closed。
    """

    __slots__ = ()

    def __repr__(self):
        return "<TOKEN_UNAVAILABLE>"


TOKEN_UNAVAILABLE = _TokenUnavailable()

# ── 计数状态(进程内;单 worker 部署,与 CACHE_LOCK/READ_CACHE 同一假设)──────
_STATS_LOCK = Lock()
_STATS: dict[tuple[str, str], dict] = {}

_WARN_LOCK = Lock()
_WARN_LAST: dict[str, float] = {}


# ══ token ═════════════════════════════════════════════════════════════════


def _freeze(value: Any, depth: int = 0):
    """按模块 docstring 的 deep-freeze 规则把任意值冻结成可比较/可哈希的 tuple。"""
    if depth > _MAX_DEPTH:
        raise FundStateTokenError(f"结构嵌套超过 {_MAX_DEPTH} 层")
    if value is None:
        return _NONE_TOKEN
    # bool 必须在 int 之前判(它是 int 子类),且**保留原值** —— 见模块 docstring 的 D() 塌缩点。
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, int):
        return ("num", Decimal(value))
    if isinstance(value, float):
        if not math.isfinite(value):
            raise FundStateTokenError("遇到非有限 float(NaN/Inf)")
        # str() 中转:Decimal(0.1) 会带二进制漂移,与 Decimal("0.1") 不等。
        return ("num", Decimal(str(value)))
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise FundStateTokenError("遇到非有限 Decimal(NaN/Inf)")
        # ★ v1.9.23 codex R20-P2#1:洗数兜出的 DirtyDecimal(0) 与合法 Decimal("0")
        # 必须是**不同** token —— 窗口期用户把非法值显式修成 0 时,槽位从 dirty-0
        # 变 legit-0,token 不变的话陈旧 writer 看不见这次修复,违反「修复也必须
        # 改变 token」的契约。
        kind = "num_dirty" if is_dirty_zero(value) else "num"
        return (kind, value)
    if isinstance(value, str):
        # 数字字符串**不**自动数值化:"0.1" 与 0.1 是两种磁盘形态,变化必须可见。
        return ("str", value)
    if isinstance(value, dict):
        keys = []
        for k in value:
            if not isinstance(k, str):
                raise FundStateTokenError(f"dict 键非 str(实际 {type(k).__name__})")
            keys.append(k)
        keys.sort()
        return ("dict", tuple((k, _freeze(value[k], depth + 1)) for k in keys))
    if isinstance(value, list):
        return ("list", tuple(_freeze(v, depth + 1) for v in value))
    raise FundStateTokenError(f"未知运行时类型 {type(value).__name__}")


def fund_state_token(fund_list):
    """把整份持仓列表冻结成完整状态 token。构造失败抛 `FundStateTokenError`(fail-closed)。

    口径:**整份 funds 视图**,含顺序 —— 语义是「我手上的视图是否已过期」,重排也算过期
    (代价仅为放弃一轮 user_cache 写,下一轮自愈)。
    """
    if not isinstance(fund_list, list):
        raise FundStateTokenError(f"fund_list 应为 list(实际 {type(fund_list).__name__})")
    return _freeze(fund_list)


def projected_fund_state_token(fund_list):
    """**守门两侧唯一入口**:先过 `core.funds_schema.project_fund_list`(与 `FundTable.views` 同一份单行视图),再 deep-freeze。

    capture 侧拿的是 web 的净化视图、锁内重读侧拿的是磁盘原始视图 —— 两边都调本函数,
    才落在同一投影上比较(见模块 docstring「投影对齐」)。投影幂等,重复投影无副作用。

    非 list 仍**先** fail-closed 抛错,不走投影的「整份损坏 → 空视图」降级:
    那是给业务读取用的兜底,守门这边把「funds 整份损坏」静默当成空持仓去比,
    等于允许在损坏态上整体覆盖 user_cache。
    """
    if not isinstance(fund_list, list):
        raise FundStateTokenError(f"fund_list 应为 list(实际 {type(fund_list).__name__})")
    return fund_state_token(project_fund_list(fund_list))


def capture_fund_state_token(fund_list, *, scope: str, writer: str):
    """`projected_fund_state_token` 的安全版:失败不抛,记 token_error + warning,返回哨兵。

    调用点:writer 拿到「本轮实际使用的 fund_list」之后立刻调。
    ★ monitor 必须在**自身 pending 结算之后**调 —— 结算合法改写了 funds.json,拿结算前的
      token 去比会把自己的更新误判成并发变化,导致永远放弃写入。
    ★ 走投影版:调用方传净化视图还是原始列表都对齐到同一基线(见模块 docstring「投影对齐」)。
    """
    try:
        return projected_fund_state_token(fund_list)
    except Exception as e:
        # 兜到 Exception 而不只是 FundStateTokenError:本函数在 monitor 热路径上,
        # 任何意料外的构造异常都应该退化成「本轮不写 user_cache」,而不是把整轮 monitor 打挂。
        record_failure(scope, writer, REASON_TOKEN_ERROR)
        _warn(f"token:{scope}:{writer}",
              "user_cache 守门 token 构造失败(writer=%s),本轮放弃写入 user_cache: %s: %s",
              writer, type(e).__name__, e)
        return TOKEN_UNAVAILABLE


# ══ 守门写入 ═══════════════════════════════════════════════════════════════


def save_user_cache_guarded(store, user_map, expected_token, *, writer: str) -> str:
    """守门版 `store.save_user_cache`:确认视图未过期才整体覆盖,否则 fail-closed 放弃。

    流程(全程持 `store.lock`,与 `monitor._try_settle_pending` 的「锁内重读权威 funds」同款):
      1. 重读当前权威 funds.json,过**同一份 sanitizer 投影**后算 token
         (口径必须与 capture 侧一致,见模块 docstring「投影对齐」);
      2. 与调用方传入的「本轮视图 token」比对 —— 不一致 = 期间有并发写,放弃本轮整体覆盖;
      3. 一致才按**当前有效 code** 过滤 user_map(顺带清掉此前遗留的孤儿 entry),再整体覆盖。

    返回 `OUTCOME_SAVED` 或三种原因枚举之一(`REASON_*`),调用方通常无需分支处理。
    全局 cache 的误差表不受影响:`_save_cache_scrubbed` 先落全局、再写 user_map,
    这里放弃的只是后者。
    """
    scope = getattr(store, "username", "") or ""
    if expected_token is TOKEN_UNAVAILABLE:
        # capture 阶段已计数 + 已 warning,这里不重复记,只保证不写盘。
        return REASON_TOKEN_ERROR
    if expected_token is None:
        # 漏传/传错(合法 token 恒为 tuple)。不静默当成「永远不匹配」——那会退化成
        # 每轮都跳过、且计成 stale_state_skip,把误用伪装成并发保护。
        record_failure(scope, writer, REASON_TOKEN_ERROR)
        _warn(f"none:{scope}:{writer}",
              "user_cache 守门收到空 token(writer=%s),本轮放弃写入(调用方漏传?)", writer)
        return REASON_TOKEN_ERROR
    with store.lock:
        try:
            fresh, funds_status = store.load_funds_with_status()
        except Exception as e:  # 读权威 funds 失败 → 无法安全落盘,按写失败计
            record_failure(scope, writer, REASON_WRITE_ERROR)
            _warn(f"read:{scope}:{writer}",
                  "user_cache 守门读权威 funds 失败(writer=%s),本轮放弃写入: %s", writer, type(e).__name__)
            return REASON_WRITE_ERROR
        if funds_status != FUNDS_STATUS_OK:
            # ★ v1.9.23 codex R10-P1#5:此前拿 `store.load_funds()`,状态被丢掉 ——
            # funds.json 整个损坏时 loader 退化成 `[]`,capture 侧(writer 的视图同样
            # 来自 loader)也是空投影,两侧 token **相等** → 守门放行 → 按
            # `addressable_codes([]) = ∅` 过滤 → **user_cache 被整体裁成空表**,
            # 与本模块 docstring 的 fail-closed 契约正相反(投影版 token 对非 list
            # 的抛错防的是同一件事,但损坏在 loader 里就被折叠掉了,到不了那道闸)。
            # 权威 funds 处于损坏态 = 「读权威失败」的结构版,同按写失败计。
            record_failure(scope, writer, REASON_WRITE_ERROR)
            _warn(f"broken:{scope}:{writer}",
                  "user_cache 守门:权威 funds 处于损坏态(%s,writer=%s),"
                  "拒绝在损坏视图上整体覆盖写", funds_status, writer)
            return REASON_WRITE_ERROR
        try:
            # ★ 与 capture 侧同一个函数、同一份投影 —— 磁盘原始视图 vs 净化视图的口径差
            #   会让每轮都误判 stale(见模块 docstring「投影对齐」)。
            current_token = projected_fund_state_token(fresh)
        except Exception as e:  # 同 capture:意料外异常也退化成 fail-closed,不打挂调用方
            record_failure(scope, writer, REASON_TOKEN_ERROR)
            _warn(f"token:{scope}:{writer}",
                  "user_cache 守门 token 构造失败(writer=%s,权威 funds 侧),本轮放弃写入: %s: %s",
                  writer, type(e).__name__, e)
            return REASON_TOKEN_ERROR
        if current_token != expected_token:
            record_failure(scope, writer, REASON_STALE_STATE)
            # 正常保护,不是故障:跳过只记 info 与计数,不 warning(原「连续多次由 health 升级」已随 v1.12.62 删除)。
            logger.info("user_cache 守门:发现并发持仓变化(writer=%s),放弃本轮陈旧整体覆盖", writer)
            return REASON_STALE_STATE
        # 有效 code 仍取**锁内重读的权威 fresh** 的原始行(不取投影副本),但判据必须复用
        # sanitizer 的同一份 —— v1.9.23 codex R2:旧写法
        # `{item.get("code") for item in fresh if isinstance(item, dict) and item.get("code")}`
        # 是**近似判据**,code 为 list / dict 时 truthy 却不可哈希,集合推导直接抛
        # TypeError: unhashable type;而这行在下面 try 之外,会把 monitor / prefetch 整个打挂
        # (token 投影那一侧反而是对的,只有这里漏网)。
        # addressable_codes 的后置契约保证每个 code 都是非空 str,恒可哈希。
        valid_codes = addressable_codes(fresh)
        owned = WRITER_OWNED_FIELDS.get(writer)
        if owned is not None:
            try:
                user_map = _merge_owned_fields(user_map or {}, store.load_user_cache(), owned)
            except Exception as e:  # 读不到对方字段的当前值 → 无法安全合并，同按写失败计
                record_failure(scope, writer, REASON_WRITE_ERROR)
                _warn(f"merge:{scope}:{writer}",
                      "user_cache 守门读当前私有字段失败(writer=%s),本轮放弃写入: %s", writer, type(e).__name__)
                return REASON_WRITE_ERROR
        pruned = {
            code: fields for code, fields in (user_map or {}).items()
            if code in valid_codes
        }
        try:
            store.save_user_cache(pruned)
        except Exception as e:
            record_failure(scope, writer, REASON_WRITE_ERROR)
            _warn(f"write:{scope}:{writer}",
                  "user_cache 落盘失败(writer=%s),本轮放弃: %s", writer, type(e).__name__)
            return REASON_WRITE_ERROR
        record_success(scope, writer)
        return OUTCOME_SAVED


def _merge_owned_fields(user_map, disk_map, owned):
    """本 writer 负责的字段取 user_map(含删除:不在其中即删),其余私有字段取磁盘当前值;
    不在私有字段清单里的键(正常 extract 产不出)仍按 user_map 原样写，与整体覆盖时相同。"""
    merged = {}
    for code in set(user_map) | set(disk_map):
        mine = user_map.get(code)
        theirs = disk_map.get(code)
        mine = mine if isinstance(mine, dict) else {}
        theirs = theirs if isinstance(theirs, dict) else {}
        fields = {name: value for name, value in mine.items() if name not in USER_PRIVATE_CACHE_FIELDS}
        for name in USER_PRIVATE_CACHE_FIELDS:
            source = mine if name in owned else theirs
            if name in source:
                fields[name] = source[name]
        if fields:
            merged[code] = fields
    return merged


def purge_user_cache_entries(store, codes, *, writer: str = WRITER_DELETE) -> tuple[bool, list[str]]:
    """删除基金后清掉这些 code 的 user_cache entry。返回 (是否成功, 实际清掉的 code)。

    **调用方须已持有 `store.lock` 且已先把权威 funds.json 落盘**(顺序不可反:funds.json 是
    权威,这个顺序下失败的残留是无害孤儿;反过来先清 user_cache 再删 funds 失败,用户仍持有
    该基金却被抹掉盘中快照,是用户可感知的功能退化)。

    失败不抛:funds 已删,向上报「删除失败」会让用户重试并拿到 404。失败时记**限频** warning
    (不含原始用户数据)+ 计数。
    """
    if not codes:
        return True, []
    require_store(store)
    with store.lock:
        try:
            user_map = store.load_user_cache()
            # ★ v1.9.23 codex R10-P2#1:调用方(删除链)传的是**规范化** code,而
            # user_cache 的 key 是 `item["code"]` **原样值** —— 磁盘行写着 " 005827 "
            # 时按 exact key 删必然打空,孤儿 entry 留下。与
            # `invalidate_intraday_pnl_snapshot` 同一课(R9-P1#4):读侧做等价匹配,
            # 一个规范身份清掉所有等价原始 key,不迁移 cache。
            removed = []
            for c in codes:
                for k in matching_cache_keys(user_map, c):
                    user_map.pop(k, None)
                    removed.append(k)
            if not removed:
                return True, []
            store.save_user_cache(user_map)
        except Exception as e:
            scope = getattr(store, "username", "") or ""
            record_failure(scope, writer, REASON_WRITE_ERROR)
            _warn(f"purge:{scope}:{writer}",
                  "删除后 user_cache 清理失败(残留 %d 个孤儿 entry;funds.json 已是权威且已落盘,"
                  "持仓不受影响,孤儿 entry 由下次守门写入时剪掉): %s",
                  len(codes), type(e).__name__)
            return False, []
        record_success(getattr(store, "username", "") or "", writer)
        return True, removed


# ══ 计数 / 可观测 ══════════════════════════════════════════════════════════


def _blank_stats() -> dict:
    return {
        "last_success_ts": None,
        "consecutive_failures": 0,
        "last_reason": None,
        "reasons": {r: {"total": 0, "consecutive": 0, "last_ts": None} for r in REASONS},
    }


def _slot(scope: str, writer: str) -> dict:
    """调用方须持 _STATS_LOCK。"""
    key = (scope or "", writer)
    slot = _STATS.get(key)
    if slot is None:
        slot = _blank_stats()
        _STATS[key] = slot
    return slot


def record_failure(scope: str, writer: str, reason: str) -> None:
    """记一次放弃/失败。`reason` 必须是 `REASONS` 之一(未知原因按 token_error 归类,不静默丢)。"""
    if reason not in REASONS:
        logger.warning("user_cache 守门收到未知原因 %r,按 %s 归类", reason, REASON_TOKEN_ERROR)
        reason = REASON_TOKEN_ERROR
    now = time.time()
    with _STATS_LOCK:
        slot = _slot(scope, writer)
        slot["consecutive_failures"] += 1
        slot["last_reason"] = reason
        for r, rec in slot["reasons"].items():
            if r == reason:
                rec["total"] += 1
                rec["consecutive"] += 1
                rec["last_ts"] = now
            else:
                # 连续次数按「最近一次事件是不是我」算:换了原因就断链。
                rec["consecutive"] = 0


def record_success(scope: str, writer: str) -> None:
    """记一次成功整体覆盖:重置所有连续计数(累计次数保留)。"""
    now = time.time()
    with _STATS_LOCK:
        slot = _slot(scope, writer)
        slot["last_success_ts"] = now
        slot["consecutive_failures"] = 0
        slot["last_reason"] = None
        for rec in slot["reasons"].values():
            rec["consecutive"] = 0


def stats_snapshot(scope: str | None = None) -> dict:
    """返回该用户三个 writer 的计数深拷贝(缺省补零,契约稳定)。纯数字 + 时间戳。"""
    key_scope = scope or ""
    out = {}
    with _STATS_LOCK:
        for writer in WRITERS:
            slot = _STATS.get((key_scope, writer))
            if slot is None:
                out[writer] = _blank_stats()
                continue
            out[writer] = {
                "last_success_ts": slot["last_success_ts"],
                "consecutive_failures": slot["consecutive_failures"],
                "last_reason": slot["last_reason"],
                "reasons": {r: dict(rec) for r, rec in slot["reasons"].items()},
            }
    return out


def reset_stats() -> None:
    """清空全部计数与 warning 限频状态(测试隔离用;生产不调)。"""
    with _STATS_LOCK:
        _STATS.clear()
    with _WARN_LOCK:
        _WARN_LAST.clear()


def _should_warn(key: str, interval: float = WARN_MIN_INTERVAL_SEC) -> bool:
    """限频闸:同一 key 首次一定放行(立即 warning),之后 interval 秒内压制。"""
    now = time.monotonic()
    with _WARN_LOCK:
        last = _WARN_LAST.get(key)
        if last is not None and (now - last) < interval:
            return False
        _WARN_LAST[key] = now
        return True


def _warn(key: str, msg: str, *args) -> None:
    """限频 warning。消息只含 writer / 计数 / 异常类型名,**不含**用户名、基金代码或原始数据。"""
    if _should_warn(key):
        logger.warning(msg, *args)
