"""per-user 数据目录与访问句柄(v1.9.0 多用户隔离)。

布局:``data/users/<username>/``
    funds.json (+ .bak/.bak.1 滚动备份 + .lock flock 文件) —— 持仓真源(含 dca 计划 /
        pending_sells / pending_buys 结算队列)
    .fc_portfolio_history.json —— 组合历史曲线(snapshot_service)
    .fc_returns_nav_cache.json —— 收益走势与收益日历共用、严格校验后的历史官方净值派生缓存
    .fc_earnings_monthly_cache.json —— 收益日历计算缓存(可随时失效重算)
    .fc_earnings_ledger.json —— 收益日历固化账本(已固化日期永不改写，不是可随手清的缓存；
        随用户备份 zip 归档)
    .fc_write_requests.json —— 买卖写请求去重记录(v1.14.3,web/services/write_requests.py;运行元数据,
        不进备份 zip,丢失只是失去对旧标识的去重保护;人工回滚 funds.json 时不要删它)
    .fc_write_requests.unreadable —— 上面那个文件读不出、被重建之前另存的原件(0600,只留最近一份,不进备份 zip;
        只供人工核对,程序不读)
    user_cache.json —— 用户私有估值缓存(buy_ljjz_map / buy_ljjz_info / div_events /
        intraday_pnl_snapshot;全局 quant_engine_cache.json 只留按基金代码的市场数据)

设计约束:
- **用户名即目录名**:强制路径安全 slug(``USERNAME_RE``),从源头挡路径穿越;
  大小写不敏感碰撞由开号侧(scripts/create_user.py)校验,这里只管单名合法性。
- **锁注册表进程级单例**:同一 lock 路径在本进程内永远拿同一把 _InterProcessRLock,
  RLock 可重入语义跨请求成立、flock 跨进程(web/cron)互斥 —— 语义与单用户时代的
  全局 FUNDS_LOCK 完全等价,粒度从「全库一把」细化到「每用户一把」。
- user_cache.json 读改写事务模式与 funds.json 同款:``with store.lock: 读→改→写``,
  funds 与 user_cache 共用同一把锁(同用户串行,天然无两锁交叉死锁)。
"""
import json
import logging
import os
import re
from datetime import datetime
from pathlib import Path
from threading import Lock

from core import config, money_fact_memo

logger = logging.getLogger(__name__)

# 用户名 = 目录名:字母数字开头,余下字母数字/下划线/连字符,总长 1~32。
# 大小写保留(登录名区分大小写),大小写不敏感的唯一性由开号侧保证(防 Win/大小写
# 不敏感文件系统上两个用户名撞同一目录)。
USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")

USER_CACHE_SCHEMA_VERSION = "1.0"

_LOCKS: dict[str, config._InterProcessRLock] = {}
_LOCKS_META = Lock()


class InvalidUsernameError(ValueError):
    """用户名不符合路径安全 slug 约束。"""


def require_store(store) -> "UserStore":
    """业务链入口守门(v1.10.18 T57):store 必传,None 直接 TypeError。

    v1.9.0 多用户改造期间各 service 保留了 `store=None → 全局 data/funds.json` 的 legacy
    过渡分支;所有生产调用方(路由 `Depends(current_user_store)`、cron / 运维脚本)都已稳定
    走 UserStore 后,这些分支不可达但仍是一条能读写**实例级**旧文件的暗道。收口后显式引用
    `config.FUNDS_FILE` 的只剩 `scripts/prune_orphan_cache.py`(未迁移 legacy 文件当保护性 code 来源)
    与 `scripts/preflight_funds_schema.py --legacy`(只读预检)两处;`core.migrate_multi_user` 按
    `config.DATA_DIR` 定位 legacy 文件。
    """
    if store is None:
        raise TypeError("store 必传:legacy 全局 funds.json 入口已收口(v1.10.18 T57),请传 UserStore")
    return store


def validate_username(username) -> str:
    """校验并返回用户名(不做任何变换;不合法抛 InvalidUsernameError)。"""
    if not isinstance(username, str) or not USERNAME_RE.match(username):
        raise InvalidUsernameError(f"非法用户名(须匹配 {USERNAME_RE.pattern}): {username!r}")
    return username


def users_root() -> Path:
    """users 根目录。动态从 config.DATA_DIR 派生 —— 测试 monkeypatch DATA_DIR 后自动跟随。"""
    return Path(config.DATA_DIR) / "users"


