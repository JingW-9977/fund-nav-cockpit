'v1.9.23 R5 codex 第三轮:**写入链**遇脏 funds.json 的端到端回归(CRUD + 定投 cron)。'
import json
import sys
from datetime import date
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import scripts.dca_reconcile as dca
from core import config
from core import fund_sanitizer
from core.user_store import UserStore
from web import cache_state
from web.decimal_utils import D
from web.fund_ops import get_fund_index, get_fund_or_404
from web.schemas import FundUpdatePayload
from web.services import fund_service
from web.services.api_service import funds_revision_of
from web.services import snapshot_service as snap

TARGET = "005827"      # 正常行,排在所有脏行**之后**
NAMELESS = "007474"    # 缺 name 但 code 可用 → 必须照常定位(红线:缺 name 只兜底不跳过)

# 原始下标 0~3 全是脏行,故意排在目标之前:任何「过滤后再取下标」的写法都会在这里错位。
DIRTY_HEAD = [
    "我是脏数据",                                # 0 非 dict
    {"name": "缺 code 的行"},                    # 1 缺 code
    {"code": ["不可哈希"], "name": "code 是 list"},  # 2 code 非 str(旧写法进 set/dict 会 unhashable)
    {"code": "   ", "name": "code 全空白"},       # 3 code strip 后为空
]
# 脏行里不放金额字段:load→save 会把金额域 Decimal 化再写成定点字符串,
# 那样就没法用「逐字段相等」断言脏行原样保留了(测试要断的是行没丢、内容没被程序改)。


def _rows():
    """DIRTY_HEAD(0~3)+ TARGET(4)+ NAMELESS(5)。每次新建,避免用例间共享可变对象。"""
    return [
        *[r if isinstance(r, str) else dict(r) for r in DIRTY_HEAD],
        {"code": TARGET, "name": "易方达蓝筹精选", "shares": "100", "cost": "1.5000",
         "total_cost": "150.00",
         "created": "2026-01-05"},
        {"code": NAMELESS, "shares": "200", "cost": "2.0000", "total_cost": "400.00",
         "created": "2026-01-05"},
    ]


def _raw_rows(store):
    """直接读磁盘 JSON(不经 load_funds 的 Decimal 化),用于「脏行原样保留」断言。"""
    return json.loads(store.funds_file.read_text(encoding="utf-8"))["funds"]


def _assert_dirty_head_intact(rows):
    """0~3 四条脏行必须还在、还在原位、内容一字未改。"""
    assert rows[:4] == DIRTY_HEAD, "脏行被写入链改动或删除 —— 静默数据丢失比 500 更糟"


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "FUNDS_FILE", tmp_path / "funds.json")
    monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "quant_engine_cache.json")
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    real_save_funds = UserStore.save_funds

    def save_current_schema(store, rows):
        """本文件构造的是 1.1 测试夹具；给可定位行补齐总成本真源。"""
        if isinstance(rows, config.FundList):
            return real_save_funds(store, rows)
        hydrated = []
        for raw in rows:
            if not isinstance(raw, dict):
                hydrated.append(raw)
                continue
            item = dict(raw)
            code = item.get("code")
            if isinstance(code, str) and code.strip() and "total_cost" not in item:
                item["total_cost"] = D(item.get("shares")) * D(item.get("cost"))
            hydrated.append(item)
        return real_save_funds(store, hydrated)

    monkeypatch.setattr(UserStore, "save_funds", save_current_schema)

    def _reset():
        cache_state.READ_CACHE.clear()
        cache_state.MONITOR_RESULT_CACHE.clear()
        snap._LAST_SNAP_DATE.clear()
        fund_sanitizer.reset_warn_state()

    _reset()
    yield tmp_path
    _reset()


@pytest.fixture
def store(env):
    s = UserStore("alice")
    s.ensure_dirs()
    with s.lock:
        s.save_funds(_rows())
    return s


# ════════════════════════════════════════════════════════════════════════════
# 1. get_fund_index:原下标语义
# ════════════════════════════════════════════════════════════════════════════

class TestGetFundIndex:
    def test_returns_original_index_when_dirty_rows_come_first(self):
        """★ 核心:返回的必须是**原列表**下标 4,不是「过滤掉 4 条脏行后」的 0。"""
        rows = _rows()
        idx = get_fund_index(rows, TARGET)   # 旧实现:TypeError(string indices must be integers)
        assert idx == 4
        assert rows[idx]["code"] == TARGET, "下标错位 = 删/改到别的行"

    def test_nameless_row_is_still_addressable(self):
        """缺 name 只是展示问题,不能让用户连改名 / 删除这只基金都做不到。"""
        rows = _rows()
        assert get_fund_index(rows, NAMELESS) == 5

    def test_dirty_rows_are_never_matched(self):
        rows = _rows()
        assert get_fund_index(rows, "999999") is None
        assert get_fund_index(rows, "   ") is None, "空白 code 的脏行不该被当成可定位的基金"
        assert get_fund_index(rows, None) is None

    def test_whitespace_padded_code_is_reachable(self):
        """★ v1.9.23 codex R8-P1#4:`" 005827 "` 曾是「addressable 但 CRUD 够不着」的幽灵行。

        入参侧 `_normalize_code` 早就 strip 了,盘上那侧不 strip 就永远对不上 ——
        金额照常进合计、界面却改不动也删不掉,而重复检查还看不出它跟 `"005827"` 是同一只。
        """
        rows = [*DIRTY_HEAD, {"code": " 005827 ", "name": "带空白", "shares": "1", "cost": "1"}]
        assert get_fund_index(rows, TARGET) == 4
        assert get_fund_or_404(rows, TARGET)[0] == 4

    def test_degenerate_inputs_do_not_raise(self):
        assert get_fund_index([], TARGET) is None
        assert get_fund_index(None, TARGET) is None
        assert get_fund_index(["脏", 42, None], TARGET) is None

    def test_get_fund_or_404_returns_matching_index_and_item(self):
        rows = _rows()
        idx, item = get_fund_or_404(rows, TARGET)
        assert (idx, item) == (4, rows[4])
        with pytest.raises(HTTPException) as e:
            get_fund_or_404(rows, "999999")
        assert e.value.status_code == 404


# ════════════════════════════════════════════════════════════════════════════
# 2. CRUD 写入链:能操作目标行,且脏行一条不少
# ════════════════════════════════════════════════════════════════════════════

class TestCrudWithDirtyRows:
    def test_delete_removes_only_the_target(self, store):
        fund_service.delete_fund_entry(TARGET, store=store)

        rows = _raw_rows(store)
        _assert_dirty_head_intact(rows)
        assert len(rows) == 5, "只该少掉目标那一行"
        assert not any(isinstance(r, dict) and r.get("code") == TARGET for r in rows)
        assert any(isinstance(r, dict) and r.get("code") == NAMELESS for r in rows), \
            "删 TARGET 顺手把别的行也带走了"

    def test_update_mutates_only_the_target(self, store):
        fund_service.update_fund_entry(TARGET, FundUpdatePayload(shares="50", cost="1.1"),
                                       store=store)

        rows = _raw_rows(store)
        _assert_dirty_head_intact(rows)
        assert len(rows) == 6
        assert D(rows[4]["shares"]) == D("50")
        assert D(rows[4]["cost"]) == D("1.1")

    def test_update_works_on_the_nameless_row(self, store):
        """缺 name 的行照样能改元信息(它在 addressable 集合里,不是被跳过的脏行)。"""
        resp = fund_service.update_fund_entry(NAMELESS, FundUpdatePayload(group="核心仓"),
                                              store=store)

        rows = _raw_rows(store)
        _assert_dirty_head_intact(rows)
        assert rows[5]["group"] == "核心仓"
        # ★ R11-P1#1:响应契约 —— normalize_fund 的 `{**item}` 在缺名行上曾直接缺必填
        # name 字段(前端 FundInfo.name: string 当场破),现在兜底成 code。
        assert resp["fund"]["name"] == NAMELESS

    def test_update_with_blank_name_keeps_nameless_row_intact(self, store):
        """★ R11-P1#1:`name=""` 语义 = 保持不变。旧写法 `strip() or item["name"]` 在缺名行
        上兜底分支就 KeyError → 500,且同请求携带的其它字段修改一并丢失。"""
        resp = fund_service.update_fund_entry(
            NAMELESS, FundUpdatePayload(name="   ", group="观察仓"), store=store)

        rows = _raw_rows(store)
        _assert_dirty_head_intact(rows)
        assert "name" not in rows[5], "空白 name 不该给缺名行编造出一个名字"
        assert rows[5]["group"] == "观察仓", "同请求的其它字段修改不能因 name 兜底崩溃而丢失"
        assert resp["fund"]["name"] == NAMELESS

    def test_delete_works_on_the_nameless_row(self, store):
        """★ R11-P1#1 最坏形态回归:delete 曾在 pop→save→清 cache **全部完成后**才裸读
        item['name'] 抛 KeyError —— 磁盘已删、用户收到 500,重试只会 404(成功被报成失败)。"""
        resp = fund_service.delete_fund_entry(NAMELESS, store=store)

        assert resp["ok"] is True
        assert NAMELESS in resp["message"], "缺名行的删除确认消息应落到 code 兜底"
        rows = _raw_rows(store)
        _assert_dirty_head_intact(rows)
        assert len(rows) == 5, "只该少掉缺名那一行"
        assert not any(isinstance(r, dict) and r.get("code") == NAMELESS for r in rows)

    def test_history_of_the_nameless_row(self, store):
        """★ R11-P1#1:交易历史抽屉曾裸读 item["name"] → 缺名行「能定位、一读就 500」。"""
        payload = fund_service.get_fund_history_payload(NAMELESS, store=store)
        assert payload["code"] == NAMELESS
        assert payload["name"] == NAMELESS, "缺名行的展示名应兜底成 code"

    def test_buy_then_sell_keeps_dirty_rows(self, store):
        fund_service.buy_fund_entry(
            TARGET,
            SimpleNamespace(shares="10", nav="1.5", fee_rate="0", date="2026-01-06", amount=None),
            store=store)
        rows = _raw_rows(store)
        _assert_dirty_head_intact(rows)
        assert D(rows[4]["shares"]) == D("110")
        assert [h["type"] for h in rows[4]["history"]] == ["buy"]

        fund_service.sell_fund_entry(
            TARGET,
            SimpleNamespace(all=False, percent=None, shares="10", nav="1.6",
                            date="2026-01-07", redeem_fee_rate="0"),
            store=store)
        rows = _raw_rows(store)
        _assert_dirty_head_intact(rows)
        assert D(rows[4]["shares"]) == D("100")
        assert [h["type"] for h in rows[4]["history"]] == ["buy", "sell"]

    def test_create_duplicate_check_survives_dirty_rows(self, store):
        """加重复基金的预检走 get_fund_index —— 旧实现在这里就 500(而非 400)。"""
        with pytest.raises(HTTPException) as e:
            fund_service.create_fund_entry(
                SimpleNamespace(code=TARGET, name="易方达蓝筹精选", shares="1", cost="1",
                                created="2026-01-05"),
                store=store)
        assert e.value.status_code == 400
        assert _raw_rows(store) == _rows(), "被拒的创建请求不该动磁盘"

    def test_create_inserts_first_and_keeps_dirty_rows(self, store, monkeypatch):
        """v1.12.16 D01:新基金插到原列表最前；隔离行按对象身份核对，整体后移一位仍逐字保留、
        不触发拒存，其余合法行相对顺序不变。"""
        monkeypatch.setattr(fund_service, "GLOBAL_FETCH_POOL", SimpleNamespace(submit=lambda *a: None))
        fund_service.create_fund_entry(
            SimpleNamespace(code="000003", name="新加入", shares="0", cost="0", created="2026-01-05"),
            store=store)
        rows = _raw_rows(store)
        assert rows[0]["code"] == "000003"
        assert rows[1:5] == DIRTY_HEAD, "隔离行被丢弃或改动"
        assert [r["code"] for r in rows[5:]] == [TARGET, NAMELESS]

    def test_create_schedules_anchor_and_disclosure_adaptation(self, store, monkeypatch):
        """v1.16.0:加基金后台除了解析锚,还当场拉官方数据定更新档位;都在资金锁外,失败不影响添加。"""
        submitted = []
        monkeypatch.setattr(fund_service, "GLOBAL_FETCH_POOL",
                            SimpleNamespace(submit=lambda fn, *args: submitted.append((fn.__name__, args[:2]))))
        fund_service.create_fund_entry(
            SimpleNamespace(code="000003", name="新加入", shares="0", cost="0", created="2026-01-05"),
            store=store)
        assert submitted == [("_resolve_anchor_async", ("000003", "新加入")),
                             ("_adapt_disclosure_async", ("000003", "新加入"))]
        called = []
        monkeypatch.setattr(fund_service.disclosure_timing, "adapt_new_fund",
                            lambda code, name, fetcher: called.append((code, name, fetcher is fund_service.FETCHER)))
        fund_service._adapt_disclosure_async("000003", "新加入")
        assert called == [("000003", "新加入", True)]

        def boom(*_args):
            raise RuntimeError("upstream")

        monkeypatch.setattr(fund_service.disclosure_timing, "adapt_new_fund", boom)
        fund_service._adapt_disclosure_async("000003", "新加入")           # 旁路失败只记日志

    def test_detail_of_target_and_nameless(self, store):
        target_fund = fund_service.get_fund_detail(TARGET, store=store)["fund"]
        assert target_fund["code"] == TARGET
        assert target_fund["name"] == "易方达蓝筹精选", "合法行的 name 不许被兜底逻辑改写"
        nameless_fund = fund_service.get_fund_detail(NAMELESS, store=store)["fund"]
        assert nameless_fund["code"] == NAMELESS
        # ★ R11-P1#1:详情响应此前在缺名行上整个缺 name 字段(前端必填契约破)
        assert nameless_fund["name"] == NAMELESS
        with pytest.raises(HTTPException) as e:
            fund_service.get_fund_detail("999999", store=store)
        assert e.value.status_code == 404


