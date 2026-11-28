"""境内 ETF 锚 IOPV 运行时影子 ``anchor_iopv``(2026-10;只观察、不进择源 / T20 / 证据账本)。

公式(``FORMULA_VERSION``):rate = (IOPV / ref_nav − 1) × 100,两者都取自锚 ETF 的 qt 行
(``core.data._etf_iopv_fields``:[78] IOPV、[81] 最新已公布单位净值)。盘中 [81] 是 NAV(T−1),
收盘后某个时点切到 NAV(T)(10-19 实测最早在 19:00 后,各只不同步);切换后 rate 会退化成
IOPV(T)/NAV(T)−1,晚间轮次若照常重写就会把样本写坏。所以写入有三道闸:

1. 墙钟窗口:北京时间 = 目标净值日 T,且 ``CAPTURE_WINDOW_START_HHMM`` ≤ 时刻 <
   ``CAPTURE_WINDOW_END_HHMM``(15:02–15:30。起点取展示证据 A 股收盘截面同款 2 分钟落定缓冲:
   10-19 实测上交所 ETF 15:00 首轮的 IOPV 还不是最终值);
2. 锚报价 date == T 且 time ≥ ``CLOSE_QUOTE_MIN_HHMM``(收盘截面);
3. 基期核对:同一报价日有盘中 ref_nav(盘中 = 报价 date 为北京今天且 time < 15:00)时,截面的
   ref_nav 必须与之相等,不等即拒写(``ref_nav_mismatch``),相等记 ``ref_check="intraday"``;
   当天没有盘中轮次(交易时段没有定时刷新,账户页面没打开的基金就没有)时照常写,记
   ``ref_check="unverified"``,评估前须用 ETF 自身 lsjz 离线核 ref_nav = NAV(T−1)。
前两道不过不出快照。写入后同一槽**不再覆盖**(monitor 按 model 合并时把本模型列为 sticky)。

范围:只限下方策展白名单 ``ANCHOR_WHITELIST``,monitor 侧另要求基金 is_overseas=False。
本模块是纯函数,零网络 / 零 IO / 零 env。
"""
from __future__ import annotations

from core.safe_num import safe_finite

MODEL_NAME = "anchor_iopv"
FORMULA_VERSION = "anchor_iopv_ref_nav_v1"
# 北京 15:02(A 股收盘 + 展示证据同款 2 分钟落定缓冲)到 15:30 取收盘截面。10-19 实测 [81] 最早
# 19:00 后才切到 NAV(T);有盘中基期的基金若在窗口内提前切换,第三道闸会拒写。
CAPTURE_WINDOW_START_HHMM = "1502"
CAPTURE_WINDOW_END_HHMM = "1530"
CLOSE_QUOTE_MIN_HHMM = "1500"
_REF_NAV_EQ_TOL = 1e-9
# 快照的基期核对结果:intraday = 与同日盘中 ref_nav 相等;unverified = 当天无盘中基期,待离线复核。
REF_CHECK_INTRADAY = "intraday"
REF_CHECK_UNVERIFIED = "unverified"

