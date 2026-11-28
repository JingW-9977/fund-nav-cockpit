'外汇行情:USDCNH / HKDCNH / EURCNH / JPYCNH(东财 push2 主源 + 腾讯 wh* 兜底)。'
from __future__ import annotations

import logging
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import requests
from requests.adapters import HTTPAdapter
from core.timeutil import BJT
from core.valuation.fx_quality import FX_MAX_AGE_SECONDS, fx_quote_is_current

logger = logging.getLogger(__name__)

# 60s TTL:FX 日内波动很慢(USDCNY 日波动通常 < 0.3%),60s 内取同一快照不会失真,
# 又避免高频 monitor 把 push2 打爆。与 gold.py 的 _GOLD_TTL_SEC 同量级。
_FX_TTL_SEC = 60
# 两源皆不可用时进入失败冷却，避免普通请求反复触发网络超时。
# 60s 内不再重试,等价 TTL 的失败孪生。(v0.5.65 codex review #1)
_FX_FAIL_COOLDOWN_SEC = 60
# 后台预热(v1.9.45)的提前量:缓存年龄到这个值就提前刷,保证请求侧永远落在 TTL 内、
# 一次都不用自己出网。上游频次仍约 1 次/分钟,不随 5s 节拍放大。
_FX_WARM_AGE_SEC = _FX_TTL_SEC - 10
class _PairedCache(dict):
    """(data, ts) 配对缓存(v1.13.0 阶段 A,Review R2 P2):读者只读 `view` 这**一个**引用,永远拿到配对的一对。

    - `set_pair(data, ts)` 是写者唯一入口:先写两个兼容的逐键字段(绕过重建),最后一次性换 `view` —— 换引用即线性化点;
    - 直接 `cache["data"] = ...` / `cache["ts"] = ...`(测试、旧代码)也会把 `view` 重建成当前逐键值,保持兼容;
    - 没有 `view`(测试整体换成普通 dict)时读者退回逐键读取。
    """

    _PAIR_KEYS = ("data", "ts")

    def __init__(self, *args, **kwargs):

        super().__init__(*args, **kwargs)
        dict.__setitem__(self, "view", {"data": dict.get(self, "data", {}), "ts": float(dict.get(self, "ts", 0.0) or 0.0)})

    def __setitem__(self, key, value):
        dict.__setitem__(self, key, value)
        if key in self._PAIR_KEYS:
            dict.__setitem__(self, "view", {"data": dict.get(self, "data", {}), "ts": float(dict.get(self, "ts", 0.0) or 0.0)})

    def set_pair(self, data, ts: float) -> None:
        dict.__setitem__(self, "data", data)
        dict.__setitem__(self, "ts", ts)
        dict.__setitem__(self, "view", {"data": data, "ts": float(ts)})


def _paired_view(cache):
    """单次读取配对视图 → (data, ts)。`_PairedCache` 从构造起恒有 view;无 view 只在测试整体换成普通 dict 时发生,退回逐键。"""
    view = cache.get("view")
    if isinstance(view, dict):
        return view["data"], float(view["ts"])
    return cache["data"], float(cache["ts"])


_FX_CACHE: dict = _PairedCache({"data": {}, "ts": 0.0, "last_fail_ts": 0.0})
# 单飞锁(v1.9.45):后台预热与请求路径会同时越过 TTL 边界 —— 没有它,两边各打
# 4 路 endpoint(实测重复一整轮),预热省下的请求被自己抵消。与 gold 的 _GOLD_LOCK 同型。
_FX_LOCK = threading.Lock()

# 单日涨跌幅 sanity ceiling:USDCNY 历史最大单日波动约 ±2%(2015 汇改),
# 离岸 USDCNH 极端日可到 ±3%。超过 5% 一定是字段串位或脏数据,丢弃。
# 超阈不把汇率猜成零；monitor 暂不使用依赖该汇率的外盘候选。
_FX_PCT_SANITY_CEILING = 5.0

# 支持的 FX pair 列表(secid 前缀都是 133)。USDCNH 给所有 US 标的(NASDAQ/SP500/DJI)用,
# HKDCNH 给所有 HK 标的(HSI/HSTECH/HSCEI/HSFIN)用,EUR/JPY 暂时挂着备用。
# 注:东财不直接提供 USDCNY 离岸价(CNH 与 CNY 在岸价日内差 < 0.05% 可视为等价)。
_FX_PAIRS = ("USDCNH", "HKDCNH", "EURCNH", "JPYCNH")

