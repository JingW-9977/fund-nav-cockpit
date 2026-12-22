"""官净流写权模式的写入流水线(阶段 C 写权批次 W3 / W5;任务书 §4.1、§8)。

写权模式(`FC_OFFICIAL_STREAM=1`)下,官净流的调度线程抓到一份可用的官方净值(已排除上游回退与涨跌幅待补)后调
`OfficialWriter.handle()`;本模块按基金串行执行,完整周期不再做这几步(见 `core.engine.official_mode`):

1. **先记**:官方事实相对盘上有变化(新净值日、同日更正、改回原值、分红 / 累计净值 / 历史窗口 / 互认逐日证据等
   任何业务字段变化)且过了日期单调守卫,先在持久待办里原子登记事件:按基金递增的序号、首次可入账时刻(取首次
   观测到这份官净的时刻,不受等锁或重试推迟)、官方事实、改写前的盘上事实和相关账户。同一变化重复投递复用尚未
   完成的同一事件;新事件把这只基金更早的未完成事件作废(被取代),恢复时不会把旧值写回。
2. **官方净值**:围栏内核实盘上仍是改写前的事实(或已是本事件的值),经缓存分片版本核对写回 `actual`;冲突就重读
   重做,绝不覆盖别人的新写入;写成后记为最后可信官净(日期守卫依据)。
3. **入账账本**:以首次可入账的北京日期归日(跨午夜按首次可入账那天,大哥 12-20 定)。
4. **到期结算**:入账依据已核实才结算。逐账户在锁内重读资金表结算到期项(`LiveMonitorEngine.settle_codes`);
   精确净值暂缺的按账户、订单逐笔按 1 / 2 / 5 / 15 / 30 分钟、之后每小时重试,北京零点和新官净都从头起;
   同日同额两笔各自结算,不合并。某个账户的某只基金结算抛异常时只登记它自己的补扫项(同一梯度),其它账户、其它
   基金和本事件的配对、通知照常进行;写者代次失效、待办不可读等全局异常仍整体停写。
5. **误差配对**:用盘上已写入的官净配对待配槽(`LiveMonitorEngine.pair_official`,与周期原路径逐表等价),
   再用已提交的官方值配对证据账本里等待中的预测。
6. **通知页面**:锁外发 `official_events.publish`;页面重建按盘上事实,通知丢了也不会让旧结果盖住新值。

**围栏**:每一步的业务提交都在 `Journal.fenced(gen)` 里做(持待办锁、核对写者代次、提交业务、写回回执),
接管(`claim`)取同一把锁,旧代不可能在新代登记之后再写任何正式数据。锁内不出网:精确结算净值先在锁外取好。

**续做**:进程重启后只续做每只基金的最新事件;续做前在围栏内核实盘上官净仍是该事件的前态或本值,否则作废。
重复观测不新增流水、不重复计误差。

本模块不导入 web;页面通知经注入的 `publish`。
"""
from __future__ import annotations

import copy
import logging
import os
import re
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from decimal import Decimal

from core import config, fund_sanitizer, hk_mutual, mutual_identity, mutual_trades, nav_confirm_log
from core.data import FETCHER, NAV_HISTORY_SESSION
from core.engine import official_events, official_fetch
from core.engine import official_write_journal as owj
from core.engine.monitor import (
    SETTLE_OK, SETTLE_SAVE_FAILED, SETTLE_TABLE_UNAVAILABLE, LiveMonitorEngine, _cache_actual, apply_official,
    settle_wait_reason,
)
from core.engine.official_write_journal import _number, _ymd, canon
from core.timeutil import parse_ymd, today_bjt
from core.valuation import evaluation, official_guard

logger = logging.getLogger(__name__)

CAS_ATTEMPTS = 3
TICK_MIN_INTERVAL_SECONDS = 30.0
TASK_RESUME_SECONDS = 60.0
PRUNE_INTERVAL_SECONDS = 6 * 3600.0
STOP_DRAIN_SECONDS = 5.0
# 账户 + 基金一级的补扫项(逐订单身份之外):读不到资金表或结算抛异常时登记,与订单共用重试梯度。
RESCAN = "rescan"
SETTLE_ERROR = "settle_error"
TABLE_UNREADABLE = "table_unreadable"
NAV_MISSING = "nav_missing"                 # 结算正常跑完，只是这几笔的精确净值还没到
# 这几种是出了故障，不是「净值还没到」的正常等待:登记项从第一次起记 `since`,供积压诊断判断持续多久。
_FAILURE_REASONS = frozenset({SETTLE_ERROR, TABLE_UNREADABLE, SETTLE_TABLE_UNAVAILABLE, SETTLE_SAVE_FAILED})


class _Superseded(Exception):
    """本事件已不是这只基金的最新事实(被更新的事件取代,或盘上官净已被改成别的值)。"""


class _Conflict(Exception):
    """缓存分片版本冲突:重读重做。"""


# ── 官方事实的规范化比较 ────────────────────────────────────────────
def _plain(value):
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, Mapping):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def _jsonable(act: Mapping) -> dict:
    return _plain(dict(act))


def _restore_act(act: Mapping) -> dict:
    """待办里存的是可 JSON 的官净,还原成缓存里的类型(净值类字段用 Decimal)。"""
    out = copy.deepcopy(dict(act))
    for key in ("nav", "base_nav", "ljjz", "prev_ljjz"):
        value = out.get(key)
        if isinstance(value, str):
            try:
                out[key] = Decimal(value)
            except Exception:  # noqa: BLE001
                pass
    return out


def booking_identity(act):
    """登记前重抓与登记后续做共用。补齐前日证据不推迟归日，改变入账依据的更正另计。"""
    fields = ("date", "nav", "base_date", "base_nav", "rate", mutual_identity.MUTUAL_DAYS_KEY)
    return canon({k: act.get(k) for k in fields}), nav_confirm_log.pnl_rate_basis(act)


