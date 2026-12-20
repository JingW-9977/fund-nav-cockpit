"""源码扫描闸:禁止在 `core/` `web/` `scripts/` 里手写 funds 行 / 子容器的**近似判据**。

## 为什么要有这条测试(v1.9.23 R5 codex 连续三轮同一根因)

R1 提 `error_history` / `export` 三处、R2 提 `guard` / `settle` 两处、R3 又提
`health` / `prune` / `dca` / `get_fund_index` 四处 —— **每轮都是「又发现一处各写一份的
近似判据」**。`funds.json` 是纯文件存储、没有加载期 schema 校验,任何消费方只要自己
`isinstance(item, dict) and item.get("code")` 抄一遍,就会漏掉真源
`core.fund_sanitizer.classify_fund_row` 已经覆盖的边界(code 是 list → unhashable、
name 全空白 → 展示空串、容器字段是 dict → 结算把 key 归档后 `pop` 掉整个字段)。
单点补丁修不完,只能**在源码层面把「再写一份」这件事变成红灯**。

## 这条测试的工作方式:白名单基线,不是一刀切

全库存量硬下标太多,一次性全禁不现实。做法是:扫描器算出命中集合,断言它**逐条等于**
下面的 `BASELINE` 白名单(key → 命中条数)。于是:

    新增一处近似判据          → 命中集合多一条 → 红灯,报错信息里直接告诉你该改用哪个入口
    存量收口掉一处            → 命中集合少一条 → 红灯,提示把 BASELINE 里对应条目删掉/减数
    纯改行号 / 挪动函数内部    → key 不含行号 → 不动,零噪声

★ `BASELINE` 的每一条都写了「为什么现在合法 / 为什么还没收口」。**不许在不写理由的
情况下往里加条目** —— 那等于把这条闸门关掉。

## key 的形状

    "<相对路径>::<函数 qualname>::<规则名>" -> 该函数内该规则的命中条数

不含行号(改上面几行不会误红),但含函数名与条数(同一函数里再抄一遍同样会红)。

## 五条规则(扫描器实现见本文件下半部)

    row_predicate     `isinstance(x, dict) and x.get("code")` 这类**手写行过滤**
                      → 改用 `addressable_rows` / `addressable_codes`
    code_coerce       `str(f["code"])` / `str(f.get("code"))` 这类对 code 的**强制转换**
                      → `addressable_codes` 已保证是可哈希的非空 str,强转是判据缺失的补丁
    row_subscript     对**溯源到未净化 funds 列表**的行变量硬读 `x["code"]` / `x["name"]`
                      → 先过 `addressable_rows`(保证 code)或 `sanitize_fund_list`(保证 code+name)
    name_fallback     `x.get("name") or ...` 这类**展示名近似兜底**(挡不住 `"   "` / 数字 / dict)
                      → 改用 `display_name_or_code`
    container_raw     对 funds 行的 `history` / `pending_*` / `failed_pending*` **裸取**
                      → 读取链用 `rows_of` / `history_rows` / `pending_sell_rows` /
                        `pending_buy_rows`;写入·结算链用 `container_entries`(fail-closed)

扫描器只在**溯源得到的 funds 行变量**上判 `row_subscript` / `name_fallback` /
`container_raw`(见 `_FundsFlow`),所以 `strategy["name"]`、行情 dict 的 `["code"]`
这类同名但无关的下标不会被误伤。
"""
import ast
from decimal import Decimal
from pathlib import Path

import pytest

from core.funds_schema import CONTAINER_FIELDS, FIELD_LEGACY_PENDING_SELL

ROOT = Path(__file__).resolve().parent.parent
SCAN_DIRS = ("core", "web", "scripts")

# 判据真源自身:它就是这些 isinstance / 下标的**唯一**合法归宿,不能自己扫自己。
# v1.12.23 T11 第⑤组:判据实现并入 core/funds_schema.py,两个 fund_sanitizer 收缩为转发薄壳。
SANITIZER_FILES = frozenset({"core/funds_schema.py", "core/fund_sanitizer.py", "web/fund_sanitizer.py"})

# ── funds 列表溯源用的名字表 ──────────────────────────────────────────────────
# 直接从磁盘读出**原始**行的入口(结果未经任何判据)。
RAW_LOADER_CALLS = frozenset({"load_funds", "load_funds_at"})
# 产出「原件引用 + code 恒可用」的入口(写入链)。
ADDRESSABLE_CALLS = frozenset({"addressable_rows"})
# 同一后置契约的**属性**入口(v1.12.19 T11 第①组):`store.load_funds_table().writable` 是 ok / repaired
# 行的原件引用,判据出自 funds_schema 的同一次分类。不收 `views`:那是读取视图(repaired 行是浅拷贝)。
ADDRESSABLE_ATTRS = frozenset({"writable"})
# 产出 `[(原始下标, 行), ...]` 的入口(诊断 / 定位链)——「行」这一元同样满足 addressable
# 后置契约。单列一张表是因为解包形态不同(`for idx, item in ...`),`bind_loop` 要区别对待。
ADDRESSABLE_INDEXED_CALLS = frozenset({"addressable_rows_with_index"})
# 产出「净化副本 + code/name 恒可用」的入口(读取链)。
SANITIZED_CALLS = frozenset({"sanitize_fund_list", "project_fund_list", "read_views"})
# 读取视图的签名标注(v1.12.23 T11 第③组,`core.funds_schema.FundViews`):参数标注它 → 该参数按 sanitized
# 溯源;函数返回值标注它 → 调用该函数(同模块定义,或 `from 模块 import 名字` 引入)的结果按 sanitized 溯源。
# 契约写进签名、可逐处核对，比在基线里堆 [契约] 条目更直接;容器裸取不受影响，照报。
VIEWS_ANNOTATION = "FundViews"
# 透传型包装:`for x in list(...)` / `enumerate(...)` 之类,溯源要穿过去。
PASSTHROUGH_CALLS = frozenset({"enumerate", "list", "reversed", "sorted", "tuple", "iter"})
# 拿不到赋值来源时的名字兜底(参数名 / 属性名):这些名字在本仓库恒指 funds 列表。
# ★ 故意**不**收 `fresh`:它在 `scripts/promote_shadow_anchors._run_promote` 里指的是
#   `_evaluate_all` 产出的决策 dict 列表(不是 funds 行),按名字兜底会造出 7 条纯误报。
#   真·funds 的 `fresh`(`dca_reconcile` / `monitor._try_settle_pending`)都能从赋值
#   (`fresh = store.load_funds()`)或循环源(`for fresh in addressable_rows(...)`)溯出来,
#   不依赖名字兜底 —— 溯源优先于猜名字,这也是整个扫描器的取向:宁可漏报,不要误报。
FUNDS_NAME_HINTS = frozenset({
    "fund_list", "funds", "flist", "fund_list_fresh", "fund_rows", "funds_raw",
})

# 子容器字段名直接取自真源常量:真源加字段,这条闸门自动跟上。
CONTAINER_FIELD_NAMES = frozenset(CONTAINER_FIELDS) | {FIELD_LEGACY_PENDING_SELL}

