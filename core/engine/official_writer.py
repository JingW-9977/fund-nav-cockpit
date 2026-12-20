"""官净流写权模式的写入流水线(阶段 C 写权批次 W3 / W5;任务书 §4.1、§8)。

写权模式(`FC_OFFICIAL_STREAM=1`)下,官净流的调度线程抓到一份可用的官方净值(已排除上游回退与涨跌幅待补)后调
`OfficialWriter.handle()`;本模块按基金串行执行,完整周期不再做这几步(见 `core.engine.official_mode`):

1. **先记**:官方事实相对盘上有变化(新净值日、同日更正、改回原值)且过了日期单调守卫,先在持久待办里原子记下
   首次可入账时刻、官方事实、改写前的盘上事实和相关账户(`official_write_journal`)。
2. **官方净值**:经缓存分片版本核对写回 `actual`;冲突就重读重做,绝不覆盖别人的新写入。
3. **入账账本**:以首次可入账的北京日期归日(跨午夜按首次可入账那天,大哥 12-20 定);失败抛出、下轮续做。
4. **到期结算**:逐账户在锁内重读资金表结算到期项(`LiveMonitorEngine.settle_codes`);精确净值暂缺的按
   1 / 2 / 5 / 15 / 30 分钟、之后每小时重试,北京零点和新官净都从头起;同日同额两笔各自结算,不合并。
5. **误差配对**:用盘上已写入的官净配对待配槽(`LiveMonitorEngine.pair_official`),与周期原路径逐表等价。
6. **通知页面**:锁外发 `official_events.publish`;页面重建按盘上事实,通知丢了也不会让旧结果盖住新值。

每步核实后单独在待办里打勾;进程重启后从盘上未完成的事件续做,已完成的步骤不重做,重复观测不新增流水、
不重复计误差。另有两项定时工作(`tick()`):到期结算扫描(北京零点、启动、资金表变化、重试到期)与官方净值
有效期续期(`actual` 有 4 小时有效期,周期不再续,由这里按盘上原值续期,与上游是否可达无关)。

本模块不导入 web;页面通知经注入的 `publish`。
"""
from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from decimal import Decimal

from core import config, fund_sanitizer, hk_mutual, mutual_identity, mutual_trades, nav_confirm_log
from core.data import FETCHER
from core.engine import official_events
from core.engine import official_write_journal as owj
from core.engine.monitor import (
    SETTLE_OK, LiveMonitorEngine, _cache_actual, apply_official, settle_wait_reason,
)
from core.timeutil import parse_ymd, today_bjt
from core.valuation import evaluation, official_guard

logger = logging.getLogger(__name__)

FACT_FIELDS = ("date", "nav", "rate", "base_nav", "base_date")
CAS_ATTEMPTS = 3
TICK_MIN_INTERVAL_SECONDS = 30.0
KEEPALIVE_SWEEP_SECONDS = 600.0
# 官方净值有效期 4 小时(`cache_schema.ACTUAL`);盘上时间戳旧于此值就续期,留足两次扫描的余量。
KEEPALIVE_AGE_SECONDS = 2 * 3600.0
TASK_RESUME_SECONDS = 60.0


def _plain(value):
    if isinstance(value, Decimal):
        return format(value, "f")
    return value


def _number(value):
    """数值按值比较(1.1 与 1.1000、Decimal 与字符串同值视为相同);读不懂的原样参与比较。"""
    if isinstance(value, bool) or value is None:
        return value
    try:
        number = Decimal(str(value).strip())
    except Exception:  # noqa: BLE001
        return value
    if not number.is_finite():
        return str(value)
    return format(number.normalize(), "f") if number != 0 else "0"


def facts(act) -> dict | None:
    """官方事实的比较口径:只看净值日、净值、涨跌幅、前值和前值日(与影子同一组字段),日期规范成 YYYY-MM-DD、
    数值按值比较,同一份官净换个写法不算新事件。"""
    if not isinstance(act, Mapping):
        return None
    out = {}
    for key in FACT_FIELDS:
        value = act.get(key)
        out[key] = (_ymd(value) or value) if key in ("date", "base_date") else _number(value)
    return out


