"""v1.9.23 R5:funds.json 跨 service 脏数据韧性(core.fund_sanitizer)。

模块住 core(`web/fund_sanitizer.py` 只是 re-export 薄壳):`core.user_cache_guard` 的
陈旧 writer 守门要用**同一份投影**比 token,而 core 不许 import web。见 R4×R5 交互段。

坐实的现状(本文件写之前实测):funds.json 顶层混入一条非 dict 行,
`/api/dashboard` 与当时的 `/api/health/data`(v1.12.62 已删)**同时 500**,两者都栽在
`web.services.monitor_service._fund_list_key` 的 `f.get(...)` —— 比 api_service 的硬下标
`i["code"]` 更早。

本文件锁住下列不变量(原第 4 条「health 读原始行如实报告」随 v1.12.62 删除 /api/health/data 移除):
  1. 脏行不再让请求挂掉:业务消费者跳过/兜底并计数,合法条目照常返回、数量正确;
  2. **缺 name 的行只兜底、绝不跳过** —— 跳过 = 它的份额市值从组合合计里消失,
     用「悄悄少算钱」换「不 500」是更坏的交易;
  3. sanitizer **绝不写盘** —— 调用前后 funds.json 逐字节一致(本轮最大风险点:
     静默删除脏行是数据丢失,比 500 更糟);
  4. **兜底名不许污染全局共享 strategy**(codex 第一轮 P1#2)—— quant_engine_cache.json
     是实例级、按 code 存的共享文件,用户 A 的缺名脏行不得把用户 B 同 code 的锚钉死。

全程隔离 DATA_DIR / CACHE_FILE,不碰真实 data/。
"""
import json

import pytest

from core import anchor_catalog
from core import anchor_overrides
from core import config
from core import fund_sanitizer
from core import user_cache_guard
from core.engine import monitor as monitor_mod
from core.engine.monitor import LiveMonitorEngine
from core.fund_sanitizer import (
    NAME_REPAIRED_FLAG,
    REASON_BAD_CODE,
    REASON_BAD_NAME,
    REASON_NOT_DICT,
    classify_fund_row,
    is_name_repaired,
    project_fund_list,
    sanitize_fund_list,
    sanitize_fund_list_with_report,
    scan_fund_list,
)
from core.money import D
from core.user_store import UserStore
from web import cache_state
from web.services import api_service
from web.services import monitor_service as ms
from web.services import snapshot_service as snap

# 原始下标:0 非 dict(跳过)/ 2 缺 code(跳过)/ 3 缺 name(兜底保留);1 与 4 是合法行。
DIRTY_FUNDS = [
    "我是脏数据",
    {"code": "001", "name": "基金 A", "shares": "100", "cost": "1.0", "total_cost": "100"},
    {"name": "缺 code 的行", "shares": "10", "cost": "1.0"},
    {"code": "003", "shares": "10", "cost": "1.0", "total_cost": "10"},
    {"code": "004", "name": "基金 D", "shares": "50", "cost": "2.0", "total_cost": "100"},
]
# 进业务视图的 code:合法两只 + 缺名兜底那只(003 的 name 兜底成 "003")
VIEW_CODES = ["001", "003", "004"]
DIRTY_INDICES = [0, 2, 3]
DIRTY_BY_REASON = {REASON_NOT_DICT: 1, REASON_BAD_CODE: 1, REASON_BAD_NAME: 1}


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    """DATA_DIR / CACHE_FILE 全部指向 tmp;进程内缓存与限频状态前后各清一次。"""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "FUNDS_FILE", tmp_path / "funds.json")
    monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "quant_engine_cache.json")
    config.CACHE_FILE.write_text(json.dumps({"_version": config.CACHE_VERSION}), encoding="utf-8")
    config._mem_cache["data"] = None
    config._mem_cache["ts"] = 0

    def _reset():
        cache_state.READ_CACHE.clear()
        cache_state.MONITOR_RESULT_CACHE.clear()
        snap._LAST_SNAP_DATE.clear()
        fund_sanitizer.reset_warn_state()
        user_cache_guard.reset_stats()

    _reset()
    yield
    _reset()
    config._mem_cache["data"] = None
    config._mem_cache["ts"] = 0


def _dirty_store():
    store = UserStore("r5user")
    store.ensure_dirs()
    with store.lock:
        store.save_funds(DIRTY_FUNDS)
    return store


def _fake_run(fund_list, store=None):
    """替掉真实 run_monitor(会走网络)。每只基金产一行,便于按数量断言。

    直接用硬下标读 code/name —— 拿到的是净化视图,这两个键由 sanitizer 判据保证存在。
    """
    results = [
        {"code": f["code"], "name": f["name"], "est_rate": 0.1, "is_today_real": True,
         "adapt_status": "exact", "error_history_n": 0, "candidates": []}
        for f in fund_list
    ]
    return results, {"a_share": "15:00"}, [], {}


