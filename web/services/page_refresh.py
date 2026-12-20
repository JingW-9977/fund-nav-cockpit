"""首页的有界后台构建：请求只读已完成结果，资金事实变化时拒绝旧结果。"""

import copy
from contextlib import nullcontext
import hashlib
import json
import logging
import math
import os
import stat
import time
import traceback
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock

from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from core import config, disclosure_timing, nav_confirm_log
from core.user_store import require_store
from core.engine import quote_stream
from core.engine.monitor import observe_funds_writes
from core.timeutil import today_bjt
from core.valuation import market_facts
from web.cache_only import cache_only_reads
from web import dashboard_identity
from web.cache_state import cache_generation
from web.observability import bind_observation, record_stage, start_observation, unbind_observation
from web.services.monitor_service import accept_monitor_age, require_persisted_monitor

logger = logging.getLogger(__name__)
RETRY_SECONDS = 2
# v1.15.3:后台任务(收益走势等)在等待列表里最多被首页任务插队这么久。
BACKGROUND_MAX_WAIT_SECONDS = 15.0
# v1.15.3:资金文件读不出持续这么久才判定为损坏、给明确错误;之后按这个间隔重试。
FUNDS_UNREADABLE_CONFIRM_SECONDS = 5.0
FUNDS_UNREADABLE_RETRY_SECONDS = 30
FRESH_SECONDS = 10.0
MAX_AGE_SECONDS = 900.0
# v1.13.x 阶段 B:`PageRefresh.base_state` 的四种结果(条目与首页状态机基底的关系)。
BASE_ON = "on_base"
BASE_AWAITING_FUNDS = "awaiting_funds"
BASE_SUPERSEDED = "superseded"
BASE_REPLACED = "replaced"
# v1.13.x 阶段 B:`refresh.layer` —— 当前可见值由哪一层产出(`_Entry.layer`)。完整周期发布(构建收尾 / 定时预建)、
# 状态机行情覆盖、资金事件发布、冷启动快照恢复各一种;资金事件登记后的等待态为 None(读取 202,不拼 refresh)。
LAYER_CYCLE = "cycle"
LAYER_OVERLAY = "overlay"
LAYER_FUNDS_EVENT = "funds_event"
LAYER_RESTORED = "restored"
# 预建发布(定时刷新 / 官净写后刷新)的乐观并发重试上限:条目快照在核对盘上身份期间被别的发布改掉时，
# 重新取快照、重新核对;仍失配就放弃本次(原页面不动，读取路径按文件身份照常重建)。
PUBLISH_DASHBOARD_ATTEMPTS = 3
# 首页页面的「构建完成时刻」时钟。Linux / macOS 的 monotonic 是全机共享的单调钟，构建子进程算出的页面
# 与主进程的可以直接比先后(同一份事实的两次构建，较早的那次不覆盖较晚的那次)。测试可替换。
_build_clock = time.monotonic


SAME_DAY_STALE_KINDS = frozenset({"dashboard", "returns"})
DASHBOARD_SNAPSHOT_SCHEMA = "dashboard_snapshot_v3"
DASHBOARD_SNAPSHOT_FILE = ".dashboard_snapshot.json"
SNAPSHOT_PERSIST_MIN_SECONDS = 60.0
_SNAPSHOT_PERSISTED = {}
_SNAPSHOT_PERSISTED_LOCK = Lock()


RETURNS_MONITOR_MAX_AGE_SECONDS = 60.0
# v1.12.26:读取首页身份失败(金额依据读不稳 / 文件不可读)而回 202 时记一条原因，按「页面类型 + 异常类型」
# 限频;只记类型，不记账户与路径(与 obs.request 同一条隐私口径)。
IDENTITY_UNREADABLE_LOG_INTERVAL_SECONDS = 10.0
_IDENTITY_UNREADABLE_LOGGED = {}
_IDENTITY_UNREADABLE_LOCK = Lock()
_identity_log_clock = time.monotonic


def _log_identity_unreadable(kind, exc) -> None:
    tag = (kind, type(exc).__name__)
    now = _identity_log_clock()
    with _IDENTITY_UNREADABLE_LOCK:
        last = _IDENTITY_UNREADABLE_LOGGED.get(tag)
        if last is not None and now - last < IDENTITY_UNREADABLE_LOG_INTERVAL_SECONDS:
            return
        _IDENTITY_UNREADABLE_LOGGED[tag] = now
    logger.info("page.refresh.identity_unreadable kind=%s error=%s", kind, type(exc).__name__)


def _resolve_code_fingerprint() -> str | None:
    """进程启动时散列 core/web Python 源码，覆盖 FC_VERSION 未变的热修部署。"""
    try:
        root = Path(__file__).resolve().parents[2]
        digest = hashlib.sha256()
        paths = sorted(
            list((root / "core").rglob("*.py")) + list((root / "web").rglob("*.py"))
        )
        if not paths:
            return None
        for path in paths:
            digest.update(path.relative_to(root).as_posix().encode("utf-8"))
            digest.update(b"\0")
            digest.update(path.read_bytes())
            digest.update(b"\0")
        return digest.hexdigest()
    except OSError:
        return None


_CODE_FINGERPRINT = _resolve_code_fingerprint()
_PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _failure_reason(exc: BaseException) -> dict:
    """失败日志只记异常类型与项目代码内最内层的抛出位置。

    异常消息可能带上游响应或金额，一律不记；依赖库(venv)内的帧跳过，定位停在调用它的项目代码。
    v1.12.16:外层是包装异常(如路由把 RuntimeError 转成 503 HTTPException)时另记直接原因
    `cause`(同样只有类型与位置；显式 `from` 优先，否则取未被抑制的隐式上下文)，否则只看得到包装层。
    """
    reason = _exception_site(exc)
    cause = exc.__cause__
    if cause is None and not exc.__suppress_context__:
        cause = exc.__context__
    if cause is not None:
        reason["cause"] = _exception_site(cause)
    return reason


def _exception_site(exc: BaseException) -> dict:
    """单个异常的类型与项目代码内最内层抛出位置，不含消息。"""
    kind = type(exc)
    name = kind.__qualname__ if kind.__module__ == "builtins" else f"{kind.__module__}.{kind.__qualname__}"
    reason = {"type": name}
    for frame in traceback.extract_tb(exc.__traceback__):
        try:
            rel = Path(frame.filename).resolve().relative_to(_PROJECT_ROOT)
        except (OSError, ValueError):
            continue
        if rel.parts[:1] in ((".venv",), ("venv",)):
            continue
        reason["at"] = f"{rel.as_posix()}:{frame.lineno} {frame.name}"
    # 进程隔离：对端重建的异常另带对端在项目内的抛出位置(web/services/build_process.py::rebuild_exception)
    remote_site = getattr(exc, "remote_site", None)
    if isinstance(remote_site, str):
        reason["remote_at"] = remote_site
    return reason


@dataclass
class BuiltPage:
    payload: dict
    quote_meta: dict | None = None
    strong_token: object | None = None
    facts: dict | None = None
    # v1.13.0 阶段 A:首页状态机启用时,构建方把基底 seed(monitor 结果 / 资金视图 / 缓存快照 / 推迟的证据批次)挂在这里;
    # 发布时由状态机接走,不进响应、不落盘。
    seed: dict | None = None
    # v1.16.0:这一页的「A股 / 海外」分组实际用的那份官方市场证据的来源标识(market_facts.Evidence.source 的
    # JSON 形态;跨进程可比)。发布与保存时要与当时读到的盘上身份里的 `market_evidence_source` 相同 ——
    # 「构建前后盘上身份相等」证明不了页面分组用的就是那份证据。None = 这一页不涉及(非首页 / 恢复出来的快照)。
    evidence_source: list | None = None
    # P1-5:页面内容算完的时刻(`_build_clock`,全机单调)。只用来给「同一份盘上事实」的两次构建排先后 ——
    # 事实不同时以发布那一刻重读的盘上身份为准。None = 不参与排序(恢复出来的快照 / 状态机重算的页面)。
    built_at: float | None = field(default=None, compare=False)
    # 可见值使用的行情序号、汇率与金价时刻。仅供进程内同事实的发布比较，不加到响应或快照。
    market_version: tuple[int, float, float] | None = field(default=None, compare=False)


def market_version(quote, inputs):
    """与首页状态机共用。非行情流的序号不可与流序号混用。"""
    quote = quote if isinstance(quote, dict) else {}
    inputs = inputs if isinstance(inputs, dict) else {}
    seq = int(quote.get("seq") or 0) if quote.get("source") == "stream" else 0
    return seq, float(inputs.get("fx_as_of") or 0.0), float(inputs.get("gold_as_of") or 0.0)


def _visible_market(page):
    if page.market_version is not None:
        return page.market_version
    if page.quote_meta:
        return market_version(page.quote_meta, None)
    return None


class StaleBuild(RuntimeError):
    """构建期间事实代次变化；丢弃结果但不计失败或进入退避。"""


