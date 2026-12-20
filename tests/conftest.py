"""pytest 配置:项目根加进 sys.path + **真实 data/ 保护**。

不依赖 pytest-django / pytest-pythonpath 等额外插件,纯标准 pytest 即可。

## 真实 data/ 保护(v1.9.23 R7 → R8 → R9 三轮演进,记账在此)

测试自己不能是破坏性的。R7 实测出的坑:一条契约测试用 `store=None` 调
`update_fund_entry`,而 `store=None` 走 **legacy 全局 funds.json** = 真实
`data/funds.json`。本机恰好没有那只基金 → 404 提前返回 → 测试"通过"了;
换台机器上若真有,它会**直接改写用户的真实持仓**。

  R7  只有整轮结束的哈希对账 —— 拦不住也救不回。
  R8  加了写入口拦截,钩 `_atomic_write_json` 与 `snapshot_service._save_history`。
  R9  codex 指出那还是**枚举写函数**,必然漏,而且拦得太晚:
        `save_funds_at` 先轮转 `.bak` / `.bak.1` **再**调被钩的 JSON 写原语
        → 即使 funds.json 哈希没变,备份链已经被改掉;
      另有一票路径根本绕过两只 hook:`auth` 直接 open/replace/unlink、
      `ops_service` restore 的 write_bytes、`migrate_multi_user` 的 rename、
      `audit` **import 期**就建 RotatingFileHandler 打开真实审计日志
      (那发生在任何 fixture 之前,连事后基线都晚了)。

★ R9 的解法不是继续列写函数,而是**把可写运行时根整个挪走**:
  `pytest_configure`(在**收集之前**跑)把纯路径模块与 `core.config.DATA_DIR` 都指到一个进程级
  临时目录。所有可写路径都已收敛成「从 DATA_DIR 派生」(R9 顺手把 auth / audit /
  snapshot 三处各自算 `__file__ / "data"` 的重复根定义也收了),所以改一处即可。
  常量在 import 期求值 —— 而 import 发生在收集期,晚于 `pytest_configure`,时序成立。

  写入口拦截与事后审计**保留**为纵深防御:根被挪走后它们本该永不触发,一旦触发
  就说明有人硬编码了绝对路径,那正是要当场知道的事。
"""
import hashlib
import sys
import tempfile
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

REAL_DATA_DIR = (PROJECT_ROOT / "data").resolve()
# pytest_configure 里建、进程退出时清理;模块级持有句柄防被 GC 提前删掉。
_TMP_DATA_ROOT: "tempfile.TemporaryDirectory | None" = None


def _redirect_data_root() -> Path:
    """把 `core.config` 的可写根指到临时目录。

    先设 runtime_paths.DATA_DIR，再重定向 core.config 的三个路径常量和 FUNDS_LOCK。
    其余可写路径要么在 import 期从 DATA_DIR 派生(`nav_confirm_log` / `anchor_resolver` /
    `auth` / `audit` / `snapshot_service` / `promote_shadow_anchors`),要么每次调用现算
    (`user_store` / `anchor_overrides` / `migrate_multi_user` / `page_routes` readyz)。
    **不要**在这里逐个再钉一遍 —— 那又变回枚举。
    """
    global _TMP_DATA_ROOT
    _TMP_DATA_ROOT = tempfile.TemporaryDirectory(prefix="fc-test-data-")
    root = Path(_TMP_DATA_ROOT.name)

    from core import runtime_paths
    runtime_paths.DATA_DIR = root  # 离线账本工具也走临时根，且无需加载运行时配置。
    from core import config
    config.DATA_DIR = root
    config.CACHE_FILE = root / "quant_engine_cache.json"
    config.FUNDS_FILE = root / "funds.json"
    # 如 config 早于重定向导入，FUNDS_LOCK 可能已经用真实路径
    # 构造好了(`_InterProcessRLock` 惰性开文件:每次取锁 open(self._lock_path, "a+b"),
    # 会**创建/清空**真实 `data/funds.json.lock`,还可能与本机正跑着的服务争锁)。
    # 只改三个路径常量不重建锁,「全部可写路径落 tmp」就不成立 —— 而事后审计恰好
    # 排除 .lock 后缀(它是运行时噪声),这条漏网靠审计根本看不见。锁对象消费方全部
    # 动态取 `config.FUNDS_LOCK`(已 grep 核过,无按值导入),替换即全局生效。
    config.FUNDS_LOCK = config._InterProcessRLock(
        config.FUNDS_FILE.with_name(config.FUNDS_FILE.name + ".lock"))
    return root


def pytest_configure(config):     # noqa: ARG001 — pytest 钩子签名固定
    """★ 必须是 `pytest_configure`,不能是 fixture:`web.audit` 在 **import 期**就打开
    审计日志文件,而 import 发生在收集期 —— 任何 fixture(哪怕 session 级 autouse)
    都晚于它。"""
    _redirect_data_root()
    _maybe_inject_synthetic_cn_overlay()