# 策展白名单:仅含 A 股成分的境内 ETF 锚。来源与依据(2026-10-18):
#   ① prod quant_cache 只读导出「代码 → strategy.anchor」(451 个 entry)+ 本机项目代码
#      ``regions.detect_overseas`` 离线判定:挂在 is_overseas=False 基金上的 ETF / LOF 锚 145 个
#      (211 只基金);
#   ② 按锚自身 qt 简称([1],2026-10-17 取)剔除非 A 股权益类 9 个:债券 sh511010 / sh511360、
#      港股通 sh513070 / sz159792、黄金现货 sh518880、商品期货 sz159980 / sz159981 / sz159985、
#      黄金股 sz159315(IOPV/NAV 偏差 −0.33%,远高于境内中位 0.03%,疑含港股成分,保守剔除);
#   ③ 每条注释 = 锚简称 + 2026-10-16 收盘 IOPV 对当日官净(当时 [81] 已切到 NAV(T))的偏差 +
#      prod 中挂这只锚的境内基金数 n。港股 / 美股 / 日本 / 跨境 / 商品 ETF 一律不在名单内
#      (港股 ETF 的 IOPV 停在 15:00、美股 ETF 盘中 IOPV≈上一净值×汇率,对同日净值都错位)。
# 新增锚须按同样口径逐条补来源;名单只决定「影子是否采样」,不影响任何现行估值。
ANCHOR_WHITELIST = frozenset({
    "sh512040",  # 价值ETF富国 +0.00% n=1
    "sh512070",  # 证券保险ETF易方达 -0.09% n=3
    "sh512200",  # 房地产ETF南方 +0.02% n=2
    "sh512220",  # TMTETF景顺 +0.06% n=1
    "sh512290",  # 生物医药ETF国泰 -0.01% n=1
    "sh512480",  # 半导体ETF国联安 +0.07% n=1
    "sh512680",  # 军工ETF广发 +0.03% n=1
    "sh512690",  # 酒ETF鹏华 +0.05% n=1
    "sh512720",  # 计算机ETF国泰 -0.01% n=1
    "sh512890",  # 红利低波ETF华泰柏瑞 -0.16% n=1
    "sh512950",  # 央企改革ETF华夏 +0.05% n=1
    "sh515050",  # 通信ETF华夏 +0.17% n=2
    "sh515060",  # 房地产ETF华夏 +0.00% n=1
    "sh515120",  # 创新药ETF广发 -0.08% n=1
    "sh515210",  # 钢铁ETF国泰 +0.02% n=1
    "sh515220",  # 煤炭ETF国泰 +0.00% n=1
    "sh515230",  # 软件ETF国泰 +0.03% n=1
    "sh515260",  # 电子ETF华宝 -0.37% n=1
    "sh515300",  # 300红利低波ETF嘉实 -0.02% n=1
    "sh515600",  # 央企创新ETF广发 -0.01% n=1
    "sh515680",  # 央企创新ETF嘉实 +0.00% n=1
    "sh515790",  # 光伏ETF华泰柏瑞 +0.01% n=2
    "sh515880",  # 通信ETF国泰 +0.06% n=3
    "sh515910",  # 质量ETF中金 +0.02% n=1
    "sh515960",  # 医药ETF嘉实 -0.05% n=1
    "sh515980",  # 人工智能ETF华富 -0.07% n=1
    "sh516010",  # 游戏ETF国泰 -0.01% n=1
    "sh516100",  # 金融科技ETF华夏 -0.02% n=1
    "sh516110",  # 汽车ETF国泰 +0.07% n=1
    "sh516150",  # 稀土ETF嘉实 -0.01% n=1
    "sh516380",  # 智能电动车ETF华宝 +0.07% n=1
    "sh516500",  # 生物科技ETF华夏 -0.03% n=1
    "sh516510",  # 云计算ETF易方达 +0.03% n=3
    "sh516550",  # 农业ETF嘉实 +0.04% n=2
    "sh516560",  # 养老ETF华宝 +0.10% n=1
    "sh516570",  # 石化ETF易方达 +0.01% n=1
    "sh516670",  # 畜牧养殖ETF招商 +0.02% n=1
    "sh516750",  # 建材ETF富国 +0.00% n=1
    "sh516780",  # 稀土ETF华泰柏瑞 +0.00% n=1
    "sh516840",  # 汽车ETF南方 +0.01% n=1
    "sh516860",  # 金融科技ETF博时 -0.01% n=1
    "sh516970",  # 基建ETF广发 -0.02% n=2
    "sh560080",  # 中药ETF汇添富 +0.02% n=1
    "sh560300",  # 电信ETF汇添富 +0.02% n=1
    "sh560350",  # 中证A50ETF摩根 +0.03% n=3
    "sh560500",  # 500质量成长ETF鹏扬 +0.09% n=1
    "sh560620",  # 公用事业ETF万家 +0.00% n=2
    "sh560690",  # 电信ETF鹏华 +0.02% n=1
    "sh560880",  # 家电ETF广发 +0.03% n=1
    "sh561170",  # 绿色电力ETF富国 +0.01% n=1
    "sh561330",  # 矿业ETF国泰 +0.00% n=1
    "sh561380",  # 电网设备ETF国泰 +0.00% n=1
    "sh561470",  # 畜牧养殖ETF天弘 +0.01% n=1
    "sh561560",  # 电力ETF华泰柏瑞 +0.01% n=1
    "sh561630",  # 红利质量ETF华泰柏瑞 +0.02% n=1
    "sh561700",  # 电力ETF博时 +0.00% n=2
    "sh562060",  # 标普A股红利ETF华宝 +0.06% n=1
    "sh562500",  # 机器人ETF华夏 -0.04% n=4
    "sh562530",  # 中证1000价值ETF华夏 +0.00% n=1
    "sh562590",  # 半导体设备ETF华夏 +0.00% n=1
    "sh562660",  # 中证2000ETF华夏 +0.10% n=1
    "sh562800",  # 稀有金属ETF嘉实 +0.01% n=2
    "sh562920",  # 信息安全ETF易方达 +0.00% n=1
    "sh562930",  # 软件ETF易方达 -0.05% n=2
    "sh563010",  # 电信ETF易方达 +0.03% n=1
    "sh563020",  # 红利低波ETF易方达 +0.01% n=2
    "sh563300",  # 中证2000ETF华泰柏瑞 +0.00% n=2
    "sh588020",  # 科创成长ETF易方达 -0.02% n=2
    "sh588160",  # 科创新材料ETF南方 -0.02% n=1
    "sh588190",  # 科创100ETF银华 -0.03% n=3
    "sh588350",  # 科创创业50ETF鹏扬 +0.15% n=2
    "sh588820",  # 科创200ETF华夏 -0.01% n=2
    "sh589130",  # 科创芯片ETF易方达 -0.11% n=1
    "sz159046",  # 绿电ETF天弘 +0.02% n=1
    "sz159123",  # 光伏ETF嘉实 +0.16% n=1
    "sz159156",  # 电池ETF万家 -0.07% n=1
    "sz159157",  # 有色金属ETF天弘 -0.13% n=2
    "sz159201",  # 自由现金流ETF华夏 -0.01% n=1
    "sz159206",  # 卫星ETF永赢 +0.03% n=1
    "sz159218",  # 卫星ETF招商 +0.06% n=2
    "sz159231",  # 通用航空ETF华宝 +0.31% n=2
    "sz159267",  # 航天ETF华安 -0.06% n=1
    "sz159276",  # 现金流ETF汇添富 -0.02% n=1
    "sz159301",  # 公用事业ETF华夏 +0.04% n=1
    "sz159309",  # 油气ETF汇添富 -0.05% n=1
    "sz159326",  # 电网设备ETF华夏 +0.03% n=1
    "sz159378",  # 通用航空ETF永赢 -0.13% n=1
    "sz159516",  # 半导体设备ETF国泰 -0.15% n=1
    "sz159528",  # 国企改革ETF富国 -0.03% n=1
    "sz159558",  # 半导体设备ETF易方达 -0.06% n=1
    "sz159560",  # 芯片ETF景顺 -0.09% n=1
    "sz159586",  # 计算机ETF南方 -0.13% n=1
    "sz159611",  # 电力ETF广发 +0.05% n=1
    "sz159619",  # 基建ETF国泰 +0.06% n=1
    "sz159625",  # 绿色电力ETF嘉实 +0.02% n=1
    "sz159637",  # 新能源车ETF东财 -0.03% n=1
    "sz159638",  # 航空航天ETF嘉实 -0.03% n=1
    "sz159647",  # 中药ETF鹏华 +0.00% n=2
    "sz159662",  # 交运ETF南方 +0.12% n=1
    "sz159663",  # 机床ETF华夏 +0.03% n=1
    "sz159667",  # 工业母机ETF国泰 +0.00% n=1
    "sz159671",  # 稀有金属ETF工银 -0.13% n=1
    "sz159697",  # 石油ETF鹏华 -0.08% n=1
    "sz159730",  # 家电ETF博时 +0.20% n=1
    "sz159736",  # 食品饮料ETF天弘 -0.03% n=3
    "sz159755",  # 电池ETF广发 -0.05% n=1
    "sz159770",  # 机器人ETF天弘 +0.00% n=1
    "sz159783",  # 科创创业50ETF华夏 +0.10% n=1
    "sz159795",  # 智能汽车ETF汇添富 -0.03% n=2
    "sz159796",  # 电池ETF汇添富 +0.00% n=2
    "sz159797",  # 医疗器械ETF汇添富 +0.00% n=1
    "sz159798",  # 消费ETF易方达 +0.09% n=1
    "sz159806",  # 新能源车ETF国泰 +0.05% n=1
    "sz159813",  # 半导体ETF鹏华 -0.25% n=1
    "sz159819",  # 人工智能ETF易方达 -0.12% n=1
    "sz159841",  # 证券ETF天弘 -0.12% n=3
    "sz159851",  # 金融科技ETF华宝 -0.09% n=1
    "sz159852",  # 软件ETF嘉实 -0.11% n=1
    "sz159859",  # 生物医药ETF天弘 -0.33% n=1
    "sz159861",  # 碳中和50ETF国泰 +0.06% n=1
    "sz159865",  # 养殖ETF国泰 +0.12% n=2
    "sz159869",  # 游戏ETF华夏 +0.02% n=1
    "sz159871",  # 有色ETF银华 -0.02% n=1
    "sz159883",  # 医疗器械ETF永赢 -0.09% n=1
    "sz159898",  # 医疗器械ETF招商 +0.15% n=1
    "sz159928",  # 消费ETF汇添富 -0.03% n=1
    "sz159933",  # 金融地产ETF国投瑞银 -0.03% n=1
    "sz159936",  # 可选消费ETF广发 +0.20% n=1
    "sz159939",  # 信息技术ETF广发 +0.03% n=1
    "sz159940",  # 金融地产ETF广发 -0.06% n=1
    "sz159967",  # 创业板成长ETF华夏 +0.00% n=1
    "sz159992",  # 创新药ETF银华 -0.06% n=3
    "sz159994",  # 通信ETF银华 -0.03% n=2
    "sz159996",  # 家电ETF国泰 +0.23% n=1
    "sz159997",  # 电子ETF天弘 +0.11% n=2
    "sz159998",  # 计算机ETF天弘 -0.06% n=1
})


