"""全局手动锚覆盖表(v1.9.0 多用户:手动锚 = 系统级估值口径,不随用户走)。

真源 ``data/anchor_overrides.json``::

    {"_schema_version": "1.0",
     "overrides": {"017192": {"anchor": "sz399930", "desc": "中证有色", ...}}}

取代单用户时代 funds.json item.strategy 的承载位置(v1.9.0 起 funds.json 不再承载
strategy;存量迁移见 core/migrate_multi_user.py)。entry 结构与旧 item.strategy 逐位
兼容(anchor 必填,desc / anchor_source / promoted_* 等附加键原样保留),monitor
`_init_strategies` 的显式覆盖/清表语义不变。

为什么全局:cache[code].strategy 及派生误差四表按基金代码全体用户共享,前提是同一
基金全体用户同一锚 —— per-user 锚会互写 cache.strategy、误差样本混采(2026-07-06
复核拍板,弃「code+锚指纹命名空间」)。写路径:admin API(fund_service)/
scripts/set_fund_anchor.py / scripts/promote_shadow_anchors.py。读路径:monitor
每轮 `_init_strategies` 全表读一次(文件 KB 级,直读零缓存,免一层失效语义)。
所有写方共用严格跨进程文件锁；写前维护两代已校验备份，真源损坏时先恢复，
无可用备份则拒绝写入，避免从空表静默重建并覆盖其他手动锚。
"""
import json
import logging
from pathlib import Path
from threading import RLock

from core import config

logger = logging.getLogger(__name__)

OVERRIDES_SCHEMA_VERSION = "1.0"

# 不把锁对象绑定在 import 期的 DATA_DIR：测试会切换临时 data 根，运维恢复也可能换根。
# 同一路径复用一把严格跨进程锁；拿不到系统文件锁就拒写，真源不能 fail-open。
_OVERRIDES_LOCKS: dict[Path, config._InterProcessRLock] = {}
_OVERRIDES_LOCKS_GUARD = RLock()
_WARNED_CORRUPT_PATHS: set[Path] = set()
_WARNED_INCOMPATIBLE_PATHS: set[Path] = set()


class AnchorOverridesStorageError(RuntimeError):
    """手动锚真源不可安全读写；调用方应中止，不得从空表重建覆盖。"""


def _norm_key(code):
    """override 表的**规范身份** = strip 后的 code(与 `core.fund_sanitizer.canonical_code`
    同一条规则)。

    ★ v1.9.23 codex R10-P2#2:此前写侧(admin API 传规范化 code)与读侧(monitor 拿
    `item["code"]` 原样值 get)是两个身份域 —— 磁盘行是 `" 005827 "` 时,接口把
    override 写到 `"005827"`、返回成功,monitor 却永远查不到,**手动锚静默不生效**;
    清除同理打空。三个写入口(set / update / clear)全部按规范身份读写,读方
    (`load_overrides`)把 legacy 原样 key 归一后返回,规范 key 冲突时胜出。
    """
    return code.strip() if isinstance(code, str) else code


def overrides_file() -> Path:
    """动态从 config.DATA_DIR 派生 —— 测试 monkeypatch DATA_DIR 后自动跟随。"""
    return Path(config.DATA_DIR) / "anchor_overrides.json"


def _overrides_lock():
    """当前 data 根对应的严格跨进程锁。"""
    lock_path = overrides_file().with_name(overrides_file().name + ".lock")
    with _OVERRIDES_LOCKS_GUARD:
        lock = _OVERRIDES_LOCKS.get(lock_path)
        if lock is None:
            lock = config._InterProcessRLock(lock_path, strict=True)
            _OVERRIDES_LOCKS[lock_path] = lock
        return lock


def _backup_paths(path: Path | None = None) -> tuple[Path, Path]:
    src = path or overrides_file()
    return src.with_name(src.name + ".bak"), src.with_name(src.name + ".bak.1")


def _read_document(path: Path) -> tuple[str, dict | None]:
    """读并校验存储壳；schema 不兼容与文件损坏必须是两个独立状态。"""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return "missing", None
    except (OSError, UnicodeError, json.JSONDecodeError):
        return "corrupt", None
    if not isinstance(raw, dict) or not isinstance(raw.get("overrides"), dict):
        return "corrupt", None
    if raw.get("_schema_version") != OVERRIDES_SCHEMA_VERSION:
        # 不能把合法但不兼容的文档当损坏后拿旧备份覆盖；升级代码必须显式提供迁移。
        return "incompatible_schema", raw
    return "ok", raw


def overrides_status() -> str:
    """真源文件的只读状态:``ok`` / ``missing`` / ``incompatible_schema`` / ``corrupt``
    (corrupt = 主文件坏且**无**可用备份;主文件坏但备份可读也报 ``corrupt``,因为读路径拿到的
    是临时视图,不是真源)。T60(v1.10.17)给运维脚本 preflight 用:`load_overrides()` 回空时,
    只有 ``missing`` / ``ok`` 才是合法空表,其余两种是「意外空基线」,不能当作没有覆盖去写。
    不写文件、不发告警(告警仍由读写路径按限频发)。
    """
    with _overrides_lock():
        state, _raw = _read_document(overrides_file())
    return state


