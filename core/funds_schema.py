'funds.json 加载期 schema。'
from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from pydantic import BaseModel, ConfigDict, ValidationInfo, field_validator, model_validator

from core.money import parse_dca_amount, stored_decimal
from core.timeutil import parse_ymd


_sanitizer_logger = logging.getLogger("core.fund_sanitizer")


# 规范 code 形态(与 `web.fund_ops._FUND_CODE_RE` / `validate_fund_code` 同一条规则:
# 所有经 API 进来的 code 都被 `_normalize_code` strip + 校验成这个形态)。
# 这里是**身份**口径的真源,见 `canonical_code`。
_CANONICAL_CODE_RE = re.compile(r"\d{6}")      # 一律用 fullmatch,别用 match(见 is_canonical_code)

# ── 非法原因(互斥,按上面判据顺序判定)────────────────────────────────────
REASON_NOT_DICT = "not_dict"
REASON_BAD_CODE = "bad_code"
REASON_BAD_NAME = "bad_name"
REASONS = (REASON_NOT_DICT, REASON_BAD_CODE, REASON_BAD_NAME)
# 身份不可编造 → 跳过;展示字段可兜底 → 保留。改这张表前先读模块 docstring 的 ☠ 段。
DROP_REASONS = frozenset({REASON_NOT_DICT, REASON_BAD_CODE})
REPAIR_REASONS = frozenset({REASON_BAD_NAME})


def is_dropped(reason) -> bool:
    """行级原因是否意味着「业务视图剔除、磁盘原样保留」(v1.12.23 T11 第⑤组统一):合法(None)与可兜底
    (`REPAIR_REASONS`)之外的一切原因 —— 含未登记的新原因 —— 都剔除(fail-closed)。

    此前 `addressable_rows` / `merge_back_dropped` / `canonical_code` / config 隔离行登记按 `DROP_REASONS`
    白名单判(新原因会放行),`project_fund_list` / `validate_rows` 按「非合法非兜底即剔除」判 —— 新增原因忘了
    登记时两边会分歧。现在全部走本函数,`DROP_REASONS` 只作已知原因的文档 / 计数常量。"""
    return reason is not None and reason not in REPAIR_REASONS

# ── 兜底名标记(内存投影专用)────────────────────────────────────────────────
# `_fc_` 前缀:funds.json 是用户可编辑的纯文件,选一个不会撞真实字段的内部命名空间。
# 语义见模块 docstring「★ NAME_REPAIRED_FLAG」段:带此标记的行,`name` 是投影造出来的
# code 兜底值,**不是真名** —— 任何「按名称推断」的消费方(尤其 monitor 的关键字兜底锚)
# 必须先问 `is_name_repaired` 再决定要不要推、要不要把结果写进全局共享 cache。
NAME_REPAIRED_FLAG = "_fc_name_repaired"

# ── 展示名兜底(display_name_or_code)────────────────────────────────────────
# 既拿不出可用 name、也拿不出可用 code 的行(non-dict / bad_code)在日志与展示里的占位。
# 这类行本来就被 `DROP_REASONS` 挡在所有业务视图之外,占位只会出现在诊断日志里;
# 取一个显式的中文占位而不是空串,是为了「日志里能看出这里有一行坏数据」而不是一片空白。
UNKNOWN_FUND_DISPLAY = "(未知基金)"

# ── 子容器字段(见模块 docstring「★ 子容器层」)──────────────────────────────
# 磁盘上这几个字段应当是 list;实际可以是任意 JSON 类型,行级判据管不到。
FIELD_HISTORY = "history"
FIELD_PENDING_SELLS = "pending_sells"
FIELD_PENDING_BUYS = "pending_buys"
FIELD_FAILED_PENDING = "failed_pending"
FIELD_FAILED_PENDING_BUYS = "failed_pending_buys"
# legacy 单值(v0.5.x 时代的 `pending_sell`,值是**一个 dict** 而非队列)。
# 不属于 CONTAINER_FIELDS —— 它不是容器,取法见 `legacy_pending_sell_row`。
FIELD_LEGACY_PENDING_SELL = "pending_sell"
CONTAINER_FIELDS = (
    FIELD_HISTORY,
    FIELD_PENDING_SELLS,
    FIELD_PENDING_BUYS,
    FIELD_FAILED_PENDING,
    FIELD_FAILED_PENDING_BUYS,
)

# 同一份脏数据的重复 warning 最短间隔(秒)。首页 5s 一刷,不限频会把日志刷爆。
# 首次一定立即打,之后按 (scope, consumer, 原因分布) 压制。
WARN_MIN_INTERVAL_SEC = 300.0
# 单条 warning 里最多列几个原始下标(定位够用即可,不是清单;完整计数走 health)。
_MAX_LOGGED_INDICES = 8

_WARN_LOCK = threading.Lock()
_WARN_LAST: dict[str, float] = {}


def _is_usable_str(value) -> bool:
    """「可用字符串」的**唯一**定义:是 str、且 strip 后非空。

    `classify_fund_row` 与 `display_name_or_code` 共用这一条,不许各写一份 —— 本模块存在的
    理由就是消灭近似判据,自己内部先做到。改这条等于同时改 code 与 name 的合法性口径。
    """
    return isinstance(value, str) and bool(value.strip())


def classify_fund_row(item):
    """返回非法原因(`REASON_*`),合法行返回 None。判据见模块 docstring。"""
    if not isinstance(item, dict):
        return REASON_NOT_DICT
    if not _is_usable_str(item.get("code")):
        return REASON_BAD_CODE
    if not _is_usable_str(item.get("name")):
        return REASON_BAD_NAME
    return None


def canonical_code(item):
    """该行用于**身份比较**的 code:`item["code"]` 去首尾空白;拿不出可用 code → None。

    ★ v1.9.23 codex R8-P1#4:`classify_fund_row` 只要求「非空 str」,于是磁盘上
    `" 005827 "` 被判合法、进 `addressable_rows`,可 CRUD **根本够不着它** ——
    `fund_service._normalize_code` 先 strip 再校验六位,`get_fund_index` 却拿
    `item["code"] == code` 原样比,永远不等。实测:

        get_fund_index([{"code": " 005827 "}], "005827") -> None

    结果是一行「界面改不动、金额照常计入合计」的幽灵持仓,而重复检查也看不出它跟
    `"005827"` 是同一只。这里给出**唯一**的身份口径:比较一律走本函数。

    为什么是 strip 而不是判 bad_code(与 codex 建议的方向相反,记在这里备查):
    判 bad_code 会把这一行踢出 `addressable_rows` → 它的份额 / 成本**从所有合计里
    消失**。而这行数据本身是好的,只是 code 前后多了空白 —— 正确的结果是「让它重新
    可管理」,不是「把用户的钱从总额里拿掉」。`_normalize_code` 早就对**入参**做同样的
    strip,这里只是把同一条规则用到**盘上那一侧**,不是新的猜测,也不写回磁盘。
    真正拼不出规范身份的(如 `"ABC"`)同样不删钱(v1.12.62 前由 health 的 `code` 规范性诊断点名)。

    ☠ 不要拿本函数去替换 `addressable_codes`:那一份的消费方(user_cache 孤儿清理)
    比的是 **cache 的 key**,而 cache key 来自 `item["code"]` 原样值 —— 一边规范化
    一边不规范化,会把好好的 slot 判成孤儿删掉。两处问的不是同一个问题。
    """
    if is_dropped(classify_fund_row(item)):
        return None
    return item["code"].strip()


