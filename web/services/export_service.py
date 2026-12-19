"""CSV 导出服务。

导出 4 类数据,全部以 UTF-8 BOM 开头(让 Excel 在中文字段不乱码),
返回 (filename, csv_bytes) 由 route 层包成 StreamingResponse。

设计:
- 不做分页 / 不做条件过滤:用户场景是"一次性下载整张表带回家",
  所有过滤前端可在 Excel 里做;后端只保证字段全、口径与 UI 一致。
- 用 csv.writer + StringIO,不引入 openpyxl 依赖。Excel 打开 .csv 自动识别。
- 金额字段保持 Decimal 字符串(避免浮点精度漂),涨幅/收益率保留 4 位小数。
"""
from __future__ import annotations

import csv
import io
from decimal import Decimal

from core import funds_schema, hk_mutual
from core.money import stored_decimal, strict_decimal
from core.funds_schema import FundViews
from core.safe_num import safe_finite
from core.user_store import require_store
from core.timeutil import parse_ymd, today_bjt, ymd_sort_key
from web.fund_ops import _row_pending_fields
from web.fund_sanitizer import history_rows
from web.services.monitor_service import get_monitor_result
from web.services.snapshot_service import get_portfolio_history


_BOM = "﻿"  # Excel UTF-8 识别头

# CSV 公式注入防御:首字符为 = + - @ \t \r 的字段在 Excel 打开时会被当作公式执行。
# 本系统数据为单用户自录,触发自害模型,但导出的 CSV 可能转发给他人,因此在导出层
# 统一做转义。OWASP 推荐:首字加单引号 ',Excel 显示时会去掉前缀但不会执行。
# 字符集参考:https://owasp.org/www-community/attacks/CSV_Injection
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _is_plain_number(s: str) -> bool:
    """字符串是否为纯有限数值(Excel 会当数字而非公式)。

    用于放行 _fmt_decimal 的产物(如 "-3.2000" / "+1.5"):Excel 把前导负号数字识别为
    负数、不当公式执行,无需转义。"-1+2" / "=cmd" / "@x" 这类 float() 失败 → 仍转义。
    非有限值("inf"/"nan")排除(isfinite),保持转义。
    """
    return safe_finite(s) is not None


def _sanitize_cell(cell):
    """对字符串单元做公式注入转义;非字符串原样返回。

    v1.6.16(deep-audit):纯数值字符串不转义 —— 否则负收益/负涨幅(如 "-3.2000")被加单引号
    变文本,Excel 无法参与 SUM/筛选/计算,"带回家在 Excel 算" 的核心场景对所有亏损列失效。
    注意不能简单从 _FORMULA_PREFIXES 删 "-":"-1+2" 这类前导负号的表达式 Excel 仍按公式解析,
    故只放行能干净 float 化的纯数值。
    """
    if isinstance(cell, str) and cell and cell[0] in _FORMULA_PREFIXES:
        if _is_plain_number(cell):
            return cell
        return "'" + cell
    return cell


def _to_csv_bytes(rows: list[list], header: list[str]) -> bytes:
    """rows + header → UTF-8 BOM CSV bytes。每个字符串字段过 _sanitize_cell 防公式注入。"""
    buf = io.StringIO()
    buf.write(_BOM)
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow([_sanitize_cell(c) for c in header])
    for row in rows:
        writer.writerow([_sanitize_cell(c) for c in row])
    return buf.getvalue().encode("utf-8")


def _fmt_decimal(v, places: int = 4) -> str:
    """Decimal / float / None → 字符串。None / 空 → ''。"""
    if v is None:
        return ""
    try:
        if isinstance(v, Decimal):
            return f"{v:.{places}f}"
    except (TypeError, ValueError):
        return ""
    # v1.9.26:非 Decimal 分支先落成有限 float 再格式化 —— 超大 JSON 整数在
    # f"{x:.4f}" 这一步就 OverflowError(int.__format__ 内部要转 float),
    # 不可用 → 空串,与本函数既有的「非法值出空串」语义一致。
    fv = safe_finite(v)
    return f"{fv:.{places}f}" if fv is not None else ""