# 规则名 → 命中时报错信息里给出的「应该改用什么」。
FIX_HINT = {
    "row_predicate": "改用 core.funds_schema.addressable_rows / addressable_codes(读取链:read_views / view_codes)",
    "code_coerce": "addressable_codes 已保证 code 是可哈希的非空 str,不要再 str() 强转",
    "row_subscript": "先过 addressable_rows(保证 code)或 sanitize_fund_list(保证 code+name)再硬读",
    "name_fallback": "改用 core.funds_schema.display_name_or_code",
    "container_raw": "读取链用 rows_of / history_rows / pending_sell_rows / pending_buy_rows;"
                     "写入·结算链用 container_entries(fail-closed)",
}


# ════════════════════════════════════════════════════════════════════════════
# 白名单基线 —— 每条都必须写清「为什么合法 / 为什么还没收口」
# ════════════════════════════════════════════════════════════════════════════
# 四类理由(每条都逐个读过调用链坐实,不是按文件名猜的):
#   [契约]  上游已过 sanitizer / addressable,硬读成立,不需要改。
#   [原始]  职责就是看原始行(加载期 schema 迁移;原 health 如实上报 v1.12.62 已删),**不能**净化。
#   [待收口] v1.9.23 Phase 3 要改的调用方(本阶段只出原语、不动调用方)。
#           收口后这一条会消失 → 测试红 → 顺手把它从基线里删掉。
#   [押后]  一次性运维脚本:人工手动跑、崩了当场可见、无静默写坏路径,ROI 低于风险。
#   [误报]  扫描器的已知局限(见下面 `_FundsFlow` 的说明),不是真问题。
BASELINE: dict[str, int] = {
    # ── core ────────────────────────────────────────────────────────────────
    # [原始] 加载期 schema 迁移(v0 → v1.0:legacy `pending_sell` 归并进 `pending_sells`)。
    #   它跑在 `load_funds` 的迁移链里、**早于**任何 sanitizer,且自己带
    #   `isinstance(item, dict)` / `isinstance(legacy, dict)` 守门,不能反过来依赖只读原语。
    #   ⚠ 残留窄口风险已记 notes:`list(item.get("pending_sells") or [])` 在
    #   「v0 payload + legacy 是 dict + pending_sells 是非 list」三条同时成立时会 TypeError。
    "core/config.py::_migrate_funds_payload::container_raw": 4,

    # [契约] `run_monitor` 的 fund_list 唯一来源是 `monitor_service._load_fund_list`
    #   (v1.12.23 T11 第④组起 = `funds_schema.read_views(load_funds_table(), consumer="monitor")`,
    #   此前为 `sanitize_fund_list`,两者逐位相同),code/name 恒为非空 str。
    #   v1.12.23 T11 第④组：`_run_monitor` / `_collect_needed_qt_codes` / `_fetch_all_data` / `_init_strategies`
    #   的 fund_list 参数改标 `FundViews`(契约写进签名),原 4 条 row_subscript 白名单收口删除。
    # [契约] 同上;`item.get("name") or ""` 在净化视图上恒取到 name,`or ""` 是冗余防御。
    #   (兜底名的「不可用于关键字推断」由 `is_name_repaired` 另行守门,不靠这个 `or`。)
    "core/engine/monitor.py::LiveMonitorEngine._init_strategies::name_fallback": 1,
    # [契约] 上游 `_try_settle_pending` 锁内只传 `load_funds_table().writable`(v1.12.19 T11 第①组;
    #   此前是 `addressable_rows`,v1.9.23 R2 起),code 恒可用;这两处硬读正是收口后**允许**的形态。
    "core/engine/monitor.py::LiveMonitorEngine._settle_pending_sells::row_subscript": 1,
    "core/engine/monitor.py::LiveMonitorEngine._settle_pending_buys::row_subscript": 1,
    # R3 #2 的 `disp = item.get("name") or code` 两处已换 `display_name_or_code`,
    #   `_prefetch_settle_navs` 的四处裸取已换 `container_entries` / `legacy_pending_sell_row`
    #   —— 三个 key 归零、条目已删,别再加回来。
    # [契约] ☠ 曾是本轮最高危的一组,现已收口:三条结算路径的**容器判据**全部走
    #   `container_entries`(fail-closed:容器非 list → 跳过该基金结算、原样保留字段、
    #   不归档其内容)。残留命中都是**校验通过之后**的读写,不再是判据:
    #     _settle_pending_sells 8 = legacy `pending_sell` 取值 + pop(2)+ 迁移后写回
    #       `pending_sells`(1)+ failed_pending 归档 2 处 + history 落账 1 处 +
    #       收尾写回/删除 `pending_sells`(2)。legacy 仍判 truthy 是**故意**的:非 dict 的
    #       legacy 要能走「迁移 → 条目非 dict → 带 original_type/raw 归档」这条**可见**路径,
    #       换成 dict-only 会让它永远静默留在盘上。
    #     _settle_pending_buys 4 = failed_pending_buys 归档 1 处(v1.14.3 起三种归档先收进局部列表,
    #       循环结束后一次写入)+ history 落账 1 处 + 收尾写回/删除 `pending_buys`(2)。
    #     _try_settle_pending 10 = 早退闸里与上面严格对齐的 legacy truthy(1)+ 把锁内结算后的 fresh 行
    #       容器整体赋回内存 item 的同步循环(9)—— 纯赋值/删除,不迭代、不 len,不抛。锁内重读与结算体
    #       抽到 `settle_codes`(写权官净流共用)后,fresh 改由 `SettleOutcome.writable`(仍是锁内
    #       `table.writable` 原件)交回,扫描器不再把对 fresh 的 5 处读取计入,命中从 15 降到 10,判据未变。
    #   ★ 那几处 `setdefault(...).append(...)` 之所以安全:`_settle_pending_*` 在动手前已用
    #     `container_entries` 校验过 failed_pending* 与 history 容器合法,不合法直接跳过整只
    #     (buy 侧尤其关键 —— history 落账在 shares/cost 提交之后,抛异常会让同一笔重复结算)。
    "core/engine/monitor.py::LiveMonitorEngine._settle_pending_sells::container_raw": 7,
    "core/engine/monitor.py::LiveMonitorEngine._settle_pending_buys::container_raw": 4,
    "core/engine/monitor.py::LiveMonitorEngine._try_settle_pending::container_raw": 10,

    # ── web ─────────────────────────────────────────────────────────────────
    # [契约] `_build_funds_payload` / `build_positions_payload` 的 fund_list 均来自
    #   `monitor_service._load_fund_list`(FundTable 读取视图,v1.12.23 前为 sanitize 净化视图),code/name 恒可用。
    "web/fund_ops.py::_build_funds_payload::row_subscript": 2,
    "web/fund_ops.py::_iter_missing_buy_ljjz::row_subscript": 1,
    # [契约]+[误报] 混合:前 11 条是净化视图上的 `item["code"]/["name"]`(契约成立);
    #   最后 1 条(`booked` 回填段的 `item["code"]`)迭代的是本函数自产的 `positions`,
    #   只因循环变量重名 `item` 被误判 —— 扫描器不做「重名解绑」以免漏报真命中。
    # R27-P2#1:13 → 12,strategy 取值换 `cache_schema.strategy_of(cache, item["code"])`
    #   后少一次 `cache.get(item["code"], {})` 下标(真源入口取代 ad-hoc 判据)。
    "web/fund_ops.py::_build_positions_from_cache::row_subscript": 12,
    # [已收口] R3 收尾:`_build_positions_from_cache` 的 `pending` 布尔位、
    #   `_compute_pending_market/_count/_buy_market/_buy_count` 四个统计,全部换成
    #   `pending_sell_rows` / `pending_buy_rows`。这里曾是「同一文件两套口径」的活样本
    #   (market 无守门而 count 有 isinstance),现已同源 —— 别再加回来。
    # [已收口] R8-P1#4:`get_fund_index` 改用 `canonical_code(item)` 比身份,函数体内
    #   不再出现 `item["code"]` 硬读 —— 这一条随之归零,别再加回来。
    #   (它仍然**不能**改成遍历 `addressable_rows`:返回值必须是原列表下标,
    #   `delete_fund_entry` 拿它 `fund_list.pop(idx)`,过滤后的子列表下标会错位。)

    # [契约] 上游 `_funds_view(store, "watchlist")` = `sanitize_fund_list`,code/name 恒可用。
    "web/services/api_service.py::get_watchlist_payload::row_subscript": 4,
    # [已收口] R3 收尾:两处的 history / pending_sells 裸迭代换成 `history_rows` /
    #   `rows_of(item, "pending_sells")`。★ 刻意用 rows_of 而非 pending_sell_rows ——
    #   后者会把 legacy 单值 `pending_sell` 合并进来,那是**扩大语义**,收口不该顺手改行为。
    # [契约] 上游已 `sanitize_fund_list(consumer="error_history")`,name 恒非空,`or ""` 冗余。
    "web/services/error_history_service.py::build_error_history_payload::name_fallback": 1,
    # [已收口] R3 收尾:两个 CSV 导出的 history / pending 容器裸取换成 `history_rows` /
    #   `pending_sell_rows`(此处含 legacy 是**原语义**:原代码就有 `+1 if pending_sell`)。
    # [已收口] R8-P1#4:批量删除的身份比较也换成 `canonical_code(f) == c_norm`(与
    #   `get_fund_index` 同口径),函数体内不再硬读 `f["code"]` —— 这一条随之归零。
    #   (仍然**不能**换成遍历 `addressable_rows`:`marked_idx` 存的是原列表下标。)
    # [已收口] ☠ R3 收尾:排序只在 `addressable_rows` 上做,落盘前用 `merge_back_dropped`
    #   把脏行按原相对位置补回 —— 它是全库**唯一**「整表替换写盘」路径,只换遍历源会让
    #   脏行从磁盘消失(违反「绝不静默删脏行」红线)。回归见 test_dirty_funds_crud_dca.py。
    # [已收口] R3 #8:`_build_user_cache_writes` 的 held 集已换成 `addressable_codes`
    #   (Phase 3),这里不再有条目 —— 别再加回来。
    # [已收口] R3 收尾:换成 `rows_of` / `pending_sell_rows`(保留原判据的 legacy 语义)。


    "scripts/promote_shadow_anchors.py::_current_anchor::code_coerce": 1,
    "scripts/promote_shadow_anchors.py::_evaluate_all::name_fallback": 1,
    "scripts/promote_shadow_anchors.py::_run_promote::code_coerce": 1,
    # [已收口] R3 #4:`_codes_from_funds_file` 已换成 `classify_fund_row` + `addressable_codes`
    #   (Phase 3),且对 DROP_REASONS 整轮中止 —— 带 `--apply` 的删除工具不能在判据失准
    #   的持仓集上算孤儿。三条(row_predicate / code_coerce / row_subscript)一起消失。
    # [押后] 同 promote:人工跑,只写 anchor_resolve_cache,不碰 funds.json。
    # [押后] 纯读榜单,人工跑,脚本挂掉即止,不写任何盘。
    "scripts/valuation_quality_board.py::build_rows::name_fallback": 1,
    "scripts/valuation_quality_board.py::build_model_shadow_rows::name_fallback": 1,
}