PENDING_FIELDS = (
    "rate", "formula_version", "anchor", "iopv", "ref_nav", "premium_pct", "premium_basis",
    "quote_date", "quote_time", "ref_check", "captured_at",
)


def _hhmm(value) -> str:
    text = "".join(ch for ch in str(value or "") if ch.isdigit())
    return text[:4] if len(text) >= 4 else ""


def _ymd(value) -> str:
    text = "".join(ch for ch in str(value or "") if ch.isdigit())
    return text[:8] if len(text) >= 8 else ""


def quote_iopv_fields(quote) -> dict | None:
    """锚报价 → IOPV 影子原始字段(含 rate);缺 IOPV / ref_nav 或非有限 → None。"""
    if not isinstance(quote, dict):
        return None
    iopv = safe_finite(quote.get("iopv"))
    ref_nav = safe_finite(quote.get("ref_nav"))
    if iopv is None or ref_nav is None or iopv <= 0 or ref_nav <= 0:
        return None
    rate = safe_finite((iopv / ref_nav - 1.0) * 100.0)
    if rate is None:
        return None
    fields = {
        "rate": round(rate, 4),
        "iopv": iopv,
        "ref_nav": ref_nav,
        "quote_date": _ymd(quote.get("date")),
        "quote_time": _hhmm(quote.get("time")),
    }
    premium = safe_finite(quote.get("premium_pct"))
    basis = quote.get("premium_basis")
    if premium is not None and basis in ("iopv", "nav"):
        fields["premium_pct"] = premium
        fields["premium_basis"] = basis
    return fields


