import atexit
import calendar
import logging
import os
import re
import time
from collections import OrderedDict
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, as_completed, wait
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from threading import Lock, local
from typing import TYPE_CHECKING

import requests
from requests.adapters import HTTPAdapter

from core import hk_mutual
from core.benchmark_catalog import (
    csi_price_code_from_qt,
    is_valid_csi_index_code,
    known_csi_total_return_index,
    select_csi_total_return_index,
)
from core.config import HEADERS, SESSION, is_domestic_qt
from core.safe_num import safe_finite
from core.timeutil import today_bjt

if TYPE_CHECKING:
    import pandas as pd

logger = logging.getLogger(__name__)


class LRUCache:
    """线程安全 LRU 缓存，超过 maxsize 自动淘汰最旧条目"""

    def __init__(self, maxsize=128):
        self._d = OrderedDict()
        self._maxsize = maxsize
        self._lock = Lock()

    def __contains__(self, key):
        with self._lock:
            if key in self._d:
                self._d.move_to_end(key)
                return True
            return False

    def __getitem__(self, key):
        with self._lock:
            value = self._d[key]
            self._d.move_to_end(key)
            return value

    def __setitem__(self, key, value):
        with self._lock:
            if key in self._d:
                self._d.move_to_end(key)
            self._d[key] = value
            if len(self._d) > self._maxsize:
                self._d.popitem(last=False)

    def __delitem__(self, key):
        with self._lock:
            del self._d[key]

    def discard(self, key) -> bool:
        """删除 key,不存在不抛(v1.13.0 阶段 A:官净日期守卫逐出旧缓存项用);返回是否确有删除。单次持锁,无「先 in 再 del」竞态。"""
        with self._lock:
            if key in self._d:
                del self._d[key]
                return True
            return False

    def get(self, key, default=None):
        with self._lock:
            if key in self._d:
                self._d.move_to_end(key)
                return self._d[key]
            return default


# v1.12.17 #18:按基金代码的进程内缓存(官净 / 盘中估值)全实例共用,上限须盖住全部账户
# 去重后的基金数。原 200 低于实例 436 只:admin 一轮按固定顺序过 406 只时前面的被后面的挤掉,
# 下一轮全部重抓。条目都是小 dict,按此上限内存只占几 MB;实例基金数逼近上限时再调大。
FUND_CODE_CACHE_SIZE = 2048


# I/O 密集型主线程池；承载 qt / 天天基金 / 东财，避免大持仓 + 多面板同时刷新
# 打爆对方风控。默认 8，
# 可用环境变量 FC_FETCH_WORKERS 覆盖。
def _resolve_fetch_workers() -> int:
    default = 8
    raw = os.environ.get("FC_FETCH_WORKERS")
    if not raw:
        return default
    try:
        n = int(raw)
    except ValueError:
        logger.warning("FC_FETCH_WORKERS=%r 非法，使用默认值 %d", raw, default)
        return default
    if n < 1 or n > 32:
        logger.warning("FC_FETCH_WORKERS=%d 超出合理范围 [1,32]，使用默认值 %d", n, default)
        return default
    return n


_FETCH_WORKERS = _resolve_fetch_workers()
# 共享池工位标记：池内任务若再向本池提交并等待结果，工位被这些等待者占满时内层任务永远
# 排不上(FC_FETCH_WORKERS=1 时一个外层任务就够)，整轮取数卡死且没有超时。扇出点
# (get_prices / get_nav_full)据此在池内就地顺序执行，不再向同池嵌套提交。
_FETCH_WORKER_STATE = local()


def _mark_global_fetch_worker() -> None:
    _FETCH_WORKER_STATE.global_fetch = True


def in_global_fetch_worker() -> bool:
    """当前线程是否共享抓取池的工位；是则不得再向该池提交任务并等待结果。"""
    return getattr(_FETCH_WORKER_STATE, "global_fetch", False) is True


def new_global_fetch_pool(max_workers: int) -> ThreadPoolExecutor:
    """共享抓取池工厂：工位自带同池嵌套标记。测试替换小池时也须经此创建，守门才生效。"""
    return ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="fetch",
                              initializer=_mark_global_fetch_worker)


GLOBAL_FETCH_POOL = new_global_fetch_pool(_FETCH_WORKERS)
atexit.register(GLOBAL_FETCH_POOL.shutdown, wait=False)
# 单只基金分页拉取的最大 in-flight 任务数:用 bounded submission 而非 Semaphore,
# 因为 Semaphore-in-worker 模式会让 N 页全部塞进池队列,worker 被信号量阻塞反而占住池槽
# 形成 head-of-line。bounded submission 保证任意时刻只有 N_LIMIT 个任务真的在池里,
# 池剩下的容量留给其他基金。
_NAV_FULL_PAGE_LIMIT = max(2, _FETCH_WORKERS // 2)
# v1.10.16(T37):并发分页判残缺后,对「失败页 + 重复日期涉及页」**顺序重抓一次**的页数上限。
# 上游偶发把某 pageIndex 返回成相邻页内容(270023 共 194 页,并发抓 2026-08-14 重复、顺序抓全对),
# 此前一次错页就让严格调用方整份作废、日历冷开只能降级。坏页超过上限说明是系统性故障
# (限流 / 端点变形),不再补抓,维持既有降级;重抓只补坏页、不重拉整只,单只请求数最多 +上限。
_NAV_FULL_REFETCH_MAX_PAGES = 8
_NAV_FULL_PAGE_SIZE = 20

_LSJZ_MAX_BYTES = 256 * 1024  # eastmoney lsjz 单页 pageSize=20 实测 ~5-8KB,256KB 留 30x 余量同时挡上游被劫持后返回超大 body
_CSI_DERIVATIVE_MAX_BYTES = 512 * 1024
_CSI_HISTORY_MAX_BYTES = 8 * 1024 * 1024

# 6 位数字基金代码;path/url 拼接前必须先过这个,挡未来调用方遗漏导致的 SSRF/拼接面
_SIMPLE_FUND_CODE = re.compile(r"\d{6}")


def is_simple_fund_code(value) -> bool:
    """`value` 是否 6 位数字基金代码(全串精确匹配)。拼第三方 URL 前的**唯一真源**。

    ★ 必须 `fullmatch` 不能 `match`:`re` 的 `$` 匹配「串尾**或**串尾换行前」,
    `"270042\\n"` 过得了 `^\\d{6}$` 的 `match` —— 与 `core.config.is_domestic_qt` 同一条教训。
    盘上 `funds.json` 是可手改 JSON,字符串完全带得了换行,而热流的种子计划直接拿它拼
    第三方 URL(天天基金各接口)。
    非字符串一律 False。
    """
    return isinstance(value, str) and _SIMPLE_FUND_CODE.fullmatch(value) is not None


# ── 行情热流(core/engine/quote_stream.py)专用抓取资源(v1.9.45)──────────────
# 与共享 `SESSION` 的两处**关键**差异,缺一条 5s 节拍就守不住:
#   ① **0 retry** —— 共享 SESSION 带 `Retry(total=3, backoff_factor=0.3)`,单批 prices 最坏
#      4 次 × timeout=5 ≈ 20s+;热流单轮 deadline 只有 4s,retry storm 直接把节拍打穿。
#   ② **不共享 `GLOBAL_FETCH_POOL`** —— 那个池同时跑 NAV 官净分页(单只最多 250 页),
#      热流挤进去会被 NAV 的 head-of-line 卡住。热流自带有界小池(见 quote_stream)。
# 超时也比请求路径更紧:请求路径 prices=5s 是「宁慢勿缺」,热流是「宁缺勿晚」——
# 这一拍没拿到的下一拍(5s 后)自然重试,而迟到的一拍会把整条节拍拖垮。
STREAM_HTTP_POOL_SIZE = 12
STREAM_PRICE_TIMEOUT = 2.5
# v1.16.0:盘中估值(GSZ)整条取数链已删除 —— fundgz 2026-07 下线、v1.13.6 起提供者接缝恒返回空,
# 11-13 定不接替代源。热流与请求路径都只取 prices。


def _make_stream_session() -> requests.Session:
    s = requests.Session()
    adapter = HTTPAdapter(max_retries=0,
                          pool_connections=STREAM_HTTP_POOL_SIZE,
                          pool_maxsize=STREAM_HTTP_POOL_SIZE)
    s.mount("http://", adapter)
    s.mount("https://", adapter)
    return s


STREAM_SESSION = _make_stream_session()


NAV_HISTORY_CONNECT_TIMEOUT = 3.05
NAV_HISTORY_READ_TIMEOUT = 5.0
NAV_HISTORY_RETRIES = 1
NAV_HISTORY_RETRY_BACKOFF = 0.3
_NAV_HISTORY_RETRY_STATUS = frozenset({500, 502, 503, 504})
_NAV_HISTORY_RETRY_ERRORS = (
    requests.exceptions.ConnectionError,
    requests.exceptions.Timeout,
    requests.exceptions.ChunkedEncodingError,
)


def _make_nav_history_session() -> requests.Session:
    s = requests.Session()
    adapter = HTTPAdapter(pool_connections=20, pool_maxsize=20, max_retries=0)
    s.mount("http://", adapter)
    s.mount("https://", adapter)
    return s


NAV_HISTORY_SESSION = _make_nav_history_session()


class _RequestDenied(Exception):
    """`get_ljjz_at_date(on_request=...)` 回调拒绝本次 HTTP,或该模式下收到 3xx 跳转:立即放弃本次取价(返回 None)。"""


class SettleNavError(RuntimeError):
    """`get_settle_nav(raise_errors=True)`:请求失败、响应读不懂或对不上，不是「这天的净值还没公布」。"""


class NavHistoryBudgetExhausted(Exception):
    """历史官净总预算已用完：本次不再发请求。"""


class AnchorLookupUnavailable(Exception):
    """锚解析上游(F10 / smartbox)本次不可用：请求异常、非 200、超大或结构异常的响应。

    与上游明确答复「没有」区分：后者返回 None / []，调用方可以记 miss；前者不能当成
    「没有跟踪标的」，否则会抹掉之前解析好的锚和候选。
    """


class NavHistoryPolicy:
    """历史官净请求策略：专用 Session、连接/读取超时、有限重试与可选总预算(单调时钟截止时间)。"""

    __slots__ = ("session", "connect_timeout", "read_timeout", "deadline", "retries", "backoff")

    def __init__(self, *, deadline: float | None = None, session=None,
                 connect_timeout: float = NAV_HISTORY_CONNECT_TIMEOUT,
                 read_timeout: float = NAV_HISTORY_READ_TIMEOUT,
                 retries: int = NAV_HISTORY_RETRIES,
                 backoff: float = NAV_HISTORY_RETRY_BACKOFF):
        self.session = NAV_HISTORY_SESSION if session is None else session
        self.connect_timeout = connect_timeout
        self.read_timeout = read_timeout
        self.deadline = deadline
        self.retries = retries
        self.backoff = backoff

    def request_timeout(self) -> tuple[float, float] | None:
        """本次请求可用的 (connect, read) 超时；总预算已用完返回 None(不再发请求)。"""
        if self.deadline is None:
            return (self.connect_timeout, self.read_timeout)
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            return None
        return (min(self.connect_timeout, remaining), min(self.read_timeout, remaining))

    def exhausted(self) -> bool:
        return self.deadline is not None and time.monotonic() >= self.deadline

    def get(self, url: str, **kwargs):
        """在剩余预算内发 GET：超时按剩余时间收紧；连接 / 读取失败或 5xx 最多重试 ``retries``
        次，退避等待同样计入预算(等完就没预算时不再重试)。预算已用完抛
        :class:`NavHistoryBudgetExhausted`，不发请求。"""
        attempt = 0
        while True:
            timeout = self.request_timeout()
            if timeout is None:
                raise NavHistoryBudgetExhausted(url)
            try:
                response = self.session.get(url, timeout=timeout, **kwargs)
            except _NAV_HISTORY_RETRY_ERRORS:
                if not self._wait_before_retry(attempt):
                    raise
                attempt += 1
                continue
            if response.status_code in _NAV_HISTORY_RETRY_STATUS and self._wait_before_retry(attempt):
                response.close()
                attempt += 1
                continue
            return response

    def _wait_before_retry(self, attempt: int) -> bool:
        if attempt >= self.retries:
            return False
        delay = self.backoff * (2 ** attempt)
        if self.deadline is not None and self.deadline - time.monotonic() <= delay:
            return False
        time.sleep(delay)
        return True


def _parse_price_line(line: str):
    """解一行 `qt.gtimg.cn` 报价 → `(qt_code, {price, change_pct, date, time, volume})`。

    请求路径与行情热流**共用这一个解析器** —— 两条通道的差异只能是 session / 池 / 超时,
    任何字段口径的第二份实现都必然漂(热命中与 inline 的逐字段等价性是本批的核心断言)。
    解析不出可用价格 → None(调用方跳过该行,与旧的 `continue` 同义)。
    A 股 ETF / LOF 行另带可选 IOPV 影子键(`iopv` / `ref_nav` / `premium_pct` /
    `premium_basis`,见 `_etf_iopv_fields`);其它行不加键,原五键口径不变。
    """
    parts = line.split("~")
    if len(parts) <= 32:
        return None
    m = re.search(r"v_(.*?)=", line)
    if not m:
        return None
    raw30 = re.sub(r"\D", "", parts[30]) if len(parts) > 30 and parts[30] else ""
    dt_date = raw30[:8] if len(raw30) >= 8 else ""
    dt_time = raw30[8:12] if len(raw30) >= 12 else ""
    try:
        price = float(parts[3])
        change_pct = float(parts[32])
    except (ValueError, IndexError):
        return None
    # v1.9.3 #5:成交量(parts[6])= 报价活性信号 —— 停更死锚(实测
    # sz399930)每天仍返 date=今日/change 0.00 的合成行,唯 volume 恒 0;
    # 活指数/ETF/us*/hk* 外盘恒 >0(hkHSI 为小数,须 float)。解析失败
    # 存 None(消费方 candidates.quote_is_live 按活处理,不误杀)。
    try:
        volume = float(parts[6])
    except (ValueError, IndexError):
        volume = None
    qt_code = m.group(1)
    quote = {
        "price": price,
        "change_pct": change_pct,
        "date": dt_date,
        "time": dt_time,
        "volume": volume,
    }
    quote.update(_etf_iopv_fields(qt_code, parts))
    return qt_code, quote


# A 股格式 ETF / LOF 行(88 段)的 [61] 类型码;指数为 ZS,个股为 GP-A 等。
_IOPV_FUND_TYPES = frozenset({"ETF", "LOF"})


def _etf_iopv_fields(qt_code: str, parts: list[str]) -> dict:
    """A 股 ETF / LOF 行的 IOPV 字段和 ETF 除息守门专用的行情昨收。

    腾讯 qt A 股格式 ETF / LOF 行:[61]=类型(ETF / LOF)、[77]=溢价率%、[78]=IOPV
    (基金份额参考净值)、[81]=最新已公布单位净值(行内不带日期)。只在 ``sh`` / ``sz``
    前缀、[61]∈{ETF, LOF}、段数 > 81 时读这三段 —— 港股行 [77] 是另一含义('50'),
    美股 73 段、日韩 72 段,一律不加键;指数 / 个股 / 外盘行与原五键逐字不变。

    - ``iopv`` / ``ref_nav``:有限且 > 0 才出键;
    - ``premium_pct`` + ``premium_basis``:有 IOPV 时 [77] 按 IOPV 算(``iopv``);
      无 IOPV(部分 LOF、短融 ETF)时 [77] 按最新净值算(``nav``),同一个键名不混两种含义。
    任何一段不可解析只丢该键,不影响行情主字段。
    """
    if not qt_code.startswith(("sh", "sz")) or len(parts) <= 81:
        return {}
    if parts[61].strip() not in _IOPV_FUND_TYPES:
        return {}
    out = {}
    # 只给 ETF 守门使用。即时报价的因子涨跌仍取 [32]，不得改用此字段重算。
    if parts[61].strip() == "ETF":
        prev = safe_finite(parts[4])
        if prev is not None and prev > 0:
            out["etf_prev_close"] = prev
    iopv = safe_finite(parts[78])
    if iopv is not None and iopv > 0:
        out["iopv"] = iopv
    ref_nav = safe_finite(parts[81])
    if ref_nav is not None and ref_nav > 0:
        out["ref_nav"] = ref_nav
    premium = safe_finite(parts[77])
    if premium is not None and ("iopv" in out or "ref_nav" in out):
        out["premium_pct"] = premium
        out["premium_basis"] = "iopv" if "iopv" in out else "nav"
    return out


def _stk_code_to_qt(code: str) -> str | None:
    """A 股股票代码 → qt.gtimg.cn 行情代码。
    沪市:6/9 开头 → sh;深市:0/3 开头 → sz(创业板 30,中小板 002,深主板 000)。
    其他形态(港股 5 位数字、美股字母代码)暂返 None,留待后续映射;
    返 None 即意味着实时行情合并跳过该股,不会拖慢主路径。"""
    c = (code or "").strip()
    if not c.isdigit() or len(c) != 6:
        return None
    head = c[0]
    if head in ("6", "9"):
        return f"sh{c}"
    if head in ("0", "3"):
        return f"sz{c}"
    return None


def _holdings_failure(status: str) -> dict:
    """本次没拿到披露批次时的统一返回(v1.9.40 UI-COPY)。

    与"上游给了 0 行"严格区分:那种情况 fetch_status 仍是 ``ok``、source_count 为 0,
    UI 才能把"这只基金本期没披露到个股"和"这次没取到"讲成两句话。
    """
    return {"stocks": [], "fetch_status": status, "source_count": 0, "parsed_count": 0}


# quote adapter 认得的 (NEWTEXCH, TEXCH) 组合(与 _holding_stock_quote_identity 的分支一一对应)。
_KNOWN_HOLDING_EXCHANGE_PAIRS = frozenset({
    ("1", "1"), ("0", "2"),        # 沪 / 深 A 股
    ("116", "5"),                   # 港股
    ("105", "7"), ("106", "7"),  # 美股(纳斯达克 / 纽交所)
})
# T49(v1.10.17):「整批市场元数据缺失」告警的节流表 {fund_code: 上次告警时间戳},每只 6h 一次。
_HOLDING_EXCHANGE_META_WARN_TS: dict[str, float] = {}
_HOLDING_EXCHANGE_META_WARN_INTERVAL = 6 * 3600


def _holding_exchange_meta_missing(stocks) -> bool:
    """披露非空且**没有一行**带 adapter 认得的 exchange pair → True。

    T49:上游若整体撤掉 NEWTEXCH/TEXCH,parser 仍产出 ""/"",quote adapter 按设计 fail-closed
    (不猜 A 股,韩股六位与深市同形),后果是整批持仓报价与 holding 影子**静默**停样,只能从
    model_shadow_diag.missing.unknown_market 堆积间接看见。这里只做识别,不改任何取值。
    单只股票 pair 未知属正常(韩股 / 债券等),要全部未知才算元数据整批缺失。
    """
    if not stocks:
        return False
    return all(
        (stk.get("newtexch"), stk.get("texch")) not in _KNOWN_HOLDING_EXCHANGE_PAIRS
        for stk in stocks
    )


def _warn_holding_exchange_meta_missing(fund_code: str, stocks, now: float | None = None) -> bool:
    """节流 warning(每只基金 6h 一次)。返回本次是否真的记了日志(测试用)。"""
    if not _holding_exchange_meta_missing(stocks):
        return False
    now = time.time() if now is None else now
    last = _HOLDING_EXCHANGE_META_WARN_TS.get(fund_code)
    if last is not None and now - last < _HOLDING_EXCHANGE_META_WARN_INTERVAL:
        return False
    _HOLDING_EXCHANGE_META_WARN_TS[fund_code] = now
    sample = ", ".join(
        f"{stk.get('code')}({stk.get('newtexch') or '空'}/{stk.get('texch') or '空'})" for stk in stocks[:3]
    )
    logger.warning(
        "基金 %s 前十重仓披露 %d 行,但全部 NEWTEXCH/TEXCH 为空或未知(如 %s):市场元数据可能整批缺失,"
        "持仓报价与 holding 影子将按设计 fail-closed 停样,不按代码形状猜 A 股",
        fund_code, len(stocks), sample,
    )
    return True


def _holding_exchange_code(value) -> str:
    """Normalize Eastmoney NEWTEXCH/TEXCH without turning numeric ``0`` into missing."""
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, (str, int)):
        return str(value).strip()
    return ""