# tests/test_cn_calendar_overlay.py 以子进程跑一批日历相关测试文件时设置:收集前给上游覆盖年份的
# 次年注入一份结构合法的合成覆盖层,证明这些用例不依赖「次年未覆盖」—— 将来真实填数不必再改测试。
CN_OVERLAY_SYNTHETIC_ENV = "FC_TEST_CN_OVERLAY_SYNTHETIC"


def _maybe_inject_synthetic_cn_overlay() -> None:
    import os

    if os.environ.get(CN_OVERLAY_SYNTHETIC_ENV) != "1":
        return
    from tests.cn_overlay_samples import install_synthetic_next_year_overlay

    install_synthetic_next_year_overlay()


# ── 纵深防御 ①:写入口拦截 ──────────────────────────────────────────────────
# 根挪走之后这两只 hook 本该永不触发。留着是因为「硬编码绝对路径」这种回归
# 静默起来最难查 —— 让它当场炸,比事后对哈希强。
_REAL_WRITE_ERR = (
    "★ 测试试图写真实数据目录: {}\n"
    "  data 根已在 pytest_configure 里整个重定向到临时目录,还能打到真实路径,\n"
    "  说明这条链上有**硬编码的绝对路径**(没走 core.config.DATA_DIR 派生)。"
)


def _assert_not_real_data(path) -> None:
    try:
        resolved = Path(path).resolve()
    except OSError:                     # 路径本身有问题,交给原写入逻辑去报
        return
    if resolved == REAL_DATA_DIR or REAL_DATA_DIR in resolved.parents:
        raise AssertionError(_REAL_WRITE_ERR.format(resolved))


@pytest.fixture(scope="session", autouse=True)
def _block_writes_to_real_data_dir():
    """钩住「会动磁盘」的入口。

    `save_funds_at` 必须单独钩:它**先轮转 `.bak` / `.bak.1` 再**调 JSON 写原语
    (`core/config.py` 里 backup 段在 `save_json_file` 之前),只钩写原语的话,
    备份链已经被改坏了才抛 —— R9 codex 点名的正是这个时序。
    """
    from core import config
    from web.services import snapshot_service

    from core.valuation import ledger_v3

    # 两种账本布局都会在写入前经过布局锁，锁本身也会创建文件。
    real_layout_guard = ledger_v3.layout_guard

    def guarded_layout(path):
        _assert_not_real_data(path)
        return real_layout_guard(path)

    real_atomic = config._atomic_write_json
    real_text_writer = config.atomic_text_writer
    real_save_history = snapshot_service._save_history
    real_save_funds_at = config.save_funds_at

    def guarded_atomic(file_path, data, *, mode=None):
        _assert_not_real_data(file_path)
        if mode is None:
            return real_atomic(file_path, data)
        return real_atomic(file_path, data, mode=mode)

    def guarded_text_writer(file_path, *, mode=None):
        _assert_not_real_data(file_path)
        return real_text_writer(file_path, mode=mode)

    def guarded_save_history(history, store=None):
        _assert_not_real_data(snapshot_service._history_file(store))
        return real_save_history(history, store=store)

    def guarded_save_funds_at(funds_file, fl):
        _assert_not_real_data(funds_file)      # 在备份轮转**之前**
        return real_save_funds_at(funds_file, fl)

    ledger_v3.layout_guard = guarded_layout
    config._atomic_write_json = guarded_atomic
    config.atomic_text_writer = guarded_text_writer
    config.save_funds_at = guarded_save_funds_at
    snapshot_service._save_history = guarded_save_history
    try:
        yield
    finally:
        ledger_v3.layout_guard = real_layout_guard
        config._atomic_write_json = real_atomic
        config.atomic_text_writer = real_text_writer
        config.save_funds_at = real_save_funds_at
        snapshot_service._save_history = real_save_history


# ── 纵深防御 ②:事后审计 ────────────────────────────────────────────────────
# 覆盖上面两道都拦不住的写法(子进程、直接 open 绝对路径)。**是审计不是防护**:
# 发现时数据已经变了;而且本机同时跑着服务的话,它的合法写入也会被记成"变了"。
_AUDITED_TREES = ("data",)
# data/ 下会**合法**变动、且与测试无关的运行时噪声(本机跑着服务时一直在写)。
# 备份链(.bak / .bak.1)故意**不**排除 —— R9 点名的正是「funds.json 哈希没变但
# 备份已被改掉」,那是必须看得见的一类损坏。
# `.lock` 是 `_InterProcessRLock` 每次取锁都会 touch 的零字节文件,不是数据。
# (实测:关掉根重定向做变异验证那一轮,它在真实 data/ 下被创建了 —— 说明重定向
#  确实在挡真东西;但它本身无害,收进审计只会制造假阳性。)
_AUDIT_IGNORE_SUFFIXES = (".log", ".pid", ".tmp", ".lock")
_AUDIT_IGNORE_DIRS = ("data/.fc_sessions",)