def _read_backup_document(path: Path) -> tuple[dict | None, Path | None]:
    for candidate in _backup_paths(path):
        state, raw = _read_document(candidate)
        if state == "ok":
            return raw, candidate
    return None, None


def _warn_corrupt_once(path: Path, recovered_from: Path | None) -> None:
    if path in _WARNED_CORRUPT_PATHS:
        return
    _WARNED_CORRUPT_PATHS.add(path)
    if recovered_from is None:
        logger.error("anchor overrides 真源损坏且无可用备份，读路径回空、写路径拒绝: %s", path)
    else:
        logger.error("anchor overrides 真源损坏，读路径临时使用备份 %s: %s",
                     recovered_from.name, path)


def _warn_incompatible_once(path: Path, actual) -> None:
    if path in _WARNED_INCOMPATIBLE_PATHS:
        return
    _WARNED_INCOMPATIBLE_PATHS.add(path)
    logger.error(
        "anchor overrides schema 版本不兼容(%r != %r)，读路径回空、写路径拒绝；须先显式迁移: %s",
        actual,
        OVERRIDES_SCHEMA_VERSION,
        path,
    )


def _load_raw_overrides(*, for_write: bool = False) -> dict:
    """调用方持当前路径锁；写路径会先从备份恢复，恢复不了就拒绝覆盖。"""
    path = overrides_file()
    state, raw = _read_document(path)
    if state == "ok":
        _WARNED_CORRUPT_PATHS.discard(path)
        _WARNED_INCOMPATIBLE_PATHS.discard(path)
        return raw["overrides"]
    if state == "missing":
        return {}
    if state == "incompatible_schema":
        actual = raw.get("_schema_version") if isinstance(raw, dict) else None
        _warn_incompatible_once(path, actual)
        if not for_write:
            # monitor 读路径继续走自动锚降级，不能因一份系统级覆盖表让所有估值接口 500；
            # 写路径仍在下方 fail-closed，绝不从这个空视图覆盖不兼容真源。
            return {}
        raise AnchorOverridesStorageError(
            "手动锚 schema 版本不兼容"
            f"({actual!r} != {OVERRIDES_SCHEMA_VERSION!r})，须先执行显式迁移"
        )

    recovered, source = _read_backup_document(path)
    if not for_write:
        _warn_corrupt_once(path, source)
        return recovered["overrides"] if recovered is not None else {}
    if recovered is None:
        _warn_corrupt_once(path, None)
        raise AnchorOverridesStorageError(
            f"手动锚真源损坏且无可用备份，已拒绝覆盖:{path}"
        )
    try:
        config.save_json_file(path, recovered)
    except Exception as exc:
        raise AnchorOverridesStorageError(
            f"手动锚真源损坏，从备份恢复写回失败:{path}"
        ) from exc
    _WARNED_CORRUPT_PATHS.discard(path)
    logger.warning("anchor overrides 已从备份 %s 恢复，再继续本次写事务", source.name)
    return recovered["overrides"]


def _rotate_backup() -> None:
    """把每次有效写之前的真源保存为最近两个历史版本。

    手动锚写入是低频运维动作，不能照搬 5 秒 cache 的时间节流：跳过一次不同内容的
    轮换会让备份缺失刚刚仍有效的锚集合。调用方会先跳过内容完全相同的幂等写。
    """
    path = overrides_file()
    state, raw = _read_document(path)
    if state == "missing":
        return
    if state != "ok":
        raise AnchorOverridesStorageError(f"手动锚真源写前校验失败:{path}")
    bak, bak1 = _backup_paths(path)
    try:
        bak_state, bak_raw = _read_document(bak)
        if bak_state == "ok":
            config.save_json_file(bak1, bak_raw)
        config.save_json_file(bak, raw)
    except Exception as exc:
        raise AnchorOverridesStorageError(f"手动锚真源备份失败，已拒绝写入:{path}") from exc


def _save_overrides(overrides: dict) -> None:
    path = overrides_file()
    document = {"_schema_version": OVERRIDES_SCHEMA_VERSION, "overrides": overrides}
    first_write = not path.exists()
    _rotate_backup()
    if first_write:
        # 新实例第一次写也先种下一份可校验备份；备份失败时主文件尚未写，仍可安全拒绝。
        bak, _bak1 = _backup_paths(path)
        try:
            config.save_json_file(bak, document)
        except Exception as exc:
            raise AnchorOverridesStorageError(
                f"手动锚真源首次备份失败，已拒绝写入:{path}"
            ) from exc
    config.save_json_file(path, document)