def _holding_stock_quote_identity(
    code: str,
    *,
    exchange_hint: tuple[object, object] | None = None,
) -> dict | None:
    """Normalize a disclosed holding stock code to a quote identity.

    ``exchange_hint`` is the authoritative ``(NEWTEXCH, TEXCH)`` pair from
    Eastmoney.  When it is present, unknown/conflicting pairs fail closed and
    **must not** fall back to code-shape guessing: Korean six-digit codes share
    the same shape as Shenzhen A shares (for example SK Hynix ``000660``).

    The shape-only path remains for legacy/direct callers that genuinely have
    no exchange metadata.  Eastmoney holding codes are otherwise inconsistent:
    HK stocks are usually 5 digits and US tickers can be zero-padded (for
    example ``00NVDA``).
    """
    raw = (code or "").strip()
    if not raw:
        return None

    if exchange_hint is not None:
        newtexch_raw, texch_raw = exchange_hint
        pair = (
            _holding_exchange_code(newtexch_raw),
            _holding_exchange_code(texch_raw),
        )
        if pair in {("1", "1"), ("0", "2")}:
            if not raw.isdigit() or len(raw) != 6:
                return None
            if pair == ("1", "1") and raw[0] not in ("6", "9"):
                return None
            if pair == ("0", "2") and raw[0] not in ("0", "3"):
                return None
            prefix = "sh" if pair == ("1", "1") else "sz"
            return {"market": "CN", "quote_code": f"{prefix}{raw}", "currency": "CNY"}
        if pair == ("116", "5"):
            if not raw.isdigit() or not 1 <= len(raw) <= 5:
                return None
            return {
                "market": "HK",
                "quote_code": f"hk{raw.zfill(5)}",
                "currency": "HKD",
            }
        if pair in {("105", "7"), ("106", "7")}:
            ticker = raw.upper().replace(" ", "").lstrip("0")
            if ticker and re.fullmatch(r"[A-Z][A-Z0-9.\-]*", ticker):
                return {
                    "market": "US",
                    "quote_code": f"us{ticker}",
                    "currency": "USD",
                }
            return None
        return None

    a_qt = _stk_code_to_qt(raw)
    if a_qt:
        return {"market": "CN", "quote_code": a_qt, "currency": "CNY"}

    upper = raw.upper().replace(" ", "")
    if upper.startswith("HK") and upper[2:].isdigit() and 1 <= len(upper[2:]) <= 5:
        hk = upper[2:].zfill(5)
        return {"market": "HK", "quote_code": f"hk{hk}", "currency": "HKD"}
    if raw.isdigit() and 1 <= len(raw) <= 5:
        return {"market": "HK", "quote_code": f"hk{raw.zfill(5)}", "currency": "HKD"}

    for prefix in ("NASDAQ:", "NYSE:", "AMEX:"):
        if upper.startswith(prefix):
            upper = upper[len(prefix):]
            break
    ticker = upper.lstrip("0")
    if ticker and re.fullmatch(r"[A-Z][A-Z0-9.\-]*", ticker):
        return {"market": "US", "quote_code": f"us{ticker}", "currency": "USD"}
    return None


HOLDING_V2_IDENTITY_OVERRIDES = {
    ("285A", "KIOXIA"): {
        "market": "JP", "quote_code": "jp285A", "currency": "JPY",
        "quote_symbol": "285A.T", "quote_name": "KIOXIA",
    },
    ("005930", "三星电子"): {
        "market": "KR", "quote_code": "kr005930", "currency": "KRW",
        "quote_symbol": "005930.KS", "quote_name": "SAMSUNG ELECTRONICS",
    },
    ("000660", "SK海力士"): {
        "market": "KR", "quote_code": "kr000660", "currency": "KRW",
        "quote_symbol": "000660.KS", "quote_name": "SK HYNIX",
    },
}
_UNKNOWN_EXCHANGE_PAIR = ("--", "--")
# v2 覆盖身份报价请求(Review R1 P2-1):走无自动重试的 STREAM_SESSION、连接 3.05 s / 读取 4 s,单次最坏约 7 s;
# 不用共享 SESSION —— 它带 Retry(total=3),5 s 超时叠重试最坏二十多秒。
HOLDING_V2_QUOTE_TIMEOUT = (3.05, 4)


def _holding_override_spec(stock, overrides) -> dict | None:
    """``--/--`` 行按 (代码, 简称) 精确命中覆盖表 → 覆盖规格;其它一律 None。"""
    if not overrides or not isinstance(stock, dict):
        return None
    pair = (
        _holding_exchange_code(stock.get("newtexch")),
        _holding_exchange_code(stock.get("texch")),
    )
    if pair != _UNKNOWN_EXCHANGE_PAIR:
        return None
    key = (str(stock.get("code") or "").strip(), str(stock.get("name") or "").strip())
    spec = overrides.get(key)
    return spec if isinstance(spec, dict) and spec.get("quote_code") else None


def _holding_row_identity(stock, extra_identity=None) -> tuple[dict | None, dict | None]:
    """持仓行 → ``(quote identity, 覆盖规格)``。

    两个调用点(``get_holding_stock_quotes`` 取报价、``_merge_holding_quotes`` 合并前重验)共用,
    防只改一处、重验得 None 后报价永远进不了行。``extra_identity`` 为空时与
    ``_holding_stock_quote_identity(code, exchange_hint=...)`` 逐字相同;只有权威身份 fail-closed
    且命中覆盖表时才返回覆盖身份(第二项非 None)。
    """
    raw_code = (stock.get("code") or "").strip()
    exchange_hint = (
        (stock.get("newtexch"), stock.get("texch"))
        if "newtexch" in stock or "texch" in stock else None
    )
    ident = _holding_stock_quote_identity(raw_code, exchange_hint=exchange_hint)
    if ident is not None or not extra_identity:
        return ident, None
    spec = _holding_override_spec(stock, extra_identity)
    if spec is None:
        return None, None
    return {key: spec[key] for key in ("market", "quote_code", "currency")}, spec


def _quote_line_identity_ok(line: str, spec: dict) -> bool:
    """腾讯 qt 行的交易所代码([2])与英文名([1])是否与覆盖规格一致(大小写不敏感)。"""
    parts = line.split("~")
    if len(parts) <= 2:
        return False
    name = parts[1].strip().upper()
    symbol = parts[2].strip().upper()
    return (
        symbol == str(spec.get("quote_symbol") or "").strip().upper()
        and bool(spec.get("quote_name"))
        and str(spec["quote_name"]).strip().upper() in name
    )


def _safe_lsjz_json(r):
    """读取 eastmoney lsjz 响应:挡上游被劫持/降级返回超大 body 导致 json.loads 卡死。
    Content-Length 可信时先门控,缺失时读完再检查长度。返回 dict 或 None。"""
    cl = r.headers.get("Content-Length")
    if cl is not None:
        try:
            if int(cl) > _LSJZ_MAX_BYTES:
                logger.warning("eastmoney lsjz 响应过大 Content-Length=%s,丢弃", cl)
                return None
        except ValueError:
            pass
    content = r.content
    if len(content) > _LSJZ_MAX_BYTES:
        logger.warning("eastmoney lsjz 响应过大(%d 字节),丢弃", len(content))
        return None
    try:
        return r.json()
    except ValueError as e:
        logger.warning("lsjz JSON 解析失败: %s", e)
        return None


def _lsjz_latest_row_ok(rec) -> bool:
    """`get_nav_raw` 保留哪些 lsjz 行:日增长率 JZZZL 非空,或单位净值 DWJZ 是正的有限数。

    v1.12.47:基金因境外休市没有前一交易日净值时,上游下一行的 JZZZL 留空(10-19 港股重阳节补假,
    012571 / 018147 的 10-20 行)。旧实现按 JZZZL 整行剔除,`get_actual_nav` 拿错最新净值或前值:
    018147 官净停在 10-16;012571 的 10-21 拿 10-16 当前值,净值差与涨幅对不上被当成分红,入账少记。
    涨幅为空的行由调用方按缺失处理(monitor 记 rate=None、金额走净值差;债基均值与固收影子只取有效涨幅)。
    """
    if not isinstance(rec, dict):
        return False
    if rec.get("JZZZL") not in (None, "", "--"):
        return True
    nav = rec.get("DWJZ")
    if not isinstance(nav, str):
        return False
    value = safe_finite(nav)
    return value is not None and value > 0


# lsjz 带 startDate 的请求服务端每页封顶 20 条(忽略 pageSize),get_nav_range / get_ljjz_at_date 共用。
_LSJZ_PAGE_CAP = 20


def _lsjz_total_count(data) -> int | None:
    """lsjz 响应里的 TotalCount → int;缺失 / 非数 / 负数 → None(调用方按「未知」处理)。"""
    try:
        total = int((data or {}).get("TotalCount"))
    except (TypeError, ValueError, AttributeError):
        return None
    return total if total >= 0 else None

_NAV_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")

# 结算取价(get_settle_nav):成交日当天没有净值时,往后看多少个自然日找最早的净值日。14 天内至多 10 来个
# 净值日,不超过带 startDate 请求的单页上限(_LSJZ_PAGE_CAP),一页就能取全;也盖得住春节 / 国庆长假。
_SETTLE_NEXT_WINDOW_DAYS = 14


def _lsjz_rows(data):
    """lsjz 响应 → (行列表, TotalCount);结构不对 → (None, None)。行列表为 null 按空表,由调用方再核 TotalCount。"""
    if not isinstance(data, dict):
        return None, None
    body = data.get("Data")
    if not isinstance(body, dict):
        return None, None
    rows = body.get("LSJZList")
    if rows is None:
        rows = []
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        return None, None
    return rows, _lsjz_strict_total(data)


def _lsjz_strict_total(data):
    """TotalCount 严格解析:只认非负整数(int,或纯数字字符串),其余 None。
    `_lsjz_total_count` 走 `int()`,会把 0.5 截成 0、1.5 截成 1 —— 结算取价拿它判断「当天 0 条」「一页取全」时不能这么宽。"""
    raw = data.get("TotalCount") if isinstance(data, dict) else None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw >= 0 else None
    if isinstance(raw, str) and raw.isascii() and raw.isdigit():
        return int(raw)
    return None


def _iso_day(value) -> bool:
    """严格的 `YYYY-MM-DD` 真实日期。"""
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _positive_nav(value):
    """单位净值 → 正的有限 Decimal;其余 None。"""
    from decimal import Decimal, InvalidOperation
    if value in (None, "", "--"):
        return None
    try:
        nav = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return nav if nav.is_finite() and nav > 0 else None


def _nav_full_bad_pages(pages, total_count, total_pages, *, end_day=None):
    """v1.10.16(T37):按页核 lsjz 分页完整性,返回坏页号集合(空集 = 完整)。纯函数。

    ``pages``:{页号: 记录列表 | None},None = 该页抓取失败。坏页判据覆盖旧的整体守门(总数 /
    日期格式 / 日期唯一)并新增逐页条数约束,比旧守门严(一页 19 条 + 一页 21 条、总数对且日期唯一
    时旧守门放行、这里拒),也因此能定位到页:抓取失败;条数与分页边界不符(非末页恒 20 条,真末页
    = TotalCount 余数,max_pages 截断时末页仍是整页);含非法 FSRQ;跨页(或页内)重复日期 —— 上游把某 pageIndex
    返回成相邻页内容时,涉及的每一页都算坏页,分不清谁对谁错就都重抓。
    """
    end_day = end_day or today_bjt().isoformat()
    bad = set()
    seen = {}
    for page in range(1, total_pages + 1):
        records = pages.get(page)
        if records is None:
            bad.add(page)
            continue
        expected = _NAV_FULL_PAGE_SIZE
        if page == total_pages:
            expected = min(total_count - _NAV_FULL_PAGE_SIZE * (total_pages - 1), _NAV_FULL_PAGE_SIZE)
        if len(records) != expected:
            bad.add(page)
        page_dates = []
        for record in records:
            value = record.get("FSRQ") if isinstance(record, dict) else None
            if not _iso_day(value) or value > end_day:
                bad.add(page)
                page_dates = []
                break
            page_dates.append(value)
        for value in page_dates:
            other = seen.get(value)
            if other is None:
                seen[value] = page
            else:
                bad.add(page)
                bad.add(other)
    return bad


def _safe_sized_json(r, *, max_bytes: int, source: str):
    """第三方 JSON 响应统一大小门控；返回 dict 或 None。"""
    status = getattr(r, "status_code", None)
    if status is not None and status != 200:
        logger.warning("%s HTTP 状态异常(%s),丢弃", source, status)
        return None
    cl = r.headers.get("Content-Length")
    if cl is not None:
        try:
            if int(cl) > max_bytes:
                logger.warning("%s 响应过大 Content-Length=%s,丢弃", source, cl)
                return None
        except ValueError:
            pass
    content = r.content
    if len(content) > max_bytes:
        logger.warning("%s 响应过大(%d 字节),丢弃", source, len(content))
        return None
    try:
        payload = r.json()
    except ValueError as e:
        logger.warning("%s JSON 解析失败: %s", source, e)
        return None
    return payload if isinstance(payload, dict) else None


