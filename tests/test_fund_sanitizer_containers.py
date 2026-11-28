"""`core/fund_sanitizer.py` 子容器层 + 展示名 + 整表补回三组原语的边界回归(v1.9.23 R5 R3)。

行级判据(`classify_fund_row` / `addressable_rows` / `project_fund_list`)的回归在
`tests/test_fund_sanitizer.py`;这里只覆盖 codex 第三轮新加的那一批:

    display_name_or_code        展示名兜底(取代 `item.get("name") or code` 近似判据)
    container_entries / rows_of 子容器取值两层(写入·结算链 fail-closed / 读取链只留 dict)
    history_rows / pending_sell_rows / pending_buy_rows / legacy_pending_sell_row
    merge_back_dropped          整表替换型写入把被排除的脏行按原位补回(红线 1 的落地闸)
    scan_container_fields       health 侧「容器非法」如实上报

★ 这里的断言不是「实现现在长这样」,而是**消费方依赖的契约**:原件引用(`id()` 身份匹配)、
外层 list 新建(调用方 mutate 不反噬)、非 dict 条目不被原语吃掉(monitor 的 failed_pending
归档语义)、脏行补回后磁盘行数不减。改实现时这些断言红了,说明动的是契约不是细节。
"""
import pytest

import core.fund_sanitizer as cfs
import web.fund_sanitizer as wfs
from core.fund_sanitizer import (
    CONTAINER_FIELDS,
    FIELD_LEGACY_PENDING_SELL,
    UNKNOWN_FUND_DISPLAY,
    addressable_codes,
    addressable_rows,
    addressable_rows_with_index,
    canonical_code,
    classify_fund_row,
    container_entries,
    display_name_or_code,
    history_rows,
    is_canonical_code,
    legacy_pending_sell_row,
    matching_cache_keys,
    merge_back_dropped,
    pending_buy_rows,
    pending_sell_rows,
    rows_of,
    scan_container_fields,
)

# ── 测试用脏行(照抄 core/fund_sanitizer 判据的四个分档)────────────────────────
GOOD = {"code": "000001", "name": "华夏成长"}
NO_NAME = {"code": "003"}                 # REASON_BAD_NAME → 保留 + 兜底
BAD_CODE = {"code": None, "name": "x"}    # REASON_BAD_CODE → 排除
NOT_DICT = "我不是 dict"                   # REASON_NOT_DICT → 排除


# ════════════════════════════════════════════════════════════════════════════
# display_name_or_code
# ════════════════════════════════════════════════════════════════════════════

def test_display_name_uses_real_name_when_usable():
    assert display_name_or_code({"code": "001", "name": "白酒 ETF"}) == "白酒 ETF"


def test_display_name_falls_back_to_code_for_every_bad_name_shape():
    """旧写法 `item.get("name") or code` 只挡 None / 空串;这四种它都挡不住。"""
    for bad in ("   ", "", 123, {}, [], None):
        assert display_name_or_code({"code": "001", "name": bad}) == "001", bad
    assert display_name_or_code({"code": "001"}) == "001"      # 字段缺失


def test_display_name_uses_name_when_code_is_unusable():
    """code 坏但 name 好:退而求其次用 name(这类行本来就被 DROP_REASONS 挡在业务视图外)。"""
    assert display_name_or_code({"code": ["004"], "name": "科技 ETF"}) == "科技 ETF"


def test_display_name_placeholder_when_nothing_usable():
    assert display_name_or_code({"code": [], "name": ""}) == UNKNOWN_FUND_DISPLAY
    assert display_name_or_code(NOT_DICT) == UNKNOWN_FUND_DISPLAY
    assert display_name_or_code(None) == UNKNOWN_FUND_DISPLAY


def test_display_name_follows_classify_fund_row():
    """判据同源:`classify_fund_row` 说 bad_name,展示名就必须回落 code(不许另写一套 if)。"""
    row = {"code": "001", "name": "　"}   # 全角空格
    assert cfs.classify_fund_row(row) == cfs.REASON_BAD_NAME
    assert display_name_or_code(row) == "001"