def _ymd(value) -> str:
    parsed = parse_ymd(value)
    return parsed.strftime("%Y-%m-%d") if parsed is not None else ""


class OfficialWriter:
    """写权模式的写入流水线。线程安全:同一基金的全部写入串行,不同基金可并发。"""

    def __init__(self, *, journal: owj.Journal | None = None, engine: LiveMonitorEngine | None = None,
                 wall: Callable[[], float] = time.time, today: Callable[[], str] | None = None,
                 fetch_settle_nav=None, before_request: Callable[[], bool] | None = None,
                 publish: Callable[[official_events.OfficialWritten], None] = official_events.publish,
                 stores: Callable[[], Iterable] | None = None):
        self._journal = journal or owj.Journal()
        self._engine = engine or LiveMonitorEngine()
        self._wall = wall
        self._today_fn = today
        self._fetch_settle_nav = fetch_settle_nav or FETCHER.get_settle_nav
        self._before_request = before_request
        self._publish = publish
        self._stores_fn = stores
        self._gen: int | None = None
        self._unavailable: str | None = None
        self._guard = threading.Lock()
        self._code_locks: dict[str, threading.Lock] = {}
        self._tick_lock = threading.Lock()
        self._last_tick = None
        self._last_keepalive = None
        self._last_resume = None
        self._sweep_day = None
        self._funds_identities: dict[str, object] = {}
        self._counters: dict[str, int] = {}

    # ── 生命周期 ────────────────────────────────────────────────────
    def start(self) -> bool:
        """登记为唯一写者。待办读不出来时不写任何东西,报告不可用。"""
        try:
            self._gen = self._journal.claim(pid=os.getpid(), now=self._wall())
        except owj.JournalUnreadable as exc:
            self._unavailable = f"journal_unreadable: {exc}"
            logger.error("官净流写权不可用:待办文件读不出来,保留原件、停止写入(%s)", exc)
            return False
        except Exception as exc:  # noqa: BLE001
            self._unavailable = f"claim_failed: {exc}"
            logger.error("官净流写权不可用:登记写者失败(%s)", exc)
            return False
        self._unavailable = None
        logger.info("官净流写权已登记,写者代次 %s", self._gen)
        return True

    def stop(self) -> None:
        gen, self._gen = self._gen, None
        if gen is None:
            return
        try:
            self._journal.release(gen, now=self._wall())
        except Exception as exc:  # noqa: BLE001
            logger.warning("官净流写权停止时标停失败(下次启动记缺口): %s", exc)

    def available(self) -> bool:
        return self._gen is not None and self._unavailable is None

    def stats(self) -> dict:
        with self._guard:
            return {"gen": self._gen, "unavailable": self._unavailable, **self._counters}

    def _count(self, key: str, n: int = 1) -> None:
        with self._guard:
            self._counters[key] = self._counters.get(key, 0) + n

    def _code_lock(self, code: str) -> threading.Lock:
        with self._guard:
            lock = self._code_locks.get(code)
            if lock is None:
                lock = self._code_locks[code] = threading.Lock()
            return lock

    def _today(self) -> str:
        if self._today_fn is not None:
            return self._today_fn()
        return today_bjt().strftime("%Y-%m-%d")

    def _stores(self) -> list:
        if self._stores_fn is not None:
            return list(self._stores_fn())
        from core.user_store import iter_user_stores
        return iter_user_stores()

    def _transact(self, fn):
        if self._gen is None:
            raise owj.StaleWriter("写权未登记")
        try:
            return self._journal.transact(self._gen, fn)
        except owj.StaleWriter:
            self._unavailable = "stale_writer"
            self._gen = None
            logger.error("官净流写者代次已被取代,本进程停止写入")
            raise
        except owj.JournalUnreadable as exc:
            self._unavailable = f"journal_unreadable: {exc}"
            logger.error("官净流待办文件读不出来,停止写入: %s", exc)
            raise

    # ── 一次官净观测 ────────────────────────────────────────────────
    def handle(self, code: str, act: Mapping, *, owners: Iterable[str] = (), name: str | None = None,
               source=official_guard.SOURCE_NETWORK) -> dict:
        """处理一份已排除回退与涨跌幅待补的官净。返回本次结果摘要(测试与统计用)。"""
        if not self.available():
            self._count("skipped_unavailable")
            return {"status": "unavailable"}
        with self._code_lock(code):
            now = self._wall()
            today = self._today()
            if not official_guard.basic_valid(act, parse_ymd(today)):
                self._count("invalid_fetch")
                return {"status": "invalid"}
            view = config.load_cache_view((code,))
            current = _cache_actual(view, code)
            if facts(current) == facts(act):
                # 与盘上相同(重复到达):不开新事件;只把这只基金尚未完成的事件续做。
                self._resume_code(code)
                return {"status": "unchanged"}
            decision = official_guard.decide(current, act, from_network=source == official_guard.SOURCE_NETWORK,
                                             today=parse_ymd(today))
            if not decision.accept:
                self._count("guard_rejected")
                return {"status": "rejected", "reason": decision.reason}
            try:
                shard = {"version": view.versions.get(code), "identity": repr(view.file_identities.get(code))}
                task = self._open_task(code, act, prior=current, owners=owners, now=now, shard=shard)
            except (owj.StaleWriter, owj.JournalUnreadable):
                return {"status": "unavailable"}         # 记不下就不写(已报警并停写)
            result = self._run_task(task, name=name, source=source)
            return {"status": "written" if result else "pending", "task": task["id"]}

    def _open_task(self, code, act, *, prior, owners, now, shard=None) -> dict:
        """原子登记事件(幂等):同一事件已登记则原样返回,首次可入账时刻不被后来的重试改写。"""
        nav_date = _ymd(act.get("date"))
        act_sig = owj.facts_sig(facts(act))
        prior_sig = owj.facts_sig(facts(prior))
        tid = owj.task_id(code, nav_date, act_sig, prior_sig)

        def apply(data):
            tasks = data["tasks"]
            if tid not in tasks:
                tasks[tid] = {
                    "code": code, "nav_date": nav_date, "act": _jsonable(act), "prior": facts(prior),
                    "act_sig": act_sig, "prior_sig": prior_sig,
                    "eligible_at": now, "eligible_day": owj.beijing_day(now),
                    "accounts": sorted(set(owners)), "shard": shard, "steps": {step: None for step in owj.STEPS},
                    "created_gen": self._gen, "updated_at": now, "attempts": 0, "last_error": None,
                }
            return dict(tasks[tid], id=tid)

        return self._transact(apply)

    # ── 续做 ────────────────────────────────────────────────────────
    def _resume_code(self, code: str) -> None:
        try:
            data = self._journal.read()
        except owj.JournalUnreadable as exc:
            self._unavailable = f"journal_unreadable: {exc}"
            logger.error("官净流待办文件读不出来,停止写入: %s", exc)
            return
        for task in owj.Journal.open_tasks(data, code):
            self._run_task(task)

    def resume_all(self) -> int:
        """启动与定时:盘上全部未完成事件逐只续做。返回续做的事件数。"""
        if not self.available():
            return 0
        try:
            data = self._journal.read()
        except owj.JournalUnreadable:
            return 0
        tasks = owj.Journal.open_tasks(data)
        for task in tasks:
            with self._code_lock(task["code"]):
                self._run_task(task)
        return len(tasks)

    # ── 步骤 ────────────────────────────────────────────────────────
    def _mark(self, task, step, status=owj.STEP_DONE, *, error=None, extra=None):
        now = self._wall()

        def apply(data):
            record = data["tasks"].get(task["id"])
            if record is None:
                return None
            if status is not None:
                record["steps"][step] = status
            record["updated_at"] = now
            if error is not None:
                record["attempts"] = int(record.get("attempts", 0)) + 1
                record["last_error"] = str(error)[:200]
            if extra:
                record.setdefault("extra", {}).update(extra)
            return dict(record, id=task["id"])

        updated = self._transact(apply)
        if updated is not None:
            task["steps"] = updated["steps"]
        return updated

    def _run_task(self, task: dict, *, name=None, source=official_guard.SOURCE_NETWORK) -> bool:
        """按顺序补做没完成的步骤;任何一步失败就停在那里,留给下一次续做。返回是否全部完成。"""
        code = task["code"]
        act = task["act"]
        steps = task["steps"]
        kinds, funds_changed = set(), set()
        try:
            if steps.get("actual") is None:
                outcome = self._step_actual(code, act, source=source)
                if outcome == "superseded":
                    for step in owj.STEPS:
                        if steps.get(step) is None:
                            self._mark(task, step, owj.STEP_SKIPPED, extra={"reason": "superseded"})
                    self._count("tasks_superseded")
                    return True
                if outcome != "done":
                    self._mark(task, "actual", None, error=outcome)
                    return False
                kinds.add("actual")
                self._mark(task, "actual")
            if steps.get("ledger") is None:
                self._step_ledger(code, task)
                kinds.add("ledger")
                self._mark(task, "ledger")
            if steps.get("settle") is None:
                changed = self.settle_code(code, reason="official", event_sig=task["act_sig"])
                funds_changed |= changed
                if changed:
                    kinds.add("settle")
                self._mark(task, "settle")
            if steps.get("pair") is None:
                if self._step_pair(code, name=name):
                    kinds.add("pair")
                self._mark(task, "pair")
            if steps.get("notify") is None:
                owners = set(task.get("accounts") or ()) | funds_changed
                self._publish(official_events.OfficialWritten(
                    owners=frozenset(owners), codes=frozenset({code}), kinds=frozenset(kinds or {"actual"}),
                    funds_changed=frozenset(funds_changed), nav_dates={code: task["nav_date"]}, at=self._wall(),
                ))
                self._mark(task, "notify")
        except (owj.StaleWriter, owj.JournalUnreadable):
            return False
        except Exception as exc:  # noqa: BLE001 — 单只失败留待续做,不连累别的基金
            self._count("step_errors")
            logger.warning("官净流写入 %s 未完成,稍后续做: %s", code, exc)
            pending = next((step for step in owj.STEPS if steps.get(step) is None), "notify")
            try:
                self._mark(task, pending, None, error=exc)
            except Exception:  # noqa: BLE001 — 记不下错误不影响续做
                pass
            return False
        self._count("tasks_completed")
        return True

    def _step_actual(self, code, act, *, source) -> str:
        """经版本核对写回官净。返回 done / superseded / conflict / commit_failed / rejected。"""
        target = facts(act)
        for _ in range(CAS_ATTEMPTS):
            view = config.load_cache_view((code,))
            current = _cache_actual(view, code)
            if facts(current) == target:
                return "done"                         # 已写成(崩溃前写成,或重复执行)
            entry = view.setdefault(code, {})
            # 有效期时间戳按真实墙钟记(读取方按 `time.time()` 判过期);事件时刻另用注入的时钟。
            decision = apply_official(entry, current, _restore_act(act), source=source,
                                      today=parse_ymd(self._today()), now=time.time())
            if not decision.accept:
                # 盘上已是更新的净值日(被后来的事件取代)或候选不再可接受:本事件不再写。
                return "superseded"
            conflicts = config.save_cache(view)
            if conflicts is None or getattr(view, "commit_failed", False):
                return "commit_failed"
            if code not in conflicts:
                check = _cache_actual(config.load_cache_view((code,)), code)
                if facts(check) == target:
                    return "done"
            self._count("cas_conflicts")
        return "conflict"

    def _step_ledger(self, code, task) -> None:
        act = _restore_act(task["act"])
        today = self._today()
        nav_confirm_log.observe_codes({code: act}, today_iso=today, booked_days={code: task["eligible_day"]})

    def _step_pair(self, code, *, name=None) -> bool:
        """盘上官净配对待配槽;没有可配的就是空操作。返回是否写了误差表。"""
        for _ in range(CAS_ATTEMPTS):
            view = config.load_cache_view((code,))
            entry = view.get(code)
            act = _cache_actual(view, code) if hk_mutual.is_mutual(code) else (entry or {}).get("actual")
            if not isinstance(entry, dict) or not official_guard.basic_valid(act, parse_ymd(self._today())):
                return False
            if hk_mutual.is_mutual(code) and mutual_identity.price_only(code, entry.get("actual")):
                return False
            evaluation.ensure_candidate_formula_versions(entry)
            paired = LiveMonitorEngine.pair_official(entry, code=code, name=name or self._row_name(code), act=act)
            conflicts = config.save_cache(view)
            if conflicts is None or getattr(view, "commit_failed", False):
                raise RuntimeError("误差配对保存失败")
            if code not in conflicts:
                return bool(paired)
            self._count("cas_conflicts")
        raise RuntimeError("误差配对多次版本冲突")

    def _row_name(self, code) -> str | None:
        for store in self._stores():
            try:
                table = store.load_funds_table()
            except Exception:  # noqa: BLE001
                continue
            for row in getattr(table, "views", None) or getattr(table, "rows", ()):
                if isinstance(row, Mapping) and row.get("code") == code and row.get("name"):
                    return row.get("name")
        return None

    # ── 结算 ────────────────────────────────────────────────────────
    def settle_code(self, code: str, *, reason: str, event_sig: str | None = None) -> set:
        """逐账户结算这只基金的到期项。返回本次实际写了 funds.json 的账户。精确净值暂缺的登记重试。"""
        changed: set = set()
        waiting: dict[str, str] = {}
        today8 = self._today().replace("-", "")
        for store in self._stores():
            try:
                table = store.load_funds_table()
            except Exception as exc:  # noqa: BLE001
                logger.warning("官净流结算读取资金表失败 %s: %s", getattr(store, "username", "?"), exc)
                continue
            if table.status != config.FUNDS_STATUS_OK:
                continue
            rows = [row for row in table.writable if isinstance(row, dict) and row.get("code") == code]
            if not rows or not any(_has_pending(row) for row in rows):
                continue
            view = config.load_cache_view((code,))
            exact = self._exact_navs(rows, view)
            # 与周期同口径:互认份额取价前读到的订单队列,锁内队列变了(期间被更正)该只延后。
            prior = {row["code"]: _mutual_orders(row) for row in rows} if hk_mutual.is_mutual(code) else None
            outcome = self._engine.settle_codes(store, {code}, view, exact, prior_orders=prior)
            if outcome.saved:
                changed.add(store.username)
            act = _cache_actual(view, code)
            nav_day = (_ymd((act or {}).get("date")) or "").replace("-", "")
            if outcome.status != SETTLE_OK or code in outcome.deferred:
                for day in _pending_days(rows):
                    waiting.setdefault(day, outcome.status if outcome.status != SETTLE_OK else "deferred")
                continue
            for row in outcome.writable:
                if isinstance(row, dict) and row.get("code") == code:
                    for day in _due_unsettled_days(code, row, today8, nav_day):
                        waiting.setdefault(day, "nav_missing")
        self._record_settle_waits(code, waiting, event_sig=event_sig)
        if changed:
            self._count("settled_accounts", len(changed))
        return changed

    def _exact_navs(self, rows, view) -> dict:
        need = self._engine._settle_navs_needed(rows, view)
        out = {}
        for (code, sd), settle_date in need.items():
            if self._before_request is not None and not self._before_request():
                continue
            try:
                if hk_mutual.is_mutual(code):
                    res = self._fetch_settle_nav(code, settle_date, report_mutual_gap=True)
                else:
                    res = self._fetch_settle_nav(code, settle_date)
            except Exception as exc:  # noqa: BLE001 — 取不到就留待重试
                logger.warning("官净流结算取精确净值失败 %s %s: %s", code, settle_date, exc)
                continue
            if isinstance(res, mutual_trades.MissingNav):
                out[(code, sd)] = res
            elif res:
                out[(code, sd)] = (str(res[0]).replace("-", ""), res[1])
        return out

    def _record_settle_waits(self, code, waiting: Mapping[str, str], *, event_sig) -> None:
        now = self._wall()
        if not waiting:
            try:
                existing = self._journal.read().get("settle", {})
            except owj.JournalUnreadable:
                return
            if not any(item.get("code") == code and item.get("done_at") is None for item in existing.values()):
                return

        def apply(data):
            items = data["settle"]
            for key, item in items.items():
                if item.get("code") == code and item.get("done_at") is None and item.get("trade_day") not in waiting:
                    item["done_at"] = now
            for day, why in waiting.items():
                key = f"{code}|{day}"
                item = items.setdefault(key, {"code": code, "trade_day": day})
                item.pop("done_at", None)
                owj.settle_item_failed(item, now, code_event_sig=event_sig if event_sig else item.get("reset_sig"),
                                       error=why)

        self._transact(apply)

    def _settle_due_items(self, now: float) -> None:
        try:
            data = self._journal.read()
        except owj.JournalUnreadable:
            return
        codes = sorted({item["code"] for item in data.get("settle", {}).values()
                        if owj.settle_item_due(item, now)})
        for code in codes:
            with self._code_lock(code):
                changed = self.settle_code(code, reason="retry")
            if changed:
                self._notify_settle(code, changed)

    def sweep_settlements(self, *, reason: str, only_owners: set | None = None) -> None:
        """全账户扫一遍有待结算项的基金并尝试结算(北京零点、启动、资金表变化)。"""
        codes = set()
        for store in self._stores():
            if only_owners is not None and store.username not in only_owners:
                continue
            try:
                table = store.load_funds_table()
            except Exception:  # noqa: BLE001
                continue
            if table.status != config.FUNDS_STATUS_OK:
                continue
            for row in table.writable:
                if isinstance(row, dict) and isinstance(row.get("code"), str) and _has_pending(row):
                    codes.add(row["code"])
        for code in sorted(codes):
            with self._code_lock(code):
                changed = self.settle_code(code, reason=reason)
            if changed:
                self._notify_settle(code, changed)

    def _notify_settle(self, code, owners) -> None:
        self._publish(official_events.OfficialWritten(
            owners=frozenset(owners), codes=frozenset({code}), kinds=frozenset({"settle"}),
            funds_changed=frozenset(owners), nav_dates={}, at=self._wall(),
        ))

    # ── 定时 ────────────────────────────────────────────────────────
    def tick(self, codes: Iterable[str] = ()) -> None:
        """官净流调度线程旁路定时调用(不持官净流的锁)。"""
        if not self.available() or not self._tick_lock.acquire(blocking=False):
            return
        try:
            now = self._wall()
            if self._last_tick is not None and now - self._last_tick < TICK_MIN_INTERVAL_SECONDS:
                return
            self._last_tick = now
            if self._last_resume is None or now - self._last_resume >= TASK_RESUME_SECONDS:
                self._last_resume = now
                self.resume_all()
            today = self._today()
            if self._sweep_day != today:
                # 启动后第一拍与每个北京零点:到期项(交易日次日零点起可结算,含周末)全账户扫一遍。
                self._sweep_day = today
                self.sweep_settlements(reason="midnight_or_start")
            else:
                changed = self._funds_changed_owners()
                if changed:
                    self.sweep_settlements(reason="funds_changed", only_owners=changed)
            self._settle_due_items(now)
            if self._last_keepalive is None or now - self._last_keepalive >= KEEPALIVE_SWEEP_SECONDS:
                self._last_keepalive = now
                self.keepalive(codes)
        except (owj.StaleWriter, owj.JournalUnreadable):
            pass
        except Exception as exc:  # noqa: BLE001
            self._count("tick_errors")
            logger.warning("官净流写权定时工作异常: %s", exc)
        finally:
            self._tick_lock.release()

    def _funds_changed_owners(self) -> set:
        changed = set()
        for store in self._stores():
            try:
                stamp = config._funds_file_identity(store.funds_file)
            except Exception:  # noqa: BLE001
                continue
            previous = self._funds_identities.get(store.username, _MISSING)
            self._funds_identities[store.username] = stamp
            if previous is not _MISSING and previous != stamp:
                changed.add(store.username)
        return changed

    def keepalive(self, codes: Iterable[str], *, now: float | None = None) -> int:
        """盘上官净时间戳快到有效期的,按盘上原值续期(不改净值本身)。返回续期只数。

        有效期按真实墙钟判(与读取方 `load_cache_view` 同口径),`now` 缺省取 `time.time()`。"""
        now = time.time() if now is None else now
        codes = sorted({c for c in codes if isinstance(c, str)})
        if not codes:
            return 0
        raw = config.load_cache_raw_view(codes)
        due = []
        for code in codes:
            entry = raw.get(code)
            if not isinstance(entry, Mapping) or not isinstance(entry.get("actual"), Mapping):
                continue
            ts = entry.get("actual_ts")
            if not isinstance(ts, (int, float)) or isinstance(ts, bool) or now - ts >= KEEPALIVE_AGE_SECONDS:
                due.append(code)
        renewed = 0
        for code in due:
            with self._code_lock(code):
                view = config.load_cache_view((code,))
                entry = view.get(code)
                if not isinstance(entry, dict) or not isinstance(entry.get("actual"), Mapping):
                    # 已过有效期被清掉:不续期、不补造,等下一次抓到官净重新写回。
                    self._count("keepalive_expired")
                    continue
                entry["actual_ts"] = now
                conflicts = config.save_cache(view)
                if conflicts is not None and code not in conflicts and not getattr(view, "commit_failed", False):
                    renewed += 1
        if renewed:
            self._count("keepalive_renewed", renewed)
        return renewed