# ── 判据本身 ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("row,expected", [
    ({"code": "001", "name": "基金 A"}, None),
    ("我是脏数据", REASON_NOT_DICT),
    (None, REASON_NOT_DICT),
    (["code", "001"], REASON_NOT_DICT),
    ({"name": "无 code"}, REASON_BAD_CODE),
    ({"code": "", "name": "空 code"}, REASON_BAD_CODE),
    ({"code": "   ", "name": "全空白 code"}, REASON_BAD_CODE),
    ({"code": 1, "name": "数字 code"}, REASON_BAD_CODE),
    ({"code": "003"}, REASON_BAD_NAME),
    ({"code": "003", "name": ""}, REASON_BAD_NAME),
    ({"code": "003", "name": None}, REASON_BAD_NAME),
])
def test_classify_fund_row(row, expected):
    assert classify_fund_row(row) == expected


def test_scan_reports_raw_indices_and_reasons():
    report = scan_fund_list(DIRTY_FUNDS)
    assert report["total"] == 3
    assert report["indices"] == DIRTY_INDICES      # funds.json 原始位置,不是过滤后虚位
    assert report["by_reason"] == DIRTY_BY_REASON
    # 处置分类:身份坏的 2 条跳过(没进合计),只缺名的 1 条兜底保留
    assert (report["dropped"], report["repaired"]) == (2, 1)


def test_sanitize_is_zero_copy_when_clean():
    """全干净时原样返回同一个 list 对象 —— 稳态零拷贝、零行为变化。"""
    clean = [{"code": "001", "name": "A"}, {"code": "002", "name": "B"}]
    assert sanitize_fund_list(clean, consumer="t") is clean


def test_sanitize_keeps_original_dict_objects():
    """合法行原样透传(同一个 dict 对象)—— 下游对 item 的就地写入语义不变
    (如 monitor._try_settle_pending 把结算后的 shares/history 同步回内存 item)。"""
    view = sanitize_fund_list(DIRTY_FUNDS, consumer="t")
    assert [f["code"] for f in view] == VIEW_CODES
    assert view[0] is DIRTY_FUNDS[1]
    assert view[2] is DIRTY_FUNDS[4]
    # 原列表与原 dict 都不动(sanitizer 不 mutate 入参)
    assert len(DIRTY_FUNDS) == 5
    assert "name" not in DIRTY_FUNDS[3]


def test_missing_name_is_repaired_not_dropped():
    """★ 缺 name 只兜底、绝不跳过 —— 跳过会让这只基金的份额市值从组合合计里消失。"""
    view = sanitize_fund_list(DIRTY_FUNDS, consumer="t")
    repaired = [f for f in view if f["code"] == "003"]
    assert len(repaired) == 1
    assert repaired[0]["name"] == "003"          # 兜底成自己的 code,不编造中文占位
    assert repaired[0]["shares"] == "10"         # 金额域字段原样保留,照常参与合计
    assert repaired[0] is not DIRTY_FUNDS[3]     # 浅拷贝,原 dict 不被改写
    # 兜底行带内部标记(下游据此知道这个 name 是投影造的),原 dict 与磁盘都不带
    assert is_name_repaired(repaired[0])
    assert NAME_REPAIRED_FLAG not in DIRTY_FUNDS[3]
    assert not any(is_name_repaired(f) for f in view if f["code"] != "003")


def test_sanitize_handles_non_list_input():
    """funds 顶层整份损坏(不是 list)也不抛,退化成空视图。"""
    view, report = sanitize_fund_list_with_report({"funds": []}, consumer="t")
    assert view == []
    assert report["total"] == 0


# ── 跨 service:两个端点都不再 500 ──────────────────────────────────────────

def test_dashboard_survives_dirty_funds(monkeypatch):
    store = _dirty_store()
    monkeypatch.setattr(ms.monitor_engine, "run_monitor", _fake_run)

    payload = api_service.get_dashboard_payload(store=store)

    # 合法条目照常返回,数量正确(5 行:2 行合法 + 1 行缺名兜底 → 3;2 行身份坏 → 跳过)
    assert [f["code"] for f in payload["watchlist"]["funds"]] == VIEW_CODES
    assert [f["code"] for f in payload["valuation"]["funds"]] == VIEW_CODES
    # 缺名那只没被吞掉,展示名兜底成 code
    assert [f["name"] for f in payload["watchlist"]["funds"]] == ["基金 A", "003", "基金 D"]