def matching_cache_keys(mapping, code) -> list:
    """`cache` / `user_cache` 里所有**规范身份等于 `code`** 的 key(通常 0 或 1 个)。

    ★ v1.9.23 codex R9-P1#4:R8 把 CRUD 的定位口径改成了 `canonical_code`(strip 后比),
    但 cache 的 key 来自 `item["code"]` **原样值** —— 于是磁盘上写着 `" 005827 "` 的行,
    买卖能改到了,买卖之后 `invalidate_intraday_pnl_snapshot("005827")` 却清不掉它的
    盘中快照:`/api/portfolio` 继续按**变动前份额**展示今日预估收益,一个你已经不再
    持有那么多份的金额。规范化只做了一半,比不做更难查。

    为什么不是「把 cache 也规范化」:那要动 monitor 的写 key,而 cache 是**实例级共享**
    文件,改 key 等于让所有历史 slot 一次性变孤儿(误差四表、buy_ljjz_map 全丢)。
    读侧做兼容(一个规范身份 → 找出所有等价的原始 key)零风险、也不需要迁移。

    `code` 应当已是规范形态(路由层 `_normalize_code` 的产物);非 str 或空一律返回 []。
    """
    if not _is_usable_str(code) or not isinstance(mapping, dict):
        return []
    want = code.strip()
    return [k for k in mapping if isinstance(k, str) and k.strip() == want]


def is_canonical_code(value) -> bool:
    """code 是否已是**规范形态**(严格六位数字、无空白)。

    非规范不等于非法 —— 见 `canonical_code` 的说明,这类行照常参与合计,只是由
    health 出一条 warning 让运维知道「这行 CRUD 可能反直觉 / 需要手工订正」。
    """
    # ★ R9 低优先级:`match` + `$` 会放过**尾随换行**(`"005827\n"` 判成规范),
    # 而那正是手工编辑 funds.json 最容易留下的形态。用 fullmatch。
    return isinstance(value, str) and bool(_CANONICAL_CODE_RE.fullmatch(value))


def display_name_or_code(item) -> str:
    """该行在**日志 / 展示**里该叫什么。恒返回非空 str,永不抛。

    v1.9.23 R5 codex 第三轮 #2:`monitor` 结算里的 `disp = item.get("name") or code`
    是**近似判据** —— 只挡 `None` 与空串,挡不住 `REASON_BAD_NAME` 覆盖的其余情形:

        name = "   "        → 旧写法 truthy,结算消息变成一串空白,运维看不出是哪只
        name = 123 / {...}  → 旧写法 truthy,消息里直接糊上 `123` / dict 字面量

    判据完全复用 `classify_fund_row`(不是第三套 if):

        合法行(reason=None)          → `item["name"]`
        `REASON_BAD_NAME`             → `item["code"]`(判据已保证是可用 str)
        `REASON_BAD_CODE` / 非 dict   → 退而求其次找可用 name,再退 `UNKNOWN_FUND_DISPLAY`

    最后一档只会出现在诊断日志里:`REASON_BAD_CODE` 与非 dict 行都在 `DROP_REASONS` 内,
    `addressable_rows` / `project_fund_list` 已把它们挡在所有业务视图之外。
    """
    reason = classify_fund_row(item)
    if reason is None:
        return item["name"]
    if reason == REASON_BAD_NAME:
        return item["code"]
    # 走到这里 code 不可用(bad_code / 非 dict):name 若恰好可用就用 name,否则占位。
    if isinstance(item, dict) and _is_usable_str(item.get("name")):
        return item["name"]
    return UNKNOWN_FUND_DISPLAY


def addressable_rows(fund_list) -> list:
    """**写入链**专用:原始 dict **引用**中「拿得出可用 code」的那些行。

    与 `project_fund_list` 的分工(别混用):
      - `project_fund_list` 产出**副本**(补 name + 打标记),给读取 / 展示链;
      - 本函数产出**原件引用**,给写入链(结算等)—— 调用方要 mutate 的必须是原件,
        且落盘时须写回**完整原列表**(含脏行),故绝不能拿净化副本去保存。

    判据与 `classify_fund_row` 同源,不是近似:排除 `DROP_REASONS`
    (非 dict / code 非字符串或空),**保留** `REASON_BAD_NAME` —— 缺 name 只是
    展示问题,不该阻断结算。调用方展示时用 `display_name_or_code(item)`
    (v1.9.23 codex R4-P2:此处原先写的 `item.get("name") or item["code"]` 正是本轮
    要消灭的近似判据 —— 它挡不住纯空白 / 数字 / dict 形态的 name)。

    ★ 后置契约:返回的每一行都满足 `isinstance(item["code"], str) and item["code"].strip()`,
    所以下游可以安全硬读 `item["code"]`,也可以安全放进 set / dict key
    (v1.9.23 codex R2:code 为 list/dict 时旧的 `item.get("code")` 近似判据
    会让集合推导抛 unhashable TypeError)。
    """
    return [
        item for item in (fund_list or [])
        if not is_dropped(classify_fund_row(item))
    ]


def addressable_rows_with_index(fund_list) -> list:
    """`addressable_rows` 的每一行 + 它在**原列表**里的下标,`[(idx, item), ...]`。

    给**诊断 / 定位链**:扫描要把「哪一行出了问题」报给运维(v1.12.62 前经 health 透出),报的必须是
    原始下标 —— 拿 `addressable_rows` 的过滤后子列表下标去数 funds.json 会错位
    (脏行排在目标之前时左移,同 `fund_ops.get_fund_index` 的下标语义教训)。
    于是这类调用方原先只能自己写 `for i, x in enumerate(fund_list): if classify_fund_row(x)
    in DROP_REASONS: continue` —— 又是一份手抄判据。这里给出原语,判据只此一份。

    ★ 与 `addressable_codes` 同口径:`item["code"]` **原样**取,不 strip。
    (R8 起 `get_fund_index` 的**身份比较**已改走 `canonical_code`,而本函数与
    `addressable_codes` 服务的是 **cache key** 那一侧 —— cache 按 `item["code"]`
    原样值建键,这里一 strip 就会把好好的 slot 判成孤儿。两侧问的不是同一个问题,
    见 `canonical_code` 的 ☠ 段与 `matching_cache_keys`。)
    """
    return [
        (idx, item) for idx, item in enumerate(fund_list or [])
        if not is_dropped(classify_fund_row(item))
    ]


def addressable_codes(fund_list) -> set:
    """`addressable_rows` 那批行的 code 集合。恒为可哈希的非空 str。"""
    return {item["code"] for item in addressable_rows(fund_list)}


def merge_back_dropped(original_list, kept_rows) -> list:
    '**整表替换型写入**的收口原语:把被 `DROP_REASONS` 排除的原行按原相对位置补回。'
    result = list(kept_rows or [])
    for row in result:
        if is_dropped(classify_fund_row(row)):
            raise ValueError(
                "merge_back_dropped: kept_rows 不得含 DROP_REASONS 行"
                f"({classify_fund_row(row)});请先过 addressable_rows。"
                "混进来时本函数只能保证不重复补、无法把它搬回原下标。")
    if not isinstance(original_list, list):
        return result
    # ★ v1.9.23 codex R4-P1:必须按**出现次数**匹配,不能用 id 集合。
    # JSON 里的两个 null 加载后是**同一个** None 单例(小整数 -5..256、True/False 同理),
    # 集合语义下第二个会被当成「已在 result 里」而跳过 → [null, null, 行] 落盘变
    # [null, 行],3 行变 2 行 = 静默删用户数据。计数匹配才能让每个原始位置各补一次。
    from collections import Counter
    remaining = Counter(id(row) for row in result)
    for idx, item in enumerate(original_list):
        if not is_dropped(classify_fund_row(item)):
            continue
        key = id(item)
        if remaining.get(key):
            remaining[key] -= 1   # 这一份已由 kept_rows 带着,不重复补
            continue
        result.insert(min(idx, len(result)), item)
    return result


# ── 子容器取值(见模块 docstring「★ 子容器层」)────────────────────────────────