def _lock_for(lock_path: Path) -> config._InterProcessRLock:
    """按锁文件路径取进程级单例锁。同路径同对象(RLock 重入语义跨 UserStore 实例成立)。"""
    key = str(lock_path)
    with _LOCKS_META:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = config._InterProcessRLock(lock_path)
            _LOCKS[key] = lock
        return lock


class UserStore:
    """单个用户数据目录的访问句柄。轻量、无状态(状态全在盘上+锁注册表),可随取随建。"""

    __slots__ = ("username", "root")

    def __init__(self, username: str):
        self.username = validate_username(username)
        self.root = users_root() / self.username

    def __repr__(self):
        return f"UserStore({self.username!r})"

    def __eq__(self, other):
        return isinstance(other, UserStore) and other.username == self.username and other.root == self.root

    def __hash__(self):
        return hash((self.username, str(self.root)))

    # ── 路径 ────────────────────────────────────────────────────────────

    @property
    def funds_file(self) -> Path:
        return self.root / "funds.json"

    @property
    def history_file(self) -> Path:
        return self.root / ".fc_portfolio_history.json"

    @property
    def user_cache_file(self) -> Path:
        return self.root / "user_cache.json"

    @property
    def earnings_ledger_file(self) -> Path:
        return self.root / ".fc_earnings_ledger.json"

    @property
    def write_requests_file(self) -> Path:
        return self.root / ".fc_write_requests.json"

    @property
    def write_requests_unreadable_file(self) -> Path:
        return self.root / ".fc_write_requests.unreadable"

    @property
    def lock(self) -> config._InterProcessRLock:
        """本用户的读-改-写锁(funds.json 与 user_cache.json 共用)。"""
        return _lock_for(self.funds_file.with_name(self.funds_file.name + ".lock"))

    def exists(self) -> bool:
        """该用户是否已有数据目录(funds.json 落过盘)。"""
        return self.funds_file.exists()

    def ensure_dirs(self):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)

    # ── funds.json ─────────────────────────────────────────────────────

    def load_funds(self):
        return config.load_funds_at(self.funds_file, self.lock)

    def load_funds_with_status(self):
        """`load_funds` + 盘上文件真实状态(ok / list_invalid / decode_error 三态,
        R10 起损坏态绝不写盘)—— 诊断链与写守门用,见 `config.load_funds_with_status_at`。"""
        return config.load_funds_with_status_at(self.funds_file, self.lock)

    def load_funds_raw_with_status(self):
        """R11:原始行 + 状态(不 Decimal 化 / 不迁移 / 绝不写盘)—— health 诊断链用,
        见 `config.load_funds_raw_with_status_at`。"""
        return config.load_funds_raw_with_status_at(self.funds_file)

    def load_funds_table(self):
        """v1.10.18 T11:`load_funds` + 一次 schema 校验 → `core.funds_schema.FundTable`
        (会触发 legacy schema 迁移落盘,诊断链勿用)。

        v1.12.19:改为基于 `self.load_funds_with_status()` 校验,与 `config.load_funds_table_at`
        逐位等价;子类(测试替身)覆盖加载方法时,表也随之取同一份行,不会绕过去读磁盘。
        v1.12.26:未覆盖加载方法时按 funds.json 完整文件身份复用校验产物(`config.validated_funds_table`);
        替身返回的行与盘上文件身份无关，照旧逐次完整校验。"""
        if type(self).load_funds_with_status is not UserStore.load_funds_with_status:
            from core import funds_schema      # 延迟导入:与 config.load_funds_table_at 同理
            fl, status = self.load_funds_with_status()
            return funds_schema.validate_rows(fl, status=status)
        return config.validated_funds_table(self.funds_file, self.load_funds_with_status)

    def save_funds(self, fl):
        """调用方需持有 self.lock(与单用户时代 save_funds/FUNDS_LOCK 契约一致)。
        v1.15.3:持有的锁退化成仅线程锁(跨进程文件锁没拿到)时拒写。"""
        self.lock.require_process_lock()
        self.ensure_dirs()
        config.save_funds_at(self.funds_file, fl)

    # ── user_cache.json(用户私有估值缓存)────────────────────────────────

    def load_user_cache(self) -> dict:
        """返回 {code: {buy_ljjz_map?, buy_ljjz_info?, div_events?, intraday_pnl_snapshot?}}。

        事务模式:写路径须 ``with store.lock: 读→改→save_user_cache``,防丢更新。
        """
        raw = config.load_json_file(self.user_cache_file, {})
        if not isinstance(raw, dict):
            return {}
        funds = raw.get("funds")
        return funds if isinstance(funds, dict) else {}

    def _user_cache_unreadable(self) -> bool:
        """盘上私有缓存存在但读不出 / 结构不对(与「不存在」区分开)。"""
        path = self.user_cache_file
        if not path.exists():
            return False
        try:
            with path.open("r", encoding="utf-8") as f:
                raw = json.load(f)
        except (OSError, UnicodeDecodeError, ValueError):
            return True
        return not isinstance(raw, dict) or not isinstance(raw.get("funds", {}), dict)

    def _preserve_unreadable_user_cache(self):
        """v1.15.3(11-10 审查 P2):覆盖写之前,读不出的原件改名留存(最多留 3 份),不被空表覆盖掉。"""
        if not self._user_cache_unreadable():
            return
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        target = self.user_cache_file.with_name(f"{self.user_cache_file.name}.unreadable-{stamp}")
        os.replace(self.user_cache_file, target)
        logger.warning("用户 %s 的私有缓存读不出,原件另存为 %s 后重建", self.username, target.name)
        kept = sorted(self.user_cache_file.parent.glob(f"{self.user_cache_file.name}.unreadable-*"))
        for old in kept[:-3]:
            try:
                old.unlink()
            except OSError:
                pass

    def save_user_cache(self, funds_map: dict):
        """整体覆盖写(文件小、单用户串行,不做 merge)。调用方需持有 self.lock。
        v1.15.3:持有的锁退化成仅线程锁时拒写(同 save_funds)。"""
        self.lock.require_process_lock()
        self.ensure_dirs()
        self._preserve_unreadable_user_cache()
        before = money_fact_memo.file_identity(self.user_cache_file)
        config.save_json_file(
            self.user_cache_file,
            {"_schema_version": USER_CACHE_SCHEMA_VERSION, "funds": funds_map}, mode=0o600,
        )
        # v1.12.53:仍在调用方持有的用户写锁内，登记新身份下的金额依据字段(首页不必重读)。
        money_fact_memo.note_user_cache_written(self.user_cache_file, before, funds_map)


