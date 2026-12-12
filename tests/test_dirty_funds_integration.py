"""v1.9.23 R5 codex 第一轮 P2#6:脏 funds.json 的**真实**端到端回归(不 stub 引擎)。

## 与既有两份测试的分工(不重复)

    tests/test_fund_sanitizer.py       判据 / 投影 / 不写盘;跨 service 那几条
                                       把 `ms.monitor_engine.run_monitor` **整个替掉**了
    tests/test_user_cache_guard.py     守门语义;`_harness()` 把 `_init_strategies` /
                                       `_estimate_fund` / `compute_summary` 全部拍死

两者都必要,但都**没有真的跑过引擎**:P1#2 改的正是 `_init_strategies` / `_estimate_fund`
里「兜底名不写共享 strategy、但基金照常出 row」这条降级路径,而它在上面两份里恰好是被 stub
掉的那一块。本文件只 stub **网络边界**(行情抓取 / 锚刷新 / 结算净值预取 / FX / LJJZ 抓取),
`_init_strategies`、`_resolve_strategy`、`_estimate_fund`、`compute_summary`、守门、落盘全部走
真实实现,并且经 `web.services.monitor_service` 的 prod 入口进(`_load_fund_list` → 净化视图)。

## 锁死的四条(codex 点名)

  1. **user_cache 确实被更新**,不是 `stale_state_skip` —— 顺带证明「预置孤儿被剪掉」,
     那是「真的写了一次」的硬证据(只看 stale=0 证不出写没写)。
  2. **金额合计包含脏行对应的基金**:缺 name 那只没策略也必须出 row,份额 / 成本 / 市值
     一分不少进 `compute_summary`。这是 R5 踩过的坑(为了不炸把基金丢出 results = 悄悄少算钱)。
  3. **共享 cache 里该 code 没有被写入兜底名推导出的 strategy** —— `quant_engine_cache.json`
     是实例级按 code 存的全局文件,假名推出的 `sh000300/default` 一旦落盘就会被「只升级不降级」
     钉死,污染别的用户同 code 的择源。对照组:同一轮里 name 正常的那只**必须**写进去。
  4. **原始行扫描报告(`scan_fund_list`)如实报告脏行**,且与业务视图**对账**得上(dropped = 被跳过的
     行数,repaired = 视图里名字是兜底值的行数)—— 只断言常数是死记,对账才防两侧口径漂移。
     (v1.12.62 删除 /api/health/data 前由它透出,现直接核扫描报告。)

全程隔离 DATA_DIR / FUNDS_FILE / CACHE_FILE 到 tmp_path,绝不碰真实 data/。
"""
import json
from decimal import Decimal

import pytest

from core import config
from core import fund_sanitizer
from core import user_cache_guard as guard
from core.engine import monitor as monitor_mod
from core.fund_sanitizer import NAME_REPAIRED_FLAG, is_name_repaired, scan_fund_list
from core.timeutil import today_bjt
from core.user_store import UserStore
from web import cache_state
from web import fund_ops
from web.services import monitor_service as ms
from web.services import snapshot_service as snap

GOOD = "005827"        # name 正常 → 关键字兜底照常推策略
GOOD_NAME = "易方达蓝筹精选"
NAMELESS = "007474"    # 磁盘上没有 name → sanitizer 兜底成 code + 打标记
BUY_DATE = "2026-01-05"

# 原始下标:0 非 dict(跳过)/ 2 缺 code(跳过)/ 3 缺 name(兜底保留);1 与 3 进业务视图。
DIRTY_FUNDS = [
    "我是脏数据",
    {"code": GOOD, "name": GOOD_NAME, "shares": "100", "cost": "1.5000",
     "total_cost": "150.00",
     "created": BUY_DATE,
     "history": [{"type": "buy", "date": BUY_DATE, "shares": "100", "nav": "1.5000"}]},
    {"name": "缺 code 的行", "shares": "10", "cost": "1.0"},
    {"code": NAMELESS, "shares": "200", "cost": "2.0000", "total_cost": "400.00",
     "created": BUY_DATE,
     "history": [{"type": "buy", "date": BUY_DATE, "shares": "200", "nav": "2.0000"}]},
]
VIEW_CODES = [GOOD, NAMELESS]
ORPHAN = "666666"      # user_cache 里有、funds.json 里没有 → 成功写入时应被剪掉

# cache 里预置的官方净值(估值与合计的输入,固定值让金额断言可精确对账)
NAVS = {GOOD: Decimal("2.0000"), NAMELESS: Decimal("3.0000")}
SHARES = {GOOD: Decimal("100"), NAMELESS: Decimal("200")}
COSTS = {GOOD: Decimal("1.5000"), NAMELESS: Decimal("2.0000")}


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    """DATA_DIR / FUNDS_FILE / CACHE_FILE 全指向 tmp;进程内缓存与限频状态前后各清一次。"""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "FUNDS_FILE", tmp_path / "funds.json")
    monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "quant_engine_cache.json")
    config.CACHE_FILE.write_text(json.dumps({"_version": config.CACHE_VERSION}), encoding="utf-8")
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    # F10 解析缓存恒 miss:与 name 无关的那条路径屏蔽掉,才能单独考察「关键字兜底」这一条
    monkeypatch.setattr(monitor_mod, "peek_all_resolved", lambda: {})

    def _reset():
        cache_state.READ_CACHE.clear()
        cache_state.MONITOR_RESULT_CACHE.clear()
        snap._LAST_SNAP_DATE.clear()
        fund_sanitizer.reset_warn_state()
        guard.reset_stats()

    _reset()
    yield tmp_path
    _reset()