# ════════════════════════════════════════════════════════════════════════════
# 扫描器
# ════════════════════════════════════════════════════════════════════════════

class Hit:
    __slots__ = ("file", "lineno", "qualname", "kind", "snippet")

    def __init__(self, file, lineno, qualname, kind, snippet):
        self.file = file
        self.lineno = lineno
        self.qualname = qualname
        self.kind = kind
        self.snippet = snippet

    @property
    def key(self) -> str:
        return f"{self.file}::{self.qualname}::{self.kind}"

    def __repr__(self):
        return f"{self.file}:{self.lineno} [{self.qualname}] {self.kind}: {self.snippet}"


def _name_of_call(node) -> str | None:
    if not isinstance(node, ast.Call):
        return None
    f = node.func
    if isinstance(f, ast.Name):
        return f.id
    if isinstance(f, ast.Attribute):
        return f.attr
    return None


def _base_name(node) -> str | None:
    return node.id if isinstance(node, ast.Name) else None


def _key_access(node):
    """`X["k"]` / `X.get("k", ...)` / `X.setdefault("k", ...)` / `X.pop("k", ...)`
    → `(base_name, key)`;不是这三种形态返回 None。"""
    if isinstance(node, ast.Subscript):
        sl = node.slice
        if isinstance(sl, ast.Constant) and isinstance(sl.value, str):
            return _base_name(node.value), sl.value
        return None
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr in ("get", "setdefault", "pop") and node.args:
            a0 = node.args[0]
            if isinstance(a0, ast.Constant) and isinstance(a0.value, str):
                return _base_name(node.func.value), a0.value
    return None


def _isinstance_dict_target(node) -> str | None:
    """`isinstance(X, dict)` → X 的变量名。"""
    if _name_of_call(node) != "isinstance" or not isinstance(node, ast.Call):
        return None
    if len(node.args) != 2:
        return None
    second = node.args[1]
    if isinstance(second, ast.Name) and second.id == "dict":
        return _base_name(node.args[0])
    if isinstance(second, ast.Tuple) and any(
        isinstance(e, ast.Name) and e.id == "dict" for e in second.elts
    ):
        return _base_name(node.args[0])
    return None


def _strip_not(node):
    while isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        node = node.operand
    return node


