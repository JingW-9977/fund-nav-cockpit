"""单用户 → 多用户布局一次性迁移(v1.9.0;v1.10.18 T39 改成可验证的事务边界)。

旧布局(单用户):data/funds.json + data/.fc_portfolio_history.json +
quant_engine_cache.json 里混着三个用户私有字段(buy_ljjz_map / buy_ljjz_info /
intraday_pnl_snapshot),手动锚挂在 funds item.strategy 上。

新布局:data/users/<username>/{funds.json, .fc_portfolio_history.json, user_cache.json},
手动锚 → 全局 data/anchor_overrides.json,cache 只留按基金代码的市场数据。

触发:web 启动(web/main.py 装配前)与运维脚本入口统一调 ``ensure_multi_user_layout()``。
判定与幂等:
- legacy data/funds.json **不存在** → 已迁移或全新安装,no-op(返回 None)。
- legacy 存在且目标用户 funds.json **也存在**:
    - 迁移日志 ``data/.migration-v1.9.json`` 记着**同一目标用户的 in_progress** → 上次迁移
      半途(目标侧尚未 commit),目标侧视为未提交副本,从 legacy **续跑**;
    - 否则是真正的布局冲突(迁移后又冒出 legacy 文件、日志缺失 / 损坏 / 目标不一致),
      **拒绝启动**留人工裁决 —— 绝不自动二选一覆盖。
- legacy 存在且目标不存在 → 执行迁移,legacy 主文件改名 ``*.pre-v1.9.bak`` 原地留底
  (funds 的 .bak/.bak.1 滚动备份原样留在旧位置,是天然的迁移前快照)。
- legacy 主文件本身不可解析 / 根不是对象 → 拒绝迁移(v1.9.0 版经 load_json_file 折叠成 {}
  会把损坏文件当空持仓搬走),留人工修复。

事务边界(T39,DEEP_READ M14):v1.9.0 版在 step1 写完目标 funds 后**立刻**把 legacy 改名,
step2(历史)/ step3(cache 拆分)再炸,重入时 legacy 已不在 → no-op,后两步永远补不上;
而 step1 改名失败则两文件并存 → 永远「冲突拒启」。现在:

    日志 in_progress → 目标侧三步写入(全部幂等,续跑整段重做)→ 目标侧校验
    → commit(legacy 改名:历史先、funds 最后,funds 改名 = 提交点)→ 日志 done

- 校验不过 → **不 commit**,抛 MigrationError,legacy 原样;修复后重启即续跑。
- 崩在 commit 之前的任何一步 → legacy 仍在 + 日志 in_progress → 下次启动续跑。
- 崩在 funds 改名之后、日志 done 之前 → legacy 已不在,快路径发现日志仍 in_progress
  → 补记 done(``finalized_late``);数据在改名前已校验一致。
- 日志与校验报告留盘不删,是「迁移做过、做完、做对」的可查证据(``read_migration_journal``)。
- cache 私有字段拆分的顺序(Review P0):直接读全局 cache **原始磁盘文档**(不经 load_cache 的版本清洗,
  旧版本文件里的字段一样要救)→ **先写** user_cache.json 并回读核对 → 再从全局文件剥字段(版本不匹配时
  不动全局文件:运行时对它整体丢弃、下次保存整体重建,字段已在 user_cache)。任一步之后崩溃,字段都还在
  全局原文或 user_cache 里,续跑幂等重做。
- 目标副本指纹(Review P2-1):写 funds / 历史副本前把 sha256 记进日志,续跑时目标侧文件必须与上次未提交
  副本逐位一致才覆盖;不一致(人工在半途改过)或没有记录 → 拒启留人工裁决,不静默覆盖。

目标用户判定:data/.fc_auth.json 里 role==admin 的用户(缺省 role 兼容旧账号视为
admin,与 web.auth._normalize_role 同口径);恰好一个 → 用之;0 个或多个 → 报错不猜,
可显式传 ``username`` 指定。
"""
import hashlib
import json
import logging
import os
from datetime import datetime
from pathlib import Path

from core import anchor_overrides, config
from core.user_store import USER_PRIVATE_CACHE_FIELDS, UserStore

