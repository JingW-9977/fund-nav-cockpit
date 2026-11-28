"""funds.json 行级 / 容器级判据 —— **v1.12.23 T11 第⑤组起为转发薄壳**,实现已并入 `core/funds_schema.py`。

旧 import 路径(`from core.fund_sanitizer import ...` / `web.fund_sanitizer`)保持可用，名字与对象和
`core.funds_schema` 同一份(同一张告警限频表、同一个 logger 名 `core.fund_sanitizer`)。新代码请直接从
`core.funds_schema` 导入。下面是判据的原设计说明，仍然有效。

funds.json 运行时脏数据 sanitizer(v1.9.23 R5)—— **只读视图,绝不写回磁盘**。

## 为什么在 core(v1.9.23 R5 codex 第一轮反馈下沉)

本模块原先住在 `web/fund_sanitizer.py`。但 `core.user_cache_guard` 的守门要在 `store.lock`
内重读权威 funds 并与「writer 手上那份视图」比 token,**两侧必须走同一个投影** —— 否则
web 侧传净化视图、core 侧读原始磁盘,只要盘上存在一条脏行(缺 name 兜底 / 非法行过滤),
token 就恒不相等 → 每轮都判成并发变化 → `intraday_pnl_snapshot` 与 `buy_ljjz` **永久**
写不进去,且 health 会把原因误报成「并发持仓变化」,排障被带偏。

`core` 不许 import `web`(硬约束),所以判据与投影下沉到这里;`web/fund_sanitizer.py` 保留成
re-export 薄壳(同 `web/decimal_utils.py` ← `core/money.py` 的先例),web 侧调用方 import
路径不变。**warning 限频状态也一并放 core**:它只依赖 stdlib(logging / threading / time),
不含任何 web 层状态;若拆成两份表,web 与 core 会各自计一份节流 + 各写一份投影,正是本次
要消灭的双真源。

本模块**只 import 标准库**,不 import `core.*` / `web.*` 任何模块。

## 为什么需要这一层

`funds.json` 是纯文件存储,**没有加载期 schema 校验**:`core.config.load_funds_at` 只做金额域
Decimal 化 + schema 迁移链,非 dict / 缺 code / 缺 name 的行**原样透传**给调用方。而业务消费者
大量用硬下标读它:

    web/services/monitor_service.py   `_fund_list_key` → `f.get(...)`(非 dict 直接 AttributeError)
    web/services/api_service.py       mg_overrides / watchlist → `i["code"]` / `item["name"]`
    web/fund_ops.py                   `_iter_missing_buy_ljjz` / nav_index / positions → `item["code"]`
    web/services/snapshot_service.py  `_funds_fingerprint` / mg_overrides → `f.get(...)` / `i["code"]`

一条坏行 → `/api/dashboard` 与当时的 `/api/health/data` **同时 500**(实测:两者都栽在
`monitor_service._fund_list_key`,比 api_service 的硬下标更早),排障时最需要的诊断接口恰好
也挂了。而 health 侧的旧聚合报告早在 v0.5.54 P3 就显式防御过同款脏数据
(`isinstance(item, dict)` 过滤 + 报 schema error),说明它在真实磁盘上出现过。

## 三条红线(改本模块前先读)

1. **只生成读取/展示视图,绝不把过滤后的列表写回 `funds.json`。**
   静默删除脏行是数据丢失,比 500 更糟。本模块只返回**新的 list**,元素仍是原 dict 对象
   (不复制、不改写、不补字段);写盘一律走各自 CRUD 路径读**原始** funds.json。
   已核过关键写入点不会被本模块污染:
     - `core.engine.monitor._try_settle_pending` 在 funds 锁内**重新 `load_funds()`** 得到
       `fund_list_fresh` 并只 `save_funds(fund_list_fresh)` —— 保存的是磁盘原始视图,
       传进来的(净化后)列表只用于内存同步,脏行不会因此从磁盘消失。
     - `core.user_cache_guard.save_user_cache_guarded` 的 `valid_codes` 也取自锁内重读的
       权威 funds,不取净化视图(投影只会丢掉「无法产出可用 code」的行,两者 code 集等价)。
     - `web.services.snapshot_service` 只写 `.fc_portfolio_history.json`,从不写 funds.json。

2. **health 仍读原始行。** `sanitize_*` 服务于业务消费者(跳过坏行保住请求);
   `scan_fund_list` 是「如实报告」入口(读取链限频告警用它;v1.12.62 前还经 /api/health/data 透出)。
   两者共用同一份 `classify_fund_row` 判据但方向相反 —— 一个跳过、一个上报。

3. **warning 限频、且不含原始用户数据。** 只打 consumer / 原因计数 / **原始下标**,
   不打整行、不打用户名。同一份脏数据反复请求(首页 5s 一刷)不刷屏。

## 「非法」判据与处置(`classify_fund_row` / `sanitize_fund_list`)

    非 dict                    -> not_dict   **跳过**:整行无法 .get,任何消费者都会炸
    code 非 str / 空 / 全空白  -> bad_code   **跳过**:code 是基金身份键,cache[code] 查不到
                                            估值、join 不上 position,留着也算不出任何东西
    name 非 str / 空 / 全空白  -> bad_name   **保留**:视图里补 `name = code` 兜底

☠ **name 缺失只兜底、绝不跳过**。name 是展示 + region / market_group 派生的输入,不参与任何
金额计算;把这样一行跳过 = 它的份额与市值**从组合合计里消失** —— 用「悄悄少算钱」换「不 500」
是更坏的交易。实测坐实:`tests/test_earnings_actual_shares.py` 的无名基金按跳过口径会让
`actual_daily_pnl` 从 20.0 变成 0.0。兜底值取该行自己的 `code`(不是编造的中文占位),
落到 region/market_group 的默认桶,与「无名」等价降级,且前端有东西可显示。

兜底通过**浅拷贝**实现(`{**item, "name": code, NAME_REPAIRED_FLAG: True}`),不改写原 dict:
调用方拿到的视图元素对下游就地写入语义不变(如 `monitor._try_settle_pending` 把结算后的
shares/history 同步回内存 item —— 同步的正是视图里这个副本,而 `data["fund_list"]` 存的也是它)。

## ★ `NAME_REPAIRED_FLAG`:兜底名不是真名,消费方必须能分辨(v1.9.23 R5 codex 第一轮 P1#2)

兜底把 name 换成 code(`"006809"`),对**展示**无害,对**按名称推断**的消费方却是毒:

    core/engine/monitor.py::_init_strategies   冷启动 `existing is None` → 写 cache["strategy"]
    core/engine/monitor.py::_resolve_strategy  末尾 `get_basic_strategy(code, item["name"])`

假名匹配不到任何关键字 → 落成 `BASIC / sh000300 / default`,而 `quant_engine_cache.json` 是
**实例级、按 code 存**的全局共享文件,不是每用户私有;`_init_strategies` 又遵守「只升级不降级」
(无显式 anchor + resolver miss → 保留现状),于是**用户 A 的缺名脏数据会把用户 B 同 code 的
锚永久钉死在沪深300 兜底上**,B 后来把 name 修对了也不会重推。

所以投影在兜底行上多打一个内部标记,消费方据此判断「这个 name 是投影造的、不可用于名称推断」:

- **只活在内存投影里**,绝不写回 `funds.json`:所有写盘路径都在锁内重读**磁盘原始** funds
  (见红线 1 已核过的三个写入点),标记进不了盘;`web.fund_ops.normalize_fund` 的 `{**item}`
  展开会在返回前把它剥掉,也不进对外 payload。
- **是投影的确定性产物**,不让守门 token 抖动:`core.user_cache_guard` 两侧都调
  `project_fund_list`,标记在两侧同时出现,token 照样相等(回归见
  `tests/test_fund_sanitizer.py::test_dirty_funds_still_write_user_cache`)。
- **幂等**:已带标记且 name 合法的行判据返回 None → 原样透传,标记保留,`project(project(x))
  == project(x)` 仍成立。
- 用户若在 `funds.json` 里手写这个键(前缀 `_fc_` 就是为了不撞真实字段),后果只是该基金的
  冷启动策略推导被跳过(降级、可自愈),不会污染任何共享状态 —— 方向是 fail-safe 的。

其余标量字段(shares/cost/created…)**不在**本模块判据内:它们由 `core.money.D()` 与
各消费者自己的容错兜底,且 v1.12.62 前 health 的逐行体检(`_row_issues`)逐项报告(负份额 / 成本不可解析 / 日期非法…),
该诊断已随 /api/health/data 删除。本模块只负责「不让整个请求挂掉」,不做数据质量评判。

## ★ 子容器层(v1.9.23 R5 codex 第三轮):行级判据管不到 `pending_*` / `history`

R1~R3 三轮 codex 打回的都是同一类根因的不同切面:

    R1/R2 —— **行级**判据各写一份(`isinstance(item, dict) and item.get("code")` 到处抄)
             → 已由上面的 `classify_fund_row` / `addressable_rows` 收口。
    R3    —— **子容器类型**各写一份。`pending_sells` / `pending_buys` / `failed_pending` /
             `failed_pending_buys` / `history` 在磁盘上可以是**任意 JSON 类型**,而行级判据
             只看 dict + code/name,管不到它们。实测全库有三种写法混用:
               不防     `item.get("pending_sells") or []` / `item.get("history", [])`
               容器防   `if isinstance(lst, list)`(snapshot `_iter_pending_sells`)
               条目防   `if not isinstance(ps, dict)`(monitor 结算内)
             不给原语,下一轮必然还有第 N+1 处。

☠ **为什么这是 P1(数据损坏,不只是 500)**:`_settle_pending_sells` 的
`pending_list = item.get("pending_sells", [])`,若磁盘上该字段是 **dict**,`for ps in
pending_list` 迭代出的是 **key 字符串** → 落进「条目非 dict」分支 → 把 key 归档进
`failed_pending` → 循环结束时 `remaining` 为空 → `item.pop("pending_sells")` **删掉整个字段**。
一次结算轮就把用户真实的待结算卖出数据抹掉,且写盘落地、不可逆。相比之下
`item.get("pending_sells") or []` 在容器为 `1` 时直接 `TypeError` 反而是安全的(崩在
`for` 之外 → 整轮结算中止 → 不写盘)。

**处置口径:非 list 容器一律 fail-closed** —— `container_entries` 返回 `ok=False`,
调用方据此**跳过该队列的结算、原样保留该字段、不归档其内容**,由 `scan_container_fields`
经 health 暴露给运维。绝不「猜测用户本意」把 dict 的 key/value 当条目处理。

原语分两层,别混:

    container_entries(item, field) -> (entries, ok)
        **原样**返回容器里的元素(**不过滤非 dict 条目**)+ 容器合法性。给**写入 / 结算链**:
        monitor 对「条目非 dict」有既定的 `failed_pending` 归档语义(带 original_type/raw),
        原语若替它过滤掉,那批脏条目就变成静默丢失 —— 所以条目级过滤留给调用方。

    rows_of(item, field) -> list
        只留 dict 条目、恒返回 list、永不抛。给**读取 / 展示链**(合计、导出、时间线):
        它们对脏条目本来就是 `continue` 跳过,没有归档语义。
        `history_rows` / `pending_buy_rows` / `pending_sell_rows` 是它的具名快捷式。

两层都返回**原件引用**,绝不复制条目 —— `web.services.snapshot_service._iter_pending_sells`
的身份契约明写「`fund_service` 用 `id(entry)` 区分 `failed_pending` 与普通 `pending_sells`」,
复制会静默打断该匹配。返回的**外层 list 是新建的**(避免调用方就地 mutate 反噬原字段),
里面的元素是原 dict 本身。

两层都**不打 warning、不做扫描统计**:`monitor` 热路径每 5s 全量调一遍,
与 `project_fund_list` / `sanitize_fund_list` 的分工同理 —— 告警与统计只走
`scan_container_fields`(按需调用;v1.12.62 前由 health 调)。

## ★ 整表替换型写入必须走 `merge_back_dropped`(红线 1 的落地闸)

「跳过脏行遍历 + 落盘写回完整原列表」这个模式已在 `monitor._try_settle_pending`
手写过;`fund_service.reorder_funds` 是**整表替换**
(`_save(new_list)`),一旦把遍历源换成 `addressable_rows` 又直接保存,被排除的脏行
**从磁盘消失** —— 这正是红线 1 禁止的静默数据丢失。`merge_back_dropped(original, kept)`
把被 `DROP_REASONS` 排除的原行按**原相对位置**补回,保证写盘前后磁盘行数不减、脏行内容不变。

无论跳过还是兜底,读取链都按 `scan_fund_list` 报告打限频告警(dropped / repaired 分开计),
不是无声吞掉(v1.12.62 前还经 `/api/health/data` 的 `funds_invalid` 透出)。

## 投影的确定性契约(`project_fund_list`,守门两侧共用)

`core.user_cache_guard` 拿投影当「同口径比较基线」,所以投影必须满足:

- **幂等**:`project(project(x)) == project(x)`。已净化的视图再过一次投影原值不变,
  于是「调用方是否已净化」不影响 token —— 两侧都投影一次即可对齐。
- **确定性**:同一份磁盘内容 → 同一个投影(不依赖时间 / 随机 / 进程状态)。
- **对修复敏感**:用户把 name 真填对(`{"code":"003"}` → `{"code":"003","name":"科技 ETF"}`)、
  把坏 code 修好,投影结果都会变 → token 变 → 守门照常判成「并发变化」并保护。
  唯一不敏感的是**投影自身的确定性变换**(缺名兜底成 code、非法行剔除)——
  那正是本次要消掉的假变化。
- 已被剔除的行(非 dict / 坏 code)内部字段怎么变都不动 token:它们进不了任何业务视图,
  也拿不出可用的 `code` 去索引 user_cache,不构成 writer 需要保护的状态。
"""
from core.funds_schema import (  # noqa: F401  —— 转发薄壳，名字原样再导出
    CONTAINER_FIELDS as CONTAINER_FIELDS,
    DROP_REASONS as DROP_REASONS,
    FIELD_FAILED_PENDING as FIELD_FAILED_PENDING,
    FIELD_FAILED_PENDING_BUYS as FIELD_FAILED_PENDING_BUYS,
    FIELD_HISTORY as FIELD_HISTORY,
    FIELD_LEGACY_PENDING_SELL as FIELD_LEGACY_PENDING_SELL,
    FIELD_PENDING_BUYS as FIELD_PENDING_BUYS,
    FIELD_PENDING_SELLS as FIELD_PENDING_SELLS,
    NAME_REPAIRED_FLAG as NAME_REPAIRED_FLAG,
    REASONS as REASONS,
    REASON_BAD_CODE as REASON_BAD_CODE,
    REASON_BAD_NAME as REASON_BAD_NAME,
    REASON_NOT_DICT as REASON_NOT_DICT,
    REPAIR_REASONS as REPAIR_REASONS,
    UNKNOWN_FUND_DISPLAY as UNKNOWN_FUND_DISPLAY,
    WARN_MIN_INTERVAL_SEC as WARN_MIN_INTERVAL_SEC,
    addressable_codes as addressable_codes,
    addressable_rows as addressable_rows,
    addressable_rows_with_index as addressable_rows_with_index,
    canonical_code as canonical_code,
    classify_fund_row as classify_fund_row,
    container_entries as container_entries,
    display_name_or_code as display_name_or_code,
    history_rows as history_rows,
    is_canonical_code as is_canonical_code,
    is_dropped as is_dropped,
    is_name_repaired as is_name_repaired,
    legacy_pending_sell_row as legacy_pending_sell_row,
    matching_cache_keys as matching_cache_keys,
    merge_back_dropped as merge_back_dropped,
    pending_buy_rows as pending_buy_rows,
    pending_sell_rows as pending_sell_rows,
    project_fund_list as project_fund_list,
    reset_warn_state as reset_warn_state,
    rows_of as rows_of,
    sanitize_fund_list as sanitize_fund_list,
    sanitize_fund_list_with_report as sanitize_fund_list_with_report,
    scan_container_fields as scan_container_fields,
    scan_fund_list as scan_fund_list,
    view_row as view_row,
    warn_if_dirty as warn_if_dirty,
)