def test_loader_reports_list_invalid_instead_of_folding_it_into_empty(tmp_path):
    """★ v1.9.23 codex R9-P1#3 → R10-P1#1:loader 必须**区分**「真的空持仓」与
    「funds 字段坏了」,而且**看一眼绝不能改盘**。

    R9 只断言了第一次返回值 —— 而当时的迁移链在锁内 `save_funds_at([])`,六种损坏
    形态(截断 JSON / funds=42 / 根数组 / 根字符串 / 根 null / 空文件)被这条测试
    **边测边摧毁**、测试还全绿(探针坐实:文件全部被覆写成空持仓、备份链被轮转、
    截断 JSON 与根 null 还报 status=ok)。所以本测试现在同时钉四件事:
      ① 状态口径(ok / list_invalid / decode_error 三分);
      ② **文件字节逐位不变**;
      ③ 不产生 .bak / .bak.1(损坏态绝不触发备份轮转);
      ④ 第二次读结果与第一次一致(读是幂等的)。
    """
    import json as _json
    from core import config as cfg
    f = tmp_path / "funds.json"

    def _load_twice_and_assert_untouched(raw_bytes, expect_status, label):
        f.write_bytes(raw_bytes)
        fl, st = cfg.load_funds_with_status_at(f, cfg.FUNDS_LOCK)
        assert st == expect_status, label
        assert isinstance(fl, list), label
        if expect_status != cfg.FUNDS_STATUS_OK:
            assert fl == [], label      # 业务侧照旧退化成空 list(不猜)
        assert f.read_bytes() == raw_bytes, f"{label}: 诊断性读取改写了文件"
        assert not list(f.parent.glob("funds.json.bak*")), f"{label}: 损坏态触发了备份轮转"
        assert cfg.load_funds_with_status_at(f, cfg.FUNDS_LOCK) == (fl, st), \
            f"{label}: 第二次读与第一次不一致"

    ok_cases = [
        {"funds": [{"code": "000001", "name": "a"}], "_schema_version": "1.0"},
        {"funds": [], "_schema_version": "1.0"},
        {"_schema_version": "1.0"},        # 缺 funds 键 = 干净空状态,不是损坏
    ]
    for payload in ok_cases:
        _load_twice_and_assert_untouched(
            _json.dumps(payload).encode("utf-8"), cfg.FUNDS_STATUS_OK, payload)

    structurally_bad = [
        {"funds": None}, {"funds": {}}, {"funds": ""}, {"funds": 0},
        {"funds": {"005827": {}}}, {"funds": "字符串"}, {"funds": 42},
        [1, 2, 3], "整份文档是字符串", 42, None,      # None → 根 null(R10:此前被判 ok)
    ]
    for payload in structurally_bad:
        _load_twice_and_assert_untouched(
            _json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            cfg.FUNDS_STATUS_LIST_INVALID, payload)

    # ★ R10:decode 三态 —— 文件在但 JSON 读不出来(截断 / 0 字节 / 乱码字节)。
    # 此前 load_json_file 把它折叠成 `{}`:业务侧长成「干净空仓」、health 全绿,
    # 迁移链还会把它覆写掉。
    for raw, label in [
        (b'{"funds": [{"code"', "truncated"),
        (b"", "empty file"),
        (b"\xff\xfe\x00 not json", "binary garbage"),
    ]:
        _load_twice_and_assert_untouched(raw, cfg.FUNDS_STATUS_DECODE_ERROR, label)

    # 「funds=42 且无版本号」是 R10 探针里被覆写的典型形态,单独再钉一次字节不变
    raw = b'{"funds": 42}'
    f.write_bytes(raw)
    cfg.load_funds_with_status_at(f, cfg.FUNDS_LOCK)
    assert f.read_bytes() == raw

    # 文件不存在 = 干净空状态,且**不得**顺手创建文件
    f.unlink()
    assert cfg.load_funds_with_status_at(f, cfg.FUNDS_LOCK) == ([], cfg.FUNDS_STATUS_OK)
    assert not f.exists(), "读不存在的文件不得创建它"


def test_loader_projects_legal_old_schema_without_writing(tmp_path):
    """资金 schema 必须显式迁移：旧结构只做内存兼容投影，读请求绝不改盘。"""
    import json as _json
    from core import config as cfg
    f = tmp_path / "funds.json"
    legacy = {"funds": [{
        "code": "000001", "name": "a", "shares": "100", "cost": "1.0",
        "pending_sell": {"sell_shares": "10", "sell_date": "2026-05-09",
                         "old_shares": "100", "old_cost": "1.0", "fee_rate": "0.005"},
    }]}
    f.write_text(_json.dumps(legacy), encoding="utf-8")
    fl, st = cfg.load_funds_with_status_at(f, cfg.FUNDS_LOCK)
    assert st == cfg.FUNDS_STATUS_OK
    assert fl and "pending_sell" not in fl[0] and isinstance(fl[0]["pending_sells"], list)
    before = f.read_bytes()
    cfg.load_funds_with_status_at(f, cfg.FUNDS_LOCK)
    assert f.read_bytes() == before
    with pytest.raises(cfg.FundsMigrationRequiredError):
        cfg.save_funds_at(f, fl)