def capture_step(state, *, anchor, quote, target_date, now_date, now_hhmm, captured_at):
    """推进一轮 IOPV 影子状态机 → ``(new_state, snapshot | None)``。

    ``state`` 是 ``model_shadow_diag['anchor_iopv']``(上一轮返回值;非 dict 视同空)。
    返回的 new_state 与入参相等时调用方不必写回(诊断只在状态变化时落盘,避免每轮重写)。

    - 盘中(报价 date = 北京今天且 time < 15:00):记 ``ref_date`` / ``intraday_ref_nav``,不出快照;
    - 收盘截面窗口内:按模块 docstring 的三道闸判定,``last_capture`` 记本目标日的结果
      (captured / captured_unverified / no_iopv / waiting_close_quote / ref_nav_mismatch);
    - 其它时刻:状态不变。换锚时整份状态重来。
    """
    st = dict(state) if isinstance(state, dict) else {}
    if st.get("anchor") != anchor:
        st = {"anchor": anchor}
    fields = quote_iopv_fields(quote)
    target = _ymd(target_date)
    today = _ymd(now_date)
    now_t = _hhmm(now_hhmm)
    if fields is not None and fields["quote_date"] == today and fields["quote_time"] and (
        fields["quote_time"] < CLOSE_QUOTE_MIN_HHMM
    ):
        st["ref_date"] = fields["quote_date"]
        st["intraday_ref_nav"] = fields["ref_nav"]
        return st, None
    in_window = (
        bool(target) and today == target
        and CAPTURE_WINDOW_START_HHMM <= now_t < CAPTURE_WINDOW_END_HHMM
    )
    if not in_window:
        return st, None
    snapshot = None
    ref_check = None
    intraday_ref = safe_finite(st.get("intraday_ref_nav"))
    if fields is None:
        status = "no_iopv"
    elif fields["quote_date"] != target or fields["quote_time"] < CLOSE_QUOTE_MIN_HHMM:
        status = "waiting_close_quote"
    elif st.get("ref_date") != target or intraday_ref is None:
        status, ref_check = "captured_unverified", REF_CHECK_UNVERIFIED
    elif abs(intraday_ref - fields["ref_nav"]) > _REF_NAV_EQ_TOL:
        status = "ref_nav_mismatch"
    else:
        status, ref_check = "captured", REF_CHECK_INTRADAY
    if ref_check is not None:
        snapshot = {
            "formula_version": FORMULA_VERSION,
            "anchor": anchor,
            **fields,
            "ref_check": ref_check,
            "captured_at": str(captured_at or ""),
        }
    st["last_capture"] = {"target": target, "status": status}
    return st, snapshot
