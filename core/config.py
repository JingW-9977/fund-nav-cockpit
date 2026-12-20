import copy
import json
import logging
import os
import re
import secrets
import shutil
import time
import warnings
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from decimal import Decimal
from threading import RLock, get_ident
from types import MappingProxyType

from dotenv import load_dotenv
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from core import cache_schema, quant_cache_store, runtime_paths, stage_timing
from core.funds_schema import classify_fund_row, is_dropped   # funds_schema 不 import config,无环
from core.money import (
    D as _coerce_decimal,
    DecimalOverflowError,
    DirtyDecimal,
    PLACES_COST,
    PLACES_MONEY,
    PLACES_TOTAL_COST,
    PLACES_NAV,
    PLACES_PNL,
    PLACES_SHARES,
    decimal_default as _json_default,
    same_persisted,
    strict_decimal,
)

warnings.filterwarnings("ignore", category=FutureWarning)
warnings.filterwarnings("ignore", category=DeprecationWarning)

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent


load_dotenv(BASE_DIR / ".env", override=False)
DATA_DIR = runtime_paths.DATA_DIR
DATA_DIR.mkdir(mode=0o700, exist_ok=True)
CACHE_FILE = DATA_DIR / "quant_engine_cache.json"
# RLock：允许调用方在 with CACHE_LOCK 块里再调 load_cache/save_cache，
# 消除 load→mutate→save 之间的空窗（否则陈旧快照会覆盖他人的新写入）
CACHE_LOCK = RLock()
# legacy 单用户布局的 funds.json 路径。v1.10.18 T57 起**不再是业务入口**:只作
# core.migrate_multi_user 的迁移源、scripts/prune_orphan_cache.py 的保护性 code 来源;
# 业务读写一律 UserStore(load_funds_at / save_funds_at 按路径原语)。
FUNDS_FILE = DATA_DIR / "funds.json"


class _InterProcessRLock:
    """JSON 读-改-写锁:可重入线程锁(RLock)+ 跨进程文件锁。

    funds.json 的所有写者都走 `with FUNDS_LOCK:`；user store 与少量独立 JSON 状态表
    也可复用本实现。升级成跨进程后:
    - **线程层**:RLock,同线程可重入 —— load_funds 触发的迁移落盘能在外层事务内再 with 一次,
      不与 fund_service / monitor._try_settle_pending 等已持锁路径死锁。
    - **进程层**:web(uvicorn 多线程)与 cron(独立进程)共用同一把文件锁 → 防 lost update
      (两进程各自 load→改→save 若无跨进程互斥,后写覆盖先写;原子 replace 只防撕裂不防覆盖)。
      用 fcntl.flock；仅最外层 with 取/放，嵌套不重复取，
      文件描述符随进程退出自动释放，无陈旧锁。
    - **退化**:默认 ``strict=False`` 时取锁失败 → 仅线程锁(legacy funds 路径维持可用性)；
      关键真源可传 ``strict=True``，锁拿不到就拒写，不能用 lost update 换可用性。
    - v1.15.3(11-10 审查 P2):非严格锁退化后读照常,**写**由调用方用 `require_process_lock()` 拒绝
      (用户资金与私有缓存的写入口都这样做),不再只剩进程内锁就继续写、让别的进程的写入被覆盖。
    """

    def __init__(self, lock_path, *, strict=False):
        self._rlock = RLock()
        self._lock_path = lock_path
        self._strict = strict
        self._fh = None
        self._depth = 0
        self._owner = None
        self._missing_parent = False

    def degraded_for_current_thread(self) -> bool:
        """当前线程持有本锁、但跨进程文件锁没拿到(退化成仅线程锁)。没持有本锁时返回 False。"""
        return self._depth > 0 and self._owner == get_ident() and self._fh is None

    def require_process_lock(self):
        """写入前调用:当前线程持锁却只有线程锁时抛 RuntimeError(拒写,不拿 lost update 换可用性)。

        例外:取锁时锁文件所在目录还不存在(新用户第一次写,盘上没有任何旧数据可被覆盖),这里建目录后补拿
        跨进程锁再写;补拿也失败照样拒写。"""
        if not self.degraded_for_current_thread():
            return
        if self._missing_parent:
            fh = None
            try:
                Path(self._lock_path).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                fh = open(self._lock_path, "a+b")
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                self._fh = fh
                self._missing_parent = False
                return
            except (ImportError, OSError):
                if fh is not None:
                    fh.close()
        raise RuntimeError(f"跨进程文件锁没有拿到({self._lock_path}),已拒绝写入")

    def __enter__(self):
        self._rlock.acquire()   # 先拿线程锁,_depth/_fh 之后的访问都在本线程独占下
        if self._depth == 0:
            fh = None
            self._missing_parent = False
            try:
                # a+b 不截断锁文件。
                fh = open(self._lock_path, "a+b")
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                self._fh = fh
            except (ImportError, OSError) as e:
                if fh is not None:
                    fh.close()
                self._fh = None
                # 锁文件所在目录还不存在(新用户第一次写之前):盘上什么都没有,写入时可以先建目录再补拿锁。
                self._missing_parent = not Path(self._lock_path).parent.exists()
                if self._strict:
                    self._rlock.release()
                    raise RuntimeError(f"JSON 跨进程锁获取失败:{self._lock_path}") from e
                logger.debug("JSON 跨进程锁退化为仅线程锁(%s): %s", self._lock_path, e)
            self._owner = get_ident()
        self._depth += 1
        return self

    def __exit__(self, *exc):
        self._depth -= 1
        if self._depth == 0:
            self._owner = None
        if self._depth == 0 and self._fh is not None:
            try:
                import fcntl
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            except (ImportError, OSError):
                pass
            finally:
                self._fh.close()
                self._fh = None
        self._rlock.release()
        return False


# legacy funds.json 的跨进程锁 —— 与 FUNDS_FILE 同口径,只给迁移用(T57 后无业务调用方)。
FUNDS_LOCK = _InterProcessRLock(FUNDS_FILE.with_name(FUNDS_FILE.name + ".lock"))
DEFAULT_BUY_FEE_RATE = 0.0008  # 默认申购费率 0.08%


SHARE_TRUNCATE_CODES: frozenset = frozenset()
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

INDICES_A = {
    "HS300": "sh000300", "CYB": "sz399006",
    "ZZ500": "sh000905", "KC50": "sh000688",
}
INDICES_SECTOR = {
    "TECH": "sz399976", "CONS": "sz399932",
    "MED": "sz399933", "BANK": "sz399986",
    "NONBANK": "sz399971", "SECUR": "sz399975",
    "INSUR": "sz399809", "TMT": "sz399324",
    "CHIP": "sz399441", "NEWENGY": "sz399808",
    "METAL": "sz399395", "BATTERY": "sz399417", "GRAIN": "sz399365",
    # 招商基金管理人确认 159690 是境内有色金属矿业 ETF，不属于海外 ETF 集合。
    "METALS_MINING_ETF": "sz159690",
    "GOLD": "sh518880",
    "MILITARY": "sz399967", "FOOD": "sh000807",
    "INTERNET": "sz399970", "ROBOT": "sz399283",
    "AUTO": "sz399432", "REALTY": "sz399393",
}
INDICES_BOND = {
    "GOVBOND": "sh000012", "CORPBOND": "sz399481", "CONVBOND": "sh000832",
}
INDICES_GLOBAL = {
    "NASDAQ": "us.IXIC", "NASDAQ100": "us.NDX", "SP500": "us.INX",
    "DJI": "us.DJI",
    # 007844 同指数上市 ETF 代理；dotted 用于 k-line，qt 实时报价见 IDX_TO_QT。
    "XOP_ETF": "us.XOP",

    "IEO_ETF": "us.IEO",


    "IBB_ETF": "us.IBB", "XBI_ETF": "us.XBI", "RSPH_ETF": "us.RSPH", "IXJ_ETF": "us.IXJ",
    "XLY_ETF": "us.XLY", "EWU_ETF": "us.EWU", "EEM_ETF": "us.EEM", "RWR_ETF": "us.RWR",
    "REET_ETF": "us.REET", "INDA_ETF": "us.INDA", "GLD_ETF": "us.GLD",
    "VGK_ETF": "us.VGK", "KWEB_ETF": "us.KWEB", "EWG_ETF": "us.EWG", "EWQ_ETF": "us.EWQ",
    # v1.12.28：原油 / 全球石油 QDII 的美元 ETF 代理(证据见 2026-10-16-problem-anchors-evidence.md)。
    "DBO_ETF": "us.DBO", "USL_ETF": "us.USL", "IXC_ETF": "us.IXC",
    "HSI": "hkHSI", "HSTECH": "hkHSTECH",
    "HSCEI": "hkHSCEI", "HSFIN": "hkHSF",
}
INDICES_ETF = {
    "eNASDAQ": "sh513100", "eSP500": "sh513500",
    "eUS50": "sh513600", "eNIKKEI": "sh513000",
    "eDE": "sh513030", "eNASDAQ_JS": "sz159501",  # v1.6.33 修正:sz159501 实为"纳指ETF嘉实"(纳指100),原误标 eGCHIP"全球芯片"
    "eHSI": "sh513010", "eHSTECH": "sh513180",
    "eCHINA_INTL": "sh513050",
    "eSZ50": "sh000016", "eDIV": "sh000015",
    "eVIET": "sz159526", "eINDIA": "sz164824",
    "eFRANCE": "sh513080", "eKOREA": "sh513520",
    "eSEA": "sz159687", "eUSOIL": "sz162411", "eGLOIL": "sh513360",
    "eNIKKEI225": "sh513880",
    # v1.6.33 扩池:海外 sector/主题 QDII 的对口 ETF anchor(均 CN-listed、CNY 计价,
    # 故 overseas_qt 走 NAV 滞后口径但**不进** _ANCHOR_CURRENCY/无 FX 调整;见 docs/LOGIC.md §十.1)
    "eHKPHARMA": "sh513120",     # 港股创新药ETF广发 → 019671 广发港股创新药QDII
    "eHKINTERNET": "sz159792",   # 港股通互联网ETF富国 → 017125 华宝港股通互联网
    "eHKCONSUMER": "sh513070",   # 港股通消费ETF易方达 → 017434 沪港深新消费(次优代理,新消费高 beta 残差走低置信)
    "eTOPIX": "sh513800",        # 日本东证指数ETF南方(TOPIX)→ 007280 摩根日本精选
    # v1.6.50:港股银行——真 ETF 不存在(场内孤品),用同指数 LOF 501025(鹏华,跟踪中证香港
    # 银行投资指数 930792,CN-listed CNY 计价免 FX)→ 006809 泰康香港银行。LOF 非 ETF,有折溢价
    # 噪声(mean-reverting,offset/band 吸收);实测天天有量(2~17万手/日)、change_pct 不 stale。
    "eHKBANK": "sh501025",
}
IDX_TO_QT = {
    **INDICES_A, **INDICES_SECTOR, **INDICES_BOND, **INDICES_ETF,
    "NASDAQ": "usIXIC", "NASDAQ100": "usNDX", "SP500": "usINX", "DJI": "usDJI",
    "XOP_ETF": "usXOP", "IEO_ETF": "usIEO",
    "IBB_ETF": "usIBB", "XBI_ETF": "usXBI", "RSPH_ETF": "usRSPH", "IXJ_ETF": "usIXJ",
    "XLY_ETF": "usXLY", "EWU_ETF": "usEWU", "EEM_ETF": "usEEM", "RWR_ETF": "usRWR",
    "REET_ETF": "usREET", "INDA_ETF": "usINDA", "GLD_ETF": "usGLD",
    "VGK_ETF": "usVGK", "KWEB_ETF": "usKWEB", "EWG_ETF": "usEWG", "EWQ_ETF": "usEWQ",
    "DBO_ETF": "usDBO", "USL_ETF": "usUSL", "IXC_ETF": "usIXC",
    "HSI": "hkHSI", "HSTECH": "hkHSTECH", "HSCEI": "hkHSCEI", "HSFIN": "hkHSF",
}
MARKET_PROBES = {"cn": "sh000300", "hk": "hkHSI", "us": "usIXIC"}