def test_load_funds_at_still_returns_only_the_list(tmp_path):
    """老入口签名不变(全库几十个调用方)—— 状态是**新增**入口给诊断链用的。"""
    import json as _json
    from core import config as cfg
    f = tmp_path / "funds.json"
    f.write_text(_json.dumps({"funds": [{"code": "1", "name": "a"}]}), encoding="utf-8")
    fl = cfg.load_funds_at(f, cfg.FUNDS_LOCK)
    assert isinstance(fl, list) and fl[0]["code"] == "1"


def test_sanitize_shouts_when_toplevel_is_not_a_list(caplog):
    """顶层损坏 → 业务视图空 + **必须有 warning**(R8-P1#3)。

    此前它完全静默:`scan_fund_list` 对非 list 返回 total=0,`_warn_dirty` 也就不打 ——
    「所有持仓凭空消失」在日志里一个字都没有。
    """
    import logging
    from core import fund_sanitizer as cfs
    cfs.reset_warn_state()
    with caplog.at_level(logging.WARNING, logger="core.fund_sanitizer"):
        view, report = cfs.sanitize_fund_list_with_report({"005827": {}}, consumer="probe")
    assert view == [] and report["total"] == 0
    assert any("顶层 funds 不是 list" in r.getMessage() for r in caplog.records), caplog.text
    # 红线 3:warning 只出类型名,不含任何原始内容
    assert "005827" not in caplog.text
    cfs.reset_warn_state()


def test_monitor_read_paths_survive_dirty_funds(monkeypatch):
    """monitor 读取链(脏数据最早的爆点)三条入口都不再抛。"""
    store = _dirty_store()
    monkeypatch.setattr(ms.monitor_engine, "run_monitor", _fake_run)

    data = ms.get_monitor_result(store=store)
    assert [r["code"] for r in data["results"]] == VIEW_CODES
    assert [f["code"] for f in data["fund_list"]] == VIEW_CODES
    # 指纹只含视图内的行(身份坏的两条不进指纹)
    assert ms._fund_list_key(data["fund_list"]) == ms._fund_list_key(
        [f for f in DIRTY_FUNDS if isinstance(f, dict) and f.get("code") in set(VIEW_CODES)]
    )
    assert ms.get_positions_result(store=store)["positions"] == []
    assert len(ms.get_funds_payload(store=store)["funds"]) == 3


def test_record_daily_snapshot_survives_dirty_funds(monkeypatch):
    """snapshot 也在 dashboard 读取链上(挂在 get_monitor_result 尾部、锁外无 try)。

    同时锁住指纹口径一致:monitor_data['fund_list'](已净化)与 _load_funds_for(同样净化)
    必须比得上,否则今日快照永远静默写不进去。
    """
    store = _dirty_store()
    fund_list = ms._load_fund_list(store)
    monitor_data = {
        "fund_list": fund_list,
        "results": [
            {"code": "001", "name": "基金 A", "shares": 100, "cost": 100.0, "market_val": 150.0},
        ],
    }
    snap.record_daily_snapshot(monitor_data, store=store)

    history = snap.get_portfolio_history(store=store)
    assert len(history) == 1
    assert history[0]["fund_count"] == 1
    # ★ v1.9.23 codex R19-P1#4:这里锁的是「脏数据下不炸、写得进去」,**不是**
    # 「一只就算完整」。脏 store 里还有别的持仓行,这一天必须标成 partial 且
    # 不置完成标记 —— 否则当天数据恢复后也会早退,曲线永久少算(旧断言只到
    # fund_count==1,反而把残缺固化写成了契约)。
    assert history[0].get("partial") is True
    assert snap._LAST_SNAP_DATE.get(snap._scope_of(store)) is None
    # 非 dict 行会让 _funds_fingerprint 的 f.get(...) 直接 AttributeError,能跑到这就是没炸
    assert snap._funds_fingerprint(fund_list) == snap._funds_fingerprint(
        snap._load_funds_for(store)
    )


# ── ★ 本轮最大风险点:sanitizer 不写盘 ──────────────────────────────────────