@dataclass
class _Entry:
    token: tuple
    strong_token: object | None = None
    # 仅冷启动恢复条目使用；新构建仍由 source token / 构建收尾校验守护。
    persistent_token: object | None = None
    value: BuiltPage | None = None
    completed: float = 0.0
    completed_wall: float = 0.0
    retry_at: float = 0.0
    failed: bool = False
    failures: int = 0
    # 在途构建里**已验证**的自写盘身份(review P2):自写盘之后、构建收尾之前的轮询看到
    # token 变化时先认它,不把条目换掉;构建收尾(发布或丢弃)即清空。
    own_token: tuple | None = None
    # 自写盘过渡态(review 第二轮 P2):写前回调置真、写后回调置假。`save_funds` 改文件与
    # 登记 own_token 不是原子的,轮询可能在间隙看到新 stat + 旧 own_token;过渡态期间轮询
    # 保留在途条目并返回 202,由写后校验决定是否接受身份。
    writing: bool = False
    # v1.13.0 阶段 A(首页状态机):`base_value` = 最近一次完整周期发布的那份(覆盖值替换 `value` 时它不变,
    # 覆盖发布据此核「基底没被换掉」);`overlay_rendered_at/_wall` = 最近一次覆盖可见时刻,只供 `refresh.computed_at`
    # 与 fresh 标签使用 —— **重建排队仍只看 `completed`**(周期年龄与覆盖时间分离)。
    # v1.13.x 阶段 B:`value is None` 且 `base_value` 非空 = 资金写入已登记、等资金事件发布(`mark_funds_write`);
    # 读取照旧 202,资金事件发布(`publish_funds_event`)后 `value` 与 `base_value` 同为事件结果。
    base_value: BuiltPage | None = None
    # None = 尚无覆盖(哨兵不能用 0.0:单调钟在刚开机的机器上很小,冷启动恢复的 `completed = clock - age` 可为负,
    # `max(completed, 0.0)` 会把它顶成 0 低报展示年龄 —— v1.13.0 CI 实测 236 s 对 30 min)。
    overlay_rendered_at: float | None = None
    overlay_rendered_wall: float = 0.0
    # v1.13.x 阶段 B:可见值的来源层(LAYER_*),与 `value` 在同一把锁内一起换;读取原样放进 `refresh.layer`。
    # 软写入保留换条目时沿用旧值的层;None = 尚无可见值(新条目 / 资金写入登记后的等待态)。
    layer: str | None = None
    # P1-5:当前可见事实那份完整页面(周期发布 / 预建)的 `BuiltPage.built_at`,与 `persistent_token` 一起
    # 给预建发布做「同一事实不倒退」的判断;软写入保留与资金写入登记换条目时沿用。
    built_at: float | None = None


