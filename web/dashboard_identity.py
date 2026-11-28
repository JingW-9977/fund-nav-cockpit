"""首页快照身份：官方金额依据硬失效，行情及无关账户更新只触发刷新。"""

import hashlib
import json
import logging
import time
from collections import OrderedDict
from pathlib import Path
from threading import RLock

from core import config, money_fact_memo, nav_confirm_log
from core.fund_sanitizer import CONTAINER_FIELDS, addressable_rows, container_entries, legacy_pending_sell_row
from core.money import holding_total_cost, persisted_form, stored_decimal
from web.observability import record_metric, record_stage

logger = logging.getLogger(__name__)

_LOCK = RLock()
_MONEY_MEMO = OrderedDict()
_DIGEST_MEMO = OrderedDict()
_CODES_MEMO = OrderedDict()
_MEMO_LIMIT = 32


class FundsFileUnreadable(ValueError):
    """v1.15.3(11-10 审查 P2):资金文件存在却读不出(JSON 损坏 / 结构不对)。资金文件是原子替换写的,
    读到坏内容不是「正在写」,而是盘上那份本身坏了;首页据此给出明确错误,不再一直显示「更新中」。"""


class IdentityDrift(RuntimeError):
    """读取身份期间文件被并发改写，重读后仍在变：事实正在变化，不是读取失败。

    后台页面构建遇到它应作废本次结果、立即重建，不计失败退避(v1.12.16)；文件不可读、结构
    损坏等其余异常仍按失败处理。继承 RuntimeError，「身份读不出即拒绝回显」的既有调用方不变。"""


def file_identity(path):
    """每次 stat 完整文件身份；不在 TTL 内忽略其他进程的原子写入(与 core 事实记忆同一把尺)。"""
    return money_fact_memo.file_identity(path)


def funds_identity(path):
    """资金文件的身份(stat)。不存在 → None;stat 本身出错(权限 / I/O)归「资金文件读不出」(Review R2),
    由 page_refresh 的 5 秒确认窗口区分短暂与持续,不再一直「更新中」。"""
    try:
        return file_identity(path)
    except OSError as exc:
        raise FundsFileUnreadable("资金文件读不出(stat 失败)") from exc


def clear_memos():
    """清空金额依据摘要与进程内文件事实记忆，强制下一次按盘上正文重算(测试与诊断用)。"""
    with _LOCK:
        _MONEY_MEMO.clear()
        _DIGEST_MEMO.clear()
    money_fact_memo.clear()


def is_pure_watch_row(item) -> bool:
    """零份额、零成本、没有任何交易 / 在途 / 失败队列条目的纯自选行:不承载任何金额事实。
    份额或成本读不出、子容器非法或非空时一律视为否(安全侧按有金额处理)。"""
    if not isinstance(item, dict):
        return False
    shares, _why = stored_decimal(item.get("shares"), "holding_shares")
    if shares is None or shares != 0:
        return False
    if "total_cost" in item:
        total_cost, _why = holding_total_cost(item)
        if total_cost is None or total_cost != 0:
            return False
    if legacy_pending_sell_row(item) is not None:
        return False
    for field in CONTAINER_FIELDS:
        entries, ok = container_entries(item, field)
        if not ok or entries:
            return False
    return True


def fund_code_sets(store):
    """(全部代码, 承载金额事实的代码),同一次资金文件读取得出;按完整文件身份记忆。

    纯自选行(见 is_pure_watch_row)不进第二组:它的官净首次落盘或更新只是行情变化,
    不让首页旧金额失效 —— 只有份额、成本、交易 / 在途记录才属于金额依据。"""
    path = Path(store.funds_file)
    stamp = funds_identity(path)
    if stamp is None:
        rows = store.load_funds() if hasattr(store, "load_funds") else []
    else:
        key = str(path.resolve())
        with _LOCK:
            cached = _CODES_MEMO.get(key)
            if cached is not None and cached[0] == stamp:
                _CODES_MEMO.move_to_end(key)
                return cached[1]
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            raise IdentityDrift("资金文件读取期间被替换") from None   # 原子替换的瞬间,按正在变化处理
        except OSError as exc:
            # 读盘本身出错(权限 / I/O):持续出现就是读不出;短暂的由 page_refresh 的 5 秒确认窗口兜住
            raise FundsFileUnreadable("资金文件读盘失败") from exc
        try:
            raw = json.loads(data)
        except ValueError as exc:
            # 含 UnicodeDecodeError、JSONDecodeError 与超长整数(Review R1:超过 4300 位的整数抛普通 ValueError)
            raise FundsFileUnreadable("资金文件 JSON 读不出") from exc
        if not isinstance(raw, dict) or not isinstance(raw.get("funds", []), list):
            raise FundsFileUnreadable("资金文件结构无效")
        rows = raw.get("funds", [])
    addressable = addressable_rows(rows)
    sets = (tuple(sorted({item["code"] for item in addressable})),
            tuple(sorted({item["code"] for item in addressable if not is_pure_watch_row(item)})))
    if stamp is not None:
        if funds_identity(path) != stamp:
            raise IdentityDrift("资金代码读取期间发生变化")
        with _LOCK:
            _CODES_MEMO[key] = (stamp, sets)
            _CODES_MEMO.move_to_end(key)
            while len(_CODES_MEMO) > _MEMO_LIMIT:
                _CODES_MEMO.popitem(last=False)
    return sets