def test_sanitizer_never_writes_funds_json(monkeypatch):
    """跑完整读取链后 funds.json **逐字节**未变 —— 净化视图绝不回写、坏行不被静默删除。"""
    store = _dirty_store()
    monkeypatch.setattr(ms.monitor_engine, "run_monitor", _fake_run)
    before = store.funds_file.read_bytes()

    api_service.get_dashboard_payload(store=store)
    cache_state.READ_CACHE.clear()
    cache_state.MONITOR_RESULT_CACHE.clear()
    ms.get_funds_payload(store=store)
    snap.record_daily_snapshot(
        {"fund_list": ms._load_fund_list(store),
         "results": [{"code": "001", "name": "基金 A", "shares": 100,
                      "cost": 100.0, "market_val": 150.0}]},
        store=store,
    )

    after = store.funds_file.read_bytes()
    assert after == before, "sanitizer 把净化视图写回了磁盘 —— 脏行被静默删除 = 数据丢失"
    # 坏行仍在盘上(不只是字节相同,语义上也确认三条都还在)
    assert scan_fund_list(store.load_funds())["total"] == 3


# ── 与 R4 user_cache 守门的交互:投影必须两侧同口径 ────────────────────────
#
# ★ codex 第一轮 P1#1 回归锁。改动前 capture 侧拿的是 `_load_fund_list` 的**净化视图**、
#   守门锁内重读的是**磁盘原始视图**,两个投影不同 —— 只要盘上有一条脏行,token 就恒不等,
#   每轮都判 stale_state_skip → intraday_pnl_snapshot / buy_ljjz **永久**写不进去,
#   且 health 连续三轮后把原因误报成「并发持仓变化」。
#   下面这组用例锁死:脏数据只要**稳定不变**就必须放行,真实变化才跳过。


def _guarded_write(store, user_map=None, view=None):
    """走一遍 capture → save_user_cache_guarded,返回 outcome。"""
    view = ms._load_fund_list(store) if view is None else view
    token = user_cache_guard.capture_fund_state_token(
        view, scope=store.username, writer=user_cache_guard.WRITER_MONITOR)
    return user_cache_guard.save_user_cache_guarded(
        store, user_map or {}, token, writer=user_cache_guard.WRITER_MONITOR)


def _stale_n(store):
    return user_cache_guard.stats_snapshot(store.username)[
        user_cache_guard.WRITER_MONITOR]["reasons"][user_cache_guard.REASON_STALE_STATE]["total"]


def test_clean_funds_still_pass_user_cache_guard():
    """干净数据(prod 稳态)下净化视图 token 与权威 funds token **必须仍然相等** ——
    否则 R4 守门每轮都判 stale、`intraday_pnl_snapshot` 永不更新,是静默功能退化。"""
    store = UserStore("guarduser")
    store.ensure_dirs()
    with store.lock:
        store.save_funds([{"code": "001", "name": "基金 A", "shares": "100", "cost": "1.0",
                           "total_cost": "100"}])

    assert _guarded_write(store) == user_cache_guard.OUTCOME_SAVED
    assert _stale_n(store) == 0


def test_dirty_funds_still_write_user_cache():
    """★ 脏数据存在时守门仍必须**正常写入**,不得产生 stale_state_skip。

    (改动前这里恒为 stale:视图 5 行 → 3 行、缺名行被兜底,磁盘侧原样 5 行。)
    """
    store = _dirty_store()
    # v1.12.58:monitor 只落自己负责的私有字段(user_cache_guard.WRITER_OWNED_FIELDS)
    outcome = _guarded_write(store, {"001": {"intraday_pnl_snapshot": {}}})

    assert outcome == user_cache_guard.OUTCOME_SAVED
    assert _stale_n(store) == 0
    assert store.load_user_cache() == {"001": {"intraday_pnl_snapshot": {}}}
    # 守门不写 funds.json:三条脏行仍在盘上
    assert scan_fund_list(store.load_funds())["total"] == 3


def test_repeated_rounds_never_starve_on_stable_dirt():
    """同一份脏数据连刷多轮(首页 5s 一刷的稳态)—— 每轮都必须写进去,不能饿死。"""
    store = _dirty_store()
    for i in range(5):
        assert _guarded_write(store, {"004": {"n": i}}) == user_cache_guard.OUTCOME_SAVED
    assert _stale_n(store) == 0
    assert store.load_user_cache() == {"004": {"n": 4}}


def test_real_name_fix_still_moves_the_token():
    """★ 反向不许放松:用户把 name 真填对是**真实状态变化**,窗口内发生仍须触发保护。

    「缺 name 兜底成 code」是投影的确定性变换(不该算变化),
    「name 从缺失变成 '科技 ETF'」是用户改的数据(必须算变化)—— 两者不能混为一谈。
    """
    store = _dirty_store()
    view = ms._load_fund_list(store)          # 此刻 003 的 name 被兜底成 "003"
    with store.lock:
        fresh = store.load_funds()
        fresh[3]["name"] = "科技 ETF"          # 窗口期内用户补上真名
        store.save_funds(fresh)

    assert _guarded_write(store, {"003": {}}, view=view) == user_cache_guard.REASON_STALE_STATE
    assert _stale_n(store) == 1
    assert store.load_user_cache() == {}       # 整轮放弃,没被陈旧视图覆盖