@pytest.fixture
def store(env):
    """盘上写脏 funds.json + 预置 user_cache(含一个孤儿)+ 全局 cache 的官方净值。"""
    s = UserStore("alice")
    s.ensure_dirs()
    with s.lock:
        s.save_funds(DIRTY_FUNDS)
        s.save_user_cache({ORPHAN: {"buy_ljjz_map": {}}})
    ymd = today_bjt().strftime("%Y%m%d")
    with config.CACHE_LOCK:
        cache = config.load_cache()
        for code, nav in NAVS.items():
            cache[code] = {"actual": {"date": ymd, "nav": str(nav), "base_nav": str(nav),
                                      "base_date": "", "rate": 0.5}}
        config.save_cache(cache)
    return s


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """只拍死**网络边界**:引擎的估值 / 策略 / 合计 / 守门全部保持真实实现。

    `ms.monitor_engine` 是 monitor_service 的模块级单例 —— 打它才等于走 prod 入口。
    行情不出网:有锚的基金(name 正常那只)锚指数给 +0.8%,`est_source` 落在「拟合」→ `is_today_real=True`
    → 引擎才会写 `intraday_pnl_snapshot`(第 1 条断言的载体)。没有锚的(缺 name 那只)没有模型估值。
    """
    eng = ms.monitor_engine
    monkeypatch.setattr(eng, "_maybe_refresh_anchors", lambda fund_list: None)
    monkeypatch.setattr(eng, "_fetch_all_data", lambda fund_list, cache: {})
    monkeypatch.setattr(eng, "_calc_fit_rate",
                        lambda strat, nav_date, prices: 0.8 if (strat or {}).get("anchor") else None)
    monkeypatch.setattr(eng, "_prefetch_settle_navs", lambda fund_list, cache: {})
    monkeypatch.setattr(eng, "_portfolio_needs_fx", lambda fund_list, cache: False)
    monkeypatch.setattr(eng, "_shadow_needs_fx", lambda: False)
    monkeypatch.setattr(eng, "_holding_shadow_needs_fx", lambda: False)
    # LJJZ 预取(第二条 writer)的网络腿:need 里每个 (code, dt) 都"抓到"值
    monkeypatch.setattr(fund_ops, "_fetch_ljjz_network",
                        lambda need: {k: {"ljjz": "9.99", "dwjz": "9.88"} for k in need})


def _disk_cache(tmp_path):
    return json.loads((tmp_path / "quant_engine_cache.json").read_text(encoding="utf-8"))


def _monitor_stats():
    return guard.stats_snapshot("alice")[guard.WRITER_MONITOR]


# ── 2. 不丢钱:缺 name 那只没策略也照常进 results 与合计 ─────────────────────

def test_monitor_totals_include_the_nameless_fund(store):
    data = ms.get_monitor_result(store=store)
    rows = {r["code"]: r for r in data["results"]}

    assert sorted(rows) == sorted(VIEW_CODES), "跳过的两条脏行不该出 row,合法两条一条不能少"
    # 前提自检:缺 name 那只走的确实是「兜底名 + 无策略」降级路径,不是碰巧有了策略
    assert rows[NAMELESS]["name"] == NAMELESS
    assert rows[NAMELESS]["anchor_code"] == "", "无策略降级绝不能瞎猜出 sh000300"
    assert rows[NAMELESS]["adapt_status"] == "unresolved"

    for code in VIEW_CODES:
        assert rows[code]["shares"] == SHARES[code]
        assert rows[code]["market_val"] == SHARES[code] * NAVS[code]
        assert rows[code]["cost"] == SHARES[code] * COSTS[code]
    # ★ 合计包含缺名那只(600 = 200 份 × 3.0),不是只算了 name 正常的 200
    assert data["summary"]["total_market_val"] == (
        SHARES[GOOD] * NAVS[GOOD] + SHARES[NAMELESS] * NAVS[NAMELESS])
    assert data["summary"]["total_market_val"] == Decimal("800.0000")


def test_nameless_fund_has_no_model_estimate_but_echoes_the_official_rate(store):
    """缺 name 的基金没有策略、没有锚 → 没有模型估值(v1.16.0 之前靠天天基金盘中估值兜底,该数据 2026-07 下线)。
    它照常出 row,回显最近一次官方涨幅,不冒充「今日真估值」;name 正常的那只照常有拟合估值。"""
    rows = {r["code"]: r for r in ms.get_monitor_result(store=store)["results"]}
    assert rows[NAMELESS]["est_source"] == "官方" and rows[NAMELESS]["est_rate"] == 0.5
    assert rows[NAMELESS]["is_today_real"] is False
    assert rows[GOOD]["est_source"] == "拟合" and rows[GOOD]["est_rate"] == 0.8
    assert rows[GOOD]["is_today_real"] is True