def container_entries(item, field) -> tuple[list, bool]:
    """子容器 `item[field]` 的**原样条目** + 容器合法性,fail-closed。给**写入 / 结算链**。

    返回 `(entries, ok)`:

        字段**不存在**        → `([], True)`   合法的空队列,没什么要做的
        值是 list              → `(list(值), True)`  元素**原样**给出,**不过滤非 dict 条目**
        值是 None 或其他类型   → `([], False)`  ☠ 容器非法

    ★ v1.9.23 codex R4-P1:显式 `null` 必须与「字段不存在」**分开**判。
    两者 `item.get(field)` 都返回 None,但语义完全不同:
    `{"history": null}` 是**损坏的容器**,而 `item.setdefault("history", [])` 对已存在的
    None 值**不会替换**、直接返回 None → `None.append(...)` 抛。
    实测后果:`_settle_pending_buys` 的守门放行 → 先改 `shares`/`cost`、先生成
    「加仓已结算」消息 → 到 append history 才抛 → 被 except 吞成 retry → pending 保留
    → **下一轮再加一次仓**(实测 100 → 150 → 200,每轮都报结算成功)。这是数据损坏,
    不是崩溃。故 None 一律 fail-closed。

    `ok=False` 时调用方必须 fail-closed:**跳过该队列的结算、原样保留该字段、不归档其内容**。
    绝不猜用户本意 —— dict 容器 `for` 迭代出的是 key 字符串,把 key 当条目归档再
    `pop` 掉原字段就是真实的数据损坏(见模块 docstring ☠ 段)。

    为什么**不**替调用方过滤非 dict 条目:`monitor._settle_pending_sells` 对「条目非 dict」
    有既定的 `failed_pending` 归档语义(带 `original_type` / `raw` 供 health 定位),原语若
    先过滤掉,那批脏条目就变成静默丢失。读取链要「只要 dict 条目」请用 `rows_of`。

    ★ 外层 list 是新建的(调用方 `append`/`pop` 不会反噬原字段),元素是**原 dict 引用**
    (`snapshot_service._iter_pending_sells` 的 `id(entry)` 身份契约依赖这点)。
    行级非法(非 dict 行)不由本函数判定 —— 那是 `classify_fund_row` / `addressable_rows`
    的职责,本函数对非 dict 行返回 `([], True)`(没有队列 = 没什么可结算)。
    """
    if not isinstance(item, dict):
        return [], True
    if field not in item:
        return [], True          # 字段不存在 = 真的没有队列
    value = item[field]
    if isinstance(value, list):
        return list(value), True
    return [], False             # 含显式 None:损坏的容器,不是空队列


def rows_of(item, field) -> list:
    """子容器 `item[field]` 里**是 dict 的条目**(原件引用)。恒返回 list,永不抛。

    给**读取 / 展示链**(合计、导出、时间线、指纹):它们对脏条目本来就是 `continue` 跳过,
    没有归档语义,所以容器非法与条目非 dict 一律视作「这行没有可用条目」。
    要区分「容器非法」与「空队列」请改用 `container_entries`。
    """
    entries, _ok = container_entries(item, field)
    return [entry for entry in entries if isinstance(entry, dict)]


def history_rows(item) -> list:
    """`item["history"]` 里的 dict 条目。取代各处的 `item.get("history", [])` 裸迭代。"""
    return rows_of(item, FIELD_HISTORY)


def pending_buy_rows(item) -> list:
    """`item["pending_buys"]` 里的 dict 条目。"""
    return rows_of(item, FIELD_PENDING_BUYS)


def legacy_pending_sell_row(item):
    """legacy 单值 `item["pending_sell"]`,是 dict 才认,否则 None。

    v0.5.x 时代卖出只存一笔,值是**一个 dict** 不是队列。`monitor._settle_pending_sells`
    会在结算时把它迁移进 `pending_sells` 并删除原字段,但磁盘上仍可能残留。
    口径与 `fund_ops._compute_pending_count` 的 `isinstance(..., dict)` 一致
    (只 truthy 检查会让坏 legacy 值多计一笔,而金额侧不计 → count 与金额对不上)。
    """
    if not isinstance(item, dict):
        return None
    legacy = item.get(FIELD_LEGACY_PENDING_SELL)
    return legacy if isinstance(legacy, dict) else None


def pending_sell_rows(item) -> list:
    """`pending_sells` 的 dict 条目 **+** legacy `pending_sell`(若为 dict),后者接在末尾。

    口径 = `fund_ops._compute_pending_market` / `_compute_pending_count`:两者**并存时合计**
    (legacy 未迁移完的过渡态里,两笔钱都真的在途)。

    ⚠ 另一种 legacy 口径是「`pending_sells` 为空时才承接 legacy」
    (`monitor._build_pending_detail` / `_prefetch_settle_navs`,为的是不双计同一笔卖出)。
    那种消费方**不要**用本函数,请自行组合
    `container_entries(item, FIELD_PENDING_SELLS)` + `legacy_pending_sell_row(item)`。
    """
    rows = rows_of(item, FIELD_PENDING_SELLS)
    legacy = legacy_pending_sell_row(item)
    if legacy is not None:
        rows.append(legacy)
    return rows


def scan_container_fields(fund_list, fields=CONTAINER_FIELDS) -> dict:
    """**读原始行**统计「容器字段不是 list」的行 —— 诊断入口(v1.12.62 前由 health 调),不过滤、不告警。

    与 `scan_fund_list` 同一分工:业务侧 fail-closed 跳过多少,扫描就如实统计多少。
    否则「结算悄悄不做了」在运维眼里就是「pending 卡着不动」,查不到根因。

    返回::

        {"total": 非法 (行, 字段) 对的总数,
         "by_field": {字段名: 非法计数},
         "indices": [涉及的原始行下标,升序去重],
         "rows": [{"index": 原始下标, "fields": [该行非法的字段名, ...]}, ...]}

    只报下标与字段名,**不含任何原始行内容**(红线 3)。非 dict 行跳过 —— 行级非法由
    `scan_fund_list` 报,两份报告各管一层,不重复计数。
    """
    by_field = {f: 0 for f in fields}
    indices: list[int] = []
    rows: list[dict] = []
    if not isinstance(fund_list, list):
        return {"total": 0, "by_field": by_field, "indices": indices, "rows": rows}
    for idx, item in enumerate(fund_list):
        if not isinstance(item, dict):
            continue
        bad = [f for f in fields if not container_entries(item, f)[1]]
        if not bad:
            continue
        for f in bad:
            by_field[f] += 1
        indices.append(idx)
        rows.append({"index": idx, "fields": bad})
    return {
        "total": sum(by_field.values()),
        "by_field": by_field,
        "indices": indices,
        "rows": rows,
    }


def is_name_repaired(item) -> bool:
    """该行的 `name` 是否为**投影兜底值**(= code,不是用户填的真名)。

    `monitor._init_strategies` / `_backfill_anchor_source` 用它决定「能不能拿这个 name 去
    做关键字锚推断」——不能,因为推断结果会落进**全局共享**的 quant_engine_cache.json,
    把别的用户同 code 的锚一起钉死(见模块 docstring「★ NAME_REPAIRED_FLAG」段)。
    非 dict / 无标记一律 False(默认信任 name),标记只做加法。
    """
    return isinstance(item, dict) and bool(item.get(NAME_REPAIRED_FLAG))


def scan_fund_list(fund_list) -> dict:
    """**读原始行**统计非法记录,不过滤、不告警 —— 「如实报告」入口(读取链限频告警用它)。

    返回 `{"total", "by_reason": {REASON_*: int}, "indices": [原始下标],
           "dropped": int, "repaired": int}`。
    `indices` 是 `funds.json` 里的**原始位置**,运维照着就能定位坏行;不含任何原始行内容。
    `dropped` / `repaired` 让运维一眼看出「有几只基金没进合计」与「有几只只是没名字」。
    """
    by_reason = {r: 0 for r in REASONS}
    indices: list[int] = []
    if not isinstance(fund_list, list):
        # funds.json 顶层 funds 不是 list(整份损坏)。这里不报「N 条非法」——
        # 条数无从谈起;调用方(sanitize)会退化成空视图,并另打「顶层不是 list」告警。
        return {"total": 0, "by_reason": by_reason, "indices": indices,
                "dropped": 0, "repaired": 0}
    for idx, item in enumerate(fund_list):
        reason = classify_fund_row(item)
        if reason is None:
            continue
        by_reason[reason] = by_reason.get(reason, 0) + 1
        indices.append(idx)
    return {
        "total": len(indices),
        "by_reason": by_reason,
        "indices": indices,
        "dropped": sum(n for r, n in by_reason.items() if is_dropped(r)),
        "repaired": sum(n for r, n in by_reason.items() if r in REPAIR_REASONS),
    }


