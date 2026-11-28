"""funds.json 运行时脏数据 sanitizer —— **re-export 薄壳**,真源在 `core/funds_schema.py`
(v1.12.23 T11 第⑤组从 `core/fund_sanitizer.py` 并入;`core/fund_sanitizer.py` 同样是转发薄壳)。

v1.9.23 R5(codex 第一轮反馈)把判据与投影下沉到 core:`core.user_cache_guard` 的陈旧
writer 守门要在 `store.lock` 内重读权威 funds 并与「writer 手上那份视图」比 token,
**两侧必须走同一个投影**,否则盘上只要有一条脏行(缺 name 兜底 / 非法行过滤),token 就
恒不相等 → 每轮误判并发变化 → `intraday_pnl_snapshot` / `buy_ljjz` 永久写不进去。
而 core 不许 import web,故投影住 core。

同 `web/decimal_utils.py` ← `core/money.py` 的先例:web 侧调用方
(`services/monitor_service` / `services/api_service` / `services/snapshot_service`)的 `from web.fund_sanitizer import ...` 保持可用,
**没有第二份实现、也没有第二份 warning 限频状态** —— 全部转发到 core 那一份。

三条红线(只读视图绝不写盘 / health 仍读原始行 / warning 限频且不含原始用户数据)、
「非法」判据与 ☠「缺 name 只兜底绝不跳过」、子容器层的 fail-closed 口径,
以及投影的幂等-确定性契约,统一以 `core/fund_sanitizer.py` 的 docstring 为准。

v1.9.23 R5 codex 第三轮补进来的三组原语(同样零实现、纯转发):
  `display_name_or_code`      展示名兜底,判据复用 classify_fund_row(取代 `x.get("name") or code`)
  `addressable_rows_with_index` 诊断链专用:addressable 行 + **原列表下标**(R7 补;
                              取代 health 里手抄的 `enumerate` + `classify_fund_row` 守门)
  `canonical_code` / `is_canonical_code`
                              **身份**口径(R8 补):CRUD 定位与重复判定一律 strip 后比,
                              与 `_normalize_code` 对入参做的事对齐;`addressable_codes`
                              **不**走这一份(它比的是 cache key,见 canonical_code ☠ 段)
  子容器取值                  `container_entries`(写入/结算链,fail-closed)/ `rows_of` 与
                              `history_rows` / `pending_sell_rows` / `pending_buy_rows`(读取链)
  `merge_back_dropped`        整表替换型写入把被排除的脏行按原位补回,防静默删行
"""
from core.fund_sanitizer import (
    CONTAINER_FIELDS as CONTAINER_FIELDS,
    DROP_REASONS as DROP_REASONS,
    FIELD_FAILED_PENDING as FIELD_FAILED_PENDING,
    FIELD_FAILED_PENDING_BUYS as FIELD_FAILED_PENDING_BUYS,
    FIELD_HISTORY as FIELD_HISTORY,
    FIELD_LEGACY_PENDING_SELL as FIELD_LEGACY_PENDING_SELL,
    FIELD_PENDING_BUYS as FIELD_PENDING_BUYS,
    FIELD_PENDING_SELLS as FIELD_PENDING_SELLS,
    NAME_REPAIRED_FLAG as NAME_REPAIRED_FLAG,
    REASON_BAD_CODE as REASON_BAD_CODE,
    REASON_BAD_NAME as REASON_BAD_NAME,
    REASON_NOT_DICT as REASON_NOT_DICT,
    REASONS as REASONS,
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
