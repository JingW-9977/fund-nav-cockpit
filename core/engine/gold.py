"""黄金板块行情：伦敦金现货（腾讯 hf_XAU）+ 黄金 ETF（华安黄金 sh518880）。

上海金现货接口可能受数据源可用性限制。
故改用 sh518880 ETF 替代上海金现货展示，腾讯接口可达，涨跌幅与上海金高度相关。

专用 Session 关掉 urllib3 的 3 次重试，单次 2s 超时就放弃，
不能复用 FETCHER.session（它带 Retry(total=3)，会叠出 15s 阻塞）。
60s TTL 避免每次 monitor 都打外部接口。
"""
import logging
import re
import threading
import time

import requests
from requests.adapters import HTTPAdapter
from core.engine.fx_rates import _PairedCache, _paired_view

logger = logging.getLogger(__name__)

_GOLD_PRICE_CACHE: dict = _PairedCache({"data": {}, "ts": 0.0, "last_fail_ts": 0.0})
_GOLD_TTL_SEC = 60
# 失败负缓存窗口(v1.9.45):**请求路径与后台预热共同遵守**。
# 两路各 2s 超时,上游挂掉时:后台预热每拍空转 4s = 刷新风暴;请求路径则让每一条
# dashboard 请求都变成故障重试 worker(实测「预热刚失败 → 下一条请求仍发 2 次 HTTP」)。
# 冷却期内两边都不出网,直接返**上一份好数据**(last-good)——比返 {} 更接近真相:
# 黄金 60s TTL 本就允许「稍旧」,而 {} 会让展示突然掉一块。
_GOLD_FAIL_COOLDOWN_SEC = 60
# 后台预热的提前量:缓存年龄到这个值就提前刷,保证请求侧永远落在 TTL 内、
# 一次都不用自己出网。上游频次仍约 1 次/分钟。
_GOLD_WARM_AGE_SEC = _GOLD_TTL_SEC - 10
# 单飞锁:预热(后台线程)与请求路径(web 线程)会同时越过 TTL 边界 —— 没有它,
# 同一时刻两边各发 2 次 HTTP(实测 4 次),正是「预热省下的请求」被自己抵消掉。
_GOLD_LOCK = threading.Lock()


def _build_gold_session():
    s = requests.Session()
    adapter = HTTPAdapter(max_retries=0, pool_connections=2, pool_maxsize=2)
    s.mount("http://", adapter)
    s.mount("https://", adapter)
    return s


_GOLD_SESSION = _build_gold_session()


def _parse_hf_xau_tencent(text):
    """解析腾讯 v_hf_XAU="..."; 格式。现价在 [3]，涨跌幅在 [1]（已含百分号值）。"""
    m = re.search(r'v_hf_XAU="([^"]*)"', text)
    if not m:
        return None
    parts = m.group(1).split(",")
    try:
        # 腾讯 hf_XAU 字段布局：[0]现价? [1]涨跌幅 [2]现价 [3]买一 [4]最高 [5]最低 ...
        # 实测 [0] 现价可用，[1] 直接就是涨跌幅百分比
        price = float(parts[0])
        change_pct = round(float(parts[1]), 2)
        # 字段串位 sanity:伦敦金日内涨跌 >50% 一定是接口字段重排,丢弃避免误导
        if not (0 < price < 100000) or abs(change_pct) > 50:
            logger.warning("hf_XAU 字段疑似串位: price=%s change_pct=%s", price, change_pct)
            return None
        return {"name": "伦敦金", "price": price, "change_pct": change_pct}
    except (ValueError, IndexError):
        return None


def _parse_tencent_etf(text, key, name):
    """解析腾讯 v_<key>="..."; 格式股票/ETF 报价。
    字段位：[3] 现价，[4] 昨收，[32] 涨跌幅%。
    """
    m = re.search(rf'v_{re.escape(key)}="([^"]*)"', text)
    if not m:
        return None
    parts = m.group(1).split("~")
    try:
        price = float(parts[3])
        prev = float(parts[4])
        if prev <= 0:
            return None
        change_pct = float(parts[32]) if len(parts) > 32 and parts[32] else round((price - prev) / prev * 100, 2)
        # 字段串位 sanity:ETF 日内涨跌幅 >50% 是接口字段重排
        if abs(change_pct) > 50:
            logger.warning("%s 字段疑似串位: change_pct=%s", key, change_pct)
            return None
        return {"name": name, "price": price, "change_pct": round(change_pct, 2)}
    except (ValueError, IndexError):
        return None


