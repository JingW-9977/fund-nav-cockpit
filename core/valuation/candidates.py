"""候选估值计算(v1.0 重构 M1.4,从 core/engine/monitor.py 迁出,行为零变化)。

把"每个候选源给出多少涨跌幅"这件事独立出来:
- calc_fit_rate:anchor 拟合涨幅(只计当日有效指数)
- calc_fx_adjustment / fx_pct_for_anchor:QDII 外盘 FX 调整(叠加到 fit)
- fit_effective_pair / fit_effective_date:纯拟合路径的"代表交易日"(含 QDII T+1 偏移)

纯函数,不依赖持仓、不做 IO。详细 rationale 见 docs/LOGIC.md §三/§四/§十.1。
(两阶段估值的阶段一 resolve_official_rate / 阶段二 resolve_estimated_rate 仍留在
LiveMonitorEngine,因现有测试以 patch.object 校验其分支;M3 重写择源时再迁出。)
"""
from __future__ import annotations

import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from core.safe_num import safe_finite
from core.valuation import nav_alignment, regions
from core.valuation.constants import _ANCHOR_CURRENCY, _FX_CHANGE_PCT_CLAMP
from core.valuation import fx_quality
from core.valuation.fx_quality import fx_quote_is_current, fx_quote_matches_session

logger = logging.getLogger(__name__)


def quote_is_live(p):
    '报价「活性」:volume == 0 视为死报价 / 未成交占位行,不作 fit 证据。'
    if not isinstance(p, dict):
        return False
    vol = p.get("volume")
    if vol is None:
        return True
    # ★ v1.9.26 codex round-1 P2:这里**故意不用 safe_finite** —— 它把非有限值判成
    # 「不可用」,而本函数的 grandfather 语义是「不可解析 → 按活」,两者一叠加就会把
    # NaN / -inf 的 volume 从「死报价」翻成「活报价」,**弱化**这道活性闸(v1.9.3 #5
    # 引入它正是为了挡死锚合成行)。而 `core/data.py` 的行情文本解析确实会把 "nan" /
    # "-inf" 解析成对应 float(float("nan") 不抛),这条路径真实可达。
    # 故保留原比较语义,只把 OverflowError 补进 except:NaN / -inf 仍 `> 0` 为假 = 死报价。
    try:
        return float(vol) > 0
    except (TypeError, ValueError, OverflowError):
        return True


def _anchor_day_context(strat, nav_date, prices):
    """anchor「日期资格」判定单一真源(v1.8.14),返回 (anchor, p, p_date, is_overseas_anchor, eligible)。

    此前 calc_fit_rate / fit_effective_pair / calc_fx_adjustment 各写一遍「anchor→报价→p_date→
    海外与否→nav_date 比较」,靠注释"镜像 calc_fit_rate 拓扑"约定同步 —— 日期边界是历史 bug
    高发区,三处漂移会污染 pending 配对 key / FX 资格,抽成单一 helper 结构性杜绝。

    eligible 语义(与原三函数逐位一致):
      - BOND / p_date 缺失 → False(anchor/p 仍返回,供调用方读报价字段);
      - 海外锚:nav_date <= p_date(QDII 净值落后 1 天);
      - 域内锚:nav_date <  p_date;
      - v1.9.3 #5:报价活性闸 —— 死报价 / 未成交占位(quote_is_live=False)一律不合格,
        fit / FX / pending key 三消费点同步免疫(影子锚同经 calc_fit_rate,一并覆盖)。
    algo_id 统一 .get 取(原 calc_fit_rate 用 strat["algo_id"] 硬取,畸形缺字段会 KeyError;
    另两函数本就 .get —— 统一后缺字段按非 BOND 处理,合法 strategy 零行为变化)。
    """
    if strat.get("algo_id") == "BOND":
        return None, {}, "", False, False
    anchor = strat.get("anchor", "sh000300")
    p = prices.get(anchor, {})
    p_date = p.get("date", "")
    if not p_date:
        return anchor, p, "", False, False
    is_overseas_anchor = anchor in regions.overseas_qt_codes()
    eligible = (nav_date <= p_date) if is_overseas_anchor else (nav_date < p_date)
    if eligible and not quote_is_live(p):
        eligible = False
    return anchor, p, p_date, is_overseas_anchor, eligible


def fit_effective_date(strat, nav_date, prices, is_overseas=False,
                       us_nav_day_mode=nav_alignment.NAV_DAY_MODE_US_SAME):
    """纯拟合路径下 pending_estimates 应使用的 nav_date(代表交易日)。thin wrapper。"""
    return fit_effective_pair(strat, nav_date, prices, is_overseas,
                              us_nav_day_mode=us_nav_day_mode)[0]