def load_overrides() -> dict:
    """返回 {规范 code: entry};缺失回空，损坏优先读备份，schema 不兼容读回空。

    schema 不兼容会限频记录 ERROR，所有写入口仍拒绝并要求显式迁移；因此 monitor
    可降级为自动锚而不中断整站，同时不会把不兼容真源当空表覆盖。

    legacy 原样 key(带空白)归一到规范身份;同一身份规范 key 与原样 key 并存时,
    **规范 key 胜出**(它是新写入口的产物,更新)。
    """
    with _overrides_lock():
        overrides = _load_raw_overrides()
    return _canonical_overrides(overrides)


def _canonical_overrides(overrides):
    out: dict = {}
    for code, entry in overrides.items():
        if not (isinstance(entry, dict) and entry.get("anchor")):
            continue
        key = _norm_key(code)
        if code == key:
            out[key] = entry                # 规范 key 直写,永远赢
        else:
            out.setdefault(key, entry)      # 原样 key 只在没有规范 key 时兜
    return out


def get_override(code: str) -> dict | None:
    """按**规范身份**取(入参原样 / 带空白都能命中,见 _norm_key)。"""
    return load_overrides().get(_norm_key(code))


def is_restore_auto(entry) -> bool:
    """是否为“恢复自动”持久模式；它不是手动锚。"""
    return isinstance(entry, dict) and entry.get("restore_auto") is True


def is_explicit_override(entry) -> bool:
    """是否为真实手动/晋升锚；恢复自动哨兵必须按无显式锚处理。"""
    return isinstance(entry, dict) and bool(entry.get("anchor")) and not is_restore_auto(entry)


def _pop_equivalent_keys(overrides: dict, key) -> None:
    """删掉 overrides 里所有规范身份等于 key 的 entry(含 legacy 原样孪生 key)。"""
    for k in [k for k in overrides if _norm_key(k) == key]:
        overrides.pop(k)


def set_override(code: str, entry: dict, *, preserve_families: tuple[str, ...] = ()):
    """登记/更新一只基金的手动锚。entry 至少含非空 anchor(合法性由调用方校验,
    与旧 funds.json 写路径分工一致:fund_service._valid_anchor / 脚本各自把关)。

    R10-P2#2:写在**规范 key** 下,并顺手删掉同身份的 legacy 原样孪生 key ——
    否则旧 key 留在盘上,`load_overrides` 归一时新旧两条同身份 entry 并存,
    历史文件的迭代序决定谁生效,等于把正确性交给运气。"""
    if not isinstance(entry, dict) or not entry.get("anchor"):
        raise ValueError(f"anchor override entry 必须含非空 anchor: {entry!r}")
    key = _norm_key(code)
    with _overrides_lock():
        overrides = _load_raw_overrides(for_write=True)
        updated = dict(overrides)
        _pop_equivalent_keys(updated, key)
        updated[key] = dict(entry)
        # 未编辑互认类别时沿用锁内最新登记。显式清空、撤销和不兼容的估值方法不继承。
        if preserve_families and "family" not in entry:
            previous = _canonical_overrides(overrides).get(key)
            if is_explicit_override(previous) and previous.get("family") in preserve_families:
                updated[key]["family"] = previous["family"]
        if updated == overrides:
            return
        _save_overrides(updated)
    logger.info("anchor override 登记 %s → %s", key, entry.get("anchor"))


def update_overrides(mapping: dict):
    """原子批量登记多只基金的手动锚(单次落盘 —— 影子晋升两阶段事务用,
    要么全部写入要么全不写)。mapping = {code: entry},entry 校验同 set_override。"""
    for code, entry in mapping.items():
        if not isinstance(entry, dict) or not entry.get("anchor"):
            raise ValueError(f"anchor override entry 必须含非空 anchor: {code} → {entry!r}")
    if not mapping:
        return
    with _overrides_lock():
        overrides = _load_raw_overrides(for_write=True)
        updated = dict(overrides)
        for code, entry in mapping.items():
            key = _norm_key(code)
            _pop_equivalent_keys(updated, key)
            updated[key] = dict(entry)
        if updated == overrides:
            return
        _save_overrides(updated)
    logger.info("anchor override 批量登记 %d 只: %s", len(mapping), sorted(mapping))


def clear_override(code: str) -> bool:
    """清除手动锚(恢复自动适配)。返回是否真的清掉了。

    R10-P2#2:按规范身份删**所有**等价 key —— 旧实现 exact-key pop,接口传规范化
    code、盘上是 legacy 原样 key 时打空返回 False,override 静默留存继续生效。"""
    key = _norm_key(code)
    with _overrides_lock():
        overrides = _load_raw_overrides(for_write=True)
        matched = [k for k in overrides if _norm_key(k) == key]
        if not matched:
            return False
        for k in matched:
            overrides.pop(k)
        _save_overrides(overrides)
    logger.info("anchor override 清除 %s(恢复自动适配)", key)
    return True