def project_fund_list(fund_list) -> list:
    """**纯投影**:与 `sanitize_fund_list` 完全同一变换,但不扫描、不告警、不返回报告。

    `sanitize_*` 是业务读取入口(要 warning + report);本函数是**比较基线**入口,
    给 `core.user_cache_guard` 在锁内重算 token 用 —— 守门每轮都调,绝不能刷 warning,
    也不该为了拿视图去走一遍报告统计。

    契约见模块 docstring「投影的确定性契约」:幂等、确定、对真实修复敏感。
    ★ 投影逻辑只写这一份:`sanitize_fund_list_with_report` 也调它,不许各写一遍。
    """
    if not isinstance(fund_list, list):
        # 整份损坏:退化成空视图(与 sanitize 同口径),不抛。
        return []
    view = []
    for item in fund_list:
        reason = classify_fund_row(item)
        # DROP_REASONS 与任何**未登记**的新原因都跳过(`is_dropped`)—— 新增判据时默认 fail-closed,
        # 忘了登记只会少一行(可见、可查),不会把没验证过的行放进业务视图。
        if not is_dropped(reason):
            view.append(view_row(item, reason))
    return view


def view_row(item, reason):
    """单行读取视图(`project_fund_list` 与 `validate_rows` 共用，FundTable.views 与投影逐位相同由此保证):
    合法行原对象;可兜底行浅拷贝 + 补 name(code 已被判据保证是非空 str)+ 打 NAME_REPAIRED_FLAG,
    不改原 dict —— 下游据此知道这个 name 是投影造的，不能拿去做关键字锚推断。调用方先排除 `is_dropped` 行。"""
    if reason is None:
        return item
    return {**item, "name": item["code"], NAME_REPAIRED_FLAG: True}


def sanitize_fund_list_with_report(fund_list, *, consumer: str, scope=None) -> tuple[list, dict]:
    """返回 (净化后的只读视图, `scan_fund_list` 报告)。有坏行时打一条**限频** warning。

    - 全干净(绝大多数情况)→ **原样返回同一个 list 对象**,零拷贝、零行为变化。
    - 有坏行 → 返回 `project_fund_list` 的新 list:`DROP_REASONS` 的行剔除,
      `REPAIR_REASONS` 的行换成补好 `name` + 打了 `NAME_REPAIRED_FLAG` 的浅拷贝,
      其余元素仍是**原 dict 对象**(下游就地写入语义不变)。
    - `fund_list` 整体不是 list → 返回 `[]`(整份损坏时也不让请求挂掉)。

    `consumer` 用于日志定位(monitor / valuation / watchlist / snapshot …);
    `scope` 只参与限频 key,**不写进日志**。
    """
    report = warn_if_dirty(fund_list, consumer=consumer, scope=scope)
    if not isinstance(fund_list, list):
        return [], report
    if report["total"] == 0:
        return fund_list, report
    return project_fund_list(fund_list), report


def warn_if_dirty(fund_list, *, consumer: str, scope=None) -> dict:
    """读取链告警(v1.12.23 T11 第③组抽出):扫描原始行，返回 `scan_fund_list` 报告;有坏行时按
    (scope, consumer, 原因分布)限频打一条 warning,顶层不是 list 时打顶层损坏告警。

    `sanitize_fund_list_with_report` 与 `core.funds_schema.read_views`(FundTable 读取视图)共用这一份:
    告警文案与限频表只有一处，读取链换成 FundTable 后日志口径不变。
    """
    report = scan_fund_list(fund_list)
    if not isinstance(fund_list, list):
        # ★ v1.9.23 codex R8-P1#3:顶层整份损坏时**退化成空视图**是对的(不能猜),
        # 但此前它是**完全静默**的 —— report["total"]==0 让 `_warn_dirty` 也不打,
        # 于是「所有持仓凭空消失」在日志里一个字都没有,面板还全绿。
        # 「读出来不是 list」与「读出来是空 list」是两种截然不同的事,不能共用同一表示。
        _warn_toplevel_broken(consumer, scope, fund_list)
    elif report["total"]:
        _warn_dirty(consumer, scope, report)
    return report


def sanitize_fund_list(fund_list, *, consumer: str, scope=None) -> list:
    """`sanitize_fund_list_with_report` 的常用形态:只要净化视图。"""
    clean, _report = sanitize_fund_list_with_report(fund_list, consumer=consumer, scope=scope)
    return clean


def _warn_toplevel_broken(consumer: str, scope, fund_list) -> None:
    """顶层 `funds` 不是 list —— 所有持仓一次性从业务视图里消失,必须有声音。

    只出**类型名**,不出内容(红线 3:warning 不含任何原始用户数据)。限频 key 不含
    条数(没有条数可言),按 (scope, consumer, 类型) 压。
    """
    tname = type(fund_list).__name__
    if not _should_warn(f"{scope or ''}|{consumer}|toplevel:{tname}"):
        return
    _sanitizer_logger.warning(
        "funds.json 顶层 funds 不是 list(实际 %s)——**全部持仓**已从读取视图中消失"
        "(consumer=%s)。磁盘数据未做任何改动;可在服务器运行 scripts/preflight_funds_schema.py 核对",
        tname, consumer,
    )


def _warn_dirty(consumer: str, scope, report: dict) -> None:
    detail = ",".join(f"{r}={n}" for r, n in report["by_reason"].items() if n)
    # 限频 key 含原因分布:脏行数量/种类变化(新坏行出现)会立刻再打一条,不被上一条压住。
    key = f"{scope or ''}|{consumer}|{detail}"
    if not _should_warn(key):
        return
    shown = report["indices"][:_MAX_LOGGED_INDICES]
    suffix = "" if report["total"] <= _MAX_LOGGED_INDICES else f"(仅列前 {_MAX_LOGGED_INDICES} 个)"
    _sanitizer_logger.warning(
        "funds.json 含 %d 条非法记录(跳过 %d / 兜底 %d),读取视图已处理"
        "(consumer=%s;%s);原始下标 %s%s。磁盘数据未做任何改动,"
        "可在服务器运行 scripts/preflight_funds_schema.py 核对",
        report["total"], report["dropped"], report["repaired"], consumer, detail, shown, suffix,
    )


def _should_warn(key: str, interval: float = WARN_MIN_INTERVAL_SEC) -> bool:
    """限频闸:同一 key 首次一定放行,之后 interval 秒内压制。

    与 `core.user_cache_guard._should_warn` 是同款闸但**故意各自独立**:那边按
    (用户 × writer × 失败原因)压 user_cache 写入告警,这边按 (用户 × 消费者 × 脏行分布)
    压读取视图告警,两者节流互不影响 —— 共用一张表会让一边的噪声压掉另一边的首次告警。
    """
    now = time.monotonic()
    with _WARN_LOCK:
        last = _WARN_LAST.get(key)
        if last is not None and (now - last) < interval:
            return False
        _WARN_LAST[key] = now
        return True


def reset_warn_state() -> None:
    '清空限频状态(测试隔离用。'
    with _WARN_LOCK:
        _WARN_LAST.clear()


# 与 core.config.FUNDS_SCHEMA_VERSION 同值;config 不 import 本模块(避免环),两处各写一份 + 测试钉住相等。
SCHEMA_VERSION = "1.1"

VERDICT_OK = "ok"
VERDICT_REPAIRED = "repaired"          # 仅缺 name:视图兜底 name=code + NAME_REPAIRED_FLAG
VERDICT_QUARANTINED = "quarantined"    # 非 dict / 无可用 code:业务视图剔除,磁盘原样保留
VERDICTS = (VERDICT_OK, VERDICT_REPAIRED, VERDICT_QUARANTINED)

SEV_ERROR = "error"
SEV_WARNING = "warning"
SEV_INFO = "info"