class OfficialWriter:
    """写权模式的写入流水线。线程安全:同一基金的全部写入串行,不同基金可并发;正式提交全部在围栏内。"""

    def __init__(self, *, journal: owj.Journal | None = None, engine: LiveMonitorEngine | None = None,
                 wall: Callable[[], float] = time.time, today: Callable[[], str] | None = None,
                 fetch_settle_nav=None, before_request: Callable[[], bool] | None = None,
                 publish: Callable[[official_events.OfficialWritten], None] = official_events.publish,
                 stores: Callable[[], Iterable] | None = None, pair_evidence=None):
        self._journal = journal or owj.Journal()
        self._engine = engine or LiveMonitorEngine()
        self._wall = wall
        self._today_fn = today
        self._fetch_settle_nav = fetch_settle_nav or self._request_settle_nav
        self._before_request = before_request
        self._publish = publish
        self._stores_fn = stores
        self._pair_evidence = pair_evidence
        self._gen: int | None = None
        self._unavailable: str | None = None
        self._guard = threading.Lock()
        self._code_locks: dict[str, threading.Lock] = {}
        self._tick_lock = threading.Lock()
        self._active = 0
        self._active_cv = threading.Condition()
        self._stopping = False
        self._last_tick = None
        self._last_resume = None
        self._last_prune = None
        self._sweep_day = None
        self._funds_identities: dict[str, object] = {}
        self._rescan_owners: dict[str, dict] = {}
        self._evidence_swept = False
        self._counters: dict[str, int] = {}
        # 每拍末尾整体替换的积压读数,供日志与 /readyz 无锁读取。
        self._backlog: dict[str, float] = {}

    # ── 生命周期 ────────────────────────────────────────────────────
    def start(self) -> bool:
        """登记为唯一写者。待办读不出来或结构不合法时不写任何东西,报告不可用。"""
        try:
            self._gen = self._journal.claim(pid=os.getpid(), now=self._wall())
        except owj.JournalDataError as exc:
            self._on_fence_error(exc)
            return False
        except Exception as exc:  # noqa: BLE001
            self._unavailable = f"claim_failed: {exc}"
            logger.error("官净流写权不可用:登记写者失败(%s)", exc)
            return False
        self._unavailable = None
        self._stopping = False
        logger.info("官净流写权已登记,写者代次 %s", self._gen)
        return True

    def stop(self, timeout: float = STOP_DRAIN_SECONDS) -> None:
        """先拒绝新工作、等在途写入退出(有界),再在待办锁内标停:标停之后本代的任何围栏提交都会被拒。"""
        with self._active_cv:
            self._stopping = True
            deadline = time.monotonic() + timeout
            while self._active and time.monotonic() < deadline:
                self._active_cv.wait(timeout=max(0.0, deadline - time.monotonic()))
            still_active = self._active
        gen, self._gen = self._gen, None
        if still_active:
            logger.warning("官净流写权停止时仍有 %d 个写入在途;标停后它们的提交会被围栏拒绝", still_active)
        if gen is None:
            return
        try:
            self._journal.release(gen, now=self._wall())
        except Exception as exc:  # noqa: BLE001
            logger.warning("官净流写权停止时标停失败(下次启动记缺口): %s", exc)

    def available(self) -> bool:
        return self._gen is not None and self._unavailable is None and not self._stopping

    def stats(self) -> dict:
        with self._guard:
            return {"gen": self._gen, "unavailable": self._unavailable, **self._counters, **self._backlog}

    def backlog(self) -> dict:
        """最近一拍的结算积压(不取锁、不做 IO):在等的订单、失败待补扫的项数与其中最早的失败时刻等。"""
        return dict(self._backlog)

    def _count(self, key: str, n: int = 1) -> None:
        with self._guard:
            self._counters[key] = self._counters.get(key, 0) + n

    def _enter(self) -> bool:
        with self._active_cv:
            if self._stopping or self._gen is None or self._unavailable is not None:
                return False
            self._active += 1
            return True

    def _exit(self) -> None:
        with self._active_cv:
            self._active -= 1
            self._active_cv.notify_all()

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

    def _fenced(self):
        gen = self._gen
        if gen is None:
            raise owj.StaleWriter("写权未登记")
        return self._journal.fenced(gen)

    def _on_fence_error(self, exc) -> None:
        if isinstance(exc, owj.StaleWriter):
            self._unavailable = "stale_writer"
            self._gen = None
            logger.error("官净流写者代次已被取代或已标停,本进程停止写入")
        elif isinstance(exc, owj.JournalWriteInvalid):
            self._unavailable = f"journal_write_invalid: {exc}"
            logger.error("官净流待写数据不合法,保留原件、停止写入: %s", exc)
        elif isinstance(exc, owj.JournalUnreadable):
            self._unavailable = f"journal_unreadable: {exc}"
            logger.error("官净流待办文件读不出来或结构不合法,停止写入: %s", exc)

    def _read_journal(self) -> dict | None:
        try:
            return self._journal.read()
        except owj.JournalUnreadable as exc:
            self._on_fence_error(exc)
            return None

    # ── 一次官净观测 ────────────────────────────────────────────────
    def handle(self, code: str, act: Mapping, *, owners: Iterable[str] = (), name: str | None = None,
               source=official_guard.SOURCE_NETWORK, observed_at: float | None = None) -> dict:
        """处理一份已排除回退与涨跌幅待补的官净。`observed_at` 是首次观测到这份官净的墙钟时刻(缺省为现在),
        决定首次可入账日;等基金锁、登记重试都不推迟它。返回本次结果摘要。"""
        if not self._enter():
            self._count("skipped_unavailable")
            return {"status": "unavailable"}
        try:
            observed = self._wall() if observed_at is None else observed_at
            with self._code_lock(code):
                return self._handle_locked(code, act, owners=owners, name=name, source=source, observed=observed)
        except (owj.StaleWriter, owj.JournalDataError) as exc:
            self._on_fence_error(exc)
            return {"status": "unavailable"}
        finally:
            self._exit()

    def _handle_locked(self, code, act, *, owners, name, source, observed) -> dict:
        today = self._today()
        if not official_guard.basic_valid(act, parse_ymd(today)):
            self._count("invalid_fetch")
            return {"status": "invalid"}
        raw = config.load_cache_raw_view((code,))
        raw_entry = raw.get(code) if isinstance(raw.get(code), Mapping) else {}
        disk_raw = raw_entry.get("actual") if isinstance(raw_entry.get("actual"), Mapping) else None
        disk = _cache_actual(raw, code)
        act, source = self._merge_disk_rate(disk, act, source)
        data = self._read_journal()
        if data is None:
            return {"status": "unavailable"}
        head = owj.head_task(data, code)
        trusted = (data["codes"].get(code) or {}).get("trusted")
        # 不论缓存有无、与本次是否相同，可信水位都独立生效。
        if trusted and _ymd(act["date"]) < _ymd(trusted["date"]):
            self._count("guard_rejected")
            return {"status": "rejected", "reason": "older_than_trusted"}
        if canon(act) == canon(disk_raw):
            # 与盘上相同(重复到达):同一变化的最新事件还没做完就续做;上游又回到盘上这份(最新事件是别的值、还没写成)
            # 就作废那个事件,不再续写。之后核一次入账与配对是否已跟上(首次接管等),并记下最后可信官净。
            if head is not None and not owj.finished(head):
                if head["act_sig"] == owj.facts_sig(canon(act)):
                    ok = self._run_task(head, name=name, source=source)
                    return {"status": "written" if ok else "pending", "task": head["id"]}
                self._supersede([head["id"]], reason="upstream_reverted")
            if canon(trusted) != canon(disk_raw):
                self._remember_trusted(code, disk_raw)
            if self._needs_repair(code, act):
                task = self._register(code, act, prior=disk_raw, owners=owners, eligible_at=observed,
                                      shard=None, repair=True)
                ok = self._run_task(task, name=name, source=source)
                return {"status": "repaired" if ok else "pending", "task": task["id"]}
            return {"status": "unchanged"}
        baseline = disk if disk is not None else (_restore_act(trusted) if trusted else None)
        decision = official_guard.decide(baseline, act, from_network=source == official_guard.SOURCE_NETWORK,
                                         today=parse_ymd(today))
        if not decision.accept:
            self._count("guard_rejected")
            return {"status": "rejected", "reason": decision.reason}
        view = config.load_cache_view((code,))
        shard = {"version": view.versions.get(code), "identity": repr(view.file_identities.get(code))}
        task = self._register(code, act, prior=disk_raw, owners=owners, eligible_at=observed, shard=shard)
        ok = self._run_task(task, name=name, source=source)
        return {"status": "written" if ok else "pending", "task": task["id"]}

    def _remember_trusted(self, code, actual) -> None:
        """记下最后可信官净(首次接管时盘上已有、但待办里还没有):缓存里的官净以后即使缺失,日期守卫也有依据。"""
        now = self._wall()
        with self._fenced() as data:
            entry = data["codes"].setdefault(code, {"seq": 0, "head": None, "trusted": None, "trusted_at": None})
            if entry.get("trusted") and _ymd(actual["date"]) < _ymd(entry["trusted"]["date"]):
                raise _Superseded("older_than_trusted")
            entry["trusted"] = _jsonable(actual)
            entry["trusted_sig"] = owj.facts_sig(canon(actual))
            entry["trusted_at"] = now

    def _merge_disk_rate(self, disk, act, source):
        """涨跌幅待补宽限期结束仍缺涨幅时,沿用盘上同一笔净值的涨幅(与周期 `_poll_actual_nav` 同口径),
        其它日期的涨幅、历史窗口与冲突标记取本次响应;不同笔的不借。"""
        if (source == official_guard.SOURCE_NETWORK and act.get("rate") is None
                and official_fetch.same_nav_with_rate(disk, act)):
            self._count("rate_from_disk")
            # 唯一借用的涨幅已经核实；窗口和前日证据仍来自本次网络响应。
            return {**act, "rate": disk["rate"]}, source
        return act, source

    def _needs_repair(self, code, act) -> bool:
        """盘上官净与本次相同,但入账账本或误差配对还没跟上(首次接管、旧流程写了官净却没来得及入账等)。"""
        try:
            log = nav_confirm_log.load_log_view((code,))
            funds = log.get("funds") if isinstance(log, Mapping) else None
            plan = nav_confirm_log.plan_events(copy.deepcopy(dict(funds or {})), {code: dict(act)}, self._today())
            if plan.events_by_code.get(code) or plan.baseline.get(code) is not None:
                return True
        except Exception as exc:  # noqa: BLE001 — 核对失败不当作需要补写,下次观测再核
            logger.warning("官净流核对入账是否跟上失败 %s: %s", code, exc)
        view = config.load_cache_view((code,))
        entry = view.get(code)
        if isinstance(entry, dict):
            probe = copy.deepcopy(entry)
            act_now = _cache_actual(view, code) if hk_mutual.is_mutual(code) else probe.get("actual")
            if (official_guard.basic_valid(act_now, parse_ymd(self._today()))
                    and not (hk_mutual.is_mutual(code) and mutual_identity.price_only(code, probe.get("actual")))):
                evaluation.ensure_candidate_formula_versions(probe)
                before = copy.deepcopy(probe)
                LiveMonitorEngine.pair_official(probe, code=code, name=self._row_name(code), act=act_now)
                # 重标、作废、清理孤儿槽都可能没有新增配对日期。
                # 单纯缺槽提示不会改变样本，不值得为此开补核事件。
                for snapshot in (before, probe):
                    snapshot.pop("pending_missing_diag", None)
                return probe != before
        return False

    def _register(self, code, act, *, prior, owners, eligible_at, shard, repair=False) -> dict:
        """围栏内原子登记事件。同一变化重复投递复用尚未完成的同一事件;否则新序号,并作废这只基金更早的未完成事件。"""
        act_c, prior_c = canon(act), canon(prior)
        act_sig, prior_sig = owj.facts_sig(act_c), owj.facts_sig(prior_c)
        nav_date = _ymd(act.get("date"))
        now = self._wall()
        with self._fenced() as data:
            entry = data["codes"].setdefault(code, {"seq": 0, "head": None, "trusted": None, "trusted_at": None})
            head = owj.head_task(data, code)
            if (head is not None and not owj.finished(head) and head["act_sig"] == act_sig
                    and head["prior_sig"] == prior_sig and bool(head.get("repair")) == repair):
                return head
            changed = set()
            if head is not None and head["steps"]["notify"] != owj.STEP_DONE:
                changed = set(head.get("funds_changed", ())) | set(head.get("settling", ()))
                owners = set(owners) | set(head["accounts"])
                if (not owj.finished(head) and head["steps"]["ledger"] is None
                        and booking_identity(head["act"]) == booking_identity(act)):
                    eligible_at = head["eligible_at"]
            seq = entry["seq"] + 1
            tid = owj.task_id(code, seq)
            for other in data["tasks"].values():
                if other["code"] == code and not owj.finished(other):
                    self._skip_rest(other, "superseded_by:" + tid, now)
                    self._count("tasks_superseded")
            steps = {step: None for step in owj.STEPS}
            if repair:
                steps["actual"] = owj.STEP_DONE      # 盘上已是这份官净,只补入账 / 结算 / 配对
            data["tasks"][tid] = {
                "code": code, "seq": seq, "nav_date": nav_date, "act": _jsonable(act),
                "prior": _jsonable(prior) if prior is not None else None,
                "act_sig": act_sig, "prior_sig": prior_sig,
                "eligible_at": eligible_at, "eligible_day": owj.beijing_day(eligible_at),
                "accounts": sorted(set(owners)), "shard": shard, "steps": steps, "repair": repair,
                "funds_changed": sorted(changed), "settling": [],
                "created_gen": self._gen, "updated_at": now, "attempts": 0, "last_error": None,
            }
            entry["seq"], entry["head"] = seq, tid
            return dict(data["tasks"][tid], id=tid)

    # ── 续做 ────────────────────────────────────────────────────────
    def resume_all(self) -> int:
        """启动与定时:每只基金只续做最新事件;更早的未完成事件一律作废。返回续做的事件数。"""
        if not self._enter():
            return 0
        try:
            return self._resume_all_entered()
        except (owj.StaleWriter, owj.JournalDataError) as exc:
            self._on_fence_error(exc)
            return 0
        finally:
            self._exit()

    def _resume_all_entered(self) -> int:
        data = self._read_journal()
        if data is None:
            return 0
        codes = sorted({task["code"] for task in owj.open_tasks(data)} | set(data.get("settle_notify", {})))
        resumed = 0
        for code in codes:
            try:
                with self._code_lock(code):
                    resumed += self._resume_code(code)
            except (owj.StaleWriter, owj.JournalDataError):
                raise
            except Exception as exc:  # noqa: BLE001 — 待办原样保留到下一轮,不连累其它基金,也不挡住本拍的到期结算
                self._count("resume_errors")
                logger.warning("官净流续做 %s 未完成,稍后再试: %s: %s", code, type(exc).__name__, exc)
        return resumed

    def _resume_code(self, code) -> int:
        data = self._read_journal()
        if data is None:
            raise owj.JournalUnreadable("续做待办不可读")
        pending = data.get("settle_notify", {}).get(code)
        if pending:
            self._deliver_settle(code, pending)
        head = owj.head_task(data, code)
        stale = [t["id"] for t in owj.open_tasks(data, code) if head is None or t["id"] != head["id"]]
        if stale:
            self._supersede(stale, reason="older_event")
        if head is None or owj.finished(head):
            return 0
        self._run_task(head)
        return 1

    def _supersede(self, task_ids, *, reason) -> None:
        now = self._wall()
        notices = {}
        with self._fenced() as data:
            for tid in task_ids:
                task = data["tasks"].get(tid)
                if task is None or owj.finished(task):
                    continue
                # 直接作废时未必有新事件承接。将资金通知与作废回执一起转存，绝不再发布旧官净。
                owners = set(task.get("funds_changed", ())) | set(task.get("settling", ()))
                if owners:
                    code = task["code"]
                    self._queue_settle(data, code, owners)
                    notices.setdefault(code, set()).update(owners)
                    task["funds_changed"], task["settling"] = [], []
                self._skip_rest(task, reason, now)
                self._count("tasks_superseded")
        for code, owners in notices.items():
            self._deliver_settle(code, owners)

    # ── 步骤 ────────────────────────────────────────────────────────
    @staticmethod
    def _check_head(data, task) -> dict:
        """围栏内:本事件仍是这只基金的最新事件且未完成,否则作废。返回待办里的记录。"""
        record = data["tasks"].get(task["id"])
        entry = data["codes"].get(task["code"]) or {}
        if record is None or entry.get("head") != task["id"] or owj.finished(record):
            raise _Superseded("not_head")
        return record

    @staticmethod
    def _skip_rest(record, reason, now) -> None:
        for step in owj.STEPS:
            if record["steps"][step] is None:
                record["steps"][step] = owj.STEP_SKIPPED
        record.setdefault("extra", {})["superseded_reason"] = reason
        record["updated_at"] = now

    def _record_error(self, task, error) -> None:
        now = self._wall()
        try:
            with self._fenced() as data:
                record = data["tasks"].get(task["id"])
                if record is None:
                    return
                record["attempts"] = int(record.get("attempts", 0)) + 1
                record["last_error"] = str(error)[:200]
                record.setdefault("failed_since", now)       # 事件做完即离开未完成列表，不必清除
                record["updated_at"] = now
        except (owj.StaleWriter, owj.JournalDataError) as exc:
            self._on_fence_error(exc)
        except Exception:  # noqa: BLE001 — 记不下错误不影响续做
            pass

    def _run_task(self, task: dict, *, name=None, source=official_guard.SOURCE_NETWORK) -> bool:
        """按顺序补做没完成的步骤;任何一步失败就停在那里,留给下一次续做。返回是否全部完成(含作废)。"""
        code = task["code"]
        # 上一轮在资金表保存与回执之间中断时，宁可多刷新该账户一次。
        funds_changed = set(task.get("funds_changed", ())) | set(task.get("settling", ()))
        kinds = set()
        steps = dict(task["steps"])
        try:
            if steps["actual"] is not None:
                self._verify_disk_is(code, task)
            if steps["actual"] is None:
                self._with_retry(lambda: self._step_actual(task, source=source))
                kinds.add("actual")
            if steps["ledger"] is None:
                self._step_ledger(task)
                kinds.add("ledger")
            if steps["settle"] is None:
                changed = self._settle_code(code, task=task)
                funds_changed |= changed
            if funds_changed:
                kinds.add("settle")
            if steps["pair"] is None:
                if self._with_retry(lambda: self._step_pair(task, name=name)):
                    kinds.add("pair")
            if steps["notify"] is None:
                owners = set(task.get("accounts") or ()) | funds_changed
                self._publish(official_events.OfficialWritten(
                    owners=frozenset(owners), codes=frozenset({code}), kinds=frozenset(kinds or {"actual"}),
                    funds_changed=frozenset(funds_changed), nav_dates={code: task["nav_date"]}, at=self._wall(),
                ))
                self._mark_step(task, "notify")
        except _Superseded as exc:
            # fenced 对块内异常回滚。另起围栏持久化作废回执，不能只改已丢弃的内存副本。
            self._supersede([task["id"]], reason=str(exc))
            logger.info("官净流写入 %s 的事件 %s 已被取代(%s)", code, task["id"], exc)
            return True
        except (owj.StaleWriter, owj.JournalDataError) as exc:
            self._on_fence_error(exc)
            return False
        except Exception as exc:  # noqa: BLE001 — 单只失败留待续做,不连累别的基金
            self._count("step_errors")
            logger.warning("官净流写入 %s 未完成,稍后续做: %s", code, exc)
            self._record_error(task, exc)
            return False
        self._count("tasks_completed")
        return True

    def _with_retry(self, fn):
        for attempt in range(CAS_ATTEMPTS):
            try:
                return fn()
            except _Conflict:
                self._count("cas_conflicts")
                if attempt == CAS_ATTEMPTS - 1:
                    raise RuntimeError("缓存分片多次版本冲突") from None
        return None

    def _mark_step(self, task, step) -> None:
        now = self._wall()
        with self._fenced() as data:
            record = self._check_head(data, task)
            if step == "settle" and record.get("settling"):
                record["funds_changed"] = sorted(set(record.get("funds_changed", ())) | set(record["settling"]))
                record["settling"] = []
            record["steps"][step] = owj.STEP_DONE
            record["updated_at"] = now

    @staticmethod
    def _disk_actual_raw(code):
        raw = config.load_cache_raw_view((code,))
        entry = raw.get(code)
        actual = entry.get("actual") if isinstance(entry, Mapping) else None
        return actual if isinstance(actual, Mapping) else None

    def _step_actual(self, task, *, source) -> None:
        """围栏内:盘上仍是前态(或缺失)才写本值;已是本值直接打勾;是别的值说明被取代。写成后记最后可信官净。"""
        code = task["code"]
        act = _restore_act(task["act"])
        target = canon(task["act"])
        now = self._wall()
        with self._fenced() as data:
            record = self._check_head(data, task)
            trusted = data["codes"][code].get("trusted")
            if trusted and task["nav_date"] < _ymd(trusted["date"]):
                raise _Superseded("older_than_trusted")
            view = config.load_cache_view((code,))
            entry = view.setdefault(code, {})
            on_disk = canon(entry.get("actual")) if isinstance(entry.get("actual"), Mapping) else None
            if on_disk != target:
                if on_disk is not None and on_disk != canon(task["prior"]):
                    raise _Superseded("disk_changed")
                current = _cache_actual(view, code)
                decision = apply_official(entry, current, act, source=source,
                                          today=parse_ymd(self._today()), now=time.time())
                if not decision.accept:
                    raise _Superseded("guard_rejected")
                conflicts = config.save_cache(view)
                if conflicts is None or getattr(view, "commit_failed", False):
                    raise RuntimeError("官净写回缓存失败")
                if code in conflicts:
                    raise _Conflict()
                if canon(self._disk_actual_raw(code)) != target:
                    raise _Conflict()
            record["steps"]["actual"] = owj.STEP_DONE
            record["updated_at"] = now
            code_entry = data["codes"][code]
            code_entry["trusted"] = task["act"]
            code_entry["trusted_sig"] = task["act_sig"]
            code_entry["trusted_at"] = now

    def _verify_disk_is(self, code, task) -> None:
        if canon(self._disk_actual_raw(code)) != canon(task["act"]):
            raise _Superseded("disk_changed")

    def _step_ledger(self, task) -> None:
        code = task["code"]
        now = self._wall()
        with self._fenced() as data:
            record = self._check_head(data, task)
            self._verify_disk_is(code, task)
            nav_confirm_log.observe_codes({code: _restore_act(task["act"])}, today_iso=self._today(),
                                          booked_days={code: task["eligible_day"]})
            record["steps"]["ledger"] = owj.STEP_DONE
            record["updated_at"] = now

    def _step_pair(self, task, *, name=None) -> bool:
        """围栏内:盘上官净配对待配槽并核实落盘,再用已提交的官方值配对证据账本。返回是否写了误差表。"""
        code = task["code"]
        now = self._wall()
        paired = []
        with self._fenced() as data:
            record = self._check_head(data, task)
            self._verify_disk_is(code, task)
            view = config.load_cache_view((code,))
            entry = view.get(code)
            act = _cache_actual(view, code) if hk_mutual.is_mutual(code) else (entry or {}).get("actual")
            usable = (isinstance(entry, dict) and official_guard.basic_valid(act, parse_ymd(self._today()))
                      and not (hk_mutual.is_mutual(code) and mutual_identity.price_only(code, entry.get("actual"))))
            if usable:
                evaluation.ensure_candidate_formula_versions(entry)
                paired = LiveMonitorEngine.pair_official(entry, code=code, name=name or self._row_name(code),
                                                         act=act)
                conflicts = config.save_cache(view)
                if conflicts is None or getattr(view, "commit_failed", False):
                    raise RuntimeError("误差配对保存失败")
                if code in conflicts:
                    raise _Conflict()
                self._pair_evidence_for(code)
            record["steps"]["pair"] = owj.STEP_DONE
            record["updated_at"] = now
        return bool(paired)

    def _pair_evidence_for(self, code) -> None:
        """证据账本:用误差表里已提交的这只基金全部官方值配对等待中的预测(严格入口,失败抛出留待续做)。"""
        entry = config.load_cache_view((code,)).get(code)
        self._pair_evidence_rates({code: entry} if isinstance(entry, dict) else {})

    def _pair_evidence_rates(self, entries) -> int:
        """账本路径与周期同口径(缓存文件旁的 `valuation_replay_ledger.json`)。调用方持待办锁(围栏),账本锁在其后。"""
        from core.valuation import evidence_ledger
        rates = evidence_ledger.official_rates_from_cache(entries)
        if not rates:
            return 0
        if self._pair_evidence is not None:
            return int((self._pair_evidence(rates) or {}).get("paired", 0))
        cache_path = getattr(config, "CACHE_FILE", None)
        path = (cache_path.with_name("valuation_replay_ledger.json") if hasattr(cache_path, "with_name")
                else evidence_ledger.DEFAULT_PATH)
        return int(evidence_ledger.pair_official_outcomes(rates, path=path).get("paired", 0))

    def sweep_evidence(self, codes) -> int:
        """写权启动后一次:把切换前未配上的证据预测(全部基金、已提交的官方值)补配。失败下一拍再试。"""
        codes = sorted({c for c in codes if isinstance(c, str)})
        if not codes:
            return 0
        view = config.load_cache_view(tuple(codes))
        entries = {code: view[code] for code in codes if isinstance(view.get(code), dict)}
        with self._fenced():
            return self._pair_evidence_rates(entries)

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
    def _facts_confirmed(self, data, code, act) -> bool:
        """启动无待办、事件已作废或回执已完成，都要以盘上实际官净和账本为准。"""
        if not official_guard.basic_valid(act, parse_ymd(self._today())):
            return False
        head = owj.head_task(data, code)
        if head and not owj.finished(head) and head["steps"]["ledger"] != owj.STEP_DONE:
            return False
        trusted = data["codes"].get(code, {}).get("trusted")
        if trusted and _ymd(act["date"]) < _ymd(trusted["date"]):
            return False
        # 已核实身份的互认单价没有日收益可入账。仍由 can_settle 和 _resolve_settle_nav
        # 在锁内核对同一份额、订单条款、成交日及精确价格，不把单价当成已入账的日收益。
        if hk_mutual.is_mutual(code):
            if mutual_identity.verified_actual(code, act) is None:
                return False
            if mutual_identity.price_only(code, act) or not nav_confirm_log.mutual_booking_days(act):
                return True
        try:
            funds = nav_confirm_log.load_log_view((code,)).get("funds") or {}
            seen = funds.get(code) or {}
            if (_ymd(seen.get("last_seen_date")) != _ymd(act.get("date"))
                    or _number(seen.get("last_seen_nav")) != _number(act.get("nav"))):
                return False
            plan = nav_confirm_log.plan_events(copy.deepcopy(dict(funds)), {code: dict(act)}, self._today())
            return code not in plan.baseline and not plan.events_by_code.get(code)
        except Exception as exc:  # noqa: BLE001 — 账本读失败与不一致都保留订单
            logger.warning("结算核对账本失败 %s: %s", code, exc)
            return False

    @staticmethod
    def _waiting(item, now, event_sig):
        return (item is not None and item.get("done_at") is None
                and not owj.settle_item_due(item, now, code_event_sig=event_sig))

    def _settle_code(self, code: str, *, task: dict | None = None, only_owners=None) -> set:
        """逐账户结算一只基金,账户之间互不连累。事件号只在新事件时重置梯度,同一事件重放不重置。

        返回资金可能变化的账户。某账户抛普通异常 → 登记它的补扫项后继续下一个账户;连补扫项都登记不下才抛出,
        由调用方保留事件或改按账户补扫。写者代次失效、待办损坏、事件被取代照常抛出,不在这里吞掉。"""
        changed: set = set()
        settled, unregistered = 0, None
        event_sig = task["id"] if task is not None else None
        # 同一基金已串行；每个账户只处理一次，锁外计划可共用这份重试快照，实际提交仍重新核对。
        snapshot = self._read_journal()
        if snapshot is None:
            raise owj.JournalUnreadable("结算待办不可读")
        for store in self._stores():
            owner = getattr(store, "username", None)
            if not owner or (only_owners is not None and owner not in only_owners):
                continue
            try:
                if self._settle_account(store, owner, code, task=task, event_sig=event_sig, snapshot=snapshot):
                    changed.add(owner)
                    settled += 1
            except (_Superseded, owj.StaleWriter, owj.JournalDataError):
                raise
            except Exception as exc:  # noqa: BLE001 — 只隔离这个账户
                if task is not None:
                    changed.add(owner)      # 资金可能已写、回执没写:宁可多通知一次。补扫路径的写前登记仍在,由续做补发
                try:
                    self._settle_failed(owner, code, event_sig, exc)
                except (owj.StaleWriter, owj.JournalDataError):
                    raise
                except Exception as err:  # noqa: BLE001
                    unregistered = unregistered or err
        if unregistered is not None:
            raise RuntimeError("结算失败项未能登记重试") from unregistered
        if task is not None:
            self._mark_step(task, "settle")
        if settled:
            self._count("settled_accounts", settled)
        return changed

    def _settle_account(self, store, owner, code, *, task, event_sig, snapshot) -> bool:
        """一个账户的一只基金:逐笔按到期时间结算,返回本次是否写了资金表。"""
        today8 = self._today().replace("-", "")
        try:
            peek = store.load_funds_table()
        except Exception as exc:  # noqa: BLE001 — 读不出:保留订单并推进到期项的退避
            logger.warning("官净流结算读取资金表失败 %s: %s", owner, exc)
            self._keep_waiting(owner, code, event_sig, reason=TABLE_UNREADABLE)
            return False
        if peek.status != config.FUNDS_STATUS_OK:
            self._keep_waiting(owner, code, event_sig, reason=SETTLE_TABLE_UNAVAILABLE)
            return False
        rows = [row for row in peek.writable if isinstance(row, dict) and row.get("code") == code]
        if not rows or not any(_has_pending(row) for row in rows):
            self._close_items(owner, code, snapshot)
            return False
        now = self._wall()
        prefix = f"{owner}|{code}|"
        if any(key.startswith(prefix) and item.get("done_at") is None and _LEGACY_BUY.fullmatch(item["order"])
               for key, item in snapshot["settle"].items()):
            with self._fenced() as data:
                _adopt_legacy_buys(data["settle"], owner, code, rows, now)
            snapshot = data
        orders = {order: day for row in rows for order, _, day in _order_keys(row)}
        departed = _departed_bases(snapshot["settle"], prefix, orders)
        due = {order for order in orders if _order_base(order) in departed or not self._waiting(
            snapshot["settle"].get(owj.settle_item_id(owner, code, order)), now, event_sig)}
        # 同一交易日的多笔可共用精确净值，尚未到期的仍原位保留。
        view = config.load_cache_view((code,))
        act = _cache_actual(view, code)
        exact = self._exact_navs(rows, view, days={orders[key] for key in due})
        prior = {row["code"]: _mutual_orders(row) for row in rows} if hk_mutual.is_mutual(code) else None

        def skip_orders(fresh):
            return {id(entry) for row in fresh for key, entry, _ in _order_keys(row) if key not in due}

        with self._fenced() as data:
            if task is None:
                # 补扫没有官净事件可托管回执，先持久登记，保存结果明确后再去掉未变的账户。
                already_pending = owner in data.get("settle_notify", {}).get(code, ())
                self._queue_settle(data, code, {owner})
            else:
                record = self._check_head(data, task)
                self._verify_disk_is(code, task)
                # 写前记下本次可能改变的账户，保证资金已写、回执没写的崩溃窗口能补通知。
                record["funds_changed"] = sorted(set(record.get("funds_changed", ()))
                                                 | set(record.get("settling", ())))
                record["settling"] = [owner]
        now = self._wall()
        with self._fenced() as data:
            if task is not None:
                record = self._check_head(data, task)
                self._verify_disk_is(code, task)
                record["settling"].remove(owner)
            elif not already_pending:
                # 本围栏失败时撤销操作也会回滚，之前的写前登记仍在。
                self._ack_settle(data, code, {owner})
            # 沿用取价时的分片视图，settle_codes 进缓存锁后会再次核对该版本。
            if not self._facts_confirmed(data, code, act):
                self._wait_rows(data, owner, code, rows, today8, now, event_sig, reason="facts_unconfirmed",
                                all_pending=True)
                return False
            outcome = self._engine.settle_codes(store, {code}, view, exact, prior_orders=prior,
                                                skip_orders=skip_orders)
            if outcome.saved:
                if task is not None:
                    record["funds_changed"] = sorted(set(record.get("funds_changed", ())) | {owner})
                else:
                    self._queue_settle(data, code, {owner})
            if outcome.status != SETTLE_OK or code in outcome.deferred:
                self._wait_rows(data, owner, code, rows, today8, now, event_sig,
                                reason=outcome.status if outcome.status != SETTLE_OK else "deferred",
                                all_pending=True)
            else:
                fresh = [row for row in outcome.writable if isinstance(row, dict) and row.get("code") == code]
                self._wait_rows(data, owner, code, fresh, today8, now, event_sig, reason=NAV_MISSING,
                                nav_day=(_ymd((act or {}).get("date")) or "").replace("-", ""))
        return outcome.saved

    def _settle_failed(self, owner, code, event_sig, exc) -> None:
        """结算抛异常:登记该账户该基金的补扫项,按同一梯度重试。待办里只留异常类型,正文只进日志。"""
        self._count("settle_errors")
        logger.warning("官净流结算异常 %s %s,已隔离并登记重试: %s: %s", owner, code, type(exc).__name__, exc)
        self._keep_waiting(owner, code, event_sig, reason=SETTLE_ERROR, error=type(exc).__name__, rescan=True)

    def _wait_rows(self, data, owner, code, rows, today8, now, event_sig, *, reason, nav_day=None,
                   all_pending=False) -> None:
        """围栏内:按账户、订单登记仍在等待的到期项;已结算 / 已消失的订单关掉。"""
        waiting = {}
        for row in rows:
            for order, entry, day in _order_keys(row):
                if not all_pending:
                    if settle_wait_reason(today8, day, nav_day or ""):
                        continue
                    if not mutual_trades.can_settle(code, entry):
                        continue
                waiting[order] = day
        items = data["settle"]
        prefix = f"{owner}|{code}|"
        departed = _departed_bases(items, prefix, [order for row in rows for order, _, _ in _order_keys(row)])
        failing = _failing(items, prefix)
        # 下面会改写登记项,恢复日志要的次数与原因先取出来
        attempts, cause = max((item.get("attempts", 0) for item in failing), default=0), failing and failing[0].get("reason")
        # 补扫项交棒给逐笔登记时，失败从哪一刻起的不能丢。
        since = min((item["since"] for item in failing), default=now if reason in _FAILURE_REASONS else None)
        for key, item in items.items():
            if key.startswith(prefix) and item.get("done_at") is None and item["order"] not in waiting:
                item["done_at"] = now
        for order, day in waiting.items():
            key = owj.settle_item_id(owner, code, order)
            item = items.get(key)
            if item is None or item.get("done_at") is not None or _order_base(order) in departed:
                # 已关闭的是以前那一笔;同身份有一笔离队后,剩下的分不清该接谁的等待时间。都按新订单从第一档起。
                item = items[key] = {"owner": owner, "code": code, "order": order, "trade_day": day,
                                     "attempts": 0, "ladder_attempts": 0}
            if self._waiting(item, now, event_sig):
                continue
            _note_reason(item, reason, since)
            owj.settle_item_failed(item, now, code_event_sig=event_sig, error=reason)
        if reason == NAV_MISSING and failing and not _failing(items, prefix):
            # 结算跑通、且这个账户这只基金没有任何一笔还在出错，才算恢复；没到期被跳过、改成存不进去都不算。
            self._count("settle_recovered")
            logger.info("官净流结算恢复 %s %s,此前失败 %s 次(%s)", owner, code, attempts, cause)

    def _keep_waiting(self, owner, code, event_sig, *, reason, error=None, rescan=False) -> None:
        """只推进到期订单的退避；第一次就读不到订单时另记该账户的补扫。

        `rescan`:结算抛异常时即使已有别的订单在等也登记补扫项,否则出错的那一笔没有任何重试登记。"""
        prefix = f"{owner}|{code}|"
        with self._fenced() as data:
            active = [v for k, v in data["settle"].items() if k.startswith(prefix) and v.get("done_at") is None]
            now = self._wall()
            if not active or (rescan and all(v["order"] != RESCAN for v in active)):
                item = {"owner": owner, "code": code, "order": RESCAN,
                        "trade_day": self._today().replace("-", "")}
                data["settle"][owj.settle_item_id(owner, code, RESCAN)] = item
                active.append(item)
            since = min((item["since"] for item in _failing(data["settle"], prefix)), default=now)
            for item in active:
                if owj.settle_item_due(item, now, code_event_sig=event_sig):
                    _note_reason(item, reason, since)
                    owj.settle_item_failed(item, now, code_event_sig=event_sig, error=error or reason)

    def _close_items(self, owner, code, snapshot) -> None:
        """这个账户这只基金已没有待结算订单:关掉它的重试项。"""
        prefix = f"{owner}|{code}|"
        if not any(k.startswith(prefix) and v.get("done_at") is None for k, v in snapshot["settle"].items()):
            return
        now = self._wall()
        with self._fenced() as data:
            for key, item in data["settle"].items():
                if key.startswith(prefix) and item.get("done_at") is None:
                    item["done_at"] = now

    @staticmethod
    def _request_settle_nav(code, date, **kwargs):
        # 常规基金默认会话会在回调之下自动重试；这里与互认一样每次 HTTP 都要重新扣令牌。
        return FETCHER.get_settle_nav(code, date, session=NAV_HISTORY_SESSION, **kwargs)

    def _exact_navs(self, rows, view, *, days) -> dict:
        need = self._engine._settle_navs_needed(rows, view)
        out = {}
        limit = {"on_request": self._before_request} if self._before_request is not None else {}
        for (code, sd), settle_date in need.items():
            if sd not in days:
                continue
            try:
                if hk_mutual.is_mutual(code):
                    res = self._fetch_settle_nav(code, settle_date, report_mutual_gap=True, **limit)
                else:
                    res = self._fetch_settle_nav(code, settle_date, **limit)
            except Exception as exc:  # noqa: BLE001 — 取不到就留待重试
                logger.warning("官净流结算取精确净值失败 %s %s: %s", code, settle_date, exc)
                continue
            if isinstance(res, mutual_trades.MissingNav):
                out[(code, sd)] = res
            elif res:
                out[(code, sd)] = (str(res[0]).replace("-", ""), res[1])
        return out

    def _settle_due_items(self, now: float) -> None:
        data = self._read_journal()
        if data is None:
            return
        due = {}
        for item in data["settle"].values():
            if owj.settle_item_due(item, now):
                due.setdefault(item["code"], set()).add(item["owner"])
        self._settle_owners(due)

    def _settle_owners(self, by_code) -> set:
        """逐只结算。返回既没结算完、又没能登记重试的账户,由调用方改按账户补扫。"""
        lost = set()
        for code, owners in sorted(by_code.items()):
            try:
                with self._code_lock(code):
                    changed = self._settle_code(code, only_owners=owners)
                    if changed:
                        self._deliver_settle(code, changed)
            except (owj.StaleWriter, owj.JournalDataError):
                raise
            except Exception as exc:  # noqa: BLE001 — 只隔离这只基金
                self._count("settle_errors")
                logger.warning("官净流结算 %s 未完成且未能登记,改按账户补扫: %s: %s", code, type(exc).__name__, exc)
                lost |= set(owners)
        return lost

    def _defer_rescan(self, owner, error) -> None:
        """账户一级的补扫退避(只在内存;重启必做一次全账户扫描)。"""
        now = self._wall()
        retry = self._rescan_owners.setdefault(owner, {"since": now})
        if owj.settle_item_due(retry, now):
            owj.settle_item_failed(retry, now, code_event_sig=None, error=error)

    def sweep_settlements(self, *, reason: str, only_owners: set | None = None) -> None:
        """全账户扫一遍有待结算项的基金并尝试结算(北京零点、启动、资金表变化)。正常返回时,每个账户要么扫描完成、
        要么已登记可恢复的重试,调用方据此才更新当日标记和资金表身份。"""
        by_code = {}
        scanned, present = set(), set()
        for store in self._stores():
            owner = store.username
            present.add(owner)
            if only_owners is not None and owner not in only_owners:
                continue
            try:
                table = store.load_funds_table()
            except Exception:  # noqa: BLE001 — 还不知道基金代码时，账户补扫也要退避。重启总会全扫。
                table = None
            if table is None or table.status != config.FUNDS_STATUS_OK:
                self._defer_rescan(owner, SETTLE_TABLE_UNAVAILABLE)
                continue
            scanned.add(owner)
            for row in table.writable:
                if isinstance(row, dict) and isinstance(row.get("code"), str) and _has_pending(row):
                    by_code.setdefault(row["code"], set()).add(owner)
        data = self._read_journal()
        if data is None:
            raise owj.JournalUnreadable("结算待办不可读")
        for item in data["settle"].values():
            # 登记在等、但在途已全部撤销或成交的基金也过一遍,当场关掉旧登记,不留给之后录入的同身份订单。
            if item.get("done_at") is None and item["owner"] in scanned:
                by_code.setdefault(item["code"], set()).add(item["owner"])
        lost = self._settle_owners(by_code)
        for owner in lost:
            self._defer_rescan(owner, SETTLE_ERROR)
        for owner in [o for o in self._rescan_owners if o in scanned - lost or o not in present]:
            del self._rescan_owners[owner]

    @staticmethod
    def _queue_settle(data, code, owners):
        pending = data.setdefault("settle_notify", {})
        pending[code] = sorted(set(pending.get(code, ())) | set(owners))

    @staticmethod
    def _ack_settle(data, code, owners):
        pending = data["settle_notify"]
        remaining = set(pending[code]) - set(owners)
        if remaining:
            pending[code] = sorted(remaining)
        else:
            del pending[code]
        if not pending:
            del data["settle_notify"]

    def _deliver_settle(self, code, owners):
        """调用方按基金串行。通知在待办锁外发，发出后才核代次清回执；中断最多多刷新一次。"""
        try:
            self._notify_settle(code, owners)
        except Exception as exc:  # noqa: BLE001 — 资金已落盘，通知由定时续做重试
            self._count("notify_errors")
            logger.warning("结算刷新 %s 暂未发出，留待补发: %s", code, exc)
            return
        with self._fenced() as data:
            self._ack_settle(data, code, owners)

    def _notify_settle(self, code, owners) -> None:
        self._publish(official_events.OfficialWritten(
            owners=frozenset(owners), codes=frozenset({code}), kinds=frozenset({"settle"}),
            funds_changed=frozenset(owners), nav_dates={}, at=self._wall(),
        ))

    # ── 定时 ────────────────────────────────────────────────────────
    def tick(self, codes: Iterable[str] = ()) -> None:
        """官净流调度线程旁路定时调用(不持官净流的锁)。"""
        if not self._tick_lock.acquire(blocking=False):
            return
        try:
            if not self._enter():
                return
            try:
                self._tick_entered(codes)
            except (owj.StaleWriter, owj.JournalDataError) as exc:
                self._on_fence_error(exc)
            except Exception as exc:  # noqa: BLE001
                self._count("tick_errors")
                logger.warning("官净流写权定时工作异常: %s", exc)
            finally:
                self._exit()
        finally:
            self._tick_lock.release()

    def _tick_entered(self, codes=()) -> None:
        now = self._wall()
        if self._last_tick is not None and now - self._last_tick < TICK_MIN_INTERVAL_SECONDS:
            return
        self._last_tick = now
        if self._last_resume is None or now - self._last_resume >= TASK_RESUME_SECONDS:
            self._last_resume = now
            self._resume_all_entered()
        if not self._evidence_swept and codes:
            try:
                paired = self.sweep_evidence(codes)
                self._evidence_swept = True
                if paired:
                    self._count("evidence_swept", paired)
            except (owj.StaleWriter, owj.JournalDataError):
                raise
            except Exception as exc:  # noqa: BLE001 — 补配失败下一拍再试,不影响其它定时工作
                logger.warning("官净流写权启动补配证据失败,稍后重试: %s", exc)
        today = self._today()
        # 身份在扫描读表之前取:扫描期间又补录的订单,下一拍仍会被身份变化发现。
        stamps = self._funds_stamps()
        if self._sweep_day != today:
            # 启动后第一拍与每个北京零点:到期项(交易日次日零点起可结算,含周末)全账户扫一遍。
            self.sweep_settlements(reason="midnight_or_start")
            self._sweep_day = today          # 扫完(失败项已登记重试)才算当日已扫,中途抛出则下一拍重来
            self._funds_identities = stamps
        else:
            changed = {owner for owner, stamp in stamps.items()
                       if self._funds_identities.get(owner, _MISSING) != stamp}
            owners = changed | {owner for owner, item in self._rescan_owners.items() if owj.settle_item_due(item, now)}
            if owners:
                self.sweep_settlements(reason="funds_changed", only_owners=owners)
                self._funds_identities.update({owner: stamps[owner] for owner in changed})
        self._settle_due_items(now)
        self._refresh_backlog()
        if self._last_prune is None or now - self._last_prune >= PRUNE_INTERVAL_SECONDS:
            self._last_prune = now
            if self._gen is not None:
                self._journal.prune(self._gen, now=now)

    def _funds_stamps(self) -> dict:
        """各账户资金表此刻的文件身份;取不到的账户不出现,留到下一拍再比。"""
        stamps = {}
        for store in self._stores():
            try:
                stamps[store.username] = config._funds_file_identity(store.funds_file)
            except Exception:  # noqa: BLE001
                continue
        return stamps

    def _refresh_backlog(self) -> None:
        """从持久待办算一次积压。已删除账户留下的旧项不再重试,不计入。"""
        data = self._read_journal()
        if data is None:
            return
        present = {store.username for store in self._stores()}
        waiting = [item for item in data["settle"].values() if item.get("done_at") is None and item["owner"] in present]
        failing = [item for item in waiting if item.get("since") is not None]
        since = [item["since"] for item in failing] + [item["since"] for item in self._rescan_owners.values()]
        tasks = owj.open_tasks(data)
        stuck = [task["failed_since"] for task in tasks if task.get("failed_since") is not None]
        backlog = {
            "settle_waiting": sum(item["order"] != RESCAN for item in waiting),
            # 按账户 + 基金计数:同一只的补扫项与逐笔登记不重复算;整个账户读不出算一项。
            "settle_failed": len({(item["owner"], item["code"]) for item in failing}) + len(self._rescan_owners),
            "settle_failed_since": min(since, default=None),
            "open_tasks": len(tasks), "tasks_failed": len(stuck), "tasks_failed_since": min(stuck, default=None),
            "settle_notify": len(data.get("settle_notify", {})),
        }
        self._backlog = {key: value for key, value in backlog.items() if value}