# ════════════════════════════════════════════════════════════════════════════
# 3. 定投 cron 写链
# ════════════════════════════════════════════════════════════════════════════

DCA_CODE = "000001"        # 正常定投基金(排在脏行之后)
DIRTY_HIST = "111112"      # history 不是 list → fail-closed 跳过
BAD_DCA = "111113"         # dca 不是 dict → 计划算不出来,逐只隔离
NAV_ROWS = [("2026-05-20", "3.0"), ("2026-05-21", "3.1")]
CURSOR = "2026-05-20"


def _dca_rows():
    return [
        *[r if isinstance(r, str) else dict(r) for r in DIRTY_HEAD],
        {"code": DCA_CODE, "name": "沪深300指数", "shares": "100", "cost": "3.0000",
         "total_cost": "300.00",
         "created": "2024-01-01", "history": [],
         "dca": {"amount": "300", "freq": "daily"}, "dca_last": CURSOR},
        {"code": DIRTY_HIST, "name": "脏 history", "shares": "10", "cost": "1.0000",
         "total_cost": "10.00",
         "created": "2024-01-01", "history": 5,
         "dca": {"amount": "300", "freq": "daily"}, "dca_last": CURSOR},
        {"code": BAD_DCA, "name": "脏 dca", "shares": "10", "cost": "1.0000",
         "total_cost": "10.00",
         "created": "2024-01-01", "history": [], "dca": "daily", "dca_last": CURSOR},
    ]


@pytest.fixture
def dca_store(env, monkeypatch):
    monkeypatch.setattr(dca, "FETCHER", SimpleNamespace(
        get_nav_range=lambda code, start, end: [{"date": d, "dwjz": D(v)} for d, v in NAV_ROWS]))
    s = UserStore("alice")
    s.ensure_dirs()
    with s.lock:
        s.save_funds(_dca_rows())
    return s


def _args(**over):
    a = {"execute": True, "code": None, "user": None}
    a.update(over)
    return SimpleNamespace(**a)


class TestDcaReconcileWithDirtyRows:
    def test_execute_completes_and_books_the_clean_fund(self, dca_store, capsys):
        """旧实现:第 0 行非 dict → AttributeError → 整个用户(及后续用户)的定投停摆。
        v1.15.3:干净的那只照常落账;脏行被跳过属于本轮没做完,返回 1(cron 日志里看得到)。"""
        assert dca._process_user(dca_store, _args()) == 1

        rows = _raw_rows(dca_store)
        _assert_dirty_head_intact(rows)
        assert len(rows) == 7, "脏行被静默删除"

        good = next(r for r in rows if isinstance(r, dict) and r.get("code") == DCA_CODE)
        assert good["dca_last"] == "2026-05-21", "游标未推进 = 这一轮根本没跑到"
        # 期初保护(把现有仓位物化成一笔期初买入)+ 当期定投各一笔
        assert [h.get("src") for h in good["history"]] == ["opening", "dca"]
        assert D(good["shares"]) > D("100")

    def test_dirty_container_row_is_skipped_visibly_and_untouched(self, dca_store, capsys):
        dca._process_user(dca_store, _args())

        rows = _raw_rows(dca_store)
        bad = next(r for r in rows if isinstance(r, dict) and r.get("code") == DIRTY_HIST)
        assert bad["history"] == 5, "程序擅自把脏容器覆盖成了 list"
        assert bad["dca_last"] == CURSOR, "跳过的基金不许推进游标(否则下次永远补不回来)"
        out = capsys.readouterr().out
        assert DIRTY_HIST in out and "跳过本轮" in out, "脏数据被静默跳过 = 查不到定投为什么没记上"

    def test_malformed_dca_row_is_isolated_not_fatal(self, dca_store, capsys):
        dca._process_user(dca_store, _args())

        rows = _raw_rows(dca_store)
        bad = next(r for r in rows if isinstance(r, dict) and r.get("code") == BAD_DCA)
        assert bad["dca"] == "daily"
        assert bad["dca_last"] == CURSOR
        assert BAD_DCA in capsys.readouterr().out

    def test_dry_run_never_writes(self, dca_store):
        before = dca_store.funds_file.read_bytes()
        # Review R1:dry-run 有跳过的脏行同样返回 1(本轮没做完);不写盘不变
        assert dca._process_user(dca_store, _args(execute=False)) == 1
        assert dca_store.funds_file.read_bytes() == before

    def test_dca_buy_uses_per_fund_cmb_fee(self, dca_store, monkeypatch, capsys):

        from core import purchase_fee
        asked = []

        def fee(code, *, fetcher=None):
            asked.append(code)
            return {"fee_rate": D("0.0012"), "source_rate": D("0.012"),
                    "discount": purchase_fee.CMB_PURCHASE_DISCOUNT, "basis": purchase_fee.BASIS_CMB_DISCOUNT}

        monkeypatch.setattr(dca.purchase_fee, "default_buy_fee", fee)
        assert dca._process_user(dca_store, _args(code=DCA_CODE)) == 0
        assert asked == [DCA_CODE]
        good = next(r for r in _raw_rows(dca_store) if isinstance(r, dict) and r.get("code") == DCA_CODE)
        buy = [h for h in good["history"] if h.get("src") == "dca"][0]
        assert buy["fee_rate"] == "0.0012"
        # core.money.subscription_shares:申购费 0.36 → 净额 299.64 / 3.1 = 96.658… → HALF_UP 96.66
        # (按 0.08% 会是 96.70;旧 ROUND_DOWN 公式为 96.65)
        assert buy["shares"] == "96.66"
        # Review R1 P3:定投费率与来源进报告 / cron 日志，可追溯
        assert "申购费率 0.12%(招行一折：原费率 1.2% × 0.1)" in capsys.readouterr().out

    def test_code_filter_still_works(self, dca_store):
        dca._process_user(dca_store, _args(code=DCA_CODE))
        rows = _raw_rows(dca_store)
        _assert_dirty_head_intact(rows)
        assert next(r for r in rows if isinstance(r, dict)
                    and r.get("code") == DCA_CODE)["dca_last"] == "2026-05-21"

    def test_main_entrypoint_end_to_end(self, dca_store, monkeypatch, capsys):
        """真入口 `main()`(argparse → 布局迁移 → 遍历用户 → 写盘)在脏 funds.json 上跑通。

        不起子进程:DATA_DIR 不可由环境变量覆盖,子进程会去动真实 data/。
        进程内 monkeypatch 已把 DATA_DIR / 净值抓取全部隔离到 tmp。
        """
        monkeypatch.setattr(sys, "argv", ["dca_reconcile.py", "--execute"])

        assert dca.main() == 1   # v1.15.3:脏行跳过属于本轮没做完,返回 1;干净的照常落账

        rows = _raw_rows(dca_store)
        _assert_dirty_head_intact(rows)
        assert next(r for r in rows if isinstance(r, dict)
                    and r.get("code") == DCA_CODE)["dca_last"] == "2026-05-21"

    def test_has_buy_history_never_raises_on_garbage_container(self):
        assert dca._has_buy_history({"history": 5}) is False
        assert dca._has_buy_history({"history": {"type": "buy"}}) is False   # dict 迭代出 key
        assert dca._has_buy_history({"history": ["脏条目"]}) is False
        assert dca._has_buy_history("我是脏数据") is False
        assert dca._has_buy_history({"history": [{"type": "buy"}]}) is True