# ── A 股 domestic 码判据(全库单一真源,v1.9.25)──────────────────────────────
# 此前这条判据在四个地方各写了一份正则:`anchor_resolver._DOMESTIC_QT`、
# `promotion._DOMESTIC_QT`、`monitor._DOMESTIC_ANCHOR_RE`、`set_fund_anchor._DOMESTIC_RE`,
# 共 7 个调用点。codex round-10 只在其中一处把 `match` 换成 `fullmatch`,round-11 立刻扫出
# 剩下 6 处照旧放行 `"sh000300\n"`(解析产出、影子候选、候选名、手动锚守门、晋升守门)——
# **同一判据只要有第二份实现就必然漂**,故收成一个函数,各处一律调它。
#
# ★ 必须 fullmatch 不能 match:`re` 的 `$` 匹配「串尾**或**串尾换行前」,`"sh000300\n"`
#   过得了 `^(sh|sz|bj)\d{6}$` 的 match。JSON 字符串完全带得了换行,手改缓存 / override 即可注入。
#
# v1.13.6 放行 `bj`(北交所,如北证50 `bj899050`;腾讯 qt 同一行情接口、同一行格式可抓)。
# 北交所与沪深同用 A 股交易日历、同为 9:30–15:00 交易时段,全链路按 cn 家族处理
# (展示 / 证据账本 / 回放家族的前缀判据本就把非 hk/us 或 sh/sz/bj 归 cn)。
# 中证全收益目录 `core/benchmark_catalog._DOMESTIC_QT_RE` 是另一条判据(只映射中证指数),不随本条放宽。
_DOMESTIC_QT_RE = re.compile(r"(sh|sz|bj)\d{6}")


def is_domestic_qt(value) -> bool:
    """`value` 是否 A 股 domestic 指数/ETF 码(`sh`/`sz`/`bj` + 6 位数字,全串精确匹配,前缀须小写)。

    非字符串一律 False —— 缓存与 override 都是可手改 JSON,脏类型直接喂 `re` 会抛 TypeError。
    """
    return isinstance(value, str) and _DOMESTIC_QT_RE.fullmatch(value) is not None


_POOL_ANCHORS = frozenset(IDX_TO_QT.values())


def is_valid_anchor(value) -> bool:
    """`value` 是否可用作 anchor:行情池成员(含 us/hk 逻辑码)**或** A 股 domestic 码。

    同样是全库单一真源 —— 此前 `monitor._is_valid_anchor` / `set_fund_anchor._valid_anchor` /
    `fund_service._valid_anchor` 各写一份「池成员 or domestic」,三份 docstring 都写着「与
    monitor 同口径」,实现却各自漂(前两者用 `IDX_TO_QT.values()` 线性扫、后者建 `set()`,
    脏类型在 set 版会抛 unhashable)。
    """
    return isinstance(value, str) and (value in _POOL_ANCHORS or is_domestic_qt(value))


def _make_session(retries=3):
    import requests

    s = requests.Session()
    adapter = HTTPAdapter(
        pool_connections=20,
        pool_maxsize=20,
        max_retries=Retry(total=retries, backoff_factor=0.3, status_forcelist=[500, 502, 503, 504]),
    )
    s.mount("http://", adapter)
    s.mount("https://", adapter)
    return s


SESSION = _make_session()


def chmod_best_effort(path, mode=0o600):
    """收紧文件/目录权限;失败静默(不阻断主流程)。

    敏感文件(.fc_auth.json 哈希 / session csrf / 审计日志)落盘后统一调用,口径一处定义。
    """
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def tighten_rotated_backup(path: Path) -> None:
    """旧备份已轮转。尽力收紧权限，不跟随符号链接，也不把权限失败当作轮转失败。"""
    try:
        path.chmod(0o600, follow_symlinks=False)
    except (OSError, NotImplementedError) as exc:
        logger.warning("旧备份权限未能收紧到 0600，轮转已完成 (%s): %s", path.name, exc)