# ════════════════════════════════════════════════════════════════════════════
# container_entries —— 写入 / 结算链,fail-closed
# ════════════════════════════════════════════════════════════════════════════

def test_container_entries_missing_field_is_a_legal_empty_queue():
    """只有**字段不存在**才是合法空队列。"""
    assert container_entries({"code": "1"}, "pending_sells") == ([], True)
    assert container_entries({"pending_sells": []}, "pending_sells") == ([], True)


def test_container_entries_explicit_null_is_fail_closed():
    """★ codex R4-P1:显式 null 与「字段不存在」必须分开判。

    两者 `item.get(field)` 都返回 None,但 `{"history": null}` 是**损坏的容器**:
    `item.setdefault("history", [])` 对已存在的 None **不替换**、直接返回 None,
    随后 `None.append(...)` 抛。而在 `_settle_pending_buys` 里,抛之前 shares/cost
    已被改、「加仓已结算」消息已生成 → 被 except 吞成 retry → pending 保留 →
    **下一轮再加一次仓**(实测 100 → 150 → 200,每轮都报成功)。数据损坏,不是崩溃。
    """
    for field in ("history", "pending_sells", "pending_buys", "failed_pending"):
        assert container_entries({field: None}, field) == ([], False), \
            f"{field}: 显式 null 被当成合法空队列 → 下游会先改份额再抛"


def test_container_entries_non_list_is_fail_closed():
    """☠ 非 list 容器一律 ok=False:调用方据此跳过结算、原样保留字段、不归档其内容。

    这条是数据损坏防线 —— 容器是 dict 时 `for ps in pending_list` 迭代出的是 **key 字符串**,
    旧代码会把 key 当「条目非 dict」归档进 failed_pending,循环结束 remaining 为空 →
    `pop("pending_sells")` 抹掉整个字段,一轮结算就把真实待结算数据写没了。
    """
    for bad in (7, {"a": 1}, "abc", (1, 2), 0.5, True):
        entries, ok = container_entries({"pending_sells": bad}, "pending_sells")
        assert (entries, ok) == ([], False), bad


def test_container_entries_keeps_non_dict_entries_for_monitor_archiving():
    """★ 与 `monitor._settle_pending_sells` 的既定语义一致:条目级过滤**留给调用方**。

    monitor 对「条目非 dict」有 failed_pending 归档(带 original_type / raw 供 health 定位)。
    原语若替它过滤掉,那批脏条目就变成静默丢失 —— 比 500 更糟。所以这里必须原样透出。
    """
    mixed = [{"a": 1}, "junk", 7, None, {"b": 2}]
    entries, ok = container_entries({"pending_sells": mixed}, "pending_sells")
    assert ok is True
    assert entries == mixed
    assert [e for e in entries if not isinstance(e, dict)] == ["junk", 7, None]


def test_container_entries_returns_fresh_outer_list_with_original_element_refs():
    """外层 list 新建(调用方 append/pop 不反噬原字段),元素是**原 dict 引用**。

    元素引用是硬契约:`snapshot_service._iter_pending_sells` 的 docstring 明写
    `fund_service` 用 `id(entry)` 区分 failed_pending 与普通 pending_sells,复制会静默打断匹配。
    """
    e0, e1 = {"x": 1}, {"y": 2}
    item = {"pending_sells": [e0, e1]}
    entries, _ = container_entries(item, "pending_sells")
    assert entries is not item["pending_sells"]
    assert entries[0] is e0 and entries[1] is e1
    entries.append({"z": 3})
    assert len(item["pending_sells"]) == 2


def test_container_entries_on_non_dict_row_is_empty_but_ok():
    """行级非法不归本函数管(那是 classify_fund_row 的活):非 dict 行 = 没有队列可结算。"""
    assert container_entries(NOT_DICT, "pending_sells") == ([], True)
    assert container_entries(None, "history") == ([], True)