def fit_effective_pair(strat, nav_date, prices, is_overseas=False,
                       us_nav_day_mode=nav_alignment.NAV_DAY_MODE_US_SAME):
    """返回 (final_effective, pre_shift_effective)。

    final_effective:本次估值真正写入 pending 的 key("代表交易日"),真外盘 QDII 路径可能
    相对 p_date 偏移。pre_shift_effective:偏移前原始值,用于 v0.5.66→v0.5.67 升级迁移
    (防同一 NAV 双配对)。日期资格走 _anchor_day_context 单一真源(与 calc_fit_rate /
    calc_fx_adjustment 同源)。详见 docs/LOGIC.md §十.2。

    v1.8.16:真外盘 **us** 锚不再硬编码 +1(v0.5.67 全局假设已被 2026-07-06 对表证伪),
    改走 nav_alignment.us_session_nav_date(p_date, us_nav_day_mode)—— 调用方按 fund code
    从显式配置表解析 mode 传入。v1.11.0 全量审查坐实 hk 真外盘默认 +1 同样错日，
    因此所有真外盘锚统一走该模式；默认 same-day，逐基金仍可显式覆盖 next-day。
    """
    anchor, _p, p_date, is_overseas_anchor, eligible = _anchor_day_context(strat, nav_date, prices)
    if not eligible:
        return ("", "")
    # 真外盘 anchor(_ANCHOR_CURRENCY)才偏移;CN-listed ETF anchor p_date 已是 A 股交易日。
    if is_overseas_anchor and is_overseas and anchor in _ANCHOR_CURRENCY:
        return (nav_alignment.us_session_nav_date(p_date, us_nav_day_mode), p_date)
    return (p_date, p_date)


def fit_anchor_quote_time(strat, prices):
    """v1.6.62:fit 路径 anchor 的实时报价时刻 → "YYYY-MM-DD HH:MM"(无 GSZ gztime 时 est_time 回退)。

    纯拟合基金(无天天基金 GSZ 实时估值,如摩根日本 007280)原先 est_time=None → 前端显示 "—"。
    fit 拓扑就是单 anchor(`calc_fit_rate` 同源),其实时报价自带 date(YYYYMMDD)+ time(HHMM,
    见 core/data.py::get_prices),用它当估值时戳:收盘后冻结在最后一笔报价,不随 monitor cycle
    漂移(优于回退 now())。anchor 缺报价 / 无 date → ""(交回调用方,保持 None 老行为)。
    time 缺失(报价只给 date)→ 返纯日期 "YYYY-MM-DD"(仍优于 None,合 "代表交易日" 口径)。
    """
    if strat.get("algo_id") == "BOND":
        return ""
    anchor = strat.get("anchor", "sh000300")
    p = prices.get(anchor, {})
    d = (p.get("date") or "")[:8]
    if len(d) != 8 or not d.isdigit():
        return ""
    out = f"{d[:4]}-{d[4:6]}-{d[6:8]}"
    t = (p.get("time") or "")[:4]
    if len(t) == 4 and t.isdigit():
        out += f" {t[:2]}:{t[2:]}"
    return out


def calc_fit_rate(strat, nav_date, prices):
    """计算拟合涨幅。日期资格走 _anchor_day_context 单一真源(海外锚 nav_date <= p_date,
    QDII 净值落后 1 天;域内 nav_date < p_date)。报价涨幅缺失 / 非数字 / 非有限时
    返回 None,不把缺数据静默伪装成 0 涨跌。"""
    _anchor, p, _p_date, _is_overseas_anchor, eligible = _anchor_day_context(strat, nav_date, prices)
    if not eligible:
        return None
    return safe_finite(p.get("change_pct"))