def source_token(store) -> tuple:
    """只 stat 持仓文件，不读取凭据；写失效代次和北京时间跨日同样参与守门。"""
    path = Path(require_store(store).funds_file)
    try:
        stat = path.stat()
        stamp = (stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
    except FileNotFoundError:
        stamp = None
    scope = getattr(store, "username", None)
    return (today_bjt().isoformat(), str(path), stamp,
            cache_generation("monitor_result", scope), cache_generation("positions", scope),
            cache_generation("funds", scope))


def _file_stamp(path) -> list | None:
    """返回可持久化的文件身份；原子 replace 会同时改变 inode/ctime/mtime。"""
    try:
        stat = Path(path).stat()
    except FileNotFoundError:
        return None
    return [stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size]


def _money_basis_for_identity(store, money_codes, tolerate_unstable):
    try:
        return dashboard_identity.money_basis(store, money_codes)
    except dashboard_identity.MoneyBasisUnstable:
        if not tolerate_unstable:
            raise
        # 官净 / 入账已是软失效(v1.12.41):读不稳只说明它可能在变。摘要记 None —— 与任何已发布身份都不等，
        # 首页按软变化回显旧值并排队重建；资金文件变化(MoneyBasisChanged)与文件损坏照旧向上抛。
        return None


def _evidence_source(evidence) -> list:
    """官方证据来源标识的 JSON 形态(身份落盘、跨进程传递后仍能逐项相等)。"""
    return json.loads(json.dumps(evidence.source))


def _same_evidence_as_base(value, base_value) -> bool:
    """状态机在基底上重算出来的页面(复合 / 行情覆盖 / 资金事件),分组所用的官方证据来源必须与基底相同。

    换可见值之前的最后一道核对:重算的页面没带来源、或带的不是基底那一份,都不换(条目的盘上身份记的是基底那份)。
    """
    return getattr(value, "evidence_source", None) == getattr(base_value, "evidence_source", None)


def _evidence_matches(value, identity) -> bool:
    """这一页分组用的官方证据,与这份盘上身份里记的是不是同一份。页面不涉及(没带来源)时算一致。"""
    source = getattr(value, "evidence_source", None)
    return source is None or (isinstance(identity, dict) and identity.get("market_evidence_source") == source)


def _dashboard_disk_identity(store, *, tolerate_unstable_money=False) -> dict:
    """冷启动快照绑定的盘上事实身份，不读取或记录任何资产明文。

    `tolerate_unstable_money` 只给首页回显判断与软写入保留用；构建、发布、落盘与冷启动恢复照旧严格。"""
    store = require_store(store)
    data_root = Path(config.CACHE_FILE).parent
    # 金额依据只覆盖承载金额事实的基金;纯自选的官净变化与行情一样只触发后台更新。
    codes, money_codes = dashboard_identity.fund_code_sets(store)
    evidence = market_facts.snapshot()
    return {
        "day": today_bjt().isoformat(),
        "account": store.username,
        "code_version": os.environ.get("FC_VERSION", "").strip() or None,
        "code_fingerprint": _CODE_FINGERPRINT,
        "funds": _file_stamp(store.funds_file),
        "money_basis": _money_basis_for_identity(store, money_codes, tolerate_unstable_money),
        "quant_entries": json.loads(json.dumps(dashboard_identity.cache_identity(codes))),
        "user_cache": _file_stamp(getattr(store, "user_cache_file", Path(store.root) / "user_cache.json")),
        "quant_cache": _file_stamp(config.CACHE_FILE),
        "anchor_overrides": _file_stamp(data_root / "anchor_overrides.json"),
        "anchor_resolve_cache": _file_stamp(data_root / "anchor_resolve_cache.json"),
        "nav_confirm_log": _file_stamp(nav_confirm_log.log_file_path()),
        # v1.16.0:页面的「A股 / 海外」分组取决于正式资料里的官方市场证据;资料更新改了归属时持仓与行情文件都没变,
        # 所以把这些基金的证据放进身份(软变化:先回显旧页并排队重建)。同时记下这份证据的来源(哪一版文件 /
        # 没有 / 读不出来),两者出自同一次读取:发布与保存首页时拿它核对「页面分组用的是不是同一份证据」。
        "market_evidence": json.loads(json.dumps(market_facts.evidence_identity(codes, evidence.table))),
        "market_evidence_source": _evidence_source(evidence),
        **({"disclosure_timing": json.loads(json.dumps(disclosure_timing.file_identities(codes)))}
           if disclosure_timing.mode() == "auto" else {}),
        "disclosure_mode": disclosure_timing.mode(),
    }


def _hard_identity(identity):
    '不得回显旧金额的身份：跨日、账户、代码版本 / 指纹与资金文件(份额、成本、流水、在途)。'
    if not isinstance(identity, dict):
        return None
    fields = ("day", "account", "code_version", "code_fingerprint", "funds", "disclosure_mode")
    return {key: identity.get(key) for key in fields}


def _soft_write_keeps_money(before, after):
    """软写入前后两份首页身份都可读，且除资金文件 stamp 外的硬身份(日期、账户、代码版本)完全一致：
    本次写入不改资金事实(调用方保证),期间也没有跨日或换版本。官净 / 入账变化是软变化，不影响保留。"""
    if not isinstance(before, dict) or not isinstance(after, dict):
        return False
    hard_before, hard_after = _hard_identity(before), _hard_identity(after)
    hard_before.pop("funds")
    hard_after.pop("funds")
    return hard_before == hard_after


@dataclass(frozen=True)
class SoftWriteMark:
    """软写入的写前标记:同一把资金锁内、写盘前取的 source token 与首页盘上身份(读不出为 None)。"""
    token: tuple
    identity: dict | None


def _dashboard_snapshot_path(store, variant: str = "") -> Path:
    name = DASHBOARD_SNAPSHOT_FILE if not variant else f".dashboard_snapshot-{variant}.json"
    return Path(require_store(store).root) / name


def _load_dashboard_snapshot(store, *, variant: str = "") -> tuple[BuiltPage, float, dict] | None:
    """读取最近成功 dashboard；跨日、资金文件 / 账户 / 版本变化、读取期间漂移或脏文件都按 miss 处理。
    官净 / 入账在快照之后有变化(v1.12.41 起软失效)照常恢复，读取时判为软变化：先回显并后台重建。"""
    before = _dashboard_disk_identity(store)
    raw = config.load_json_file(_dashboard_snapshot_path(store, variant), None)
    after = _dashboard_disk_identity(store)
    if before != after or not isinstance(raw, dict):
        return None
    completed_wall = raw.get("completed_at")
    if (raw.get("schema") != DASHBOARD_SNAPSHOT_SCHEMA
            or _hard_identity(raw.get("identity")) != _hard_identity(before)
            or not before.get("code_version")
            or not before.get("code_fingerprint")
            or not isinstance(completed_wall, (int, float))
            or isinstance(completed_wall, bool)
            or not math.isfinite(completed_wall)
            or completed_wall > time.time() + 5
            or not isinstance(raw.get("payload"), dict)):
        return None
    quote_meta = raw.get("quote_meta") or None
    if quote_meta is not None and not isinstance(quote_meta, dict):
        return None
    if quote_meta is not None:
        quote_meta = dict(quote_meta)
        try:
            published_wall = float(quote_meta["published_wall"])
            now_wall = time.time()
            if (not math.isfinite(published_wall) or published_wall <= 0
                    or published_wall > now_wall + 5
                    or published_wall > completed_wall + 5):
                return None
            wall_age = max(0.0, now_wall - published_wall)
            quote_meta["published_monotonic"] = time.monotonic() - wall_age
        except (KeyError, TypeError, ValueError):
            return None
    return BuiltPage(raw["payload"], quote_meta), float(completed_wall), raw["identity"]


def _retire_legacy_dashboard_snapshot(store) -> None:
    """首页快照自 v1.11.2 按 admin/nonadmin 分文件，旧的不分角色快照已无任何读写方。

    分角色快照落盘成功后顺手删除旧文件，避免含旧金额的过期副本长期留在账户目录；
    删除失败只记日志，不影响本轮快照。
    """
    legacy = _dashboard_snapshot_path(store)
    try:
        legacy.unlink()
    except FileNotFoundError:
        return
    except OSError:
        logger.warning("page.refresh.legacy_snapshot_cleanup_failed", exc_info=True)


def _save_dashboard_snapshot(store, value: BuiltPage, completed_wall: float, *,
                             expected_source_token, expected_identity, token_reader,
                             variant: str = ""):
    """只用构建收尾身份原子保存。

    返回 True 表示已有可恢复的同身份快照：可能是本轮刚写，也可能命中 60 秒写盘节流；
    False 表示身份漂移、版本身份不可用或写入失败，本轮仅保留内存结果。
    """
    store = require_store(store)
    try:
        if (not isinstance(expected_identity, dict)
                or not expected_identity.get("code_version")
                or not expected_identity.get("code_fingerprint")
                or not _evidence_matches(value, expected_identity)
                or token_reader() != expected_source_token
                or _dashboard_disk_identity(store) != expected_identity):
            return False
        path = _dashboard_snapshot_path(store, variant)
        with _SNAPSHOT_PERSISTED_LOCK:
            previous = _SNAPSHOT_PERSISTED.get(str(path))
            if (previous is not None and previous[1] == expected_identity
                    and 0 <= completed_wall - previous[0] < SNAPSHOT_PERSIST_MIN_SECONDS):
                return True
        # v1.12.8：payload 落盘前按路由同一规则（FastAPI jsonable_encoder：Decimal → float，
        # 无小数位 → int）编码，冷启动恢复后原样返回的响应与实时 /api/dashboard 同为 JSON number。
        # 此前 save_json_file 的 decimal_default 把 Decimal 写成定点字符串，恢复后前端分组卡对
        # preview_daily_pnl 等做 `+=` 变成字符串拼接。jsonable_encoder 返回新容器、不改入参：内存中
        # 已发布的 BuiltPage 仍是 Decimal；发布 / 稳定化 / 节流只比 token 与身份、不比 payload。
        # 恢复路径不变；v1.12.7 及更早写的字符串快照因 code_version / code_fingerprint 不同不会被恢复。
        try:
            payload = jsonable_encoder(value.payload)
            # 非有限值（含 Decimal NaN / Infinity 编码出的 float）实时路由同样无法输出
            # （DecimalJSONResponse allow_nan=False → 500）：不写 NaN / Infinity 字面量，也不再像
            # decimal_default 那样兜底成 "0"，本轮放弃落盘、保留上一份快照。sNaN 在编码时即抛 ValueError。
            json.dumps(payload, allow_nan=False)
        except ValueError as exc:
            logger.warning("page.refresh.persist_skipped kind=dashboard reason=not_json_compliant error=%s", exc)
            return False
        Path(store.root).mkdir(parents=True, exist_ok=True)
        config.save_json_file(path, {
            "schema": DASHBOARD_SNAPSHOT_SCHEMA,
            "identity": expected_identity,
            "completed_at": completed_wall,
            "payload": payload,
            "quote_meta": value.quote_meta or None,
        }, mode=0o600)
        try:
            os.chmod(path, 0o600)
            if stat.S_IMODE(path.stat().st_mode) & 0o077:
                raise PermissionError("dashboard 快照权限未收紧到 0600")
        except OSError:
            # 权限保护失败时原子覆盖成不含资产的失效壳；恢复端 schema 校验会按 miss。
            config.save_json_file(
                path, {"schema": "dashboard_snapshot_unavailable"}, mode=0o600,
            )
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            return False
        valid = (token_reader() == expected_source_token
                 and _dashboard_disk_identity(store) == expected_identity)
        if valid:
            with _SNAPSHOT_PERSISTED_LOCK:
                _SNAPSHOT_PERSISTED[str(path)] = (completed_wall, expected_identity)
            # 新快照通过最终身份校验后才清旧文件；写盘后身份漂移时保留旧快照，不让两者同时失效。
            if variant:
                _retire_legacy_dashboard_snapshot(store)
        return valid
    except Exception:  # noqa: BLE001 — 快照是可丢缓存，不能拖垮成功 dashboard。
        logger.warning("page.refresh.persist_failed kind=dashboard", exc_info=True)
        return False


class PageRefresh:
    """两项在途工作、32 个结果/等待项；FIFO 防饥饿，同 key 只登记一次。"""

    def __init__(self, *, workers=2, capacity=32, clock=time.monotonic):
        self._workers = workers
        self._capacity = capacity
        self._clock = clock
        self._lock = Lock()
        self._entries = OrderedDict()
        self._running = {}
        self._waiting = OrderedDict()
        # v1.15.3(11-10 审查 P2):等待列表里每个 key 的入队时刻,给后台任务(收益走势等)做等待补偿。
        self._waiting_since: dict = {}
        self._executor = None
        self._generation = 0
        # v1.13.0 阶段 A(Review R3 P1):被钉住的条目(状态机正处于「预检 → 记证据 → 换值」)不参与容量淘汰。
        # {key: 钉住计数};所有淘汰入口统一走 `_evict_overflow_locked`。
        self._pinned: dict = {}
        # v1.15.3:资金文件读不出(损坏)第一次被看到的时刻 {key: clock};持续超过确认时长就给明确错误。
        self._unreadable_since: dict = {}

    def pin(self, key) -> None:
        """钉住条目:任何路径的容量淘汰都跳过它,直到 `unpin`。可嵌套(计数)。"""
        with self._lock:
            self._pinned[key] = self._pinned.get(key, 0) + 1

    def unpin(self, key) -> None:
        with self._lock:
            remaining = self._pinned.get(key, 0) - 1
            if remaining <= 0:
                self._pinned.pop(key, None)
            else:
                self._pinned[key] = remaining

    def _evict_overflow_locked(self) -> None:
        """容量淘汰(须已持 `_lock`):从最旧起淘汰**未钉住**的条目;全部被钉住时暂不淘汰(容量只是上限,不是硬约束)。"""
        while len(self._entries) > self._capacity:
            victim = next((key for key in self._entries if key not in self._pinned), None)
            if victim is None:
                return
            self._entries.pop(victim, None)
            self._waiting.pop(victim, None)

    @property
    def enabled(self):
        with self._lock:
            return self._executor is not None

    def start(self):
        with self._lock:
            if self._executor is not None:
                return True
            if self._running:
                return False
            self._generation += 1
            self._executor = ThreadPoolExecutor(max_workers=self._workers, thread_name_prefix="page-refresh")
            return True

    def stop(self):
        with self._lock:
            executor, self._executor = self._executor, None
            self._generation += 1
            self._entries.clear()
            self._waiting.clear()
            running = len(self._running)
        logger.info("page.refresh.stop running=%d", running)
        if executor is not None:
            # 至多 workers 项已派发工作均收尾，避免取消尚未入场任务后遗留 running 槽。
            # 关停代次已失效，旧工作不能再发布；收尾前 start() 拒绝重启。
            executor.shutdown(wait=False, cancel_futures=False)

    def _dispatch_locked(self):
        """池内只提交能立刻占工位的任务，等待列表另有容量上限且先进先出。"""
        while self._executor is not None and self._waiting and len(self._running) < self._workers:
            # 收益深抓最多占一个工位；保留首页工位，不抢占已运行任务。
            # v1.15.3(11-10 审查 P2):首页一直有任务时,后台任务等满 BACKGROUND_MAX_WAIT_SECONDS 就轮到它
            # (仍只占允许给后台的那个工位),不再无限期排在首页后面。
            background = sum(key[0] != "dashboard" for key in self._running)
            background_slot = not (self._workers > 1 and background >= self._workers - 1)
            dashboards = [key for key in self._waiting if key[0] == "dashboard"]
            overdue = None
            if dashboards and background_slot:
                now = self._clock()
                overdue = next((key for key in self._waiting if key[0] != "dashboard"
                                and now - self._waiting_since.get(key, now) >= BACKGROUND_MAX_WAIT_SECONDS), None)
            if overdue is not None:
                key = overdue
            elif dashboards:
                key = dashboards[0]
            else:
                if not background_slot:
                    break
                key = next(iter(self._waiting))
            work = self._waiting.pop(key)
            self._waiting_since.pop(key, None)
            (entry, generation, token_reader, builder, monitor_max_age, persist,
             persistent_token_reader) = work
            if self._entries.get(key) is not entry or generation != self._generation:
                continue
            self._running[key] = entry
            try:
                self._executor.submit(self._build, key, entry, generation, token_reader, builder,
                                      monitor_max_age, persist, persistent_token_reader)
            except RuntimeError:
                self._running.pop(key, None)
                entry.failed = True
                entry.retry_at = self._clock() + 30.0

    def read(self, key, token_reader, builder, *, ttl=FRESH_SECONDS, max_age=MAX_AGE_SECONDS, scope=None,
             monitor_max_age=None, strong_token=None, allow_running_strong_drift=False,
             persist=None, persistent_token_reader=None, serve_token_reader=None):
        """`monitor_max_age`:构建期间 monitor 结果槽可接受的最大年龄(秒),None = 默认 5s。

        `serve_token_reader`(v1.12.41):回显判断用的盘上身份，缺省同 `persistent_token_reader`。首页传
        容忍「金额依据读不稳」的版本；排队构建仍用严格的 `persistent_token_reader` 验证并发布。

        v1.13.x 阶段 B:200 响应的 `refresh` 多一个 `layer`(可见值来源层 `LAYER_*`,与可见值同一把锁内取);
        202 / 503 体不变。"""
        identity_reader = serve_token_reader or persistent_token_reader
        token = token_reader()
        identity_started = time.perf_counter()
        try:
            persistent_token = identity_reader() if identity_reader is not None else None
        except dashboard_identity.FundsFileUnreadable as exc:
            # v1.15.3(11-10 审查 P2):盘上资金文件本身坏了。短暂出现仍按「更新中」(给并发恢复留余地),
            # 持续 FUNDS_UNREADABLE_CONFIRM_SECONDS 以上就返回明确错误,不再无限「更新中」。
            _log_identity_unreadable(key[0], exc)
            return self._funds_unreadable(key)
        except (OSError, ValueError, RuntimeError) as exc:
            # 资金文件读取期间变化、文件不可读或损坏时禁止回显资产；由后续请求重试完整构建。
            _log_identity_unreadable(key[0], exc)
            return self._pending()
        finally:
            # v1.12.53:回显前后两次盘上身份核对同名累加(stage_calls 通常为 2)。
            record_stage("page_identity", (time.perf_counter() - identity_started) * 1000)
        now = self._clock()
        if self._unreadable_since:
            with self._lock:
                self._unreadable_since.pop(key, None)
        # v1.13.0 阶段 A(Review R2 P1):硬失效换条目 / 容量淘汰与状态机的「记证据 → 换值」在同一把账户发布锁下有全序
        # (状态机关闭时为空上下文;锁序恒为 账户锁 → self._lock)。
        with _state_publish_lock(key), self._lock:
            entry = self._entries.get(key)
            # 身份相同 = token 未变;或者变化恰是在途构建自己已验证的写盘(own_token),
            # 或它正处在写盘过渡态(writing:文件可能已改、身份尚未登记)—— 这两种都保留
            # 条目让它收尾裁定,而不是换条目 → 收尾身份校验失败 → 再排一次长构建。
            own_write_inflight = (entry is not None and self._running.get(key) is entry
                                  and (entry.own_token == token or entry.writing))
            strong_changed = entry is not None and entry.strong_token != strong_token
            running_strong_drift = (
                allow_running_strong_drift and entry is not None
                and self._running.get(key) is entry and entry.token == token
            )
            persistent_changed = (
                entry is not None and entry.persistent_token is not None
                and identity_reader is not None
                and _hard_identity(entry.persistent_token) != _hard_identity(persistent_token)
            )
            persistent_build_drift = (
                persistent_changed and self._running.get(key) is entry
            )
            if entry is None or ((strong_changed or persistent_changed or entry.token != token)
                                 and not own_write_inflight and not running_strong_drift
                                 and not persistent_build_drift):
                entry = _Entry(token, strong_token=strong_token)
                self._entries[key] = entry
            self._entries.move_to_end(key)
            self._evict_overflow_locked()
            age = max(0.0, now - entry.completed)
            # v1.13.0 阶段 A:展示年龄取「完整周期 / 覆盖」中较新的一个,只影响 fresh 标签与 computed_at;
            # 下面的重建排队判定仍按 `age`(完整周期年龄),覆盖发布永不推迟或取消周期。
            last_rendered = (entry.completed if entry.overlay_rendered_at is None
                             else max(entry.completed, entry.overlay_rendered_at))
            display_age = max(0.0, now - last_rendered)
            # 自写盘在途期间条目里的旧值是结算前的资金事实,与外部改盘同样不再服务(202 等新结果)。
            servable = (entry.value is not None and entry.token == token and not persistent_changed
                         and entry.strong_token == strong_token)
            soft_changed = (entry.persistent_token is not None and identity_reader is not None
                            and entry.persistent_token != persistent_token)
            fresh = servable and display_age < ttl and not soft_changed
            rebuild_due = not (servable and age < ttl and not soft_changed)
            if rebuild_due and now >= entry.retry_at and key not in self._running and self._executor is not None:
                if key not in self._waiting:
                    self._waiting_since[key] = now
                self._waiting[key] = (
                    entry, self._generation, token_reader, builder, monitor_max_age, persist,
                    persistent_token_reader,
                )
                self._dispatch_locked()
            # 锁内只取已发布引用；复制、响应投影和再次校验都放在锁外。
            value = entry.value if servable and age < max_age else None
            layer = entry.layer
            # v1.15.3(11-10 审查 P2):完整重建失败优先于「新鲜」—— 行情覆盖会一直刷新展示时间,
            # 旧逻辑下重建失败最长 15 分钟仍标 fresh。失败时照样回显上次结果,但状态如实给 error。
            state = "error" if entry.failed else "fresh" if fresh else "refreshing"
            completed_wall = max(entry.completed_wall, entry.overlay_rendered_wall)
            rebuilt_wall = entry.completed_wall
            age = display_age
            failed = entry.failed
            retry_seconds = max(5.0, entry.retry_at - now) if failed else RETRY_SECONDS
        if value is None:
            return self._pending(failed=failed, retry_seconds=retry_seconds)
        # 收益接口只复制请求分组，避免三次 HTTP 读取各复制一整份三组结果。
        result = copy.deepcopy(value.payload if scope is None else value.payload[scope])
        identity_started = time.perf_counter()
        try:
            still_current = (token_reader() == token
                             and (entry.persistent_token is None or identity_reader is None
                                  or _hard_identity(identity_reader())
                                  == _hard_identity(persistent_token)))
        except (OSError, ValueError, RuntimeError):
            still_current = False
        finally:
            record_stage("page_identity", (time.perf_counter() - identity_started) * 1000)
        if not still_current:
            return self._pending()
        refresh = {
            "state": state,
            "computed_at": datetime.fromtimestamp(completed_wall, timezone.utc).isoformat(),
            # v1.15.3:完整重建(持仓 / 收益整页重算)最近一次成功的时间;computed_at 含行情覆盖,两者分开展示。
            "rebuilt_at": datetime.fromtimestamp(rebuilt_wall, timezone.utc).isoformat(),
            "age_ms": round(age * 1000, 1),
            "retry_after_ms": round(retry_seconds * 1000),
            # v1.13.x 阶段 B:可见值来源层(cycle / overlay / funds_event / restored);202 体不带。
            "layer": layer,
        }
        if key[0] == "dashboard":
            result["refresh"] = refresh
            valuation = result.get("valuation")
            if isinstance(valuation, dict):
                valuation["cached"] = True
                # 原构建耗时不能冒充本次 HTTP 服务耗时；真实请求耗时仍由中间件记录。
                valuation["server_elapsed_ms"] = None
                valuation["snapshot"] = quote_stream.describe(value.quote_meta)
        elif key[0] == "returns_bootstrap":
            result["refresh"] = refresh
        elif scope is not None:
            result["refresh"] = refresh
        else:
            for payload in result.values():
                payload["refresh"] = dict(refresh)
        return result

    def entry_on_base(self, key, base_value) -> bool:
        """v1.13.0 阶段 A:条目当前是否仍以 `base_value` 为基底(状态机记证据前的廉价预检)。"""
        return self.base_state(key, base_value) == BASE_ON

    def base_state(self, key, base_value, *, token=None) -> str:
        """v1.13.x 阶段 B:条目与状态机基底的关系(锁内一次判定,供覆盖 / 资金事件预检)。

        - `BASE_REPLACED`:条目不在 / 停服 / 条目已不以 `base_value` 为基底(被硬失效、软写入、预建、恢复、淘汰换掉);
        - `BASE_SUPERSEDED`:仍以它为基底,但 `token` 给定且与条目不等(之后又有资金写入登记换了条目);
        - `BASE_AWAITING_FUNDS`:仍以它为基底、但可见值已清空 —— 资金写入已登记(`mark_funds_write`),等资金事件发布;
        - `BASE_ON`:仍以它为基底且有可见值(阶段 A 的「在基底上」)。
        """
        with self._lock:
            entry = self._entries.get(key)
            if entry is None or self._executor is None:
                return BASE_REPLACED
            ref = entry.base_value if entry.base_value is not None else entry.value
            if ref is None or ref is not base_value:
                return BASE_REPLACED
            if token is not None and entry.token != token:
                return BASE_SUPERSEDED
            return BASE_AWAITING_FUNDS if entry.value is None else BASE_ON

    def publish_overlay(self, key, base_value, value) -> bool:
        """v1.13.0 阶段 A:状态机把「同一基底 + 新行情」的覆盖值换成可见值。

        只在条目仍以 `base_value` 为基底时成立(基底被新周期换掉 → False,覆盖值作废);只改 `value`、来源层(`overlay`,v1.13.x 阶段 B)与覆盖时刻,
        **不动** `completed` / token / 身份 —— 周期重建排队与身份守门与此前逐字相同。
        """
        if not isinstance(value, BuiltPage):
            return False
        with self._lock:
            entry = self._entries.get(key)
            if entry is None or entry.value is None or self._executor is None:
                return False
            if (entry.base_value if entry.base_value is not None else entry.value) is not base_value:
                return False
            if not _same_evidence_as_base(value, base_value):
                return False
            entry.value = value
            entry.layer = LAYER_OVERLAY
            entry.overlay_rendered_at = self._clock()
            entry.overlay_rendered_wall = time.time()
            return True

    def mark_funds_write(self, key, after_token, base_value, *, before_token=None) -> bool:
        """v1.13.x 阶段 B:资金写入(买卖 / 设置持仓 / 分红填写 / 删除)已落盘,状态机有可用基底 → 换成「等资金事件」的新条目。

        由 `dashboard_state.register_funds_write` 在写路由的资金锁内、`_save` 与两个读缓存失效之后调用(账户发布锁内)。
        只在条目仍以 `base_value` 为基底、与写后 token 同一北京日、且(给了 `before_token` 时)条目 token 恰为写前 token
        时成立。**换新 `_Entry`**(不能就地改 token:写前起跑的在途构建收尾按条目身份判发布,就地改会让它以写前资金发布):
        token = 写后 token、`persistent_token=None`(读取不再按冷启动身份判硬 / 软变化,只认 token)、`value=None`(资金
        事件发布前读取照旧 202,绝不回显写前金额)、`base_value` 沿用旧基底(状态机据此核「基底没被换掉」)、已过新鲜期
        (下一次读取照常排队完整周期重建)。排队中的旧条目任务作废;**不放弃状态机基底**。返回是否换了条目。
        """
        if base_value is None or not isinstance(after_token, tuple) or not after_token:
            return False
        with _state_publish_lock(key):
            with self._lock:
                entry = self._entries.get(key)
                if entry is None or self._executor is None:
                    return False
                ref = entry.base_value if entry.base_value is not None else entry.value
                if ref is None or ref is not base_value:
                    return False
                if not entry.token or entry.token[0] != after_token[0]:
                    return False                  # 跨北京日:不沿用昨天的基底,照旧硬失效
                if before_token is not None and entry.token != before_token:
                    return False                  # 中间夹了未登记的写入:照旧硬失效
                now = self._clock()
                self._entries[key] = _Entry(
                    token=after_token, strong_token=entry.strong_token, persistent_token=None,
                    value=None, base_value=ref, completed=min(entry.completed, now - FRESH_SECONDS),
                    completed_wall=entry.completed_wall, layer=None, built_at=entry.built_at,
                )
                self._waiting.pop(key, None)
                return True

    def publish_funds_event(self, key, after_token, base_value, value) -> bool:
        """v1.13.x 阶段 B:状态机把「派生基底(写后资金视图 + 基底缓存副本)」算出的整页换成可见值。

        只在条目 token 仍是该次写入的写后 token、且仍以 `base_value` 为基底时成立(可见值允许为 None ——
        正是 `mark_funds_write` 留下的等待态);成立则 `value` 与 `base_value` 都换成它(之后的覆盖以它为基底)、来源层记 `funds_event`、
        覆盖时刻记为现在。**不动** `completed`:已过新鲜期,下一次读取照常排队完整周期重建,期间回显资金事件结果。
        调用方(状态机)须持账户发布锁,并已在同一把锁内用 `base_state(..., token=after_token)` 预检后才记证据。
        """
        if not isinstance(value, BuiltPage) or base_value is None:
            return False
        with self._lock:
            entry = self._entries.get(key)
            if entry is None or self._executor is None or entry.token != after_token:
                return False
            if (entry.base_value if entry.base_value is not None else entry.value) is not base_value:
                return False
            if not _same_evidence_as_base(value, base_value):
                return False
            entry.value = value
            entry.base_value = value
            entry.layer = LAYER_FUNDS_EVENT
            entry.overlay_rendered_at = self._clock()
            entry.overlay_rendered_wall = time.time()
            return True

    def _prebuild_mark_locked(self, key, value):
        """预建发布前的条目快照(须已持 `_lock`)。停服、该页正在构建、或已发布同一份事实的较晚构建 → None(不发布)。

        快照 = (页面后台代次, 条目对象, 条目基底, 条目 token, 条目周期完成时刻)。换条目(硬失效 / 软写入保留 /
        资金写入登记 / 另一次预建 / 淘汰 / 恢复)、完整周期发布与资金事件发布(都会换基底)、停服重启(代次)
        都会让它变。只换行情不换基底，但每次检查都重新比对可见行情版本。"""
        if self._executor is None or key in self._running:
            return None
        entry = self._entries.get(key)
        if entry is None:
            return (self._generation, None, None, None, None)
        if entry.value is not None and entry.persistent_token is not None and entry.persistent_token == value.facts:
            if entry.built_at is not None and value.built_at is not None and entry.built_at > value.built_at:
                return None
            # 同样的盘上事实，较晚算完的页面也可能用的是旧行情。不能只比基底或构建时刻。
            shown, incoming = _visible_market(entry.value), _visible_market(value)
            if entry.layer == LAYER_OVERLAY and (shown is None or incoming is None):
                return None
            if shown is not None and (incoming is None or any(a < b for a, b in zip(incoming, shown))):
                return None
        ref = entry.base_value if entry.base_value is not None else entry.value
        return (self._generation, entry, ref, entry.token, entry.completed)

    @staticmethod
    def _same_mark(current, seen) -> bool:
        return (current[0] == seen[0] and current[1] is seen[1] and current[2] is seen[2]
                and current[3] == seen[3] and current[4] == seen[4])

    def publish_dashboard(self, store, value, *, source, variant="nonadmin", completed_wall=None):
        """定时预建 / 官净写后刷新的首页发布:只在这一页仍是最新事实、且期间没有更新的页面发布时换可见值。

        P1-5(2026-12 审查):身份核对与换值必须一体，拒绝时原页面与状态机基底一律不动。乐观并发三步:
        ① `_lock` 内取条目快照(`_prebuild_mark_locked`),并做版本顺序预检(同一份事实不倒退);
        ② 不持锁预检来源 token 与盘上身份，旧页面不占账户发布锁;
        ③ 账户发布锁内再核一次盘上身份和来源 token(不在全局页面锁里做 IO)，再在 `_lock` 内确认
           ① 的快照原样未变、该页没有在构建、页面后台没有换代，才换条目并放弃状态机基底。
        ② 到 ③ 之间若有任何发布(完整周期、资金事件、另一次预建、换条目),快照失配，回到 ① 重来(有界);
        旧事实重来时 ② 就过不去。由此「后换值的一方，核对盘上身份的时刻一定晚于前一方换值」:构建自较旧
        事实的页面盖不住已发布的较新页面;同一份事实同时比较构建时刻与各项行情版本。

        返回是否换上了内存页面。快照落盘是附带工作，落盘失败只记日志，不改变返回值(内存已换就答 True)。"""
        if not isinstance(value, BuiltPage) or value.facts is None:
            return False
        owner = (getattr(store, "username", None), str(getattr(store, "root", "legacy")))
        key = ("dashboard", owner, (variant,))
        published = None
        for _attempt in range(PUBLISH_DASHBOARD_ATTEMPTS):
            with self._lock:
                seen = self._prebuild_mark_locked(key, value)
            if seen is None:
                return False
            token = source_token(store)
            try:
                identity = _dashboard_disk_identity(store)
            except dashboard_identity.IdentityDrift:
                return False                         # 盘上事实正在变化:这一页已不是最新，不发布
            if token != source or value.facts != identity or not _evidence_matches(value, identity):
                return False
            # v1.13.0 阶段 A:预建换条目也在账户发布锁内进行,并放弃该账户的基底(覆盖停到下一次完整周期),
            # 让状态机「预检 → 记证据 → 换可见值」之间不会被别的基底替换插进来。
            with _state_publish_lock(key):
                try:
                    if _dashboard_disk_identity(store) != identity:
                        return False
                except dashboard_identity.IdentityDrift:
                    return False
                if source_token(store) != source:
                    return False
                with self._lock:
                    current = self._prebuild_mark_locked(key, value)
                    if current is None:
                        return False
                    if not self._same_mark(current, seen):
                        continue                     # 核对期间有别的发布:重取快照再核
                    wall = time.time() if completed_wall is None else completed_wall
                    self._waiting.pop(key, None)
                    self._entries[key] = _Entry(
                        token=token, persistent_token=identity, value=value,
                        completed=self._clock(), completed_wall=wall, layer=LAYER_CYCLE,
                        built_at=value.built_at,
                    )
                    self._entries.move_to_end(key)
                    self._evict_overflow_locked()
                _state_drop_base(key)
            published = (token, identity, wall)
            break
        if published is None:
            logger.info("page.refresh.prebuild_superseded attempts=%d", PUBLISH_DASHBOARD_ATTEMPTS)
            return False
        token, identity, wall = published
        if not _save_dashboard_snapshot(
                store, value, wall, expected_source_token=token,
                expected_identity=identity, token_reader=lambda: source_token(store),
                variant=variant):
            logger.info("page.refresh.prebuild_persist_skipped kind=dashboard")
        return True

    def restore_dashboard(self, key, token_reader, store, *, variant=""):
        """进程冷启动时把仍与盘上事实一致的账户快照装入内存槽。"""
        with self._lock:
            if key in self._entries:
                return
        try:
            restored = _load_dashboard_snapshot(store, variant=variant)
        except Exception:  # noqa: BLE001 — 冷启动缓存不可读时按 miss 后台重建。
            logger.warning("page.refresh.restore_failed kind=dashboard", exc_info=True)
            return
        if restored is None:
            return
        value, completed_wall, identity = restored
        token = token_reader()
        # 文件读取与 token 读取之间若有资金写入，第二次身份核验会拒绝恢复。
        try:
            if _hard_identity(_dashboard_disk_identity(store)) != _hard_identity(identity):
                return
        except (OSError, ValueError, RuntimeError):
            return
        age = max(0.0, time.time() - completed_wall)
        entry = _Entry(
            token=token,
            persistent_token=identity,
            value=value,
            completed=self._clock() - age,
            completed_wall=completed_wall,
            layer=LAYER_RESTORED,
        )
        with _state_publish_lock(key), self._lock:
            self._entries.setdefault(key, entry)
            self._entries.move_to_end(key)
            self._evict_overflow_locked()

    def retire_owner_dashboards(self, store):
        """硬资金写入后立即退役该账户所有首页变体，已在计算的旧候选也不能发布。"""
        owner = (store.username, str(store.root))
        with self._lock:
            keys = [key for key in self._entries if key[0] == "dashboard" and key[1] == owner]
        for key in keys:
            with _state_publish_lock(key):
                with self._lock:
                    self._entries.pop(key, None)
                    self._waiting.pop(key, None)
                _state_drop_base(key)

    def keep_after_soft_write(self, owner, before, after, *, identity=None, before_identity=None):
        """自选 / 元信息写入(不改任何资金事实)后保留本账户已发布首页，返回保留条数。

        只认调用方在同一把资金锁内拿到的「写前 before → 写后 after」恰好一次的身份跃迁：
        条目 token 必须等于 before(中间夹了别的写入就对不上，照旧硬失效 202)。还要用冷启动身份
        证明三方一致:旧结果的硬身份 == 写前盘上(before_identity),且写前 / 写后除资金文件 stamp 外的
        硬身份不变(identity);任一身份读不出或对不上都不保留。v1.12.41 起官净 / 入账事实是软变化，
        不在硬身份里，期间官净落盘不妨碍保留(下一次读取照常回显旧值并重建)。跨北京日、尚无已发布值、
        处于失败退避的条目同样不保留。只保留首页条目;收益页照旧硬失效重建。
        保留方式是**换新条目**(旧值、after 身份、已过新鲜期):下一次读取回显旧值并标
        refreshing、同时排队重建;在途构建因条目已被替换，收尾时按既有规则丢弃，不会把
        缺少新自选行的结果当新鲜值发布。"""
        if not before or not after or before[0] != after[0]:
            return 0
        if not _soft_write_keeps_money(before_identity, identity):
            return 0
        verified = _hard_identity(before_identity)
        kept = 0
        with self._lock:
            candidates = [key for key in self._entries if key[1] == owner and key[0] == "dashboard"]
        for key in candidates:
            # v1.13.0 阶段 A(Review R2 P1):软写入换条目同样进账户发布锁,并放弃该账户基底(自选 / 元信息已变,
            # 覆盖停到下一次完整周期;新条目已过新鲜期,下一次读取照常排队重建)。
            with _state_publish_lock(key):
                with self._lock:
                    entry = self._entries.get(key)
                    now = self._clock()
                    if (entry is None or entry.value is None or entry.failed or entry.token != before
                            or _hard_identity(entry.persistent_token) != verified):
                        continue
                    self._entries[key] = _Entry(
                        token=after, strong_token=entry.strong_token, persistent_token=identity,
                        value=entry.value, completed=min(entry.completed, now - FRESH_SECONDS),
                        completed_wall=entry.completed_wall, layer=entry.layer, built_at=entry.built_at,
                    )
                    # 排队中的旧条目任务已过时，下一次读取按新条目重新排队。
                    self._waiting.pop(key, None)
                    kept += 1
                _state_drop_base(key)
        return kept

    def _funds_unreadable(self, key):
        now = self._clock()
        with self._lock:
            since = self._unreadable_since.setdefault(key, now)
        if now - since < FUNDS_UNREADABLE_CONFIRM_SECONDS:
            return self._pending()
        body = {"detail": "资金文件读不出(文件已损坏),页面暂时无法显示持仓;需要从备份恢复资金文件后才能恢复正常",
                "code": "funds_unreadable", "retry_after_ms": FUNDS_UNREADABLE_RETRY_SECONDS * 1000}
        return JSONResponse(body, status_code=503,
                            headers={"Retry-After": str(FUNDS_UNREADABLE_RETRY_SECONDS), "Cache-Control": "no-store"})

    @staticmethod
    def _pending(*, failed=False, retry_seconds=RETRY_SECONDS):
        if failed:
            body = {"detail": "数据更新暂时失败，稍后重试", "retry_after_ms": round(retry_seconds * 1000)}
        else:
            body = {"status": "refreshing", "retry_after_ms": RETRY_SECONDS * 1000}
        return JSONResponse(body, status_code=503 if failed else 202,
                            headers={"Retry-After": str(max(1, int(retry_seconds + 0.999))), "Cache-Control": "no-store"})

    def _build(self, key, entry, generation, token_reader, builder, monitor_max_age=None,
               persist=None, persistent_token_reader=None):
        started = self._clock()
        obs = start_observation("GET")
        observation_token = bind_observation(obs)
        outcome = "discarded"
        failure = None
        # 本次构建自己合法改写 funds.json(monitor 结算 pending)的身份,两阶段都在 core 的
        # funds 锁内回调(锁内插不进别的写者):
        #   写前:此刻的资金事实必须仍是构建起点那份(日期 / 失效代次 / 文件 stat 全部相等,
        #        或等于上一次已验证的自写盘 stamp)—— 外部失效 / 外部改盘若发生在自写盘之前,
        #        豁免不成立(review P1);
        #   写后:stat 到的就是自己刚写的这一版,记为 stamp,并挂到条目上供轮询识别(review P2)。
        own_write = {"stamp": None, "pre": None}
        published = False
        completed_wall = 0.0
        persist_value = None
        persist_source = None
        persist_identity = None

        def _before_own_write():
            pre = token_reader()
            clean = pre == (own_write["stamp"] or entry.token)
            own_write["pre"] = pre if clean else None
            with self._lock:
                # 过渡态只在写前身份干净时进入;不干净时本次构建注定丢弃,轮询照常换条目重排。
                entry.writing = clean

        def _on_own_write():
            pre, own_write["pre"] = own_write["pre"], None
            stamp = token_reader() if pre is not None else None
            # 写后只允许文件 stat(下标 2)变化:日期、路径、三个失效代次必须与写前一致 ——
            # funds 锁挡不住跨日与独立的缓存失效(review 第二轮 P1)。
            accepted = (stamp is not None and stamp[:2] == pre[:2] and stamp[3:] == pre[3:])
            with self._lock:
                entry.writing = False
                if accepted:
                    own_write["stamp"] = stamp
                    entry.own_token = stamp
                else:
                    own_write["stamp"] = None        # 本次及之后都不豁免
                    entry.own_token = None

        try:
            if token_reader() != entry.token:
                return
            try:
                initial_identity = (
                    persistent_token_reader() if persistent_token_reader is not None else None
                )
            except Exception:  # noqa: BLE001 — 身份不可读只禁用冷启动快照。
                initial_identity = None
                logger.warning("page.refresh.identity_failed kind=%s phase=before", key[0], exc_info=True)
            with require_persisted_monitor(), \
                    observe_funds_writes(_on_own_write, before_write=_before_own_write), \
                    accept_monitor_age(monitor_max_age):
                value = builder()
                try:
                    completed_identity = (
                        persistent_token_reader() if persistent_token_reader is not None else None
                    )
                except Exception:  # noqa: BLE001 — 身份读取失败拒绝发布资产。
                    completed_identity = None
                    logger.warning("page.refresh.identity_failed kind=%s phase=after", key[0],
                                   exc_info=True)
                completed_source = token_reader()
                if persistent_token_reader is not None and (
                        completed_identity is None
                        or initial_identity is None and value.facts != completed_identity):
                    raise StaleBuild("首页金额依据无法验证，不发布资产")
                if persistent_token_reader is not None and not _evidence_matches(value, completed_identity):
                    # v1.16.0:页面分组用的官方证据与收尾身份里的不是同一份(例如构建时资料读不出来、只能按名称分,
                    # 读收尾身份时又读到了)。盘上身份前后相等也不能放行:整页作废,不发布、不保存。
                    raise StaleBuild("首页分组所用的官方市场资料与收尾身份不是同一份")
                if (initial_identity is not None and initial_identity == completed_identity
                        or value.facts is not None and value.facts == completed_identity):
                    persist_value = value
                    persist_source = completed_source
                    persist_identity = completed_identity
            if (initial_identity is not None and completed_identity is not None
                    and initial_identity.get("money_basis") != completed_identity.get("money_basis")
                    and value.facts != completed_identity):
                # 金额依据漂移且没有消费版本证明时，等待下一次完整重建。
                return
            # 首份结果先完成原有 source token 守门并发布；辅助快照工作不得占首批数据延迟。
            current_token = token_reader()
            # 接受条件二选一:① 资金事实全程未变;② 唯一的变化就是本次构建自己的、写前身份
            # 干净的结算写盘(收尾 token == 写盘那一刻的 stamp)。写盘之后又被外部改动 → 丢弃。
            # ★ 构建结果本身与结算后的 funds 一致:run_monitor 会把结算变更 merge 进内存
            #   fund_list,dashboard 的 positions 段在 monitor 之后重读 funds(见 api_service)。
            accepted_token = None
            if current_token == entry.token:
                accepted_token = entry.token
            elif own_write["stamp"] is not None and current_token == own_write["stamp"]:
                accepted_token = current_token
                outcome = "published_after_own_write"

            def _can_publish_locked() -> bool:
                """本次构建是否仍可发布(状态机在记证据前的预检;与 `_publish_locked` 同一组条件)。"""
                with self._lock:
                    return (accepted_token is not None and self._executor is not None
                            and self._generation == generation and self._entries.get(key) is entry)

            def _publish_locked(display_value):
                """锁内换可见值。`display_value` 可能是基底本身,也可能是状态机算出的复合值(基底 + 新行情)。"""
                nonlocal published, completed_wall, outcome
                with self._lock:
                    if (accepted_token is not None and self._executor is not None
                            and self._generation == generation and self._entries.get(key) is entry
                            and _same_evidence_as_base(display_value, value)):
                        # 自写盘接受时把条目身份换成写盘后的 token:后续 read() 的 stat 对得上,
                        # 不会再把这份刚发布的结果当旧快照丢掉。
                        entry.token = accepted_token
                        # 冷启动恢复身份只守旧快照；本轮新结果已走完整构建收尾校验。
                        entry.persistent_token = completed_identity
                        if value.strong_token is not None:
                            entry.strong_token = value.strong_token
                        entry.base_value = value
                        entry.value = display_value
                        # P1-5:可见事实来自这份完整页面;预建发布据此判断「同一事实不倒退」
                        entry.built_at = getattr(value, "built_at", None)
                        # v1.13.x 阶段 B:复合发布(基底 + 新行情)同属完整周期发布
                        entry.layer = LAYER_CYCLE
                        entry.completed = self._clock()
                        entry.completed_wall = time.time()
                        composite = display_value is not value
                        entry.overlay_rendered_at = entry.completed if composite else None
                        entry.overlay_rendered_wall = entry.completed_wall if composite else 0.0
                        completed_wall = entry.completed_wall
                        published = True
                        entry.failed = False
                        entry.failures = 0
                        if outcome != "published_after_own_write":
                            outcome = "published"
                        return True
                    outcome = "discarded"
                    return False

            if accepted_token is not None and getattr(value, "seed", None) is not None:
                # v1.13.0 阶段 A:首页状态机的统一发布协议 —— 在账户发布锁内先定最终候选(基底或复合值)、只记该候选
                # 的展示证据、再换可见值并换基底;证据闸拒绝基底 → 整份不记不发布,按既有失效规则重建(Review R1 P1)。
                from web.services import dashboard_state
                verdict = dashboard_state.MANAGER.publish_base(key, value, _can_publish_locked, _publish_locked)
                if verdict == "rejected":
                    raise StaleBuild("首页底稿发布校验未通过，等下一次构建")
            else:
                _publish_locked(value)
            if published and persist is not None:
                try:
                    if persist_value is not None:
                        persist(persist_value, completed_wall, persist_source, persist_identity)
                    elif (persistent_token_reader is not None and completed_identity is not None
                          and completed_source == accepted_token):
                        # 首轮 monitor 常会合法写 quant/user cache。内存发布后再做一次**只读缓存**
                        # 投影：monitor/LJJZ 任一 miss 都抛 CacheOnlyMiss，并由这里静默放弃快照。
                        # 辅助异常（含 StaleBuild）绝不能反向把已发布的首份结果标成 failed。
                        stabilize_started = time.perf_counter()
                        try:
                            stable_identity = completed_identity
                            stable_source = completed_source
                            # 沿用原页面 monitor TTL（dashboard 默认 5s），不把旧估值槽与更新后的
                            # shared cache 拼成新快照；过期即 CacheOnlyMiss，安全侧放弃持久化。
                            with cache_only_reads(), accept_monitor_age(monitor_max_age):
                                stabilized = builder()
                            stabilized_identity = persistent_token_reader()
                            stabilized_source = token_reader()
                            if (stable_identity == stabilized_identity
                                    and stable_source == stabilized_source
                                    and _evidence_matches(stabilized, stabilized_identity)):
                                persist(stabilized, completed_wall, stabilized_source,
                                        stabilized_identity)
                        finally:
                            record_stage(
                                "dashboard_persist_stabilize",
                                (time.perf_counter() - stabilize_started) * 1000,
                            )
                except Exception:  # noqa: BLE001 — best effort，不影响已发布内存结果。
                    logger.info("page.refresh.persist_stabilize_skipped kind=%s", key[0])
        except StaleBuild:
            with self._lock:
                entry.failed = False
                entry.failures = 0
                entry.retry_at = 0.0
            outcome = "discarded_stale"
        except Exception as exc:  # noqa: BLE001 — 异常只影响本次更新，不回显资产或上游响应。
            with self._lock:
                entry.failed = True
                entry.failures += 1
                entry.retry_at = self._clock() + (5.0 if entry.failures == 1 else 15.0 if entry.failures == 2 else 30.0)
            outcome = "failed"
            failure = _failure_reason(exc)
        finally:
            with self._lock:
                # 在途自写盘身份只在构建期间有效:收尾后轮询一律按 token 严格比对。
                entry.own_token = None
                entry.writing = False
                if self._running.get(key) is entry:
                    self._running.pop(key, None)
                self._dispatch_locked()
            unbind_observation(observation_token)
            # 后台耗时单独记，不混进 obs.request 或 HTTP p95。失败时附 error(类型 + 项目内抛出位置)。
            record = {
                "kind": key[0], "outcome": outcome,
                "duration_ms": round((self._clock() - started) * 1000, 1),
                "stages": {name: round(ms, 1) for name, ms, _ in obs.stages_snapshot()},
                "metrics": dict(obs.metrics_snapshot()),
                # 次数只保留固定存储阶段：可区分“扫描很多但没写”与“实际刷盘很多”。
                "stage_calls": {name: count for name, _ms, count in obs.stages_snapshot()
                                 if name.startswith(("qcache_", "ledger_v3_"))},
                "dropped_observations": obs.dropped,
            }
            if failure is not None:
                record["error"] = failure
            logger.info("page.refresh %s", json.dumps(record))


def _state_publish_lock(key):
    """首页状态机启用时取该账户(首页条目)的发布锁,否则空上下文(延迟导入避免环)。

    锁序恒为 账户发布锁 → `PageRefresh._lock`;所有换 / 建首页条目的路径(`read()` 硬失效、`keep_after_soft_write`、
    `restore_dashboard`、`publish_dashboard`、`_build` 发布)都在它里面;容量淘汰可能由**别的** key(含非首页请求)发起,
    不走本锁,改由 `pin` / `_evict_overflow_locked` 保护正在提交的条目 —— 两者合起来,状态机的「预检 → 记证据 → 换值」
    不会被任何条目替换或淘汰插进来。"""
    if not (isinstance(key, tuple) and key and key[0] == "dashboard"):
        return nullcontext()
    from web.services import dashboard_state
    if dashboard_state.enabled():
        return dashboard_state.MANAGER.key_lock(key)
    return nullcontext()


def _state_drop_base(key) -> None:
    from web.services import dashboard_state
    if dashboard_state.enabled():
        dashboard_state.MANAGER.drop_base(key)


PAGES = PageRefresh()


def start():
    if os.environ.get("FC_PAGE_BACKGROUND", "1") != "0":
        return PAGES.start()
    return False


def stop():
    PAGES.stop()


def soft_write_token(store):
    """自选 / 元信息写入前的页面标记(source token + 首页盘上身份);页面后台刷新未启用或
    token 读不出时返回 None(保留逻辑整体不生效)。身份读不出时标记里为 None,不保留任何首页。

    它在资金锁内、写盘前调用，只服务于「写后保留旧首页」这一体验优化：任何读取异常都只让
    本次不保留(写后照旧硬失效 202)，绝不能反过来让加自选、改分组、删除、排序等写入失败。"""
    if not PAGES.enabled:
        return None
    try:
        token = source_token(store)
    except Exception:  # noqa: BLE001 — 写前标记失败只放弃保留，不阻断写入
        logger.warning("page.refresh.soft_write_token_failed", exc_info=True)
        return None
    try:
        # 保留只看硬身份；官净 / 入账读不稳是软变化(v1.12.41),不因它放弃保留
        identity = _dashboard_disk_identity(store, tolerate_unstable_money=True)
    except Exception:  # noqa: BLE001 — 身份读不出:标记里为 None,本次不保留首页
        logger.warning("page.refresh.identity_failed kind=dashboard phase=soft_write", exc_info=True)
        identity = None
    return SoftWriteMark(token, identity)


def retire_after_hard_write(store):
    """资金已落盘。首页退役失败时由读路径的资金版本核对接手，写请求仍返回真实结果。"""
    try:
        PAGES.retire_owner_dashboards(store)
    except Exception:  # noqa: BLE001
        logger.warning("退役旧首页失败，将由下一次读取按资金版本失效", exc_info=True)


def keep_published_after_soft_write(store, before):
    """在资金锁内、写盘与读缓存失效**之后**调用：不改资金事实的写入不让首页旧金额消失。

    before 必须是同一把资金锁内、写盘前取的 `soft_write_token(store)`;写后身份在这里
    现取。写前 / 写后身份读失败或硬身份不一致时不保留首页条目，安全侧照旧 202。"""
    if before is None or not PAGES.enabled:
        return 0
    try:
        after = source_token(store)
    except (OSError, ValueError, RuntimeError):
        return 0
    try:
        identity = _dashboard_disk_identity(store, tolerate_unstable_money=True)
    except (OSError, ValueError, RuntimeError):
        identity = None
    owner = (getattr(store, "username", None), str(getattr(store, "root", "legacy")))
    return PAGES.keep_after_soft_write(
        owner, before.token, after, identity=identity, before_identity=before.identity,
    )


def build_dashboard_page(store, build_payload, *, seed=None):
    """只在实际消费资源版本均稳定时签发快照证明，不使用写后 stamp 猜测。

    `seed`(v1.13.0 阶段 A):首页状态机启用时调用方传入的 dict,`build_payload` 会把基底输入填进去;非空才挂到 BuiltPage。"""
    from web.projection_facts import capture_projection_facts, record_projection_read

    data_root = Path(config.CACHE_FILE).parent
    quote_meta = {}
    with capture_projection_facts() as proof:
        # v1.16.0:页面的「A股 / 海外」分组取决于官方市场证据。开头取一次(来源、表、版次出自同一次读取):
        # - 版次不变 = 这一轮所有分组查询用的都是这一份。构建期间换过版(资料更新、没了,或某次读取失败而
        #   退回按名称分)→ 这一页作废重建;
        # - 来源标识随页面带出去(BuiltPage.evidence_source):发布与保存时必须与当时盘上身份里记的来源相同。
        #   「构建前后盘上身份相等」不够——构建一开始资料就读不出来、整页按名称分,读身份时又读到了,
        #   前后身份照样相等。
        evidence = market_facts.snapshot()
        evidence_source = _evidence_source(evidence)
        record_projection_read("market_evidence_generation", evidence.generation, market_facts.generation)
        for name in ("anchor_overrides.json", "anchor_resolve_cache.json"):
            path = data_root / name
            stamp = dashboard_identity.file_identity(path)
            record_projection_read(
                name, stamp, lambda path=path: dashboard_identity.file_identity(path),
            )
        payload = build_payload(quote_meta)
        if market_facts.generation() != evidence.generation:
            raise StaleBuild("官方市场资料在构建期间换版或读取失败")
        # P1-5:页面内容算完的时刻;身份在它之后读，同一份事实的两次构建据此排先后。
        built_at = _build_clock()
        identity = None
        if {"quant", "user_cache", "nav"} <= proof.reads.keys() and proof.current():
            try:
                candidate = _dashboard_disk_identity(store)
            except dashboard_identity.IdentityDrift as exc:
                # 连续身份竞争属于良性过期；不登记失败，不进入失败退避。v1.12.16 起资金代码读取
                # 期间的漂移(fund_code_sets)与金额依据漂移同类处理，此前只认后者、前者会记失败。
                raise StaleBuild("首页金额依据在收尾期间持续变化") from exc
            if proof.current() and candidate.get("market_evidence_source") == evidence_source:
                identity = candidate
    return BuiltPage(payload, quote_meta, facts=identity, seed=seed or None, evidence_source=evidence_source,
                     built_at=built_at)


def page_response(kind, store, builder, *, params=(), scope=None, monitor_max_age=None,
                  strong_token=None, allow_running_strong_drift=False):
    """仅首页两条 HTTP 路由启用；脚本、导出和未启动 lifespan 的直接调用保持同步。"""
    if not PAGES.enabled:
        payload = builder().payload
        return payload if scope is None else payload[scope]
    # v1.12.53:整次回显读取(冷启动恢复、身份核对、结果复制与校验);FastAPI 编码与渲染在路由返回之后，不在此段。
    read_started = time.perf_counter()
    try:
        return _page_read(kind, store, builder, params=params, scope=scope, monitor_max_age=monitor_max_age,
                          strong_token=strong_token, allow_running_strong_drift=allow_running_strong_drift)
    finally:
        record_stage("page_read", (time.perf_counter() - read_started) * 1000)


def _page_read(kind, store, builder, *, params, scope, monitor_max_age, strong_token, allow_running_strong_drift):
    owner = (getattr(store, "username", None), str(getattr(store, "root", "legacy")))
    key = (kind, owner, params)

    def read_token():
        return source_token(store)

    persist = None
    persistent_token_reader = None
    serve_token_reader = None
    if kind == "dashboard":
        variant = str(params[0]) if params else ""
        PAGES.restore_dashboard(key, read_token, store, variant=variant)
        persistent_token_reader = lambda: _dashboard_disk_identity(store)  # noqa: E731
        serve_token_reader = lambda: _dashboard_disk_identity(store, tolerate_unstable_money=True)  # noqa: E731
        persist = lambda value, completed_wall, source, identity: _save_dashboard_snapshot(  # noqa: E731
            store, value, completed_wall, expected_source_token=source,
            expected_identity=identity, token_reader=read_token, variant=variant,
        )

    return PAGES.read(key, read_token, builder, scope=scope,
                      max_age=math.inf if kind in SAME_DAY_STALE_KINDS else MAX_AGE_SECONDS,
                      monitor_max_age=monitor_max_age, strong_token=strong_token,
                      allow_running_strong_drift=allow_running_strong_drift, persist=persist,
                      persistent_token_reader=persistent_token_reader,
                      serve_token_reader=serve_token_reader)
