"""市场归属的官方证据(v1.16.0;定位见 docs/DISCLOSURE_TIMING.md)。

只按名称关键字判市场,会把「恒生A股电网设备」判成港股、把「国证石油天然气」判成海外。这里用正式资料
(``data/valuation_profile.json``:天天基金的正式基金类型、跟踪指数全称、前十大持仓)给出证据,
交给 ``evidence_ledger.target_market_contract`` 在真外盘锚之后、名称关键字之上裁决:

- ``kind``:``domestic``(正式类型是境内产品)或 ``cross_border``(QDII / 海外);
- ``pin``:证据明确指向 A 股时为 ``"cn"``——跟踪指数全称含「A股」或「沪深港」/「沪港深」(沪深港混合按境内日历记账),
  或前十大股票全部在沪深交易所;否则为空串;
- ``source``:依据,写进证据的 ``session_family_source``。

只在有正式类型时给结论。没有资料、类型认不出、文件读不懂都返回 None,判定沿用原来的锚与名称关键字
(不比改动前差)。按文件身份(mtime + 大小)缓存,不每次重读;文件在、这一次读不出来(I/O 错误)时不缓存,下一次重读。

资料默认从进程的数据目录(``config.DATA_DIR``)读。离线脚本指定了别的数据目录时,用 ``use_data_dir`` 把整轮
运行绑到那个目录的资料上——否则分析结果会受运行机器上另一份资料影响。
"""
from __future__ import annotations

import functools
import logging
import re
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from threading import Lock
from typing import NamedTuple

from core import config

logger = logging.getLogger(__name__)

DOMESTIC, CROSS_BORDER = "domestic", "cross_border"
# 正式类型「-」之前的大类里属于境内产品的;QDII 与「指数型-海外股票」另判,认不出的大类不给结论。
_DOMESTIC_HEADS = frozenset({"指数型", "股票型", "混合型", "债券型", "商品", "货币型", "FOF"})
_MIN_STOCKS_FOR_PIN = 5          # 前十大里至少这么多只股票且全部在沪深,才凭持仓认定 A 股
_CN_HK_MIXED_TOKENS = ("沪深港", "沪港深")   # 跟踪指数全称里的两种写法:A 股与港股混合,按境内日历记账
_A_SHARE_CODE = re.compile(r"\d{6}")
# 持仓接口的交易所编号 (NEWTEXCH, TEXCH) → 市场;与 ``core/data.py::_KNOWN_HOLDING_EXCHANGE_PAIRS`` 一一对应
# (tests/test_market_facts.py 核两边一致)。认不出的(如韩股「--」)记 other。
_EXCHANGE_MARKETS = {("1", "1"): "cn", ("0", "2"): "cn", ("116", "5"): "hk", ("105", "7"): "us", ("106", "7"): "us"}

_LOCK = Lock()
_CACHE: dict = {"key": None, "table": {}, "unreadable": None}
# 本进程里「查询得到的证据可能换了一版」的累计次数(只增不减,_reset_cache 也不清):读进一份新资料、
# 资料没了、或者刚开始读不出来(之后的查询退回按名称判),各算一次;同一份文件持续读不出来不重复计。
# 把分组结果存下来的地方(首页冷启动快照、收益详情构建)在构建前后各取一次,见 generation()。
_GENERATION = [0]
_DATA_DIR: ContextVar = ContextVar("market_facts_data_dir", default=None)


@contextmanager
def use_data_dir(data_dir):
    """这一段里的官方证据从 ``data_dir/valuation_profile.json`` 读,不看进程默认的数据目录。``None`` = 不改。

    给带 ``--data-dir`` 的离线脚本用:整轮运行(候选名单、区间覆盖、回放、分类)都用调用方指定目录里的同一份资料。
    """
    if data_dir is None:
        yield
        return
    token = _DATA_DIR.set(Path(data_dir))
    try:
        yield
    finally:
        _DATA_DIR.reset(token)


def bound_to_data_dir(func):
    """装饰器:被装饰函数有 ``data_dir`` 关键字参数时,函数体内的官方证据跟着这个目录走(没给就不改)。"""
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        with use_data_dir(kwargs.get("data_dir")):
            return func(*args, **kwargs)
    return wrapper