# 兼容形态编号(设计稿 §2.4)—— 预检与 health 按此计数
FORM_L1_LEGACY_PENDING_SELL = "L1_legacy_pending_sell"
FORM_L2_STRATEGY_RESIDUE = "L2_strategy_residue"
FORM_L3_CONTAINER_NOT_LIST = "L3_container_not_list"
FORM_L4_MONEY = "L4_money_unparseable"
FORM_L5_NAME_MISSING = "L5_name_missing"
FORM_L6_CODE_FORMAT = "L6_code_format"
FORM_L7_DUPLICATE_CODE = "L7_duplicate_code"
FORM_L8_SCHEMA_VERSION = "L8_schema_version"
FORM_L9_DOCUMENT_BROKEN = "L9_document_broken"
FORM_L10_ENTRY_SHAPE = "L10_entry_shape"
FORM_L11_DCA_SHAPE = "L11_dca_shape"
FORM_L12_CREATED_MISSING = "L12_created_missing"
FORMS = (
    FORM_L1_LEGACY_PENDING_SELL, FORM_L2_STRATEGY_RESIDUE, FORM_L3_CONTAINER_NOT_LIST, FORM_L4_MONEY,
    FORM_L5_NAME_MISSING, FORM_L6_CODE_FORMAT, FORM_L7_DUPLICATE_CODE, FORM_L8_SCHEMA_VERSION,
    FORM_L9_DOCUMENT_BROKEN, FORM_L10_ENTRY_SHAPE, FORM_L11_DCA_SHAPE, FORM_L12_CREATED_MISSING,
)

DCA_FREQS = ("daily", "weekly", "monthly")
PENDING_BUY_SOURCES = ("dca_prediction",)


class RowIssue(NamedTuple):
    """一条校验问题。`index` 是 funds 数组的原始下标(文档级 -1);`field` 是路径
    (`shares` / `history[3].nav` / `dca.freq` / `row` / `document`);`reason` 为机器可读短语,
    不含原始值;`form` 为命中的兼容形态编号(可空)。"""

    index: int
    field: str
    severity: str
    reason: str
    form: str | None = None


# ── 上下文工具:validator 通过 model_validate(..., context=...) 拿到 issues 收集器 ───────

def _record(info: ValidationInfo, field_name: str, severity: str, reason: str, form: str | None = None) -> None:
    ctx = info.context
    if not isinstance(ctx, dict) or not isinstance(ctx.get("issues"), list):
        return
    prefix = ctx.get("prefix") or ""
    path = f"{prefix}.{field_name}" if prefix else field_name
    ctx["issues"].append(RowIssue(ctx.get("index", -1), path, severity, reason, form))


def _check_money(v, kind: str, info: ValidationInfo, field_name: str, *, none_ok: bool) -> Any:
    """金额槽位:只校验不改值。None 按 `none_ok` 决定是否报;非 None 走 stored_decimal 契约。"""
    if v is None:
        if not none_ok:
            _record(info, field_name, SEV_ERROR, "缺失", FORM_L4_MONEY)
        return v
    d, why = stored_decimal(v, kind)
    if d is None:
        _record(info, field_name, SEV_ERROR, f"金额{why}", FORM_L4_MONEY)
    return v


def _check_date(v, info: ValidationInfo, field_name: str, *, none_ok: bool, form_missing: str | None = None) -> Any:
    """日期槽位:认 `YYYY-MM-DD`;遗留 `YYYYMMDD`(str 或 int)可解析 → info 级提示;解析不出 → error。"""
    if v is None:
        if not none_ok:
            _record(info, field_name, SEV_ERROR, "缺失", form_missing)
        return v
    # parse_ymd 只认 str;遗留形态 L10 还包括八位**整数** 20260101(早期 history 写法),这里显式认下来
    probe = str(v) if isinstance(v, int) and not isinstance(v, bool) and 10000101 <= v <= 99991231 else v
    if parse_ymd(probe) is None:
        _record(info, field_name, SEV_ERROR, "日期无法解析")
        return v
    if not (isinstance(v, str) and len(v) == 10 and v[4] == "-" and v[7] == "-"):
        _record(info, field_name, SEV_INFO, "遗留日期形态(非 YYYY-MM-DD)", FORM_L10_ENTRY_SHAPE)
    return v


class _Lenient(BaseModel):
    """所有磁盘模型的基类:未知键原样保留;字段都是 `Any` + validator 只记 issue,**从不抛**。
    `validate_default=True`:缺失的键也过一遍 validator(默认 None),「必填缺失」才报得出来。"""

    model_config = ConfigDict(extra="allow", validate_default=True)


# ── 子容器条目 ────────────────────────────────────────────────────────────

class HistoryRow(_Lenient):
    type: Any = None
    date: Any = None
    shares: Any = None
    nav: Any = None
    fee_rate: Any = None
    pnl: Any = None
    # v1.14.3 起顺延成交的流水带上原定成交日(`date` 是实际成交的净值日);v1.15.5 起纳入校验。
    applied_date: Any = None

    @field_validator("type", mode="before")
    @classmethod
    def _type(cls, v, info: ValidationInfo):
        if v not in ("buy", "sell"):
            _record(info, "type", SEV_ERROR, "history 条目 type 非 buy/sell", FORM_L10_ENTRY_SHAPE)
        return v

    @field_validator("applied_date", mode="before")
    @classmethod
    def _applied_date(cls, v, info: ValidationInfo):
        return _check_date(v, info, "applied_date", none_ok=True)

    @field_validator("date", mode="before")
    @classmethod
    def _date(cls, v, info: ValidationInfo):
        return _check_date(v, info, "date", none_ok=False, form_missing=FORM_L10_ENTRY_SHAPE)

    @field_validator("shares", mode="before")
    @classmethod
    def _shares(cls, v, info: ValidationInfo):
        return _check_money(v, "holding_shares", info, "shares", none_ok=False)

    @field_validator("nav", mode="before")
    @classmethod
    def _nav(cls, v, info: ValidationInfo):
        return _check_money(v, "nav", info, "nav", none_ok=True)

    @field_validator("fee_rate", mode="before")
    @classmethod
    def _fee(cls, v, info: ValidationInfo):
        return _check_money(v, "fee_rate", info, "fee_rate", none_ok=True)


class PendingSell(_Lenient):
    sell_shares: Any = None
    old_shares: Any = None
    old_cost: Any = None
    allocated_cost: Any = None
    sell_date: Any = None
    fee_rate: Any = None
    submitted_at: Any = None
    is_clear: Any = None
    cutoff_mode: Any = None
    retry_count: Any = None
    last_error: Any = None

    @field_validator("sell_shares", mode="before")
    @classmethod
    def _sell_shares(cls, v, info: ValidationInfo):
        return _check_money(v, "holding_shares", info, "sell_shares", none_ok=False)

    @field_validator("old_shares", mode="before")
    @classmethod
    def _old_shares(cls, v, info: ValidationInfo):
        return _check_money(v, "holding_shares", info, "old_shares", none_ok=True)

    @field_validator("old_cost", mode="before")
    @classmethod
    def _old_cost(cls, v, info: ValidationInfo):
        return _check_money(v, "cost", info, "old_cost", none_ok=True)

    @field_validator("allocated_cost", mode="before")
    @classmethod
    def _allocated_cost(cls, v, info: ValidationInfo):
        return _check_money(v, "total_cost", info, "allocated_cost", none_ok=True)

    @field_validator("fee_rate", mode="before")
    @classmethod
    def _fee(cls, v, info: ValidationInfo):
        return _check_money(v, "fee_rate", info, "fee_rate", none_ok=True)

    @field_validator("sell_date", mode="before")
    @classmethod
    def _sell_date(cls, v, info: ValidationInfo):
        return _check_date(v, info, "sell_date", none_ok=False, form_missing=FORM_L10_ENTRY_SHAPE)

    @field_validator("retry_count", mode="before")
    @classmethod
    def _retry(cls, v, info: ValidationInfo):
        if v is not None and not (isinstance(v, int) and not isinstance(v, bool) and v >= 0):
            _record(info, "retry_count", SEV_WARNING, "retry_count 非非负整数", FORM_L10_ENTRY_SHAPE)
        return v