# ════════════════════════════════════════════════════════════════════════════
# rows_of 及具名快捷式 —— 读取 / 展示链
# ════════════════════════════════════════════════════════════════════════════

def test_rows_of_keeps_only_dict_entries():
    item = {"pending_sells": [{"a": 1}, "junk", 7, None, {"b": 2}]}
    assert rows_of(item, "pending_sells") == [{"a": 1}, {"b": 2}]


def test_rows_of_never_raises_on_any_garbage():
    for item in (NOT_DICT, None, 7, {"history": 3}, {"history": "abc"}, {}):
        assert rows_of(item, "history") == []


def test_rows_of_preserves_element_identity():
    h0 = {"type": "buy"}
    assert history_rows({"history": [h0, "x"]})[0] is h0


def test_named_shortcuts_map_to_the_right_field():
    item = {"history": [{"h": 1}], "pending_buys": [{"b": 1}], "pending_sells": [{"s": 1}]}
    assert history_rows(item) == [{"h": 1}]
    assert pending_buy_rows(item) == [{"b": 1}]
    assert pending_sell_rows(item) == [{"s": 1}]


def test_legacy_pending_sell_row_requires_dict():
    """口径同 `fund_ops._compute_pending_count` 的 isinstance(dict):只 truthy 检查会多计一笔。"""
    assert legacy_pending_sell_row({FIELD_LEGACY_PENDING_SELL: {"s": 1}}) == {"s": 1}
    for bad in ("x", 1, [], None):
        assert legacy_pending_sell_row({FIELD_LEGACY_PENDING_SELL: bad}) is None
    assert legacy_pending_sell_row({}) is None
    assert legacy_pending_sell_row(NOT_DICT) is None


def test_pending_sell_rows_appends_legacy_after_queue():
    """口径 = `fund_ops._compute_pending_market`:两者并存时**合计**(过渡态里两笔钱都在途)。"""
    legacy = {"L": 1}
    item = {"pending_sells": [{"a": 1}], FIELD_LEGACY_PENDING_SELL: legacy}
    rows = pending_sell_rows(item)
    assert rows == [{"a": 1}, {"L": 1}]
    assert rows[-1] is legacy


def test_pending_sell_rows_still_yields_legacy_when_queue_container_is_broken():
    assert pending_sell_rows({"pending_sells": 9, FIELD_LEGACY_PENDING_SELL: {"L": 1}}) == [{"L": 1}]


def test_pending_sell_rows_returns_fresh_list():
    item = {"pending_sells": [{"a": 1}]}
    pending_sell_rows(item).append({"z": 1})
    assert len(item["pending_sells"]) == 1


# ════════════════════════════════════════════════════════════════════════════
# canonical_code / is_canonical_code —— **身份**口径(v1.9.23 R8-P1#4)
#
# 存在理由:`classify_fund_row` 只要求「非空 str」,于是 `" 005827 "` 被判合法、进
# addressable、金额照常进合计,可 CRUD 根本够不着它 —— `_normalize_code` 先 strip 再校验
# 六位,`get_fund_index` 却拿原样值比,永远不等。一行「界面改不动的幽灵持仓」。
# ════════════════════════════════════════════════════════════════════════════

def test_canonical_code_strips_whitespace():
    assert canonical_code({"code": " 005827 ", "name": "x"}) == "005827"
    assert canonical_code({"code": "005827", "name": "x"}) == "005827"


def test_canonical_code_is_none_for_unaddressable_rows():
    """判据复用 classify_fund_row:拿不出可用 code 的行一律 None,不是空串。"""
    for bad in ("我不是 dict", 42, None, {"code": None}, {"code": "   "}, {"code": ["x"]}):
        assert canonical_code(bad) is None, bad