def test_position_change_under_dirt_still_skips():
    """脏行共存时,真实持仓变化(改 shares)仍须被拦住 —— 投影不吃掉金额域字段。"""
    store = _dirty_store()
    view = ms._load_fund_list(store)
    with store.lock:
        fresh = store.load_funds()
        fresh[1]["shares"] = "200"
        store.save_funds(fresh)

    assert _guarded_write(store, {"001": {}}, view=view) == user_cache_guard.REASON_STALE_STATE
    assert _stale_n(store) == 1


def test_delete_under_dirt_still_skips():
    """脏行共存时,窗口期内删基金仍须被拦住(否则删了又被写回来)。"""
    store = _dirty_store()
    view = ms._load_fund_list(store)
    with store.lock:
        store.save_funds([f for f in DIRTY_FUNDS if not (
            isinstance(f, dict) and f.get("code") == "004")])

    assert _guarded_write(store, {"004": {}}, view=view) == user_cache_guard.REASON_STALE_STATE
    assert _stale_n(store) == 1


def test_projection_is_idempotent_and_deterministic():
    """投影契约:幂等 + 确定 —— 守门两侧各投影一次即可对齐,与调用方是否已净化无关。

    ★ 含 NAME_REPAIRED_FLAG:标记是投影的确定性产物,再投一次不会重复变形,
      所以两侧 token 仍相等(P1#2 的标记不许把 P1#1 修好的对齐再弄坏)。
    """
    once = project_fund_list(DIRTY_FUNDS)
    assert project_fund_list(once) == once
    assert project_fund_list(DIRTY_FUNDS) == once
    assert [f["code"] for f in once] == VIEW_CODES
    assert [is_name_repaired(f) for f in once] == [False, True, False]


# ── ★ codex 第一轮 P1#2:缺 name 的用户不许污染全局共享 strategy ──────────────
#
# quant_engine_cache.json 是**实例级、按 code 存**的全局共享文件(不是每用户私有)。
# 改动前:缺 name 的行被兜底成 name=code → monitor._resolve_strategy 末尾拿这个假名做
# 关键字匹配 → 匹配不到任何规则 → 落成 BASIC/sh000300/default 并写进共享 cache;
# 而 _init_strategies 又遵守「只升级不降级」,name 后来修对了也不会重推
# —— 用户 A 的脏数据让用户 B 同 code 的择源**长期**错误。

# 该 code 的正确锚只能从**真名**推出来(创业板 → sz399006);兜底名 "007474" 推不出。
SHARED_CODE = "007474"
GOOD_NAME = "华夏创业板成长ETF联接A"
GOOD_ANCHOR = "sz399006"


def _repaired_row(**kw):
    """sanitizer 投影产物:name 兜底成 code + 带标记(= 用户 A 那份缺名视图里的行)。"""
    row = {"code": SHARED_CODE, "shares": "100", "cost": "1.5", "total_cost": "150"}
    row.update(kw)
    return project_fund_list([row])[0]


def _good_row(**kw):
    """用户 B 那份 name 正常的行(投影原样透传,不带标记)。"""
    row = {"code": SHARED_CODE, "name": GOOD_NAME, "shares": "10", "cost": "2.0",
           "total_cost": "20"}
    row.update(kw)
    return project_fund_list([row])[0]


@pytest.fixture
def no_resolver(monkeypatch):
    """解析缓存恒 miss(纯本地读,不碰真实 data/anchor_resolve_cache.json)+ 空显式锚表。

    这两条都与 name 无关,屏蔽掉才能单独考察「关键字兜底」这一条 name 依赖路径。
    """
    monkeypatch.setattr(monitor_mod, "peek_all_resolved", lambda: {})
    table = {}
    monkeypatch.setattr(anchor_overrides, "load_overrides", lambda: table)
    return table


def test_repaired_name_never_writes_shared_strategy(no_resolver):
    """★ 用户 A(缺 name)冷启动:共享 cache 里该 code **不许**出现兜底 strategy。"""
    # 反事实基线:假名真被拿去匹配的话,写进去的就是这个(= 本 bug 的污染值)
    assert anchor_catalog.basic_strategy(SHARED_CODE) == {
        "algo_id": "BASIC", "anchor": "sh000300", "desc": "沪深300拟合",
        "anchor_source": "default",
    }

    cache = {}
    LiveMonitorEngine()._init_strategies([_repaired_row()], cache)

    assert "strategy" not in cache.get(SHARED_CODE, {})
    assert "strategy_ts" not in cache.get(SHARED_CODE, {})