class PendingBuy(_Lenient):
    buy_amount: Any = None
    fee_rate: Any = None
    buy_date: Any = None
    submitted_at: Any = None
    retry_count: Any = None
    last_error: Any = None
    src: Any = None
    cutoff_mode: Any = None

    @field_validator("buy_amount", mode="before")
    @classmethod
    def _amount(cls, v, info: ValidationInfo):
        return _check_money(v, "amount", info, "buy_amount", none_ok=False)

    @field_validator("fee_rate", mode="before")
    @classmethod
    def _fee(cls, v, info: ValidationInfo):
        return _check_money(v, "fee_rate", info, "fee_rate", none_ok=True)

    @field_validator("buy_date", mode="before")
    @classmethod
    def _buy_date(cls, v, info: ValidationInfo):
        return _check_date(v, info, "buy_date", none_ok=False, form_missing=FORM_L10_ENTRY_SHAPE)

    @field_validator("retry_count", mode="before")
    @classmethod
    def _retry(cls, v, info: ValidationInfo):
        if v is not None and not (isinstance(v, int) and not isinstance(v, bool) and v >= 0):
            _record(info, "retry_count", SEV_WARNING, "retry_count 非非负整数", FORM_L10_ENTRY_SHAPE)
        return v

    @field_validator("src", mode="before")
    @classmethod
    def _src(cls, v, info: ValidationInfo):
        if v is not None and v not in PENDING_BUY_SOURCES:
            _record(info, "src", SEV_WARNING, "pending_buys 条目 src 未知", FORM_L10_ENTRY_SHAPE)
        return v


class FailedPendingSell(PendingSell):
    """归档条目:除结算字段外还带 `raw` / `original_type` / 失败原因;不再额外判据(已经出队)。"""

    @field_validator("sell_shares", mode="before")
    @classmethod
    def _sell_shares(cls, v, info: ValidationInfo):
        return v      # 归档态可能只剩 raw / original_type,不按在途契约苛责

    @field_validator("sell_date", mode="before")
    @classmethod
    def _sell_date(cls, v, info: ValidationInfo):
        return v


class FailedPendingBuy(PendingBuy):
    @field_validator("buy_amount", mode="before")
    @classmethod
    def _amount(cls, v, info: ValidationInfo):
        return v

    @field_validator("buy_date", mode="before")
    @classmethod
    def _buy_date(cls, v, info: ValidationInfo):
        return v


class DcaPlan(_Lenient):
    amount: Any = None
    freq: Any = None
    day: Any = None

    @field_validator("amount", mode="before")
    @classmethod
    def _amount(cls, v, info: ValidationInfo):
        q, why = parse_dca_amount(v)
        if q is None:
            _record(info, "amount", SEV_ERROR, f"定投金额{why}", FORM_L11_DCA_SHAPE)
        return v

    @model_validator(mode="after")
    def _freq_day(self, info: ValidationInfo):
        if self.freq not in DCA_FREQS:
            _record(info, "freq", SEV_ERROR, "定投频率非法", FORM_L11_DCA_SHAPE)
            return self
        if self.freq in ("weekly", "monthly"):
            lo, hi = (1, 7) if self.freq == "weekly" else (1, 28)
            try:
                day_i = None if self.day is None else int(str(self.day).strip())
            except (TypeError, ValueError):
                day_i = None
            if day_i is None or not (lo <= day_i <= hi):
                _record(info, "day", SEV_ERROR, "定投执行日非法或缺失", FORM_L11_DCA_SHAPE)
        return self


_CONTAINER_MODELS: dict[str, type[_Lenient]] = {
    FIELD_HISTORY: HistoryRow,
    FIELD_PENDING_SELLS: PendingSell,
    FIELD_PENDING_BUYS: PendingBuy,
    FIELD_FAILED_PENDING: FailedPendingSell,
    FIELD_FAILED_PENDING_BUYS: FailedPendingBuy,
}


# ── 行 ───────────────────────────────────────────────────────────────────

class FundRow(_Lenient):
    """一行持仓的磁盘形状。行级合法性(非 dict / 无可用 code / 缺 name)由 `validate_rows` 用
    `classify_fund_row` 先判,这里拿到的一定是 ok / repaired 行的视图。"""

    code: Any = None
    name: Any = None
    shares: Any = None
    cost: Any = None
    total_cost: Any = None
    created: Any = None
    group: Any = None
    user_tags: Any = None
    market_group: Any = None
    dca: Any = None
    dca_last: Any = None
    # v1.14.3:改定投计划时留给对账脚本补完的旧计划段 [{amount?, freq?, day?, until}];v1.15.5 起纳入校验。
    dca_prev: Any = None
    cash_dividend: Any = None
    cash_dividend_date: Any = None
    history: list[HistoryRow] = []
    pending_sells: list[PendingSell] = []
    pending_buys: list[PendingBuy] = []
    failed_pending: list[FailedPendingSell] = []
    failed_pending_buys: list[FailedPendingBuy] = []

    @field_validator("code", mode="before")
    @classmethod
    def _code(cls, v, info: ValidationInfo):
        if not is_canonical_code(v):
            # 非规范但可用(带空白 / 非六位):金额照常计入,只提示;不可用的行进不了这里
            _record(info, "code_format", SEV_WARNING, "代码不是规范六位数字", FORM_L6_CODE_FORMAT)
        return v

    @field_validator("shares", mode="before")
    @classmethod
    def _shares(cls, v, info: ValidationInfo):
        return _check_money(v, "holding_shares", info, "shares", none_ok=False)

    @field_validator("cost", mode="before")
    @classmethod
    def _cost(cls, v, info: ValidationInfo):
        # cost 缺失是否成问题取决于持仓是否非零(写链业务判据),这里只判非 None 值的契约
        return _check_money(v, "cost", info, "cost", none_ok=True)

    @field_validator("total_cost", mode="before")
    @classmethod
    def _total_cost(cls, v, info: ValidationInfo):
        # 缺键与显式 null 在这里同为 None(validate_default):1.1 文件缺键、显式 null(买卖链判无法解析)是否成问题
        # 由写链业务判据按文件版本 / 键是否存在判，这里只判非 None 值的契约
        return _check_money(v, "total_cost", info, "total_cost", none_ok=True)

    @field_validator("created", mode="before")
    @classmethod
    def _created(cls, v, info: ValidationInfo):
        return _check_date(v, info, "created", none_ok=True)

    @field_validator("dca_last", mode="before")
    @classmethod
    def _dca_last(cls, v, info: ValidationInfo):
        return _check_date(v, info, "dca_last", none_ok=True)

    @field_validator("dca_prev", mode="before")
    @classmethod
    def _dca_prev(cls, v, info: ValidationInfo):
        """旧定投计划段。判据与对账脚本读它时一致(`scripts/dca_reconcile._prev_segments`:任何一处读不出,这一行的
        定投就不锚定、不推进、不生成):须是数组;每段是对象;`until` 可解析且按先后严格递增;带 amount / freq / day
        任一键的段是一份旧计划,按现行计划同一套规则校验;只有 `until` 的段 = 那段时间没有计划。"""
        if v is None:
            return v
        if not isinstance(v, list):
            _record(info, "dca_prev", SEV_ERROR, "旧定投计划不是数组", FORM_L11_DCA_SHAPE)
            return v
        ctx = info.context if isinstance(info.context, dict) else {}
        last_until = None
        for i, seg in enumerate(v):
            path = f"dca_prev[{i}]"
            if not isinstance(seg, dict):
                _record(info, path, SEV_ERROR, "旧定投计划条目非 dict", FORM_L11_DCA_SHAPE)
                continue
            until = parse_ymd(seg.get("until"))
            if until is None:
                _record(info, f"{path}.until", SEV_ERROR, "旧定投计划的截止日无法解析", FORM_L11_DCA_SHAPE)
            else:
                if last_until is not None and until <= last_until:
                    _record(info, f"{path}.until", SEV_ERROR, "旧定投计划的截止日没有按先后排列", FORM_L11_DCA_SHAPE)
                last_until = until
            if any(key in seg for key in ("amount", "freq", "day")):
                DcaPlan.model_validate(seg, context={**ctx, "prefix": _join(ctx.get("prefix"), path)})
        return v

    @field_validator("cash_dividend", mode="before")
    @classmethod
    def _cash_dividend(cls, v, info: ValidationInfo):
        return _check_money(v, "cash_dividend", info, "cash_dividend", none_ok=True)

    @field_validator("cash_dividend_date", mode="before")
    @classmethod
    def _cash_dividend_date(cls, v, info: ValidationInfo):
        # 与运行时 `fund_ops.recorded_cash_dividend` 同一判据：只认可解析的字符串日期，整数日期判资料异常
        if v is not None and not isinstance(v, str):
            _record(info, "cash_dividend_date", SEV_ERROR, "截至日期应为 YYYY-MM-DD 字符串")
            return v
        return _check_date(v, info, "cash_dividend_date", none_ok=True)

    @field_validator("group", "market_group", mode="before")
    @classmethod
    def _str_or_none(cls, v, info: ValidationInfo):
        if v is not None and not isinstance(v, str):
            _record(info, info.field_name or "?", SEV_WARNING, "应为字符串")
        return v

    @field_validator("user_tags", mode="before")
    @classmethod
    def _tags(cls, v, info: ValidationInfo):
        if v is not None and (not isinstance(v, list) or not all(isinstance(t, str) for t in v)):
            _record(info, "user_tags", SEV_WARNING, "应为字符串数组")
        return v

    @field_validator("dca", mode="before")
    @classmethod
    def _dca(cls, v, info: ValidationInfo):
        if v is None:
            return v
        if not isinstance(v, dict):
            _record(info, "dca", SEV_ERROR, "定投计划非 dict", FORM_L11_DCA_SHAPE)
            return v
        ctx = info.context if isinstance(info.context, dict) else {}
        DcaPlan.model_validate(v, context={**ctx, "prefix": _join(ctx.get("prefix"), "dca")})
        return v

    @field_validator("history", "pending_sells", "pending_buys", "failed_pending", "failed_pending_buys",
                     mode="before")
    @classmethod
    def _container(cls, v, info: ValidationInfo):
        """容器语义 = `container_entries`:非 list(含显式 None)→ 损坏容器,视图按 [];
        条目非 dict → 条目级问题,视图剔除(结算侧「非 dict 条目带 original_type 归档」的可见路径
        留在结算代码里,不由 schema 抹掉)。"""
        name = info.field_name or "?"
        if not isinstance(v, list):
            _record(info, name, SEV_ERROR, "容器不是数组", FORM_L3_CONTAINER_NOT_LIST)
            return []
        model = _CONTAINER_MODELS[name]
        ctx = info.context if isinstance(info.context, dict) else {}
        out = []
        for i, entry in enumerate(v):
            if not isinstance(entry, dict):
                _record(info, f"{name}[{i}]", SEV_ERROR, "条目非 dict", FORM_L10_ENTRY_SHAPE)
                continue
            out.append(model.model_validate(
                entry, context={**ctx, "prefix": _join(ctx.get("prefix"), f"{name}[{i}]")}))
        return out

    @model_validator(mode="after")
    def _row_level(self, info: ValidationInfo):
        extra = self.model_extra or {}
        if NAME_REPAIRED_FLAG in extra:
            _record(info, "name", SEV_WARNING, "缺少名称(视图以代码兜底)", FORM_L5_NAME_MISSING)
        if self.created is None:
            _record(info, "created", SEV_INFO, "缺建仓日期(回退 history 首笔)", FORM_L12_CREATED_MISSING)
        # v1.12.59:已收现金分红与截至日期同生共死 —— 按字段是否存在判(两键都缺 = 未填写;任一键存在则两键都须
        # 有值),与运行时口径一致：只有一半或显式 null 时持有收益按资料异常不计算。
        present = {"cash_dividend", "cash_dividend_date"} & self.model_fields_set
        if present and (len(present) < 2 or self.cash_dividend is None or self.cash_dividend_date is None):
            _record(info, "cash_dividend", SEV_ERROR, "已收现金分红与截至日期须同时填写")
        if "strategy" in extra:
            _record(info, "strategy", SEV_INFO, "遗留 strategy 残留(已迁至全局 anchor_overrides)",
                    FORM_L2_STRATEGY_RESIDUE)
        if FIELD_LEGACY_PENDING_SELL in extra:
            legacy = extra[FIELD_LEGACY_PENDING_SELL]
            if isinstance(legacy, dict):
                _record(info, FIELD_LEGACY_PENDING_SELL, SEV_WARNING,
                        "遗留单值待结算卖出(迁移链未并入:pending_sells 容器非法或迁移未落盘)",
                        FORM_L1_LEGACY_PENDING_SELL)
            else:
                _record(info, FIELD_LEGACY_PENDING_SELL, SEV_ERROR,
                        "遗留 pending_sell 非 dict", FORM_L1_LEGACY_PENDING_SELL)
        return self