def bind_session_fx(entry, prices, fx_rates, *, anchors=None):
    """保存已验证的指数/FX 配对，供同一已收盘场次跨午夜后继续估值。"""
    rates = dict(fx_rates or {})
    saved = entry.get("session_fx_quotes")
    records = dict(saved) if isinstance(saved, dict) else {}
    now = fx_quality.time.time()
    for anchor in (prices if anchors is None else anchors):
        pair = _ANCHOR_CURRENCY.get(anchor)
        if pair is None:
            continue
        price = prices.get(anchor) or {}
        if not isinstance(price, dict) or not quote_is_live(price):
            continue
        day = price.get("date")
        change = safe_finite(price.get("change_pct"))
        quote = rates.get(pair)
        pct = safe_finite(quote.get("change_pct")) if isinstance(quote, dict) else None
        if (change is not None and pct is not None and abs(pct) <= _FX_CHANGE_PCT_CLAMP
                and fx_quote_is_current(quote, now=now) and fx_quote_matches_session(quote, anchor, day)):
            records[anchor] = {
                "session_date": day, "anchor_change_pct": change, "captured_at": now,
                "quote": {"ts": quote["ts"], "change_pct": pct},
            }
    # 每锚只保留最近一份，写入与估值 entry 共用 CAS；无历史时不伪造闭市场次汇率。
    records = {anchor: record for anchor, record in records.items() if anchor in _ANCHOR_CURRENCY}
    if records:
        entry["session_fx_quotes"] = records
        rates["_session_fx_quotes"] = records
    return rates


LAST_FRESH_FX_KEY = "last_fresh_fx"
SESSION_FRESH_FX_KEY = "session_fresh_fx"
# 只为 L2 按 session 找回对应报价；覆盖长假并限制单基金 cache 增长。
SESSION_FRESH_FX_MAX_DAYS = 16
_SESSION_FX_CLOSE_CANDIDATES = ("1300", "1600")


CLOSE_RECOVERY_MAX_LAG_SECONDS = 7500


def _et_date_of(ts):
    """epoch → 美东日历日 "YYYYMMDD";非法返回 ""。与 fx_quote_matches_session 同一把尺。"""
    try:
        return datetime.fromtimestamp(float(ts), ZoneInfo("America/New_York")).strftime("%Y%m%d")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _bounded_session_fx_samples(existing, record, et_date):
    """保留半日/常规收盘前最后一笔及当日最新一笔，单日最多三条。"""
    old = existing if isinstance(existing, list) else [existing]
    samples = [item for item in [*old, record] if isinstance(item, dict)]
    by_ts = {}
    for item in samples:
        ts = safe_finite(item.get("ts"))
        if ts is not None and _et_date_of(ts) == et_date:
            by_ts[ts] = item
    if not by_ts:
        return []
    keep = {max(by_ts)}
    for hhmm in _SESSION_FX_CLOSE_CANDIDATES:
        close_ts = datetime.strptime(et_date + hhmm, "%Y%m%d%H%M").replace(
            tzinfo=ZoneInfo("America/New_York")).timestamp()
        before = [ts for ts in by_ts if ts <= close_ts]
        if before:
            keep.add(max(before))
    return [by_ts[ts] for ts in sorted(keep)]


def _same_fx_quote(saved, record):
    """除 `captured_at` 外逐字段相同 = 同一笔报价;旧记录须带合法采集时刻才沿用。"""
    if not isinstance(saved, dict) or safe_finite(saved.get("captured_at")) is None:
        return False
    return ({k: v for k, v in saved.items() if k != "captured_at"}
            == {k: v for k, v in record.items() if k != "captured_at"})