def _nav_cell(code, value) -> str:
    """互认净值最多十位小数，保留成交精度，不经二进制浮点。"""
    if not hk_mutual.is_mutual(code):
        return _fmt_decimal(value, 4)
    nav = strict_decimal(value)
    if nav is None or nav <= 0 or nav.adjusted() > 7 or nav.as_tuple().exponent < -10:
        return ""
    return format(nav, "f")


def _fname(prefix: str) -> str:
    return f"{prefix}-{today_bjt().isoformat()}.csv"


def _funds_view(store, consumer: str) -> FundViews:
    """funds.json 的**只读净化视图**(v1.9.23 R5,codex 第一轮 P2#3)。

    下面两个导出都在行级用 `item.get(...)`,一条非 dict 脏行(磁盘损坏 / 手改 funds.json)
    就让 `/api/export/funds.csv`、`/api/export/transactions.csv` 直接 500 —— 而"把数据导出来看看"
    恰恰是坏数据时最该能用的自救手段。净化后 code/name 由 `core.fund_sanitizer` 判据保证
    是非空 str(缺 name 兜底成 code),非 dict / 缺 code 的行跳过。

    ★ 只影响本次读取视图,**绝不写回 funds.json**:导出全程只读,磁盘坏行原样保留,
    条数与原始下标由读取链限频告警如实记录。
    ★ v1.12.23 T11 第③组:改读加载边界的 `FundTable.views`(与 `sanitize_fund_list` 结果逐位相同、同一条
    脏行告警),不再自己跑行级判据。
    """
    table = require_store(store).load_funds_table()
    return funds_schema.read_views(table, consumer=consumer, scope=store.username)


def export_positions_csv(store) -> tuple[str, bytes]:
    """当前持仓 CSV(含市值/收益率/今日估值)。复用 get_monitor_result 保证口径一致。"""
    monitor = get_monitor_result(store=store)
    from web.fund_ops import PNL_METHOD_UNAVAILABLE, build_positions_payload
    # codex v1.9.0 P2:store 必须贯穿到 positions 构建 —— overlay 的用户私有缓存
    # (buy_ljjz 分红修正/盘中快照)决定收益口径,漏传会与页面 /api/portfolio 不一致
    payload = build_positions_payload(monitor, store=store)
    header = [
        "代码", "名称", "份额", "成本价", "净值", "市值", "持仓成本",
        "收益率(%)", "实时涨幅(%)", "占比(%)", "今日真实", "待结算", "互认定投待核扣款笔数",
    ]
    rows = []
    for p in payload.get("positions", []):
        # v1.10.17(T38):cleared_today 是「今日已清仓」的虚拟行(shares=0,只承载卖出浮动),
        # 不是持仓,不进持仓 CSV;零份额但申购在途的基金本就不在 positions,见 funds.csv 的在途列。
        if p.get("cleared_today"):
            continue
        rows.append([
            p.get("code", ""),
            p.get("name", ""),
            _fmt_decimal(p.get("shares"), 4),
            _fmt_decimal(p.get("cost"), 4),
            _nav_cell(p.get("code"), p.get("nav")),
            _fmt_decimal(p.get("market_val"), 2),
            _fmt_decimal(p.get("total_cost"), 2),
            "" if p.get("pnl_method") == PNL_METHOD_UNAVAILABLE else _fmt_decimal(p.get("pnl_rate"), 4),
            _fmt_decimal(p.get("est_rate"), 4),
            _fmt_decimal(p.get("weight_pct"), 2),
            "是" if p.get("is_today_real") else "否",
            "是" if p.get("pending") else "否",
            p.get("mutual_unchecked_count", 0),
        ])
    return _fname("positions"), _to_csv_bytes(rows, header)