class TestCronUserIsolation:
    def test_one_users_failure_does_not_stop_the_rest(self, env, monkeypatch, capsys):
        """cron 单入口遍历全部用户:alice 炸了,bob 的定投镜像照跑,退出码非 0 可见。"""
        for name in ("alice", "bob"):
            s = UserStore(name)
            s.ensure_dirs()
            with s.lock:
                s.save_funds([])

        seen = []

        def fake(store, args):
            seen.append(store.username)
            if store.username == "alice":
                raise RuntimeError("boom")
            return 0

        monkeypatch.setattr(dca, "_process_user", fake)
        monkeypatch.setattr(sys, "argv", ["dca_reconcile.py"])

        rc = dca.main()

        assert seen == ["alice", "bob"], "前一个用户失败后就不跑后面的了(cron 停摆)"
        assert rc == 1, "隔离不等于静默:退出码要让 cron 邮件报出来"
        assert "已跳过" in capsys.readouterr().out


# ════════════════════════════════════════════════════════════════════════════
# 4. R3 收尾:扫描器白名单里剩余的 [待收口]
#
# 这批是 Phase 1 全库扫描挖出、codex 三轮都没点名的。共同根因仍是「各写一份」:
# sanitizer 的净化视图只保证 **row 级**(dict + code/name),**不保证子容器类型** ——
# history / pending_sells / pending_buys 仍是磁盘原始值,可能是 int / dict / str。
# ════════════════════════════════════════════════════════════════════════════

_BAD_CONTAINERS = [7, {"k": "v"}, "字符串", 3.14]


def _rows_with_bad_container(field, value):
    """在 TARGET 行上挂一个类型非法的子容器,脏行头部照旧。"""
    rows = _rows()
    for r in rows:
        if isinstance(r, dict) and r.get("code") == TARGET:
            r[field] = value
    return rows


class TestReorderKeepsDirtyRows:
    """☠ reorder 是全库唯一「整表替换写盘」路径:排序必须避开脏行,落盘必须补回。"""

    def test_reorder_survives_dirty_rows(self, store):
        # 旧实现:{f["code"]: f for f in fund_list} → TypeError / unhashable → 500
        out = fund_service.reorder_funds([NAMELESS, TARGET], store=store)
        assert out["ok"] is True

    def test_reorder_never_drops_dirty_rows_from_disk(self, store):
        before = len(_raw_rows(store))

        fund_service.reorder_funds([NAMELESS, TARGET], store=store)

        after = _raw_rows(store)
        assert len(after) == before, "整表替换写盘把脏行弄丢了 —— 违反「绝不静默删脏行」"
        # 脏行仍在(位置可能被排序挤动,但内容一字未改、一条不少)
        for d in DIRTY_HEAD:
            assert d in after, f"脏行从磁盘消失: {d!r}"

    def test_reorder_actually_reorders_the_clean_rows(self, store):
        """跳过脏行不能把排序本身弄失效:两只正常基金的相对序要真的反过来。"""
        fund_service.reorder_funds([NAMELESS, TARGET], store=store)

        codes = [r.get("code") for r in _raw_rows(store) if isinstance(r, dict)]
        assert codes.index(NAMELESS) < codes.index(TARGET)


class TestBatchDeleteReportsHonestly:
    """旧实现:f["code"] 硬下标在 per-code try 内 → 每个 code 都进 except,
    批量删除全量 failed、message 误报「全部失败」(不 500,更隐蔽)。"""

    def test_batch_delete_succeeds_despite_dirty_rows(self, store):
        out = fund_service.batch_delete_funds_entry([TARGET], store=store, expected_revision=funds_revision_of(store))

        assert out["succeeded"] == [TARGET]
        assert out["failed"] == [], f"脏行让正常删除被误报失败: {out['failed']}"
        assert out["succeeded_count"] == 1 and out["failed_count"] == 0

    def test_batch_delete_removes_the_right_row_and_keeps_dirt(self, store):
        """脏行排在目标之前 —— 下标错位会删错行。"""
        fund_service.batch_delete_funds_entry([TARGET], store=store, expected_revision=funds_revision_of(store))

        after = _raw_rows(store)
        _assert_dirty_head_intact(after)
        assert TARGET not in [r.get("code") for r in after if isinstance(r, dict)]
        assert NAMELESS in [r.get("code") for r in after if isinstance(r, dict)], \
            "删错行:缺 name 那只被顺手删了"


@pytest.mark.parametrize("bad", _BAD_CONTAINERS)
@pytest.mark.parametrize("field", ["history", "pending_sells", "pending_buys"])
class TestReadChainsSurviveBadContainers:
    """净化视图只管到 row 级,子容器仍是磁盘原始类型。这几条读取链都会 500。"""

    def test_export_funds_csv(self, store, field, bad):
        from web.services import export_service
        with store.lock:
            store.save_funds(_rows_with_bad_container(field, bad))

        # 旧实现:len(int) → TypeError: object of type 'int' has no len()
        name, data = export_service.export_funds_csv(store=store)
        assert name.startswith("funds-") and data

    def test_export_transactions_csv(self, store, field, bad):
        from web.services import export_service
        with store.lock:
            store.save_funds(_rows_with_bad_container(field, bad))

        name, data = export_service.export_transactions_csv(store=store)
        assert name.startswith("transactions-") and data

    def test_pending_aggregates(self, store, field, bad):
        """/api/funds 与 /api/portfolio 的在途汇总(四个统计口径必须一致)。"""
        from web import fund_ops
        rows = _rows_with_bad_container(field, bad)

        assert fund_ops._compute_pending_market(rows, {}) is not None
        assert fund_ops._compute_pending_count(rows) >= 0
        assert fund_ops._compute_pending_buy_market(rows) is not None
        assert fund_ops._compute_pending_buy_count(rows) >= 0

    def test_earnings_calendar_row_filter(self, store, field, bad):
        """★ 传净化视图 —— 它的两个调用方都是 _load_funds_for(= sanitize_fund_list),
        行级(非 dict / 坏 code)已由上游挡掉,这里要证的是「**容器**脏时不抛」。
        净化不改容器类型,所以脏容器照样会到达本函数。"""
        view = fund_sanitizer.sanitize_fund_list(
            _rows_with_bad_container(field, bad), consumer="test")
        # v1.12.12:收益日历与收益走势共用 official_nav_history._relevant_funds 选基金。
        from web.services.official_nav_history import _relevant_funds
        assert isinstance(_relevant_funds(view), list)


class TestPendingCountersStayConsistent:
    """market 与 count 曾是两套口径(一个无守门、一个有 isinstance)—— 收口后必须同源。"""

    def test_bad_entries_counted_the_same_way(self):
        from web import fund_ops
        rows = [{"code": TARGET, "name": "x",
                 "pending_sells": [{"sell_date": "2026-01-06", "sell_shares": "1"},
                                   "我不是 dict", 42],
                 "pending_buys": [{"buy_date": "2026-01-06", "buy_amount": "100"}, None]}]

        # 非 dict 条目两边都不计:count 只数 dict 条目,market 也只累加 dict 条目
        assert fund_ops._compute_pending_count(rows) == 1
        assert fund_ops._compute_pending_buy_count(rows) == 1
        assert fund_ops._compute_pending_buy_market(rows) == D("100")


# ════════════════════════════════════════════════════════════════════════════
# 5. codex R4:两个被上一轮原语放过去的数据损坏
# ════════════════════════════════════════════════════════════════════════════

class TestReorderKeepsDuplicateCodeRows:
    '★ codex R4-P1:重排不是去重操作。'

    DUP = "000001"

    def _dup_rows(self):
        return [
            {"code": self.DUP, "name": "重复一", "shares": "10", "cost": "1.0"},
            {"code": self.DUP, "name": "重复二", "shares": "20", "cost": "2.0"},
            {"code": TARGET, "name": "正常", "shares": "100", "cost": "1.5"},
        ]

    def test_duplicate_code_rows_all_survive(self, store):
        with store.lock:
            store.save_funds(self._dup_rows())

        fund_service.reorder_funds([TARGET, self.DUP], store=store)

        after = _raw_rows(store)
        assert len(after) == 3, f"重复 code 行被折叠:{after!r}"
        names = [r.get("name") for r in after]
        assert "重复一" in names and "重复二" in names

    def test_duplicate_code_rows_keep_relative_order(self, store):
        """同 code 的两行之间的原相对序必须稳定(sorted 是稳定排序)。"""
        with store.lock:
            store.save_funds(self._dup_rows())

        fund_service.reorder_funds([self.DUP, TARGET], store=store)

        names = [r.get("name") for r in _raw_rows(store)]
        assert names.index("重复一") < names.index("重复二")
        assert names.index("重复二") < names.index("正常")

    def test_dirty_and_duplicate_together(self, store):
        """脏行 + 重复 code 同时存在:一行都不能少。"""
        rows = [*_rows(), *self._dup_rows()[:2]]
        with store.lock:
            store.save_funds(rows)
        before = len(_raw_rows(store))

        fund_service.reorder_funds([TARGET], store=store)

        after = _raw_rows(store)
        assert len(after) == before
        _assert_dirty_head_intact(after)


class TestNullContainerDoesNotDoubleBuy:
    """★ codex R4-P1:history 为显式 null 时,待结算买入会**每轮重复加仓**。

    机制:`item.setdefault("history", [])` 对已存在的 None **不替换**、返回 None →
    `None.append(...)` 抛;而抛之前 shares/cost 已改、「加仓已结算」消息已生成 →
    被 except 吞成 retry → pending 保留 → 下一轮再来一次。
    实测旧实现两轮:100 → 150 → 200,两轮都报结算成功,health 还报 0 异常。
    """

    CODE = "005827"

    def _row(self):
        return {
            "code": self.CODE, "name": "易方达蓝筹精选",
            "shares": "100", "cost": "1.0000",
            "history": None,                       # ← 显式 null
            "pending_buys": [{"buy_date": "2026-01-06", "buy_amount": "50", "fee_rate": "0"}],
        }

    def _settle(self, store):
        from web.services import monitor_service as ms
        return ms.monitor_engine._try_settle_pending(
            store.load_funds(), config.load_cache(), store=store)

    def test_shares_unchanged_after_two_rounds(self, store):
        with store.lock:
            store.save_funds([self._row()])

        for _ in range(2):
            self._settle(store)

        row = _raw_rows(store)[0]
        assert D(row["shares"]) == D("100"), \
            f"待结算买入被重复入账:shares={row['shares']}(旧实现两轮后是 200)"

    def test_no_success_message_when_container_is_broken(self, store):
        with store.lock:
            store.save_funds([self._row()])

        msgs = self._settle(store)

        assert not any("已结算" in m for m in msgs), \
            f"容器损坏却报了结算成功:{msgs!r}"

    def test_pending_and_history_left_untouched(self, store):
        with store.lock:
            store.save_funds([self._row()])

        self._settle(store)

        row = _raw_rows(store)[0]
        assert row["history"] is None, "fail-closed 不该改写损坏的容器"
        assert len(row["pending_buys"]) == 1, "pending 不该被归档/清空"

    def test_health_reports_the_broken_container(self, store):
        """不静默:损坏容器要能在 /api/health/data 上被看到。"""
        from core.fund_sanitizer import scan_container_fields
        report = scan_container_fields([self._row()])
        # ★ codex R5:`assert report` 是**空断言** —— total=0 时非空 dict 仍为真。
        # 必须断言具体字段。
        assert report["total"] >= 1, f"health 对 history:null 报告 0 异常:{report!r}"
        assert "history" in report["by_field"], f"诊断没指向 history:{report!r}"