# ── 1. user_cache 确实被更新(不是 stale_state_skip)───────────────────────

def test_user_cache_is_really_written_under_dirty_funds(store):
    ms.get_monitor_result(store=store)

    uc = store.load_user_cache()
    today = today_bjt().strftime("%Y%m%d")
    assert uc[GOOD]["intraday_pnl_snapshot"]["date"] == today
    assert uc[GOOD]["intraday_pnl_snapshot"]["est_rate"] == 0.8
    assert "intraday_pnl_snapshot" not in uc.get(NAMELESS, {}), "没有模型估值的基金不写盘中快照"
    # ★ 「真的写了一次」的硬证据:预置孤儿被这次成功写入按有效 code 剪掉了
    assert ORPHAN not in uc, "孤儿还在 = 这一轮根本没落盘(可能被 stale_state_skip 吞了)"

    stats = _monitor_stats()
    assert stats["reasons"][guard.REASON_STALE_STATE]["total"] == 0
    assert stats["reasons"][guard.REASON_TOKEN_ERROR]["total"] == 0
    assert stats["consecutive_failures"] == 0
    assert stats["last_success_ts"] is not None


def test_repeated_rounds_never_starve_on_stable_dirt(store):
    """稳态回归:同一份脏数据连跑三轮(首页 5s 一刷)轮轮都得写进去,不能越跑越饿。"""
    for _ in range(3):
        cache_state.MONITOR_RESULT_CACHE.clear()   # 绕开 5s 结果缓存,强制真跑
        ms.get_monitor_result(store=store)
    assert _monitor_stats()["reasons"][guard.REASON_STALE_STATE]["total"] == 0
    assert store.load_user_cache()[GOOD]["intraday_pnl_snapshot"]["est_rate"] == 0.8


# ── 3. 共享 cache 不被兜底名污染(对照组:正常名照常写)───────────────────

def test_shared_cache_gets_no_fallback_strategy_for_nameless_fund(store, env):
    ms.get_monitor_result(store=store)
    disk = _disk_cache(env)

    # ★ 缺名那只:落盘的 entry 里不许有 strategy / strategy_ts
    assert "strategy" not in disk[NAMELESS]
    assert "strategy_ts" not in disk[NAMELESS]
    # 也不许以任何形式在该 code 下留下宽基兜底锚的痕迹
    assert "sh000300" not in json.dumps(disk[NAMELESS], ensure_ascii=False)
    # 对照组:同一轮里 name 正常的那只**必须**照常写策略(证明这是定点跳过,不是整体失灵)。
    # 「易方达蓝筹精选」不含任何行业关键字 → anchor_catalog 落 BASIC/sh000300/default,
    # 这正是缺名那只被拦下不许写的那个值 —— 同一个值,一个该写、一个不该写。
    assert disk[GOOD]["strategy"] == {
        "algo_id": "BASIC", "anchor": "sh000300", "desc": "沪深300拟合",
        "anchor_source": "default",
    }
    assert disk[GOOD]["strategy_ts"] > 0


def test_name_fix_lets_the_strategy_be_derived_next_round(store, env):
    """从未写入 → `existing is None` 仍成立 → 用户把 name 补上后下一轮正常推导,无需迁移逻辑。"""
    ms.get_monitor_result(store=store)
    assert "strategy" not in _disk_cache(env)[NAMELESS]

    with store.lock:
        fresh = store.load_funds()
        fresh[3]["name"] = "华夏创业板成长ETF联接A"
        store.save_funds(fresh)
    cache_state.MONITOR_RESULT_CACHE.clear()
    ms.get_monitor_result(store=store)

    strat = _disk_cache(env)[NAMELESS]["strategy"]
    assert strat["anchor"] == "sz399006", "真名推得出创业板锚,兜底名推不出 —— 这正是要保住的能力"
    assert strat["anchor_source"] == "keyword"


# ── prefetch(第二条 writer)同路径回归 ────────────────────────────────────

def test_prefetch_path_writes_buy_ljjz_for_both_rows(store):
    """真实 `build_funds_payload` 链路:锁外抓取 → 锁内 merge → 守门落 user_cache。"""
    payload = ms.get_funds_payload(store=store)

    assert [f["code"] for f in payload["funds"]] == VIEW_CODES
    # 兜底名只用于展示,内部标记不许出门(`normalize_fund` 的 `{**item}` 会带出去)
    assert [f["name"] for f in payload["funds"]] == [GOOD_NAME, NAMELESS]
    assert all(NAME_REPAIRED_FLAG not in f for f in payload["funds"])
    # 金额同样一分不少
    for f in payload["funds"]:
        assert f["market_val"] == SHARES[f["code"]] * NAVS[f["code"]]

    uc = store.load_user_cache()
    for code in VIEW_CODES:
        assert uc[code]["buy_ljjz_map"][BUY_DATE]["ljjz"] == "9.99"
    stats = guard.stats_snapshot("alice")[guard.WRITER_PREFETCH]
    assert stats["reasons"][guard.REASON_STALE_STATE]["total"] == 0
    assert stats["last_success_ts"] is not None


# ── 4. 原始行扫描报告如实,且与业务视图对账得上 ───────────────────────────