def private_opener(path, flags):
    """账户文件在创建时即限制为当前用户可读写，旧临时文件也先收紧。"""
    fd = os.open(path, flags | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
    except OSError:
        os.close(fd)
        raise
    return fd


def _atomic_write_json(file_path, data, *, mode=None):
    with atomic_text_writer(file_path, mode=mode) as f:
        json.dump(data, f, ensure_ascii=False, indent=2, default=_json_default)


@contextmanager
def atomic_text_writer(file_path, *, mode=None):
    """原子替换一个 UTF-8 文件，使用与普通 JSON 写入相同的权限、刷盘和失败清理。"""
    p = Path(file_path)
    # 临时文件名带 pid + 随机 token，避免多进程同时写入时互相覆盖 .tmp 导致丢更新
    temp_file = p.with_name(f"{p.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        with open(temp_file, "w", encoding="utf-8", opener=private_opener if mode else None) as f:
            # 敏感 JSON 在首个字节写入前先收紧临时文件；chmod 失败会直接退出，
            # finally 清理空临时文件，绝不 replace 目标。
            if mode is not None:
                os.chmod(temp_file, mode)
            yield f
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        # rename 是原子的，基本不会失败，但 EIO / ENOSPC 等偶发错误统一给一条退避重试路径
        # （最初为 Windows 目标文件被占用而加；2026-10 起只在 Linux 运行）。
        _replace_with_retry(temp_file, p)
    finally:
        if temp_file.exists():
            try:
                temp_file.unlink()
            except OSError:
                pass


def _replace_with_retry(src, dst, attempts=(0, 0.05, 0.2, 1.0)):
    """os.replace 的退避重试。最后一次仍失败则把最近一次异常抛出。"""
    last_err = None
    for delay in attempts:
        if delay:
            time.sleep(delay)
        try:
            os.replace(src, dst)
            return
        except (PermissionError, OSError) as e:
            last_err = e
    assert last_err is not None
    raise last_err


@stage_timing.stage("qcache_encode", cpu_name="qcache_encode_cpu")
def _encode_quant_json(data):
    """单次编码保留既有 Decimal 与 JSON 落盘口径。"""
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=_json_default)


def _save_quant_json_file(file_path, data, *, mode=0o600, encoded=None):
    """仅布局 v6 使用紧凑 JSON，保留 Decimal、原子替换和 fsync。"""
    path = Path(file_path)
    temporary = path.with_name(f".quant-{os.getpid()}.{secrets.token_hex(8)}.tmp")
    try:
        with temporary.open("w", encoding="utf-8", errors="backslashreplace") as handle:
            os.chmod(temporary, mode)
            # JSON 转义孤立代理码点，保留原始 str 身份且不影响正常中文。
            with stage_timing.stage("qcache_json_write", cpu_name="qcache_json_cpu"):
                handle.write(_encode_quant_json(data) if encoded is None else encoded)
                handle.flush()
            try:
                with stage_timing.stage("qcache_fsync"):
                    os.fsync(handle.fileno())
            except OSError:
                pass
        with stage_timing.stage("qcache_replace"):
            _replace_with_retry(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def load_json_file(file_path, default):
    try:
        with Path(file_path).open("r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json_file(file_path, data, *, mode=None):
    """原子写 JSON；`mode` 在 replace 前施加到临时文件，避免宽 umask 暴露敏感目标。"""
    # 大量测试与少量调用方会用两参数 wrapper 钩住原子写入口；默认路径保持原调用
    # 约定，只有明确要求权限时才扩展关键字参数。
    if mode is None:
        _atomic_write_json(file_path, data)
        return
    _atomic_write_json(file_path, data, mode=mode)


# 金额域键表：读取时按这些键做 任意 → Decimal 转换（_coerce_decimal = core.money.D）
# 写入时由 _json_default 统一把 Decimal 转定点字符串
_FUND_MONEY_KEYS = ("shares", "cost", "total_cost")
_HISTORY_MONEY_KEYS = ("shares", "nav", "pnl", "fee_rate")
_PENDING_SELL_MONEY_KEYS = (
    "sell_shares", "old_shares", "old_cost", "allocated_cost", "fee_rate",
)

# ★ R21-P1#1:places=None 槽位的**溢出探针**精度 —— 洗数本身不量化这些槽位(保留磁盘
# 精度),但下游业务会按这些精度量化(monitor cache key / 结算 / 展示),值若在那里才
# 溢出,业务链照样 500。按 key 对齐下游真实使用的 PLACES;fee_rate 无下游量化,不探。
_OVERFLOW_PROBE_PLACES = {
    "shares": PLACES_SHARES, "sell_shares": PLACES_SHARES, "old_shares": PLACES_SHARES,
    "cost": PLACES_COST, "old_cost": PLACES_COST,
    "total_cost": PLACES_TOTAL_COST,
    "nav": PLACES_NAV, "pnl": PLACES_PNL,
}


def _iter_money_slots(item):
    """单一真源:遍历一行内全部金额槽位,yield `(容器 dict, key, places)`。

    ★ v1.9.23 codex R13/R14:`_decimalize_fund_record` 的洗数与脏槽位登记共用本函数 ——
    字段图谱只此一份,不另抄近似判据(两份分叉 = 登记漏掉某个槽位,
    该槽位的脏金额照旧被洗 0 落盘)。"""
    if not isinstance(item, dict):
        return
    for key in _FUND_MONEY_KEYS:
        if key in item:
            yield item, key, None
    dca = item.get("dca")
    if isinstance(dca, dict) and "amount" in dca:
        # 定投金额同属金额域。旧版可能是 JSON number/float,加载后统一 Decimal 两位；
        # 下次任意持仓保存时由 decimal_default 写成定点字符串,不再复活二进制误差。
        yield dca, "amount", PLACES_MONEY
    history = item.get("history")
    if isinstance(history, list):
        for row in history:
            if not isinstance(row, dict):
                continue
            for key in _HISTORY_MONEY_KEYS:
                if key in row:
                    yield row, key, None
    for ps_key in ("pending_sells", "pending_sell"):
        ps_entries = item.get(ps_key)
        if ps_key == "pending_sell" and isinstance(ps_entries, dict):
            ps_entries = [ps_entries]
        if isinstance(ps_entries, list):
            for ps in ps_entries:
                if not isinstance(ps, dict):
                    continue
                for key in _PENDING_SELL_MONEY_KEYS:
                    if key in ps:
                        yield ps, key, None


class FundList(list):
    """业务 loader 返回的持仓列表:随身携带脏金额槽位登记表(v1.9.23 codex R14)与
    隔离行登记表(v1.10.18 T11)。

    对外与 list 完全一致(isinstance/json 序列化/原地增删改都不变);
    `save_funds_at` 借登记表做**对象身份**级的保真还原,见 `_restore_dirty_money_slots`;
    借隔离行登记表做**整行**保真断言,见 `_assert_quarantined_rows_intact`。
    登记表不进磁盘、不进 API(它只是 list 的属性,不在任何行里)。"""
    __slots__ = ("dirty_money_slots", "quarantined_rows", "source_schema_version")

    def __init__(self, *args):
        super().__init__(*args)
        self.dirty_money_slots = []
        self.quarantined_rows = []
        self.source_schema_version = FUNDS_SCHEMA_VERSION


def _decimalize_fund_record(item, register=None):
    """就地把单只基金记录中的金额字段转 Decimal。兼容旧的 float 存储。

    `register` 非 None(业务 load 链)时,把「洗数有损」的槽位登记进去:
    `(行, 容器, key, 原值, 洗数放入的对象)`。判据 `strict_decimal(v) is None` 与
    `D()` 兜 0 集合逐位对齐(None/bool/NaN/±Inf/空串/非法串/非数值类型)。
    ★ 洗数放入的对象用 `DirtyDecimal(washed)` 强制成**独占实例**(D() 兜底返回的是
    模块级 _ZERO 单例)—— 身份判定「槽位里还是不是洗数放的那一个」必须不可能与写入者
    赋的任何值撞对象,哪怕写入者赋的也是零。
    ★ v1.9.23 codex R19-P1#1:这个独占实例同时是 `DirtyDecimal` —— 值仍是 0、算术
    与序列化行为不变,但**携带「原值不可解析」这个事实**,让下游 fail-closed 守门
    分得出它和「真的 0 份」(此前 `+washed` 产出普通 Decimal("0"),守门放行、错误
    入账;见 core.money.DirtyDecimal)。"""
    if not isinstance(item, dict):
        return item
    for container, key, places in _iter_money_slots(item):
        v = container[key]
        # ★ v1.9.23 codex R20-P1#1:quantize 溢出(1e99 等病态指数)与「解析不出」
        # 同轨处理 —— 此前 D() 对它**抛** DecimalOverflowError,一条脏 dca.amount 就把
        # 整条业务链(portfolio/valuation、dashboard、monitor,当时还有 /api/health/data)打成
        # 500,诊断链被它要诊断的数据打挂。溢出值和"坏值"一样:内存归 DirtyDecimal(0)
        # (守门可辨识),盘上原值经 R14 登记表保真保留,health 原始行如实上报。
        # ★ R21-P1#1:places=None 的槽位(顶层 shares/cost 等,洗数不量化、保留磁盘
        # 精度)也必须**探测**下游业务量化会不会溢出 —— monitor 的 cache key
        # (`_fund_list_key`)会 D(shares, PLACES_SHARES),此前 1e99 在洗数层无感通过,
        # 到 key 处才炸,health/dashboard 照样 500。探针只探不改值。
        try:
            washed = _coerce_decimal(v, places)
            if places is None and washed.is_finite():
                probe = _OVERFLOW_PROBE_PLACES.get(key)
                if probe is not None:
                    _coerce_decimal(v, probe)
            overflowed = False
        except DecimalOverflowError:
            washed = _coerce_decimal(0, places)
            overflowed = True
        if register is not None and (overflowed or strict_decimal(v) is None):
            washed = DirtyDecimal(washed)
            register.append((item, container, key, v, washed))
        container[key] = washed
    return item


def _decimalize_rows(fl, *, source_schema_version=None):
    '业务内存视图:整表金额域 Decimal 化(行就地),返回携带脏槽位登记表的 FundList。'
    out = FundList(fl)
    out.source_schema_version = source_schema_version or FUNDS_SCHEMA_VERSION
    for item in out:
        _decimalize_fund_record(item, out.dirty_money_slots)
    # ★ v1.10.18 T11(设计稿 §3.4 b):隔离行(非 dict / 无可用 code)在业务视图里不可见、任何
    # CRUD 都够不着,写入者**没有任何正当理由**改动或丢弃它们。这里按对象身份登记 + 深拷贝快照,
    # `save_funds_at` 落盘前核对,不一致即拒存(fail-closed)。判据与 funds_schema 同源(`is_dropped`)。
    out.quarantined_rows = [(item, _row_fingerprint(item)) for item in out
                            if is_dropped(classify_fund_row(item))]
    return out


def _canon(v):
    """带类型标签的规范形(Review R2 P2):`default=str` 会把 Decimal("0") / DirtyDecimal("0") / "0" 压成
    同一文本,原地跨类型改写躲过指纹。标签区分 bool / int / float(NaN、±inf 稳定)/ Decimal / str / None /
    dict(键也带类型)/ list;DirtyDecimal 另加**对象身份** —— 它是加载时洗数放入的独占实例,R14 保真
    还原就按这个身份判「未被写入者触碰」,换成任何新对象(哪怕值也是 0)都等于让原值回写失效。"""
    if isinstance(v, bool):
        return ["b", v]
    if isinstance(v, int):
        return ["i", v]
    if isinstance(v, float):
        return ["f", repr(v)]                 # nan / inf / -inf 的 repr 稳定
    if isinstance(v, DirtyDecimal):
        return ["dd", str(v), id(v)]
    if isinstance(v, Decimal):
        return ["d", str(v)]
    if isinstance(v, str):
        return ["s", v]
    if v is None:
        return ["n"]
    if isinstance(v, dict):
        items = sorted(((_canon(k), _canon(val)) for k, val in v.items()), key=repr)
        return ["m", [list(kv) for kv in items]]
    if isinstance(v, (list, tuple)):
        return ["l", [_canon(x) for x in v]]
    return ["o", type(v).__name__, repr(v)]


def _row_fingerprint(row) -> str:
    """隔离行的内容指纹 = 规范形的 JSON 文本。用文本而不是对象比较:JSON loader 会接受裸 NaN,而
    `nan != nan`,深拷贝快照会把**未改动**的 NaN 行判成「改动」(Review R1 P2-2)。只在同一进程内
    「加载时记 / 落盘前比」,故规范形里允许带对象 id。"""
    try:
        return json.dumps(_canon(row), ensure_ascii=False)
    except (TypeError, ValueError):
        return repr(row)


def carry_dirty_money_slots(source_list, rows):
    """整表替换型写入(如 `merge_back_dropped` 产生**新 list**)后,把脏槽位登记表
    带到新列表上 —— 否则该写路径退化成 R13 前的洗数落盘。source 无登记表时原样返回。"""
    slots = getattr(source_list, "dirty_money_slots", None)
    quarantined = getattr(source_list, "quarantined_rows", None)
    if not slots and not quarantined:
        return rows
    out = FundList(rows)
    out.dirty_money_slots = slots or []
    out.quarantined_rows = quarantined or []      # T11:隔离行登记表同样跟随
    out.source_schema_version = getattr(source_list, "source_schema_version", FUNDS_SCHEMA_VERSION)
    return out


FUNDS_SCHEMA_VERSION = "1.1"
"""funds.json 顶层 schema 版本号。

变更约定:不兼容字段重命名/删除时升 minor (1.0 → 1.1),不兼容结构变化升 major。
迁移函数链 _migrate_funds 必须保持每个版本到下一版本的迁移幂等(同一版本反复跑不污染)。
"""


def _migrate_funds_payload(payload: dict) -> tuple[dict, bool]:
    """对 funds.json 顶层 dict 跑迁移链,返回 (迁移后 dict, 是否变更)。

    pre-1.0 → 1.0:
        把 history-of-1 的旧 pending_sell (单 dict) 字段迁成 pending_sells (list)。
        旧字段一直由 sell_fund / _try_settle_pending 在运行时按需迁移,这里改成
        加载时一次性扫干净,避免久未交易的基金永远卡在旧形态。
    1.0 → 1.1:
        为合法金额行写入持久化总成本 ``total_cost = shares × cost``。旧 ``cost``
        保留为兼容单位成本投影；1.1 起写链以 total_cost 为成本真源并同步该投影。
    """
    if not isinstance(payload, dict):
        return {"funds": [], "_schema_version": FUNDS_SCHEMA_VERSION}, True
    version = payload.get("_schema_version", "0")
    changed = False
    if version == "0":
        # ★ v1.9.23 codex R9-P1#3:`payload.get("funds") or []` 在 funds 是 int / str /
        # dict 时会 truthy 地穿过去 —— `for item in 42` 直接 TypeError,而这条 traceback
        # 会被上层 except 吞成「读盘失败」,把「funds 字段结构坏了」误报成磁盘 IO 故障
        # (两者处置完全不同)。迁移只对真 list 做;非 list 原样留给 loader 判 list_invalid。
        raw_funds = payload.get("funds")
        funds = raw_funds if isinstance(raw_funds, list) else []
        for item in funds:
            if not isinstance(item, dict):
                continue
            legacy = item.get("pending_sell")
            if isinstance(legacy, dict):
                # v1.9.23 codex R4-P2:pending_sells 是**非 list**(实测 int)时,
                # 原先 list(item.get(...) or []) 会 TypeError: 'int' object is not iterable
                # → 整份 funds.json 的 schema 迁移中止。迁移是加载路径上的第一道,
                # 挂在这里等于整个应用起不来。容器损坏时不合并、原样保留两个字段,
                # 容器扫描(funds_schema.scan_container_fields)照实统计,运行日志另有限频告警。
                existing = item.get("pending_sells")
                if "pending_sells" in item and not isinstance(existing, list):
                    continue
                pending_list = list(existing or [])
                pending_list.append(legacy)
                item["pending_sells"] = pending_list
                item.pop("pending_sell", None)
                changed = True
        version = "1.0"
        changed = True
    if payload.get("_schema_version") != version:
        payload["_schema_version"] = version
        changed = True
    return payload, changed


def build_total_cost_migration(payload: dict) -> dict:
    """纯内存构造 1.1 文档；仅供显式迁移 CLI 调用。"""
    migrated, _ = _migrate_funds_payload(copy.deepcopy(payload))
    if migrated.get("_schema_version") != "1.0":
        raise ValueError(f"仅支持从 1.0 迁移，当前版本={migrated.get('_schema_version')!r}")
    funds = migrated.get("funds")
    if not isinstance(funds, list):
        raise ValueError("funds 必须是数组")
    from core.money import contract_decimal, stored_decimal
    for index, item in enumerate(funds):
        if not isinstance(item, dict):
            raise ValueError(f"funds[{index}] 不是对象")
        if "total_cost" in item:
            raise ValueError(f"funds[{index}] 已有 total_cost，拒绝覆盖")
        shares, shares_why = stored_decimal(item.get("shares"), "holding_shares")
        if shares is None:
            raise ValueError(f"funds[{index}] 金额非法({shares_why})")
        if shares == 0 and item.get("cost") in (None, ""):
            item["total_cost"] = Decimal("0.00000000")
            continue
        cost, cost_why = stored_decimal(item.get("cost"), "cost")
        if cost is None:
            raise ValueError(f"funds[{index}] 金额非法({cost_why})")
        total_cost, total_why = contract_decimal(
            shares * cost, "total_cost", preserve_nonzero=True,
        )
        if total_cost is None:
            raise ValueError(f"funds[{index}] 总成本非法({total_why})")
        item["total_cost"] = total_cost
    migrated["_schema_version"] = FUNDS_SCHEMA_VERSION
    return migrated


def _project_legacy_total_cost(rows):
    """为 1.0 只读视图补总成本，不改变盘上文档。"""
    from core.money import stored_decimal
    projected = copy.deepcopy(rows)
    for item in projected:
        if not isinstance(item, dict) or "total_cost" in item:
            continue
        if item.get("shares") in (None, "") and item.get("cost") in (None, ""):
            item["total_cost"] = Decimal("0.00")
            continue
        shares, _ = stored_decimal(item.get("shares"), "holding_shares")
        if shares == 0 and item.get("cost") in (None, ""):
            item["total_cost"] = Decimal("0")
            continue
        cost, _ = stored_decimal(item.get("cost"), "cost")
        if shares is None or cost is None:
            continue
        # 1.0 只读投影保留盘上原精度；显式迁移才按 1.1 的 8 位契约量化。
        # 极小非零值若在迁移时会归零，CLI 会 fail-closed，等待人工修复。
        total_cost, _ = stored_decimal(shares * cost, "total_cost")
        if total_cost is not None:
            item["total_cost"] = total_cost
    return projected


def load_funds_at(funds_file, funds_lock):
    """从指定 funds.json 路径加载持仓(v1.9.0 多用户:路径/锁由调用方给,per-user 布局用
    core/user_store.py 的 UserStore.load_funds() 包装本函数)。

    行为与单用户时代 load_funds() 逐位一致:金额字段 Decimal 化 + schema 迁移链;
    检测到需迁移时锁内重读重迁再落盘(防锁外旧快照覆盖别处新写入)。

    ★ 只返回行列表。要**同时**知道「盘上那份文件本身长什么样」(诊断/守门链需要:
    损坏态在这里一律退化成 `[]`,与真的空持仓无法区分)请用 `load_funds_with_status_at`。
    """
    fl, _status = load_funds_with_status_at(funds_file, funds_lock)
    return fl


FUNDS_STATUS_OK = "ok"
FUNDS_STATUS_LIST_INVALID = "list_invalid"
FUNDS_STATUS_DECODE_ERROR = "decode_error"


def _funds_snapshot(funds_file: Path, *, raw: bool = False):
    """读**一次**盘 → `(fund_list, status, 是否需要迁移落盘)`。三个值同一磁盘快照。

    `raw=True`(诊断链,v1.9.23 codex R11-P1#2):跳过 schema 迁移,盘上什么值就返回
    什么值,恒返回「不需要迁移落盘」。状态三态判据与业务路径**同一份**(本函数只有
    这一处实现),不另抄近似判据。
    R12 起本函数对两种模式都**不做金额 Decimal 化**(那是业务内存视图,归调用方
    `_decimalize_rows`,且必须在迁移落盘之后)。

    ★ v1.9.23 codex R10-P1#1:迁移落盘只允许发生在「JSON 可解码 + 根是对象 +
    funds 缺失或为数组」的**结构合法旧 schema**上。此前 `load_json_file` 把
    JSONDecodeError 与文件不存在都折叠成 `{}` → 迁移链一律判「需要迁移」→ 锁内
    `save_funds_at([])`:**一次诊断性的读取就把损坏文件覆盖成空持仓**。探针实测
    六种损坏形态(截断 JSON / `{"funds":42}` / 根数组 / 根字符串 / 根 null / 空文件)
    **全部被就地摧毁**,备份链还先轮转一次(好备份被顶掉);截断 JSON 与根 null 还被
    判成 status=ok。任何损坏态**只报告、绝不写盘**:
        missing       → (`[]`, OK, 不写)          文件不存在 = 干净的空状态
        decode_error  → (`[]`, DECODE_ERROR, 不写) 文件在但 JSON 读不出(含 0 字节/乱码)
        根不是对象    → (`[]`, LIST_INVALID, 不写) null / 数组 / 字符串 / 数值
        funds 非数组  → (`[]`, LIST_INVALID, 不写)
        结构合法      → (行列表, OK, 迁移链是否有变更)
    """
    try:
        with funds_file.open("r", encoding="utf-8") as fh:
            raw_payload = json.load(fh)
    except FileNotFoundError:
        return [], FUNDS_STATUS_OK, False, FUNDS_SCHEMA_VERSION
    except (json.JSONDecodeError, UnicodeDecodeError):
        return [], FUNDS_STATUS_DECODE_ERROR, False, None
    if not isinstance(raw_payload, dict):
        return [], FUNDS_STATUS_LIST_INVALID, False, None
    if raw:
        # 不迁移:legacy pending_sell 等旧形态原样透出,health 才能如实报「有未迁移条目」;
        # 迁移合并后这类诊断分支在内存视图上永远不可达。
        migrated, changed = raw_payload, False
    else:
        migrated, changed = _migrate_funds_payload(raw_payload)
    raw_funds = migrated.get("funds")
    if "funds" in migrated and not isinstance(raw_funds, list):
        return [], FUNDS_STATUS_LIST_INVALID, False, migrated.get("_schema_version")
    fl = raw_funds if isinstance(raw_funds, list) else []
    # ★ v1.9.23 codex R12-P1:本函数**不再** Decimal 化 —— 金额洗数是业务**内存视图**,
    # 由 load_funds_with_status_at 在「迁移落盘之后」做(_decimalize_rows)。此前在这里
    # 就地洗,迁移落盘写回的就是洗过的行:legacy 文件上任意一次业务读(含当时 /api/health/data
    # 里的 portfolio 链)把 shares="坏值" 永久落盘成 "0" —— 诊断刚报告完的证据、连同真实
    # 金额,被同一个请求覆盖销毁。
    return fl, FUNDS_STATUS_OK, changed, migrated.get("_schema_version")


def load_funds_with_status_at(funds_file, funds_lock):
    """`load_funds_at` + **盘上那份文件的真实状态**,同一次读盘出两样。

    ★ v1.9.23 codex R9-P1#3 → R10-P1#1 两轮演进:R9 只把「funds 字段不是数组」从
    `or []` 的折叠里救了出来;R10 发现 loader 在损坏态上还会**反向写盘**(迁移链把
    「解码失败 → {}」当成待迁移旧 schema,锁内 save 成空持仓),以及 decode 失败 /
    根 null 被判成 OK。现在读盘细分三态,损坏态绝不写盘(见 `_funds_snapshot`)。

    返回 `(fund_list, status)`:
        FUNDS_STATUS_OK            结构合法(含文件不存在 / 缺 funds 键的干净空状态)
        FUNDS_STATUS_DECODE_ERROR  文件存在但 JSON 解码失败(截断 / 0 字节 / 乱码)
        FUNDS_STATUS_LIST_INVALID  JSON 可读但结构损坏(根不是对象,或 funds 非数组)
    非 OK 时 fund_list 恒为 `[]`(业务侧不猜);诊断侧(health)与写守门
    (user_cache_guard)据 status 如实上报 / fail-closed。

    迁移落盘(结构合法旧 schema 才会发生)必须锁内重读重迁:锁外读到旧 payload 后
    等锁的窗口里,别处可能已经 buy/sell 写入新数据。★ R10:返回值一律取**锁内那一次
    快照**的 (fl, status) —— 状态与列表必须来自同一次读盘,不能一半锁外一半锁内。
    """
    funds_file = Path(funds_file)
    fl, status, needs_migration, source_version = _funds_snapshot(funds_file)
    # 1.1 的总成本迁移必须由显式 CLI 执行。读取 1.0 时只在内存补兼容投影，
    # 既不改版本也不写盘；任何后续 save 会由 save_funds_at 拒绝。
    if source_version == "1.0":
        fl = _project_legacy_total_cost(fl)
        return _decimalize_rows(fl, source_schema_version="1.0"), status
    if not needs_migration:
        return _decimalize_rows(fl, source_schema_version=source_version), status
    try:
        with funds_lock:
            fl2, status2, needs2, source_version2 = _funds_snapshot(funds_file)
            if source_version2 == "1.0":
                fl2 = _project_legacy_total_cost(fl2)
                return _decimalize_rows(fl2, source_schema_version="1.0"), status2
            if needs2 and hasattr(funds_lock, "degraded_for_current_thread") \
                    and funds_lock.degraded_for_current_thread():
                # v1.15.3:跨进程锁没拿到时不做迁移落盘(内存里已是迁移后形态,下次拿到锁再写)。
                logger.warning("funds.json 迁移落盘跳过:跨进程文件锁没有拿到(%s)", funds_file)
            elif needs2:
                # save_funds_at 的 .bak / .bak.1 滚动备份保留迁移前快照。
                # ★ v1.9.23 codex R12-P1:落盘必须发生在 Decimal 化**之前** —— 迁移只做
                # 结构迁移(pending_sell 合并 + 版本戳),金额保持盘上原值。此前存的是
                # 洗过的内存视图,"坏值"/"NaN" 被一次**读**永久落成 "0":真实金额和
                # health 刚报告的诊断证据一起被销毁,且 .bak 一轮轮转后连回滚点都没了。
                try:
                    save_funds_at(funds_file, fl2)
                except Exception as e:
                    # 持久化失败不致命:内存里已是迁移后形态,服务可用;下次写入会再写一次。
                    logger.warning("funds.json 迁移落盘失败,内存形态已就绪: %s", e)
    except Exception as e:
        # 锁获取 / 锁内重读失败:退锁外快照(内存里同样是迁移后形态)。
        logger.warning("funds.json 迁移锁内重读失败,退锁外快照: %s", e)
        return _decimalize_rows(fl, source_schema_version=source_version), status
    # ★ v1.9.23 codex R13-P2:Decimal 化必须在两层 try **之外** —— R12 那版把
    # `_decimalize_rows(fl2)` 放进宽泛 try,转换异常(如 dca.amount="1e99" 的
    # DecimalOverflowError)被吞成「迁移落盘失败」,并**回退锁前旧快照**:磁盘明明
    # 已是新文件,loader 却返回旧内容 + status=ok,日志还指错方向。转换失败就该
    # 原样抛给调用方(与无迁移快路径行为一致),绝不拿旧数据顶包。
    return _decimalize_rows(fl2, source_schema_version=source_version2), status2


def load_funds_table_at(funds_file, funds_lock):
    '业务加载 + 一次 schema 校验。'
    return validated_funds_table(funds_file, lambda: load_funds_with_status_at(funds_file, funds_lock))


_FUNDS_TABLE_MEMO: "OrderedDict[str, tuple]" = OrderedDict()
_FUNDS_TABLE_MEMO_LOCK = RLock()
_FUNDS_TABLE_MEMO_LIMIT = 16


def _funds_file_identity(path):
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)


def validated_funds_table(funds_file, loader):
    """`loader()` → `(fund_list, status)` 后组 `FundTable`:文件身份在读前读后一致、状态 ok 时复用同身份的
    上次判据 / 裁定 / 问题清单(`funds_schema.table_from_validation`),否则完整 `validate_rows` 并登记。
    迁移落盘、读取期间被改写、文件不存在或损坏一律不复用、不登记。"""
    from core import funds_schema      # 延迟导入:与 load_funds_table_at 历史写法一致
    path = Path(funds_file)
    before = _funds_file_identity(path)
    fl, status = loader()
    if (before is None or status != FUNDS_STATUS_OK or not isinstance(fl, list)
            or _funds_file_identity(path) != before):
        return funds_schema.validate_rows(fl, status=status)
    key = str(path.resolve())
    with _FUNDS_TABLE_MEMO_LOCK:
        cached = _FUNDS_TABLE_MEMO.get(key)
        # 行数是便宜的纵深核对(不替代身份核对):对不上按未命中重校验
        hit = cached is not None and cached[0] == before and len(cached[1]) == len(fl)
        if hit:
            _FUNDS_TABLE_MEMO.move_to_end(key)
    if hit:
        _identity, reasons, verdicts, issues = cached
        return funds_schema.table_from_validation(fl, reasons, verdicts, issues, status=status)
    table, reasons = funds_schema.validate_rows_with_reasons(fl, status=status)
    with _FUNDS_TABLE_MEMO_LOCK:
        # 只登记不可变产物(判据 / 裁定 / RowIssue);模型可变且引用本次行对象，不进缓存(Review R1 P3)
        _FUNDS_TABLE_MEMO[key] = (before, tuple(reasons), tuple(table.verdicts), tuple(table.issues))
        _FUNDS_TABLE_MEMO.move_to_end(key)
        while len(_FUNDS_TABLE_MEMO) > _FUNDS_TABLE_MEMO_LIMIT:
            _FUNDS_TABLE_MEMO.popitem(last=False)
    return table


def load_funds_raw_with_status_at(funds_file):
    """诊断链专用:读**原始**行 + 磁盘状态,返回 `(fund_list, status)`。

    ★ v1.9.23 codex R11-P1#2:health 此前经 `load_funds_with_status_at` 拿"原始行",
    但那条链会对每行跑 `_decimalize_fund_record` —— `D()` 把非法 shares/cost
    (`"坏值"` / `"NaN"` / bool)**兜成 Decimal("0")** 再交给当时的 `_check_fund`(v1.12.23 起为 `_row_issues`),于是
    「份额/成本无法解析」诊断在真实加载链上永远不可达,金额脏数据被渲染成全绿
    (0 份额还会让业务侧静默少算持仓,面板却说健康)。本函数:
      - 不 Decimal 化、不迁移 —— 盘上什么值报什么值;
      - **绝不写盘**(与 R10「一次诊断读把损坏文件覆写成空」同一条铁律);
      - 三态判据复用 `_funds_snapshot` 同一份实现,不另抄近似判据。
    业务侧继续走 `load_funds_at`(D() 兜 0 保住聚合链不炸)。(原诊断侧 `health_service._read_raw_funds`
    随 v1.12.62 删除 /api/health/data 一并移除。)
    """
    fl, status, _needs_migration, source_version = _funds_snapshot(Path(funds_file), raw=True)
    fl = FundList(fl)
    fl.source_schema_version = source_version
    return fl, status


def _restore_dirty_money_slots(fl):
    """★ v1.9.23 codex R13-P1 → R14-P1#1:整表落盘前,把「写入者未显式赋值」的脏金额
    槽位还原成盘上原值 —— 判定用**对象身份**,不用值比较。

    金额洗数(D() 兜 0)是业务**内存视图**;所有整表写入者 —— CRUD、monitor 自动结算、
    DCA cron —— 都是「业务 loader 读整表 → 改自己那几行 → 整表 save」,
    不还原的话结算基金 B 就把基金 A 的 shares="坏值" 落盘成 "0",health 刚报告的证据
    被一次无关写入销毁。本函数挂在 `save_funds_at`(写入者咽喉)一处收口。

    ★ R14 教训:R13 用「洗数副本 == 内存行」推断未触碰,两个反例塌方 ——
    ① 写入者**显式把脏 shares 修成 0**,值上与洗数结果无法区分,用户的修复被静默
    还原成 "坏值";② 重复行里「脏行 + 恰好等于其洗数形态的合法行」,删脏行后合法行
    被误匹配、磁盘变回 "坏值"。值没有身份。现在登记表(见 `_decimalize_fund_record`)
    记的是**对象**:行引用 + 槽位容器引用 + 洗数时放入槽位的独占实例。判定:
      - 行对象仍在待存列表里(id 判等,登记表持强引用故 id 不复用)—— 删行自然失效;
      - 槽位里仍是洗数放入的那个对象 —— 写入者任何显式赋值(含赋 0)都是新对象,
        立刻让位;跨行零碰撞(登记绑对象不绑值)。精度因此升到**槽位级**:改脏行的
        分组不再连带洗掉它的脏 shares(R13 的「触碰行整行归写入者」残留一并消除)。
    还原写进行的 **deepcopy**(memo 定位嵌套容器副本),绝不改写入者手里的内存行 ——
    调用方 save 之后还要继续用业务视图(结算 merge 回 caller 等)。

    fail-open:保真失败告警后照常保存 —— 保存失败比洗数更糟(结算/买卖会整体丢)。
    已知例外:恢复备份链(ops_service)是 verbatim 写入者,自带更严的「备份失败即
    中止」滚动,不产生登记表、也绝不洗数(R14-P1#2)。
    """
    slots = getattr(fl, "dirty_money_slots", None)
    if not slots:
        return fl
    try:
        row_ids = {id(r) for r in fl if isinstance(r, dict)}
        by_row: dict[int, list] = {}
        for row, container, key, original, washed in slots:
            if id(row) not in row_ids:
                continue                          # 行已被写入者删除:不复活
            if container.get(key) is washed:      # 槽位仍是洗数放入的对象 = 未被显式赋值
                by_row.setdefault(id(row), []).append((container, key, original))
        if not by_row:
            return fl
        out = list(fl)
        for i, row in enumerate(out):
            entries = by_row.get(id(row)) if isinstance(row, dict) else None
            if not entries:
                continue
            memo: dict = {}
            row_copy = copy.deepcopy(row, memo)
            for container, key, original in entries:
                copied_container = memo.get(id(container))
                # 容器整个被写入者换掉(item["dca"] = 新 dict)时 memo 里没有旧容器
                # → 该槽位归写入者,跳过。
                if isinstance(copied_container, dict):
                    copied_container[key] = original
            out[i] = row_copy
        return out
    except Exception as e:
        logger.warning("落盘前脏金额槽位保真还原失败(照常保存,该轮可能洗数): %s", e)
        return fl


class QuarantineViolationError(RuntimeError):
    """整表写入丢弃或改动了隔离行(v1.10.18 T11 §3.4 b)—— 写入链的 bug,fail-closed 拒绝落盘。"""


class FundsMigrationRequiredError(RuntimeError):
    """资金文件版本过旧，写操作必须等待显式迁移。"""


class FundsSchemaIncompleteError(RuntimeError):
    """当前 schema 的资金真源字段缺失，写操作必须 fail-closed。"""


_QUARANTINE_VIOLATIONS = {"count": 0}
_QUARANTINE_VIOLATIONS_LOCK = RLock()


def quarantine_violation_count() -> int:
    """进程内累计拒存次数(health `schema` 块透出;进程重启归零)。"""
    with _QUARANTINE_VIOLATIONS_LOCK:
        return _QUARANTINE_VIOLATIONS["count"]


def _assert_quarantined_rows_intact(fl) -> None:
    """★ v1.10.18 T11(设计稿 §3.4 b):加载时登记的隔离行必须**按对象身份**仍在待存列表里且
    内容与快照逐位相同;否则抛 QuarantineViolationError,本次整表写入不落盘。

    R14 只保护「脏金额槽位」,整行隔离此前没有等价保护:reorder 的整表替换若漏了
    `merge_back_dropped`,或某条写链拿净化视图当整表保存,隔离行就会被静默抹掉。
    无登记表(旧写入者 / 恢复链的 verbatim 写入不经此处)原样放行。内容比较用 `_row_fingerprint`。"""
    entries = getattr(fl, "quarantined_rows", None)
    if not entries:
        return
    present = {id(r) for r in fl}
    missing = sum(1 for ref, _snap in entries if id(ref) not in present)
    changed = sum(1 for ref, snap in entries if id(ref) in present and _row_fingerprint(ref) != snap)
    if not missing and not changed:
        return
    with _QUARANTINE_VIOLATIONS_LOCK:
        _QUARANTINE_VIOLATIONS["count"] += 1
    logger.warning("隔离行保真断言失败,拒绝落盘:丢失 %d 行 / 改动 %d 行(共登记 %d 行)",
                   missing, changed, len(entries))
    raise QuarantineViolationError(
        f"整表写入丢失 {missing} 行 / 改动 {changed} 行隔离行(共 {len(entries)} 行),已拒绝落盘;"
        "隔离行在业务视图里不可见、任何接口都够不着,写入者不得改动或丢弃它们")


FUNDS_DAILY_HISTORY_DIR = ".funds_history"


def write_all(fd: int, data: bytes) -> None:
    """`os.write` 可能只写一部分:循环到写完;一个字节都写不进抛 OSError。"""
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("写入 0 字节")
        view = view[written:]
FUNDS_DAILY_HISTORY_KEEP_DAYS = 30


def _snapshot_funds_daily(funds_file: Path) -> None:
    """v1.15.3(11-10 审查 P2):按北京日期每天留一份 funds.json(当天第一次写之前的样子),保留 30 天。

    .bak / .bak.1 按「每次写」轮转,一天写几十次就被顶掉,挡不住隔几天才发现的逻辑错误;这里补按时间保留。
    放在同目录 `.funds_history/funds-YYYY-MM-DD.json`(目录 0700、文件 0600);下载备份是白名单打包,不含这里。
    任何失败只记 WARNING,不挡正常写入。"""
    from core.timeutil import parse_ymd, today_bjt   # 延迟导入:保持 config 顶部 import 精简
    try:
        today = today_bjt()
        hist_dir = funds_file.parent / FUNDS_DAILY_HISTORY_DIR
        target = hist_dir / f"funds-{today.isoformat()}.json"
        if target.exists():
            return
        hist_dir.mkdir(mode=0o700, exist_ok=True)
        tmp = target.with_name(f"{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with funds_file.open("rb") as src:
                write_all(fd, src.read())
            os.fsync(fd)                 # Review R1:写不全或刷不下盘都不换上(下次写入再试)
        except BaseException:
            os.close(fd)
            tmp.unlink(missing_ok=True)
            raise
        os.close(fd)
        _replace_with_retry(tmp, target)
        cutoff = today.toordinal() - FUNDS_DAILY_HISTORY_KEEP_DAYS
        for old in hist_dir.glob("funds-*.json"):
            day = parse_ymd(old.stem.removeprefix("funds-"))
            if day is not None and day.toordinal() < cutoff:
                old.unlink(missing_ok=True)
    except Exception as e:  # noqa: BLE001 —— 历史备份失败不挡写入
        logger.warning("funds 每日历史备份失败: %s", e)


def save_funds_at(funds_file, fl):
    """写指定路径 funds.json,前置保留 .bak / .bak.1 两份滚动备份。调用方需持有对应锁。
    v1.15.3 起另按北京日期每天留一份、保留 30 天(`_snapshot_funds_daily`)。

    滚动策略：新的 current funds.json → .bak；原 .bak → .bak.1；.bak.1 被覆盖丢弃。
    让"最近一次成功保存的 + 再之前一次"都可回滚；避免单份 .bak 被一次错误写入立刻污染。

    备份原子性：先写到 .bak.tmp + fsync,再 rename 到 .bak,避免半写状态。
    Decimal 值会由 _json_default 自动转为定点字符串。
    R13/R14 起先做脏金额槽位保真还原(`_restore_dirty_money_slots`,对象身份级)。
    """
    funds_file = Path(funds_file)
    source_version = getattr(fl, "source_schema_version", FUNDS_SCHEMA_VERSION)
    if funds_file.exists():
        try:
            existing = json.loads(funds_file.read_text(encoding="utf-8"))
            disk_version = existing.get("_schema_version") if isinstance(existing, dict) else None
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            disk_version = None
        if disk_version != FUNDS_SCHEMA_VERSION:
            source_version = disk_version
    if source_version != FUNDS_SCHEMA_VERSION:
        raise FundsMigrationRequiredError(
            f"funds.json schema {source_version!r} 尚未显式迁移到 {FUNDS_SCHEMA_VERSION};"
            "请先运行 scripts/migrate_total_cost.py --execute",
        )
    for index, item in enumerate(fl):
        if not isinstance(item, dict):
            continue
        code = item.get("code")
        if not isinstance(code, str) or not code.strip():
            continue
        if "total_cost" not in item:
            raise FundsSchemaIncompleteError(
                f"funds[{index}] 缺少 total_cost，拒绝写入不完整的 1.1 资金文件",
            )
    _assert_quarantined_rows_intact(fl)          # T11:先于备份轮转,拒存不动盘
    fl = _restore_dirty_money_slots(fl)
    if funds_file.exists() and funds_file.stat().st_size > 0:
        _snapshot_funds_daily(funds_file)
        try:
            bak1 = funds_file.with_name(funds_file.name + ".bak")
            bak2 = funds_file.with_name(funds_file.name + ".bak.1")
            # bak → bak.1（存在才滚）
            if bak1.exists():
                try:
                    _replace_with_retry(bak1, bak2)
                except Exception as e:
                    logger.warning("funds 备份轮转失败(.bak→.bak.1): %s", e)
                else:
                    tighten_rotated_backup(bak2)
            # current → bak: tmp + fsync + rename,保证 .bak 要么是完整旧版要么不存在
            bak_tmp = bak1.with_name(f"{bak1.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
            try:
                with funds_file.open("rb") as src, open(bak_tmp, "wb", opener=private_opener) as dst:
                    dst.write(src.read())
                    dst.flush()
                    try:
                        os.fsync(dst.fileno())
                    except OSError:
                        pass
                _replace_with_retry(bak_tmp, bak1)
            finally:
                if bak_tmp.exists():
                    try:
                        bak_tmp.unlink()
                    except OSError:
                        pass
        except Exception as e:
            logger.warning("funds 备份失败: %s", e)
    save_json_file(funds_file, {"_schema_version": FUNDS_SCHEMA_VERSION, "funds": fl}, mode=0o600)


# v1.10.18 T57:单用户时代的 load_funds() / load_funds_with_status() / save_funds() 全局包装
# 已删除 —— 业务一律 UserStore(core/user_store.py),按路径原语 *_at 保留给迁移 / 诊断 / 测试。


CACHE_VERSION = quant_cache_store.ENTRY_SCHEMA
_CACHE_READ_SCOPE = ContextVar("cache_read_scope", default=None)


@contextmanager
def cache_read_scope(codes):
    """本轮零参数缓存读取只涉及指定基金；旧接缝与 monkeypatch 保持不变。"""
    if codes is None:
        selected = None
    elif isinstance(codes, str):
        raise TypeError("codes 应为代码集合")
    else:
        selected = tuple(dict.fromkeys(str(code) for code in codes))
    token = _CACHE_READ_SCOPE.set(selected)
    try:
        yield
    finally:
        _CACHE_READ_SCOPE.reset(token)


def current_cache_read_scope():
    """返回当前上下文的基金代码元组，未限定时为 None。"""
    return _CACHE_READ_SCOPE.get()


def clean_expired_cache(cache: dict) -> dict:
    """按 cache_schema 注册表清理过期字段;空 entry 整体清掉。

    bond_avg_rate 字段名/ts 现也走注册表,修复了 v0.5.55 之前 CACHE_TTL["bond_avg"]
    与实际写盘字段名 bond_avg_rate 不匹配导致 12h 过期检查永远失效的问题。
    """
    if cache.get("_version") != CACHE_VERSION:
        logger.warning("缓存版本不匹配(%s)，重建缓存", cache.get('_version', '无'))
        return {"_version": CACHE_VERSION}
    now = time.time()
    for code, entry in list(cache.items()):
        if code.startswith("_") or not isinstance(entry, dict):
            continue
        cache_schema.clean_expired_entry(entry, now)
    result = {code: entry for code, entry in cache.items() if code.startswith("_") or not isinstance(entry, dict) or entry}
    result["_version"] = CACHE_VERSION
    return result


_mem_cache = {"data": None, "ts": 0}
_MEM_CACHE_TTL = 2  # 2秒内复用内存缓存，避免频繁磁盘IO

# v1.8.11 cache 滚动备份轮换节流:.bak 距上次轮换 ≥ 此秒数才再轮一次(.bak → .bak.1,
# 当前盘上文件 copy 成新 .bak)。20h ≈ 每日一轮(留 4h 松弛吸收启动时刻/时区抖动),
# 两级备份 ≈ 最近两天各一份快照。误差四表(error_history/candidate_errors/shadow_errors/
# model_shadow_errors)是数月累积的择源/晋升燃料,此前 cache 损坏 = 全部删除重攒;
# 现在损坏时 load_cache 按 .bak → .bak.1 恢复,最多丢一轮间隔内的新样本(≈1 个交易日)。
_CACHE_BACKUP_ROTATE_SECONDS = 20 * 3600


def _cache_backup_paths():
    """cache 滚动备份路径 (.bak, .bak.1)。动态从 CACHE_FILE 派生 —— 测试 monkeypatch
    CACHE_FILE 后自动跟随,不能做成模块级常量。"""
    p = Path(CACHE_FILE)
    return p.with_name(p.name + ".bak"), p.with_name(p.name + ".bak.1")


def _maybe_rotate_cache_backup():
    """按节流轮换 cache 滚动备份。调用方(save_cache)保证:持 CACHE_LOCK(copy 期间无
    并发写),且当前盘上 CACHE_FILE 刚刚 JSON 解析成功 —— 损坏文件绝不进备份链,留给
    load_cache 的恢复路径用。失败只 warning,不阻断保存。"""
    bak, bak1 = _cache_backup_paths()
    try:
        if bak.exists():
            if time.time() - bak.stat().st_mtime < _CACHE_BACKUP_ROTATE_SECONDS:
                return
            os.replace(bak, bak1)
        shutil.copy2(CACHE_FILE, bak)
    except OSError as e:
        logger.warning("cache 滚动备份失败(不阻断保存): %s", e)


def _recover_cache_from_backup():
    """cache 主文件损坏时按 .bak → .bak.1 顺序尝试恢复。

    成功:把备份内容原子写回 CACHE_FILE(恢复确定态)并返回解析出的 dict;
    全部不可用:返回 None,调用方走「删除重建」旧路径。持 CACHE_LOCK 调用(load_cache 内)。
    """
    for candidate in _cache_backup_paths():
        if not candidate.exists():
            continue
        try:
            with candidate.open("r", encoding="utf-8") as f:
                content = f.read()
            if not content.strip():
                continue
            cache = json.loads(content)
        except (OSError, json.JSONDecodeError) as e:
            logger.warning("cache 备份 %s 不可用: %s", candidate.name, e)
            continue
        if not isinstance(cache, dict):
            continue
        try:
            save_json_file(CACHE_FILE, cache)
        except Exception as e:  # 写回失败不影响本次内存恢复,下次 save_cache 会再落盘
            logger.warning("恢复写回 cache 主文件失败: %s", e)
        logger.warning("cache 已从备份 %s 恢复(误差样本历史保住,丢失量 ≤ 一轮备份间隔)", candidate.name)
        return cache
    return None


class CacheConflictError(RuntimeError):
    """计算期间权威 entry 已变化，本轮结果需要重新计算。"""

    def __init__(self, message, *, deleted=False):
        super().__init__(message)
        self.deleted = deleted


class CacheWriteError(RuntimeError):
    """本轮缓存未能提交，调用方只能返回临时读视图。"""


def _cache_file_stamp():
    """识别外部进程的原子替换，避免重试继续取得旧内存视图。"""
    try:
        stat = Path(CACHE_FILE).stat()
        return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size
    except OSError:
        return None


class CacheSnapshot(dict):
    """可变计算视图，保留读取时版本；写入按 entry 比较并提交。"""

    def __init__(self, data=()):
        super().__init__(copy.deepcopy(dict(data)))
        self.baseline = copy.deepcopy(dict(self))
        self.versions = dict(self.get("_entry_versions", {}))
        self.conflicts = set()
        self.deleted_conflicts = set()
        self.commit_failed = False
        self.scope_codes = None
        self.file_identities = {}


def _sharded_cache_layout():
    """manifest 决定布局；旧文件保持兼容，正式启动由 preflight 拦旧布局。"""
    manifest = quant_cache_store.manifest_path(CACHE_FILE)
    marker = manifest.parent.with_name(manifest.parent.name + ".migrating")
    rollback_marker = manifest.parent.with_name(manifest.parent.name + ".rollbacking")
    if marker.exists() or rollback_marker.exists():
        raise RuntimeError(f"缓存布局切换进行中: {marker.parent}")
    if manifest.exists():
        if Path(CACHE_FILE).exists():
            raise RuntimeError("新旧缓存同时存在，拒绝混合写入；先停全部写者并核对迁移")
        return True
    if quant_cache_store.directory(CACHE_FILE).exists():
        raise RuntimeError("缓存分片目录缺少 manifest，拒绝读取或覆盖")
    return not Path(CACHE_FILE).exists()


def require_quant_cache_layout_v6():
    """Web 服务启动前检查；当前独立定时写者未调用此函数。"""
    if not _sharded_cache_layout():
        raise RuntimeError(
            f"旧估值缓存 {CACHE_FILE} 尚未迁移；停全部写者后运行 "
            "scripts/migrate_quant_cache_layout.py --execute"
        )


def cache_entry_file_identity(code):
    """供页面事实摘要使用；完整身份在每次调用时即时 stat。"""
    if _sharded_cache_layout():
        if code in {"_version", "_entry_versions"}:
            return None, 0
        manifest = quant_cache_store.read_manifest(CACHE_FILE, CACHE_VERSION)
        return (
            quant_cache_store.identity(quant_cache_store.entry_path(CACHE_FILE, code)),
            manifest["tombstones"].get(str(code), 0),
        )
    path = Path(CACHE_FILE)
    return quant_cache_store.identity(path), None


def cache_entry_file_identities(codes):
    """`cache_entry_file_identity` 的批量版(v1.12.53):同一次 manifest 读取，逐只即时 stat。

    空代码列表与逐只版一样直接返回空，不检查布局、不读 manifest(无可寻址基金的账户在维护态不因此失败)。"""
    codes = tuple(codes)
    if not codes:
        return ()
    if not _sharded_cache_layout():
        stamp = quant_cache_store.identity(Path(CACHE_FILE))
        return tuple((code, (stamp, None)) for code in codes)
    tombstones = quant_cache_store.read_manifest(CACHE_FILE, CACHE_VERSION)["tombstones"]
    return tuple(
        (code, (None, 0) if code in {"_version", "_entry_versions"} else (
            quant_cache_store.identity(quant_cache_store.entry_path(CACHE_FILE, code)),
            tombstones.get(str(code), 0),
        ))
        for code in codes
    )


def read_cache_at(path, codes=None):
    """按显式路径读取原始缓存；支持旧 JSON 与 v6，不改全局 CACHE_FILE。"""
    return quant_cache_store.read_cache_at(path, codes, active_cache_file=CACHE_FILE)


def cache_storage_metadata(*, scan_entries=False):
    """返回缓存布局、字节数和最后写入时间；分片全量统计须显式开启。"""
    with CACHE_LOCK, state_file_lock(CACHE_FILE):
        if not _sharded_cache_layout():
            try:
                stat = Path(CACHE_FILE).stat()
            except FileNotFoundError:
                return {"layout": 5, "bytes": None, "mtime_ns": None}
            return {"layout": 5, "bytes": stat.st_size, "mtime_ns": stat.st_mtime_ns}
        manifest = quant_cache_store.manifest_path(CACHE_FILE)
        if not manifest.exists():
            return {"layout": 6, "bytes": None, "mtime_ns": None}
        scoped = current_cache_read_scope()
        if not scan_entries and scoped is None:
            return {"layout": 6, "bytes": None, "mtime_ns": None}
        total = 0
        latest = 0
        if scan_entries:
            paths = [manifest]
            paths.extend((manifest.parent / "entries").glob("*.json"))
        else:
            paths = [quant_cache_store.entry_path(CACHE_FILE, code) for code in scoped
                     if code not in {"_version", "_entry_versions"}]
        for path in paths:
            try:
                stat = path.stat()
            except FileNotFoundError:
                continue
            total += stat.st_size
            latest = max(latest, stat.st_mtime_ns)
        return {"layout": 6, "bytes": total, "mtime_ns": latest or None}


def load_cache_view(codes):
    """返回仅包含指定代码的可变 CAS 视图。"""
    if isinstance(codes, str):
        raise TypeError("codes 应为代码集合")
    selected = tuple(dict.fromkeys(str(code) for code in codes))
    if _sharded_cache_layout():
        with CACHE_LOCK, state_file_lock(CACHE_FILE):
            if not _sharded_cache_layout():
                return load_cache_view(selected)
            identities = {}
            view = CacheSnapshot(quant_cache_store.load(
                CACHE_FILE, CACHE_VERSION, selected, identities=identities,
            ))
            view.scope_codes = selected
            view.file_identities = identities
            return view
    with CACHE_LOCK, state_file_lock(CACHE_FILE):
        # 旧布局须把内容与文件身份绑定在同一次锁内读取；外部替换时重读。
        for _ in range(3):
            before = quant_cache_store.identity(CACHE_FILE)
            with cache_read_scope(None):
                full = load_cache()
            after = quant_cache_store.identity(CACHE_FILE)
            if before == after:
                break
            _mem_cache["data"] = None
            _mem_cache["ts"] = 0
        else:
            raise RuntimeError("旧缓存读取期间变化，拒绝生成错误身份")
        data = {"_version": CACHE_VERSION,
                "_entry_versions": {code: full.versions[code]
                                    for code in selected
                                    if code not in {"_version", "_entry_versions"}
                                    and code in full.versions}}
        data.update({code: full[code] for code in selected
                     if code not in {"_version", "_entry_versions"} and code in full})
        view = CacheSnapshot(data)
        view.scope_codes = selected
        view.file_identities = {code: (after, None) for code in selected}
        return view


@contextmanager
def guard_cache_identities(expected):
    """持有缓存写锁直到调用方完成写入；未取得身份的基金不能通过核对。"""
    with state_file_lock(CACHE_FILE):
        current = cache_entry_file_identities(expected)
        yield all(expected[code] == stamp for code, stamp in current)


@contextmanager
def guard_current_view(snapshot):
    """在缓存写锁内核对整份视图。旧单文件布局按整个文件的身份核对。"""
    if not isinstance(snapshot, CacheSnapshot) or snapshot.scope_codes is None:
        yield False
        return
    expected = {code: snapshot.file_identities.get(code) for code in snapshot.scope_codes}
    with guard_cache_identities(expected) as current:
        yield current


def view_is_current(snapshot):
    """不复制 entry，核对选中代码的版本墓碑和完整文件身份。"""
    try:
        with CACHE_LOCK, guard_current_view(snapshot) as current:
            return current
    except (OSError, ValueError, RuntimeError):
        return False


# 一页之内不能混拼的「官净事实」：官方净值块与跟踪策略。估值槽、误差表、盘中快照、汇率回补等
# 写入只代表行情 / 学习推进，不构成另一轮官净事实。
_OFFICIAL_FACT_FIELDS = ("actual", "strategy")


def view_official_facts_current(snapshot):
    """v1.12.22:分片身份全同即当前;有分片被改写时只重读这些分片,官净事实(`actual` / `strategy`)
    都没变仍算当前。

    交易时段别的账户每轮 monitor 都会写回共有基金的分片(估值槽、误差表等),按完整文件身份比对
    会让长构建(admin 全量)几乎每轮作废、永远发布不了。墓碑变化、分片消失、无基线或读取失败一律
    按已变化处理;旧单文件布局无法按 entry 区分,仍按完整身份比对。"""
    if not isinstance(snapshot, CacheSnapshot) or snapshot.scope_codes is None:
        return False
    try:
        with CACHE_LOCK, state_file_lock(CACHE_FILE):
            if not _sharded_cache_layout():
                stamp = quant_cache_store.identity(CACHE_FILE)
                return all(snapshot.file_identities.get(code) == (stamp, None)
                           for code in snapshot.scope_codes)
            manifest = quant_cache_store.read_manifest(CACHE_FILE, CACHE_VERSION)
            changed = []
            for code in snapshot.scope_codes:
                if code in {"_version", "_entry_versions"}:
                    continue
                previous = snapshot.file_identities.get(code)
                stamp = quant_cache_store.identity(quant_cache_store.entry_path(CACHE_FILE, code))
                current = (stamp, manifest["tombstones"].get(code, 0))
                if previous == current:
                    continue
                if previous is None or previous[0] is None or stamp is None or previous[1] != current[1]:
                    return False
                changed.append(code)
        if not changed:
            return True
        # 只读被改写的分片做正文比对，放在全局缓存锁外：逐文件读取自带前后身份核对，读取期间
        # 持续变化会抛错并按已变化处理，不让全量基金的正文解析占住进程级缓存锁。
        fresh = quant_cache_store.load(CACHE_FILE, CACHE_VERSION, tuple(changed))
        for code in changed:
            before, after = snapshot.get(code), fresh.get(code)
            if not isinstance(before, dict) or not isinstance(after, dict):
                return False
            # v1.12.23:按落盘口径比较 —— monitor 本轮写进内存的官净金额是 Decimal(`get_actual_nav`
            # 用 D() 产出 nav / ljjz / base_nav / prev_ljjz),读回分片是定点字符串;直接 `!=` 会把同值判成
            # 变化，别的账户一写回共有分片就整页作废(10-13 v1.12.22 发布后 admin 仍间歇作废)。
            # 无法序列化按已变化处理。
            if not all(same_persisted(before.get(field), after.get(field))
                       for field in _OFFICIAL_FACT_FIELDS):
                return False
        return True
    except (OSError, ValueError, RuntimeError):
        return False


def load_cache_readonly_view(codes):
    """指定代码只读视图；嵌套值由调用方保持只读。"""
    if _sharded_cache_layout():
        with CACHE_LOCK, state_file_lock(CACHE_FILE):
            if not _sharded_cache_layout():
                return load_cache_readonly_view(codes)
            return MappingProxyType(quant_cache_store.load(CACHE_FILE, CACHE_VERSION, codes))
    return MappingProxyType(load_cache_view(codes))


def load_cache_raw_view(codes):
    """指定代码的只读**原样**视图(v1.15.6):盘上写着什么就返回什么,不按有效期剔除字段(过期的官方净值等照样在)。

    只给「核对盘上写了什么」的只读方用(官净流影子对账)。估值、页面等要「当前仍有效的值」的读取照旧走
    `load_cache_readonly_view` / `load_cache_view`,不要换成这个。嵌套值由调用方保持只读。"""
    if isinstance(codes, str):
        raise TypeError("codes 应为代码集合")
    selected = tuple(dict.fromkeys(str(code) for code in codes))
    if _sharded_cache_layout():
        with CACHE_LOCK, state_file_lock(CACHE_FILE):
            if not _sharded_cache_layout():
                return load_cache_raw_view(selected)
            return MappingProxyType(quant_cache_store.load(
                CACHE_FILE, CACHE_VERSION, selected, clean_expired=False,
            ))
    with CACHE_LOCK, state_file_lock(CACHE_FILE):
        if _sharded_cache_layout():
            return load_cache_raw_view(selected)
        # 旧单文件布局(正式服务启动前已被 require_quant_cache_layout_v6 拦下,只剩未迁移的开发 / 测试环境):直接解析
        # 文件,不清理、不从备份恢复、不删除;空文件与版本不符按空表(与 load_cache 同口径),读不了就抛给调用方。
        with CACHE_FILE.open("r", encoding="utf-8") as f:
            content = f.read()
        data = json.loads(content) if content.strip() else {}
        if not isinstance(data, dict) or data.get("_version") != CACHE_VERSION:
            data = {}
        return MappingProxyType({
            "_version": CACHE_VERSION,
            **{code: data[code] for code in selected
               if code not in {"_version", "_entry_versions"} and code in data},
        })


def _legacy_snapshot(data):
    """旧单文件的全表视图也绑定锁内文件身份，结算前才能识别跨进程替换。"""
    view = CacheSnapshot(data)
    stamp = quant_cache_store.identity(CACHE_FILE)
    view.file_identities = {code: (stamp, None) for code in data if code not in {"_version", "_entry_versions"}}
    return view


def load_cache():
    scoped_codes = _CACHE_READ_SCOPE.get()
    if scoped_codes is not None:
        return load_cache_view(scoped_codes)
    if _sharded_cache_layout():
        with CACHE_LOCK, state_file_lock(CACHE_FILE):
            if not _sharded_cache_layout():
                return load_cache()
            identities = {}
            view = CacheSnapshot(quant_cache_store.load(
                CACHE_FILE, CACHE_VERSION, identities=identities,
            ))
            view.file_identities = identities
            return view
    now = time.time()
    with CACHE_LOCK, state_file_lock(CACHE_FILE):
        if _sharded_cache_layout():
            return load_cache()
        if (_mem_cache["data"] is not None and now - _mem_cache["ts"] < _MEM_CACHE_TTL
                and _mem_cache.get("stamp") == _cache_file_stamp()):
            return _legacy_snapshot(_mem_cache["data"])
        if CACHE_FILE.exists():
            try:
                with CACHE_FILE.open("r", encoding="utf-8") as f:
                    content = f.read()
                    if not content.strip():
                        return CacheSnapshot()
                    cache = json.loads(content)
                    result = clean_expired_cache(cache)
                    _mem_cache["data"] = result
                    _mem_cache["ts"] = now
                    _mem_cache["stamp"] = _cache_file_stamp()
                    return _legacy_snapshot(result)
            except json.JSONDecodeError as e:
                # 缓存损坏:v1.8.11 起 save_cache 维护 .bak/.bak.1 滚动备份(每 ~20h 一轮),
                # 先按 .bak → .bak.1 恢复;全不可用才退回删除重建(误差历史丢失,重攒)。
                logger.warning("缓存文件损坏: %s,尝试从滚动备份恢复", e)
                recovered = _recover_cache_from_backup()
                if recovered is not None:
                    result = clean_expired_cache(recovered)
                    _mem_cache["data"] = result
                    _mem_cache["ts"] = now
                    _mem_cache["stamp"] = _cache_file_stamp()
                    return _legacy_snapshot(result)
                logger.warning("无可用 cache 备份,删除损坏文件并重建")
                try:
                    CACHE_FILE.unlink()
                except OSError as remove_err:
                    logger.warning("删除损坏缓存文件失败: %s", remove_err)
                return CacheSnapshot()
            except Exception as e:
                logger.warning("缓存加载异常: %s", e)
                return CacheSnapshot()
        return CacheSnapshot()


def load_auth_config(file_path, default=None):
    return load_json_file(file_path, default or {})


def save_auth_config(file_path, data):
    # 所有账号写入口统一推进版本；删除保留版本墓碑，重建同名账号也不能复用旧会话。
    with state_file_lock(file_path):
        previous = load_json_file(file_path, {})
        old_users = previous.get("users", {}) if isinstance(previous, dict) else {}
        new_users = data.get("users", {})
        versions = dict(previous.get("_auth_versions", {})) if isinstance(previous, dict) else {}
        for user in set(old_users) | set(new_users):
            if old_users.get(user) != new_users.get(user):
                versions[user] = versions.get(user, -1 if user not in old_users else 0) + 1
        payload = dict(data)
        payload["_auth_versions"] = versions
        # v1.15.3(11-10 审查 P2):临时文件在写第一个字节之前就收紧到 0600(原先先按默认权限写完、
        # 替换之后才 chmod,中间有一段时间密码哈希可被本机其他用户读到)。
        save_json_file(file_path, payload, mode=0o600)
    # v1.6.16(deep-audit):.fc_auth.json 存 bcrypt 密码哈希,默认 umask 022 下落盘 0644 世界可读。
    # 收紧到 0600;上面已在写入前收紧,这里兜底旧文件。
    chmod_best_effort(file_path, 0o600)


_STATE_FILE_LOCKS = {}
_STATE_FILE_LOCKS_GUARD = RLock()


def state_file_lock(file_path):
    """为动态状态文件提供稳定的线程与跨进程事务锁。"""
    path = Path(file_path).resolve()
    with _STATE_FILE_LOCKS_GUARD:
        key = str(path)
        if key not in _STATE_FILE_LOCKS:
            path.parent.mkdir(parents=True, exist_ok=True)
            _STATE_FILE_LOCKS[key] = _InterProcessRLock(
                path.with_name(path.name + ".lock"), strict=True,
            )
        return _STATE_FILE_LOCKS[key]


def load_cache_readonly():
    """只读路径专用:命中内存缓存时返回 MappingProxyType 包装,跳过 deepcopy 开销。

    与 load_cache() 区别:
      - load_cache 每次返回 deepcopy,可安全 mutate(prefetch / save 路径必须用)
      - load_cache_readonly 返回顶层只读视图,共享内部嵌套 dict;调用方禁止 mutate
    冷启动或文件变化时包装本次 load_cache 的结果，加载失败也不会回读旧内存。
    """
    scoped_codes = _CACHE_READ_SCOPE.get()
    if scoped_codes is not None:
        return load_cache_readonly_view(scoped_codes)
    if _sharded_cache_layout():
        with CACHE_LOCK, state_file_lock(CACHE_FILE):
            if not _sharded_cache_layout():
                return load_cache_readonly()
            return MappingProxyType(quant_cache_store.load(CACHE_FILE, CACHE_VERSION))
    now = time.time()
    with CACHE_LOCK, state_file_lock(CACHE_FILE):
        if _sharded_cache_layout():
            return load_cache_readonly()
        if (_mem_cache["data"] is not None and now - _mem_cache["ts"] < _MEM_CACHE_TTL
                and _mem_cache.get("stamp") == _cache_file_stamp()):
            return MappingProxyType(_mem_cache["data"])
    # 缺失、空文件或恢复失败时 load_cache 返回空视图但可能保留旧内存。
    # 直接使用本次加载结果，避免把已经失效的旧 entry 再交给只读消费者。
    return MappingProxyType(load_cache())


def save_cache(data):
    """版本化视图按 entry CAS 提交；显式字典写者仍保留顶层替换语义。"""
    if _sharded_cache_layout():
        try:
            prepared = quant_cache_store.prepare_save(data, CacheSnapshot, encode=_encode_quant_json)
        except Exception as exc:
            logger.error("缓存分片准备失败: %s", exc, exc_info=True)
            if isinstance(data, CacheSnapshot):
                data.commit_failed = True
            return None
        lock_started = time.perf_counter()
        with CACHE_LOCK, state_file_lock(CACHE_FILE):
            stage_timing.record_stage("qcache_lock_wait", (time.perf_counter() - lock_started) * 1000)
            if not _sharded_cache_layout():
                return save_cache(data)
            try:
                with stage_timing.stage("qcache_lock_hold", cpu_name="qcache_lock_cpu"):
                    conflicts = quant_cache_store.save(
                        CACHE_FILE, CACHE_VERSION, data, CacheSnapshot,
                        _save_quant_json_file, state_file_lock, prepared=prepared,
                    )
                return conflicts
            except Exception as exc:
                logger.error("缓存分片写入失败: %s", exc, exc_info=True)
                if isinstance(data, CacheSnapshot):
                    data.commit_failed = True
                return None
    with CACHE_LOCK, state_file_lock(CACHE_FILE):
        if _sharded_cache_layout():
            return save_cache(data)
        try:
            disk_existing = {}
            if CACHE_FILE.exists():
                try:
                    with CACHE_FILE.open("r", encoding="utf-8") as f:
                        content = f.read()
                        if content.strip():
                            disk_existing = json.loads(content)
                except json.JSONDecodeError as e:
                    logger.warning("缓存 JSON 损坏，将重建: %s", e)
                    disk_existing = {}
                except OSError as e:
                    # 未读到权威基线时不能把文件当空表覆盖，保留现有数据并拒绝提交。
                    raise OSError("缓存权威基线读取失败") from e
            # v1.8.11:盘上文件刚解析成功且有真实 entry 时按节流轮换滚动备份。
            # 解析失败(existing={})不轮换 —— 损坏文件不进备份链,保住 .bak 供 load_cache 恢复。
            if isinstance(disk_existing, dict) and disk_existing \
                    and any(not k.startswith("_") for k in disk_existing):
                _maybe_rotate_cache_backup()
            # 版本升级是 schema 边界，不是普通增量写。旧实现把 load_cache 清成仅含
            # 新 _version 的内存态后，又在这里重读旧文件做顶层 merge，于是旧 entry
            # 被原样复活并贴上新版本号。只要磁盘确有内容且版本不匹配，就从空表提交；
            # 同版本仍保留既有 merge 语义，避免多用户写不同 code 时互相覆盖。
            replace_all = bool(disk_existing) and (
                not isinstance(disk_existing, dict)
                or disk_existing.get("_version") != CACHE_VERSION
            )
            if replace_all:
                logger.warning("缓存磁盘版本不匹配(%s)，本次保存按整体替换提交",
                               disk_existing.get("_version", "无")
                               if isinstance(disk_existing, dict) else "根类型异常")
            existing = {} if replace_all or not isinstance(disk_existing, dict) else disk_existing
            versions = dict(existing.get("_entry_versions", {}))
            accepted, conflicts = set(), set()
            for key, value in data.items():
                if key in ("_entry_versions", "_version"):
                    continue
                if isinstance(data, CacheSnapshot):
                    if key in data.baseline and same_persisted(value, data.baseline[key]):
                        continue
                    if data.versions.get(key, 0) != versions.get(key, 0):
                        conflicts.add(key)
                        if key not in existing:
                            data.deleted_conflicts.add(key)
                        continue
                if key.startswith("_"):
                    existing[key] = value
                elif isinstance(value, dict):
                    # 整 entry 真替换:dict(value) 新建副本,既让 load_cache_readonly 持有的
                    # MappingProxyType 不会看到子 dict 的半更新状态(actual 已换、actual_ts 未换),
                    # 也让 cache_schema.invalidate_dependents 在内存里 pop 掉的字段真正落盘消失。
                    # 旧实现 {**existing[key], **value} 是浅 merge,会把 existing 独有键(如已被
                    # 失效的 actual / deviation)合回来,导致级联失效不生效。
                    # 版本化视图只提交相对基线变化的完整 entry；陈旧版本已在上方拒绝。
                    existing[key] = copy.deepcopy(value)
                else:
                    existing[key] = value
                versions[key] = versions.get(key, 0) + 1
                accepted.add(key)
            existing["_version"] = CACHE_VERSION
            existing["_entry_versions"] = versions
            save_json_file(CACHE_FILE, existing)
            # CAS 跳过未修改 entry 后，磁盘仍可能含加载时已过期的字段。
            # 合并结果进入读缓存前再次清理，避免重新暴露过期 actual/deviation。
            _mem_cache["data"] = clean_expired_cache(copy.deepcopy(existing))
            _mem_cache["ts"] = time.time()
            _mem_cache["stamp"] = _cache_file_stamp()
            if isinstance(data, CacheSnapshot):
                # 冲突 entry 保持原基线，后续保存仍拒绝；下一轮重新读取后再计算。
                for key in accepted:
                    data.baseline[key] = copy.deepcopy(data[key])
                    data.versions[key] = versions[key]
                data.conflicts.update(conflicts)
                if data.scope_codes is not None:
                    data.file_identities = {
                        code: cache_entry_file_identity(code) for code in data.scope_codes
                    }
            return conflicts
        except Exception as e:
            # 写失败保留原内存并标记视图；monitor 返回临时结果，停止写用户快照与旁路账本。
            # 存储层不直接抛错，调用方通过 commit_failed 判断是否成功。
            logger.error("缓存写入失败,内存缓存保持旧值: %s", e, exc_info=True)
            if isinstance(data, CacheSnapshot):
                data.commit_failed = True


def prune_cache_entries(codes) -> set[str]:
    """精确删除全局 cache 里指定的顶层 code entry,删后整表原子写回磁盘。

    **为什么不能用 save_cache 实现**:save_cache 是顶层 **merge** 语义 —— 传入的 cache 里
    不存在的顶层 entry,磁盘上那份原样保留(tests/test_save_cache.py::
    test_underscore_keys_replaced 已锁死「原 001 entry 仍在(只 merge 了 002)」)。
    所以 ``cache = load_cache(); cache.pop(code); save_cache(cache)`` 是**空操作**,删不掉
    任何 entry。删除只能走「读盘上现状 → 删点名的 → 整表原子写回」这条独立路径。

    语义:
      - 只删传入的 code,不做任何顺带清理(字段级过期清理仍归 clean_expired_cache);
      - ``_`` 前缀顶层键(_version 等)与未点名的 entry 原样保留;
      - 传入不存在 / 已删的 code 不报错;返回值 = 本次**实际**删掉的 code 集合;
      - 全程持 CACHE_LOCK(与既有 load→mutate→save 事务同一把锁),落盘复用
        save_json_file 的 tmp + fsync + rename 原子路径;
      - 删成功后清空 _mem_cache,强制下次 load_cache 重新读盘(否则 2s 内存窗口里
        还会读到已删 entry)。

    抛 ValueError:cache 文件 JSON 损坏 / 顶层非 dict。维护删除**不**在损坏文件上走
    「重建」路径(那等于清空全表),留给人工按 .bak / .bak.1 恢复后再跑。

    维护清理仍建议停服执行；删除推进 entry 版本墓碑，在途版本化快照无法复活它。
    """
    if isinstance(codes, str):
        raise TypeError("codes 应为 code 的可迭代集合,不是单个字符串")
    wanted = {str(c) for c in (codes or ())
              if str(c) and str(c) not in {"_version", "_entry_versions"}}
    if not wanted:
        return set()
    if _sharded_cache_layout():
        with CACHE_LOCK, state_file_lock(CACHE_FILE):
            if not _sharded_cache_layout():
                return prune_cache_entries(wanted)
            return quant_cache_store.prune(
                CACHE_FILE, CACHE_VERSION, wanted, _save_quant_json_file, state_file_lock,
            )
    with CACHE_LOCK, state_file_lock(CACHE_FILE):
        if _sharded_cache_layout():
            return prune_cache_entries(wanted)
        # 旧单文件布局仍把全部下划线键视为元数据。
        wanted = {code for code in wanted if not code.startswith("_")}
        if not wanted:
            return set()
        path = Path(CACHE_FILE)
        if not path.exists():
            return set()
        try:
            with path.open("r", encoding="utf-8") as f:
                content = f.read()
        except OSError as e:
            raise ValueError(f"cache 读取失败({path}): {e}") from e
        if not content.strip():
            return set()
        try:
            existing = json.loads(content)
        except json.JSONDecodeError as e:
            raise ValueError(f"cache JSON 损坏({path}),不在损坏文件上执行删除: {e}") from e
        if not isinstance(existing, dict):
            raise ValueError(f"cache 顶层不是 dict({path}),不执行删除")
        removed = {code for code in wanted if code in existing}
        if not removed:
            return set()
        for code in removed:
            existing.pop(code, None)
        versions = existing.setdefault("_entry_versions", {})
        for code in removed:
            versions[code] = versions.get(code, 0) + 1
        save_json_file(path, existing)
        _mem_cache["data"] = None
        _mem_cache["ts"] = 0
        logger.info("cache 已精确删除 %d 个顶层 entry: %s", len(removed), ",".join(sorted(removed)))
        return removed