def bind_last_fresh_fx(entry, fx_rates, anchors=None):
    """v1.10.23(设计稿 §5.2):把本轮**新鲜**的 FX 报价留痕到 entry["last_fresh_fx"]。

    与 `session_fx_quotes` 并列、语义独立:后者是「指数涨幅逐位相等才可延用」的冻结配对,
    `last_fresh_fx` 保留「最后一次见到的新鲜 FX」供节后整段补算；
    `session_fresh_fx` 同时按美东日保留有界历史，供 L2 找回属于目标 session 的收盘报价。
    每轮凡 `fx_quote_is_current(quote)` 为真即更新(不限是否在 session 内)。同一笔报价(除
    `captured_at` 外逐字段相同)沿用旧记录，`captured_at` 记首次采集时刻:读取方只用 ts / price /
    change_pct / et_date / source,每轮刷新采集时刻只会让报价没变的分片整片重写。

    `anchors` 给定时只处理这些锚对应的 pair(None = 全部 `_ANCHOR_CURRENCY` pair)。
    纯写 entry,不改 fx_rates、不参与任何估值判定;旧 entry 无该键时自然创建。
    """
    if not isinstance(entry, dict) or not isinstance(fx_rates, dict):
        return
    if anchors is None:
        pairs = set(_ANCHOR_CURRENCY.values())
    else:
        pairs = {_ANCHOR_CURRENCY[a] for a in anchors if a in _ANCHOR_CURRENCY}
    if not pairs:
        return
    saved = entry.get(LAST_FRESH_FX_KEY)
    records = dict(saved) if isinstance(saved, dict) else {}
    saved_sessions = entry.get(SESSION_FRESH_FX_KEY)
    session_records = dict(saved_sessions) if isinstance(saved_sessions, dict) else {}
    now = fx_quality.time.time()
    changed = False
    for pair in sorted(pairs):
        quote = fx_rates.get(pair)
        if not isinstance(quote, dict) or not fx_quote_is_current(quote, now=now):
            continue
        ts = safe_finite(quote.get("ts"))
        price = safe_finite(quote.get("price"))
        pct = safe_finite(quote.get("change_pct"))
        if ts is None or price is None or pct is None or price <= 0:
            continue
        et_date = _et_date_of(ts)
        if not et_date:
            continue
        record = {
            "ts": ts,
            "price": price,
            "prev_close": safe_finite(quote.get("prev_close")),
            "change_pct": pct,
            "source": str(quote.get("source") or ""),
            "et_date": et_date,
            "captured_at": now,
        }
        if _same_fx_quote(records.get(pair), record):
            record = records[pair]
        records[pair] = record
        pair_sessions = session_records.get(pair)
        pair_sessions = dict(pair_sessions) if isinstance(pair_sessions, dict) else {}
        pair_sessions[et_date] = _bounded_session_fx_samples(
            pair_sessions.get(et_date), record, et_date,
        )
        session_records[pair] = {
            day: pair_sessions[day]
            for day in sorted(pair_sessions)[-SESSION_FRESH_FX_MAX_DAYS:]
        }
        changed = True
    if changed:
        entry[LAST_FRESH_FX_KEY] = {p: r for p, r in records.items()
                                    if p in set(_ANCHOR_CURRENCY.values())}
        entry[SESSION_FRESH_FX_KEY] = {
            p: days for p, days in session_records.items()
            if p in set(_ANCHOR_CURRENCY.values()) and isinstance(days, dict)
        }


def close_recovery_fx(entry, anchor, session_date, *, now=None,
                      max_lag=CLOSE_RECOVERY_MAX_LAG_SECONDS, close_hhmm=None):
    """v1.10.23 L2「收盘 FX 回补」(设计稿 §4):返回该场可回补的 FX 记录或 None。

    命中条件(全部满足才返回,任一不满足返回 None):
    - anchor 是真外盘锚(命中 `_ANCHOR_CURRENCY`)且 entry 有同 pair/session 的历史记录，
      或旧缓存里有同 pair 的 `last_fresh_fx` 记录;
    - 该笔 FX 的美东日历日 == 该场 session_date(不跨美东日);
    - `0 <= close_ts - fx_ts <= max_lag`(默认 7500 秒,v1.12.9 前 3900;close_ts = 该场美东收盘时刻);
    - `fx_ts <= now`(报价非未来);
    - `|change_pct| <= _FX_CHANGE_PCT_CLAMP`(与主路径同一业务 clamp)。

    `close_hhmm` 给定时用它作该场收盘时刻(半日盘,调用方传
    `session_schedule.session_close_hhmm("us", session_date)`),缺省 "1600"。
    **只读**:不改 entry、不改 fx_rates,也不走 `fx_pct_for_anchor` / 冻结记录那条路径
    (设计稿 §3 非目标:不改它们的语义)。
    """
    if not isinstance(entry, dict):
        return None
    pair = _ANCHOR_CURRENCY.get(anchor)
    if pair is None:
        return None
    day = session_date if (isinstance(session_date, str) and len(session_date) == 8
                           and session_date.isdigit()) else ""
    if not day:
        return None
    hhmm = close_hhmm if (isinstance(close_hhmm, str) and len(close_hhmm) == 4
                          and close_hhmm.isdigit()) else "1600"
    try:
        close_dt = datetime.strptime(day + hhmm, "%Y%m%d%H%M").replace(
            tzinfo=ZoneInfo("America/New_York"))
        close_ts = close_dt.timestamp()
    except (ValueError, OverflowError, OSError):
        return None
    clock = fx_quality.time.time() if now is None else now
    # 新缓存按 session 精确取证，避免节后新报价覆盖假期前属于该 session 的收盘报价。
    # 旧缓存没有 session_fresh_fx 时继续回退单值 last_fresh_fx，平滑升级。
    saved_sessions = entry.get(SESSION_FRESH_FX_KEY)
    pair_sessions = saved_sessions.get(pair) if isinstance(saved_sessions, dict) else None
    rec = pair_sessions.get(day) if isinstance(pair_sessions, dict) else None
    session_candidates = rec if isinstance(rec, list) else [rec]
    eligible = []
    for item in session_candidates:
        if not isinstance(item, dict):
            continue
        item_ts = safe_finite(item.get("ts"))
        item_pct = safe_finite(item.get("change_pct"))
        if (
            item_ts is not None
            and item_ts > 0
            and item_ts <= close_ts
            and item_ts <= clock
            and item_pct is not None
            and abs(item_pct) <= _FX_CHANGE_PCT_CLAMP
            and item.get("et_date") == day
            and _et_date_of(item_ts) == day
        ):
            eligible.append(item)
    if session_candidates:
        rec = max(eligible, key=lambda item: safe_finite(item.get("ts"))) if eligible else None
    if not isinstance(rec, dict):
        saved = entry.get(LAST_FRESH_FX_KEY)
        rec = saved.get(pair) if isinstance(saved, dict) else None
    if not isinstance(rec, dict):
        return None
    ts = safe_finite(rec.get("ts"))
    pct = safe_finite(rec.get("change_pct"))
    if ts is None or pct is None or ts <= 0 or abs(pct) > _FX_CHANGE_PCT_CLAMP:
        return None
    # 美东日必须是该场自己那天:等价于「不跨 session」,并顺带挡住「用周一汇率补周五场」。
    et_date = rec.get("et_date")
    if not isinstance(et_date, str) or et_date != day:
        return None
    if _et_date_of(ts) != day:
        # 记录里的 et_date 与 ts 自相矛盾(脏 cache / 手改)→ 不采信。
        return None
    lag = close_ts - ts
    if not 0 <= lag <= max_lag:
        return None
    if ts > clock:
        return None
    return {
        "pair": pair,
        "change_pct": pct,
        "ts": ts,
        "lag_seconds": int(round(lag)),
        "source": str(rec.get("source") or ""),
        "price": safe_finite(rec.get("price")),
    }