def _scope_children(scope):
    """scope **直属**的节点(不下潜到嵌套 def / lambda / class),外加嵌套 scope 列表。"""
    own, nested = [], []

    def rec(n):
        for c in ast.iter_child_nodes(n):
            if isinstance(c, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                nested.append(c)
                continue
            own.append(c)
            rec(c)

    rec(scope)
    return own, nested


class _FundsFlow:
    """函数内的极简溯源:哪些变量是 funds **列表**、哪些是 funds **行**,分别什么来源。

    只做「同一函数体内直白可见」的推断(赋值 / for 目标 / 推导式目标),不做跨函数分析 ——
    宁可漏报也不误报:漏报最坏是少一条基线,误报会逼人把无关代码写进白名单。

    ★ 两条**已知**局限(基线里标 `[误报]` 的就出自这里,不要以为是 bug):

    1. **循环变量重名不解绑**。同一函数里先 `for item in fund_list:` 后
       `for item in positions:`,后者的 `item["code"]` 也会被算进来
       (`web/fund_ops._build_positions_from_cache` 就有一条)。故意不解绑:pass-1 收绑定、
       pass-2 判规则是两遍走,一解绑就会把**前面真命中**一起抹掉,漏报比误报危险。
    2. **净化程度只认「当场看得见」的那次**。`sanitize_fund_list` 在 caller 里调、
       被扫函数只拿到参数名 `fund_list` 时,溯源判成 `raw` → `row_subscript` 命中。
       这类「上游已净化」的条目在基线里标 `[契约]` 并写明上游是谁 —— 写理由的过程本身
       就是在逼人回去读一遍 consumer-side,正是自审清单 #2 要的东西。
       v1.12.23 起另一条路：把契约写进签名 —— 参数标注 `FundViews`、或调用返回值标注 `FundViews`
       的函数(同模块定义 / `from 模块 import` 引入),按读取视图溯源(见 VIEWS_ANNOTATION)。
    """

    def __init__(self, lists=None, rows=None, indexed=None, views_calls=frozenset()):
        # name -> "raw" | "addressable" | "sanitized"
        self.lists = dict(lists or {})
        self.rows = dict(rows or {})
        # `x = addressable_rows_with_index(...)` 的变量名:它是 [(下标, 行), ...],
        # 不是 funds 列表,单独记一张表(见 bind_loop)。
        self.indexed = set(indexed or ())
        # 本模块可见、返回值标注 `FundViews` 的函数名(见 VIEWS_ANNOTATION)。
        self.views_calls = frozenset(views_calls)

    def child(self):
        return _FundsFlow(self.lists, self.rows, self.indexed, self.views_calls)

    def bind_params(self, func):
        """参数标注 `FundViews` → 该参数是读取视图(sanitized)。"""
        a = func.args
        for arg in (*a.posonlyargs, *a.args, *a.kwonlyargs):
            if _is_views_annotation(arg.annotation):
                self.lists[arg.arg] = "sanitized"

    def classify_list(self, node, depth=0):
        """表达式是不是 funds 列表;是则返回它的净化程度。"""
        if depth > 6 or node is None:
            return None
        if isinstance(node, ast.Call):
            nm = _name_of_call(node)
            if nm in ADDRESSABLE_CALLS:
                return "addressable"
            if nm in SANITIZED_CALLS or nm in self.views_calls:
                return "sanitized"
            if nm in RAW_LOADER_CALLS:
                return "raw"
            if nm in PASSTHROUGH_CALLS and node.args:
                return self.classify_list(node.args[0], depth + 1)
            return None
        if isinstance(node, ast.Name):
            return self.lists.get(node.id) or ("raw" if node.id in FUNDS_NAME_HINTS else None)
        if isinstance(node, ast.Attribute):
            if node.attr in ADDRESSABLE_ATTRS:
                return "addressable"
            return "raw" if node.attr in FUNDS_NAME_HINTS else None
        if isinstance(node, ast.Subscript):
            sl = node.slice
            if isinstance(sl, ast.Constant) and sl.value in FUNDS_NAME_HINTS:
                return "raw"
            if isinstance(sl, ast.Slice):
                return self.classify_list(node.value, depth + 1)
            return None
        if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or) and node.values:
            return self.classify_list(node.values[0], depth + 1)
        return None

    def bind_assign(self, node):
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            return
        target = node.targets[0]
        if (isinstance(target, ast.Name)
                and _name_of_call(node.value) in ADDRESSABLE_INDEXED_CALLS):
            self.indexed.add(target.id)
            return
        origin = self.classify_list(node.value)
        if origin and isinstance(target, ast.Name):
            self.lists[target.id] = origin
        elif origin and isinstance(target, ast.Tuple):
            # `view, report = sanitize_fund_list_with_report(...)` 不走这里(它是 Call 返回 tuple,
            # classify_list 认不出)—— 故意的:那种形态下第一个元素才是列表,交给名字兜底。
            pass

    def bind_loop(self, target, iter_node):
        # `for idx, item in addressable_rows_with_index(...)` —— 迭代出的是 (下标, 行) 二元组,
        # 第二元满足 addressable 后置契约(code 恒是可用 str)。不走 classify_list:
        # 那个函数回答的是「这个表达式是不是 funds **列表**」,而这里是 tuple 列表。
        if (_name_of_call(iter_node) in ADDRESSABLE_INDEXED_CALLS
                or (isinstance(iter_node, ast.Name) and iter_node.id in self.indexed)):
            if isinstance(target, ast.Tuple) and len(target.elts) == 2:
                elt = target.elts[1]
                if isinstance(elt, ast.Name):
                    self.rows[elt.id] = "addressable"
            return
        origin = self.classify_list(iter_node)
        if origin is None:
            return
        if isinstance(target, ast.Name):
            self.rows[target.id] = origin
        elif isinstance(target, ast.Tuple) and _name_of_call(iter_node) == "enumerate":
            # `for idx, item in enumerate(fund_list)`
            for elt in target.elts[1:]:
                if isinstance(elt, ast.Name):
                    self.rows[elt.id] = origin


def _qual(prefix: str, name: str) -> str:
    return f"{prefix}.{name}" if prefix else name


def _scan_scope(scope, flow, qualname, relpath, out):
    own, nested = _scope_children(scope)
    if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
        flow.bind_params(scope)

    # pass 1:先把整个函数体的绑定收齐(不按语句顺序 —— 循环变量在循环体前后都算同一个)
    for n in own:
        flow.bind_assign(n)
    for n in own:
        if isinstance(n, (ast.For, ast.AsyncFor)):
            flow.bind_loop(n.target, n.iter)
        elif isinstance(n, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            for gen in n.generators:
                flow.bind_loop(gen.target, gen.iter)

    # pass 2:判规则
    for n in own:
        _flag_node(n, flow, qualname, relpath, out)

    for sub in nested:
        name = getattr(sub, "name", "<lambda>")
        _scan_scope(sub, flow.child(), _qual(qualname, name), relpath, out)


def _flag_node(n, flow, qualname, relpath, out):
    def add(kind, node):
        out.append(Hit(relpath, node.lineno, qualname, kind, ast.unparse(node)[:110]))

    # ── row_predicate:`isinstance(x, dict)` 与 `x[...code...]` 出现在同一个布尔表达式里
    if isinstance(n, ast.BoolOp):
        dict_names, code_names = set(), set()
        for op in n.values:
            o = _strip_not(op)
            t = _isinstance_dict_target(o)
            if t:
                dict_names.add(t)
            ka = _key_access(o)
            if ka and ka[1] == "code" and ka[0]:
                code_names.add(ka[0])
        if dict_names & code_names:
            add("row_predicate", n)
        # ── name_fallback:`x.get("name") or ...`(x 溯源到 funds 行)
        if isinstance(n.op, ast.Or) and n.values:
            ka = _key_access(n.values[0])
            if ka and ka[1] == "name" and ka[0] in flow.rows:
                add("name_fallback", n)

    # ── code_coerce:`str(x["code"])` / `str(x.get("code"))`
    if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "str" and len(n.args) == 1:
        ka = _key_access(n.args[0])
        if ka and ka[1] == "code":
            add("code_coerce", n)

    # ── row_subscript:对**未净化**来源的 funds 行硬读 code / name
    if isinstance(n, ast.Subscript) and isinstance(n.ctx, ast.Load):
        sl = n.slice
        if isinstance(sl, ast.Constant) and sl.value in ("code", "name"):
            base = _base_name(n.value)
            if base and flow.rows.get(base) == "raw":
                add("row_subscript", n)

    # ── container_raw:对 funds 行裸取子容器(任何净化程度都不豁免 —— 行级判据管不到容器)
    ka = _key_access(n)
    if ka and ka[0] in flow.rows and ka[1] in CONTAINER_FIELD_NAMES:
        add("container_raw", n)


def _is_views_annotation(node) -> bool:
    return ((isinstance(node, ast.Name) and node.id == VIEWS_ANNOTATION)
            or (isinstance(node, ast.Attribute) and node.attr == VIEWS_ANNOTATION))


def _views_functions(tree) -> set:
    """模块顶层返回值标注 `FundViews` 的函数名。"""
    return {n.name for n in tree.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and _is_views_annotation(n.returns)}


def _module_of(relpath: str) -> str:
    return relpath[:-3].replace("/", ".") if relpath.endswith(".py") else relpath


def _imported_views(tree, registry: dict) -> set:
    """`from 模块 import 名字`(绝对导入)引入、且在源模块返回 `FundViews` 的函数,按本地名(含 as 别名)收集。"""
    out = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and n.level == 0 and n.module in registry:
            for alias in n.names:
                if alias.name in registry[n.module]:
                    out.add(alias.asname or alias.name)
    return out


def _scan_tree(tree, relpath: str, views_calls) -> list:
    out: list[Hit] = []
    _scan_scope(tree, _FundsFlow(views_calls=views_calls), "", relpath, out)
    return out


def scan_file(path: Path, relpath: str) -> list:
    """单文件扫描(扫描器自测用):只认本文件定义的 `FundViews` 返回函数。"""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=relpath)
    return _scan_tree(tree, relpath, _views_functions(tree))