def _join(prefix, name: str) -> str:
    return f"{prefix}.{name}" if prefix else name


# ── 校验产物 ──────────────────────────────────────────────────────────────

@dataclass
class FundTable:
    '加载边界的唯一出口。'

    rows: list
    views: list
    verdicts: list[str]
    issues: list[RowIssue]
    status: str = "ok"
    extra: dict = field(default_factory=dict)
    _valid: list | None = field(default=None, repr=False, compare=False)
    _valid_factory: Any = field(default=None, repr=False, compare=False)

    @property
    def valid(self) -> list[FundRow]:
        if self._valid is None:
            self._valid = self._valid_factory() if self._valid_factory is not None else []
        return self._valid

    @property
    def addressable(self) -> list:
        """成员同 `addressable_rows(rows)`,但 repaired 行是浅拷贝(= `views`),只供读取。"""
        return self.views

    @property
    def writable(self) -> list:
        """写入链视图(v1.12.19 T11 第①组):ok / repaired 行的**原件引用**,隔离行(含未登记原因)排除。

        与 `addressable_rows(rows)` 判据相同、同样保留缺 name 的行(缺 name 只是展示问题,
        不能阻断结算),但判据出自本表 `verdicts` 这一次分类。调用方原地改这些行,整表仍写 `rows`。
        非 ok 状态下 `verdicts` 为空,恒返回空表(损坏文件绝不进写入链)。"""
        return [row for row, verdict in zip(self.rows, self.verdicts) if verdict != VERDICT_QUARANTINED]

    @property
    def ok(self) -> bool:
        """无阻断:文档可读 + 无隔离行(设计稿 §4 的阻断项定义)。"""
        return self.status == "ok" and not self.blocking_issues()

    def blocking_issues(self) -> list[RowIssue]:
        """阻断项 = 文档级损坏 + 隔离行(业务视图里消失的钱)。金额 / 容器 / 条目 / dca 等 error 级问题
        运行时已按槽位或按队列 fail-closed,属「待观察」不属「阻断」(`by_severity` 仍如实计数)。"""
        return [i for i in self.issues
                if i.severity == SEV_ERROR and i.field in ("document", "row")]

    def summary(self) -> dict:
        """只含计数的摘要(可直接进 health payload / 预检输出,不含任何原始值)。"""
        by_verdict = {v: 0 for v in VERDICTS}
        for v in self.verdicts:
            by_verdict[v] += 1
        by_severity = {SEV_ERROR: 0, SEV_WARNING: 0, SEV_INFO: 0}
        by_field: dict[str, int] = {}
        by_form = {f: 0 for f in FORMS}
        for i in self.issues:
            by_severity[i.severity] = by_severity.get(i.severity, 0) + 1
            key = _field_key(i.field)
            by_field[key] = by_field.get(key, 0) + 1
            if i.form:
                by_form[i.form] = by_form.get(i.form, 0) + 1
        return {
            "status": self.status,
            "rows": len(self.rows),
            "by_verdict": by_verdict,
            "issues": len(self.issues),
            "by_severity": by_severity,
            "by_field": dict(sorted(by_field.items())),
            "by_form": by_form,
            "blocking": len(self.blocking_issues()),
        }


def _field_key(path: str) -> str:
    """`history[3].nav` → `history.nav`:按字段(去下标)聚合。"""
    out = []
    for seg in path.split("."):
        out.append(seg.split("[", 1)[0])
    return ".".join(out)


def validate_rows(rows, *, status: str = "ok") -> FundTable:
    """对 loader 给出的行列表(原始行或业务 Decimal 视图皆可)做一次完整校验。绝不改动 `rows`。"""
    return validate_rows_with_reasons(rows, status=status)[0]