def test_scan_report_counts_dirty_rows_and_reconciles_with_business_view(store):
    invalid = scan_fund_list(store.load_funds())

    assert invalid["total"] == 3
    assert invalid["indices"] == [0, 2, 3]          # funds.json 原始位置

    # ★ 对账(比死记常数强):dropped 必须等于「业务视图里少掉的行数」,
    #   repaired 必须等于「视图里名字是兜底值的行数」—— 两侧口径任一漂移都会红
    raw = store.load_funds()
    view = ms._load_fund_list(store)
    assert invalid["dropped"] == len(raw) - len(view)
    assert invalid["repaired"] == sum(1 for f in view if is_name_repaired(f))
    assert (invalid["dropped"], invalid["repaired"]) == (2, 1)


# ── 全程不写盘:脏行一条都不许被静默删掉 ──────────────────────────────────

def test_full_round_never_rewrites_funds_json(store):
    """跑完 monitor + prefetch 两条链后 funds.json **逐字节**未变。"""
    before = store.funds_file.read_bytes()

    ms.get_monitor_result(store=store)
    cache_state.READ_CACHE.clear()
    cache_state.MONITOR_RESULT_CACHE.clear()
    ms.get_funds_payload(store=store)

    assert store.funds_file.read_bytes() == before, \
        "净化视图被写回磁盘 —— 脏行被静默删除 = 数据丢失,比 500 更糟"
    assert scan_fund_list(store.load_funds())["total"] == 3


# ── 结算链(写入链)遇脏行 ────────────────────────────────────────────────
#
# v1.9.23 codex R1 自审发现:_try_settle_pending 在 funds 锁内 store.load_funds()
# 拿的是磁盘**原始**视图(结算是写入链,不能走净化视图 —— 保存时必须原样写回脏行),
# 该列表进 _settle_pending_sells 的同步循环时遇非 dict 行直接 AttributeError。
# 平时 has_pending 为 False 会提前 return,所以只有「脏行 + 该用户有 pending」
# 才踩得到,既有用例全部漏掉。
#
# ★★ v1.9.23 codex R3 #5(本节旧版是**假通过**,已重写)★★
#
# 旧版所有 settle 用例**一次都没真正结算过**,两个原因叠在一起:
#
#   1. cache 里 actual.date 是「今天」、base_date 为空,而 sell/buy date 在半年前 →
#      `_resolve_settle_nav` 三档只剩「锁外预取的精确结算日净值」这一档,而 `no_network`
#      把 `_prefetch_settle_navs` 拍死成 `{}` → 每条 pending 都停在「结算暂缓、保留待重试」。
#   2. 买入 fixture 的字段名写成 `amount`,而引擎硬读的是 `pb["buy_amount"]`(见
#      `core/engine/monitor.py::_settle_pending_buys`)→ 每轮 `KeyError: 'buy_amount'`
#      被 except 吞成 retry_count+1。
#
# 于是「只断言不抛」「只断言 last_error 里不出现 name」「断言磁盘没变」这类用例统统恒真:
# KeyError 消息里本来就没有 "name";没结算就不写盘,磁盘当然没变。
#
# 重写口径:
#   - 需要「真结算」的用例显式 `_stub_settle_navs(...)` 给出精确净值,断言**最终状态**
#     (pending 清空 / history 增行 / shares & cost 精确数值 / 消息里的展示名 / 脏行仍在盘上);
#   - 需要「暂缓」语义的用例(剩余在途计数)保留 `{}`,但补断言「暂缓 ≠ 出错」
#     —— 条目上不许出现 retry_count / last_error,让它也是个确定状态而非含糊通过。
#     ★ 正是这条断言把上面第 2 条 fixture bug 钉死:字段名再写错就会红。

_SELL_DATE = "2026-01-06"   # 晚于 BUY_DATE、早于 cache 里 actual.date(今天)
_SETTLE_DAY = _SELL_DATE.replace("-", "")
# 结算净值:与 NAVS 里的官净刻意不同,断言里出现 2.5 就证明走的是「精确结算日净值」这一档,
# 不是碰巧拿了 act["nav"] 或 act["base_nav"]。
_SETTLE_NAV = Decimal("2.5000")


def _stub_settle_navs(monkeypatch, *codes, nav=_SETTLE_NAV):
    """让 `_prefetch_settle_navs` 精确返回这些 (code, 结算日) 的净值 → 结算**必然发生**。

    覆盖 `no_network` 里那份返回 `{}` 的桩(同一个 function-scoped monkeypatch 实例,
    退出时按逆序还原)。签名与真实实现一致 `(fund_list, cache)`。
    """
    table = {(code, _SETTLE_DAY): nav for code in codes}
    monkeypatch.setattr(ms.monitor_engine, "_prefetch_settle_navs",
                        lambda fund_list, cache: dict(table))
    return table


def _pending_sell(**over):
    """production 形状的待结算卖出(对齐 `web.fund_ops.sell_fund` 的 pending_entry)。

    `sell_date` / `sell_shares` / `old_cost` 是 `_settle_pending_sells` 硬读的必需字段;
    `fee_rate` / `is_clear` 有缺省兜底但真实数据一定带,fixture 一并给全,免得测出来的
    是「缺字段兜底」而不是真实路径。
    """
    row = {"sell_date": _SELL_DATE, "sell_shares": "10", "old_shares": "100",
           "old_cost": "1.5000", "fee_rate": "0", "is_clear": False,
           "submitted_at": f"{_SELL_DATE}T15:10:00+08:00"}
    row.update(over)
    return row