def scan_repo(root: Path = ROOT) -> list:
    trees = {}
    for d in SCAN_DIRS:
        for p in sorted((root / d).rglob("*.py")):
            if "__pycache__" in p.parts:
                continue
            rel = p.relative_to(root).as_posix()
            if rel in SANITIZER_FILES:
                continue
            trees[rel] = ast.parse(p.read_text(encoding="utf-8"), filename=rel)
    registry = {_module_of(rel): _views_functions(tree) for rel, tree in trees.items()}
    out: list[Hit] = []
    for rel, tree in trees.items():
        views_calls = registry[_module_of(rel)] | _imported_views(tree, registry)
        out.extend(_scan_tree(tree, rel, views_calls))
    return out


def _counted(hits) -> dict:
    acc: dict[str, int] = {}
    for h in hits:
        acc[h.key] = acc.get(h.key, 0) + 1
    return acc


# ════════════════════════════════════════════════════════════════════════════
# 测试
# ════════════════════════════════════════════════════════════════════════════

def diff_against_baseline(hits, baseline) -> list[str]:
    """命中集合 vs 基线的差异说明;完全一致返回 `[]`。抽成函数是为了能自测(见下)。"""
    actual = _counted(hits)
    by_key: dict[str, list] = {}
    for h in hits:
        by_key.setdefault(h.key, []).append(h)

    added = {k: n for k, n in actual.items() if baseline.get(k, 0) < n}
    removed = {k: baseline[k] for k in baseline if baseline[k] > actual.get(k, 0)}

    msgs: list[str] = []
    if added:
        msgs.append("★ 新增近似判据(必须改用 core.funds_schema 的对应入口,不许直接加白名单):")
        for k in sorted(added):
            kind = k.rsplit("::", 1)[-1]
            msgs.append(f"  [{k}] 基线 {baseline.get(k, 0)} → 现在 {added[k]}")
            for h in by_key.get(k, []):
                msgs.append(f"      {h.file}:{h.lineno}  {h.snippet}")
            msgs.append(f"      → {FIX_HINT[kind]}")
    if removed:
        msgs.append("★ 存量已收口(好事),请把 BASELINE 里这些条目删掉 / 改小:")
        for k in sorted(removed):
            msgs.append(f"  [{k}] 基线 {removed[k]} → 现在 {actual.get(k, 0)}")
    return msgs


def test_no_new_adhoc_fund_predicates():
    msgs = diff_against_baseline(scan_repo(), BASELINE)
    assert not msgs, "\n" + "\n".join(msgs)


def test_baseline_has_no_stale_entries():
    """基线里不许留下扫描器根本扫不到的 key(文件删了 / 函数改名了却忘删基线)。"""
    files = {k.split("::", 1)[0] for k in BASELINE}
    missing = sorted(f for f in files if not (ROOT / f).exists())
    assert not missing, f"BASELINE 引用了不存在的文件: {missing}"


def test_baseline_kinds_are_known():
    unknown = sorted({k.rsplit("::", 1)[-1] for k in BASELINE} - set(FIX_HINT))
    assert not unknown, f"BASELINE 里有未知规则名: {unknown}"


def test_baseline_entries_are_well_formed():
    """基线条目形状体检:key 必须是 `文件::qualname::规则名`,条数必须 ≥1。

    计数 0 的条目在主断言里既不算「新增」也不算「已收口」,会变成永远沉默的死条目 ——
    等于悄悄给某个函数开了后门。这里直接禁掉。
    """
    bad_shape = sorted(k for k in BASELINE if len(k.split("::")) != 3)
    assert not bad_shape, f"BASELINE key 形状不对(应为 文件::qualname::规则名): {bad_shape}"
    non_positive = sorted(k for k, n in BASELINE.items() if n < 1)
    assert not non_positive, f"BASELINE 条数必须 ≥1(0 = 死条目/后门): {non_positive}"