def test_canonical_code_matches_get_fund_index_reachability():
    """★ 核心契约:canonical_code 给得出身份 ⇔ CRUD 能按规范 code 定位到它。"""
    from web.fund_ops import get_fund_index
    rows = [{"code": " 005827 ", "name": "带空白"}]
    assert canonical_code(rows[0]) == "005827"
    assert get_fund_index(rows, "005827") == 0, "身份口径与 CRUD 可达性必须一致"


def test_canonical_code_does_not_write_back():
    """只做比较口径,**不**改磁盘上的 code(不自动修复,红线:不猜用户本意)。"""
    row = {"code": " 005827 ", "name": "x"}
    canonical_code(row)
    assert row["code"] == " 005827 "


def test_is_canonical_code_is_strict_six_digits():
    assert is_canonical_code("005827")
    for bad in (" 005827 ", "05827", "0058271", "ABC", "00582A", "", None, 5827):
        assert not is_canonical_code(bad), bad


def test_non_canonical_code_is_not_dropped():
    """非规范 ≠ 非法:钱照常进合计(不进 DROP_REASONS)。(原「health 点名 code_format」随 v1.12.62
    删除 /api/health/data 移除。)"""
    row = {"code": " 005827 ", "name": "带空白", "shares": "1", "cost": "1"}
    assert classify_fund_row(row) is None          # 仍是合法行
    assert addressable_rows([row]) == [row]        # 仍进业务视图 → 金额不消失


def test_matching_cache_keys_finds_the_raw_key_for_a_canonical_code():
    """★ v1.9.23 codex R9-P1#4:CRUD 走规范身份、cache 按原样值建键 —— 两个身份域。

    R8 只改了一半:`" 005827 "` 的行能被买卖改到了,买卖之后清它的盘中快照却清不掉
    (`user_map.get("005827")` 打不中 key `" 005827 "`)→ /api/portfolio 继续按
    **变动前份额**展示今日预估收益。规范化只做一半比不做更难查。
    """
    cache = {" 005827 ": {"a": 1}, "000002": {"b": 2}}
    assert matching_cache_keys(cache, "005827") == [" 005827 "]
    assert matching_cache_keys(cache, "000002") == ["000002"]
    assert matching_cache_keys(cache, "999999") == []


def test_matching_cache_keys_returns_every_equivalent_key():
    """同一规范身份的多个原始 key 都要返回 —— 漏一个就是漏清一份陈旧快照。"""
    cache = {"005827": {}, " 005827": {}, "005827 ": {}, "000002": {}}
    assert sorted(matching_cache_keys(cache, "005827")) == sorted(["005827", " 005827", "005827 "])


def test_matching_cache_keys_is_degenerate_safe():
    for bad_map in (None, [], "x", 7):
        assert matching_cache_keys(bad_map, "005827") == []
    for bad_code in (None, "", "   ", 5827, ["005827"]):
        assert matching_cache_keys({"005827": {}}, bad_code) == []
    # 非 str 的 key 不参与匹配(cache 理论上不会有,但不能因此抛)
    assert matching_cache_keys({7: {}, "005827": {}}, "005827") == ["005827"]


# ════════════════════════════════════════════════════════════════════════════
# addressable_rows_with_index —— 诊断链专用(v1.9.23 R7)
#
# 存在理由:health 各类扫描要把「哪一行出问题」报给运维,报的必须是**原列表**下标。
# 拿 addressable_rows 的过滤后子列表下标去数 funds.json 会错位(脏行排在目标前时左移),
# 而各自写一份 enumerate + classify_fund_row 守门又是手抄判据 —— 正是本分支要消灭的。
# ════════════════════════════════════════════════════════════════════════════

def test_addressable_with_index_returns_original_indices():
    """★ 核心:下标是**原列表**的,不是过滤后子列表的。脏行故意排在前面。"""
    rows, (d0, g1, d2, g3, d4, g5) = _orig()
    got = addressable_rows_with_index(rows)
    assert got == [(1, g1), (3, g3), (5, g5)]
    for idx, row in got:
        assert rows[idx] is row, "下标取回来的必须就是那一行本身"