_MISSING = object()


def _failing(items, prefix) -> list:
    """这个账户这只基金还在出错的登记项(有 `since`),最早出错的在前。"""
    found = [item for key, item in items.items()
             if key.startswith(prefix) and item.get("done_at") is None and item.get("since") is not None]
    return sorted(found, key=lambda item: item["since"])


def _note_reason(item, reason, since) -> None:
    """记这次没结成的原因。`since` = 从什么时候开始出故障(没有故障为 None)；只有结算跑通、单纯等净值才清掉。"""
    item["reason"] = reason
    if reason == NAV_MISSING:
        item.pop("since", None)
    elif since is not None:
        item.setdefault("since", since)


def _mutual_orders(row):
    return (fund_sanitizer.container_entries(row, fund_sanitizer.FIELD_PENDING_SELLS),
            fund_sanitizer.container_entries(row, fund_sanitizer.FIELD_PENDING_BUYS))


def _has_pending(row) -> bool:
    sells, _ = fund_sanitizer.container_entries(row, fund_sanitizer.FIELD_PENDING_SELLS)
    buys, _ = fund_sanitizer.container_entries(row, fund_sanitizer.FIELD_PENDING_BUYS)
    return bool(sells or buys or row.get("pending_sell"))


def _order_keys(row):
    """逐订单身份:买卖方向 | 交易日 | 份额或金额 | 提交时刻 | 同一身份中的第几笔(同日同额两笔不合并)。"""
    seen = Counter()
    sells, ok_sells = fund_sanitizer.container_entries(row, fund_sanitizer.FIELD_PENDING_SELLS)
    buys, ok_buys = fund_sanitizer.container_entries(row, fund_sanitizer.FIELD_PENDING_BUYS)
    sources = []
    if ok_sells:
        sources.append(("sell", sells, "sell_date", "sell_shares"))
    if ok_buys:
        sources.append(("buy", buys, "buy_date", "buy_amount"))
    legacy = fund_sanitizer.legacy_pending_sell_row(row) if not (ok_sells and sells) else None
    if legacy is not None:
        sources.append(("sell", [legacy], "sell_date", "sell_shares"))
    for kind, entries, date_key, qty_key in sources:
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            day = parse_ymd(entry.get(date_key))
            if day is None:
                continue
            day8 = day.strftime("%Y%m%d")
            base = f"{kind}|{day8}|{_number(entry.get(qty_key))}|{entry.get('submitted_at') or ''}"
            seen[base] += 1
            yield f"{base}#{seen[base]}", entry, day8