def validate_rows_with_reasons(rows, *, status: str = "ok") -> tuple[FundTable, list]:
    """`validate_rows` + 逐行 `classify_fund_row` 结果(与 `rows` 等长;非 ok 状态为空表)。

    v1.12.26:供加载边界按文件身份复用校验产物(`config.validated_funds_table`)—— 同一份内容再读时
    用 `table_from_validation` 按这组判据现投影 views,省掉逐行 Pydantic 校验。"""
    if status != "ok" or not isinstance(rows, list):
        reason = status if status != "ok" else "funds 不是数组"
        return FundTable(rows=rows if isinstance(rows, list) else [], views=[], _valid=[], verdicts=[],
                         issues=[RowIssue(-1, "document", SEV_ERROR, reason, FORM_L9_DOCUMENT_BROKEN)],
                         status=status if status != "ok" else "list_invalid"), []
    issues: list[RowIssue] = []
    views: list = []
    valid: list[FundRow] = []
    verdicts: list[str] = []
    reasons: list = []
    seen_codes: dict[str, int] = {}
    for idx, item in enumerate(rows):
        reason = classify_fund_row(item)
        reasons.append(reason)
        if is_dropped(reason):
            # DROP_REASONS 与任何**未登记**的新原因一律隔离 —— 与 project_fund_list 同一个 `is_dropped`
            # (final_consistency P3-1:新增 REASON 忘登记时两边不能恰在这里分歧)
            verdicts.append(VERDICT_QUARANTINED)
            issues.append(RowIssue(idx, "row", SEV_ERROR, str(reason)))
            continue
        verdicts.append(VERDICT_OK if reason is None else VERDICT_REPAIRED)
        view = view_row(item, reason)
        views.append(view)
        valid.append(FundRow.model_validate(view, context={"issues": issues, "index": idx, "prefix": ""}))
        canonical = canonical_code(item)
        if canonical is not None:
            if canonical in seen_codes:
                issues.append(RowIssue(idx, "code", SEV_WARNING, "重复基金代码", FORM_L7_DUPLICATE_CODE))
            else:
                seen_codes[canonical] = idx
    return (FundTable(rows=rows, views=views, _valid=valid, verdicts=verdicts, issues=issues, status=status),
            reasons)


def _models_for(rows, reasons, views) -> list[FundRow]:
    """按本表 views 现校验模型(问题已在缓存里，这里丢弃);下标与 `validate_rows` 同口径(原始行下标)。"""
    sink: list[RowIssue] = []
    indices = [idx for idx, reason in enumerate(reasons) if not is_dropped(reason)]
    return [FundRow.model_validate(view, context={"issues": sink, "index": idx, "prefix": ""})
            for idx, view in zip(indices, views)]


def table_from_validation(rows, reasons, verdicts, issues, *, status: str = "ok") -> FundTable:
    """用同一份内容先前的校验产物组表(v1.12.26):`rows` 是本次新读的行对象,views 按缓存判据现投影 ——
    ok 行仍是 `rows` 里的原对象、repaired 行浅拷贝兜底，与 `validate_rows` 逐位相同。`verdicts` / `issues`
    复制成新列表(RowIssue 不可变);`valid` 不复用(模型可变且会引用行里的容器),首次访问时按本表 views
    现校验(Review R1 P3)。调用方须保证 `reasons` 出自与 `rows` 同一份内容(见 `config.validated_funds_table`)。"""
    if len(reasons) != len(rows):
        raise ValueError("缓存判据与行数不一致")
    views = [view_row(item, reason) for item, reason in zip(rows, reasons) if not is_dropped(reason)]
    return FundTable(rows=rows, views=views, verdicts=list(verdicts), issues=list(issues), status=status,
                     _valid_factory=lambda: _models_for(rows, reasons, views))


def view_codes(views) -> set:
    """读取链取码(v1.12.20 T11 第②组):`FundTable.views` 各行的 code 集合。

    `validate_rows` 已保证 views 只含 ok / repaired 行、`code` 恒为可哈希的非空 str,这里只收集、不再逐行
    跑行级判据 —— 读取链信任加载边界的这一次分类。过渡期上游仍可能传 `sanitize_fund_list` 的结果:它与
    views 逐位相同(对照测试钉住),同样满足本契约。code 原样取、不 strip,与 cache key 同口径(同
    `fund_sanitizer.addressable_codes`)。传入未经校验的原始行属调用方违约(非 dict 行或缺 code 键直接抛错),
    不在这里静默过滤。"""
    return {row["code"] for row in views or ()}


# 读取视图的类型标注(v1.12.23 T11 第③组):`FundTable.views` 及其按行过滤后的子集 —— ok 行原对象、缺 name
# 行浅拷贝兜底,code / name 恒为可用 str。参数 / 返回值标注它，即在签名里声明「上游已过加载边界的那一次分类」;
# 源码扫描闸 tests/test_no_adhoc_fund_predicates.py 按此溯源，下游不再逐处重跑行级判据(容器裸取照报)。
FundViews = Sequence[Mapping[str, Any]]


def read_views(table: FundTable, *, consumer: str, scope=None) -> FundViews:
    """读取链出口(v1.12.23 T11 第③组):返回 `table.views`(ok 行原对象、缺 name 行浅拷贝兜底)。

    有隔离 / 兜底行时与退役的 `sanitize_fund_list` 打同一条限频 warning(`warn_if_dirty`,
    同一张限频表,`scope` 只进限频 key、不进日志);只在表里确有非 ok 行时才扫描原始行，干净表零额外开销。
    非 ok 状态(文件损坏)视图为空、不在这里告警 —— 与旧链 `load_funds()` 退化成 `[]` 同口径;写链对损坏态 409。
    """
    if table.status == "ok" and any(verdict != VERDICT_OK for verdict in table.verdicts):
        warn_if_dirty(table.rows, consumer=consumer, scope=scope)
    return table.views


class SchemaWriteError(ValueError):
    """新写入的行 / 条目不符合磁盘 schema(error 级问题)—— 写入者的 bug 或未过契约的输入,fail-closed。"""


def checked(model: type[_Lenient], payload: dict, *, what: str = "") -> dict:
    """新写入前的形状自检(设计稿 §3.4 c):跑一遍模型,有 error 级问题即抛 `SchemaWriteError`
    (只列字段路径,不带值);通过则返回**原 dict**(不 dump:保持写入者构造的精确形态与 Decimal 对象)。
    磁盘形状从此只有本模块一份定义 —— 写入者构造的 dict 若与模型分叉,在这里而不是在下一次读取时暴露。"""
    if not isinstance(payload, dict):
        raise SchemaWriteError(f"{what or model.__name__} 不是 dict")
    issues: list[RowIssue] = []
    model.model_validate(payload, context={"issues": issues, "index": -1, "prefix": ""})
    bad = [i.field for i in issues if i.severity == SEV_ERROR]
    if bad:
        raise SchemaWriteError(f"{what or model.__name__} 不符合磁盘 schema: {', '.join(bad)}")
    return payload


def validate_document(payload, *, status: str = "ok") -> FundTable:
    """对**整份文档**(`json.load` 的原始结果)校验:根 / `_schema_version` / `funds` 数组 + 逐行。
    给预检脚本与恢复链用;业务加载走 `validate_rows`(三态由 loader 给)。"""
    if status != "ok":
        return validate_rows([], status=status)
    if not isinstance(payload, dict):
        table = validate_rows([], status="list_invalid")
        table.issues[0] = RowIssue(-1, "document", SEV_ERROR, "根不是对象", FORM_L9_DOCUMENT_BROKEN)
        return table
    version = payload.get("_schema_version")
    raw_funds = payload.get("funds", [])
    if not isinstance(raw_funds, list):
        table = validate_rows([], status="list_invalid")
        table.issues[0] = RowIssue(-1, "document", SEV_ERROR, "funds 不是数组", FORM_L9_DOCUMENT_BROKEN)
        return table
    table = validate_rows(raw_funds)
    if version != SCHEMA_VERSION:
        table.issues.insert(0, RowIssue(-1, "_schema_version", SEV_WARNING,
                                        "缺失或非当前版本(资金版本须显式迁移)", FORM_L8_SCHEMA_VERSION))
    table.extra["schema_version"] = version
    return table