@pytest.mark.parametrize("kind,src,expect", [
    # row_predicate
    ("row_predicate", "def f(rows):\n    return [x for x in rows if isinstance(x, dict) and x.get('code')]", 1),
    ("row_predicate", "def f(rows):\n    return [x for x in rows if not isinstance(x, dict) or not x.get('code')]", 1),
    ("row_predicate", "def f(rows):\n    return [x for x in rows if isinstance(x, dict) and x.get('name')]", 0),
    # code_coerce
    ("code_coerce", "def f(x):\n    return str(x['code'])", 1),
    ("code_coerce", "def f(x):\n    return str(x.get('code'))", 1),
    ("code_coerce", "def f(x):\n    return str(x['nav'])", 0),
    # row_subscript:只对溯源到未净化 funds 列表的行变量报
    ("row_subscript", "def f(fund_list):\n    for it in fund_list:\n        print(it['code'])", 1),
    ("row_subscript", "def f(fund_list):\n    for it in addressable_rows(fund_list):\n        print(it['code'])", 0),
    ("row_subscript", "def f(fund_list):\n    for it in sanitize_fund_list(fund_list):\n        print(it['name'])", 0),
    ("row_subscript", "def f(quotes):\n    for q in quotes:\n        print(q['code'])", 0),
    ("row_subscript", "def f(store):\n    for it in store.load_funds():\n        print(it['code'])", 1),
    ("row_subscript", "def f(fund_list):\n    for i, it in enumerate(fund_list):\n        print(it['code'])", 1),
    # name_fallback
    ("name_fallback", "def f(fund_list):\n    for it in fund_list:\n        d = it.get('name') or it['code']", 1),
    ("name_fallback", "def f(rows):\n    for r in rows:\n        d = r.get('name') or ''", 0),
    # container_raw:净化过也照报(行级判据管不到容器)
    ("container_raw", "def f(fund_list):\n    for it in fund_list:\n        for h in it.get('history', []):\n            pass", 1),
    ("container_raw", "def f(fund_list):\n    for it in addressable_rows(fund_list):\n        it.setdefault('pending_sells', [])", 1),
    ("container_raw", "def f(fund_list):\n    for it in fund_list:\n        print(it.get('shares'))", 0),
    ("container_raw", "def f(rows):\n    for r in rows:\n        print(r.get('history'))", 0),
    # ── R7 新增:addressable_rows_with_index 的 (下标, 行) 解包 ──────────────────
    # 直接迭代:第二元满足 addressable 契约 → 硬读 code 不该报
    ("row_subscript",
     "def f(fund_list):\n    for i, r in addressable_rows_with_index(fund_list):\n        print(i, r['code'])", 0),
    # 先赋值再迭代(health 的真实形态)—— 同样不该报
    ("row_subscript",
     "def f(fund_list):\n    xs = addressable_rows_with_index(fund_list)\n"
     "    for i, r in xs:\n        print(i, r['code'])", 0),
    # ★ 但 addressable **管不到子容器**:同一个 r 裸取 history 照样必须报,
    #   否则这条新绑定就成了绕过 container_raw 的后门。
    ("container_raw",
     "def f(fund_list):\n    xs = addressable_rows_with_index(fund_list)\n"
     "    for i, r in xs:\n        for h in r.get('history', []):\n            pass", 1),
    # 只解包出下标(第二元丢弃)不该把下标名当成行
    ("row_subscript",
     "def f(fund_list):\n    for i, _ in addressable_rows_with_index(fund_list):\n        print(i)", 0),
    # ── v1.12.23 T11 第③组:签名标注 FundViews(读取视图契约)──────────────────
    ("row_subscript", "def f(funds: FundViews):\n    for it in funds:\n        print(it['code'])", 0),
    ("row_subscript", "def f(funds: funds_schema.FundViews):\n    return {it['code'] for it in funds}", 0),
    ("row_subscript", "def f(funds: Sequence[Mapping]):\n    for it in funds:\n        print(it['code'])", 1),
    ("row_subscript",
     "def g(store) -> FundViews:\n    return read_views(store.load_funds_table(), consumer='x')\n\n"
     "def f(store):\n    for it in g(store):\n        print(it['name'])", 0),
    ("row_subscript", "def f(store):\n    for it in read_views(store.load_funds_table(), consumer='x'):\n        print(it['code'])", 0),
    # 视图管不到子容器:同一行裸取 history 照报
    ("container_raw", "def f(funds: FundViews):\n    for it in funds:\n        print(it.get('history'))", 1),
])
def test_scanner_detects_pattern(tmp_path, kind, src, expect):
    """扫描器自身的回归 —— 闸门坏掉(永远扫不到东西)时必须红,不能悄悄失效。"""
    p = tmp_path / "sample.py"
    p.write_text(src, encoding="utf-8")
    got = [h for h in scan_file(p, "sample.py") if h.kind == kind]
    assert len(got) == expect, f"{kind} 期望 {expect} 命中,实得 {got}"


def test_scanner_covers_real_tree():
    """防呆:扫描目录写错 / 解析全失败时,扫描器会一条都扫不到,这条测试兜住。"""
    files = {p.relative_to(ROOT).as_posix()
             for d in SCAN_DIRS for p in (ROOT / d).rglob("*.py")
             if "__pycache__" not in p.parts}
    # 实测本仓库 core/ + web/ + scripts/ = 92 个 .py;门槛取 60,只兜「目录写错/全空」这种塌方,
    # 不为正常增删文件添噪声。
    assert len(files) >= 60, f"扫描目录疑似写错,只发现 {len(files)} 个 .py"
    assert BASELINE, "BASELINE 为空 = 闸门没接上存量,必然漏报"


def _fake_tree(tmp_path: Path, rel: str, src: str) -> Path:
    """在 tmp 下造一棵 core/web/scripts 三件套目录树,只有 `rel` 有内容。"""
    for d in SCAN_DIRS:
        (tmp_path / d).mkdir(parents=True, exist_ok=True)
    target = tmp_path / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(src, encoding="utf-8")
    return tmp_path


def test_imported_views_function_counts_as_views(tmp_path):
    """v1.12.23:`from 模块 import 名字`(含 as 别名)引入的 FundViews 返回函数，调用结果按读取视图溯源;
    同模块里未标注的函数不受影响，按名字兜底照报。"""
    root = _fake_tree(tmp_path / "t", "core/a.py",
                      "def views(store) -> FundViews:\n    return []\n\n"
                      "def plain(store):\n    return []\n")
    (root / "web" / "b.py").write_text(
        "from core.a import views as v, plain\n\n"
        "def f(store):\n    for it in v(store):\n        print(it['code'])\n\n"
        "def g(store):\n    fund_list = plain(store)\n    for it in fund_list:\n        print(it['code'])\n",
        encoding="utf-8")
    hits = [h for h in scan_repo(root) if h.kind == "row_subscript"]
    assert [(h.file, h.qualname) for h in hits] == [("web/b.py", "g")]


def test_gate_turns_red_on_new_violation(tmp_path):
    """端到端红灯:干净树 + 空基线 = 绿;有人新写一份近似判据 = 红,且报错里带修法。"""
    clean = _fake_tree(tmp_path / "clean", "web/ok.py",
                       "def f(fund_list):\n"
                       "    return [it['code'] for it in addressable_rows(fund_list)]\n")
    assert diff_against_baseline(scan_repo(clean), {}) == []

    dirty = _fake_tree(tmp_path / "dirty", "web/bad.py",
                       "def f(fund_list):\n"
                       "    return {x['code'] for x in fund_list if isinstance(x, dict) and x.get('code')}\n")
    msgs = diff_against_baseline(scan_repo(dirty), {})
    blob = "\n".join(msgs)
    assert "web/bad.py::f::row_predicate" in blob, blob
    assert "web/bad.py::f::row_subscript" in blob, blob
    assert FIX_HINT["row_predicate"] in blob, blob
    assert "web/bad.py:2" in blob, blob


def test_gate_turns_red_when_baseline_goes_stale(tmp_path):
    """存量收口后基线没跟着减,也要红 —— 否则白名单会越攒越松,闸门形同虚设。"""
    clean = _fake_tree(tmp_path / "fixed", "web/ok.py",
                       "def f(fund_list):\n"
                       "    return [it['code'] for it in addressable_rows(fund_list)]\n")
    msgs = diff_against_baseline(scan_repo(clean), {"web/ok.py::f::row_subscript": 1})
    assert any("已收口" in m for m in msgs), msgs


def test_sanitizer_source_files_are_exempt():
    """真源自己用 isinstance/硬下标是本分,不能被自己的闸门卡住;但豁免必须**只**给真源与两个转发薄壳
    (v1.12.23 T11 第⑤组起判据真源是 core/funds_schema.py)。"""
    assert SANITIZER_FILES == {"core/funds_schema.py", "core/fund_sanitizer.py", "web/fund_sanitizer.py"}
    for rel in SANITIZER_FILES:
        assert (ROOT / rel).exists(), f"豁免名单指向不存在的文件: {rel}"
    scanned = {h.file for h in scan_repo()}
    assert not (scanned & SANITIZER_FILES)