def _gold_fresh(now: float, threshold: float) -> bool:
    return bool(_GOLD_PRICE_CACHE["data"]) and now - _GOLD_PRICE_CACHE["ts"] < threshold


def _gold_in_fail_cooldown(now: float) -> bool:
    return now - _GOLD_PRICE_CACHE.get("last_fail_ts", 0.0) < _GOLD_FAIL_COOLDOWN_SEC


def _refresh_gold_locked(now: float) -> dict:
    """真正出网的那一段(**必须已持 `_GOLD_LOCK`**)。两路各自独立失败,互不牵连。"""
    result = {}

    # 伦敦金：腾讯 hf_XAU
    try:
        r = _GOLD_SESSION.get(
            "https://qt.gtimg.cn/q=hf_XAU",
            headers={"Referer": "https://gu.qq.com/"},
            timeout=2,
        )
        r.encoding = "gbk"
        xau = _parse_hf_xau_tencent(r.text)
        if xau:
            result["hf_XAU"] = xau
    except Exception as e:
        logger.debug("伦敦金获取异常: %s", e)

    # 黄金 ETF：腾讯 sh518880（替代真上海金）
    try:
        r = _GOLD_SESSION.get(
            "https://qt.gtimg.cn/q=sh518880",
            headers={"Referer": "https://gu.qq.com/"},
            timeout=2,
        )
        r.encoding = "gbk"
        au_etf = _parse_tencent_etf(r.text, "sh518880", "黄金ETF")
        if au_etf:
            result["sh518880"] = au_etf
    except Exception as e:
        logger.debug("黄金ETF获取异常: %s", e)

    if result:
        _store_gold(result, now)
        _GOLD_PRICE_CACHE["last_fail_ts"] = 0.0
    else:
        _GOLD_PRICE_CACHE["last_fail_ts"] = now
    return result


def _cache_view():
    """一次性读到同一份 (data, ts):只读 `view` 一个引用(与 fx_rates 同款,Review R2 P2)。"""
    return _paired_view(_GOLD_PRICE_CACHE)


def _store_gold(result: dict, now: float) -> None:
    if isinstance(_GOLD_PRICE_CACHE, _PairedCache):
        _GOLD_PRICE_CACHE.set_pair(result, now)
    else:
        _GOLD_PRICE_CACHE["data"] = result
        _GOLD_PRICE_CACHE["ts"] = now
        _GOLD_PRICE_CACHE["view"] = {"data": result, "ts": now}


def _last_good_versioned():
    data, ts = _cache_view()
    return dict(data), ts


def fetch_gold_prices(force_refresh: bool = False):
    """抓取黄金行情,返回 {qt_code: {...}}(逻辑见 `fetch_gold_prices_versioned`,这里只丢掉版本)。"""
    return fetch_gold_prices_versioned(force_refresh)[0]