def exchange_market(newtexch, texch) -> str:
    """一行持仓的交易所编号 → ``cn`` / ``hk`` / ``us`` / ``other``。数字 0 是深市,不能当缺失。"""
    def text(value):
        if isinstance(value, bool) or value is None:
            return ""
        return str(value).strip()

    return _EXCHANGE_MARKETS.get((text(newtexch), text(texch)), "other")


def stock_markets(rows) -> dict:
    """持仓接口的股票行(带 ``NEWTEXCH`` / ``TEXCH``)→ 各市场的只数 ``{"cn", "hk", "us", "other"}``。"""
    counts = {"cn": 0, "hk": 0, "us": 0, "other": 0}
    for row in rows if isinstance(rows, list) else ():
        if isinstance(row, dict) and isinstance(row.get("GPDM"), str) and row["GPDM"].strip():
            counts[exchange_market(row.get("NEWTEXCH"), row.get("TEXCH"))] += 1
    return counts


def _all_a_share(holdings) -> bool:
    """前十大股票是不是全部在沪深交易所。有交易所只数用只数;老资料没有,退回看代码是不是六位数字
    (只对正式类型是境内的基金调用,不会与同为六位的韩股混淆)。"""
    if not isinstance(holdings, dict):
        return False
    markets = holdings.get("markets")
    if isinstance(markets, dict) and all(type(markets.get(key)) is int for key in ("cn", "hk", "us", "other")):
        return markets["cn"] >= _MIN_STOCKS_FOR_PIN and not (markets["hk"] or markets["us"] or markets["other"])
    stocks = holdings.get("stocks")
    codes = [row[0] for row in stocks if isinstance(row, (list, tuple)) and row and isinstance(row[0], str)] \
        if isinstance(stocks, list) else []
    return len(codes) >= _MIN_STOCKS_FOR_PIN and all(_A_SHARE_CODE.fullmatch(code) for code in codes)


def official_market(facts) -> dict | None:
    """纯函数:一只基金的正式资料 → ``{"kind", "pin", "source"}``;给不出结论返回 None。"""
    if not isinstance(facts, dict):
        return None
    ftype = facts.get("ftype")
    ftype = ftype.strip() if isinstance(ftype, str) else ""
    if not ftype:
        return None
    head = ftype.partition("-")[0]
    if head == "QDII" or "海外" in ftype:
        return {"kind": CROSS_BORDER, "pin": "", "source": "official:type_cross_border"}
    if head not in _DOMESTIC_HEADS:
        return None
    index_name = facts.get("index_name")
    index_name = index_name if isinstance(index_name, str) else ""
    if any(token in index_name for token in _CN_HK_MIXED_TOKENS):
        return {"kind": DOMESTIC, "pin": "cn", "source": "official:index_cn_hk_mixed"}
    if "A股" in index_name:
        return {"kind": DOMESTIC, "pin": "cn", "source": "official:index_a_share"}
    if _all_a_share(facts.get("holdings")):
        return {"kind": DOMESTIC, "pin": "cn", "source": "official:holdings_a_share"}
    return {"kind": DOMESTIC, "pin": "", "source": "official:type_domestic"}


def _profile_path() -> Path:
    # 调用方用 use_data_dir 指定了目录就用它;否则按当前 DATA_DIR 动态取(测试改 DATA_DIR 时跟着走)。
    override = _DATA_DIR.get()
    return (override if override is not None else Path(config.DATA_DIR)) / "valuation_profile.json"


class Evidence(NamedTuple):
    """同一时刻取到的一整份官方证据。

    - ``source``:这份证据出自哪里——``("file", 路径, mtime_ns, 大小)`` 读进来的那一版文件;``("absent", 路径)``
      没有资料;``("unreadable", 路径, mtime_ns, 大小)`` 文件在、读不出来(证据是空的,查询退回按名称判)。
      两个进程读到同一版文件时相同,所以能跨进程比较「用的是不是同一份」。
    - ``table``:``{代码: 证据}``,只读。
    - ``generation``:本进程里的版次(见 ``generation()``)。
    """
    source: tuple
    table: dict
    generation: int


def _table() -> dict:
    return _state().table