# ════════════════════════════════════════════════════════════════════════════
# helper 契约测试(codex R4-P1 补:AST 扫描器的已知盲区兜底)
#
# `_FundsFlow` 只做**函数内**溯源(见其 docstring:「不做跨函数分析 —— 宁可漏报也不
# 误报」)。于是 `_collect_buy_dates(item)` 这种「把 fund row 传进 helper」的形态完全
# 不命中 —— codex 第四轮实测:history 为 int/dict/str/bool 时,build_funds_payload /
# build_positions_payload / normalize_fund 全抛,/api/funds、/api/portfolio、
# /api/dashboard 以及依赖 portfolio 的 /api/health/data **仍会一起 500**,
# 而扫描器报 0 命中。
#
# 跨函数分析的误报代价高于收益(会逼人把无关代码写进白名单),所以这里换一条路:
# 对**真实入口**喂坏容器做行为契约测试。新写的 helper 只要落在这些入口下游、
# 又没收口,这里就会红 —— 不依赖 AST 看不看得懂调用关系。
# ════════════════════════════════════════════════════════════════════════════

_BAD_CONTAINER_VALUES = [7, {"k": "v"}, "字符串", True, 0.5, None]
# ★ codex R5:从真源派生,别手写 —— 上一版手写 4 项漏了 failed_pending_buys。
# CONTAINER_FIELDS 里新增字段时这里自动跟上。
from core.funds_schema import CONTAINER_FIELDS  # noqa: E402
_CONTAINER_FIELDS_UNDER_TEST = sorted(CONTAINER_FIELDS)


def _row_with(field, value):
    return {"code": "005827", "name": "易方达蓝筹精选", "shares": "100",
            "cost": "1.5000", "total_cost": "150.00",
            "created": "2026-01-05", field: value}


@pytest.mark.parametrize("value", _BAD_CONTAINER_VALUES)
@pytest.mark.parametrize("field", _CONTAINER_FIELDS_UNDER_TEST)
def test_fund_row_helpers_survive_broken_containers(field, value):
    """把 fund row 传进 helper 的那一批:坏容器不许把调用方打挂。"""
    from web import fund_ops
    row = _row_with(field, value)

    # 这些都是「收 item、内部取子容器」的 helper —— 扫描器的盲区形态
    fund_ops._collect_buy_dates(row)
    fund_ops._resolve_first_buy_date(row)
    fund_ops._calc_holding_days(row)
    fund_ops.normalize_fund(row, cache={})


@pytest.mark.parametrize("value", _BAD_CONTAINER_VALUES)
@pytest.mark.parametrize("field", _CONTAINER_FIELDS_UNDER_TEST)
def test_api_payload_builders_survive_broken_containers(field, value):
    """/api/funds **与** /api/portfolio 的 payload 构建整链。

    ★ codex R5:上一版只调了 build_funds_payload 却声称覆盖 positions —— positions 链
    (含零份额基金的今日清仓虚拟行)完全没跑到,而那正是 R5 实测 500 的地方。
    """
    from web import fund_ops
    from tests.store_helpers import FakeStore
    row = _row_with(field, value)
    assert isinstance(fund_ops.build_funds_payload([row], store=FakeStore([row])), dict)

    # positions 链:monitor 结果形态最小化构造,让 build_positions_payload 真的走一遍
    monitor = {"results": [], "fund_list": [row], "summary": {}, "market_times": {}}
    assert isinstance(fund_ops.build_positions_payload(monitor, store=FakeStore([row])), dict)


@pytest.mark.parametrize("value", _BAD_CONTAINER_VALUES)
@pytest.mark.parametrize("field", _CONTAINER_FIELDS_UNDER_TEST)
def test_zero_share_position_row_survives_broken_containers(field, value):
    """零份额基金的今日清仓虚拟行 —— R5 实测打挂 portfolio 的那一条。"""
    from web.services import daily_pnl_service as dps
    from core.timeutil import today_bjt
    row = {**_row_with(field, value), "shares": "0", "cost": "0"}
    dps._build_cleared_today_virtual_position(
        row, {}, {}, today_bjt().strftime("%Y%m%d"))


def _isolated_store(monkeypatch, tmp_path, rows):
    '把 DATA_DIR / FUNDS_FILE / CACHE_FILE 全隔离到 tmp,返回落好 `rows` 的 UserStore。'
    from core import config
    from core.user_store import UserStore
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "FUNDS_FILE", tmp_path / "funds.json")
    monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "quant_engine_cache.json")
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    assert tmp_path in config.FUNDS_FILE.parents, "隔离没生效,再往下就会写真实 data/"
    store = UserStore("contract")
    store.ensure_dirs()
    assert tmp_path in store.funds_file.parents, "UserStore 落在了 tmp 之外"
    current_rows = []
    for raw in rows:
        if not isinstance(raw, dict):
            current_rows.append(raw)
            continue
        item = dict(raw)
        code = item.get("code")
        if isinstance(code, str) and code.strip() and "total_cost" not in item:
            try:
                item["total_cost"] = Decimal(str(item.get("shares"))) * Decimal(str(item.get("cost")))
            except (ArithmeticError, ValueError):
                item["total_cost"] = Decimal("0")
        current_rows.append(item)
    with store.lock:
        store.save_funds(current_rows)
    return store


@pytest.mark.parametrize("value", _BAD_CONTAINER_VALUES)
@pytest.mark.parametrize("field", _CONTAINER_FIELDS_UNDER_TEST)
def test_history_and_earnings_chains_survive_broken_containers(field, value):
    """交易历史抽屉 + 收益日历份额时间线 + 份额逆推 —— 纯函数那几条(不碰盘)。"""
    from core.portfolio_returns import build_share_timeline
    from web.services import daily_pnl_service as dps
    row = _row_with(field, value)

    build_share_timeline(row)                                # 收益日历 / 收益走势共用时间线
    dps._shares_asof_nav_date(row, "20260106")               # → /api/portfolio、dashboard

    # ★ codex R7-P1:入账口径当日收益的**桥接事件**分支 —— `_gap_blocks_bridge_event` 与它
    # 唯一的调用方 `compute_booked_daily_pnl` 都不在 try 里,实测 history=7 直接 500。
    # 只在事件带 `gap_from` 时才走到,是典型的"平时跑不到所以没人测"的低频分支。
    assert dps._gap_blocks_bridge_event(row, "2026-07-01", "2026-07-20") in (True, False)
    log = {"funds": {"005827": {"events": [{
        "booked_date": "2026-07-20", "nav_date": "2026-07-20",
        "nav": 1.1, "base_nav": 1.0, "gap_from": "2026-07-01",
    }]}}}
    booked = dps.compute_booked_daily_pnl([row], log, "2026-07-26")
    # ★ codex R8-P1#1:坏容器 = 逆推不可信 → **跳过不入账**(fail-closed)。
    #   本断言 R7 那版反着写(要求照记),等于把 fail-open 锁成绿灯。
    #   买入侧两个容器不参与份额逆推,坏了不该拦 —— 顺带钉住"别过度 fail-closed"。
    if field in ("pending_buys", "failed_pending_buys"):
        assert booked["per_code"], f"{field}={value!r} 与份额逆推无关,不该拦下入账"
    else:
        assert booked["per_code"] == {}, \
            f"{field}={value!r} 流水读不出来还照记 —— fail-open"


