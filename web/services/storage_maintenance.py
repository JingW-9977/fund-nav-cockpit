"""账本旧代次的有界维护，与页面构建及事实提交分离。"""
import logging
from threading import Event, Lock, Thread

from core import config
from core.valuation import ledger_v3

logger = logging.getLogger(__name__)
PERIOD_SECONDS = 30.0
STOP_TIMEOUT_SECONDS = 5.0
STALLED_WARNING_ROUNDS = 3
STALLED_WARNING_REPEAT = 30


class LedgerMaintenance:
    """每轮有预算、遇业务锁让行；停止时不再启动新一轮。"""

    def __init__(self):
        self._guard = Lock()
        self._thread = None
        self._stop = None

    def start(self):
        with self._guard:
            if self._thread is not None and self._thread.is_alive():
                return False
            event = Event()
            thread = Thread(target=self._run, args=(event,), name="ledger-maintenance", daemon=True)
            self._stop, self._thread = event, thread
            thread.start()
            return True

    def _run(self, event):
        cursor = ""
        stalled = 0
        while not event.wait(PERIOD_SECONDS):
            try:
                path = config.CACHE_FILE.with_name("valuation_replay_ledger.json")
                result = ledger_v3.collect_garbage(path, cursor=cursor, stop=event.is_set)
                cursor = result["cursor"]
                stalled = stalled + 1 if result["skipped"] and not (result["removed"] or result["failed"]) else 0
                if stalled >= STALLED_WARNING_ROUNDS and (stalled - STALLED_WARNING_ROUNDS) % STALLED_WARNING_REPEAT == 0:
                    logger.warning("账本维护连续%d轮无回收且有锁跳过 scanned=%d skipped=%d",
                                   stalled, result["scanned"], result["skipped"])
                if result["failed"] or result["backlog"]:
                    logger.warning(
                        "账本维护 scanned=%d removed=%d backlog=%d skipped=%d failed=%d",
                        *(result[key] for key in ("scanned", "removed", "backlog", "skipped", "failed")),
                    )
                elif result["removed"]:
                    logger.info("账本维护 scanned=%d removed=%d", result["scanned"], result["removed"])
            except Exception:
                stalled = 0
                logger.exception("账本维护任务失败，下轮重试")

    def stop(self):
        with self._guard:
            thread, event = self._thread, self._stop
            if event is not None:
                event.set()
        if thread is not None:
            thread.join(timeout=STOP_TIMEOUT_SECONDS)
        with self._guard:
            if self._thread is thread and (thread is None or not thread.is_alive()):
                self._thread = self._stop = None
            elif self._thread is thread:
                logger.warning("账本维护停止等待超时，保留旧线程并拒绝重复启动")


_worker = LedgerMaintenance()


def start():
    return _worker.start()


def stop():
    _worker.stop()