# v1.8.14 M3-1:腾讯外汇兜底源映射(pair → qt.gtimg wh 代码)。腾讯只有在岸 CNY 对,
# 与 CNH 等价性见模块 docstring;JPYCNY 实测 qt.gtimg 无此码,拉不到就缺席(本就备用)。
_TENCENT_FX_FALLBACK = {
    "USDCNH": "whUSDCNY",
    "HKDCNH": "whHKDCNY",
    "EURCNH": "whEURCNY",
    "JPYCNH": "whJPYCNY",
}


def _build_session() -> requests.Session:
    """专用 session:0 retry + 单连接池,避免与 FETCHER.session 的 Retry(total=3) 叠出阻塞。
    与 gold.py 的 _GOLD_SESSION 同型。
    """
    s = requests.Session()
    adapter = HTTPAdapter(max_retries=0, pool_connections=2, pool_maxsize=2)
    s.mount("http://", adapter)
    s.mount("https://", adapter)
    return s


# 每个币种独占可跨轮复用的连接；整轮由 _FX_LOCK 串起，Session 不跨线程同时使用。
_PRIMARY_SESSIONS = {pair: _build_session() for pair in _FX_PAIRS}
_TENCENT_SESSION = _build_session()


def _parse_fx_response(payload: dict, pair: str) -> dict | None:
    """从 east money push2 stock/get 返回里解出 {pair, price, prev_close, change_pct, ts}。

    解码契约:
    - price = f43 / 10^f59
    - prev_close = f60 / 10^f59
    - change_pct = (price - prev_close) / prev_close * 100
    - |change_pct| > _FX_PCT_SANITY_CEILING 视为异常,返回 None
    - f43 / f60 / f59 任一缺失或非数字 → None
    - f57 (pair code) 与请求 pair 不一致 → None(防接口降级返错 pair)
    """
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    # v1.9.26:这里吃的是 r.json() 出来的值(不是本文件另两处的行情文本切片)——
    # JSON 整数字面量 → Python int 无上限 → float() 抛 OverflowError,不属
    # (KeyError, TypeError, ValueError)。补上后与下面既有的 NaN/inf 守门连成一道。
    try:
        f43 = float(data["f43"])
        f60 = float(data["f60"])
        f59 = int(data["f59"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    # NaN / inf 守门:float("nan") / float("inf") 不抛异常,但后续 (price - prev_close) /
    # prev_close 会产生 NaN,叠加到 _fx_pct_for_anchor → _calc_fx_adjustment 后污染
    # est_rate → 写进 cache["pending_estimates"][k]["rate"] → 后续 _record_error_history
    # 配对 official 时 diff = NaN,_compute_error_offset 均值崩成 NaN,offset 永久失效。
    # (v0.5.68 W1)
    if not (math.isfinite(f43) and math.isfinite(f60)):
        return None
    if f59 < 0 or f59 > 8 or f60 <= 0:
        return None
    returned_pair = data.get("f57")
    if returned_pair and returned_pair != pair:
        # 防接口降级把不同 pair 的数据返回到当前 secid
        logger.warning("FX pair 不匹配:请求 %s 返回 %s", pair, returned_pair)
        return None
    divisor = 10 ** f59
    price = f43 / divisor
    prev_close = f60 / divisor
    if prev_close <= 0:
        return None
    change_pct = (price - prev_close) / prev_close * 100.0
    # 二重 NaN 守门:即使 f43/f60 通过了 isfinite,极端边界(prev_close 接近 0 的下溢、
    # divisor 的 float 误差)理论上仍可能让 change_pct 滑到非 finite。
    if not math.isfinite(change_pct):
        return None
    if abs(change_pct) > _FX_PCT_SANITY_CEILING:
        logger.warning("FX %s change_pct 超出 sanity (%.4f%%),丢弃", pair, change_pct)
        return None
    # f86 是 unix 时间戳,可选字段(老接口可能缺,异常接口可能塞字符串)。
    # 解析器契约是"单 pair 异常只丢该 pair",所以这里捕异常默认 0,不能让 int()
    # 抛出后冒到 fetch_fx_rates 外、把整轮 FX 抓取废掉。
    # (v0.5.64 codex P2:malformed f86 把整路 FX 调整禁用)
    try:
        ts = int(data.get("f86") or 0)
    except (TypeError, ValueError):
        ts = 0
    return {
        "pair": pair,
        "price": round(price, 6),
        "prev_close": round(prev_close, 6),
        "change_pct": round(change_pct, 4),
        "ts": ts,


        "source": "push2",
    }


def _parse_tencent_fx_line(line: str, pair: str, wh_code: str) -> dict | None:
    """解一行腾讯外汇报价 → 与 push2 同 shape 的 {pair, price, prev_close, change_pct, ts}。

    行格式(2026-07-03 实测):
      v_whUSDCNY="310~美元人民币~USDCNY~<price[3]>~0~<ts[5] YYYYMMDDHHMMSS>~<prev_close[6]>~..."
    守门与 _parse_fx_response 逐条对齐:价格/昨收非有限或 ≤0、代码不匹配(防串位)、
    |change_pct| 超 sanity ceiling → None。change_pct 自算,与 push2 路径同口径。
    """
    seg = line.split('"')
    if len(seg) < 2:
        return None
    parts = seg[1].split("~")
    if len(parts) < 7:
        return None
    if parts[2] and parts[2] != wh_code[2:]:
        logger.warning("腾讯 FX 代码不匹配:请求 %s 返回 %s", wh_code, parts[2])
        return None
    try:
        price = float(parts[3])
        prev_close = float(parts[6])
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(price) and math.isfinite(prev_close)) or prev_close <= 0 or price <= 0:
        return None
    change_pct = (price - prev_close) / prev_close * 100.0
    if not math.isfinite(change_pct) or abs(change_pct) > _FX_PCT_SANITY_CEILING:
        return None
    ts = 0
    raw_ts = parts[5] if len(parts) > 5 else ""
    if len(raw_ts) == 14 and raw_ts.isdigit():
        try:
            ts = int(datetime.strptime(raw_ts, "%Y%m%d%H%M%S").replace(tzinfo=BJT).timestamp())
        except (ValueError, OverflowError):
            ts = 0
    return {
        "pair": pair,
        "price": round(price, 6),
        "prev_close": round(prev_close, 6),
        "change_pct": round(change_pct, 4),
        "ts": ts,
        # v1.10.23:来源标记(新增键),与 _parse_fx_response 同契约。
        "source": "tencent",
    }


def _fetch_tencent_fx(pairs) -> dict[str, dict]:
    """腾讯 wh* 兜底:一次 GET 拉 pairs 对应的全部 wh 代码,解析回 {原pair名: {...}}。

    qt.gtimg 与主行情同主机(push2 封数据中心 IP 时它仍可达);单请求失败返 {},
    由调用方决定是否记负缓存。"""
    wanted = {p: _TENCENT_FX_FALLBACK[p] for p in pairs if p in _TENCENT_FX_FALLBACK}
    if not wanted:
        return {}
    url = "https://qt.gtimg.cn/q=" + ",".join(wanted.values())
    try:
        r = _TENCENT_SESSION.get(url, timeout=2)
        text = r.text
    except Exception as e:  # noqa: BLE001 — 兜底源失败与主源同语义:静默降级
        logger.debug("腾讯 FX 拉取异常: %s", e)
        return {}
    out: dict[str, dict] = {}
    lines = {}
    for line in text.strip().split("\n"):
        line = line.strip()
        if line.startswith("v_wh") and "=" in line:
            lines[line.split("=", 1)[0][2:]] = line
    for pair, wh_code in wanted.items():
        line = lines.get(wh_code)
        if not line:
            continue
        try:
            parsed = _parse_tencent_fx_line(line, pair, wh_code)
        except Exception as e:  # noqa: BLE001 — 单 pair 异常只丢该 pair(同 push2 契约)
            logger.debug("腾讯 FX %s 解析异常: %s", wh_code, e)
            continue
        if parsed:
            out[pair] = parsed
    return out


def _fx_fresh(now: float, threshold: float) -> bool:
    return bool(_FX_CACHE["data"]) and now - _FX_CACHE["ts"] < threshold


def _fx_in_fail_cooldown(now: float) -> bool:
    return now - _FX_CACHE["last_fail_ts"] < _FX_FAIL_COOLDOWN_SEC


def _cache_view():
    """一次性读到**同一份**(data, ts):只读 `view` 一个引用(Review R2 P2:两次读取会被中途刷新交错)。"""
    return _paired_view(_FX_CACHE)


def _store_fx(result: dict, now: float) -> None:
    """写者唯一入口:逐键字段 + 配对视图一次性换引用(`_PairedCache.set_pair`);普通 dict(测试)退化为逐键写。"""
    if isinstance(_FX_CACHE, _PairedCache):
        _FX_CACHE.set_pair(result, now)
    else:
        _FX_CACHE["data"] = result
        _FX_CACHE["ts"] = now
        _FX_CACHE["view"] = {"data": result, "ts": now}


def _usable_cached_rates_versioned():
    """`(可用汇率, 该份数据的缓存时刻)`:只向估值链返回未过期的汇率,时刻与返回的数据配对。"""
    data, ts = _cache_view()
    now = time.time()
    if now - ts > FX_MAX_AGE_SECONDS:
        return {}, ts
    return ({pair: dict(info) for pair, info in data.items() if fx_quote_is_current(info, now=now)}, ts)


def _usable_cached_rates():
    """保留 last-good 原始缓存，但只向估值链返回未过期的汇率。"""
    return _usable_cached_rates_versioned()[0]


def peek_fx_rates():
    """只读窥视进程内 FX 缓存(v1.13.0 首页永不重建 阶段 A):返回 `(可用汇率, 该份数据的缓存时刻 ts)`。

    不出网、不等锁、不改任何状态;可用性与 `_usable_cached_rates` 同一把尺(`FX_MAX_AGE_SECONDS` 900 s
    + 逐 pair `fx_quote_is_current`),数据与 ts 来自同一份视图(不会给旧涨幅贴新版本)。
    从没成功过时为 `({}, 0.0)`。`ts` 供状态机版本向量的 `fx_as_of` 分量使用。
    """
    return _usable_cached_rates_versioned()


def fetch_fx_rates(force_refresh: bool = False) -> dict[str, dict]:
    """抓取 FX 实时行情,返回 {pair: {...}}(逻辑见 `fetch_fx_rates_versioned`,这里只丢掉版本)。"""
    return fetch_fx_rates_versioned(force_refresh)[0]


def fetch_fx_rates_versioned(force_refresh: bool = False):
    """抓取 FX 实时行情。返回 `({pair: {price, prev_close, change_pct, ts}}, 数据的缓存时刻)`,失败返 `({}, ts)`。
    v1.13.0 阶段 A:返回的版本与返回的数据配对,供完整周期把「实际消费的 FX 版本」交给状态机。

    Args:
        force_refresh: True 时绕过 60s TTL 缓存与失败冷却,并**保留阻塞等锁**的调试语义
            (测试 / 调试要的就是「真去抓一轮」,不是「立刻拿旧值」)。

    Returns:
        dict: 形如 {"USDCNH": {...}, "HKDCNH": {...}},按 pair 索引。
              单 pair 接口异常时该 pair 缺席,其他 pair 仍正常返回。
              两源全失败且没有合格 last-good 时返回 {}；monitor 暂不使用对应外盘候选。

    失败 / 争用路径:
      - last-good 仅在接收年龄与来源时间均不超过 15 分钟时返回；来源时间缺失、
        超过 1 分钟的未来时间或过期报价不参与估值，主源过期继续尝试备用源；
      - **单飞**:拿到 `_FX_LOCK` 后重查新鲜度,等锁期间别人刚刷过就直接复用;
      - ☠ **正常请求绝不排队**(review 修复轮 P1-3):锁**非阻塞**获取,拿不到就说明
        后台预热或另一条请求正在出网 —— 立刻返回 last-good(从没成功过则返回 {}),
        **不等待、也不再出网**。用阻塞 `with lock` 的话,请求会整段排在预热那一轮
        (四路主源并发，缺口还要等腾讯兜底)后面,等于把刚从热路径搬走的长尾搬回来。
    """
    if not force_refresh:
        now = time.time()
        if _fx_fresh(now, _FX_TTL_SEC) or _fx_in_fail_cooldown(now):
            # 两源皆空时保留上次成功快照，用独立的失败时间限制重试频率。
            return _usable_cached_rates_versioned()
        if not _FX_LOCK.acquire(blocking=False):
            # 同族抓取已在途:让路,直接给 last-good(从没成功过时就是 {})。
            return _usable_cached_rates_versioned()
        try:
            now = time.time()
            if _fx_fresh(now, _FX_TTL_SEC) or _fx_in_fail_cooldown(now):
                return _usable_cached_rates_versioned()
            _refresh_fx_locked(now)
            # 本轮两源皆空 → 退回 last-good(从没成功过时它就是 {},与旧行为逐字相同)。
            return _usable_cached_rates_versioned()
        finally:
            _FX_LOCK.release()
    with _FX_LOCK:
        _refresh_fx_locked(time.time())
        return _usable_cached_rates_versioned()


def _fetch_primary_fx(pair: str) -> dict | None:
    """取一只币种的主源报价；网络、解析或新鲜度校验失败都交由备用源补缺。"""
    url = (
        "https://push2.eastmoney.com/api/qt/stock/get"
        f"?secid=133.{pair}&fields=f43,f57,f59,f60,f86"
    )
    try:
        response = _PRIMARY_SESSIONS[pair].get(
            url, headers={"Referer": "https://quote.eastmoney.com/"}, timeout=2,
        )
        return _parse_fx_response(response.json(), pair)
    except Exception as exc:
        logger.debug("FX %s 主源读取或解析失败: %s", pair, exc)
        return None


def _refresh_fx_locked(now: float) -> dict[str, dict]:
    """持有 _FX_LOCK 的调用方汇总四路并发读取，一次补缺后整批发布。"""
    with ThreadPoolExecutor(max_workers=len(_FX_PAIRS), thread_name_prefix="fx-primary") as pool:
        quotes = list(pool.map(_fetch_primary_fx, _FX_PAIRS))
    result = {
        pair: quote for pair, quote in zip(_FX_PAIRS, quotes)
        if quote is not None and fx_quote_is_current(quote)
    }
    # v1.8.14 M3-1:push2 缺席的 pair 走腾讯 wh* 兜底补齐(push2 全挂时即整轮兜底)。
    # 一次 GET 补全部缺口;兜底也拉不到的 pair 维持缺席(消费方按"无 FX 调整"降级)。
    missing = [p for p in _FX_PAIRS if p not in result]
    if missing:
        for pair, parsed in _fetch_tencent_fx(missing).items():
            if fx_quote_is_current(parsed):
                result[pair] = parsed
    if result:
        _store_fx(result, now)
        _FX_CACHE["last_fail_ts"] = 0.0
    else:
        # 全失败(两源皆空):记 last_fail_ts,下一轮 _FX_FAIL_COOLDOWN_SEC 内直接返 last-good,
        # 不再发起整轮重试。partial success(result 非空)不触发冷却。
        _FX_CACHE["last_fail_ts"] = now
    return result


def warm_fx_rates(max_age_sec: float = None) -> bool:
    """后台预热:缓存年龄到 `max_age_sec` 就**提前**刷一次,让请求侧永远命中 TTL 内的缓存。

    返回「本次是否真去抓了」。四种情况直接返回 False,不出网:
      - 缓存还新(年龄 < `max_age_sec`);
      - 仍在 `_FX_FAIL_COOLDOWN_SEC` 失败冷却内 —— 否则 5s 节拍下就成了
        「每拍重新请求四个币种」的刷新风暴;
      - **已有同族抓取在途**(`_FX_LOCK` 拿不到)—— 预热让路,绝不排队再打一遍;
      - 抓取本身抛异常(吞掉,热流不因旁路预热挂掉)。
    """
    threshold = _FX_WARM_AGE_SEC if max_age_sec is None else max_age_sec
    now = time.time()
    if _fx_fresh(now, threshold) or _fx_in_fail_cooldown(now):
        return False
    if not _FX_LOCK.acquire(blocking=False):
        return False
    try:
        now = time.time()
        if _fx_fresh(now, threshold) or _fx_in_fail_cooldown(now):
            return False
        _refresh_fx_locked(now)
        return True
    except Exception as e:      # noqa: BLE001 — 预热是旁路,绝不能打断热流节拍
        logger.debug("FX 预热异常: %s", e)
        return False
    finally:
        _FX_LOCK.release()