def fetch_gold_prices_versioned(force_refresh: bool = False):
    """抓取黄金 ETF (sh518880 华安黄金) 与伦敦金现货 (hf_XAU);返回 `(行情, 该份数据的缓存时刻)`。

    - 伦敦金使用腾讯 hf_XAU 报价。
    - 上海金现货缺少稳定数据源，
      改用 sh518880（华安黄金 ETF，跟踪上海金现货 Au99.99）。
    - 60s TTL，空 dict 时调用方 fallback 到 _IDX_PRICE_CACHE 上一版。

    v1.9.45 三条新语义:
      - **失败负缓存**:上一轮全失败后的 `_GOLD_FAIL_COOLDOWN_SEC` 内直接返 last-good,
        不出网 —— 否则上游挂掉时每条 dashboard 请求都在替后台做故障重试(各 2 次 HTTP)。
      - **单飞**:拿到 `_GOLD_LOCK` 后**重查一遍**新鲜度,等锁期间别人刚刷过就直接复用,
        不再打第二遍。
      - ☠ **正常请求绝不排队**(review 修复轮 P1-3):锁**非阻塞**获取,拿不到就说明
        后台预热或另一条请求正在出网 —— 立刻返回 last-good(从没成功过则返回空),
        **不等待、也不再出网**。用阻塞 `with lock` 的话,请求会整段排在预热的一轮
        (黄金两路各 2s、实测可达约 4s)后面,等于把刚从热路径搬走的长尾又搬回来。
        代价是那一条请求拿到的可能是 60s 前的 last-good —— 黄金 60s TTL 本就允许「稍旧」,
        比让首屏多等几秒划算得多。

    Args:
        force_refresh: True 时绕过 TTL 与失败冷却,并**保留阻塞等锁**的调试语义
            (调试 / 测试要的就是「真去抓一轮」,不是「立刻拿旧值」)。
    """
    if not force_refresh:
        now = time.time()
        if _gold_fresh(now, _GOLD_TTL_SEC) or _gold_in_fail_cooldown(now):
            return _last_good_versioned()
        if not _GOLD_LOCK.acquire(blocking=False):
            # 同族抓取已在途:让路,直接给 last-good(从没成功过时就是 {})。
            return _last_good_versioned()
        try:
            now = time.time()
            if _gold_fresh(now, _GOLD_TTL_SEC) or _gold_in_fail_cooldown(now):
                return _last_good_versioned()
            result = _refresh_gold_locked(now)
            # 本轮两路皆空 → 退回 last-good(从没成功过时它就是 {},调用方照旧 fallback
            # 到 _IDX_PRICE_CACHE 上一版,与旧行为逐字相同)。
            return (dict(result), now) if result else _last_good_versioned()
        finally:
            _GOLD_LOCK.release()
    with _GOLD_LOCK:
        now = time.time()
        result = _refresh_gold_locked(now)
        return (dict(result), now) if result else _last_good_versioned()


def peek_gold_prices():
    """只读窥视进程内黄金缓存(v1.13.0 首页永不重建 阶段 A):返回 `(last-good 行情副本, 该份数据的缓存时刻 ts)`。

    不出网、不等锁、不改任何状态;返回形状与 `fetch_gold_prices()` 命中 TTL 时相同,数据与 ts 来自同一份视图。
    从没成功过时为 `({}, 0.0)`。`ts` 供状态机版本向量的 `gold_as_of` 分量使用。
    """
    return _last_good_versioned()


def warm_gold_prices(max_age_sec: float = None) -> bool:
    """后台预热:缓存年龄到 `max_age_sec` 就**提前**刷一次,让请求侧永远命中 TTL 内的缓存。

    返回「本次是否真去抓了」。四种情况直接返回 False,不出网:
      - 缓存还新(年龄 < `max_age_sec`);
      - 上一轮全失败且仍在 `_GOLD_FAIL_COOLDOWN_SEC` 冷却内(防 5s 节拍把两路各 2s 的
        超时空转成刷新风暴);
      - **已有同族抓取在途**(`_GOLD_LOCK` 拿不到)—— 预热让路,绝不排队再打一遍;
      - 抓取本身抛异常(吞掉,热流不因旁路预热挂掉)。
    """
    threshold = _GOLD_WARM_AGE_SEC if max_age_sec is None else max_age_sec
    now = time.time()
    if _gold_fresh(now, threshold) or _gold_in_fail_cooldown(now):
        return False
    if not _GOLD_LOCK.acquire(blocking=False):
        return False
    try:
        now = time.time()
        if _gold_fresh(now, threshold) or _gold_in_fail_cooldown(now):
            return False
        _refresh_gold_locked(now)
        return True
    except Exception as e:      # noqa: BLE001 — 预热是旁路,绝不能打断热流节拍
        logger.debug("黄金预热异常: %s", e)
        return False
    finally:
        _GOLD_LOCK.release()