def _pending_buy(**over):
    """production 形状的待结算买入(对齐 `web.fund_ops._enqueue_pending_buy` 的 entry)。

    ★ 字段名以引擎硬读为准:`buy_amount`,**不是** `amount`(旧 fixture 的 bug,见本节顶部)。
    """
    row = {"buy_date": _SELL_DATE, "buy_amount": "100", "fee_rate": "0",
           "retry_count": 0, "last_error": None,
           "submitted_at": f"{_SELL_DATE}T15:10:00+08:00"}
    row.update(over)
    return row


def _is(row, code):
    return isinstance(row, dict) and row.get("code") == code


def _with(row, field, value):
    return {**row, field: value}


def _row(fund_list, code):
    return next(r for r in fund_list if _is(r, code))


def _hist(row, htype):
    return [h for h in (row.get("history") or []) if h.get("type") == htype]


def _untouched_by_settlement(entry) -> bool:
    """该 pending 条目没被结算流程碰过:没有失败重试计数,也没有 last_error。"""
    return not int(entry.get("retry_count") or 0) and not entry.get("last_error")


# 结算后的 history 行:逐字段精确对账(份额/净值/盈亏/费率一个都不许漂)。
# sell:10 份 × 2.5 × (1-0) − 10 × 1.5(old_cost)= 25 − 15 = +10.00
_SETTLED_SELL_HIST = {"type": "sell", "date": _SELL_DATE, "shares": Decimal("10"),
                      "nav": Decimal("2.5000"), "pnl": Decimal("10.00"),
                      "fee_rate": Decimal("0")}
# buy:net = 100 / (1+0) = 100;shares = 100 / 2.5 = 40.00;src 标记延迟结算
_SETTLED_BUY_HIST = {"type": "buy", "cost_seq": 1, "date": _SELL_DATE, "shares": Decimal("40.00"),
                     "nav": Decimal("2.5000"), "fee_rate": Decimal("0"), "src": "pending"}


def _funds_with_pending():
    """在同一份脏数据上给 GOOD 挂一笔待结算卖出。"""
    return [_with(item, "pending_sells", [_pending_sell()]) if _is(item, GOOD) else item
            for item in DIRTY_FUNDS]


@pytest.fixture
def store_pending(store):
    with store.lock:
        store.save_funds(_funds_with_pending())
    return store


def _save(store, rows):
    with store.lock:
        store.save_funds(rows)


def _settle(store):
    return ms.monitor_engine._try_settle_pending(
        store.load_funds(), config.load_cache(), store=store)


def test_settle_survives_dirty_rows(store_pending, monkeypatch):
    """结算链遇「非 dict + 缺 code」脏行不再抛 AttributeError,且干净行**真的结算完**。

    「不抛」只是及格线:必须同时坐实结算走到底(pending 清空 + history 落账 + 金额精确),
    否则一个「什么都没做」的实现也能让本用例通过。
    """
    _stub_settle_navs(monkeypatch, GOOD)

    # 改动前这里抛 AttributeError: 'str' object has no attribute 'get'
    msgs = _settle(store_pending)

    assert len(msgs) == 1 and f"{GOOD_NAME} 减仓已结算" in msgs[0]
    assert "净值 2.5000" in msgs[0] and "盈亏 +10.00" in msgs[0]
    good = _row(store_pending.load_funds(), GOOD)
    assert "pending_sells" not in good, "pending 没被清掉 = 没真结算,只是暂缓/重试"
    assert "failed_pending" not in good
    assert _hist(good, "sell") == [_SETTLED_SELL_HIST]
    # 卖出结算**不动 shares**(份额在 sell_fund 下单当时已扣),非全清也不动 cost
    assert good["shares"] == Decimal("100")
    assert good["cost"] == Decimal("1.5000")


def test_settle_never_drops_dirty_rows_from_disk(store_pending, monkeypatch):
    """结算落盘走的仍是完整原件 —— 脏行一条都不许被顺手抹掉。

    ★ 必须先让结算**真的发生**(即真有 save_funds 那一次写盘),否则「脏行还在」是因为
    压根没写过盘,断言恒真 —— 这正是本用例旧版的假通过点。
    """
    _stub_settle_navs(monkeypatch, GOOD)

    _settle(store_pending)

    on_disk = store_pending.load_funds()
    assert "pending_sells" not in _row(on_disk, GOOD), \
        "结算没发生 → 没写过盘 → 下面「脏行没被删」的断言不成立"
    # 脏行:还在、还在**原位**、内容一字未改(load 只做金额域 Decimal 化)
    assert on_disk[0] == "我是脏数据", "非 dict 脏行被结算流程静默删除"
    assert on_disk[2] == {"name": "缺 code 的行", "shares": Decimal("10"),
                          "cost": Decimal("1.0")}, "缺 code 的脏行被结算流程静默删除/改写"
    assert scan_fund_list(on_disk)["total"] == 3