def fund_codes(store):
    """账户全部可寻址基金代码(含纯自选)。"""
    return fund_code_sets(store)[0]


def cache_identity(codes):
    """分片只 stat 当前账户相关 entry(同一次 manifest);旧布局保留全文件身份兼容读取。"""
    batch = getattr(config, "cache_entry_file_identities", None)
    if batch is not None:
        return batch(codes)
    reader = getattr(config, "cache_entry_file_identity", None)
    if reader is None:
        return (file_identity(config.CACHE_FILE), tuple(codes))
    return tuple((code, reader(code)) for code in codes)


def read_cache_view(codes, *, mutable=False):
    """新接口接入前后都保持账户作用域，不能把其他账户代码交给页面。"""
    scoped = getattr(config, "load_cache_view" if mutable else "load_cache_readonly_view", None)
    if scoped is not None:
        return scoped(codes)
    data = config.load_cache() if mutable else config.load_cache_readonly()
    if mutable:
        return config.CacheSnapshot({key: value for key, value in data.items()
                                     if key in codes or key.startswith("_")})
    return {key: value for key, value in data.items() if key in codes or key.startswith("_")}


class MoneyBasisChanged(IdentityDrift):
    """金额取数期间文件身份漂移，可在完整重读后重试。"""


class MoneyBasisUnstable(MoneyBasisChanged):
    """读取预算用完时官净 / 入账来源仍在被改写(v1.12.41 单列)。资金文件变化不属于这一类，仍抛
    `MoneyBasisChanged`;首页回显判断据此把「读不稳」当软变化，资金文件变化照旧拒绝回显。"""


# 收敛读取的最少核对轮数：首轮全读 + 至少 3 轮只重读读后又被改写的文件(这 4 轮连续进行)。
_MONEY_READ_ROUNDS = 4


_MONEY_READ_BUDGET_SECONDS = 3.0
_MONEY_READ_RETRY_SLEEP_SECONDS = 0.05
_monotonic = time.monotonic
_sleep = time.sleep
_UNREAD = object()