def test_addressable_with_index_rows_match_addressable_rows():
    """两个入口只能有一份判据:行集合必须逐个 **is** 相等。"""
    rows, _ = _orig()
    assert [r for _i, r in addressable_rows_with_index(rows)] == addressable_rows(rows)
    for (_i, a), b in zip(addressable_rows_with_index(rows), addressable_rows(rows)):
        assert a is b


def test_addressable_with_index_keeps_nameless_row():
    """红线:缺 name 只是展示问题 —— 诊断链同样要能定位到它,不能跳过。"""
    rows = [{"code": "A"}, {"code": "B", "name": "b"}]
    assert [i for i, _r in addressable_rows_with_index(rows)] == [0, 1]


def test_addressable_with_index_code_is_not_stripped():
    """与 `addressable_codes` 同口径:code 原样取,不 strip。

    下游身份比较(`get_fund_index` 的 `item["code"] == code`)也是原样比 ——
    这里一 strip 就造出第三种 code 口径,重复判定会跟真实可达性对不上。
    """
    rows = [{"code": "  A  ", "name": "a"}]
    assert addressable_rows_with_index(rows)[0][1]["code"] == "  A  "
    assert addressable_codes(rows) == {"  A  "}


def test_addressable_with_index_degenerate_inputs():
    assert addressable_rows_with_index([]) == []
    assert addressable_rows_with_index(None) == []
    assert addressable_rows_with_index(["脏", 42, None]) == []


# ════════════════════════════════════════════════════════════════════════════
# merge_back_dropped —— 顺序敏感,红线 1 的落地闸
# ════════════════════════════════════════════════════════════════════════════

def _orig():
    """脏行分布在头 / 中 / 尾,专门用来验位置。"""
    d0 = "dirty-head"
    g1 = {"code": "A", "name": "a"}
    d2 = {"code": None}
    g3 = {"code": "B", "name": "b"}
    d4 = 42
    g5 = {"code": "C"}            # bad_name → addressable_rows **保留**
    return [d0, g1, d2, g3, d4, g5], (d0, g1, d2, g3, d4, g5)


def test_merge_back_is_identity_when_nothing_reordered():
    orig, _ = _orig()
    merged = merge_back_dropped(orig, addressable_rows(orig))
    assert merged == orig
    assert all(a is b for a, b in zip(merged, orig))


def test_merge_back_restores_dirty_rows_at_their_original_index():
    orig, (d0, g1, d2, g3, d4, g5) = _orig()
    reordered = [g5, g1, g3]                       # 用户把 C 拖到最前
    merged = merge_back_dropped(orig, reordered)
    assert merged == [d0, g5, d2, g1, d4, g3]      # 脏行仍在 0 / 2 / 4 位
    assert len(merged) == len(orig)                # ☠ 行数绝不减


def test_merge_back_never_loses_rows_even_when_kept_is_empty():
    orig, (d0, _g1, d2, _g3, d4, _g5) = _orig()
    assert merge_back_dropped(orig, []) == [d0, d2, d4]
    assert merge_back_dropped(orig, None) == [d0, d2, d4]


def test_merge_back_allows_business_deletion_of_clean_rows():
    """只保证「被判据排除的行不丢」;kept 里少掉的**合法**行是调用方业务意图(删基金)。"""
    orig, (d0, g1, d2, g3, d4, _g5) = _orig()
    assert merge_back_dropped(orig, [g1, g3]) == [d0, g1, d2, g3, d4]


def test_merge_back_rejects_kept_rows_containing_dirty_rows():
    """★ codex R6:前置条件真校验 —— kept_rows 含脏行直接 ValueError。

    旧版文档一边说「调用方没过滤也安全」、一边又要求「不得含脏行」,还声称
    DEBUG assert 会暴露而实现里根本没断言,测试名也叫 rejects_* 却并不 reject ——
    四处互相打架。现在名实相符:混进来就报错,而不是给一个「只保证不重复补、
    但不保证回原下标」的半吊子承诺。
    """
    orig, _ = _orig()
    with pytest.raises(ValueError, match="kept_rows 不得含"):
        merge_back_dropped(orig, orig)