logger = logging.getLogger(__name__)

LEGACY_BAK_SUFFIX = ".pre-v1.9.bak"
MIGRATION_JOURNAL_NAME = ".migration-v1.9.json"
JOURNAL_SCHEMA = 1
JOURNAL_STATUS_IN_PROGRESS = "in_progress"
JOURNAL_STATUS_DONE = "done"
# step2(组合历史)状态
_HISTORY_COPYING = "copying"                        # 已记日志、正在拷(崩在这里 → 续跑重拷)
_HISTORY_COPIED = "copied"                          # 已拷到目标侧,commit 时改名 legacy
_HISTORY_COMMITTED = "committed"                    # 上次已把 legacy 历史改名,崩在 funds 改名之前
_HISTORY_SKIPPED_NO_LEGACY = "skipped_no_legacy"
_HISTORY_SKIPPED_TARGET_EXISTS = "skipped_target_exists"  # 与 v1.9.0 一致:不覆盖既有目标历史,legacy 历史不动
# 用户私有估值缓存字段清单 = core.user_store.USER_PRIVATE_CACHE_FIELDS 单一真源
# (cache_schema 三字段均 ts_field=None,无伴生 ts 键要搬)


class MigrationError(RuntimeError):
    """布局冲突 / 目标用户无法判定 —— 拒绝带病启动,留人工裁决。"""


def _legacy_funds_file() -> Path:
    return Path(config.DATA_DIR) / "funds.json"


def _legacy_history_file() -> Path:
    return Path(config.DATA_DIR) / ".fc_portfolio_history.json"


def _auth_file() -> Path:
    # 与 web/auth.py AUTH_FILE 同一路径(BASE_DIR/data/.fc_auth.json);core 不 import web,
    # 从 DATA_DIR 派生。
    return Path(config.DATA_DIR) / ".fc_auth.json"


def _is_admin_role(role) -> bool:
    """与 web.auth._normalize_role 同口径:缺省(None)兼容旧账号 = admin。"""
    if role is None:
        return True
    return str(role).strip().lower() == "admin"