def fx_pct_for_anchor(idx_code, fx_rates, *, session_date=None, anchor_change_pct=None):
    """查 anchor 对应的 FX change_pct(pp),返 (pct, pair) 或 (None, None)。

    非 _ANCHOR_CURRENCY 命中 / fx_rates 缺该 pair / pct 非数字 / NaN / inf /
    |pct| > _FX_CHANGE_PCT_CLAMP → (None, None) 降级到无 FX 调整。详见 docs/LOGIC.md §十.1。
    """
    if not fx_rates:
        return None, None
    pair = _ANCHOR_CURRENCY.get(idx_code)
    if not pair:
        return None, None
    info = fx_rates.get(pair)
    if (not fx_quote_is_current(info)
            or (session_date is not None and not fx_quote_matches_session(info, idx_code, session_date))):
        records = fx_rates.get("_session_fx_quotes")
        record = records.get(idx_code) if isinstance(records, dict) else None
        if not fx_quality.frozen_fx_quote_is_usable(record, idx_code, session_date, anchor_change_pct):
            return None, None
        info = record["quote"]
    # NaN / inf 守门:fx_rates 层已有 isfinite,这里再守一层防 cache 反序列化脏数据。
    pct_f = safe_finite(info.get("change_pct"))
    if pct_f is None:
        return None, None
    if abs(pct_f) > _FX_CHANGE_PCT_CLAMP:
        # 业务侧 clamp:FX pct 超阈视为业务异常,降级到无 FX 调整(记 debug 便于排查 QDII 偏差)。
        logger.debug("FX %s pct=%.2fpp 超业务侧 clamp(±%.1fpp),放弃调整", pair, pct_f, _FX_CHANGE_PCT_CLAMP)
        return None, None
    return pct_f, pair


def calc_fx_adjustment(strat, nav_date, prices, fx_rates):
    """计算应叠加到 calc_fit_rate 输出上的 FX 总 pp,返 (fx_adj_pp, fx_pair)。

    与 calc_fit_rate 共用 _anchor_day_context 单一真源。INDEX 单 anchor 命中外盘返该 pair;
    BOND / 无可用指数 / 域内锚 / fx_rates 缺数据 → (0.0, None)。详见 docs/LOGIC.md §十.1。
    """
    if not fx_rates:
        return 0.0, None
    anchor, p, p_date, is_overseas_anchor, eligible = _anchor_day_context(strat, nav_date, prices)
    if eligible and is_overseas_anchor:
        fx_pct, fx_pair = fx_pct_for_anchor(anchor, fx_rates, session_date=p_date,
                                          anchor_change_pct=p.get("change_pct"))
        if fx_pct is not None:
            return fx_pct, fx_pair
    return 0.0, None