def test_second_user_with_real_name_still_derives_correct_anchor(no_resolver):
    """★ 跨用户回归:A 先跑(缺 name)→ B 再跑(name 正常)必须推出**正确**的锚。

    改动前 A 那轮会把 sh000300/default 写死,B 这轮命中「只升级不降级」直接 continue,
    锚永远停在宽基兜底上。
    """
    cache = {}
    eng = LiveMonitorEngine()

    eng._init_strategies([_repaired_row()], cache)          # 用户 A(缺 name)
    assert "strategy" not in cache.get(SHARED_CODE, {})

    eng._init_strategies([_good_row()], cache)              # 用户 B(name 正常)
    strat = cache[SHARED_CODE]["strategy"]
    assert strat["anchor"] == GOOD_ANCHOR
    assert strat["anchor_source"] == "keyword"
    assert cache[SHARED_CODE]["strategy_ts"] > 0


def test_name_fix_re_derives_because_nothing_was_written(no_resolver):
    """同一用户把 name 补上后也要能重新推导 —— 从未写入 → existing 仍是 None → 正常冷启动。"""
    cache = {}
    eng = LiveMonitorEngine()
    eng._init_strategies([_repaired_row()], cache)
    eng._init_strategies([{"code": SHARED_CODE, "name": GOOD_NAME}], cache)
    assert cache[SHARED_CODE]["strategy"]["anchor"] == GOOD_ANCHOR


def test_explicit_anchor_still_applies_under_repaired_name(no_resolver):
    """显式手动锚与 name 无关 → 缺 name 不该连累它,照常写入共享 cache。"""
    no_resolver[SHARED_CODE] = {"anchor": "sz399986", "desc": "中证银行指数跟踪"}
    cache = {}
    LiveMonitorEngine()._init_strategies([_repaired_row()], cache)
    strat = cache[SHARED_CODE]["strategy"]
    assert strat["anchor"] == "sz399986"
    assert strat["anchor_source"] == "manual"


def test_resolved_anchor_still_applies_under_repaired_name(monkeypatch, no_resolver):
    """F10 解析锚同样与 name 无关(跟踪标的是基金固有属性)→ 照常写入。"""
    monkeypatch.setattr(monitor_mod, "peek_all_resolved",
                        lambda: {SHARED_CODE: {"anchor": "sz399986", "desc": "中证银行指数跟踪"}})
    cache = {}
    LiveMonitorEngine()._init_strategies([_repaired_row()], cache)
    strat = cache[SHARED_CODE]["strategy"]
    assert strat["anchor"] == "sz399986"
    assert strat["anchor_source"] == "f10"


def test_provenance_backfill_skipped_under_repaired_name(no_resolver):
    """存量 strategy 的 anchor_source 补判最后一条判据也吃 name —— 缺名时整条押后。

    否则兜底名让 `basic.anchor != 现锚` 恒成立,存量策略会被误标成 manual
    (跨用户可见的假事实,且 v1.7.3 适配契约据此上浮 exact 徽章)。
    """
    cache = {SHARED_CODE: {
        "strategy": {"algo_id": "INDEX", "anchor": "sz399986", "desc": "中证银行指数跟踪"},
        "strategy_ts": 1.0,
    }}
    eng = LiveMonitorEngine()

    eng._init_strategies([_repaired_row()], cache)
    assert "anchor_source" not in cache[SHARED_CODE]["strategy"]   # 没被误标
    assert cache[SHARED_CODE]["strategy"]["anchor"] == "sz399986"  # 也没被动锚

    eng._init_strategies([_good_row()], cache)                     # 名字修好 → 照常补判
    assert cache[SHARED_CODE]["strategy"]["anchor_source"] == "manual"


def test_repaired_name_fund_still_counts_in_totals(no_resolver):
    """★ 不丢钱:没写 strategy 的那一轮,该基金仍必须出 row、金额一分不少进合计。

    (R5 已经踩过一次「为了不炸就把基金丢出 results」的坑,被
    tests/test_earnings_actual_shares.py 打回 —— 这里锁死不许再犯。)
    """
    eng = LiveMonitorEngine()
    item = _repaired_row()
    cache = {SHARED_CODE: {"actual": {"rate": 1.0, "nav": "2.0", "base_nav": "2.0",
                                      "date": "2026-05-08"}}}
    eng._init_strategies([item], cache)
    assert "strategy" not in cache[SHARED_CODE]                    # 前提:确实没写

    row = eng._estimate_fund(item, cache, {}, {}, "", set())

    assert row is not None, "没策略就把基金丢出 results = 悄悄少算钱"
    assert row["code"] == SHARED_CODE
    assert row["shares"] == D("100")
    assert row["market_val"] == D("100") * D("2.0")                # 100 份 × 2.0 净值
    assert row["cost"] == D("100") * D("1.5")
    summary = eng.compute_summary([row])
    assert summary["total_market_val"] == D("200")
    # 估值降级但不瞎猜锚:临时策略的 anchor 为空(绝不落 sh000300),状态透出「未识别」
    assert row["anchor_code"] == ""
    assert row["adapt_status"] == "unresolved"
    # 仍然没有任何东西被写进共享 cache 的 strategy 位
    assert "strategy" not in cache[SHARED_CODE]