def test_merge_back_uses_identity_not_equality_for_duplicate_dirty_rows():
    """两条内容完全相同的脏行是两条用户数据,必须都补回(按值去重会吞掉一条)。"""
    dup_a, dup_b = {"code": ""}, {"code": ""}
    g = {"code": "A", "name": "a"}
    merged = merge_back_dropped([dup_a, g, dup_b], [g])
    assert len(merged) == 3
    assert merged[0] is dup_a and merged[2] is dup_b


def test_merge_back_handles_consecutive_dirty_rows_at_both_ends():
    head = [1, 2, {"code": "A", "name": "a"}]
    assert merge_back_dropped(head, [head[2]]) == head
    tail = [{"code": "A", "name": "a"}, 1, 2]
    assert merge_back_dropped(tail, [tail[0]]) == tail


def test_merge_back_on_broken_original_returns_kept_unchanged():
    """整份损坏(顶层不是 list)时不凭空造行,原样返回 kept 的浅拷贝。"""
    g = {"code": "A", "name": "a"}
    kept = [g]
    for broken in ("bad", None, {"funds": []}, 7):
        out = merge_back_dropped(broken, kept)
        assert out == [g]
        assert out is not kept        # 返回的永远是新 list,调用方 mutate 不反噬
        assert out[0] is g            # 元素仍是原件引用


# ════════════════════════════════════════════════════════════════════════════
# scan_container_fields —— health 侧如实上报
# ════════════════════════════════════════════════════════════════════════════

def test_scan_container_fields_reports_index_and_field_without_raw_content():
    fund_list = [
        {"code": "A", "name": "a", "history": [], "pending_sells": []},
        {"code": "B", "name": "b", "history": 3, "pending_buys": {"x": 1}},
        NOT_DICT,
        {"code": "C", "name": "c", "failed_pending": "秘密内容"},
    ]
    rep = scan_container_fields(fund_list)
    assert rep["total"] == 3                       # (行, 字段) 对的总数
    assert rep["by_field"] == {"history": 1, "pending_sells": 0, "pending_buys": 1,
                               "failed_pending": 1, "failed_pending_buys": 0}
    assert rep["indices"] == [1, 3]                # funds.json 原始下标
    assert rep["rows"] == [{"index": 1, "fields": ["history", "pending_buys"]},
                           {"index": 3, "fields": ["failed_pending"]}]
    assert "秘密内容" not in str(rep)                # 红线 3:不含任何原始行内容


def test_scan_container_fields_skips_non_dict_rows_to_avoid_double_counting():
    """行级非法由 `scan_fund_list` 报,两份报告各管一层。"""
    assert scan_container_fields([NOT_DICT, BAD_CODE])["total"] == 0


def test_scan_container_fields_on_broken_top_level():
    rep = scan_container_fields("整份坏了")
    assert rep["total"] == 0 and rep["indices"] == [] and rep["rows"] == []


def test_scan_container_fields_agrees_with_container_entries():
    """两者必须同源:scan 报的每一条,container_entries 都得 ok=False。"""
    fund_list = [{"code": "A", "name": "a", f: 1} for f in CONTAINER_FIELDS]
    rep = scan_container_fields(fund_list)
    assert rep["total"] == len(CONTAINER_FIELDS)
    for row in rep["rows"]:
        item = fund_list[row["index"]]
        for field in row["fields"]:
            assert container_entries(item, field)[1] is False