class TestReorderEdgeCases:
    """codex R6 建议:把它实测过的四组边界补成提交内测试。"""

    def _rows3(self):
        return [{"code": c, "name": f"n{c}", "shares": "1", "cost": "1"}
                for c in ("000003", "000001", "000002")]

    def _codes(self, store):
        return [r.get("code") for r in _raw_rows(store) if isinstance(r, dict)]

    def test_empty_codes_keeps_original_order(self, store):
        with store.lock:
            store.save_funds(self._rows3())
        fund_service.reorder_funds([], store=store)
        assert self._codes(store) == ["000003", "000001", "000002"]

    def test_all_unknown_codes_keeps_original_order(self, store):
        with store.lock:
            store.save_funds(self._rows3())
        fund_service.reorder_funds(["999998", "999999"], store=store)
        assert self._codes(store) == ["000003", "000001", "000002"]

    def test_duplicate_unknown_then_valid_still_reorders(self, store):
        """★ R6-P2 的原始复现:rank 有空洞时这组完全不重排。"""
        with store.lock:
            store.save_funds(self._rows3())
        fund_service.reorder_funds(["999999", "999999", "000002"], store=store)
        assert self._codes(store) == ["000002", "000003", "000001"], \
            "重复未知 code 造成 rank 空洞 → 有效 code 与未列出的同档"

    def test_partial_codes_put_listed_first_rest_stable(self, store):
        with store.lock:
            store.save_funds(self._rows3())
        fund_service.reorder_funds(["000002"], store=store)
        assert self._codes(store) == ["000002", "000003", "000001"]


# ════════════════════════════════════════════════════════════════════════════
# 4. v1.9.23 codex R13-P1:三条真实写入链的脏**金额**保真
#    (脏行保真是上面各节的红线;这里锁的是「行在、但金额被 D() 洗成 "0" 落盘」)
# ════════════════════════════════════════════════════════════════════════════

MONEY_DIRTY = "111119"


def _money_dirty_row():
    return {"code": MONEY_DIRTY, "name": "脏金额行", "shares": "坏值", "cost": "1.5000"}


def _assert_money_dirty_intact(store):
    row = next(r for r in _raw_rows(store)
               if isinstance(r, dict) and r.get("code") == MONEY_DIRTY)
    assert row["shares"] == "坏值", f"未触碰行的脏金额被整表写入洗掉: {row['shares']!r}"
    assert row["cost"] == "1.5000"


class TestDirtyAmountSurvivesEveryWriter:
    def test_retry_preserves_original_amounts_and_quarantined_rows(self, store):
        rows = _rows()
        rows[4].update({
            "cost": "原成本待核", "dca": {"amount": "原定投金额待核"},
            "failed_pending_buys": [{"buy_date": "2024-03-12", "buy_amount": "125.00",
                                     "fee_rate": "0", "retry_count": 10}],
        })
        rows.append(_money_dirty_row())
        with store.lock:
            store.save_funds(rows)
        history = fund_service.get_fund_history_payload(TARGET, store)["history"]
        retry_id, = [row["retry_id"] for row in history if "retry_id" in row]
        fund_service.retry_failed_buy_entry(TARGET, SimpleNamespace(retry_id=retry_id), store)

        saved = _raw_rows(store)
        _assert_dirty_head_intact(saved)
        assert not saved[4]["failed_pending_buys"]
        assert saved[4]["pending_buys"][0]["buy_amount"] == "125.00"
        _assert_money_dirty_intact(store)
        assert saved[4]["cost"] == "原成本待核"
        assert saved[4]["dca"]["amount"] == "原定投金额待核"

    def test_crud_update_of_another_fund(self, env):
        s = UserStore("alice")
        s.ensure_dirs()
        with s.lock:
            s.save_funds([_money_dirty_row(),
                          {"code": TARGET, "name": "易方达蓝筹精选", "shares": "100",
                           "cost": "1.5000", "created": "2026-01-05"}])
        fund_service.update_fund_entry(TARGET, FundUpdatePayload(shares="50"), store=s)
        _assert_money_dirty_intact(s)

    def test_crud_create_of_another_fund(self, env, monkeypatch):
        """v1.12.16 D01:新基金插到最前(脏行下标后移)，脏金额槽位按对象身份还原、不被洗成 0。"""
        monkeypatch.setattr(fund_service, "GLOBAL_FETCH_POOL", SimpleNamespace(submit=lambda *a: None))
        s = UserStore("alice")
        s.ensure_dirs()
        with s.lock:
            s.save_funds([_money_dirty_row()])
        fund_service.create_fund_entry(
            SimpleNamespace(code="000003", name="新加入", shares="0", cost="0", created="2026-01-05"),
            store=s)
        assert [r.get("code") for r in _raw_rows(s)] == ["000003", MONEY_DIRTY]
        _assert_money_dirty_intact(s)

    def test_monitor_auto_settle_of_another_fund(self, env):
        """codex R13 实测场景:结算合法 pending 的 B,不许把 A 的 shares="坏值" 落成 "0"。"""
        from core.engine.monitor import LiveMonitorEngine
        s = UserStore("alice")
        s.ensure_dirs()
        with s.lock:
            s.save_funds([_money_dirty_row(),
                          {"code": "000001", "name": "测试基金", "shares": "0",
                           "cost": "1.5000",
                           "pending_sells": [{"sell_date": "2026-07-20", "sell_shares": "30",
                                              "old_cost": "1.4000", "fee_rate": "0.005",
                                              "is_clear": False}]}])
        cache = {"000001": {"actual": {"date": "2026-07-20", "base_nav": D("2.0000"),
                                       "nav": D("2.1000"), "rate": 5.0}}}
        engine = LiveMonitorEngine()
        msgs = engine._try_settle_pending(s.load_funds(), cache, store=s)
        assert msgs, "结算必须真的发生(否则本测试测了个空转)"
        rows = _raw_rows(s)
        settled = next(r for r in rows if r.get("code") == "000001")
        assert not settled.get("pending_sells"), "pending 未清 = 结算没落地"
        _assert_money_dirty_intact(s)

    def test_dca_cron_booking_another_fund(self, env, monkeypatch):
        monkeypatch.setattr(dca, "FETCHER", SimpleNamespace(
            get_nav_range=lambda code, start, end: [
                {"date": d, "dwjz": D(v)} for d, v in NAV_ROWS]))
        s = UserStore("alice")
        s.ensure_dirs()
        with s.lock:
            s.save_funds([_money_dirty_row(),
                          {"code": DCA_CODE, "name": "沪深300指数", "shares": "100", "cost": "3.0000",
                           "created": "2024-01-01", "history": [],
                           "dca": {"amount": "300", "freq": "daily"}, "dca_last": CURSOR}])
        assert dca._process_user(s, _args()) == 0
        rows = _raw_rows(s)
        booked = next(r for r in rows if r.get("code") == DCA_CODE)
        assert booked["dca_last"] == "2026-05-21", "定投必须真的补录(游标推进)"
        _assert_money_dirty_intact(s)


class TestDirtyAmountIdentityJudgement:
    """v1.9.23 codex R14-P1#1 两个反例的 service 级回归 + 新增写路径覆盖。"""

    def _seed(self, rows):
        s = UserStore("alice")
        s.ensure_dirs()
        with s.lock:
            s.save_funds(rows)
        return s

    def test_explicit_zero_fix_on_dirty_row_sticks(self, env):
        """反例①:用户显式把脏 shares 修成 0 —— 接口返回 ok,磁盘必须真的是 "0.00",
        不许被保真逻辑还原成 "坏值"(R13 实测:响应 0.00、磁盘仍 "坏值")。"""
        s = self._seed([_money_dirty_row()])
        resp = fund_service.update_fund_entry(
            MONEY_DIRTY, FundUpdatePayload(shares="0", expected={
                "shares": "0", "total_cost": None, "cash_dividend": None, "cash_dividend_date": None,
            }), store=s)
        assert resp["ok"] is True
        row = _raw_rows(s)[0]
        assert row["shares"] == "0.00", f"显式修复没落盘: {row['shares']!r}"
        assert row["cost"] == "1.5000", "没动的 cost 槽位照常保真"

    def test_delete_dirty_duplicate_keeps_legit_zero_row(self, env):
        """反例②:重复 code,脏行在前、合法 "0" 行在后。删除命中脏行后,
        剩下的合法行必须还是 "0" —— 不许被误匹配成脏行副本变回 "坏值"。"""
        # 与脏行洗数形态逐字段一致(同 name 同 cost)—— R13 值比较的真实碰撞面
        legit = {"code": MONEY_DIRTY, "name": "脏金额行", "shares": "0", "cost": "1.5000"}
        s = self._seed([_money_dirty_row(), legit])
        fund_service.delete_fund_entry(MONEY_DIRTY, store=s)
        rows = _raw_rows(s)
        assert len(rows) == 1
        assert rows[0]["shares"] == "0", f"合法行被洗回脏值: {rows[0]['shares']!r}"

    def test_reorder_carries_preservation_across_merge_back(self, env):
        """reorder 是唯一「中途重建列表」的整表写路径(merge_back_dropped 返回新 list),
        登记表必须随 carry_dirty_money_slots 带过去,否则重排一次就洗数落盘。"""
        s = self._seed([_money_dirty_row(),
                        {"code": TARGET, "name": "易方达蓝筹精选", "shares": "100",
                         "cost": "1.5000"}])
        fund_service.reorder_funds([TARGET, MONEY_DIRTY], store=s)
        rows = _raw_rows(s)
        assert [r["code"] for r in rows] == [TARGET, MONEY_DIRTY], "重排本身必须生效"
        _assert_money_dirty_intact(s)