@pytest.mark.parametrize("value", _BAD_CONTAINER_VALUES)
@pytest.mark.parametrize("field", _CONTAINER_FIELDS_UNDER_TEST)
def test_earnings_enrich_really_consumes_the_dirty_row(field, value, monkeypatch, tmp_path):
    """收益日历(v1.12.12 起 earnings_service)—— 必须真的把脏行喂进流水指纹与官净取数。

    ★ codex R7-P1 的教训照旧:断言要坐实执行越过了指纹那一行、且参与取数的就是这条脏行,
    不能让空输入短路把测试变成空跑。
    """
    from web.services import earnings_service as es
    from web.services.official_nav_history import OfficialNavFetch
    store = _isolated_store(monkeypatch, tmp_path, [_row_with(field, value)])

    seen: list = []

    def _spy_fetch(funds, *, max_pages, **_kwargs):
        # 被调用 = 已越过 ledger_fingerprint / 份额时间线;参数 = 真正参与计算的那批行
        assert 2 <= max_pages <= 250
        seen.append([f.get("code") for f in funds])
        return OfficialNavFetch()

    monkeypatch.setattr(es, "fetch_official_nav_records", _spy_fetch)
    funds = es.earnings_funds(store)
    result = es.compute_monthly_earnings(store, funds, es.ledger_fingerprint(funds))

    assert isinstance(result.payload["months"], list)
    assert seen and "005827" in seen[0], \
        f"{field}={value!r}:脏行根本没参与收益日历计算(测试空跑)"


@pytest.mark.parametrize("value", _BAD_CONTAINER_VALUES)
@pytest.mark.parametrize("field", _CONTAINER_FIELDS_UNDER_TEST)
def test_update_created_is_fail_closed_on_broken_history(field, value, monkeypatch, tmp_path):
    """改建仓日期:坏 history **必须 409**,不许静默放行,更不许 500。

    ★ codex R7-P2:R6 把取值换成 `history_rows` 后不再崩,但 history 坏掉时它返回
    空列表 → `earliest_buy=None` → 「created 不得晚于最早买入日」这条业务约束被当成
    「没有买入流水」直接放行。fail-open 比 500 更坏:500 会被发现,静默放行不会
    (`_calc_holding_days` 从此按更短天数算,赎回费档位一直显示错)。
    """
    from fastapi import HTTPException
    from web.services import fund_service as fs
    from web.schemas import FundUpdatePayload
    store = _isolated_store(monkeypatch, tmp_path, [_row_with(field, value)])

    if field == "history":
        with pytest.raises(HTTPException) as e:
            fs.update_fund_entry("005827", FundUpdatePayload(created="2026-01-06"), store=store)
        assert e.value.status_code == 409, \
            f"history={value!r} 应 409 拒绝,实际 {e.value.status_code}"
        # 拒绝必须发生在**任何 mutation 之前**:磁盘上的 created 一字未改
        assert store.load_funds()[0]["created"] == "2026-01-05"
    else:
        # 其余容器与 created 校验无关,不该被这道守门误伤(过度 fail-closed 也是 bug)
        out = fs.update_fund_entry("005827", FundUpdatePayload(created="2026-01-06"), store=store)
        assert out["ok"] is True
        assert store.load_funds()[0]["created"] == "2026-01-06", "目标行没被真正改到 = 测试空跑"


# ★ codex R8-P1#2:R7 只守住了「history 是不是 list」,**条目**没守。
_BAD_BUY_DATES = [
    20260101,               # int:`payload.created > earliest_buy` 直接 TypeError → 500
    ["2026-01-01"],         # list:同上
    {"d": "2026-01-01"},    # dict:同上
    "not-a-date",           # 解析不出
    "",                     # 空串:旧实现被 `h.get("date")` 过滤掉 → 这笔 buy 凭空消失
    None,                   # 同上
]


@pytest.mark.parametrize("bad_date", _BAD_BUY_DATES)
def test_update_created_is_fail_closed_on_broken_buy_entries(bad_date, monkeypatch, tmp_path):
    """坏的 buy **条目**同样必须 409,且拒绝发生在任何 mutation 之前。

    实测 `history=[{"type":"buy","date":20260101}]`:

        TypeError: '>' not supported between instances of 'str' and 'int'  → 接口 500

    而且抛在 name/shares/cost 三处内存 mutation **之后**(同一请求里别处还会读到这个
    半改状态的 item)。空串 / None 是另一半:旧实现直接过滤掉,于是「最早买入日」少看
    一笔 → 本该拒绝的日期被放行 —— 校验链上的 fail-open 等于没校验。
    """
    from fastapi import HTTPException
    from web.services import fund_service as fs
    from web.schemas import FundUpdatePayload
    row = {"code": "005827", "name": "易方达蓝筹精选", "shares": "100", "cost": "1.5000",
           "created": "2026-01-05",
           "history": [{"type": "buy", "date": bad_date, "shares": "100"}]}
    store = _isolated_store(monkeypatch, tmp_path, [row])

    with pytest.raises(HTTPException) as e:
        fs.update_fund_entry(
            "005827",
            FundUpdatePayload(name="改个名", shares="1", created="2026-01-06"),
            store=store)
    assert e.value.status_code == 409, f"date={bad_date!r} 应 409,实际 {e.value.status_code}"
    # 三个字段一个都不许变:守门在第一处 mutation 之前
    back = store.load_funds()[0]
    assert back["created"] == "2026-01-05"
    assert back["name"] == "易方达蓝筹精选"
    assert str(back["shares"]) == "100"


@pytest.mark.parametrize("bad_entry", [7, "字符串", None, ["x"], 0.5, True])
def test_update_created_is_fail_closed_on_non_dict_history_entries(bad_entry, monkeypatch, tmp_path):
    """★ v1.9.23 codex R9-P1#1:`history_rows` 会**静默过滤非 dict 条目** ——
    于是 `history=[7]` 直接变成「没有买入流水」→ earliest=None → 约束放行,
    建仓日可以被改到任意晚的日期(实测)。校验链必须读 `container_entries` 的原始条目。
    """
    from fastapi import HTTPException
    from web.services import fund_service as fs
    from web.schemas import FundUpdatePayload
    row = {"code": "005827", "name": "x", "shares": "100", "cost": "1.5",
           "created": "2026-01-05", "history": [bad_entry]}
    store = _isolated_store(monkeypatch, tmp_path, [row])
    with pytest.raises(HTTPException) as e:
        fs.update_fund_entry("005827", FundUpdatePayload(created="2026-01-06"), store=store)
    assert e.value.status_code == 409, f"history=[{bad_entry!r}] 应 409"
    assert store.load_funds()[0]["created"] == "2026-01-05"


def test_update_created_compares_parsed_dates_not_strings(monkeypatch, tmp_path):
    """两种历史格式混用时必须按**日期**比,不是字典序。

    `"2026-01-06" < "20260101"`(`'-'` 的码位小于 `'0'`)—— 直接比字符串会把
    「建仓日 2026-01-06 晚于最早买入日 2026-01-01」判成合法,约束形同虚设。
    """
    from fastapi import HTTPException
    from web.services import fund_service as fs
    from web.schemas import FundUpdatePayload
    row = {"code": "005827", "name": "x", "shares": "100", "cost": "1.5", "created": "2026-01-01",
           "history": [{"type": "buy", "date": "20260101", "shares": "100"}]}   # 遗留紧凑格式
    store = _isolated_store(monkeypatch, tmp_path, [row])
    with pytest.raises(HTTPException) as e:
        fs.update_fund_entry("005827", FundUpdatePayload(created="2026-01-06"), store=store)
    assert e.value.status_code == 400
    assert "2026-01-01" in e.value.detail, "报错里应给出规范化后的最早买入日"
    assert store.load_funds()[0]["created"] == "2026-01-01"