def export_funds_csv(store) -> tuple[str, bytes]:
    """全部基金(含清仓)CSV。直接投影 funds.json(净化只读视图),不算实时,不依赖外网。"""
    fund_list = _funds_view(store, "export_funds")
    # v1.10.17(T53):待结算笔数 = 赎回 + 申购(此前只数赎回,pending_buys 入队后导出看不到);
    # 追加两列把申购在途单独列出(笔数 / 扣款金额),与 /api/portfolio 汇总口径一致。
    header = ["代码", "名称", "份额", "成本价", "建仓日期", "买入次数", "卖出次数", "待结算笔数",
              "申购在途笔数", "申购在途金额", "互认定投待核扣款笔数"]
    rows = []
    for item in fund_list:
        # v1.9.23:子容器裸取在容器为 int 时 len() / 迭代都会抛 → /api/export/funds.csv 500。
        # sanitizer 的净化视图只保证 row 级(dict + code/name),不保证子容器类型。
        history = history_rows(item)
        buy_n = sum(1 for h in history if h.get("type") == "buy")
        sell_n = sum(1 for h in history if h.get("type") == "sell")
        # pending_sell_rows 已把 legacy 单值 pending_sell 合并在末尾,不用再单独 +1
        pending_row = _row_pending_fields(item)
        pending_n = pending_row["pending_sell_count"] + pending_row["pending_buy_count"]
        rows.append([
            item.get("code", ""),
            item.get("name", ""),
            _fmt_decimal(item.get("shares"), 4),
            _fmt_decimal(item.get("cost"), 4),
            item.get("created", ""),
            buy_n,
            sell_n,
            pending_n,
            pending_row["pending_buy_count"],
            _fmt_decimal(pending_row["pending_buy_amount"], 2),
            pending_row.get("mutual_unchecked_count", 0),
        ])
    return _fname("funds"), _to_csv_bytes(rows, header)


def export_transactions_csv(store) -> tuple[str, bytes]:
    """全部交易记录(buy + sell)CSV。按日期升序。"""
    fund_list = _funds_view(store, "export_transactions")
    header = ["日期", "代码", "名称", "类型", "份额", "净值", "费率", "盈亏", "申购金额", "原定日期"]
    rows = []
    for item in fund_list:
        # v1.9.23:history 为 dict 时裸迭代会拿到 key 字符串 → h.get() AttributeError
        for h in history_rows(item):
            # 互认回单更正保留最初日期；普通基金顺延使用记录的原定日期。不可解析时不猜。
            original = parse_ymd(h.get("mutual_original_date") if hk_mutual.is_mutual(item.get("code"))
                                 else h.get("applied_date"))
            rows.append([
                h.get("date", ""),
                item.get("code", ""),
                item.get("name", ""),
                "买入" if h.get("type") == "buy" else "卖出",
                _fmt_decimal(h.get("shares"), 4),
                _nav_cell(item.get("code"), h.get("nav")),
                _fmt_decimal(h.get("fee_rate"), 8),
                _fmt_decimal(h.get("pnl"), 2),
                _fmt_decimal(stored_decimal(h.get("amount"), "amount")[0], 2) if h.get("type") == "buy" else "",
                original.isoformat() if original else "",
            ])
    # R19-P1#3:交易导出按日历排序(r[0] 是原始日期串,混格式字典序与日历序相反;
    # 日期是 int 时原写法 TypeError 打挂导出)。同日再按 code 稳定排。
    rows.sort(key=lambda r: (ymd_sort_key(r[0]), str(r[1])))
    return _fname("transactions"), _to_csv_bytes(rows, header)


def export_portfolio_history_csv(store) -> tuple[str, bytes]:
    """组合历史快照 CSV(.fc_portfolio_history.json 全量)。"""
    history = get_portfolio_history(days=0, store=store)  # days=0 → 全部历史
    header = ["日期", "市值", "持仓成本", "收益率(%)", "持仓基金数", "标记不完整", "应有持仓数", "收益率对应成本"]
    rows = []
    for h in history:
        rows.append([
            h.get("date", ""),
            _fmt_decimal(h.get("market_val"), 2),
            _fmt_decimal(h.get("total_cost"), 2),
            _fmt_decimal(h.get("pnl_rate"), 4),
            h.get("fund_count", 0),
            "是" if h.get("partial") else "否",
            h.get("expected_fund_count", ""),
            _fmt_decimal(h.get("holding_pnl_cost"), 2),  # 未记录分母的旧历史留空
        ])
    return _fname("portfolio-history"), _to_csv_bytes(rows, header)