def _search_result_nav(info: dict) -> dict:
    """fundsuggest 条目自带的最新单位净值(DWJZ)与净值日(FSRQ),供「加持仓」按持有金额折算份额。

    只透传上游同一次响应里的官方净值,不额外请求;缺失 / 非法(非正、非有限、布尔、日期格式不符)
    时不带,前端改取净值走势兜底。"""
    raw, day = info.get("DWJZ"), info.get("FSRQ")
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)) or not isinstance(day, str):
        return {}
    try:
        nav = Decimal(str(raw).strip())
    except InvalidOperation:
        return {}
    day = day.strip()
    if not nav.is_finite() or nav <= 0 or not _NAV_DATE_RE.fullmatch(day):
        return {}
    return {"nav": format(nav, "f"), "nav_date": day}


class DataFetcher:
    """统一管理所有数据源获取"""

    def __init__(self):
        self.session = SESSION
        self.mutual_session = NAV_HISTORY_SESSION
        self._holdings_cache = LRUCache(maxsize=FUND_CODE_CACHE_SIZE)  # {"holdings:<code>": {"data": dict, "ts": float}}
        self._index_kline_cache = LRUCache(maxsize=100)
        self._csi_derivative_cache = LRUCache(maxsize=100)
        self._csi_derivative_miss_cache = LRUCache(maxsize=100)
        self._csi_history_cache = LRUCache(maxsize=100)
        self._stock_quote_cache = LRUCache(maxsize=500)  # {"stock_quote:<qt>": {"data": dict, "ts": float}}
        # v1.12.26:第一档原申购费率 {code: {"rate": Decimal | None, "ts": float}}(见 fetch_purchase_source_rate)
        self._purchase_rate_cache = LRUCache(maxsize=FUND_CODE_CACHE_SIZE)
        # holding_top10_v2 覆盖身份报价专用会话(无重试,见 HOLDING_V2_QUOTE_TIMEOUT)
        self.holding_v2_quote_session = STREAM_SESSION
        # 赎回费率表 {code: {"schedule": RedeemSchedule | None, "ts": float}}(见 fetch_redeem_schedule)
        self._redeem_schedule_cache = LRUCache(maxsize=FUND_CODE_CACHE_SIZE)
        # v1.6.16(deep-audit):records/ts/max_pages 合并为单元组,一次 __setitem__ 原子写,
        # 消除原三独立缓存非原子写交错出 "records 是小值但 pages 戳是大值"(命中守门却返回截断数据)的竞态。
        self._nav_full_cache = LRUCache(maxsize=200)  # {fund_code: (records_list, ts, max_pages)}
        # 官净修订浅探按基金限频；失败逐步退避，避免图表查询占满净值上游预算。
        self._nav_chart_probe_at = LRUCache(maxsize=200)
        self._nav_chart_probe_lock = Lock()
        self._nav_chart_inflight: set[str] = set()
        self._nav_chart_bootstrap_inflight: dict[str, Future[list]] = {}
        self._NAV_FULL_CACHE_TTL = 300  # 5 minutes
        # v1.10.16(T37):get_nav_full 判残缺后是否顺序重抓坏页。影子采样脚本的有界 fetcher
        # (scripts/replay_factor_pool.bounded_shadow_nav_fetcher)把它关掉:那些脚本的夜间请求
        # 预算按真实 HTTP 次数硬计(如因子池 26 次),坏页即 fail-closed 等下一轮,不补抓。
        self.nav_refetch_pages = True
        self._CSI_DERIVATIVE_MISS_CACHE_TTL = 300  # 已确认无可用衍生项时短缓存，异常仍可立即重试
        self._CSI_HISTORY_CACHE_TTL = 300  # 当日历史点可能补发，失败不缓存

    def _request_price_batch(self, batch, *, session=None, timeout: float = 5):
        """抓一批 qt 行情 → `(batch_result, ok)`。`ok=False` = 上游请求异常(整批没拿到)。

        `ok` 只有热流用得上(它要区分「上游返空」与「这批压根没回来」才能如实判覆盖);
        请求路径照旧忽略它,行为与 v1.9.44 逐字相同(异常 → warning + 该批为空)。
        """
        sess = self.session if session is None else session
        url = "https://qt.gtimg.cn/q=" + ",".join(batch)
        try:
            r = sess.get(url, timeout=timeout)
            text = r.text
        except requests.RequestException as e:
            logger.warning("行情接口异常: %s", e)
            return {}, False
        batch_result = {}
        for line in text.strip().split("\n"):
            parsed = _parse_price_line(line)
            if parsed is not None:
                batch_result[parsed[0]] = parsed[1]
        return batch_result, True

    def get_prices(self, codes: list) -> dict:
        """批量获取实时行情（多批次并发请求）。

        monitor 把整个 get_prices 投进共享抓取池；此时再向同池扇出批次并等待会自锁，
        池内调用改为就地顺序请求各批，结果相同、只是不并发。
        """
        if not codes:
            return {}
        batches = [codes[i:i + 50] for i in range(0, len(codes), 50)]
        if len(batches) == 1:
            return self._request_price_batch(batches[0])[0]
        result = {}
        if in_global_fetch_worker():
            for batch in batches:
                result.update(self._request_price_batch(batch)[0])
            return result
        futures = [GLOBAL_FETCH_POOL.submit(self._request_price_batch, batch) for batch in batches]
        for future in as_completed(futures):
            result.update(future.result()[0])
        return result

    def _request_identity_checked_quotes(self, specs: dict[str, dict]) -> tuple[dict, set]:
        """v2 覆盖身份专用取数:一次 qt 请求,逐行先过交易所代码 / 英文名校验再收。

        返回 ``(通过校验的报价, 校验未过的 qt 集合)``。数值字段仍走同一个 ``_parse_price_line``
        (不留第二份口径);校验不过的行丢弃并记 INFO,该腿在篮子里按缺报价处理(调用方对其做
        同 TTL 的负缓存,身份长期不符时不每轮重打)。只由 ``extra_identity`` 打开的路径调用。
        走 ``holding_v2_quote_session``(无自动重试)+ ``HOLDING_V2_QUOTE_TIMEOUT``,耗时有上界。
        """
        url = "https://qt.gtimg.cn/q=" + ",".join(specs)
        try:
            r = self.holding_v2_quote_session.get(url, timeout=HOLDING_V2_QUOTE_TIMEOUT)
            text = r.text
        except requests.RequestException as e:
            logger.warning("持仓 v2 覆盖身份行情接口异常: %s", e)
            return {}, set()
        out: dict[str, dict] = {}
        rejected: set[str] = set()
        for line in text.strip().split("\n"):
            parsed = _parse_price_line(line)
            if parsed is None:
                continue
            qt, info = parsed
            spec = specs.get(qt)
            if spec is None:
                continue
            if not _quote_line_identity_ok(line, spec):
                logger.info("持仓 v2 覆盖身份校验未过(%s):腾讯返回的交易所代码 / 名称与披露不符,本轮不用该报价", qt)
                rejected.add(qt)
                continue
            out[qt] = info
        return out, rejected

    def get_holding_stock_quotes(
        self,
        stocks: list[dict],
        *,
        max_quotes: int = 70,
        ttl_seconds: int = 15 * 60,
        extra_identity: dict | None = None,
    ) -> dict:
        """Return per-holding quote metadata keyed by original stock code.

        The helper has its own small TTL and a per-call quote budget so future
        monitor-side basket experiments cannot grow third-party quote requests
        unboundedly with fund count.

        ``extra_identity``(默认 None = 现行行为逐字不变)只由 monitor 的 holding_top10_v2
        影子打开(``HOLDING_V2_IDENTITY_OVERRIDES``):权威身份 fail-closed 的 ``--/--`` 行按
        (代码, 简称) 命中覆盖表时改用覆盖身份,报价走 ``_request_identity_checked_quotes``
        并单独缓存(``stock_quote_v2:`` 前缀),不进共享缓存键。
        """
        if not isinstance(stocks, list) or max_quotes <= 0:
            return {}
        by_code: dict[str, dict] = {}
        quote_order: list[str] = []
        quote_to_codes: dict[str, list[str]] = {}
        override_specs: dict[str, dict] = {}
        for s in stocks:
            if not isinstance(s, dict):
                continue
            raw_code = (s.get("code") or "").strip()
            ident, spec = _holding_row_identity(s, extra_identity)
            if not raw_code or not ident:
                continue
            by_code[raw_code] = dict(ident)
            qt = ident["quote_code"]
            if spec is not None:
                override_specs[qt] = spec
            quote_to_codes.setdefault(qt, []).append(raw_code)
            if qt not in quote_order:
                quote_order.append(qt)

        budgeted = set(quote_order[:max_quotes])
        now = time.time()
        fetched: dict[str, dict] = {}
        missing_qt: list[str] = []
        missing_checked: dict[str, dict] = {}
        for qt in quote_order[:max_quotes]:
            spec = override_specs.get(qt)
            cache_key = f"stock_quote_v2:{qt}" if spec is not None else f"stock_quote:{qt}"
            cached = self._stock_quote_cache.get(cache_key)
            if cached and now - cached["ts"] < ttl_seconds:
                # data=None 只出现在 v2 覆盖身份的负缓存(校验未过),默认路径恒为报价 dict。
                if cached["data"] is not None:
                    fetched[qt] = cached["data"]
            elif spec is not None:
                missing_checked[qt] = spec
            else:
                missing_qt.append(qt)
        if missing_checked:
            try:
                checked, rejected = self._request_identity_checked_quotes(missing_checked)
            except Exception as e:  # noqa: BLE001 — v2 影子旁路,失败只让该腿缺报价
                logger.debug("持仓 v2 覆盖身份行情获取失败: %s", e)
                checked, rejected = {}, set()
            for qt, info in checked.items():
                if isinstance(info, dict):
                    self._stock_quote_cache[f"stock_quote_v2:{qt}"] = {"data": info, "ts": now}
                    fetched[qt] = info
            for qt in rejected:
                self._stock_quote_cache[f"stock_quote_v2:{qt}"] = {"data": None, "ts": now}
        if missing_qt:
            try:
                fresh = self.get_prices(missing_qt)
            except Exception as e:  # noqa: BLE001 — quote helper is diagnostics-only
                logger.debug("持仓股票行情获取失败: %s", e)
                fresh = {}
            for qt, info in fresh.items():
                if isinstance(info, dict):
                    self._stock_quote_cache[f"stock_quote:{qt}"] = {"data": info, "ts": now}
                    fetched[qt] = info

        for qt, codes in quote_to_codes.items():
            if qt not in budgeted:
                for raw_code in codes:
                    by_code[raw_code]["quote_status"] = "budget_exceeded"
                continue
            info = fetched.get(qt)
            if not isinstance(info, dict):
                continue
            for raw_code in codes:
                item = by_code[raw_code]
                item["price_today"] = info.get("price")
                item["change_pct"] = info.get("change_pct")
                item["quote_date"] = info.get("date") or ""
                item["quote_time"] = info.get("time") or ""
        return by_code

    def get_nav(self, fund_code: str, page_size: int = 100) -> "pd.DataFrame":
        """获取基金历史净值，返回 DataFrame"""
        import pandas as pd

        max_pages = max(5, page_size // 20 + 1)
        records = self.get_nav_full(fund_code, max_pages=max_pages)
        if not records:
            return pd.DataFrame()
        rows = []
        for rec in records:
            rate = rec.get("JZZZL")
            if rate in (None, "", "--"):
                continue
            rows.append({"date": pd.to_datetime(rec["FSRQ"]).normalize(), "fund_ret": float(rate)})
        return pd.DataFrame(rows)

    def get_nav_raw(self, fund_code: str, page_size: int = 5, *, session=None, on_request=None) -> list:
        """获取基金历史净值原始记录，返回 list（用于获取最新几条净值）。行的取舍见 `_lsjz_latest_row_ok`。

        v1.13.9(官净流影子用,缺省行为不变;与 `get_ljjz_at_date` 同一套):`session` 缺省用 `self.session`;`on_request` 非 None 时
        HTTP 之前先调它,返回 False 则不发请求、直接返回 [];传了 `on_request` 时**不跟随重定向**(`allow_redirects=False`),
        收到 3xx 按「无数据」返回 []。两参数都不传时走 `self.session`,与原实现相同。
        """
        from core import disclosure_timing
        request_started = time.time()
        if hk_mutual.is_mutual(fund_code):
            code = fund_code.strip()
            rows = hk_mutual.latest(self.mutual_session if session is None else session, code, on_request)
            if on_request is None and rows:
                disclosure_timing.observe(code, rows, request_started)
            return rows
        url = "https://api.fund.eastmoney.com/f10/lsjz"
        params = {"fundCode": fund_code, "pageIndex": 1, "pageSize": max(page_size, 20)}
        http = self.session if session is None else session
        headers = {**HEADERS, "Referer": "https://fund.eastmoney.com/"}
        try:
            if on_request is None:
                r = http.get(url, params=params, headers=headers, timeout=5)
            else:
                if not on_request():
                    return []
                r = http.get(url, params=params, headers=headers, timeout=5, allow_redirects=False)
                if 300 <= int(getattr(r, "status_code", 0) or 0) < 400:
                    return []          # 不跟随跳转:按无数据(调用方按抓取失败退避)
            data = _safe_lsjz_json(r)
            records = (data or {}).get("Data", {}).get("LSJZList", [])
        except Exception as e:
            logger.warning("净值接口异常(%s): %s", fund_code, e)
            return []
        disclosure_timing.observe(fund_code, records, request_started)
        return [rec for rec in records if _lsjz_latest_row_ok(rec)]

    def get_ljjz_at_date(self, fund_code: str, date_str: str, *, session=None, on_request=None):
        """获取指定日期附近的 LJJZ(累计净值),用于分红修正。返回 (ljjz, dwjz) 或 None。

        Fallback 窗口扩到 30 天:QDII / 转债基在港美休市/转换期可能停牌 7+ 天,
        旧的 7 天窗口对这类基金会缺数据,触发上层 _weighted_buy_navs_details 的覆盖率
        阈值回退到成本法,损失分红修正精度。

        v1.13.9(官净流影子用,缺省行为不变):`session` 缺省用 `self.session`;`on_request` 非 None 时
        **每次 HTTP 之前**先调它(影子借此逐请求限速),返回 False 则本次直接返回 None、不再发任何请求。
        传了 `on_request` 时**不跟随重定向**(`allow_redirects=False`,否则跳转后的请求绕过逐请求回调);
        收到 3xx 一律按「无数据」处理:不跟随、不再发请求,直接返回 None。`on_request` 为 None 的缺省路径不变。
        """
        if hk_mutual.is_mutual(fund_code):
            return None  # 互认基金没有可靠累计净值和交易日证据
        url = "https://api.fund.eastmoney.com/f10/lsjz"
        http = self.session if session is None else session

        def _get(params):
            headers = {**HEADERS, "Referer": "https://fund.eastmoney.com/"}
            if on_request is None:
                return http.get(url, params=params, headers=headers, timeout=8)
            if not on_request():
                raise _RequestDenied()
            resp = http.get(url, params=params, headers=headers, timeout=8, allow_redirects=False)
            if 300 <= int(getattr(resp, "status_code", 0) or 0) < 400:
                raise _RequestDenied()      # 不跟随跳转:按无数据放弃本次取价
            return resp

        try:
            r = _get({"fundCode": fund_code, "pageIndex": 1, "pageSize": 10, "startDate": date_str, "endDate": date_str})
            data = _safe_lsjz_json(r)
            records = (data or {}).get("Data", {}).get("LSJZList", [])
            if not records:
                from datetime import datetime, timedelta
                dt = datetime.strptime(date_str, "%Y-%m-%d")
                end = (dt + timedelta(days=30)).strftime("%Y-%m-%d")
                r = _get({"fundCode": fund_code, "pageIndex": 1, "pageSize": 30, "startDate": date_str, "endDate": end})
                data = _safe_lsjz_json(r)
                records = (data or {}).get("Data", {}).get("LSJZList", [])


                total = _lsjz_total_count(data)
                if records and total is not None and total > len(records):
                    last_page = -(-total // _LSJZ_PAGE_CAP)
                    try:
                        r2 = _get({"fundCode": fund_code, "pageIndex": last_page, "pageSize": 30, "startDate": date_str, "endDate": end})
                        tail = ((_safe_lsjz_json(r2) or {}).get("Data", {}) or {}).get("LSJZList", [])
                    except _RequestDenied:
                        raise
                    except Exception as e:  # noqa: BLE001 —— 末页失败退回首页末条
                        logger.warning("LJJZ fallback 末页(p%d)获取异常(%s %s): %s,退回首页末条", last_page, fund_code, date_str, e)
                        tail = []
                    if tail:
                        records = tail
                if records:
                    logger.info("LJJZ 精确日缺,落入 30 天 fallback: %s %s → %s", fund_code, date_str, records[-1].get("FSRQ"))
            if records:
                # eastmoney 按日期降序返回, records[-1] 是窗口内最早的记录(最接近 date_str)
                rec = records[-1]
                ljjz = rec.get("LJJZ")
                dwjz = rec.get("DWJZ")
                if ljjz and dwjz:
                    from decimal import Decimal
                    return Decimal(str(ljjz)), Decimal(str(dwjz))
        except _RequestDenied:
            return None
        except Exception as e:
            logger.warning("获取历史LJJZ异常(%s %s): %s", fund_code, date_str, e)
        return None

    def get_settle_nav(self, fund_code: str, date_str: str, *, session=None, on_request=None, report_mutual_gap=False,
                       raise_errors=False):
        """结算取价(v1.14.3):`date_str` 当天的官方单位净值,或「当天没有净值」的官方证据。→ (净值日, dwjz) 或 None。

          - 互认只返回精确日净值。主流程可用 report_mutual_gap 请求完整历史的缺日证据 MissingNav，
            它不携带可成交的价格。影子和即时交易缺价时仍返回 None。
          - 净值日 == date_str:当天的净值。
          - 净值日 >  date_str:官方数据确认当天没有净值(这只基金的非估值日),返回其后最早的净值日及其净值。
          - None:取不到 / 响应不合法 / 行数与 TotalCount 对不上 / 其后 `_SETTLE_NEXT_WINDOW_DAYS` 天内还没有净值。
            调用方保留重试,绝不换价。

        与 `get_ljjz_at_date`(分红修正用,取「附近」的净值,精确日没有就静默退到之后的日期)不同,这里不做近似。
        待结算买卖此前借用那个函数取多日 gap 的结算价:成交日没有净值时拿到的是之后某天的净值,却仍记在原成交日
        名下;窗口超过单页、末页又没取到时,拿到的还不是最早那天。这里两步都核对响应自带的 TotalCount
        (只认非负整数,0.5 / 1.5 这类一律不认):精确日那次要么恰好一行且 TotalCount=1,要么明确 0 条才去看之后的
        窗口;窗口那次必须一页取全、每行的日期都落在窗口内且互不重复、净值都读得出。
        `session` / `on_request` 与 `get_ljjz_at_date` 同一套(官净流影子逐请求限速;带 `on_request` 时不跟随重定向)。
        `raise_errors`(写权官净流用):请求失败、响应不合法或历史没取全时抛 `SettleNavError`,只有「净值确实还没有」
        和「被 `on_request` 限速挡下」才返回 None,调用方据此分开等待与故障。取价规则本身不变。
        """
        from datetime import datetime, timedelta

        def failed(why):
            if raise_errors:
                raise SettleNavError(why)
            return None

        if hk_mutual.is_mutual(fund_code):
            # 只用当日且无撤日疑点的同份额单价。没有记录不把其他净值日借作成交价。
            source = self.mutual_session if session is None else session
            if on_request is not None and not report_mutual_gap:
                price = hk_mutual.shadow_settlement_price(source, fund_code.strip(), date_str, on_request)
                return None if price is None else (date_str, price)
            # 正式取价(周期,或写权官净流带逐请求限速 `on_request`):完整历史 + 缺日证据。
            if on_request is not None:
                prices, stale = hk_mutual.history(source, fund_code.strip(), on_request=on_request)
            else:
                prices, stale = hk_mutual.history(source, fund_code.strip())
            if stale or not prices:
                return failed("互认历史净值没有取全")
            if date_str in prices:
                return date_str, Decimal(prices[date_str])
            # 首个可用净值之前可能是历史被截短，末日之后可能尚未披露，都不能据此判定缺日。
            if report_mutual_gap and (first := min(prices)) < date_str < (latest := max(prices)):
                from core.mutual_trades import MissingNav
                return MissingNav(date_str, first, latest, Decimal(prices[latest]))
            return None
        url = "https://api.fund.eastmoney.com/f10/lsjz"
        http = self.session if session is None else session

        def _get(params):
            headers = {**HEADERS, "Referer": "https://fund.eastmoney.com/"}
            if on_request is None:
                return http.get(url, params=params, headers=headers, timeout=8)
            if not on_request():
                raise _RequestDenied()
            resp = http.get(url, params=params, headers=headers, timeout=8, allow_redirects=False)
            if 300 <= int(getattr(resp, "status_code", 0) or 0) < 400:
                failed("上游要求跳转")
                raise _RequestDenied()
            return resp

        try:
            if not isinstance(date_str, str) or not _NAV_DATE_RE.fullmatch(date_str):
                return None
            start = datetime.strptime(date_str, "%Y-%m-%d")
            today = today_bjt().isoformat()
            if date_str > today:
                return None
            base = {"fundCode": fund_code, "pageIndex": 1, "pageSize": _LSJZ_PAGE_CAP, "startDate": date_str}
            rows, total = _lsjz_rows(_safe_lsjz_json(_get({**base, "endDate": date_str})))
            if rows is None:
                return failed("响应结构不合法")
            if rows:
                # 精确日:恰好一行、就是这一天、TotalCount 也是 1,才认
                if len(rows) != 1 or total != 1 or rows[0].get("FSRQ") != date_str:
                    return failed("当天的响应对不上")
                nav = _positive_nav(rows[0].get("DWJZ"))
                return (date_str, nav) if nav is not None else failed("当天的净值读不出")
            if total != 0:
                return failed("没有行却没有明说 0 条")      # 不当作「当天没有净值」
            end = min(today, (start + timedelta(days=_SETTLE_NEXT_WINDOW_DAYS)).strftime("%Y-%m-%d"))
            if end <= date_str:
                return None
            rows, total = _lsjz_rows(_safe_lsjz_json(_get({**base, "endDate": end})))
            if rows == [] and total == 0:
                return None      # 之后还没有净值
            if not rows or total is None or total != len(rows):
                return failed("之后的净值没有取全")
            earliest = None
            seen = set()
            for row in rows:
                day = row.get("FSRQ")
                nav = _positive_nav(row.get("DWJZ"))
                in_window = _iso_day(day) and date_str <= day <= end
                if not in_window or nav is None or day in seen:
                    return failed("之后的净值读不懂")      # 同一天出现两行时行数对得上 TotalCount 也不算取全
                seen.add(day)
                if earliest is None or day < earliest[0]:
                    earliest = (day, nav)
            return earliest
        except _RequestDenied:
            return None
        except SettleNavError:
            raise
        except Exception as e:  # noqa: BLE001 — 取不到按未知处理,调用方保留重试
            logger.warning("结算取价异常(%s %s): %s", fund_code, date_str, e)
            if raise_errors:
                raise SettleNavError(type(e).__name__) from e
            return None

    def get_nav_range(self, fund_code: str, start_date: str, end_date: str) -> list:
        """`get_nav_range_checked` 的只要记录版本(取不全时返回已取到的连续部分,行为同旧版)。"""
        return self.get_nav_range_checked(fund_code, start_date, end_date)[0]

    def get_nav_range_checked(self, fund_code: str, start_date: str, end_date: str) -> tuple[list, bool]:
        """取 [start_date, end_date] 区间的官方净值,**翻页取全**,升序返回 `([{"date","dwjz"}], 是否取全)`。

        v1.15.3(Review R1 / R2):「是否取全」= 没有页请求失败、每页响应都读得懂、TotalCount 是非负整数且取到的行数
        达到它(为 0 也算取全 —— 确实没有净值)、每一行的日期与单位净值都读得出(正的有限数)、日期不重复。
        任何一行被跳过都算没取全:定投对账会把游标推过它,那天就再也补不回来。

        境内定投对账用:某日有记录 = 该基金当日交易(生成买入),无记录 = 休市/停牌(跳过)。
        海外隔夜市场的 DCA 在途路径不调用本接口,改按 A 股交易日历预判扣款日。
        start_date / end_date 为 "YYYY-MM-DD"。

        **必须翻页**:若区间超过单页 pageSize(如 cron 停摆很久后的大 backlog),单页只返最近
        N 条会漏掉早期到期日;调用方据此推进游标会永久跳过那些定投买入(codex P2)。这里循环
        pageIndex 直到取尽(末页不足 pageSize)。任一页异常即停并返回**已取到的连续部分**,
        由上层 compute_planned 的连续性守门决定是否安全推进游标。
        """
        url = "https://api.fund.eastmoney.com/f10/lsjz"
        if hk_mutual.is_mutual(fund_code):
            return [], False
        # 注意:lsjz 对带 startDate 的请求**服务端把每页封顶 20 条**(忽略我们传的 pageSize),
        # 故不能用 `len(page)<pageSize` 判末页(会在第 1 页就误停);改用响应里的 TotalCount 翻页。
        max_pages = 60   # 60×20=1200 条兜底(够多年);纯防服务端异常下的死循环
        out = []
        total = None
        raw_count = 0
        prev_oldest = None
        complete = False
        skipped = False
        seen_dates = set()
        for page in range(1, max_pages + 1):
            params = {"fundCode": fund_code, "pageIndex": page, "pageSize": 200,
                      "startDate": start_date, "endDate": end_date}
            try:
                r = self.session.get(url, params=params, headers={**HEADERS, "Referer": "https://fund.eastmoney.com/"}, timeout=8)
                data = _safe_lsjz_json(r)
                if not isinstance(data, dict) or not isinstance(data.get("Data"), dict):
                    logger.warning("净值区间接口响应读不懂(%s %s~%s p%d)", fund_code, start_date, end_date, page)
                    break
                records = data["Data"].get("LSJZList", [])
                if not isinstance(records, list):
                    break
            except Exception as e:
                logger.warning("净值区间接口异常(%s %s~%s p%d): %s", fund_code, start_date, end_date, page, e)
                break
            if total is None:
                raw_total = data.get("TotalCount")
                if isinstance(raw_total, int) and not isinstance(raw_total, bool) and raw_total >= 0:
                    total = raw_total
                elif isinstance(raw_total, str) and re.fullmatch(r"[0-9]{1,9}", raw_total.strip()):
                    # 只认 1~9 位 ASCII 数字(Review R3 / R4:「²」.isdigit() 为真但 int() 抛;超长数字串 int() 也抛)
                    total = int(raw_total.strip())
                else:
                    total = None   # 读不出(含小数 / 负数 / 布尔):不算取全
            if not records:
                complete = total is not None and raw_count >= total and not skipped
                break
            page_oldest = None
            for rec in records:
                # 行先过类型与日期校验再参与比较(Review R4:非对象行、数字日期与字符串比较都会抛,不能绕过「没取全」)
                fsrq = rec.get("FSRQ") if isinstance(rec, dict) else None
                if not _iso_day(fsrq):
                    # 日期必须是规范的 YYYY-MM-DD 且是真实日期(Review R3:带空白、乱写的日期会被当成另一天,
                    # 定投把那天当休市跳过、游标推过去后就永久漏补)
                    skipped = True
                    continue
                if page_oldest is None or fsrq < page_oldest:
                    page_oldest = fsrq
                nav = _positive_nav(rec.get("DWJZ"))
                if nav is None or fsrq in seen_dates:
                    skipped = True
                    continue
                seen_dates.add(fsrq)
                out.append({"date": fsrq, "dwjz": nav})
            raw_count += len(records)
            # 进度守门:本页最旧日期没比上页更旧 → 服务端没按 pageIndex 翻页,停(防原地打转)
            if prev_oldest is not None and page_oldest is not None and page_oldest >= prev_oldest:
                break
            prev_oldest = page_oldest
            if total is not None and raw_count >= total:
                complete = not skipped
                break   # 已取尽 TotalCount
        # eastmoney 按日期降序返回,翻成升序便于游标向后推进
        out.sort(key=lambda x: x["date"])
        return out, complete

    def get_nav_full(
        self, fund_code: str, max_pages: int = 250, *, require_complete: bool = False,
        refetch_pages: bool | None = None, cache_result: bool = True,
        skip_cache_read: bool = False, policy: NavHistoryPolicy | None = None,
    ) -> list:
        """获取基金历史净值；``require_complete`` 时任一分页失败即返回空。

        v1.10.16(T37):保留「页号 → 返回记录」映射。并发阶段结束后按页核完整性(失败页 / 条数
        不符 / 非法日期 / 跨页重复日期),坏页数在 ``_NAV_FULL_REFETCH_MAX_PAGES`` 以内时对这些页
        **顺序重抓一次**,再整体重跑数量 / 日期唯一性守门;仍残缺则维持既有降级(宽松返部分且不缓存,
        严格返空)。``refetch_pages`` 为 None 时取 ``self.nav_refetch_pages``(有界影子 fetcher 关闭)。
        ``cache_result=False`` 供窄窗增量探测使用，避免它覆盖更深的进程内缓存。
        ``skip_cache_read=True`` 强制探测上游，不把进程缓存年龄叠加到调用方缓存年龄。
        ``policy`` 只给历史官净消费方(收益走势 / 收益日历)：改用专用 Session、连接/读取超时与
        预算内的有限重试(退避等待也计入预算)，总预算耗尽后不再发请求、剩余页按失败处理；None
        保持共享 SESSION 与 10s 超时。
        不叠加「整只基金重试」与「老基金降并发」。
        """
        # Check cache first —— v1.6.16:单元组 (records, ts, max_pages) 一次原子读,不再三次独立读
        now = time.time()
        # 这里的消费者按复权、分红、训练或收益日历解释历史。互认基金只开放原始单位净值图。
        if hk_mutual.is_mutual(fund_code):
            return []
        cached = None if skip_cache_read else self._nav_full_cache.get(fund_code)
        if cached is not None:
            cached_records, cached_ts, cached_pages = cached
            # v0.5.45:命中还需"已缓存的 max_pages >= 当前请求"。否则一旦校准用 max_pages=4 写入
            # (80 行),后续 monitor/snapshot 用 max_pages=250 调用会拿到旧的 80 行,缺数据。
            if now - cached_ts < self._NAV_FULL_CACHE_TTL and cached_pages >= max_pages:
                return cached_records

        url = "https://api.fund.eastmoney.com/f10/lsjz"
        headers = {**HEADERS, "Referer": "https://fund.eastmoney.com/"}

        def request_page(page):
            params = {"fundCode": fund_code, "pageIndex": page, "pageSize": 20}
            if policy is None:
                return self.session.get(url, params=params, headers=headers, timeout=10)
            return policy.get(url, params=params, headers=headers)

        try:
            r = request_page(1)
            data = _safe_lsjz_json(r) or {}
            try:
                total_count = int(data.get("TotalCount", 0))
            except (TypeError, ValueError, OverflowError):
                return []
            if total_count <= 0:
                return []
            total_pages = min((total_count + 19) // 20, max_pages)
            # v0.5.45:探针请求本身就是 page 1 全量,不再扔掉重新拉。AI 校准 43 只 × 1 次浪费 RT
            # 正好是被用户感受到的"慢"的一部分,这里省下 = 总 NAV HTTP 调用 -1/page。
            page_one_records = (data.get("Data") or {}).get("LSJZList", []) or []
            if (
                not isinstance(page_one_records, list)
                or not page_one_records
                or any(not isinstance(record, dict) for record in page_one_records)
            ):
                logger.warning("净值首分页响应与 TotalCount 不一致(%s),返回空且不缓存", fund_code)
                return []
        except NavHistoryBudgetExhausted:
            logger.info("get_nav_full(%s) 历史官净总预算已用完，未请求", fund_code)
            return []
        except Exception as e:
            logger.warning("获取总页数异常(%s): %s", fund_code, e)
            return []

        # v1.10.16(T37):按页保留返回记录(None = 该页抓取失败),完整性按页核、坏页可定位。
        pages: dict = {1: list(page_one_records)}

        def fetch_page(page):
            # page 范围已由首包 TotalCount 精确算出,因此每一页都应至少有一条；空页同样是
            # 上游响应不一致。返回 list = 成功；返回 None = 失败(异常 / 超限 / 空页)。
            # 区分二者,让上层据此判断序列是否完整(deep-audit:旧实现失败页静默返 [] 被当空页,
            # 残缺序列照常缓存 300s,消费方无法察觉)。
            try:
                # 总预算用完时 request_page 抛 NavHistoryBudgetExhausted：按失败页处理，严格调用方整只降级
                r = request_page(page)
                data = _safe_lsjz_json(r)
                if data is None:
                    return None
                records = (data or {}).get("Data", {}).get("LSJZList", [])
                if (
                    not isinstance(records, list)
                    or not records
                    or any(not isinstance(record, dict) for record in records)
                ):
                    return None
                return records
            except Exception as e:
                logger.debug("分页获取异常(%s p%s): %s", fund_code, page, e)
                return None

        # bounded submission:任意时刻最多 _NAV_FULL_PAGE_LIMIT 个任务在 GLOBAL_FETCH_POOL 中,
        # 完成一个再补一个。其他基金的请求可以即时进入池,不会被本次的 250 页排在后面。
        # v0.5.45:从 page 2 开始,page 1 已通过探针响应拿到。
        page_iter = iter(range(2, total_pages + 1))
        in_flight: dict = {}
        if in_global_fetch_worker():
            # 已在共享池工位里:向同池投分页再等待会自锁,就地顺序抓(None 仍表示失败页);
            # 迭代器随之耗尽,下面的并发提交自然跳过。
            for page in page_iter:
                pages[page] = fetch_page(page)
        for _ in range(_NAV_FULL_PAGE_LIMIT):
            try:
                page = next(page_iter)
            except StopIteration:
                break
            in_flight[GLOBAL_FETCH_POOL.submit(fetch_page, page)] = page
        while in_flight:
            done, _pending = wait(set(in_flight), return_when=FIRST_COMPLETED)
            for fut in done:
                pages[in_flight.pop(fut)] = fut.result()   # None = 该页抓取失败
                try:
                    page = next(page_iter)
                except StopIteration:
                    continue
                in_flight[GLOBAL_FETCH_POOL.submit(fetch_page, page)] = page

        # TotalCount 与日期唯一性双守门：上游忽略 pageIndex 时，每页都可能成功返回 page 1，
        # 总行数看似够但实际只有 20 个日期。此类响应同样是残缺序列，不能写缓存。
        # v1.10.16(T37):守门按页定位坏页 —— 失败页、条数与分页边界不符、非法日期、跨页重复日期
        # 涉及的页;坏页数在上限内就顺序重抓一次,再重核。不改守门本身。
        end_day = today_bjt().isoformat()
        bad_pages = _nav_full_bad_pages(pages, total_count, total_pages, end_day=end_day)
        if refetch_pages is None:
            refetch_pages = bool(self.nav_refetch_pages)
        if bad_pages and refetch_pages and len(bad_pages) <= _NAV_FULL_REFETCH_MAX_PAGES:
            for page in sorted(bad_pages):
                pages[page] = fetch_page(page)
            still_bad = _nav_full_bad_pages(pages, total_count, total_pages, end_day=end_day)
            logger.warning(
                "get_nav_full(%s) 并发分页残缺,顺序重抓 %d 页 %s → %s",
                fund_code, len(bad_pages), sorted(bad_pages),
                "已完整" if not still_bad else f"仍残缺 {sorted(still_bad)}",
            )
            bad_pages = still_bad
        page_failed = bool(bad_pages)  # v1.6.16:序列不完整 → 不写缓存
        all_records = [record for page in sorted(pages) for record in (pages[page] or [])
                       if isinstance(record, dict) and _iso_day(record.get("FSRQ")) and record["FSRQ"] <= end_day]

        # 由于并发乱序，需根据 FSRQ 重新排序
        all_records.sort(key=lambda x: x.get("FSRQ", ""), reverse=True)

        # v1.6.16(deep-audit):任一页失败 → 序列残缺,**不写缓存**(也不污染 300s TTL),
        # 让下次调用重试;宽松调用方可拿已取到的部分,业绩走势等严格调用方返回空。完整时才原子写单元组。
        if page_failed:
            if require_complete:
                logger.warning("get_nav_full(%s) 有分页抓取失败,严格模式返回空且不缓存(下次重试)", fund_code)
                return []
            logger.warning("get_nav_full(%s) 有分页抓取失败,返回部分数据且不缓存(下次重试)", fund_code)
        elif cache_result:
            self._nav_full_cache[fund_code] = (all_records, time.time(), max_pages)
        return all_records

    @staticmethod
    def _build_nav_series(records):
        """从净值记录构建 [{date, nav}] 序列（不修改原始 records）。
        优先用实际净值，缺失时从收益率反推。返回按日期升序排列的列表。"""
        sorted_recs = sorted(records, key=lambda x: x.get("FSRQ", ""))
        latest_nav = None
        for rec in reversed(sorted_recs):
            nav_str = rec.get("DWJZ")
            if nav_str and nav_str not in ("", "--"):
                try:
                    latest_nav = float(nav_str)
                    break
                except ValueError:
                    continue
        if latest_nav is None:
            return []
        nav_list = []
        current_nav = latest_nav
        for rec in reversed(sorted_recs):
            date_str = rec.get("FSRQ")
            if not date_str:
                continue
            nav_str = rec.get("DWJZ")
            if nav_str and nav_str not in ("", "--"):
                try:
                    actual_nav = float(nav_str)
                    nav_list.append({"date": date_str, "nav": actual_nav})
                    current_nav = actual_nav
                    continue
                except ValueError:
                    pass
            rate_str = rec.get("JZZZL")
            if rate_str and rate_str not in ("", "--"):
                try:
                    rate = float(rate_str) / 100
                    prev_nav = current_nav / (1 + rate) if rate != -1 else current_nav
                    nav_list.append({"date": date_str, "nav": prev_nav})
                    current_nav = prev_nav
                except ValueError:
                    continue
        nav_list.sort(key=lambda x: x["date"])
        return nav_list

    @staticmethod
    def _build_total_return_series(records):
        """构建含现金分红再投资的官方历史收益序列。

        普通日使用相邻单位净值精确相除；现金分红日使用
        ``(当日单位净值 + 每份现金分红) / 前一净值``。Eastmoney 会在份额折算日把
        ``FHFCZ`` 改装成折算比例并给出 ``FHFCBZ=106``，此时按份额折算复权；字段坏值才
        退到官网 ``JZZZL`` 日收益率。返回的 ``wealth`` 是任意起点为 1 的复权指数，
        调用方再以所选窗口基准日归一化；金额域不参与此函数。
        """
        def has_nonzero_event_value(value) -> bool:
            if value in (None, "", "--"):
                return False
            try:
                parsed = Decimal(str(value))
            except (ArithmeticError, TypeError, ValueError):
                return True
            return not parsed.is_finite() or parsed != 0

        by_date: dict[str, tuple[dict, Decimal, float, Decimal]] = {}
        for rec in records:
            if not isinstance(rec, dict):
                continue
            date_str = rec.get("FSRQ")
            nav_raw = rec.get("DWJZ")
            has_event = any(has_nonzero_event_value(rec.get(key)) for key in ("FHFCZ", "FHFCBZ"))
            if (
                not isinstance(date_str, str)
                or re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str) is None
                or nav_raw in (None, "", "--")
            ):
                if has_event:
                    logger.warning("基金复权事件缺日期或单位净值,整段按不可用处理")
                    return []
                continue
            try:
                date.fromisoformat(date_str)
                nav = Decimal(str(nav_raw))
            except (ArithmeticError, TypeError, ValueError):
                if has_event:
                    logger.warning("基金复权事件日期或单位净值非法(%r),整段按不可用处理", date_str)
                    return []
                continue
            nav_float = safe_finite(nav)
            if not nav.is_finite() or nav <= 0 or nav_float is None or nav_float <= 0:
                if has_event:
                    logger.warning("基金复权事件单位净值越界(%s),整段按不可用处理", date_str)
                    return []
                continue
            fold_marker = rec.get("FHFCBZ")
            fold_code = Decimal("0")
            if fold_marker not in (None, "", "--"):
                try:
                    fold_code = Decimal(str(fold_marker))
                except (ArithmeticError, TypeError, ValueError):
                    logger.warning("基金份额折算标记非法(%s),整段按不可用处理", date_str)
                    return []
                if not fold_code.is_finite() or fold_code < 0:
                    logger.warning("基金份额折算标记越界(%s),整段按不可用处理", date_str)
                    return []
                if fold_code not in (Decimal("0"), Decimal("106")):
                    logger.warning("基金份额折算标记未知(%s),整段按不可用处理", date_str)
                    return []
            by_date[date_str] = (rec, nav, nav_float, fold_code)

        ordered = sorted(by_date.items())
        if not ordered:
            return []

        wealth = Decimal("1")
        out = []
        prev_nav = None
        for date_str, (rec, nav, nav_float, fold_code) in ordered:
            daily_return = None
            event_kind = None
            cash_dividend = None
            share_multiplier = None
            if prev_nav is not None:
                factor = None
                is_share_conversion = fold_code == Decimal("106")
                if is_share_conversion:
                    event_kind = "share_conversion"
                    try:
                        conversion = Decimal(str(rec.get("FHFCZ")))
                        candidate = nav * conversion / prev_nav
                        if conversion.is_finite() and conversion > 0 and candidate > 0:
                            factor = candidate
                            share_multiplier = conversion
                    except (ArithmeticError, TypeError, ValueError):
                        factor = None
                    if factor is None:
                        rate_raw = rec.get("JZZZL")
                        try:
                            rate = Decimal(str(rate_raw))
                            candidate = Decimal("1") + rate / Decimal("100")
                            if rate.is_finite() and candidate > 0:
                                factor = candidate
                        except (ArithmeticError, TypeError, ValueError):
                            factor = None
                else:
                    cash_raw = rec.get("FHFCZ")
                    if cash_raw in (None, "", "--"):
                        cash = Decimal("0")
                    else:
                        try:
                            cash = Decimal(str(cash_raw))
                        except (ArithmeticError, TypeError, ValueError):
                            logger.warning("基金现金分红字段非法(%s),整段按不可用处理", date_str)
                            return []
                    if not cash.is_finite() or cash < 0:
                        logger.warning("基金现金分红字段越界(%s),整段按不可用处理", date_str)
                        return []
                    if cash > 0:
                        event_kind = "cash_dividend"
                        cash_dividend = cash
                    try:
                        factor = (nav + cash) / prev_nav
                    except ArithmeticError:
                        logger.warning("基金现金分红复权运算越界(%s),整段按不可用处理", date_str)
                        return []

                if factor is None or not factor.is_finite() or factor <= 0:
                    logger.warning("基金复权序列事件无法解析(%s),整段按不可用处理", date_str)
                    return []
                try:
                    wealth *= factor
                    daily_return = (factor - Decimal("1")) * Decimal("100")
                except ArithmeticError:
                    logger.warning("基金复权序列运算越界(%s),整段按不可用处理", date_str)
                    return []
                wealth_float = safe_finite(wealth)
                if wealth_float is None or wealth_float <= 0 or safe_finite(daily_return) is None:
                    logger.warning("基金复权序列数值越界(%s),整段按不可用处理", date_str)
                    return []

            out.append({
                "date": date_str,
                "nav": nav_float,
                "daily_return_pct": round(float(daily_return), 6) if daily_return is not None else None,
                "wealth": wealth,
                # 组合 TWR 内核消费的 Decimal 事实。下划线字段不会进入
                # get_nav_chart_data 的对外投影，避免金额域绕经 float，也避免复制
                # 现金分红 / 份额折算解析逻辑。
                "_nav_decimal": nav,
                "_event": event_kind,
                "_cash_dividend": cash_dividend,
                "_share_multiplier": share_multiplier,
            })
            prev_nav = nav
        return out

    @staticmethod
    def _subtract_calendar_months(value: date, months: int) -> date:
        """自然月回退并把月末夹到目标月最后一天（如 8/31 -> 2/28）。"""
        absolute = value.year * 12 + value.month - 1 - months
        year, month_zero = divmod(absolute, 12)
        month = month_zero + 1
        day = min(value.day, calendar.monthrange(year, month)[1])
        return date(year, month, day)

    @classmethod
    def _chart_target_date(cls, latest: date, days: int) -> date | None:
        months_by_days = {30: 1, 90: 3, 180: 6, 365: 12, 1095: 36}
        months = months_by_days.get(days)
        return cls._subtract_calendar_months(latest, months) if months is not None else None

    @staticmethod
    def _normalize_nav_revision(
        expected_date: str | None, expected_nav: str | None,
        expected_ljjz: str | None,
    ) -> tuple[str, str, str | None] | None:
        """仅接受完整官净日与正有限净值；未提供累计净值时不猜测。"""
        if not isinstance(expected_date, str) or not isinstance(expected_nav, str):
            return None
        try:
            parsed_date = date.fromisoformat(expected_date)
            if parsed_date.isoformat() != expected_date:
                return None
            nav = Decimal(expected_nav)
            ljjz = None if expected_ljjz in (None, "") else Decimal(expected_ljjz)
            if not nav.is_finite() or nav <= 0:
                return None
            if ljjz is not None and (not ljjz.is_finite() or ljjz <= 0):
                return None
        except (ArithmeticError, TypeError, ValueError):
            return None
        return expected_date, str(nav), str(ljjz) if ljjz is not None else None

    @staticmethod
    def _nav_records_match_official(
        records: list, expected_date: str | None, expected_nav: str | None,
        expected_ljjz: str | None,
    ) -> bool:
        """仅以同日官方日期、单位及累计净值确认历史已覆盖本轮官净。"""
        if not expected_date:
            return True
        if not records:
            return False
        latest = records[0]
        latest_date = latest.get("FSRQ", "")
        if not isinstance(latest_date, str) or latest_date < expected_date:
            return False
        if latest_date > expected_date:
            return True
        # monitor.get_actual_nav 对空 LJJZ 以 DWJZ 兜底；走势图按同一身份比较。
        for expected, actual_raw in (
            (expected_nav, latest.get("DWJZ")),
            (expected_ljjz, latest.get("LJJZ") or latest.get("DWJZ")),
        ):
            if expected is None:
                continue
            try:
                target = Decimal(str(expected))
                actual = Decimal(str(actual_raw))
                if not target.is_finite() or not actual.is_finite() or actual != target:
                    return False
            except (ArithmeticError, TypeError, ValueError):
                return False
        return True

    def _nav_chart_history_singleflight(
        self, fund_code: str, history_pages: int, *, cold: bool,
    ) -> list:
        """普通历史读取按基金串行；并发同窗口共用成败，下一次独立请求可重试。"""
        while True:
            with self._nav_chart_probe_lock:
                slot = self._nav_chart_bootstrap_inflight.get(fund_code)
                owner = slot is None
                if owner:
                    slot = Future()
                    self._nav_chart_bootstrap_inflight[fund_code] = slot
            if owner:
                records = []
                try:
                    records = self.get_nav_full(
                        fund_code, max_pages=history_pages, require_complete=True,
                    )
                    if cold and records:
                        with self._nav_chart_probe_lock:
                            self._nav_chart_probe_at[fund_code] = {
                                "next_at": time.monotonic() + 60, "misses": 0,
                            }
                except Exception as exc:
                    logger.warning("走势图完整历史读取失败(%s): %s", fund_code, exc)
                finally:
                    # 等待者共享本次失败，不能把过期旧缓存误当重试许可。
                    slot.set_result(records)
                    with self._nav_chart_probe_lock:
                        self._nav_chart_bootstrap_inflight.pop(fund_code, None)
                return records
            records = slot.result()
            if not records:
                return []
            cached = self._nav_full_cache.get(fund_code)
            if cached is not None:
                cached_records, cached_ts, cached_pages = cached
                if time.time() - cached_ts < self._NAV_FULL_CACHE_TTL and cached_pages >= history_pages:
                    return cached_records
            # 首链成功但页数不够或缓存过期，串行扩展；失败不得在本次并发链重抓。

    def get_nav_chart_data(
        self, fund_code: str, days: int = 90, max_pages: int | None = None,
        *, expected_date: str | None = None, expected_nav: str | None = None,
        expected_ljjz: str | None = None,
    ) -> dict:
        """获取复权业绩走势；官净修订与旧历史缓存不一致时先重抓。"""
        if hk_mutual.is_mutual(fund_code):
            revision = self._normalize_nav_revision(expected_date, expected_nav, None)
            day, nav = revision[:2] if revision else (None, None)
            prices, stale = hk_mutual.history(self.mutual_session, fund_code.strip(), day, nav)
            from core import mutual_history
            points = [{"date": d, "nav": Decimal(p)} for d, p in prices.items()]
            target = self._chart_target_date(date.fromisoformat(points[-1]["date"]), days) if points else None
            if target:
                idx = max((i for i, p in enumerate(points) if p["date"] <= target.isoformat()), default=0)
                points = points[idx:]
            progress = {"months": 0, "reports": 0, "remaining": 0, "pending_months": 0}
            if not stale and len(points) >= 2:
                rows = mutual_history.records(
                    self.mutual_session, fund_code.strip(), start=points[0]["date"],
                    expected_date=day, expected_nav=nav, chart_progress=progress,
                    deadline=time.monotonic() + 5,
                )
                view = mutual_history.chart_view(rows, fund_code.strip(), points, target)
                if view:
                    return {**view, "pending_batches": progress["remaining"],
                            "pending_months": progress["pending_months"]}
            return {
                "period_complete": False, "pending_batches": progress["remaining"],
                "pending_months": progress["pending_months"],
                "target_date": target.isoformat() if target else None,
                "nav_only": True, "nav_list": points, "count": len(points),
                "date_range": f"{points[0]['date']} ~ {points[-1]['date']}" if points else "",
                "history_refresh_failed": stale,
                "official_revision_matched": hk_mutual.matches(prices, day, nav),
            }
        # 普通窗口最多只需覆盖近 3 年，沿用 5,000 点上限；成立来单独放宽到 10,000 点
        # （约 40 个交易年），又不让默认近月请求平白多抓旧页。
        history_pages = max_pages if max_pages is not None else (500 if days == 0 else 250)
        revision = self._normalize_nav_revision(expected_date, expected_nav, expected_ljjz)
        if revision is None:
            # 无效或缺失身份走原有普通历史路径，不把查询错误误报成「官净待同步」。
            expected_date = expected_nav = expected_ljjz = None
        else:
            expected_date, expected_nav, expected_ljjz = revision
        cached = self._nav_full_cache.get(fund_code)
        cached_records = cached[0] if cached is not None else []
        history_refresh_failed = False
        if not cached_records or (cached is not None and cached[2] < history_pages):
            # 冷缓存与窗口扩容只读一次普通历史，不因官净身份追加浅探或深抓。
            records = self._nav_chart_history_singleflight(
                fund_code, history_pages, cold=True,
            )
        else:
            mismatch = revision is not None and not self._nav_records_match_official(
                cached_records, expected_date, expected_nav, expected_ljjz,
            )
            records = cached_records if mismatch else None
            if mismatch:
                # 锁内先预留本基金探测窗口；并发请求只读旧图，不重发浅探或深抓。
                now = time.monotonic()
                with self._nav_chart_probe_lock:
                    state = self._nav_chart_probe_at.get(fund_code) or {"next_at": 0.0, "misses": 0}
                    should_probe = (
                        fund_code not in self._nav_chart_inflight
                        and fund_code not in self._nav_chart_bootstrap_inflight
                        and now >= state["next_at"]
                    )
                    if should_probe:
                        self._nav_chart_inflight.add(fund_code)
                        self._nav_chart_probe_at[fund_code] = {
                            "next_at": now + 60, "misses": state["misses"],
                        }
                if should_probe:
                    misses = min(state["misses"] + 1, 5)
                    try:
                        # 先只取第一页，且不覆盖 monitor 使用的完整历史缓存。
                        latest_page = self.get_nav_full(
                            fund_code, max_pages=1, require_complete=True,
                            cache_result=False, skip_cache_read=True, refetch_pages=False,
                        )
                        if self._nav_records_match_official(
                            latest_page, expected_date, expected_nav, expected_ljjz,
                        ):
                            fetched = self.get_nav_full(
                                fund_code, max_pages=history_pages, require_complete=True,
                                skip_cache_read=True,
                            )
                            if fetched and self._nav_records_match_official(
                                fetched, expected_date, expected_nav, expected_ljjz,
                            ):
                                records = fetched
                                misses = 0
                    except Exception as exc:
                        logger.warning("走势图官净重验失败(%s): %s", fund_code, exc)
                    finally:
                        with self._nav_chart_probe_lock:
                            cooldown = 60 if misses == 0 else min(
                                600, 60 * 2 ** max(0, misses - 1),
                            )
                            self._nav_chart_probe_at[fund_code] = {
                                "next_at": time.monotonic() + cooldown,
                                "misses": misses,
                            }
                            self._nav_chart_inflight.discard(fund_code)
            if records is None:
                records = self._nav_chart_history_singleflight(
                    fund_code, history_pages, cold=False,
                )
                if not records:
                    # 普通过期刷新失败不擦除已完整缓存；身份是否匹配仍由下方逐字段判定。
                    # 响应带 history_refresh_failed,前端据此标明「显示缓存历史」。
                    records = cached_records
                    history_refresh_failed = bool(cached_records)
        revision_matched = self._nav_records_match_official(
            records, expected_date, expected_nav, expected_ljjz,
        )
        if not records:
            return {"nav_list": [], "date_range": "", "official_revision_matched": revision_matched}
        series = self._build_total_return_series(records)
        if not series:
            return {"nav_list": [], "date_range": "", "official_revision_matched": revision_matched}

        latest = date.fromisoformat(series[-1]["date"])
        target = self._chart_target_date(latest, days) if days else None
        start_index = 0
        period_complete = True
        if target is not None:
            eligible = [i for i, item in enumerate(series) if item["date"] <= target.isoformat()]
            if eligible:
                start_index = eligible[-1]
            else:
                period_complete = False
        selected = series[start_index:]
        base_wealth = selected[0]["wealth"]
        nav_list = []
        for i, item in enumerate(selected):
            try:
                return_pct = (item["wealth"] / base_wealth - Decimal("1")) * Decimal("100")
            except ArithmeticError:
                logger.warning("基金复权区间收益运算越界(%s),整段按不可用处理", item["date"])
                return {"nav_list": [], "date_range": "", "official_revision_matched": revision_matched}
            return_pct_float = safe_finite(return_pct)
            if return_pct_float is None:
                logger.warning("基金复权区间收益数值越界(%s),整段按不可用处理", item["date"])
                return {"nav_list": [], "date_range": "", "official_revision_matched": revision_matched}
            nav_list.append({
                "date": item["date"],
                "nav": item["nav"],
                "daily_return_pct": None if i == 0 else item["daily_return_pct"],
                "return_pct": round(return_pct_float, 6),
            })
        date_range = f"{nav_list[0]['date']} ~ {nav_list[-1]['date']}" if nav_list else ""
        return {
            "official_revision_matched": revision_matched,
            "history_refresh_failed": history_refresh_failed,
            "nav_list": nav_list,
            "date_range": date_range,
            "count": len(nav_list),
            "period_complete": period_complete,
            "target_date": target.isoformat() if target is not None else None,
        }

    @staticmethod
    def _build_ljjz_series(records):

        out = []
        for rec in records:
            date_str = rec.get("FSRQ")
            ljjz_str = rec.get("LJJZ")
            if not date_str or not ljjz_str or ljjz_str in ("", "--"):
                continue
            try:
                out.append({"date": date_str, "ljjz": float(ljjz_str)})
            except ValueError:
                continue
        out.sort(key=lambda x: x["date"])
        return out

    def calc_returns(self, fund_code: str) -> dict:
        """计算各周期收益率"""
        records = self.get_nav_full(fund_code, max_pages=250)
        if not records:
            return {}
        nav_list = self._build_nav_series(records)
        if len(nav_list) < 2:
            return {}
        latest_date = datetime.strptime(nav_list[-1]["date"], "%Y-%m-%d")
        latest_nav = nav_list[-1]["nav"]
        result = {"latest_nav": latest_nav, "latest_date": nav_list[-1]["date"]}
        periods = {"近1月": 30, "近3月": 90, "近6月": 180, "近1年": 365}
        for period_name, days in periods.items():
            target_date = latest_date - timedelta(days=days)
            target_str = target_date.strftime("%Y-%m-%d")
            closest = None
            for item in nav_list:
                if item["date"] <= target_str:
                    closest = item
            if closest:
                return_pct = (latest_nav - closest["nav"]) / closest["nav"] * 100
                result[period_name] = round(return_pct, 2)
            else:
                first_date = datetime.strptime(nav_list[0]["date"], "%Y-%m-%d")
                actual_days = (latest_date - first_date).days
                result[period_name] = f"数据不足(仅{actual_days}天)"
        return result

    def fetch_quotes_snapshot(self, qt_codes, *, executor, deadline, session=None,
                              price_timeout: float = STREAM_PRICE_TIMEOUT,
                              price_admission=None) -> dict:
        '行情热流的**一轮**抓取:prices 分批并发 + 跨轮有界准入 + 硬 deadline。'
        sess = STREAM_SESSION if session is None else session
        qt_list = sorted(qt_codes or ())
        batches = [qt_list[i:i + 50] for i in range(0, len(qt_list), 50)]
        prices: dict = {}
        covered_qt: set = set()
        prices_complete = True
        pending: dict = {}

        for batch in batches:
            if price_admission is not None and not price_admission.try_acquire():
                # ☠ 跨轮额度满 = 池里已经有 `limit` 个还没跑完的任务。**立刻**放弃本次提交:
                #    不等待信号量(那会把等待搬进 worker,一样堵),也不把任务塞进无界队列。
                #    本轮如实上报 incomplete,下一拍额度腾出来自然会重问。
                prices_complete = False
                continue
            try:
                future = executor.submit(self._request_price_batch, batch, session=sess, timeout=price_timeout)
            except RuntimeError:                     # 池已 shutdown(stop 与本轮竞争)
                if price_admission is not None:
                    price_admission.release()
                prices_complete = False
                continue
            if price_admission is not None:
                # 归还时机是 future **真完成或被取消**,不是本轮结束 —— 被 deadline 放弃的
                # 任务还在占着工位/队列,额度必须跟着它走,否则跨轮上限形同虚设。
                future.add_done_callback(lambda _f, _a=price_admission: _a.release())
            pending[future] = batch

        while pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            done, _pending = wait(list(pending), timeout=remaining, return_when=FIRST_COMPLETED)
            if not done:
                break
            for future in done:
                batch = pending.pop(future)
                try:
                    batch_result, ok = future.result()
                except Exception as e:               # noqa: BLE001 — 单批异常不拖累其它批
                    logger.debug("行情热流单任务异常: %s", e)
                    prices_complete = False
                    continue
                if ok:
                    prices.update(batch_result)
                    covered_qt.update(batch)
                else:
                    prices_complete = False

        if pending:
            prices_complete = False                  # deadline 到点仍有批次在途
        return {
            "prices": prices,
            "covered_qt": frozenset(covered_qt),
            "prices_complete": prices_complete,
        }

    PURCHASE_RATE_TTL_SECONDS = 86400
    PURCHASE_RATE_MISS_TTL_SECONDS = 600

    def fetch_purchase_source_rate(self, fund_code, *, session=None):
        """v1.12.26:第一档原申购费率(未打折)—— 天天基金移动端 `FundBaseTypeInformation` 的 `SOURCERATE`
        ("1.20%" → Decimal("0.012"));渠道折扣在 `core.purchase_fee` 里换算。

        - 只用于买入默认费率(弹窗预填 / 没填费率的买入 / 定投脚本),不在页面热路径上调用;
        - 不挂自动重试(`STREAM_SESSION`),连接 3.05 s / 读取 4 s;响应 > 64 KB、`FCODE` 对不上、字段缺失或越界
          一律当取不到;
        - 成功按代码缓存 24 h(费率极少变动),取不到缓存 10 分钟(上游异常期间反复打开弹窗不连续出网)。
        返回 Decimal 或 None。"""
        code = fund_code.strip() if isinstance(fund_code, str) else ""
        if not is_simple_fund_code(code):
            return None
        now = time.time()
        hit, rate = self._purchase_rate_cached(code, now)
        if hit:
            return rate
        from core.purchase_fee import parse_percent_rate   # 延迟导入:purchase_fee 只依赖 config
        rate = None
        try:
            r = (session or STREAM_SESSION).get(
                "https://fundmobapi.eastmoney.com/FundMApi/FundBaseTypeInformation.ashx",
                params={"FCODE": code, "deviceid": "Wap", "plat": "Wap", "product": "EFund", "version": "2.0.0"},
                headers={**HEADERS, "Referer": "https://fund.eastmoney.com/"},
                timeout=(3.05, 4),
            )
            if r.status_code == 200 and len(r.content) <= 64 * 1024:
                data = r.json()
                body = data.get("Datas") if isinstance(data, dict) else None
                if isinstance(body, dict) and body.get("FCODE") == code:
                    rate = parse_percent_rate(body.get("SOURCERATE"))
        except Exception as e:  # noqa: BLE001 — 取不到即回落默认费率，不影响买入
            logger.debug("FundBaseTypeInformation 异常(%s): %s", code, e)
        if rate is None:
            logger.info("申购原费率未取到(%s),默认费率回落", code)
        self._purchase_rate_cache[code] = {"rate": rate, "ts": now}
        return rate

    def _purchase_rate_cached(self, code, now):
        """缓存内结论 → (命中与否, 原费率或 None);成功 24 h、取不到 10 分钟。"""
        cached = self._purchase_rate_cache.get(code)
        if cached is None:
            return False, None
        ttl = (self.PURCHASE_RATE_TTL_SECONDS if cached["rate"] is not None
               else self.PURCHASE_RATE_MISS_TTL_SECONDS)
        if now - cached["ts"] >= ttl:
            return False, None
        return True, cached["rate"]

    def peek_purchase_source_rate(self, fund_code):
        """只读进程内缓存、绝不出网 → (命中与否, 原费率或 None);命中包括「取不到」的短缓存。
        买入服务用它判断显式费率是否就是弹窗预填的默认值(来源标注),不影响金额。"""
        code = fund_code.strip() if isinstance(fund_code, str) else ""
        if not is_simple_fund_code(code):
            return False, None
        return self._purchase_rate_cached(code, time.time())

    REDEEM_SCHEDULE_TTL_SECONDS = 86400
    REDEEM_SCHEDULE_MISS_TTL_SECONDS = 600

    def fetch_redeem_schedule(self, fund_code, *, session=None):
        """赎回费率表 —— 天天基金移动端 `FundRateInfo` 的 `sh` 阶梯，解析见 `core.redeem_fee.parse_redeem_schedule`。

        - 只在卖出没填赎回费率时调用(资金锁外),不在页面热路径上调用;
        - 参数 / UA / Referer 与 `FundBaseTypeInformation` 相同；不挂自动重试(`STREAM_SESSION`),连接 3.05 s /
          读取 4 s;响应 > 64 KB、非 200、`ErrCode ≠ 0`、结构不符或阶梯解析不出一律当取不到;
        - 响应不带 FCODE,无法按代码核对身份，只做结构自检(阶梯从 0 天起连续、末档开放、费率 ∈ [0, 5%]);
        - 成功按代码缓存 24 h,取不到缓存 10 分钟。
        返回 `RedeemSchedule` 或 None。"""
        code = fund_code.strip() if isinstance(fund_code, str) else ""
        if not is_simple_fund_code(code):
            return None
        now = time.time()
        hit, schedule = self._redeem_schedule_cached(code, now)
        if hit:
            return schedule
        from core.redeem_fee import parse_redeem_schedule   # 延迟导入:redeem_fee 只依赖 money / purchase_fee
        schedule = None
        try:
            r = (session or STREAM_SESSION).get(
                "https://fundmobapi.eastmoney.com/FundMApi/FundRateInfo.ashx",
                params={"FCODE": code, "deviceid": "Wap", "plat": "Wap", "product": "EFund", "version": "2.0.0"},
                headers={**HEADERS, "Referer": "https://fund.eastmoney.com/"},
                timeout=(3.05, 4),
            )
            if r.status_code == 200 and len(r.content) <= 64 * 1024:
                data = r.json()
                if isinstance(data, dict) and data.get("ErrCode") == 0:
                    schedule = parse_redeem_schedule(data.get("Datas"))
        except Exception as e:  # noqa: BLE001 — 取不到即按通用费率档估算，不影响卖出
            logger.debug("FundRateInfo 异常(%s): %s", code, e)
        if schedule is None:
            logger.info("赎回费率表未取到(%s),卖出按通用费率档估算", code)
        self._redeem_schedule_cache[code] = {"schedule": schedule, "ts": now}
        return schedule

    def _redeem_schedule_cached(self, code, now):
        """缓存内结论 → (命中与否, 费率表或 None);成功 24 h、取不到 10 分钟。"""
        cached = self._redeem_schedule_cache.get(code)
        if cached is None:
            return False, None
        ttl = (self.REDEEM_SCHEDULE_TTL_SECONDS if cached["schedule"] is not None
               else self.REDEEM_SCHEDULE_MISS_TTL_SECONDS)
        if now - cached["ts"] >= ttl:
            return False, None
        return True, cached["schedule"]

    def peek_redeem_schedule(self, fund_code):
        """只读进程内缓存、绝不出网 → (命中与否, 费率表或 None);命中包括「取不到」的短缓存。"""
        code = fund_code.strip() if isinstance(fund_code, str) else ""
        if not is_simple_fund_code(code):
            return False, None
        return self._redeem_schedule_cached(code, time.time())

    def search_funds(self, keyword: str, limit: int = 10) -> list:
        """按关键字(code 或名字片段)搜基金。借 x2rr/funds 用法,走天天基金 fundsuggest 接口。

        返回 [{code, name, category, nav?, nav_date?}],最多 limit 条,只含场外可申购的基金(场内 ETF /
        封闭式与股票、债券等非基金结果过滤掉;category 为基金类型;nav / nav_date 为上游自带的最新
        官方单位净值与净值日,缺失时不带)。失败返回 []。
        - 关键字会 strip,空字符串直接 []
        - 上游响应大小硬上限 256KB,挡劫持/降级返回超大 body
        - 不缓存查询词；人民币互认份额按香港目录核实身份，目录快照跨请求共用。
        """
        kw = (keyword or "").strip()
        if not kw:
            return []
        if hk_mutual.catalog_query(kw):
            return hk_mutual.search_page(self.mutual_session, kw, max(1, limit))[0]
        url = "https://fundsuggest.eastmoney.com/FundSearch/api/FundSearchAPI.ashx"
        try:
            r = self.session.get(
                url,
                params={"m": 1, "key": kw, "_": int(time.time() * 1000)},
                headers={**HEADERS, "Referer": "https://fund.eastmoney.com/"},
                timeout=5,
            )
            if len(r.content) > 256 * 1024:
                logger.warning("fundsuggest 响应过大(%d 字节),丢弃", len(r.content))
                return []
            data = r.json()
        except Exception as e:
            logger.debug("fundsuggest 异常(%s): %s", kw, e)
            return []
        # 上游 JSON 顶层不是对象(数组 / 字符串 / 数字等)或 Datas 不是列表时按无结果处理，
        # 不让整次搜索失败。
        items = data.get("Datas") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return []
        out = []
        mutual = None
        for it in items:
            if len(out) >= max(1, limit):
                break
            if not isinstance(it, dict):
                continue
            code = str(it.get("CODE") or "").strip()
            name = str(it.get("NAME") or "").strip()
            if hk_mutual.is_mutual(code):
                if str(it.get("CATEGORY")) == "780":
                    if mutual is None:
                        mutual = hk_mutual.catalog(self.mutual_session)
                    match = hk_mutual.search_item(mutual.get(code))
                    if match and not any(r["code"] == code for r in out):
                        out.append(match)
                continue
            info = it.get("FundBaseInfo")
            # 只收场外可申购的基金：股票 / 债券 / 期权等非基金结果没有 FundBaseInfo;场内 ETF
            # 与封闭式(代码 15/5 开头)没有场外最低申购额 MINSG。LOF 可场外申购(MINSG 有值),保留。
            if not code or not name or not isinstance(info, dict):
                continue
            if code.startswith(("15", "5")) and not str(info.get("MINSG") or "").strip():
                continue
            # 分类优先给基金类型(如「指数型-海外股票」),比上游统一的「基金」更有信息量。
            category = str(info.get("FTYPE") or it.get("CATEGORYDESC") or "").strip()
            out.append({"code": code, "name": name, "category": category, **_search_result_nav(info)})
        return out

    def get_fund_holdings(self, fund_code: str) -> dict:
        """前十大持仓股票披露。借 x2rr/funds 用法,走天天基金移动端 FundMNInverstPosition。

        返回 {stocks: [...], fetch_status, source_count, parsed_count}(可选 report_date)。
        stocks 行:{code, name, industry, position_pct, change, change_type, newtexch, texch}。

        v1.9.40 UI-COPY:披露口径三字段 —— 消费方(详情抽屉「前十重仓」)此前只能拿
        ``len(stocks)`` 猜"为什么只有 N 只",把"上游只披露这么多""解析丢了几行"
        "这次压根没取到"混成同一句。三态各自可判:
          - ``fetch_status``:``ok``(上游给出本批披露,哪怕 0 行)/ ``throttled``
            (Success=false,风控或暂无数据)/ ``unavailable``(代码不合法、请求异常、
            响应过大、JSON 解析失败)。
          - ``source_count``:上游本批披露的原始行数。
          - ``parsed_count``:通过字段校验、真正进 stocks 的行数(≤ source_count;
            差值 = 缺代码/缺简称等被丢弃的行)。
        非 ok 时两个计数恒为 0。旧进程缓存里的 payload 可能没有这三个键,消费方按缺失兜底。
        - 该接口披露的是季报/半年报,几个月一更,值得做日级缓存挡风控+加速
        - 实测必须用 iPhone UA + appType=ttjj 才不触发"网络繁忙"风控,
          Chrome UA(全局 HEADERS)会被直接拒,见提交时实网联调记录
        - 字段口径:GPDM 股票代码、GPJC 股票简称、JZBL 占净值比、
          PCTNVCHG 较上期变动百分点、PCTNVCHGTYPE 增持/减持、INDEXNAME 行业归属
        - 失败返回空 stocks + 非 ok 的 fetch_status;单只季报,每天打一次足够
        """
        code = (fund_code or "").strip()
        if not is_simple_fund_code(code):
            # 走 HTTP 路由时 code 已过 _normalize_code,这里主要挡内部/脚本直调。
            return _holdings_failure("unavailable")
        # {data, ts};命中 24h 内的缓存直接返回
        cache_key = f"holdings:{code}"
        cached = self._holdings_cache.get(cache_key)
        now = time.time()
        if cached and now - cached["ts"] < 86400:
            return cached["data"]
        if hk_mutual.is_mutual(code):
            from core.mutual_holdings import monthly_holdings

            result = monthly_holdings(self.mutual_session, code)
            if result is None:
                return _holdings_failure("unavailable")
            self._holdings_cache[cache_key] = {"data": result, "ts": now}
            return result
        url = "https://fundmobapi.eastmoney.com/FundMNewApi/FundMNInverstPosition"
        ua_iphone = "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) AppleWebKit/605.1.15"
        try:
            r = self.session.get(
                url,
                params={
                    "FCODE": code,
                    "deviceid": "a1",
                    "plat": "Iphone",
                    "product": "EFund",
                    "version": "6.2.8",
                    "appType": "ttjj",
                },
                headers={"User-Agent": ua_iphone, "Referer": "https://fund.eastmoney.com/"},
                timeout=8,
            )
            if len(r.content) > 256 * 1024:
                logger.warning("FundMNInverstPosition 响应过大(%d 字节),丢弃", len(r.content))
                return _holdings_failure("unavailable")
            data = r.json()
        except Exception as e:
            logger.debug("FundMNInverstPosition 异常(%s): %s", code, e)
            return _holdings_failure("unavailable")
        if not isinstance(data, dict):
            logger.info("FundMNInverstPosition 响应结构异常(%s): 顶层非对象", code)
            return _holdings_failure("unavailable")
        if not data.get("Success", True):
            # 上游限流时返回 {Success:false, ErrMsg:"网络繁忙"};不缓存空,留待下次重试
            logger.info("FundMNInverstPosition 风控/无数据(%s): %s", code, (data or {}).get("ErrMsg"))
            return _holdings_failure("throttled")
        raw_body = data.get("Datas")
        body = {} if raw_body is None else raw_body
        if not isinstance(body, dict):
            logger.info("FundMNInverstPosition 响应结构异常(%s): Datas 非对象", code)
            return _holdings_failure("unavailable")
        items = body.get("fundStocks") or []
        if not isinstance(items, list):
            # Success=true 只说明请求完成；核心列表变成对象/字符串仍是 schema 异常，
            # 不能对用户谎报成「本期正常 0 条披露」。
            logger.info("FundMNInverstPosition 响应结构异常(%s): fundStocks 非列表", code)
            return _holdings_failure("unavailable")
        stocks = []
        for it in items:
            if not isinstance(it, dict):
                continue
            stk_code = (it.get("GPDM") or "").strip()
            stk_name = (it.get("GPJC") or "").strip()
            if not stk_code or not stk_name:
                continue
            # v1.9.26:本文件其余 float() 吃的都是**文本切片**(溢出只得 inf 不抛),
            # 唯独这里是 r.json() 出来的值 —— JSON 整数字面量 → Python int → OverflowError。
            # 上游 catch-all 只包到 `data = r.json()` 为止,这两行在它外面,原先无保护。
            try:
                pos_pct = float(it.get("JZBL") or 0)
            except (TypeError, ValueError, OverflowError):
                pos_pct = 0.0
            try:
                chg = float(it.get("PCTNVCHG") or 0)
            except (TypeError, ValueError, OverflowError):
                chg = 0.0
            stocks.append({
                "code": stk_code,
                "name": stk_name,
                "industry": (it.get("INDEXNAME") or "").strip(),
                "position_pct": round(pos_pct, 2),
                "change": round(chg, 2),
                "change_type": (it.get("PCTNVCHGTYPE") or "").strip(),
                # 市场字段是报价身份真源。特别是韩股六位数字与深市代码同形，
                # 显式 ``--/--`` 必须一路保留到 quote adapter 后 fail closed。
                "newtexch": _holding_exchange_code(it.get("NEWTEXCH")),
                "texch": _holding_exchange_code(it.get("TEXCH")),
            })
        # T49(v1.10.17):整批市场元数据缺失只告警 + 打标,取值与 fail-closed 行为不变。
        exchange_meta_missing = _holding_exchange_meta_missing(stocks)
        if exchange_meta_missing:
            _warn_holding_exchange_meta_missing(code, stocks, now)
        # 借鉴 x2rr/funds:持仓行带"股票当日实时涨跌幅"。v1.8.x 起 quote adapter 识别 A/HK/US,
        # 并带单轮预算 + TTL,供后续 holding_top10 影子候选复用。
        self._merge_holding_quotes(stocks)
        # 上游 Expansion 是本批重仓披露的报告期截止日（实测 YYYY-MM-DD）。
        # 只接受闭合日期格式，避免把错误提示/版本号冒充报告期。
        report_date = (data or {}).get("Expansion")
        if not isinstance(report_date, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", report_date.strip()):
            report_date = None
        result = {
            "stocks": stocks,
            "fetch_status": "ok",
            "source_count": len(items),
            "parsed_count": len(stocks),
        }
        if report_date:
            result["report_date"] = report_date.strip()
        if exchange_meta_missing:
            # 消费方(详情抽屉 / 诊断)可据此解释「为什么整批没报价」;缺键 = 正常。
            result["exchange_meta_missing"] = True
        # status=ok 已明确区分于限流/异常；正常 0 行同样缓存 24h，避免每次打开详情
        # 都重打几个月才更新一次的披露接口。失败分支仍不缓存，保留立即重试能力。
        self._holdings_cache[cache_key] = {"data": result, "ts": now}
        return result

    def _merge_holding_quotes(self, stocks, *, mark_fresh=False, extra_identity=None):
        """把 get_holding_stock_quotes(15min TTL + 单轮预算)的行情字段合并进持仓行(原地)。

        get_fund_holdings 首次取数时调用;get_fund_holdings_fresh 对 24h 缓存的行拷贝再调用
        (v1.8.14 codex P2:两处必须同一段合并逻辑,否则字段口径漂移)。失败静默降级 —— 行情
        字段缺失由消费方(holding_basket missing_quote / UI 显示 —)自行兜底。

        monitor 专用的 ``mark_fresh`` 路径必须先清掉 24h 披露缓存里冻结的行情字段；本轮没有
        成功重取的腿按缺报价/0 贡献处理，不能让“60% 已刷新 + 40% 昨日旧值”混成可选候选。
        普通详情入口仍保留缓存行情，不受这个内部新鲜度契约影响。

        ``extra_identity``(默认 None)只由 holding_top10_v2 影子经 ``holding_rows_with_identity_overrides``
        传入;取报价与合并前重验两处走同一个 ``_holding_row_identity``,默认路径逐字不变。"""
        if mark_fresh:
            for stock in stocks:
                # 新版披露行带权威 exchange metadata：先清旧 identity 再重算，确保
                # 显式 unknown 不会沿用旧版按代码形状猜出的 CN 身份。legacy/测试行
                # 没有 metadata 时保留既有 identity，只清行情字段。
                if "newtexch" in stock or "texch" in stock:
                    for key in ("market", "quote_code", "currency"):
                        stock.pop(key, None)
                for key in (
                    "quote_status", "change_pct", "change_today", "price_today",
                    "quote_date", "quote_time",
                    "_quote_refreshed", "_quote_refresh_ts",
                ):
                    stock.pop(key, None)
        try:
            quotes = (
                self.get_holding_stock_quotes(stocks, extra_identity=extra_identity)
                if extra_identity else self.get_holding_stock_quotes(stocks)
            )
            refresh_ts = time.time()
            for s in stocks:
                info = quotes.get(s["code"])
                if not info:
                    continue
                # quotes 为兼容既有调用仍按 raw code 索引；极端情况下同一全球篮子可同时
                # 披露两个市场的同码证券。合并前重验 authoritative identity，防 unknown
                # 行误捡到同码 CN/HK/US 行的报价。
                if "newtexch" in s or "texch" in s:
                    expected, _spec = _holding_row_identity(s, extra_identity)
                    if not expected or info.get("quote_code") != expected["quote_code"]:
                        continue
                for key in ("market", "quote_code", "currency", "quote_status"):
                    if info.get(key):
                        s[key] = info[key]
                if info.get("change_pct") is not None:
                    s["change_pct"] = round(float(info.get("change_pct") or 0), 2)
                    s["change_today"] = s["change_pct"]  # backward-compatible UI field
                if info.get("price_today") is not None:
                    s["price_today"] = round(float(info.get("price_today") or 0), 4)
                if info.get("quote_date"):
                    s["quote_date"] = info["quote_date"]
                if info.get("quote_time"):
                    s["quote_time"] = info["quote_time"]
                if mark_fresh and info.get("change_pct") is not None and info.get("quote_date"):
                    s["_quote_refreshed"] = True
                    s["_quote_refresh_ts"] = refresh_ts
        except Exception as e:
            logger.debug("持仓股票实时行情合并失败: %s", e)

    def holding_rows_with_identity_overrides(self, stocks, overrides) -> list[dict]:
        """holding_top10_v2 影子的篮子行(Review R1 P2-1):在 raw **已合并本轮行情**的持仓行拷贝上,只为命中
        覆盖表的 ``--/--`` 行补日韩报价;入参 ``stocks`` 不被修改。

        - 其它行原样沿用 raw 的行情字段与新鲜度标记,不重取披露、不重取报价;
        - 命中行经 ``_merge_holding_quotes(..., extra_identity=overrides)`` 最多发一次 identity-checked 请求
          (``holding_v2_quote_session`` 无重试 + ``HOLDING_V2_QUOTE_TIMEOUT``),校验未过同 TTL 负缓存;
        - 没有命中行时零网络。耗时上界 = 一次请求的超时,v2 的慢 / 异常不会传给 raw。"""
        if not isinstance(stocks, list):
            return []
        rows = [dict(s) for s in stocks if isinstance(s, dict)]
        targets = [row for row in rows if _holding_override_spec(row, overrides) is not None]
        if targets:
            self._merge_holding_quotes(targets, mark_fresh=True, extra_identity=overrides)
        return rows

    def get_fund_holdings_fresh(self, fund_code: str) -> dict:
        """持仓披露走 24h 缓存,但行情字段按 15min TTL **重新合并**(v1.8.14 codex P2)。

        get_fund_holdings 的 24h 缓存里冻结的是首次取数时刻的 change_pct/quote_date ——
        盘中直接消费会让 model_shadow 配到 stale 行情(重启/缓存失效后的第一笔行情用一整天)。
        本入口返回行**拷贝**再合并新行情:不改缓存对象(基金详情路由并发读同一 payload),
        get_holding_stock_quotes 自带 15min TTL,高频调用不放大第三方请求。monitor 影子路径专用。"""
        base = self.get_fund_holdings(fund_code)
        stocks = [dict(s) for s in (base.get("stocks") or [])]
        if stocks:
            self._merge_holding_quotes(stocks, mark_fresh=True)
        result = {"stocks": stocks}
        # v1.9.40:披露口径三字段跟着行一起透出 —— 本入口只重合并行情,不重取披露,
        # 计数/状态必须沿用 base(旧进程缓存无这些键时按缺失兜底,不自己编)。
        for key in ("fetch_status", "source_count", "parsed_count", "report_date"):
            if base.get(key) is not None:
                result[key] = base[key]
        return result

    def resolve_csi_total_return_index(self, qt_code: str) -> dict | None:
        """domestic 价格指数锚 -> 中证官网人民币全收益指数；失败不猜。

        官网成功响应但没有可唯一确认的衍生项时短缓存 miss，避免非中证锚每次打开图表
        都重复请求；网络、超限、JSON 或响应结构异常不缓存，下一次仍可立即重试。
        """
        known = known_csi_total_return_index(qt_code)
        if known is not None:
            return known
        price_code = csi_price_code_from_qt(qt_code)
        if price_code is None:
            return None
        cached = self._csi_derivative_cache.get(price_code)
        if cached is not None:
            return dict(cached)
        now = time.time()
        miss_ts = self._csi_derivative_miss_cache.get(price_code)
        if miss_ts is not None and now - miss_ts < self._CSI_DERIVATIVE_MISS_CACHE_TTL:
            return None
        try:
            r = self.session.get(
                "https://www.csindex.com.cn/csindex-home/perf/get-derivative-index",
                params={"indexCode": price_code},
                headers=HEADERS,
                timeout=8,
            )
            payload = _safe_sized_json(
                r, max_bytes=_CSI_DERIVATIVE_MAX_BYTES, source="中证衍生指数",
            )
        except requests.RequestException as e:
            logger.debug("中证全收益指数解析异常(%s): %s", price_code, e)
            return None
        if payload is None or not isinstance(payload.get("data"), list):
            return None
        item = select_csi_total_return_index(price_code, payload["data"])
        if item is not None:
            self._csi_derivative_cache[price_code] = item
            return dict(item)
        if payload.get("success") is True and payload.get("code") == "200":
            self._csi_derivative_miss_cache[price_code] = time.time()
        return None

    def get_csi_index_history(self, index_code: str, start: str, end: str) -> dict:
        """中证官网指数历史，返回 ``{name, points:[{date, close}]}``。

        ``start/end`` 严格为 YYYY-MM-DD；host 固定且 indexCode 过字符白名单，避免调用方
        把任意输入拼进 URL。官网响应偶见周末复制上一交易日的行，这里只保留工作日并按日
        去重，防周末伪点进入共同日期比较。
        """
        if not is_valid_csi_index_code(index_code):
            return {"name": "", "points": []}
        if not (
            isinstance(start, str)
            and isinstance(end, str)
            and re.fullmatch(r"\d{4}-\d{2}-\d{2}", start)
            and re.fullmatch(r"\d{4}-\d{2}-\d{2}", end)
        ):
            return {"name": "", "points": []}
        try:
            start_date = date.fromisoformat(start)
            end_date = date.fromisoformat(end)
        except (TypeError, ValueError):
            return {"name": "", "points": []}
        if start_date > end_date or (end_date - start_date).days > 15000:
            return {"name": "", "points": []}

        cache_key = f"{index_code}_{start}_{end}"
        now = time.time()
        cached = self._csi_history_cache.get(cache_key)
        if cached is not None:
            cached_data, cached_ts = cached
            if now - cached_ts < self._CSI_HISTORY_CACHE_TTL:
                return {
                    "name": cached_data["name"],
                    "points": [dict(point) for point in cached_data["points"]],
                }
        try:
            r = self.session.get(
                "https://www.csindex.com.cn/csindex-home/perf/index-perf",
                params={
                    "indexCode": index_code,
                    "startDate": start_date.strftime("%Y%m%d"),
                    "endDate": end_date.strftime("%Y%m%d"),
                },
                headers=HEADERS,
                timeout=15,
            )
            payload = _safe_sized_json(
                r, max_bytes=_CSI_HISTORY_MAX_BYTES, source="中证指数历史",
            )
        except requests.RequestException as e:
            logger.debug("中证指数历史异常(%s %s~%s): %s", index_code, start, end, e)
            return {"name": "", "points": []}
        if (
            payload is None
            or payload.get("success") is not True
            or payload.get("code") != "200"
        ):
            return {"name": "", "points": []}

        by_date = {}
        name = ""
        rows = payload.get("data")
        if not isinstance(rows, list):
            return {"name": "", "points": []}
        for row in rows:
            if not isinstance(row, dict) or row.get("indexCode") != index_code:
                continue
            raw_date = row.get("tradeDate")
            close_raw = row.get("close")
            if not isinstance(raw_date, str) or not re.fullmatch(r"\d{8}", raw_date):
                continue
            try:
                point_date = datetime.strptime(raw_date, "%Y%m%d").date()
                close = Decimal(str(close_raw))
            except (ValueError, InvalidOperation, TypeError):
                continue
            if point_date.weekday() >= 5 or point_date < start_date or point_date > end_date:
                continue
            close_float = safe_finite(close)
            if not close.is_finite() or close <= 0 or close_float is None or close_float <= 0:
                continue
            row_name = row.get("indexNameCnAll") or row.get("indexNameCn")
            if not name and isinstance(row_name, str) and row_name.strip():
                name = row_name.strip()
            by_date[point_date.isoformat()] = {"date": point_date.isoformat(), "close": close_float}

        result = {"name": name, "points": [by_date[key] for key in sorted(by_date)]}
        if result["points"]:
            self._csi_history_cache[cache_key] = (result, time.time())
        return {"name": result["name"], "points": [dict(point) for point in result["points"]]}

    def get_index_kline(self, qt_code: str, start: str, end: str) -> "pd.DataFrame | None":
        """获取指数历史日K"""
        import pandas as pd

        cache_key = f"{qt_code}_{start}_{end}"
        if hasattr(self, "_index_kline_cache") and cache_key in getattr(self, "_index_kline_cache", {}):
            df = self._index_kline_cache[cache_key]
            return df if df is not None else None

        try:
            dt_start = datetime.strptime(start, "%Y%m%d") - timedelta(days=15)
            start_fmt = dt_start.strftime("%Y-%m-%d")
            end_fmt = f"{end[:4]}-{end[4:6]}-{end[6:]}"
            url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={qt_code},day,{start_fmt},{end_fmt},300,qfq"
            r = self.session.get(url, timeout=10)
            day_data = r.json().get("data", {}).get(qt_code, {})
            klines = day_data.get("day") or day_data.get("qfqday") or []
            if not klines:
                return None
            rows = []
            prev_close = None
            for k in klines:
                close = float(k[2])
                if prev_close is not None and prev_close != 0:
                    change_pct = (close - prev_close) / prev_close * 100
                    rows.append({"date": pd.to_datetime(k[0]).normalize(), "close": close, "change_pct": change_pct})
                prev_close = close
            df = pd.DataFrame(rows).dropna()
            self._index_kline_cache[cache_key] = df
            return df
        except Exception as e:
            logger.debug("指数K线获取异常(%s): %s", qt_code, e)
            # 失败不进缓存:旧实现 `self._index_kline_cache[cache_key] = None` 会让
            # 网络抖动/上游限流的暂时失败永久占住缓存槽,后续永远命中 None 不重试。
            return None

    _QT_DAILY_KLINE_MAX_BYTES = 256 * 1024  # 320 根日 K 实测约 20 KB

    def get_qt_daily_kline(self, qt_code: str, count: int = 320) -> dict | None:
        """腾讯 fqkline 最近 ``count`` 根日 K 的原始 JSON(v1.12.43 三指数 canary 后台取权重用)。

        URL 与影子 ``scripts/replay_factor_pool.fetch_qt_kline`` 相同,解析交给纯函数
        ``core.valuation.convertible_mix.kline_closes``(与影子逐位同口径)。只收 A 股 domestic
        指数码;请求异常 / 非 200 / 超大 / 非 JSON 对象一律返回 None,由调用方按「点数不足」拒绝,
        不缓存失败。"""
        if not is_domestic_qt(qt_code):
            return None
        if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 640:
            return None
        url = (
            "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param="
            f"{qt_code},day,,,{count},qfq"
        )
        try:
            r = self.session.get(url, timeout=8)
        except requests.RequestException as e:
            logger.warning("三指数日K请求失败(%s): %s", qt_code, e)
            return None
        if r.status_code != 200 or len(r.content) > self._QT_DAILY_KLINE_MAX_BYTES:
            logger.warning("三指数日K响应异常(%s): HTTP %s, %d 字节", qt_code, r.status_code, len(r.content))
            return None
        try:
            payload = r.json()
        except ValueError:
            logger.warning("三指数日K响应不是 JSON(%s)", qt_code)
            return None
        return payload if isinstance(payload, dict) else None

    # v1.7.0 自动锚解析的两个数据源(带外调用,不在 monitor 热路径):
    #   ① F10 跟踪标的 = 每只基金权威的跟踪指数中文名(固有属性,不靠名字猜)
    #   ② 腾讯 smartbox = 指数中文名 → 带市场前缀 qt_code(与实时行情同源 gtimg,天然兼容)
    # 容忍 F10 jbgk 多种行结构:<th>label</th><td>值</td> / <td>/<td> 双 td / label 带冒号 /
    # 值被 <a>/<span> 包裹。残缺解析由 search_index_qt 的 ZS 校验兜底(查不到指数即回落),不会产坏锚。
    _TRACKING_RE = re.compile(r"跟踪标的[^<]*</t[hd]>\s*<td[^>]*>\s*(?:<[^>]*>\s*)?([^<]+?)\s*<")
    # v1.7.4:业绩比较基准(同页相邻 td),跟踪标的缺失时的补充源。与 _TRACKING_RE 孪生结构。
    _BENCHMARK_RE = re.compile(r"业绩比较基准[^<]*</t[hd]>\s*<td[^>]*>\s*(?:<[^>]*>\s*)?([^<]+?)\s*<")
    _F10_MAX_BYTES = 512 * 1024  # jbgk 页实测 ~30-60KB,512KB 挡上游被劫持后的超大 body

    def _f10_jbgk_text(self, code: str) -> str:
        """取 F10 基本概况页正文；请求异常 / 非 200 / 超大响应一律抛 AnchorLookupUnavailable。"""
        url = f"https://fundf10.eastmoney.com/jbgk_{code}.html"
        try:
            r = self.session.get(url, headers={**HEADERS, "Referer": "https://fundf10.eastmoney.com/"}, timeout=8)
        except requests.RequestException as e:
            raise AnchorLookupUnavailable(f"F10 基本概况请求失败({code}): {e}") from e
        if r.status_code != 200:
            raise AnchorLookupUnavailable(f"F10 基本概况 HTTP {r.status_code}({code})")
        if len(r.content) > self._F10_MAX_BYTES:
            logger.warning("F10 jbgk 响应过大(%d 字节),丢弃: %s", len(r.content), code)
            raise AnchorLookupUnavailable(f"F10 基本概况响应过大({code})")
        return r.text

    def fetch_fund_tracking_index(self, fund_code: str) -> str | None:
        """抓天天基金 F10 基本概况页的「跟踪标的」中文名(如「中证银行指数」)。

        指数型基金有此字段 → 返回中文名;页面明示无跟踪标的,或正常概况页只有业绩比较基准 → None
        (交回调用方回落关键字兜底)。请求失败、非 200、超大或结构异常的页面抛
        AnchorLookupUnavailable,不能当成「没有」。返回的是**指数名**,不是 qt_code
        (后者由 search_index_qt 二次解析)。
        """
        code = (fund_code or "").strip()
        if not is_simple_fund_code(code):
            return None
        text = self._f10_jbgk_text(code)
        m = self._TRACKING_RE.search(text)
        if not m:
            # 两行同表：业绩比较基准在而跟踪标的不在 = 正常页没有该字段；两行都不在 = 页面异常。
            if self._BENCHMARK_RE.search(text):
                return None
            raise AnchorLookupUnavailable(f"F10 基本概况页结构异常({code})")
        name = m.group(1).strip()
        # 空 / 占位 / 明示无跟踪标的 → 视为无
        if not name or name in ("--", "—", "无") or "无跟踪" in name:
            return None
        return name

    def fetch_fund_benchmark(self, fund_code: str) -> str | None:
        """抓天天基金 F10「业绩比较基准」原文(如「中证银行指数收益率*95%+活期存款利率*5%」)。

        v1.7.4:跟踪标的缺失(主动型基金)时的补充源 —— 原文是带权重的复合表达式,交
        anchor_resolver.extract_primary_index_from_benchmark 提取主指数腿。正常概况页没有该字段 → None;
        请求失败、非 200、超大或结构异常的页面抛 AnchorLookupUnavailable。
        """
        code = (fund_code or "").strip()
        if not is_simple_fund_code(code):
            return None
        text = self._f10_jbgk_text(code)
        m = self._BENCHMARK_RE.search(text)
        if not m:
            if self._TRACKING_RE.search(text):
                return None
            raise AnchorLookupUnavailable(f"F10 基本概况页结构异常({code})")
        return m.group(1).strip() or None

    @staticmethod
    def _decode_smartbox_name(raw: str) -> str:
        'smartbox 的 v_hint 把中文名编码为**字面 \\uXXXX 转义**(非真中文)。不解码 → 命中名是。'
        if "\\u" in raw:
            try:
                return raw.encode("latin-1", "backslashreplace").decode("unicode-escape")
            except (UnicodeDecodeError, ValueError):
                pass  # 解码失败保留原值;命中校验会拒,回落关键字兜底,不退化
        return raw

    def search_index_candidates_qt(self, index_name: str) -> list[tuple[str, str]]:
        """腾讯 smartbox 单次响应里**全部** A 股「ZS=指数」命中,返回 `[(qt_code, 命中名), ...]`
        去重保序。无命中 → []。

        v1.8.0 影子锚候选收割:一只基金的对口锚可能有多个近义指数候选(如「中证银行」「中证银行AH」),
        smartbox 单次响应本就含多条 ZS 命中(旧 `search_index_qt` 只取首条就丢)。这里把同一次 HTTP
        响应里的其它候选一并收下 —— **零新增网络调用**,只是不提前 break。
        响应格式:`v_hint="market~code~name~pinyin~type^market~code~..."`(命中时实测无结尾分号),
        type=ZS 即指数;无命中为 `v_hint="N";`。
        """
        name = (index_name or "").strip()
        if not name:
            return []
        try:
            r = self.session.get(
                "https://smartbox.gtimg.cn/s3/",
                params={"v": "2", "q": name, "t": "all"},
                headers=HEADERS, timeout=5,
            )
        except requests.RequestException as e:
            raise AnchorLookupUnavailable(f"指数搜索请求失败({name}): {e}") from e
        if r.status_code != 200:
            raise AnchorLookupUnavailable(f"指数搜索 HTTP {r.status_code}({name})")
        # 响应体必须整体就是 v_hint="…"。HTML 错误页里的 class="x" 之类、截断或畸形响应都不能
        # 当成「无命中」,否则会按确认没有覆盖旧锚;只有上游明说的 "N" 才是没有。
        m = re.fullmatch(r'\s*v_hint="([^"]*)";?\s*', r.text)
        if not m:
            raise AnchorLookupUnavailable(f"指数搜索响应结构异常({name})")
        if m.group(1) == "N":
            return []
        out: list[tuple[str, str]] = []
        seen: set[str] = set()
        for item in m.group(1).split("^"):
            parts = item.split("~")
            if len(parts) < 5:
                raise AnchorLookupUnavailable(f"指数搜索记录结构异常({name})")
            # parts: [market, code, name, pinyin, type];type=ZS 为指数。市场前缀与
            # `config.is_domestic_qt` 同口径(sh / sz / bj),拼出的 qt 由下游 domestic 守门再核。
            if parts[4] == "ZS" and parts[0] in ("sh", "sz", "bj"):
                qt = f"{parts[0]}{parts[1]}"
                if qt not in seen:
                    seen.add(qt)
                    out.append((qt, self._decode_smartbox_name(parts[2])))
        return out

    def search_index_qt(self, index_name: str) -> tuple[str, str] | None:
        """腾讯 smartbox 把指数中文名解析成**首个**「ZS=指数」命中,返回 `(qt_code, 命中指数名)`。

        如 `("sz399986", "中证银行")` / `("sh000300", "沪深300")`;无指数类命中 → None。
        v1.7.2 起连带返回**命中指数名**(parts[2]),供调用方校验它与跟踪标的是否真匹配 ——
        渐进截断可能把「沪深300非银行金融指数」截到「沪深300」命中宽基,靠命中名占比闸拒掉。
        v1.8.0:实现收敛到 `search_index_candidates_qt` 取首条,行为不变(热路径解析仍只认首个命中)。
        """
        try:
            hits = self.search_index_candidates_qt(index_name)
        except AnchorLookupUnavailable:
            return None   # 薄包装沿用旧契约:失败与无命中都回 None
        return hits[0] if hits else None

FETCHER = DataFetcher()