class TestBackupRestoreIsVerbatim:
    """v1.9.23 codex R14-P1#2:备份→恢复 round-trip 不许洗数 —— 恢复链是 verbatim
    写入者(_parse 不再 Decimal 化;实测旧版:备份 "坏值" → 恢复后磁盘 "0")。"""

    def test_round_trip_preserves_unparseable_amounts(self, env):
        from web.services import ops_service
        s = UserStore("alice")
        s.ensure_dirs()
        with s.lock:
            s.save_funds([_money_dirty_row(),
                          {"code": TARGET, "name": "易方达蓝筹精选", "shares": "100.00",
                           "cost": "1.5000"}])
        _, zip_bytes = ops_service.build_backup_zip(store=s)
        # 制造分歧:恢复前把磁盘改掉,确认恢复真的写回了备份内容
        with s.lock:
            s.save_funds([{"code": "999999", "name": "占位", "shares": "1", "cost": "1"}])
        out = ops_service.restore_from_uploaded_bytes("backup.zip", zip_bytes, store=s)
        assert out["ok"] is True
        rows = _raw_rows(s)
        assert [r["code"] for r in rows] == [MONEY_DIRTY, TARGET]
        assert rows[0]["shares"] == "坏值", \
            f"恢复链把备份里的脏金额洗掉了: {rows[0]['shares']!r}"
        assert rows[0]["cost"] == "1.5000"


class TestRestoreNeverEatsRollbackPoints:
    """v1.9.23 codex R15-P1:恢复链的失败安全 —— 结构合法但业务转换会炸的备份,
    动盘前 400 拒绝;写后 sanity 才失败也要三文件全量回滚。旧版实测:1e99 备份
    500 且覆盖 current,连续重试三次把 current/.bak/.bak.1 全部吃成坏备份。"""

    @staticmethod
    def _zip_of(payload):
        import io
        import zipfile
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("funds.json", json.dumps(payload, ensure_ascii=False))
        return buf.getvalue()

    @staticmethod
    def _seed_with_rollback_points():
        """连存三版,让 .bak / .bak.1 都真实存在 —— 才能坐实「逐轮吃备份」不再发生。"""
        s = UserStore("alice")
        s.ensure_dirs()
        with s.lock:
            s.save_funds([{"code": "000001", "name": "一", "shares": "1", "cost": "1"}])
            s.save_funds([{"code": "000002", "name": "二", "shares": "2", "cost": "1"}])
            s.save_funds([{"code": "000003", "name": "三", "shares": "3", "cost": "1"}])
        return s

    @staticmethod
    def _files_of(s):
        f = s.funds_file
        return (f, f.with_name(f.name + ".bak"), f.with_name(f.name + ".bak.1"))

    def test_overflow_backup_restores_verbatim_like_any_dirty_value(self, env):
        """R15 原判 400;R20-P1#1 起 quantize 溢出与"坏值"同轨(洗数 DirtyDecimal 0,
        loader 不再抛)—— 这类备份**照常 verbatim 恢复**,与 shares="坏值" 的备份一致:
        盘上保留 1e99 原文、业务视图按坏数据守门、health 如实上报。绝不 500、绝不吃
        回滚点。"""
        from web.services import ops_service
        s = self._seed_with_rollback_points()
        files = self._files_of(s)
        assert all(p.exists() for p in files), "前置:三个回滚点必须都在"
        ovf_zip = self._zip_of({"_schema_version": "1.0", "funds": [
            {"code": "000009", "name": "溢出金额", "shares": "1", "cost": "1",
             "dca": {"amount": "1e99", "freq": "daily"}}]})
        out = ops_service.restore_from_uploaded_bytes("ovf.zip", ovf_zip, store=s)
        assert out["ok"] is True
        rows = json.loads(s.funds_file.read_text("utf-8"))["funds"]
        assert rows[0]["dca"]["amount"] == "1e99", "落盘必须 verbatim,不得洗成 0"
        from core.money import is_dirty_zero
        assert is_dirty_zero(s.load_funds()[0]["dca"]["amount"]), \
            "业务视图必须把它标成脏零,守门可辨识"
        assert files[1].exists(), "恢复前 current 应滚进 .bak(回滚点没被吃)"

    def test_sanity_failure_after_write_rolls_back_all_three_files(self, env, monkeypatch):
        """安全网:预检放行、写后 sanity 才失败 → 三文件必须回滚到恢复前的字节。"""
        from web.services import ops_service
        s = self._seed_with_rollback_points()
        files = self._files_of(s)
        before = [p.read_bytes() for p in files]
        good_zip = self._zip_of({"_schema_version": "1.0", "funds": [
            {"code": "000010", "name": "好备份", "shares": "1", "cost": "1"}]})
        monkeypatch.setattr(
            ops_service, "_load_funds_with_status_of",
            lambda store: (_ for _ in ()).throw(RuntimeError("sanity boom")))
        with pytest.raises(HTTPException) as e:
            ops_service.restore_from_uploaded_bytes("good.zip", good_zip, store=s)
        assert e.value.status_code == 500
        assert "已回滚" in e.value.detail
        assert [p.read_bytes() for p in files] == before, "sanity 失败后没有回滚"