def _audited(p: Path) -> bool:
    rel = p.relative_to(PROJECT_ROOT).as_posix()
    if p.suffix in _AUDIT_IGNORE_SUFFIXES:
        return False
    return not any(rel.startswith(d + "/") or rel == d for d in _AUDIT_IGNORE_DIRS)


def _fingerprint():
    out = {}
    for rel in _AUDITED_TREES:
        root = PROJECT_ROOT / rel
        if not root.exists():
            out[rel] = None
            continue
        for p in sorted(root.rglob("*")):
            if not p.is_file() or not _audited(p):
                continue
            key = p.relative_to(PROJECT_ROOT).as_posix()
            try:
                out[key] = hashlib.sha256(p.read_bytes()).hexdigest()
            except OSError:
                out[key] = "<unreadable>"
    return out


@pytest.fixture(scope="session", autouse=True)
def _real_data_dir_stays_untouched(_block_writes_to_real_data_dir):
    before = _fingerprint()
    yield
    after = _fingerprint()
    changed = sorted(set(before) ^ set(after)) + \
        sorted(k for k in set(before) & set(after) if before[k] != after[k])
    assert not changed, (
        f"★ 事后审计:真实数据文件在本轮测试期间发生变化: {changed}\n"
        "  若本机同时有服务在跑,可能是它的合法写入;否则一定有用例绕过了前两道防线。"
    )


# ── 纵深防御 ③:测试不访问外网 ────────────────────────────────────────────────
# 部分用例走到真实抓数路径(净值历史 / 行情等)却没有 mock:网络通时偶尔秒回，网络慢时
# 等 8 s 读超时再按 Retry 退避重试，单个用例 8～34 s,后端全量耗时在 211～397 s 间漂移
# (2026-10-11 实测);断网(unshare -n)跑全量照样 6430 passed,说明这些用例本就走兜底分支。
# 在 requests 的发送层拒绝非回环地址：未 mock 的请求立即抛 ConnectionError,不进 urllib3
# 的重试与退避，结果确定、耗时稳定。回环地址(本地起的测试服务)照常放行。
# 范围只是 pytest 进程(含其 fork 出的子进程)内经 requests HTTPAdapter.send 发出的请求：用例
# 自己 mock 的 Session.get 不经过这里；继承 HTTPAdapter 并委托 super().send 的适配器同样被拦；
# sys.executable 起的子进程脚本、urllib、httpx 不在拦截范围(现有这类用例均不触网或已 mock)。
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


@pytest.fixture(scope="session", autouse=True)
def _no_real_network():
    import requests
    from urllib.parse import urlsplit

    real_send = requests.adapters.HTTPAdapter.send

    def guarded_send(self, request, *args, **kwargs):
        host = urlsplit(request.url).hostname or ""
        if host in _LOOPBACK_HOSTS:
            return real_send(self, request, *args, **kwargs)
        raise requests.exceptions.ConnectionError(f"测试禁止访问外网:{host}", request=request)

    requests.adapters.HTTPAdapter.send = guarded_send
    try:
        yield
    finally:
        requests.adapters.HTTPAdapter.send = real_send


@pytest.fixture
def cn_calendar_coverage_2026(monkeypatch):
    """中国交易日历固定覆盖到 2026:上游 2027 起抛 NotImplementedError,覆盖层同时置空。

    只 monkeypatch 上游不够:core/cn_calendar_overlay 填入 2027 后会把「2027 未覆盖」的未知态
    用例绕过去。不随依赖升级或覆盖层填数改变未知态语义。"""
    import chinese_calendar
    from core import cn_calendar_overlay

    real_workday = chinese_calendar.is_workday

    def covered_workday(day):
        if day.year > 2026:
            raise NotImplementedError("测试固定中国日历覆盖到 2026")
        return real_workday(day)

    monkeypatch.setattr(chinese_calendar, "is_workday", covered_workday)
    monkeypatch.setattr(cn_calendar_overlay, "OVERLAY_YEARS", {})


@pytest.fixture
def overseas_calendar_coverage_2026(cn_calendar_coverage_2026, monkeypatch):
    """累计契约用例固定中国覆盖到 2026、NYSE 到 2027,不随依赖升级改变未知态夹具。"""
    from core.valuation import session_schedule

    monkeypatch.setattr(session_schedule, "_US_FULL_CLOSE", {
        year: days for year, days in session_schedule._US_FULL_CLOSE.items() if year <= 2027
    })