def _state() -> Evidence:
    path = _profile_path()
    try:
        stat = path.stat()
    except OSError:
        with _LOCK:   # 文件没了:清掉上一份缓存,别让旧资料继续生效
            if _CACHE["key"] is not None or _CACHE["unreadable"] is not None:
                _GENERATION[0] += 1
            _CACHE.update(key=None, table={}, unreadable=None)
            return Evidence(("absent", str(path)), {}, _GENERATION[0])
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    with _LOCK:
        if _CACHE["key"] == key:
            return Evidence(("file", *key), _CACHE["table"], _GENERATION[0])
    from core.valuation import profile_store   # 延迟导入:profile_store 依赖 config,避免 import 环
    try:
        funds = profile_store.parse(profile_store.read_payload(path))
    except (profile_store.ProfileUnreadableError, OSError) as exc:
        # 文件在、这一次读不出来(read_payload 把底层 I/O 错误包成 ProfileUnreadableError):本次沿用锚与名称
        # 关键字,但不把空表钉进缓存,下一次重读。同一份文件只告警一次,免得热路径上每只基金刷一条日志。
        with _LOCK:
            first = _CACHE.get("unreadable") != key
            # 上一份读成功的资料一并放下:它对应的已不是盘上这份文件,留着也不会再用
            # (文件身份万一变回去,也得重读、重新计一版,不能悄悄复用)。
            _CACHE.update(key=None, table={}, unreadable=key)
            if first:
                _GENERATION[0] += 1
            state = Evidence(("unreadable", *key), {}, _GENERATION[0])
        if first:
            logger.warning("正式分类资料这一次读不出来,市场归属暂时沿用锚与名称关键字,下次重读: %s",
                           type(exc.__cause__ or exc).__name__)
        return state
    except (profile_store.ProfileFormatError, ValueError) as exc:
        logger.warning("正式分类资料读不懂,市场归属沿用锚与名称关键字: %s", type(exc).__name__)
        funds = {}
    table = {}
    for code, row in funds.items():
        found = official_market(row.get("facts") if isinstance(row, dict) else None)
        if found is not None:
            table[code] = found
    with _LOCK:
        _CACHE.update(key=key, table=table, unreadable=None)
        _GENERATION[0] += 1
        return Evidence(("file", *key), table, _GENERATION[0])


def snapshot() -> Evidence:
    """此刻的官方证据:来源标识、整张表、版次三者出自同一次读取。

    把按证据分好组的结果存下来 / 发布出去的地方用它:构建开始取一次,记下 ``source``;最终存 / 发布时,
    拿当时读盘上身份所用的那份证据的 ``source`` 来对——不相同就说明页面分组用的与身份里记的不是同一份证据。
    """
    return _state()


def generation() -> int:
    """本进程里官方证据「换了一版」的累计次数(只增不减)。

    一段构建前后各取一次(开头先查一次证据、再取它):相等 = 这一段里所有查询用的都是同一份证据;
    不相等 = 中途换过——资料更新了、没了,或者某次没读出来而退回按名称判。后一种情形下,
    即使收尾时读到的证据与开头一样,这一段按「证据」分好的结果也不可信,不能存下来。
    """
    with _LOCK:
        return _GENERATION[0]


def evidence_identity(codes, table=None) -> tuple:
    """这些基金的官方市场证据 ``((代码, kind, pin), ...)``(没有证据的不列),按代码排序。

    页面分组除了持仓文件还取决于它:缓存「分组结果」的地方(当日市场快照的完成标记、浏览器收益缓存的令牌)
    把它放进身份,正式资料更新改了归属时才会跟着重算。``table``:已经取好的一份证据(``snapshot().table``),
    不传就现查。
    """
    current = _table() if table is None else table
    out = []
    for code in sorted({code for code in codes if isinstance(code, str) and code}):
        found = current.get(code)
        if found is not None:
            out.append((code, found["kind"], found["pin"]))
    return tuple(out)


def lookup(code) -> dict | None:
    """这只基金的官方市场证据;没有资料返回 None。返回的是共享缓存里的对象,调用方不得修改。"""
    if not isinstance(code, str) or not code:
        return None
    return _table().get(code)


def table() -> dict:
    """此刻这一整份官方证据 ``{代码: 证据}``(只读,调用方不得修改;资料重读时换成新对象,拿到手的这份不会变)。

    一段计算里既要按证据分组、又要把「用的是哪份证据」记进身份时,先取一次、全程用它
    (``resolve_market_group(..., evidence=...)``)——各算各的会在两次读取之间读到不同的资料。
    """
    return _table()


def _reset_cache() -> None:
    """测试辅助:清进程内缓存。"""
    with _LOCK:
        _CACHE.update(key=None, table={}, unreadable=None)