_MISSING = object()


def _jsonable(act: Mapping) -> dict:
    return {key: _plain(value) for key, value in dict(act).items()}


def _restore_act(act: Mapping) -> dict:
    """待办里存的是可 JSON 的官净,还原成缓存里的类型(净值类字段用 Decimal)。"""
    out = dict(act)
    for key in ("nav", "base_nav", "ljjz"):
        value = out.get(key)
        if isinstance(value, str):
            try:
                out[key] = Decimal(value)
            except Exception:  # noqa: BLE001
                pass
    return out


def _mutual_orders(row):
    return (fund_sanitizer.container_entries(row, fund_sanitizer.FIELD_PENDING_SELLS),
            fund_sanitizer.container_entries(row, fund_sanitizer.FIELD_PENDING_BUYS))


def _has_pending(row) -> bool:
    sells, _ = fund_sanitizer.container_entries(row, fund_sanitizer.FIELD_PENDING_SELLS)
    buys, _ = fund_sanitizer.container_entries(row, fund_sanitizer.FIELD_PENDING_BUYS)
    return bool(sells or buys or row.get("pending_sell"))


def _pending_entries(row):
    sells, ok_sells = fund_sanitizer.container_entries(row, fund_sanitizer.FIELD_PENDING_SELLS)
    buys, ok_buys = fund_sanitizer.container_entries(row, fund_sanitizer.FIELD_PENDING_BUYS)
    for entries, ok, key in ((sells, ok_sells, "sell_date"), (buys, ok_buys, "buy_date")):
        if not ok:
            continue
        for entry in entries:
            if isinstance(entry, dict):
                day = parse_ymd(entry.get(key))
                if day is not None:
                    yield entry, day.strftime("%Y%m%d")


def _pending_days(rows) -> set:
    return {day for row in rows for _, day in _pending_entries(row)}


def _due_unsettled_days(code, row, today8: str, nav_day: str) -> set:
    """结算后仍挂着、但按日期已可结算的交易日(精确净值暂缺等):这些要按梯度重试。"""
    out = set()
    for entry, day in _pending_entries(row):
        if settle_wait_reason(today8, day, nav_day):
            continue
        if not mutual_trades.can_settle(code, entry):
            continue
        out.add(day)
    return out