def test_marker_not_exposed_in_funds_payload(monkeypatch):
    """内部标记不进对外 payload(`normalize_fund` 是 `{**item}` 展开,不剥就会透出去)。"""
    store = _dirty_store()
    monkeypatch.setattr(ms.monitor_engine, "run_monitor", _fake_run)

    payload = ms.get_funds_payload(store=store)

    assert [f["code"] for f in payload["funds"]] == VIEW_CODES
    assert [f["name"] for f in payload["funds"]] == ["基金 A", "003", "基金 D"]
    assert all(NAME_REPAIRED_FLAG not in f for f in payload["funds"])
    # 磁盘同样干净(标记只活在内存投影里)
    assert all(NAME_REPAIRED_FLAG not in r
               for r in store.load_funds() if isinstance(r, dict))


# ── web 薄壳:老 import 路径仍可用,且没有第二份实现 ─────────────────────────

def test_web_shell_reexports_core_module():
    """`web/fund_sanitizer.py` 只是 re-export:同一个函数对象、同一份限频状态。

    若哪天有人在 web 侧另写一份判据/投影,这里立刻红 —— 双真源正是本轮要消灭的东西。
    """
    from web import fund_sanitizer as web_shell

    for fn in ("classify_fund_row", "scan_fund_list", "project_fund_list",
               "sanitize_fund_list", "sanitize_fund_list_with_report", "reset_warn_state"):
        assert getattr(web_shell, fn) is getattr(fund_sanitizer, fn), fn
    assert web_shell.REASONS is fund_sanitizer.REASONS


# ── warning 限频 ───────────────────────────────────────────────────────────

def _sanitizer_warnings(records):
    return [r for r in records if r.name == "core.fund_sanitizer" and r.levelname == "WARNING"]


def test_warning_is_rate_limited(caplog):
    """同一份脏数据反复请求(首页 5s 一刷)只打第一条,不刷屏。"""
    with caplog.at_level("WARNING", logger="core.fund_sanitizer"):
        for _ in range(20):
            sanitize_fund_list(DIRTY_FUNDS, consumer="monitor", scope="u1")
    assert len(_sanitizer_warnings(caplog.records)) == 1


def test_warning_key_splits_by_consumer_and_scope(caplog):
    """限频按 (用户 × 消费者 × 原因分布) 分桶:换消费者/换用户各自还能打首条。"""
    with caplog.at_level("WARNING", logger="core.fund_sanitizer"):
        sanitize_fund_list(DIRTY_FUNDS, consumer="monitor", scope="u1")
        sanitize_fund_list(DIRTY_FUNDS, consumer="monitor", scope="u1")   # 压制
        sanitize_fund_list(DIRTY_FUNDS, consumer="watchlist", scope="u1")  # 换消费者
        sanitize_fund_list(DIRTY_FUNDS, consumer="monitor", scope="u2")    # 换用户
    assert len(_sanitizer_warnings(caplog.records)) == 3


def test_warning_fires_again_when_dirt_changes(caplog):
    """新坏行出现(原因分布变了)必须立刻再打一条,不被上一条压住。"""
    with caplog.at_level("WARNING", logger="core.fund_sanitizer"):
        sanitize_fund_list(DIRTY_FUNDS, consumer="monitor", scope="u1")
        sanitize_fund_list(DIRTY_FUNDS + [{"code": "005"}], consumer="monitor", scope="u1")
    assert len(_sanitizer_warnings(caplog.records)) == 2


def test_warning_message_carries_no_raw_row(caplog):
    """只记原因计数 + 原始下标,不记整条用户数据(基金名 / 用户名都不许进日志)。"""
    with caplog.at_level("WARNING", logger="core.fund_sanitizer"):
        sanitize_fund_list(DIRTY_FUNDS, consumer="monitor", scope="secret-user")
    msg = _sanitizer_warnings(caplog.records)[0].getMessage()
    assert "secret-user" not in msg
    assert "我是脏数据" not in msg
    assert "缺 code 的行" not in msg
    assert "[0, 2, 3]" in msg


def test_no_warning_when_clean(caplog):
    with caplog.at_level("WARNING", logger="core.fund_sanitizer"):
        sanitize_fund_list([{"code": "001", "name": "A"}], consumer="monitor", scope="u1")
    assert _sanitizer_warnings(caplog.records) == []