# ── 用户私有估值缓存字段(v1.9.0 C6)────────────────────────────────────────
# 全局 quant_engine_cache.json 迁移后不再承载这些字段;运行期用 overlay 视图:
# 读路径把 user_cache 覆盖进 load_cache() 的 deepcopy 视图(下游按 cache[code][field]
# 的既有读法零改动),写路径落盘前 extract 剥回 user_cache。
# v1.12.58 增 div_events(持有期官方分红记录,见 core/dividend_events.py):起算范围取决于本用户的买入批次。
USER_PRIVATE_CACHE_FIELDS = ("buy_ljjz_map", "buy_ljjz_info", "div_events", "intraday_pnl_snapshot")


def overlay_user_cache(cache: dict, user_map: dict) -> dict:
    """把用户私有字段覆盖进 cache 视图(必须是 load_cache() 返回的 deepcopy,
    不可用于 load_cache_readonly 的共享视图)。返回 cache 本身。"""
    for code, fields in (user_map or {}).items():
        if not isinstance(fields, dict):
            continue
        entry = cache.setdefault(code, {})
        if not isinstance(entry, dict):
            continue
        for f in USER_PRIVATE_CACHE_FIELDS:
            if f in fields:
                entry[f] = fields[f]
    return cache


def extract_user_fields(cache: dict) -> dict:
    """从(业务写完的)cache 视图**就地剥出**用户私有字段,返回完整新 user_map。

    视图 = 全局 cache ∪ overlay,因此 extract 结果就是该用户 user_cache 的完整新状态
    (业务 pop 掉的字段自然消失,新写的自然收编)。调用后 cache 可安全 save_cache。"""
    out = {}
    for code, entry in cache.items():
        if code.startswith("_") or not isinstance(entry, dict):
            continue
        pulled = {f: entry.pop(f) for f in USER_PRIVATE_CACHE_FIELDS if f in entry}
        if pulled:
            out[code] = pulled
    return out


def iter_user_stores() -> list[UserStore]:
    """遍历 users 目录下全部合法用户(cron / 运维脚本用)。

    非法目录名跳过并 warning(不炸整个遍历);顺序按目录名排序保证确定性。
    """
    root = users_root()
    if not root.is_dir():
        return []
    stores = []
    for child in sorted(root.iterdir()):
        if not child.is_dir():
            continue
        try:
            stores.append(UserStore(child.name))
        except InvalidUsernameError:
            logger.warning("users 目录下发现非法用户目录名,跳过: %r", child.name)
    return stores