def _detect_admin_username() -> str:
    auth_path = _auth_file()
    if not auth_path.exists():
        raise MigrationError(
            f"需要迁移单用户数据但 {auth_path} 不存在,无法判定归属用户;"
            "请先启动一次服务生成 admin 账号,或显式传 username。"
        )
    try:
        raw = json.loads(auth_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise MigrationError(f"读取 {auth_path} 失败,无法判定归属用户: {e}") from e
    users = raw.get("users") if isinstance(raw, dict) else None
    if not isinstance(users, dict):
        raise MigrationError(f"{auth_path} 无 users 表,无法判定归属用户")
    admins = [
        name for name, entry in users.items()
        if _is_admin_role(entry.get("role") if isinstance(entry, dict) else None)
    ]
    if len(admins) != 1:
        raise MigrationError(
            f"admin 账号数为 {len(admins)}({admins}),无法自动判定单用户数据归属;"
            "请调 ensure_multi_user_layout(username=...) 显式指定。"
        )
    return admins[0]


def _extract_strategies_to_overrides(fund_items) -> int:
    """把 legacy funds item.strategy 抽进全局 anchor_overrides(就地剥除 item.strategy)。

    不覆盖 overrides 里已有的 code(已有 = 更新的人工决策);无 anchor 的畸形 strategy
    直接剥掉不登记。返回登记条数。
    """
    existing = anchor_overrides.load_overrides()
    migrated = 0
    for item in fund_items:
        if not isinstance(item, dict):
            continue
        strat = item.pop("strategy", None)
        code = item.get("code")
        if not code or not isinstance(strat, dict) or not strat.get("anchor"):
            continue
        if code in existing:
            logger.info("迁移:%s 已有全局 override,跳过 funds 里的 %s", code, strat.get("anchor"))
            continue
        anchor_overrides.set_override(code, strat)
        migrated += 1
    return migrated


def _read_raw_cache() -> dict:
    """全局 cache 的**原始磁盘文档**(不经 load_cache 的版本清洗 / 过期清理 / 内存缓存)。
    解码失败 → 退 load_cache()(它会从滚动备份恢复);文件不存在 → {}。"""
    try:
        raw = config.read_cache_at(config.CACHE_FILE)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        if config.quant_cache_store.manifest_path(config.CACHE_FILE).exists():
            raise MigrationError("分片 cache 原始 entry 不可读，拒绝按缺失处理") from e
        logger.warning("全局 cache 原始文档不可读(%s),改用 load_cache 的恢复视图", e)
        with config.CACHE_LOCK:
            config._mem_cache.update({"data": None, "ts": 0})
            raw = dict(config.load_cache())
    return raw if isinstance(raw, dict) else {}


def _split_user_private_cache(store: UserStore) -> dict:
    """把全局 cache 里三个用户私有字段拆到该用户 user_cache.json。返回 ``{code: [搬走的字段名]}``。

    事务顺序(Review R1 P0 —— v1.9.0 版先剥全局再写 user_cache,user_cache 写失败即永久丢字段):
      1) 读全局 cache **原始磁盘文档**(`_read_raw_cache`,旧版本文件里的私有字段同样要救);
      2) **先写** user_cache.json(setdefault,不覆盖已有 → 幂等)并**回读核对**字段一个不少 ——
         这一步失败直接抛,全局文件分毫未动;
      3) 再从全局文件剥字段:版本匹配 → `save_cache` 按 entry 替换(吞异常不抛,commit 前
         `_verify_target_side` 重读磁盘核对);版本不匹配 → **不动**全局文件(运行时 load_cache 对它整体
         丢弃、下次保存整体重建,里面的私有字段已在 user_cache,留着无害)。
    任一步之后崩溃,字段都仍在全局原文或 user_cache 里,续跑幂等重做。
    """
    with config.CACHE_LOCK:
        raw = _read_raw_cache()
        user_map = store.load_user_cache()
        pulled: dict = {}
        stripped: dict = {}
        for code, entry in raw.items():
            if code.startswith("_") or not isinstance(entry, dict):
                continue
            fields = [f for f in USER_PRIVATE_CACHE_FIELDS if f in entry]
            if not fields:
                continue
            slot = user_map.setdefault(code, {})
            if not isinstance(slot, dict):
                slot = user_map[code] = {}
            for f in fields:
                slot.setdefault(f, entry[f])       # user_cache 已有的不覆盖(幂等重入安全)
            pulled[code] = fields
            stripped[code] = {k: v for k, v in entry.items() if k not in USER_PRIVATE_CACHE_FIELDS}
        if not pulled:
            return {}
        store.save_user_cache(user_map)
        back = store.load_user_cache()
        missing = [c for c, fs in pulled.items() if any(f not in (back.get(c) or {}) for f in fs)]
        if missing:
            raise MigrationError(
                f"user_cache 写后回读缺私有字段({len(missing)} 只基金),未动全局 cache;修复磁盘后重启即续跑")
        if raw.get("_version") == config.CACHE_VERSION:
            config.save_cache(stripped)
        else:
            logger.warning("全局 cache 版本 %r ≠ 当前 %r:私有字段已入 user_cache,全局文件不动(运行时整体重建)",
                           raw.get("_version"), config.CACHE_VERSION)
    return pulled


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str | None:
    try:
        return _sha256_bytes(path.read_bytes())
    except OSError:
        return None


def _funds_copy_bytes(raw_payload: dict) -> bytes:
    """目标 funds.json 的精确落盘字节(与 config.save_json_file 同一序列化)。副本用 `_write_bytes_atomic`
    按**字节**写 —— 文本模式在 Windows 会把 `\\n` 翻成 `\\r\\n`,先算的指纹与落盘字节永远对不上
    (final_consistency P2-1:Win11 本机迁移恒拒启)。被哈希的字节必须就是写下去的字节。"""
    return json.dumps(raw_payload, ensure_ascii=False, indent=2, default=config._json_default).encode("utf-8")


def _write_bytes_atomic(dst: Path, data: bytes) -> None:
    """与 `config._atomic_write_json` 同法(R4 P2-1):写 tmp → flush + best-effort fsync → 原子 replace,
    失败也清 tmp。副本是 commit 前的唯一目标侧数据,不能只靠回读(命中 page cache)当落盘证据。"""
    tmp = dst.with_name(dst.name + ".migrating.tmp")
    try:
        with open(tmp, "wb", opener=config.private_opener) as fh:
            fh.write(data)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        config._replace_with_retry(tmp, dst)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _journal_file() -> Path:
    return Path(config.DATA_DIR) / MIGRATION_JOURNAL_NAME


def read_migration_journal() -> dict | None:
    """只读:迁移日志。不存在 → None;不可读 / 根不是对象 → None + warning
    (并存判定按「无日志」处理 = 冲突拒启,不猜)。"""
    path = _journal_file()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        logger.warning("迁移日志 %s 不可读(%s),按无日志处理", path, e)
        return None
    return raw if isinstance(raw, dict) else None


def _write_journal(journal: dict) -> None:
    journal["updated_at"] = _now_iso()
    config.save_json_file(_journal_file(), journal)


def _resumable(journal, target: str) -> bool:
    return (isinstance(journal, dict)
            and journal.get("status") == JOURNAL_STATUS_IN_PROGRESS
            and journal.get("target_user") == target)


def _bak_path(path: Path) -> Path:
    """legacy 留底路径;同名留底已存在(更早一次迁移)时加时间戳 —— 不覆盖旧留底,
    也不在 Windows 上因目标已存在而 rename 失败。"""
    bak = path.with_name(path.name + LEGACY_BAK_SUFFIX)
    if bak.exists():
        bak = bak.with_name(bak.name + "." + datetime.now().strftime("%Y%m%d-%H%M%S"))
    return bak


def _finalize_stale_journal() -> None:
    """legacy funds 已不在,但日志仍 in_progress:上次已过提交点(funds 改名)、崩在记 done 之前。
    补记 done 并打 `finalized_late`(数据在改名前已校验一致;若是人工删了 legacy 也据此可查)。"""
    journal = read_migration_journal()
    if journal is None or journal.get("status") != JOURNAL_STATUS_IN_PROGRESS:
        return
    with config.FUNDS_LOCK:
        journal = read_migration_journal()
        if (journal is None or journal.get("status") != JOURNAL_STATUS_IN_PROGRESS
                or _legacy_funds_file().exists()):
            return
        journal["status"] = JOURNAL_STATUS_DONE
        journal["finalized_late"] = True
        journal["committed_at"] = journal.get("committed_at") or _now_iso()
        _write_journal(journal)
        logger.warning("迁移日志补记 done:上次已过提交点(legacy funds 已改名)但未来得及记录")


def _plan_history_step(store: UserStore, legacy_history: Path, prev_steps: dict) -> tuple[str, Path | None]:
    """step2 规划:返回 (状态, 校验来源路径)。

    - legacy 历史不在:上次已改名且目标侧有拷贝 → committed(来源 = 上次记的留底路径);上次已改名
      但目标侧拷贝不见了 → 从留底重拷(copying,来源 = 留底,commit 时无需再改名);否则 skipped;
    - 目标侧历史已存在且**不是**本迁移上次拷的(首跑时用户目录里已有历史)→ 与 v1.9.0 一致
      不覆盖、legacy 历史不动(skipped_target_exists);
    - 其余 → copying(续跑重拷:目标侧是未提交副本,以 legacy 为准)。
    """
    prev = prev_steps.get("history") or {}
    prev_history = prev.get("state")
    prev_bak = (prev_steps.get("commit") or {}).get("history")
    if not legacy_history.exists():
        if prev_bak and Path(prev_bak).exists():
            if store.history_file.exists():
                return _HISTORY_COMMITTED, Path(prev_bak)
            return _HISTORY_COPYING, Path(prev_bak)
        return _HISTORY_SKIPPED_NO_LEGACY, None
    if store.history_file.exists():
        if prev_history not in (_HISTORY_COPYING, _HISTORY_COPIED):
            return _HISTORY_SKIPPED_TARGET_EXISTS, None
        # Review P2-1:续跑只覆盖「仍等于上次未提交副本」的目标历史;漂移 / 无记录 → 人工裁决
        if not prev.get("sha256") or _sha256_file(store.history_file) != prev.get("sha256"):
            raise MigrationError(
                f"目标侧 {store.history_file} 与上次未提交副本不一致(可能被人工修改),不覆盖;"
                "请人工裁决:确认后删除该文件让迁移重拷,或删除迁移日志按冲突处理。")
    return _HISTORY_COPYING, legacy_history


def _copy_file_atomic(src: Path, dst: Path) -> None:
    _write_bytes_atomic(dst, src.read_bytes())


def _verify_target_side(store: UserStore, fund_items: list, *, history_state: str,
                        history_src: Path | None, pulled: dict) -> dict:
    """commit 前校验目标侧(全部只读)。返回 {"ok": bool, "checks": {...}},整份进日志。

    - funds:目标文件可解析、`funds` 是数组、条数与 legacy 一致、code 序列一致、strategy 已剥除;
    - history:copied / committed 时目标文件与来源逐字节一致;
    - cache:搬走的每个 (code, 字段) 都已在 user_cache 里;同版本 cache 盘上任何 entry 都不再有私有字段
      (save_cache 吞异常不抛,这里是唯一能发现「剥字段没落盘」的地方);版本不匹配的旧 cache 按设计不动,
      只核对 user_cache 侧。
    """
    checks: dict = {}
    expected_codes = [i.get("code") for i in fund_items if isinstance(i, dict)]
    try:
        target = json.loads(store.funds_file.read_text(encoding="utf-8"))
        rows = target.get("funds", []) if isinstance(target, dict) else None
        if not isinstance(rows, list):
            checks["funds"] = {"ok": False, "reason": "目标 funds 非数组"}
        else:
            got_codes = [i.get("code") for i in rows if isinstance(i, dict)]
            strategy_left = sum(1 for i in rows if isinstance(i, dict) and "strategy" in i)
            checks["funds"] = {
                "ok": len(rows) == len(fund_items) and got_codes == expected_codes and strategy_left == 0,
                "count": len(rows), "expected": len(fund_items), "strategy_left": strategy_left,
            }
    except (OSError, ValueError) as e:
        checks["funds"] = {"ok": False, "reason": f"目标 funds 不可读: {e}"}
    if history_state in (_HISTORY_COPIED, _HISTORY_COMMITTED) and history_src is not None:
        try:
            same = store.history_file.read_bytes() == history_src.read_bytes()
            checks["history"] = {"ok": same, "state": history_state, "source": str(history_src)}
        except OSError as e:
            checks["history"] = {"ok": False, "state": history_state, "reason": str(e)}
    else:
        checks["history"] = {"ok": True, "state": history_state}
    try:
        raw_cache = config.read_cache_at(config.CACHE_FILE)
    except FileNotFoundError:
        raw_cache = {}
    if not isinstance(raw_cache, dict):
        raw_cache = {}
    # 同版本 cache:拆分读的就是这份原始文档,所以盘上**任何** entry 都不该再有私有字段(不只看触及集,
    # 触及集为空的假象也逃不掉);版本不匹配的旧 cache 按设计不动(字段已在 user_cache),不扫。
    same_version = raw_cache.get("_version") == config.CACHE_VERSION
    leftover = ([c for c, e in raw_cache.items()
                 if not c.startswith("_") and isinstance(e, dict)
                 and any(f in e for f in USER_PRIVATE_CACHE_FIELDS)]
                if same_version else [])
    user_map = store.load_user_cache()
    missing = [c for c, fs in pulled.items()
               if any(f not in (user_map.get(c) or {}) for f in fs)]
    checks["cache"] = {
        "ok": not leftover and not missing, "touched": len(pulled),
        "global_untouched_version_mismatch": not same_version,
        "leftover_in_global": leftover[:8], "missing_in_user_cache": missing[:8],
    }
    return {"ok": all(c.get("ok") for c in checks.values()), "checks": checks}


def ensure_multi_user_layout(username: str | None = None) -> UserStore | None:
    """检测并执行单用户 → 多用户迁移。已是新布局 / 全新安装 → no-op 返 None。

    迁移期间持 legacy FUNDS_LOCK + 目标用户锁:并发 cron(dca_reconcile 旧版)或多 worker
    同时启动时,第一个进入者完成迁移,后进者拿到锁后发现 legacy 已不在 → no-op。
    事务边界 / 续跑 / 冲突规则见模块文档。
    """
    legacy_funds = _legacy_funds_file()
    if not legacy_funds.exists():
        _finalize_stale_journal()
        return None
    target = username or _detect_admin_username()
    store = UserStore(target)
    with config.FUNDS_LOCK, store.lock:
        if not legacy_funds.exists():  # 锁内复查:别的进程刚迁完
            _finalize_stale_journal()
            return None
        journal = read_migration_journal()
        if (journal is not None and journal.get("status") == JOURNAL_STATUS_IN_PROGRESS
                and journal.get("target_user") != target):
            raise MigrationError(
                f"迁移日志记录的目标用户 {journal.get('target_user')!r} 与本次 {target!r} 不一致,不猜;"
                f"请人工核对 {_journal_file()}。"
            )
        resuming = _resumable(journal, target)
        if store.funds_file.exists() and not resuming:
            raise MigrationError(
                f"布局冲突:{legacy_funds} 与 {store.funds_file} 同时存在,且迁移日志 "
                f"{_journal_file()} 没有同一目标用户的 in_progress 记录。"
                "多半是迁移后又生成了旧布局文件(旧版本进程/脚本?),请人工核对后删除其一。"
            )
        # legacy 严格读:损坏文件不能当空持仓搬走(load_json_file 会把解码失败折叠成 {})。
        try:
            raw_payload = json.loads(legacy_funds.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise MigrationError(
                f"legacy {legacy_funds} 无法读取 / 解析({e}),拒绝迁移:请人工修复后重启。"
            ) from e
        if not isinstance(raw_payload, dict):
            raise MigrationError(f"legacy {legacy_funds} 根不是对象,拒绝迁移:请人工修复后重启。")
        raw_funds = raw_payload.get("funds")
        fund_items = raw_funds if isinstance(raw_funds, list) else []
        # `funds` 非数组的结构损坏原样搬运、由校验步如实拒绝(目标侧 funds 非数组 → 不 commit)。

        if not resuming and _journal_file().exists():
            # P3-4:上一次(done / 他人 / 不可读)日志都是可查证据,不覆盖 —— 与 legacy 留底同法加时间戳留底
            keep = _bak_path(_journal_file())
            try:
                _journal_file().rename(keep)
                logger.info("迁移:上一份日志留底 %s", keep.name)
            except OSError as e:
                logger.warning("迁移:上一份日志留底失败(%s),将被覆盖", e)
        prev_steps = (journal.get("steps") or {}) if resuming else {}
        journal = {
            "schema": JOURNAL_SCHEMA,
            "status": JOURNAL_STATUS_IN_PROGRESS,
            "target_user": target,
            "started_at": (journal.get("started_at") if resuming else None) or _now_iso(),
            "attempts": (int(journal.get("attempts") or 0) if resuming else 0) + 1,
            # 续跑把上次各步记录带着走(各步推进时覆盖自己那条):副本 sha256 / commit 记录不能因为本次
            # 在指纹核对处拒启而被抹掉,否则修好目标侧后也永远「无记录」。
            "steps": dict(prev_steps),
        }
        _write_journal(journal)
        logger.info("★ v1.9.0 单用户 → 多用户迁移%s,目标用户 %s(第 %d 次)",
                    "续跑" if resuming else "开始", target, journal["attempts"])

        # 1) funds.json → 目标侧:原样 JSON 搬运(不做 Decimal 化/schema 迁移,读侧迁移链照常处理),
        #    strategy 抽全局 overrides 后剥除。续跑整段重做:目标侧是未提交副本,以 legacy 为准 ——
        #    但只覆盖「仍等于上次未提交副本」的目标文件(Review P2-1):先算指纹记日志,再写,写后回读核对。
        n_overrides = _extract_strategies_to_overrides(fund_items)
        copy_bytes = _funds_copy_bytes(raw_payload)
        copy_sha = _sha256_bytes(copy_bytes)
        if resuming and store.funds_file.exists():
            prev_sha = (prev_steps.get("funds") or {}).get("sha256")
            if not prev_sha or _sha256_file(store.funds_file) != prev_sha:
                raise MigrationError(
                    f"目标侧 {store.funds_file} 与上次未提交副本不一致(可能被人工修改),不覆盖;"
                    "请人工裁决:确认后删除该文件让迁移重写,或删除迁移日志按冲突处理。")
        journal["steps"]["funds"] = {"state": "writing", "count": len(fund_items),
                                    "overrides": n_overrides, "sha256": copy_sha}
        _write_journal(journal)
        store.ensure_dirs()
        _write_bytes_atomic(store.funds_file, copy_bytes)
        if _sha256_file(store.funds_file) != copy_sha:
            raise MigrationError(f"目标侧 {store.funds_file} 写后回读与预期不一致,未提交;请检查磁盘后重启续跑")
        journal["steps"]["funds"]["state"] = "written"
        _write_journal(journal)
        logger.info("迁移:funds.json → %s(%d 只基金,%d 条手动锚入全局表)",
                    store.funds_file, len(fund_items), n_overrides)

        # 2) 组合历史曲线:整文件拷到目标侧(legacy 改名留到 commit)。
        legacy_history = _legacy_history_file()
        history_state, history_src = _plan_history_step(store, legacy_history, prev_steps)
        if history_state == _HISTORY_COPYING:
            src_sha = _sha256_file(history_src)
            journal["steps"]["history"] = {"state": _HISTORY_COPYING, "source": str(history_src), "sha256": src_sha}
            _write_journal(journal)
            _copy_file_atomic(history_src, store.history_file)
            if _sha256_file(store.history_file) != src_sha:
                raise MigrationError(f"目标侧 {store.history_file} 写后回读与来源不一致,未提交;请检查磁盘后重启续跑")
            # 来源是 legacy 本体 → commit 时改名;来源是上次的留底 → 已无 legacy 可改名,视同已提交
            history_state = _HISTORY_COPIED if history_src == legacy_history else _HISTORY_COMMITTED
            logger.info("迁移:组合历史 %s → %s", history_src.name, store.history_file)
        journal["steps"]["history"] = {"state": history_state,
                                      "sha256": _sha256_file(store.history_file)
                                      if history_state in (_HISTORY_COPIED, _HISTORY_COMMITTED) else None}
        _write_journal(journal)

        # 3) 全局 cache 三个用户私有字段 → user_cache.json。
        pulled = _split_user_private_cache(store)
        journal["steps"]["cache"] = {"state": "split", "touched": len(pulled), "fields": pulled}
        _write_journal(journal)
        logger.info("迁移:cache 私有字段拆分完成(%d 只基金)", len(pulled))

        # 4) 目标侧校验:不过就不 commit,legacy 原样,下次启动续跑。
        report = _verify_target_side(store, fund_items, history_state=history_state,
                                     history_src=history_src, pulled=pulled)
        journal["verify"] = report
        _write_journal(journal)
        if not report["ok"]:
            raise MigrationError(
                "迁移目标侧校验未通过,未提交(legacy 原样保留,修复后重启即续跑):"
                + json.dumps(report["checks"], ensure_ascii=False)
            )

        # 5) commit:历史先改名,funds 最后 —— funds 改名 = 提交点(快路径据它判定已迁移)。
        commit = journal["steps"].setdefault("commit", {})
        if history_state == _HISTORY_COPIED:
            history_bak = _bak_path(legacy_history)
            legacy_history.rename(history_bak)
            commit["history"] = str(history_bak)
            _write_journal(journal)
        elif history_state == _HISTORY_COMMITTED:
            commit["history"] = str(history_src)      # 上次半途已改名,留底路径带进本次日志
        funds_bak = _bak_path(legacy_funds)
        legacy_funds.rename(funds_bak)
        commit["funds"] = str(funds_bak)
        journal["status"] = JOURNAL_STATUS_DONE
        journal["committed_at"] = _now_iso()
        _write_journal(journal)
        logger.info("★ v1.9.0 多用户迁移完成并校验:data/users/%s/(legacy 留底 %s)", target, funds_bak.name)
        return store