def _order_base(order) -> str:
    """去掉「第几笔」的订单身份;与影子的逐笔身份(`official_stream._pending_id`)逐字相同。"""
    return order.rpartition("#")[0]


def _departed_bases(items, prefix, orders) -> set:
    """登记在等的同身份笔数多于现存笔数的身份:有一笔已完成、撤销或更正离队,「第几笔」随之前移,
    剩下的分不清原来是哪一笔,不能沿用登记的等待时间。"""
    active = Counter(_order_base(item["order"]) for key, item in items.items()
                     if key.startswith(prefix) and item.get("done_at") is None)
    current = Counter(map(_order_base, orders))
    return {base for base in current if active[base] > current[base]}


# v1.17.0 的在途申购身份读错了金额字段,一律记成 None:`buy|日期|None|提交时刻#第几笔`。
_LEGACY_BUY = re.compile(r"(buy\|\d{8}\|None\|.*)#(\d+)")


def _adopt_legacy_buys(items, owner, code, rows, now) -> None:
    """围栏内:把旧身份的在等项改记到对应申购的新身份,次数、下一次时刻与重置依据原样沿用,旧项标为已关闭留底。

    旧身份只能靠第几笔区分。同组已有离队的(有已关闭项,或现存笔数更少)就分不清等待时间属于哪一笔,不沿用,
    这些申购按新订单立即试一次。金额本来就缺的坏单身份没变,原样保留。"""
    prefix = f"{owner}|{code}|"
    groups: dict[str, dict[int, str]] = {}
    closed = set()
    for key, item in items.items():
        match = _LEGACY_BUY.fullmatch(item["order"]) if key.startswith(prefix) else None
        if match is None:
            continue
        if item.get("done_at") is None:
            groups.setdefault(match[1], {})[int(match[2])] = key
        else:
            closed.add(match[1])
    current: dict[str, list[str]] = {}
    for row in rows:
        for order, entry, day in _order_keys(row):
            if order.startswith("buy|"):
                current.setdefault(f"buy|{day}|None|{entry.get('submitted_at') or ''}", []).append(order)
    for base, group in groups.items():
        orders = current.get(base, [])
        certain = base not in closed and len(orders) >= len(group)
        for index, key in sorted(group.items()):
            order = orders[index - 1] if certain and index <= len(orders) else None
            if order is not None:
                if _LEGACY_BUY.fullmatch(order):
                    continue
                target = owj.settle_item_id(owner, code, order)
                if target not in items or items[target].get("done_at") is not None:
                    items[target] = {**items[key], "order": order}
            items[key]["done_at"] = now