class TestRestoreFailureHonesty:
    """v1.9.23 codex R16:恢复链失败路径的三处诚实性 ——
    P1#1 回滚失败不得谎报"已回滚"、且停手保住被顶下去的旧副本;
    P1#2 写后校验不得依赖吞状态的 loader(截断写入曾被判成恢复成功);
    P2   .bak → .bak.1 轮转失败必须中止回滚,不再 warning 继续吃掉原 .bak。"""

    _zip_of = staticmethod(TestRestoreNeverEatsRollbackPoints._zip_of)
    _seed_with_rollback_points = staticmethod(
        TestRestoreNeverEatsRollbackPoints._seed_with_rollback_points)
    _files_of = staticmethod(TestRestoreNeverEatsRollbackPoints._files_of)

    @staticmethod
    def _good_zip():
        return TestRestoreFailureHonesty._zip_of({"_schema_version": "1.0", "funds": [
            {"code": "000010", "name": "好备份", "shares": "1", "cost": "1"}]})

    def test_truncated_write_is_failure_not_success(self, env, monkeypatch):
        """R16-P1#2:写入后盘上是截断 JSON → 必须 500 + 回滚,不得报恢复成功。
        旧版 _load_funds_of 把 decode_error 折叠成空列表 → 返回 0 只、判成功。"""
        from web.services import ops_service
        s = self._seed_with_rollback_points()
        files = self._files_of(s)
        before = [p.read_bytes() for p in files]
        real_replace = ops_service._replace_with_retry
        fired = {"n": 0}

        def corrupting(src, dst):
            real_replace(src, dst)
            # 只污染步骤 3 那次对 funds.json 的写入;回滚阶段的 replace 放行
            if dst == s.funds_file and fired["n"] == 0:
                fired["n"] = 1
                dst.write_bytes(b"{")

        monkeypatch.setattr(ops_service, "_replace_with_retry", corrupting)
        with pytest.raises(HTTPException) as e:
            ops_service.restore_from_uploaded_bytes("good.zip", self._good_zip(), store=s)
        assert e.value.status_code == 500
        assert "不一致" in e.value.detail
        assert "已回滚" in e.value.detail
        assert [p.read_bytes() for p in files] == before, \
            "截断写入后三文件必须回滚到恢复前字节"

    def test_bak_rotation_failure_aborts_and_rolls_back(self, env, monkeypatch):
        """R16-P2:.bak → .bak.1 轮转失败 → 整个恢复中止 + 三文件回滚。
        旧版 warning 继续:恢复"成功"但原 .bak 内容从三文件链里彻底消失。"""
        from web.services import ops_service
        s = self._seed_with_rollback_points()
        files = self._files_of(s)
        before = [p.read_bytes() for p in files]
        real_replace = ops_service._replace_with_retry

        def failing_rotation(src, dst):
            # 只打步骤 1 的 .bak → .bak.1 轮转;回滚阶段(src 是 rollback tmp)放行
            if dst.name.endswith(".bak.1") and ".rollback." not in src.name:
                raise OSError("rotate boom")
            real_replace(src, dst)

        monkeypatch.setattr(ops_service, "_replace_with_retry", failing_rotation)
        with pytest.raises(HTTPException) as e:
            ops_service.restore_from_uploaded_bytes("good.zip", self._good_zip(), store=s)
        assert e.value.status_code == 500
        assert "轮转失败" in e.value.detail
        assert "已回滚" in e.value.detail
        assert [p.read_bytes() for p in files] == before, \
            "轮转失败后三文件必须逐字节不变(原 .bak 不得丢失)"

    def test_rollback_failure_is_reported_not_lied_about(self, env, monkeypatch):
        """R16-P1#1:sanity 失败 + current 回滚也失败 → 文案必须如实说"回滚未完全
        成功",且停手不再动 .bak/.bak.1(它们正保存着被顶下去的旧副本),快照留在
        唯一名 tmp 作救援现场。旧版:吞异常照说"已回滚",还把 .bak 继续还原成更老
        快照,「恢复前 current」唯一副本被回滚本身毁掉。"""
        from web.services import ops_service
        s = self._seed_with_rollback_points()
        funds_file, bak1, bak2 = self._files_of(s)
        before_current = funds_file.read_bytes()
        before_bak1 = bak1.read_bytes()
        real_replace = ops_service._replace_with_retry

        def failing_rollback(src, dst):
            if ".rollback." in src.name:
                raise OSError("rollback boom")
            real_replace(src, dst)

        monkeypatch.setattr(ops_service, "_replace_with_retry", failing_rollback)
        # 写后 sanity 读取打 boom,逼出回滚路径
        def boom(store):
            raise RuntimeError("sanity boom")
        monkeypatch.setattr(ops_service, "_load_funds_with_status_of", boom)
        with pytest.raises(HTTPException) as e:
            ops_service.restore_from_uploaded_bytes("good.zip", self._good_zip(), store=s)
        assert e.value.status_code == 500
        assert "回滚未完全成功" in e.value.detail
        assert "已回滚到恢复前状态" not in e.value.detail, \
            "current 未还原时不得宣称已回滚"
        # 停手语义:.bak 仍是「恢复前 current」(步骤 2 拷入),没被还原成更老快照
        assert bak1.read_bytes() == before_current, \
            ".bak 里的「恢复前 current」副本被回滚毁掉了"
        # 救援现场:唯一名 tmp 里是 current 的动盘前快照
        rescue = list(funds_file.parent.glob("funds.json.rollback.*.tmp"))
        assert rescue, "回滚失败时必须留下 *.rollback.*.tmp 救援现场"
        assert rescue[0].read_bytes() == before_current
        assert bak2.read_bytes() == before_bak1, \
            "停手后 .bak.1 应保持步骤 1 滚进来的原 .bak 内容"

    def test_rollback_replace_success_but_corrupt_disk_is_reported(self, env, monkeypatch):
        """R17-P1:回滚 replace 正常返回但盘上是坏字节(与正向链同故障模型)→
        必须验收回读发现不一致、如实报失败,并另写**已校验**救援快照(工作 tmp
        已被 replace 消耗)。旧版 replace 不抛即成功 → 照说"已回滚",且救援 tmp
        被消耗,current 快照彻底丢失。"""
        from web.services import ops_service
        s = self._seed_with_rollback_points()
        funds_file, bak1, bak2 = self._files_of(s)
        before_current = funds_file.read_bytes()
        before_bak1 = bak1.read_bytes()
        before_bak2 = bak2.read_bytes()
        real_replace = ops_service._replace_with_retry

        def corrupt_after_rollback_replace(src, dst):
            real_replace(src, dst)
            # 只打回滚阶段对 current 的还原:replace"成功"后盘上却是截断字节
            if ".rollback." in src.name and dst == s.funds_file:
                dst.write_bytes(b"{")

        monkeypatch.setattr(ops_service, "_replace_with_retry", corrupt_after_rollback_replace)
        monkeypatch.setattr(
            ops_service, "_load_funds_with_status_of",
            lambda store: (_ for _ in ()).throw(RuntimeError("sanity boom")))
        with pytest.raises(HTTPException) as e:
            ops_service.restore_from_uploaded_bytes("good.zip", self._good_zip(), store=s)
        assert e.value.status_code == 500
        assert "回滚未完全成功" in e.value.detail
        assert "不一致" in e.value.detail
        assert "已回滚到恢复前状态" not in e.value.detail, \
            "replace 正常返回但盘上是坏字节,不得宣称已回滚"
        # 已校验救援快照:工作 tmp 被 replace 消耗后必须另写一份,字节 == 快照
        rescue = list(funds_file.parent.glob("funds.json.rollback.*.rescue.tmp"))
        assert rescue, "验收失败后必须留下已校验的 current 救援快照"
        assert rescue[0].read_bytes() == before_current
        # 停手 + 未处理文件的内存快照落盘(R17-P2):原 .bak / .bak.1 的快照都在
        bak1_rescue = list(funds_file.parent.glob("funds.json.bak.rollback.*.rescue.tmp"))
        bak2_rescue = list(funds_file.parent.glob("funds.json.bak.1.rollback.*.rescue.tmp"))
        assert bak1_rescue and bak1_rescue[0].read_bytes() == before_bak1
        assert bak2_rescue and bak2_rescue[0].read_bytes() == before_bak2

    def test_delete_failure_never_claims_phantom_snapshot(self, env, monkeypatch):
        """R17-P2:恢复前 current 不存在(快照为空),失败后删除新 current 也失败 →
        文案不得宣称任何快照存在(删除路径从不写 tmp)。旧版泛化文案"快照留在
        *.rollback.*.tmp",盘上 tmp 数量实为 0。"""
        from pathlib import Path
        from web.services import ops_service
        s = UserStore("alice")
        s.ensure_dirs()
        funds_file = s.funds_file
        assert not funds_file.exists(), "前置:恢复前 current 必须不存在"
        real_unlink = Path.unlink

        def failing_unlink(self, missing_ok=False):
            if self.name == "funds.json":
                raise OSError("unlink boom")
            return real_unlink(self, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", failing_unlink)
        monkeypatch.setattr(
            ops_service, "_load_funds_with_status_of",
            lambda store: (_ for _ in ()).throw(RuntimeError("sanity boom")))
        with pytest.raises(HTTPException) as e:
            ops_service.restore_from_uploaded_bytes("good.zip", self._good_zip(), store=s)
        assert e.value.status_code == 500
        assert "回滚未完全成功" in e.value.detail
        assert "仍存在" in e.value.detail
        assert "已回滚到恢复前状态" not in e.value.detail
        assert "快照:" not in e.value.detail, \
            "删除路径没有快照可留,文案不得宣称存在救援快照"
        assert not list(funds_file.parent.glob("*.rollback.*")), \
            "盘上不应有任何 rollback tmp(文案与磁盘必须一致)"

    def test_bak_copy_corruption_detected_before_overwriting_current(self, env, monkeypatch):
        """R18-P1#1:current → .bak 的备份 replace"成功"但 .bak 是坏字节 → 必须在
        覆盖 current **之前**验收发现并回滚。旧版不验收:.bak=b'{' 照样进步骤 3,
        恢复前 current 从磁盘彻底消失且接口报成功。"""
        from web.services import ops_service
        s = self._seed_with_rollback_points()
        files = self._files_of(s)
        funds_file, bak1, _bak2 = files
        before = [p.read_bytes() for p in files]
        real_replace = ops_service._replace_with_retry

        def corrupt_bak_copy(src, dst):
            real_replace(src, dst)
            # 只打步骤 2(src 是 .restore.tmp、dst 是 .bak);回滚阶段放行
            if dst == bak1 and src.name.endswith(".restore.tmp"):
                dst.write_bytes(b"{")

        monkeypatch.setattr(ops_service, "_replace_with_retry", corrupt_bak_copy)
        with pytest.raises(HTTPException) as e:
            ops_service.restore_from_uploaded_bytes("good.zip", self._good_zip(), store=s)
        assert e.value.status_code == 500
        assert "不一致" in e.value.detail
        assert "已回滚到恢复前状态" in e.value.detail
        assert [p.read_bytes() for p in files] == before, \
            "备份验收失败后三文件必须回滚,current 不得被覆盖"

    def test_rotation_corruption_detected_and_rolled_back(self, env, monkeypatch):
        """R18-P1#1:.bak → .bak.1 轮转 replace"成功"但 .bak.1 是坏字节 → 验收
        发现并回滚。旧版不验收:原 .bak 的唯一副本变成坏字节还继续往下走。"""
        from web.services import ops_service
        s = self._seed_with_rollback_points()
        files = self._files_of(s)
        _funds_file, bak1, bak2 = files
        before = [p.read_bytes() for p in files]
        real_replace = ops_service._replace_with_retry

        def corrupt_rotation(src, dst):
            real_replace(src, dst)
            if src == bak1 and dst == bak2:
                dst.write_bytes(b"{")

        monkeypatch.setattr(ops_service, "_replace_with_retry", corrupt_rotation)
        with pytest.raises(HTTPException) as e:
            ops_service.restore_from_uploaded_bytes("good.zip", self._good_zip(), store=s)
        assert e.value.status_code == 500
        assert "不一致" in e.value.detail
        assert "已回滚到恢复前状态" in e.value.detail
        assert [p.read_bytes() for p in files] == before

    def test_permission_fold_on_delete_is_not_full_rollback(self, env, monkeypatch):
        """R18-P1#2:权限故障让 unlink 与 stat 同时失败 —— exists() 把 OSError
        折叠成 False,旧版误判"已删除"→ 谎报完整回滚。新版 lstat 显式探测,
        只有 FileNotFoundError 才算删除成功,其余异常记"删除状态无法确认"。"""
        import os
        from pathlib import Path
        from web.services import ops_service
        s = UserStore("alice")
        s.ensure_dirs()
        funds_file = s.funds_file
        assert not funds_file.exists(), "前置:恢复前 current 必须不存在"
        deny = {"on": False}
        real_unlink = Path.unlink
        real_lstat = Path.lstat
        real_exists = Path.exists

        def failing_unlink(self, missing_ok=False):
            if deny["on"] and self.name == "funds.json":
                raise PermissionError("unlink denied")
            return real_unlink(self, missing_ok=missing_ok)

        def failing_lstat(self, *a, **k):
            if deny["on"] and self.name == "funds.json":
                raise PermissionError("stat denied")
            return real_lstat(self, *a, **k)

        def folding_exists(self, **k):
            # 忠实模拟 os.path.exists 把 OSError 折叠成 False(旧代码走这条)
            if deny["on"] and self.name == "funds.json":
                return False
            return real_exists(self, **k)

        def sanity_boom(store):
            deny["on"] = True  # 权限故障从 sanity 阶段开始生效,正向写链不受影响
            raise RuntimeError("sanity boom")

        monkeypatch.setattr(Path, "unlink", failing_unlink)
        monkeypatch.setattr(Path, "lstat", failing_lstat)
        monkeypatch.setattr(Path, "exists", folding_exists)
        monkeypatch.setattr(ops_service, "_load_funds_with_status_of", sanity_boom)
        with pytest.raises(HTTPException) as e:
            ops_service.restore_from_uploaded_bytes("good.zip", self._good_zip(), store=s)
        assert e.value.status_code == 500
        assert "无法确认" in e.value.detail
        assert "已回滚到恢复前状态" not in e.value.detail, \
            "stat 不到 ≠ 已删除,不得宣称完整回滚"
        assert os.path.isfile(str(funds_file)), "前提核验:新 current 实际仍在盘上"

    def test_failed_rescue_write_leaves_no_fake_rescue_file(self, env, monkeypatch):
        """R18-P2:救援写入半写后抛异常 → 不得残留顶着 .rescue.tmp 名的截断文件
        (candidate 先行,校验过才转正名);停手循环里救援没写成也要逐文件明说。
        旧版直接往 .rescue.tmp 名写,半写残留看似有效的救援快照误导人工恢复。"""
        from web.services import ops_service
        s = self._seed_with_rollback_points()
        funds_file, _bak1, _bak2 = self._files_of(s)
        real_replace = ops_service._replace_with_retry
        real_write = ops_service._write_private_bytes

        def corrupt_after_rollback_replace(src, dst):
            real_replace(src, dst)
            # 打回滚阶段对 current 的还原,迫使工作 tmp 被消耗 → 走救援写入
            if ".rollback." in src.name and dst == s.funds_file:
                dst.write_bytes(b"{")

        def truncating_write(self, data):
            if ".rescue." in self.name:
                real_write(self, data[:2])
                raise OSError("disk full")
            return real_write(self, data)

        monkeypatch.setattr(ops_service, "_replace_with_retry", corrupt_after_rollback_replace)
        monkeypatch.setattr(ops_service, "_write_private_bytes", truncating_write)
        monkeypatch.setattr(
            ops_service, "_load_funds_with_status_of",
            lambda store: (_ for _ in ()).throw(RuntimeError("sanity boom")))
        with pytest.raises(HTTPException) as e:
            ops_service.restore_from_uploaded_bytes("good.zip", self._good_zip(), store=s)
        assert e.value.status_code == 500
        assert "回滚未完全成功" in e.value.detail
        assert "且救援快照也未能写入" in e.value.detail, "current 的救援失败要明说"
        assert "且救援快照未能写入" in e.value.detail, "停手未处理文件的救援失败也要明说"
        assert "已校验快照:" not in e.value.detail, "没写成的救援不得出现在文案里"
        assert not list(funds_file.parent.glob("*.rescue.tmp")), \
            "不得残留顶着 .rescue.tmp 名的截断文件"
        assert not list(funds_file.parent.glob("*.rescue.candidate")), \
            "candidate 失败路径必须清理"

    def test_rescue_readback_error_after_rename_leaves_no_fake_file(self, env, monkeypatch):
        """R19-P2:candidate 已 rename 成正式 .rescue.tmp,但**最终回读抛异常** →
        旧版直接落进 broad except,那里只清 candidate(已被 rename 消耗),于是一个
        未经验证的文件顶着 .rescue.tmp 名留在盘上,违反「该后缀必为已校验完整副本」
        的契约。失败路径必须把两个名字都清掉。"""
        from pathlib import Path
        from web.services import ops_service
        s = self._seed_with_rollback_points()
        funds_file, _bak1, _bak2 = self._files_of(s)
        real_replace = ops_service._replace_with_retry
        real_read = Path.read_bytes

        def corrupt_after_rollback_replace(src, dst):
            real_replace(src, dst)
            if ".rollback." in src.name and dst == s.funds_file:
                dst.write_bytes(b"{")     # 迫使 current 回滚验收失败 → 走救援写入

        def failing_read(self):
            if self.name.endswith(".rescue.tmp"):
                raise OSError("read boom")   # rename 之后的最终回读炸
            return real_read(self)

        monkeypatch.setattr(ops_service, "_replace_with_retry", corrupt_after_rollback_replace)
        monkeypatch.setattr(Path, "read_bytes", failing_read)
        monkeypatch.setattr(
            ops_service, "_load_funds_with_status_of",
            lambda store: (_ for _ in ()).throw(RuntimeError("sanity boom")))
        with pytest.raises(HTTPException) as e:
            ops_service.restore_from_uploaded_bytes("good.zip", self._good_zip(), store=s)
        assert e.value.status_code == 500
        assert "已校验快照:" not in e.value.detail, "回读没成功的救援不得出现在文案里"
        assert not list(funds_file.parent.glob("*.rescue.tmp")), \
            "rename 后失败也必须清掉正式名,不能留未经验证的文件冒充救援快照"
        assert not list(funds_file.parent.glob("*.rescue.candidate"))

    def test_rescue_cleanup_unlink_failure_quarantines_formal_name(self, env, monkeypatch):
        """R20-P2#2:正式名回读失败 **且删除也失败** → 旧版吞掉 unlink 异常直接返回
        None,未验证文件继续顶着 .rescue.tmp 后缀留盘。新版改名隔离成 .invalid ——
        盘上绝不允许存在未经验证的 .rescue.tmp。"""
        from pathlib import Path
        from web.services import ops_service
        s = self._seed_with_rollback_points()
        funds_file, _bak1, _bak2 = self._files_of(s)
        real_replace = ops_service._replace_with_retry
        real_read = Path.read_bytes
        real_unlink = Path.unlink

        def corrupt_after_rollback_replace(src, dst):
            real_replace(src, dst)
            if ".rollback." in src.name and dst == s.funds_file:
                dst.write_bytes(b"{")     # 迫使 current 回滚验收失败 → 走救援写入

        def failing_read(self):
            if self.name.endswith(".rescue.tmp"):
                raise OSError("read boom")
            return real_read(self)

        def failing_unlink(self, missing_ok=False):
            if self.name.endswith(".rescue.tmp"):
                raise PermissionError("unlink denied")
            return real_unlink(self, missing_ok=missing_ok)

        monkeypatch.setattr(ops_service, "_replace_with_retry", corrupt_after_rollback_replace)
        monkeypatch.setattr(Path, "read_bytes", failing_read)
        monkeypatch.setattr(Path, "unlink", failing_unlink)
        monkeypatch.setattr(
            ops_service, "_load_funds_with_status_of",
            lambda store: (_ for _ in ()).throw(RuntimeError("sanity boom")))
        with pytest.raises(HTTPException) as e:
            ops_service.restore_from_uploaded_bytes("good.zip", self._good_zip(), store=s)
        assert e.value.status_code == 500
        assert "已校验快照:" not in e.value.detail
        assert not list(funds_file.parent.glob("*.rescue.tmp")), \
            "unlink 失败也不得留正式名 —— 必须改名隔离"
        assert list(funds_file.parent.glob("*.rescue.tmp.invalid")), \
            "未验证文件应被隔离到 .invalid 名下(人工恢复一眼可辨)"

    def test_rescue_quarantine_verifies_rename_took_effect(self, env, monkeypatch, caplog):
        """R21-P2#2:隔离改名与本链其它写盘同故障模型 —— replace 正常返回但文件
        没动时,不得宣称已隔离;必须验收正式名确实消失,仍在盘上就大声记日志。"""
        import logging
        from pathlib import Path
        from web.services import ops_service
        s = self._seed_with_rollback_points()
        funds_file, _bak1, _bak2 = self._files_of(s)
        real_replace = ops_service._replace_with_retry
        real_read = Path.read_bytes
        real_unlink = Path.unlink

        def replace_hooked(src, dst):
            if dst.name.endswith(".rescue.tmp.invalid"):
                return              # 隔离改名"正常返回但未移动"
            real_replace(src, dst)
            if ".rollback." in src.name and dst == s.funds_file:
                dst.write_bytes(b"{")

        def failing_read(self):
            if self.name.endswith(".rescue.tmp"):
                raise OSError("read boom")
            return real_read(self)

        def failing_unlink(self, missing_ok=False):
            if self.name.endswith(".rescue.tmp"):
                raise PermissionError("unlink denied")
            return real_unlink(self, missing_ok=missing_ok)

        monkeypatch.setattr(ops_service, "_replace_with_retry", replace_hooked)
        monkeypatch.setattr(Path, "read_bytes", failing_read)
        monkeypatch.setattr(Path, "unlink", failing_unlink)
        monkeypatch.setattr(
            ops_service, "_load_funds_with_status_of",
            lambda store: (_ for _ in ()).throw(RuntimeError("sanity boom")))
        with caplog.at_level(logging.ERROR, logger="web.services.ops_service"):
            with pytest.raises(HTTPException):
                ops_service.restore_from_uploaded_bytes("good.zip", self._good_zip(), store=s)
        assert any("验收失败" in r.message or "仍在盘上" in r.message
                   for r in caplog.records), \
            "replace 假成功必须被验收发现并大声记日志"
        assert not any("已隔离为" in r.message for r in caplog.records), \
            "文件没动就不得宣称已隔离"

    def test_rescue_unlink_fake_success_still_quarantines(self, env, monkeypatch):
        """R22-P2#2 反例①:unlink **正常返回但文件没删**(假成功)—— 旧版直接
        continue 放过,未验证 .rescue.tmp 留盘。新版验收「确实消失」,仍在就走
        隔离改名。"""
        from pathlib import Path
        from web.services import ops_service
        s = self._seed_with_rollback_points()
        funds_file, _bak1, _bak2 = self._files_of(s)
        real_replace = ops_service._replace_with_retry
        real_read = Path.read_bytes

        def corrupt_after_rollback_replace(src, dst):
            real_replace(src, dst)
            if ".rollback." in src.name and dst == s.funds_file:
                dst.write_bytes(b"{")

        def failing_read(self):
            if self.name.endswith(".rescue.tmp"):
                raise OSError("read boom")
            return real_read(self)

        real_unlink = Path.unlink
        monkeypatch.setattr(
            Path, "unlink",
            lambda self, missing_ok=False: (
                None if self.name.endswith(".rescue.tmp")     # 假成功:正常返回但没删
                else real_unlink(self, missing_ok=missing_ok)))
        monkeypatch.setattr(ops_service, "_replace_with_retry", corrupt_after_rollback_replace)
        monkeypatch.setattr(Path, "read_bytes", failing_read)
        monkeypatch.setattr(
            ops_service, "_load_funds_with_status_of",
            lambda store: (_ for _ in ()).throw(RuntimeError("sanity boom")))
        with pytest.raises(HTTPException):
            ops_service.restore_from_uploaded_bytes("good.zip", self._good_zip(), store=s)
        assert not list(funds_file.parent.glob("*.rescue.tmp")), \
            "unlink 假成功必须被验收发现,未验证文件不得留在正式名下"
        assert list(funds_file.parent.glob("*.rescue.tmp.invalid")), \
            "验收发现仍在盘上后应改名隔离"

    def test_rescue_quarantine_target_must_exist(self, env, monkeypatch, caplog):
        """R22-P2#2 反例②:隔离改名把源吞掉但没生成 .invalid 目标 —— 旧版只查
        正式名消失就宣称已隔离。新版同时验收目标真实存在。"""
        import logging
        from pathlib import Path
        from web.services import ops_service
        s = self._seed_with_rollback_points()
        funds_file, _bak1, _bak2 = self._files_of(s)
        real_replace = ops_service._replace_with_retry
        real_read = Path.read_bytes
        real_unlink = Path.unlink

        def replace_hooked(src, dst):
            if dst.name.endswith(".rescue.tmp.invalid"):
                real_unlink(src)      # 吞掉源,但不生成目标
                return
            real_replace(src, dst)
            if ".rollback." in src.name and dst == s.funds_file:
                dst.write_bytes(b"{")

        def failing_read(self):
            if self.name.endswith(".rescue.tmp"):
                raise OSError("read boom")
            return real_read(self)

        def failing_unlink(self, missing_ok=False):
            if self.name.endswith(".rescue.tmp"):
                raise PermissionError("unlink denied")
            return real_unlink(self, missing_ok=missing_ok)

        monkeypatch.setattr(ops_service, "_replace_with_retry", replace_hooked)
        monkeypatch.setattr(Path, "read_bytes", failing_read)
        monkeypatch.setattr(Path, "unlink", failing_unlink)
        monkeypatch.setattr(
            ops_service, "_load_funds_with_status_of",
            lambda store: (_ for _ in ()).throw(RuntimeError("sanity boom")))
        with caplog.at_level(logging.ERROR, logger="web.services.ops_service"):
            with pytest.raises(HTTPException):
                ops_service.restore_from_uploaded_bytes("good.zip", self._good_zip(), store=s)
        assert any("验收失败" in r.message for r in caplog.records), \
            "目标未生成必须被验收发现"
        assert not any("已隔离为" in r.message for r in caplog.records), \
            ".invalid 不存在就不得宣称已隔离"


# ════════════════════════════════════════════════════════════════════════════
# 4. v1.9.28 海外在途:入队失败必须保留游标(codex review P1)
# ════════════════════════════════════════════════════════════════════════════

QDII_CODE = "270023"
QDII_NAME = "广发全球精选股票(QDII)人民币A"     # regions.is_overnight_market → True


def _qdii_rows(cursor="2026-07-27"):
    return [{
        "code": QDII_CODE, "name": QDII_NAME, "shares": "100", "cost": "3.0000",
        "created": "2024-01-01",
        "history": [{"type": "buy", "date": "2026-07-01", "shares": "1", "nav": "3.0"}],
        "dca": {"amount": "200", "freq": "daily"}, "dca_last": cursor,
    }]


@pytest.fixture
def qdii_store(env, monkeypatch):
    """海外 QDII 定投基金;净值一条都不给(在途模式本就不需要净值)。"""
    monkeypatch.setattr(dca, "FETCHER", SimpleNamespace(get_nav_range=lambda *a, **k: []))
    monkeypatch.setattr(dca, "today_bjt", lambda: date(2026, 7, 29))
    s = UserStore("carol")
    s.ensure_dirs()
    with s.lock:
        s.save_funds(_qdii_rows())
    return s


class TestOvernightPendingCursorProtection:
    def test_enqueues_and_advances_cursor_on_success(self, qdii_store, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["dca_reconcile.py", "--execute"])
        assert dca.main() == 0
        row = next(r for r in _raw_rows(qdii_store) if r.get("code") == QDII_CODE)
        assert [e["buy_date"] for e in row["pending_buys"]] == ["2026-07-28", "2026-07-29"]
        assert {e["src"] for e in row["pending_buys"]} == {"dca_prediction"}
        assert row["dca_last"] == "2026-07-29"
        assert row["shares"] == "100", "在途不动 shares"
        assert row["cost"] == "3.0000", "在途不动 cost"

    def test_cursor_preserved_when_enqueue_fails(self, qdii_store, monkeypatch, capsys):
        """★ 入队失败仍推进游标 = 队列没进去、日期却被越过 → **静默永久漏账**。

        codex 实测:pending_buys 容器非法时两笔全被拒,dca_last 仍从 07-27 前进到 07-29,
        脚本还返回成功。修复后必须保留游标等下轮重试。
        """
        def _boom(*a, **k):
            raise RuntimeError("pending_buys 容器非法")
        monkeypatch.setattr(dca, "_enqueue_pending_buy", _boom)
        monkeypatch.setattr(sys, "argv", ["dca_reconcile.py", "--execute"])

        # 非零只表达本轮未完整成功；main 仍会跑完其余基金 / 用户。
        assert dca.main() == 1
        row = next(r for r in _raw_rows(qdii_store) if r.get("code") == QDII_CODE)
        assert row["dca_last"] == "2026-07-27", "入队失败必须保留游标,否则这两天永久漏补"
        assert not row.get("pending_buys"), "没有任何一笔真的入队"
        out = capsys.readouterr().out
        assert "[警告]" in out and "待下轮重试" in out
        assert "[完成]" not in out, "有失败不得仍宣称整轮完成"

    def test_partial_failure_also_preserves_cursor(self, qdii_store, monkeypatch, capsys):
        """一成一败:成功那笔留下,游标仍保留 —— 下轮靠幂等跳过已入队的,只补失败的。"""
        calls = {"n": 0}
        real = dca._enqueue_pending_buy

        def _flaky(item, **kw):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("第二笔炸")
            return real(item, **kw)

        monkeypatch.setattr(dca, "_enqueue_pending_buy", _flaky)
        monkeypatch.setattr(sys, "argv", ["dca_reconcile.py", "--execute"])
        assert dca.main() == 1
        row = next(r for r in _raw_rows(qdii_store) if r.get("code") == QDII_CODE)
        assert [e["buy_date"] for e in row["pending_buys"]] == ["2026-07-28"]
        assert row["dca_last"] == "2026-07-27", "有失败就不推进"
        assert "[警告]" in capsys.readouterr().out


class TestOvernightSkipsNavGate:
    """v1.9.28 codex round-3 P2:海外在途路径不用净值,不该被 NAV 网络门挡住。"""

    def test_enqueues_even_when_nav_upstream_fails(self, qdii_store, monkeypatch):
        def _boom(*a, **k):
            raise RuntimeError("上游 502")
        monkeypatch.setattr(dca, "FETCHER", SimpleNamespace(get_nav_range=_boom))
        monkeypatch.setattr(sys, "argv", ["dca_reconcile.py", "--execute"])
        assert dca.main() == 0
        row = next(r for r in _raw_rows(qdii_store) if r.get("code") == QDII_CODE)
        assert [e["buy_date"] for e in row["pending_buys"]] == ["2026-07-28", "2026-07-29"], \
            "净值上游故障不该让本版消除的延迟又回来"
        assert row["dca_last"] == "2026-07-29"


# ════════════════════════════════════════════════════════════════════════════
# 5. v1.9.28 codex round-4:脏 name 的市场分流(执行链)
# ════════════════════════════════════════════════════════════════════════════

BAD_NAME_INT = "111114"      # name=int  → 原判据抛 TypeError,整用户停摆
BAD_NAME_DICT = "111115"     # name=dict → `"全球" in {...}` 命中 key,误走高风险预判


def _bad_name_rows():
    """两条脏 name 行**都排在**正常定投基金前面 —— 整用户停摆时后面那只就补不上。"""
    return [
        {"code": BAD_NAME_INT, "name": 123, "shares": "10", "cost": "1.0000",
         "created": "2024-01-01", "history": [],
         "dca": {"amount": "300", "freq": "daily"}, "dca_last": CURSOR},
        {"code": BAD_NAME_DICT, "name": {"全球": "脏值"}, "shares": "10", "cost": "1.0000",
         "created": "2024-01-01", "history": [],
         "dca": {"amount": "300", "freq": "daily"}, "dca_last": CURSOR},
        {"code": DCA_CODE, "name": "沪深300指数", "shares": "100", "cost": "3.0000",
         "created": "2024-01-01", "history": [],
         "dca": {"amount": "300", "freq": "daily"}, "dca_last": CURSOR},
    ]


@pytest.fixture
def bad_name_store(env, monkeypatch):
    monkeypatch.setattr(dca, "FETCHER", SimpleNamespace(
        get_nav_range=lambda code, start, end: [{"date": d, "dwjz": D(v)} for d, v in NAV_ROWS]))
    s = UserStore("dave")
    s.ensure_dirs()
    with s.lock:
        s.save_funds(_bad_name_rows())
    return s


class TestDirtyNameMarketRouting:
    """codex round-4 P1:市场分流判据直接消费磁盘原 name,两种脏形态两种事故。"""

    def test_int_name_does_not_halt_the_whole_user(self, bad_name_store):
        """`"纳" in 123` 抛 TypeError,而这个判据原先在行级 try **之外** ——
        实测整个 `_process_user` 中断,排在后面的正常基金一只都不补。"""
        assert dca._process_user(bad_name_store, _args()) == 0
        rows = _raw_rows(bad_name_store)
        good = next(r for r in rows if r.get("code") == DCA_CODE)
        assert good["dca_last"] == "2026-05-21", "后续基金必须照常补录"
        assert [h.get("src") for h in good["history"]] == ["opening", "dca"]

    def test_dict_name_falls_back_to_domestic_not_overseas(self, bad_name_store):
        """`"全球" in {"全球": ...}` 命中的是 key —— 实测脏 dict name 直接走进
        **预判**路径入了在途队列。预判会凭空造买入,脏名不配拿到这份信任。"""
        dca._process_user(bad_name_store, _args())
        row = next(r for r in _raw_rows(bad_name_store) if r.get("code") == BAD_NAME_DICT)
        assert not row.get("pending_buys"), "脏 name 不得走海外预判入在途"
        assert [h.get("src") for h in row["history"]] == ["opening", "dca"], \
            "应回落境内事后确认口径(有净值才补),不是什么都不做"

    def test_dirty_names_preserved_on_disk(self, bad_name_store):
        """红线:脏字段原样保留,程序绝不擅自"修正"成字符串。"""
        dca._process_user(bad_name_store, _args())
        rows = {r.get("code"): r for r in _raw_rows(bad_name_store)}
        assert rows[BAD_NAME_INT]["name"] == 123
        assert rows[BAD_NAME_DICT]["name"] == {"全球": "脏值"}

    def test_dirty_name_first_run_never_backfills_before_enable(self, env, monkeypatch):
        """两轮执行链:市场未知首跑锚今天，随后只补锚点之后的官净日。

        第一轮把 NAV 上游设成必抛，顺带锁住“未知市场首跑不依赖 NAV 网络门”；
        若回归成境内取数，游标就不会落盘。
        """
        s = UserStore("erin")
        s.ensure_dirs()
        with s.lock:
            s.save_funds([{
                "code": QDII_CODE, "name": 123, "shares": "100", "cost": "3.0000",
                "created": "2024-01-01", "history": [],
                "dca": {"amount": "200", "freq": "daily"},
            }])

        monkeypatch.setattr(dca, "today_bjt", lambda: date(2026, 7, 29))
        monkeypatch.setattr(
            dca, "FETCHER",
            SimpleNamespace(get_nav_range=lambda *a, **k: (_ for _ in ()).throw(
                RuntimeError("未知市场首跑不应抓 NAV"))))
        assert dca._process_user(s, _args()) == 0
        row = _raw_rows(s)[0]
        assert row["dca_last"] == "2026-07-29"
        assert row["history"] == []

        monkeypatch.setattr(dca, "today_bjt", lambda: date(2026, 7, 31))
        monkeypatch.setattr(dca, "FETCHER", SimpleNamespace(
            get_nav_range=lambda *a, **k: [
                {"date": "2026-07-29", "dwjz": D("6.2")},
                {"date": "2026-07-30", "dwjz": D("6.3")},
            ]))
        assert dca._process_user(s, _args()) == 0
        row = _raw_rows(s)[0]
        assert [(h["date"], h.get("src")) for h in row["history"]] == [
            ("2024-01-01", "opening"), ("2026-07-30", "dca")]
        assert all(h["date"] != "2026-07-28" for h in row["history"])