def test_legacy_pending_sell_is_not_a_container_field():
    """legacy `pending_sell` 是**单值 dict** 不是队列,混进 CONTAINER_FIELDS 会把正常数据报成非法。"""
    assert FIELD_LEGACY_PENDING_SELL not in CONTAINER_FIELDS
    assert scan_container_fields([{"code": "A", "name": "a",
                                   FIELD_LEGACY_PENDING_SELL: {"s": 1}}])["total"] == 0


# ════════════════════════════════════════════════════════════════════════════
# web 薄壳:零实现、纯转发
# ════════════════════════════════════════════════════════════════════════════

def test_web_shell_reexports_are_the_same_objects():
    """`web/fund_sanitizer.py` 必须是 re-export 薄壳 —— 出现第二份实现就等于两个真源。"""
    names = [
        "display_name_or_code", "container_entries", "rows_of", "history_rows",
        "pending_sell_rows", "pending_buy_rows", "legacy_pending_sell_row",
        "merge_back_dropped", "scan_container_fields", "addressable_rows_with_index",
        "canonical_code", "is_canonical_code", "matching_cache_keys",
        "CONTAINER_FIELDS", "FIELD_LEGACY_PENDING_SELL", "UNKNOWN_FUND_DISPLAY",
    ]
    for n in names:
        assert getattr(wfs, n) is getattr(cfs, n), n


# ════════════════════════════════════════════════════════════════════════════
# codex R4:merge_back_dropped 的**计数**语义(不是集合)
# ════════════════════════════════════════════════════════════════════════════

def test_merge_back_dropped_keeps_duplicate_identical_scalars():
    """★ JSON 里的两个 null 加载后是**同一个** None 单例 —— id 集合语义会吞掉第二个。

    实测旧实现:[null, null, 正常行] 落盘变 [null, 正常行],3 行 → 2 行 = 静默删数据。
    小整数(-5..256 被 CPython 缓存)与 True/False 同理。
    """
    good = {"code": "000001", "name": "正常"}
    for dup in (None, 7, True, "脏"):
        original = [dup, dup, good]
        out = cfs.merge_back_dropped(original, [good])
        assert len(out) == 3, f"重复脏标量 {dup!r} 被吞:{out!r}"
        assert out.count(dup) == 2 if dup is not None else \
            sum(1 for x in out if x is None) == 2


def test_merge_back_dropped_keeps_many_duplicates():
    original = [None] * 5 + [{"code": "000001", "name": "x"}]
    out = cfs.merge_back_dropped(original, [original[-1]])
    assert sum(1 for x in out if x is None) == 5
    assert len(out) == 6


def test_merge_back_dropped_same_object_twice_is_not_deduped():
    """同一个 dict 对象在原表里出现两次(手改 JSON 或程序 bug)也不许折叠成一条。"""
    dirty = {"name": "缺 code"}          # bad_code → DROP
    good = {"code": "000001", "name": "x"}
    out = cfs.merge_back_dropped([dirty, dirty, good], [good])
    assert len(out) == 3
    assert sum(1 for x in out if x is dirty) == 2


def test_merge_back_dropped_rejects_dirty_kept_rows():
    """契约外调用(kept_rows 带脏对象)必须**拒绝**,不是默默尽力而为。"""
    dirty = {"name": "缺 code"}
    good = {"code": "000001", "name": "x"}
    with pytest.raises(ValueError, match="addressable_rows"):
        merge_back_dropped([dirty, good], [good, dirty])


def test_merge_back_dropped_contract_holds_for_production_shape():
    """契约内(kept_rows 全部来自 addressable_rows)：位置必须回到原下标。"""
    dirty, good1, good2 = "脏", {"code": "000001", "name": "a"}, {"code": "000002", "name": "b"}
    original = [good2, dirty, good1]
    assert addressable_rows(original) == [good2, good1]   # 前置:kept 全来自这里
    reordered = [good1, good2]                            # 业务把两只正常基金换了序

    out = merge_back_dropped(original, reordered)

    assert len(out) == 3
    assert out.index(dirty) == 1, f"脏行没回到原下标 1:{out!r}"