def test_settle_still_syncs_the_clean_row(store_pending, monkeypatch):
    """跳过脏行不能误伤正常行:GOOD 的结算结果同步回**内存** item,不只是磁盘。"""
    _stub_settle_navs(monkeypatch, GOOD)
    fund_list = store_pending.load_funds()

    ms.monitor_engine._try_settle_pending(fund_list, config.load_cache(), store=store_pending)

    good = _row(fund_list, GOOD)
    on_disk_good = _row(store_pending.load_funds(), GOOD)
    # 先坐实结算真的发生(否则「两边一致」在「两边都没动过」时同样成立 = 假通过)
    assert "pending_sells" not in on_disk_good
    assert "pending_sells" not in good, "内存 item 仍挂着已结算的 pending → 同步循环没生效"
    assert _hist(good, "sell") == [_SETTLED_SELL_HIST]
    assert good["history"] == on_disk_good["history"]
    assert (good["shares"], good["cost"]) == (on_disk_good["shares"], on_disk_good["cost"])


def _remaining_pending(store):
    """磁盘上合法行剩余的 active 在途笔数(卖出含 legacy 单值 + 买入);脏行不计。"""
    return sum(
        len(fund_sanitizer.pending_sell_rows(item)) + len(fund_sanitizer.pending_buy_rows(item))
        for item in fund_sanitizer.addressable_rows(store.load_funds())
    )


def test_settle_defers_without_nav_and_skips_dirty_rows(store_pending):
    """结算链遇脏行不抛;拿不到精确净值时只「暂缓」,剩余在途只数合法行。

    这条**刻意不给**精确净值(`no_network` 的 `{}`)→ GOOD 那笔走「结算暂缓、保留待重试」。
    「暂缓」是个确定状态,不是「随便什么结果都行」:补断言条目上没有 retry_count /
    last_error,把「暂缓」和「出错重试」区分开。
    """
    msgs = _settle(store_pending)

    assert msgs == []
    # 只数合法行:GOOD 那笔仍挂着,非 dict 与缺 code 的脏行不计数也不参与 item.get()。
    assert _remaining_pending(store_pending) == 1
    entry = _row(store_pending.load_funds(), GOOD)["pending_sells"][0]
    assert _untouched_by_settlement(entry), f"暂缓被当成结算失败在累计重试: {entry}"


def test_settle_really_settles_when_nav_available(store_pending, monkeypatch):
    """净值到位时必须真结算:结算消息出现、剩余在途归零。

    与上一条互为对照 —— 上一条锁「暂缓」分支,这一条锁「结算成功」分支,两条合起来
    才说明剩余计数数的是真实剩余,而不是恒等于入队数。
    """
    _stub_settle_navs(monkeypatch, GOOD)

    msgs = _settle(store_pending)

    assert len(msgs) == 1
    assert f"{GOOD_NAME} 减仓已结算" in msgs[0]
    assert _remaining_pending(store_pending) == 0
    good = _row(store_pending.load_funds(), GOOD)
    assert "pending_sells" not in good
    assert [h["type"] for h in good["history"]] == ["buy", "sell"]
    assert scan_fund_list(store_pending.load_funds())["total"] == 3


# ── codex R2:脏行**自身**带 pending ──────────────────────────────────────
#
# 上面那批只把 pending 挂在正常的 GOOD 行,所以只证明了「脏行共存时正常行不崩」,
# 没验证「脏行自己带 pending」。codex 第二轮实测出三种漏网:
#   缺 code + pending      → KeyError 'code'(硬读在 try **外**,直接打挂)
#   list code + pending    → TypeError unhashable(进 exact_navs 的 key)
#   缺 name + 合法 pending → 被 try 内的 except 吞成 retry_count+1 +
#                            last_error="KeyError: 'name'",累计到 MAX_RETRY 后
#                            把本可正常结算的交易错误归档 —— 比 500 更危险
# 判据统一收口到 core.fund_sanitizer.addressable_rows(不再是 isinstance(dict) 近似)。


@pytest.mark.parametrize("bad_code", [None, ["不可哈希"], {"k": "v"}, "", 12345])
@pytest.mark.parametrize("field", ["pending_sells", "pending_buys"])
def test_settle_survives_pending_on_bad_code_row(store, monkeypatch, bad_code, field):
    """code 缺失 / 非字符串 / 不可哈希的行自己带 pending,不许打挂结算链。

    ★ 干净行必须**同时**挂一笔:脏行被 addressable_rows 滤掉后 has_pending 会是 False、
    结算体直接早退 —— 只放脏行的话本用例退化成「什么都没跑也叫通过」(旧版如此)。
    """
    pend = [_pending_sell()] if field == "pending_sells" else [_pending_buy()]
    bad_row = {"shares": "10", "cost": "1.0", field: [dict(pend[0])]}
    if bad_code is not None:
        bad_row["code"] = bad_code
    _save(store, [_with(r, field, pend) if _is(r, GOOD) else r for r in DIRTY_FUNDS] + [bad_row])
    _stub_settle_navs(monkeypatch, GOOD)

    _settle(store)   # 改动前:KeyError 'code' / TypeError unhashable

    on_disk = store.load_funds()
    assert field not in _row(on_disk, GOOD), \
        "干净行没真正结算 → 证明不了脏行「没有打断结算链」"
    # 脏行:没被结算、没被归档、也没被删 —— 原样躺在盘上等人工修
    bad = on_disk[-1]
    assert len(bad[field]) == 1 and _untouched_by_settlement(bad[field][0])
    assert "failed_pending" not in bad and "failed_pending_buys" not in bad
    assert "history" not in bad, "拿不出可用 code 的行不该被落账"
    assert scan_fund_list(on_disk)["total"] == 4