def _money_basis(store, codes, stats):
    '只哈希官方金额依据。'
    codes = fund_codes(store) if codes is None else tuple(codes)
    user_path = getattr(store, "user_cache_file", Path(store.root) / "user_cache.json")
    nav_path = nav_confirm_log.log_file_path()
    funds_stamp = funds_identity(store.funds_file)
    current_entries = cache_identity(codes)
    signature = (funds_stamp, current_entries, file_identity(user_path), file_identity(nav_path))
    key = (str(Path(store.root).resolve()), tuple(codes))
    with _LOCK:
        cached = _MONEY_MEMO.get(key)
        if cached is not None and cached[0] == signature:
            _MONEY_MEMO.move_to_end(key)
            return cached[1]
    actuals, entry_stamps = {}, {}
    pending = _entries_from_memo(list(codes), current_entries, actuals, entry_stamps)
    user_text, user_stamp = None, _UNREAD
    nav_text, nav_stamp = None, _UNREAD
    started = _monotonic()
    deadline = started + _MONEY_READ_BUDGET_SECONDS
    rounds = 0
    while True:
        rounds += 1
        stats["rounds"] = rounds
        if pending:
            stats["entries"] += len(pending)
            _read_entries(pending, actuals, entry_stamps)
        current_user = file_identity(user_path)
        if user_stamp is _UNREAD or user_stamp != current_user:
            user_text, user_stamp = _user_text(store, user_path, current_user)
        current_nav = file_identity(nav_path)
        if nav_stamp is _UNREAD or nav_stamp != current_nav:
            nav_text, nav_stamp = _nav_text(nav_path, codes, current_nav)
        if funds_identity(store.funds_file) != funds_stamp:
            raise MoneyBasisChanged("首页金额依据读取期间发生变化")
        current_entries = cache_identity(codes)
        current = dict(current_entries) if _per_code_identity(current_entries) else None
        if current is None:
            # 旧布局:全部代码共用一份文件身份，变了就整份重读
            pending = list(codes) if any(entry_stamps.get(code, _UNREAD) != current_entries
                                         for code in codes) else []
        else:
            pending = [code for code in codes if entry_stamps.get(code, _UNREAD) != current.get(code)]
        # 核对这一刻身份已在事实记忆里的来源就地采用(文本与本次 stat 到的身份对应);其余留待下一轮读正文。
        pending = _entries_from_memo(pending, current_entries, actuals, entry_stamps)
        current_user = file_identity(user_path)
        if user_stamp is not _UNREAD and user_stamp != current_user:
            text = money_fact_memo.file_text("user_cache", user_path, current_user)
            if text is not None:
                user_text, user_stamp = text, current_user
        current_nav = file_identity(nav_path)
        if nav_stamp is not _UNREAD and nav_stamp != current_nav:
            text = money_fact_memo.file_text("nav", nav_path, current_nav, extra=tuple(codes))
            if text is not None:
                nav_text, nav_stamp = text, current_nav
        if (not pending and user_stamp is not _UNREAD and user_stamp == current_user
                and nav_stamp is not _UNREAD and nav_stamp == current_nav):
            break
        if rounds >= _MONEY_READ_ROUNDS:
            if _monotonic() >= deadline:
                logger.info("首页金额依据读取 %d 轮 %.0f ms 仍在变化，本次无法给出摘要",
                            rounds, (_monotonic() - started) * 1000)
                raise MoneyBasisUnstable("首页金额依据读取期间发生变化")
            _sleep(_MONEY_READ_RETRY_SLEEP_SECONDS)
    if rounds > _MONEY_READ_ROUNDS:
        logger.info("首页金额依据读取第 %d 轮收敛(%.0f ms,超过固定 %d 轮)",
                    rounds, (_monotonic() - started) * 1000, _MONEY_READ_ROUNDS)
    fact_key = (tuple(actuals.get(code, "null") for code in codes), user_text, nav_text)
    with _LOCK:
        hit = _DIGEST_MEMO.get(key)
        digest = hit[1] if hit is not None and hit[0] == fact_key else None
    if digest is None:
        digest = _facts_digest(codes, fact_key)
    settled = (funds_stamp, current_entries, user_stamp, nav_stamp)
    with _LOCK:
        for memo, value in ((_MONEY_MEMO, (settled, digest)), (_DIGEST_MEMO, (fact_key, digest))):
            memo[key] = value
            memo.move_to_end(key)
            while len(memo) > _MEMO_LIMIT:
                memo.popitem(last=False)
    return digest