def test_prefetch_is_never_handed_dirty_rows(store, monkeypatch):
    """锁外预取拿到的必须是**已过判据**的子列表,不是磁盘原始视图。

    `_prefetch_settle_navs` 真实实现里 `cache.get(code, {})` / `need.setdefault((code, sd))`
    对不可哈希的 code 直接 TypeError,而它在 `_try_settle_pending` **进锁之前**、任何 try 之外
    —— 判据一旦退回 `isinstance(dict)` 近似,整轮结算在预取阶段就崩,连锁都进不去。
    本文件其余用例都把预取整个拍死了,照不到这一段,故单列一条 spy 用例盯调用点契约。
    """
    _save(store, [_with(r, "pending_sells", [_pending_sell()]) if _is(r, GOOD) else r
                  for r in DIRTY_FUNDS] + [
        {"code": ["不可哈希"], "shares": "1", "cost": "1", "pending_sells": [_pending_sell()]}])
    handed = []
    monkeypatch.setattr(ms.monitor_engine, "_prefetch_settle_navs",
                        lambda fund_list, cache: (handed.append(list(fund_list)), {})[1])

    _settle(store)

    assert handed, "预取根本没被调用 —— has_pending 早退了,这条用例证明不了任何事"
    assert [r.get("code") for r in handed[0]] == [GOOD, NAMELESS], \
        "脏行漏进了锁外预取:真实实现会在 cache.get(unhashable) 处打挂整轮结算"
    assert all(fund_sanitizer.classify_fund_row(r) not in fund_sanitizer.DROP_REASONS
               for r in handed[0])


@pytest.mark.parametrize("field", ["pending_sells", "pending_buys"])
@pytest.mark.parametrize("bad_container", [7, {"2026-01-06": "卖了"}, "pending"])
def test_settle_fail_closed_on_non_list_pending_container(store, monkeypatch, field,
                                                          bad_container):
    """☠ 子容器不是 list:该队列**跳过结算 + 字段原样保留 + 不归档**,且不牵连别的基金。

    行级 sanitizer 只管到 dict + code/name,管不到 `pending_*` 的容器类型。两种旧写法都错:
      容器是 int → `for ps in 7` TypeError,而这个 for 在 try **之外** → 打挂整轮结算;
      容器是 dict → 迭代出的是 **key 字符串** → 逐个当「非 dict 条目」归档进 failed_pending
                     → remaining 为空 → `item.pop("pending_sells")` **删掉整个字段**,
                     用户真实的待结算数据一轮就没了,还写盘落地、不可逆。
    fail-closed 口径见 core/fund_sanitizer 模块 docstring ☠ 段;容器判定见
    `core.funds_schema.scan_container_fields`(测试见 tests/test_fund_sanitizer_containers.py)。
    """
    rows = []
    for item in DIRTY_FUNDS:
        if _is(item, GOOD):
            item = _with(item, field,
                         [_pending_sell() if field == "pending_sells" else _pending_buy()])
        elif _is(item, NAMELESS):
            item = _with(item, field, bad_container)
        rows.append(item)
    _save(store, rows)
    _stub_settle_navs(monkeypatch, GOOD, NAMELESS)

    _settle(store)

    on_disk = store.load_funds()
    assert field not in _row(on_disk, GOOD), \
        "一只基金的脏容器牵连了别的基金 —— fail-closed 变成了 fail-all"
    nameless = _row(on_disk, NAMELESS)
    assert nameless[field] == bad_container, \
        "☠ 脏容器被改写/删除 —— 用户的待结算数据不可逆地没了,比 500 更糟"
    assert "failed_pending" not in nameless and "failed_pending_buys" not in nameless, \
        "容器非法时绝不能猜用户本意去归档它的内容"
    assert len(nameless["history"]) == 1, "跳过结算的基金不该落账"


def test_nameless_row_really_settles_pending_sell(store, monkeypatch):
    """★ 最危险的一种:缺 name 的合法行必须照常**结算完**,不能被当成失败累计重试。

    展示名兜底成 code 即可 —— name 只影响日志/消息文案,不该阻断交易结算。
    旧版只断言「last_error 里不出现 name」,而当时那条路径压根没结算(暂缓),恒真。
    """
    _save(store, [_with(r, "pending_sells", [_pending_sell()]) if _is(r, NAMELESS) else r
                  for r in DIRTY_FUNDS])
    _stub_settle_navs(monkeypatch, NAMELESS)

    msgs = _settle(store)

    row = _row(store.load_funds(), NAMELESS)
    # ① pending 清空,且没有任何重试/归档痕迹
    assert "pending_sells" not in row
    assert "failed_pending" not in row
    # ② history 增一条 sell,逐字段精确(份额 10 / 净值 2.5 / 盈亏 +10.00 / 费率 0)
    assert _hist(row, "sell") == [_SETTLED_SELL_HIST]
    assert len(row["history"]) == 2   # 原有 1 条 buy + 新增 1 条 sell
    # ③ 卖出结算不动 shares(下单时已扣),非全清不动 cost
    assert row["shares"] == Decimal("200")
    assert row["cost"] == Decimal("2.0000")
    # ④ 结算消息里的展示名兜底成 **code**(该行缺 name)
    assert len(msgs) == 1 and f"{NAMELESS} 减仓已结算" in msgs[0]
    assert "None" not in msgs[0], "展示名兜底成了 None"
    # ⑤ 脏行仍在盘上(结算写盘走完整原件)
    assert scan_fund_list(store.load_funds())["total"] == 3


def test_nameless_row_really_settles_pending_buy(store, monkeypatch):
    """买入侧同上。★ 这条路径旧版**从未跑通过** —— fixture 把 buy_amount 写成 amount,
    每轮 `KeyError: 'buy_amount'` 被 except 吞成 retry,而断言只看「错误里没有 name」。
    """
    _save(store, [_with(r, "pending_buys", [_pending_buy()]) if _is(r, NAMELESS) else r
                  for r in DIRTY_FUNDS])
    _stub_settle_navs(monkeypatch, NAMELESS)

    msgs = _settle(store)

    row = _row(store.load_funds(), NAMELESS)
    assert "pending_buys" not in row
    assert "failed_pending_buys" not in row
    # 净额 100 / 净值 2.5 → 份额 +40.00;加权成本 (200×2.0000 + 40×2.5000) / 240 = 2.0833
    assert _hist(row, "buy") == [
        {"type": "buy", "date": BUY_DATE, "shares": Decimal("200"), "nav": Decimal("2.0000")},
        _SETTLED_BUY_HIST,
    ]
    assert row["shares"] == Decimal("240.00")
    assert row["cost"] == Decimal("2.0833")
    assert len(msgs) == 1 and f"{NAMELESS} 加仓已结算" in msgs[0]
    assert "+40.00" in msgs[0]   # 份额数字与「份额」二字之间夹着 rich 的 [cyan] 标记
    assert "None" not in msgs[0], "展示名兜底成了 None"
    assert scan_fund_list(store.load_funds())["total"] == 3


def test_guard_survives_unhashable_code_on_disk(store):
    """守门算 valid_codes 时遇不可哈希的 code 不许抛(该行在 try 之外)。"""
    _save(store, [*DIRTY_FUNDS, {"code": ["不可哈希"], "shares": "1", "cost": "1"}])

    # 改动前:TypeError: unhashable type: 'list',直接打挂 monitor
    ms.get_monitor_result(store=store)

    stats = _monitor_stats()["reasons"]
    assert stats[guard.REASON_TOKEN_ERROR]["total"] == 0
    assert stats[guard.REASON_WRITE_ERROR]["total"] == 0
    # 不可哈希的行进不了 valid_codes,也不该让正常行的 user_cache 写入被牵连
    assert store.load_user_cache()[GOOD]["intraday_pnl_snapshot"]


def test_settle_defers_pending_buys_too(store):
    """买入待结算(v1.8.5 起)与卖出同轮暂缓,剩余计数两侧都要数到。

    刻意不给精确净值 → 两笔都停在「暂缓」,是个确定状态。★ 末尾那条
    `_untouched_by_settlement` 同时钉死买入 fixture 的字段名:少了引擎硬读的
    `buy_amount`,这笔就会走 except 写上 retry_count/last_error,当场变红
    (旧 fixture 写成 `amount`,红的正是它)。
    """
    _save(store, [{**r, "pending_sells": [_pending_sell()], "pending_buys": [_pending_buy()]}
                  if _is(r, GOOD) else r for r in DIRTY_FUNDS])

    msgs = _settle(store)

    assert msgs == []
    assert _remaining_pending(store) == 2, "买入待结算被漏数"
    good = _row(store.load_funds(), GOOD)
    for entry in (*good["pending_sells"], *good["pending_buys"]):
        assert _untouched_by_settlement(entry), f"暂缓被当成结算失败在累计重试: {entry}"


def test_settle_settles_sell_and_buy_together(store, monkeypatch):
    """净值到位时 sell + buy 两条队列同轮结算完,剩余归零、金额两侧都落账。"""
    _save(store, [{**r, "pending_sells": [_pending_sell()], "pending_buys": [_pending_buy()]}
                  if _is(r, GOOD) else r for r in DIRTY_FUNDS])
    _stub_settle_navs(monkeypatch, GOOD)

    msgs = _settle(store)

    assert len(msgs) == 2
    assert _remaining_pending(store) == 0
    good = _row(store.load_funds(), GOOD)
    assert "pending_sells" not in good and "pending_buys" not in good
    assert _hist(good, "sell") == [_SETTLED_SELL_HIST]
    # 买入落账:100 份 + 40.00 份 = 140.00;成本 (100×1.5000 + 40×2.5000) / 140 = 1.7857
    assert _hist(good, "buy")[-1] == _SETTLED_BUY_HIST
    assert good["shares"] == Decimal("140.00")
    assert good["cost"] == Decimal("1.7857")