def _facts_digest(codes, fact_key):
    """由各来源落盘口径文本还原 facts,按 v1.12.22 起的同一编码求摘要。"""
    actual_texts, user_text, nav_text = fact_key
    user = json.loads(user_text) if user_text is not None else None
    nav_funds = json.loads(nav_text) if nav_text is not None else None
    facts = {}
    for code, text in zip(codes, actual_texts):
        fields = user.get(code) if isinstance(user, dict) else None
        facts[code] = {
            "actual": json.loads(text),
            "buy_ljjz_map": fields.get("buy_ljjz_map") if isinstance(fields, dict) else None,
            "buy_ljjz_info": fields.get("buy_ljjz_info") if isinstance(fields, dict) else None,
            "div_events": fields.get("div_events") if isinstance(fields, dict) else None,
            "booked": nav_funds.get(code) if isinstance(nav_funds, dict) else None,
        }
    encoded = json.dumps(facts, sort_keys=True, ensure_ascii=True,
                         separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def money_basis(store, codes=None):
    """首页金额依据摘要(算法见 `_money_basis`)。

    v1.12.53:整次墙钟 / 线程 CPU 记入当前请求或后台构建的观测(`identity_money` / `identity_money_cpu`),
    实际重读的缓存分片数与收敛轮数记数值元数据：整组摘要记忆命中两者为 0,事实记忆全部命中时重读数为 0、
    轮数至少为 1;异常路径同样记录。只记静态名称与计数。"""
    stats = {"rounds": 0, "entries": 0}
    started, cpu_started = time.perf_counter(), time.thread_time()
    try:
        return _money_basis(store, codes, stats)
    finally:
        record_stage("identity_money", (time.perf_counter() - started) * 1000)
        record_stage("identity_money_cpu", (time.thread_time() - cpu_started) * 1000)
        record_metric("identity_entries_read", stats["entries"])
        record_metric("identity_money_rounds", stats["rounds"])


def _per_code_identity(identity) -> bool:
    """`cache_identity` 的分片形态是 ((code, 身份), ...);旧布局回落为 (文件身份, 代码元组)。"""
    return isinstance(identity, tuple) and all(isinstance(item, tuple) and len(item) == 2 and isinstance(item[0], str)
                                               for item in identity)


def _entries_from_memo(codes, identities, actuals, entry_stamps):
    """当前身份与进程内事实记忆一致的分片直接采用记录文本；返回仍须读正文的代码。"""
    if not _per_code_identity(identities):
        return codes
    current = dict(identities)
    remaining = []
    for code in codes:
        stamp = current.get(code)
        text = money_fact_memo.entry_text(config.CACHE_FILE, code, stamp)
        if text is None:
            remaining.append(code)
        else:
            actuals[code] = text
            entry_stamps[code] = stamp
    return remaining


def _read_entries(codes, actuals, entry_stamps) -> None:
    """读取前后逐分片 stat：身份未变的分片才登记官净文本与身份(并记入事实记忆);读取期间被改写的留给下一轮。"""
    before = cache_identity(codes)
    try:
        data = config.read_cache_at(config.CACHE_FILE, codes)
    except FileNotFoundError:
        # 空安装没有行情缓存，也没有可恢复的非空金额依据。
        data = {}
    except RuntimeError:
        # 分片在读取期间连续变化(quant_cache_store 自身的前后核对失败):本轮全部留待重读
        for code in codes:
            entry_stamps.pop(code, None)
        return
    after = cache_identity(codes)
    if not _per_code_identity(after):
        if before == after:
            for code in codes:
                actuals[code] = money_fact_memo.actual_text(data.get(code))
                entry_stamps[code] = after
        else:
            for code in codes:
                entry_stamps.pop(code, None)
        return
    before_map, after_map = dict(before), dict(after)
    for code in codes:
        if before_map.get(code) == after_map.get(code):
            entry = data.get(code)
            actuals[code] = money_fact_memo.actual_text(entry)
            entry_stamps[code] = after_map.get(code)
            money_fact_memo.note_entry(config.CACHE_FILE, code, after_map.get(code), entry)
        else:
            entry_stamps.pop(code, None)


def _stable_read(path, reader):
    """单文件读取:前后身份一致才采用，否则返回未读，留给下一轮。"""
    before = file_identity(path)
    value = reader()
    if file_identity(path) != before:
        return None, _UNREAD
    return value, before


def _user_text(store, user_path, current):
    """user_cache 金额字段文本：当前身份命中事实记忆即复用，否则稳定读取并记一份。"""
    text = money_fact_memo.file_text("user_cache", user_path, current)
    if text is not None:
        return text, current
    user, stamp = _stable_read(user_path, lambda: _load_user_funds(store, user_path))
    if stamp is _UNREAD:
        return None, _UNREAD
    text = money_fact_memo.user_money_text(user)
    money_fact_memo.note_file("user_cache", user_path, stamp, text)
    return text, stamp


def _nav_text(nav_path, codes, current):
    """入账日志里本组基金的文本：按 (身份, 代码组) 复用，否则稳定读取并记一份。"""
    group = tuple(codes)
    text = money_fact_memo.file_text("nav", nav_path, current, extra=group)
    if text is not None:
        return text, current
    nav_funds, stamp = _stable_read(nav_path, lambda: _load_nav_funds(codes))
    if stamp is _UNREAD:
        return None, _UNREAD
    text = persisted_form(nav_funds)
    money_fact_memo.note_file("nav", nav_path, stamp, text, extra=group)
    return text, stamp


def _load_user_funds(store, user_path):
    if hasattr(store, "load_user_cache"):
        return store.load_user_cache()
    raw = config.load_json_file(user_path, {})
    return raw.get("funds", {}) if isinstance(raw, dict) else {}


def _load_nav_funds(codes):
    nav_reader = getattr(nav_confirm_log, "load_log_view", None)
    log = nav_reader(codes) if nav_reader is not None else nav_confirm_log.load_log()
    return log.get("funds", {}) if isinstance(log, dict) else {}
