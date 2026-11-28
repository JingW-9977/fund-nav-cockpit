"""Decimal 工具：金额域统一使用 Decimal，JSON 序列化时转定点字符串以避免 float 精度漂移。

本模块属于 core 层，无任何 Web 依赖。`web.decimal_utils` 通过 re-export 暴露相同接口。
"""
import json
import logging
import math
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

logger = logging.getLogger(__name__)

# 量化精度（固定小数位）
PLACES_SHARES = Decimal("0.01")   # 份额 2 位
PLACES_COST = Decimal("0.0001")   # 成本价 4 位
PLACES_NAV = Decimal("0.0001")    # 净值 4 位
PLACES_PNL = Decimal("0.01")      # 盈亏 2 位
PLACES_MONEY = Decimal("0.01")    # 通用金额 2 位
PLACES_TOTAL_COST = Decimal("0.00000001")  # 总成本真源 8 位，保留微量余仓成本

_ZERO = Decimal("0")


class DecimalOverflowError(ValueError):
    """quantize 失败时抛出（典型场景：1e308 等超出 Decimal 上下文精度的值）。
    上层应捕获并转 HTTP 400，避免静默截 0 写入业务数据。"""


class DirtyDecimal(Decimal):
    """洗数兜底产出的 0 —— **值等于 0,但携带「原值不可解析」这个事实**。

    ★ v1.9.23 codex R19-P1#1:业务 loader 把 `shares="坏值"` 洗成 `Decimal("0")`
    之后,下游所有 fail-closed 守门就再也分不出「真的 0 份」(watchlist 行的合法
    语义)与「坏数据兜出来的 0」—— 实测 `_reverse_inputs_broken` 对 `shares="坏值"`
    返 False,叠一笔 pending sell 后错误入账。把判据补在每个守门点治不了本:
    洗数在 core 层发生,守门在 web 层,中间任何一条新链路都会重新踩坑。

    所以把事实**贴在值本身**上:
    - 算术不传染 —— Decimal 的运算返回普通 Decimal,`DirtyDecimal(0) + x` 是
      Decimal,不会污染下游金额;
    - 序列化 / 落盘不受影响 —— `isinstance(o, Decimal)` 仍为 True,`decimal_default`
      照常,且落盘走 R14 保真还原写回原值,盘上永远看不到它;
    - 只有显式 `is_dirty_zero()` 检查看得见它,守门据此判「这行不可信」。

    与 R14 的 `dirty_money_slots` 登记表正交:登记表管**落盘保真**(需要整表上下文),
    本类管**内存可辨识**(单值自带,不怕列表重建 / 净化视图过滤丢上下文)。
    """
    __slots__ = ()


def is_dirty_zero(v: Any) -> bool:
    """这个值是不是洗数兜出来的 0(原值不可解析)。见 `DirtyDecimal`。

    守门里必须**先**问这一句再 `strict_decimal()` —— 后者眼中 DirtyDecimal 是
    一个完全合法的 Decimal("0"),放行。"""
    return isinstance(v, DirtyDecimal)


def usable_decimal(v: Any, *, positive: bool = False,
                   lo: Decimal | None = None, hi: Decimal | None = None) -> Decimal | None:
    """业务**写链**金额守门(v1.9.23 codex R22-P1#1):一个函数收拢四条判据 ——
    Dirty(洗数兜底的 0)/ 解析不出 / 非有限 / 越界一律返回 None。

    交易写链(monitor 结算、CRUD buy/sell、DCA 补录)在脏基数上算出的新值会
    **不可逆落账**(结算成 0 份 0 盈亏的流水、把"坏值"覆写成看似合法的持仓),
    比读链的假绿严重一个量级。所有写链读取现有持仓/待结算金额前必须过这一道;
    (原 health 的域检查与此同界,随 v1.12.62 删除 /api/health/data 一并移除。)

    None 语义由调用方决定:结算 → 抛进 retry/归档;CRUD → 409 拒绝写入;
    DCA → 跳过该基金不推游标。"""
    if is_dirty_zero(v):
        return None
    d = strict_decimal(v)
    if d is None:
        return None
    if positive and d <= 0:
        return None
    if lo is not None and d < lo:
        return None
    if hi is not None and d > hi:
        return None
    return d


# ══ 交易金额契约(单一真源,v1.9.23 codex R24-P1#2)═══════════════════════════
# 此前上下界/量化非零/份额关系容差散在 schema、CRUD、monitor、DCA、health 五处,
# 各写各的必然分叉:sell_shares=1e16 越过 schema 的 1e15 却在 health 全绿照常结算;
# BuyPayload(shares=0.001) 通过 gt=0 校验,落盘却量化成 0.00 而 history 记 0.001;
# engine 用 ±0.001 容差比份额、health 严格比较,1000.0005 被 health 宣称"持续失败"
# 而 engine 正常结算。收成一张表 + 两个函数,五处全部引用这里。
MAX_SHARES = Decimal("1e15")     # 与 schema 份额上限同界
MAX_COST = Decimal("1e9")
MAX_AMOUNT = Decimal("1e9")
MAX_NAV = Decimal("1e9")
MAX_TOTAL_COST = MAX_SHARES * MAX_COST
SHARES_REL_EPSILON = Decimal("0.001")   # 份额关系比较容差(engine 立扣/结算同款)

_ZERO_D = Decimal("0")
_MONEY_CONTRACT: dict = {
    # kind: (lo, hi, places, 量化后必须 > 0)
    "shares":          (_ZERO_D, MAX_SHARES, PLACES_SHARES, True),   # 交易份额
    "holding_shares":  (_ZERO_D, MAX_SHARES, PLACES_SHARES, False),  # 持仓份额(可 0)
    "cost":            (_ZERO_D, MAX_COST, PLACES_COST, False),
    "total_cost":      (_ZERO_D, MAX_TOTAL_COST, PLACES_TOTAL_COST, False),
    # v1.12.59:持仓「已收现金分红」(截至填写日的合计金额,可为 0);部分卖出按比例缩减，与总成本同精度
    "cash_dividend":   (_ZERO_D, MAX_TOTAL_COST, PLACES_TOTAL_COST, False),
    "amount":          (_ZERO_D, MAX_AMOUNT, PLACES_MONEY, True),
    "nav":             (_ZERO_D, MAX_NAV, PLACES_NAV, True),
    "fee_rate":        (_ZERO_D, Decimal("1"), None, False),
}


def contract_decimal(v: Any, kind: str, *,
                     preserve_nonzero: bool = False) -> tuple[Decimal | None, str | None]:
    """按契约表校验并**量化**一个金额,返回 `(量化后值, None)` 或 `(None, 原因)`。

    原因文案供 schema 422 / health 诊断直接拼接;调用方(结算)拿 None 一律走
    retry/归档,CRUD 拿 None 一律 4xx。kind 见 `_MONEY_CONTRACT`。

    `preserve_nonzero`(v1.9.23 codex R27-P2#2):非零输入被量化成 0 时判失败。
    R26 立的原则是「存量额外精度必须保留并实际参与计算」,shares 侧照此改走
    `stored_decimal`,**cost 侧漏了** —— 加权均价是除法结果,不量化会每笔买入
    多攒 28 位有效数字,所以量化必须留;但量化把一个 >0 的成本抹成 0 是**成本
    基数被抹平**,不是精度损失:实测 `cost=0.00001 / shares=1000` 的行买入
    0.01 份后 `contract_decimal(new_cost, "cost")` 返回 `Decimal("0.0000")`,
    契约的 `need_pos=False`(cost 合法可为 0:清仓行、watchlist 行)照单放行,
    落盘后持仓成本总额 0.01 → 0,持有收益变成「全是利润」、pnl_rate 转 null。
    整列改 need_pos=True 会误伤合法零成本行,所以按**调用点**开这个开关:
    只有「写入一个本该非零的派生成本」才要求量化后仍非零,拿 None 一律拒绝写入
    (CRUD 400 / 结算 retry→归档),绝不静默落一个假的 0。"""
    lo, hi, places, need_pos = _MONEY_CONTRACT[kind]
    if is_dirty_zero(v):
        return None, "无法解析"
    d = strict_decimal(v)
    if d is None:
        return None, "无法解析"
    if d < lo:
        return None, "为负" if lo == _ZERO_D else f"低于下界 {lo}"
    if d > hi:
        return None, f"超出契约上限 {hi}"
    if places is not None:
        try:
            q = d.quantize(places)
        except InvalidOperation:
            return None, "超出可表示范围"
    else:
        q = d
    if need_pos and q <= 0:
        return None, "量化后为 0"
    if preserve_nonzero and d != _ZERO_D and q == _ZERO_D:
        # d < lo 已挡掉负值,故这里 d 必 > 0:非零成本被量化抹平,拒绝写入。
        return None, "量化后为 0"
    return q, None


def stored_decimal(v: Any, kind: str) -> tuple[Decimal | None, str | None]:
    """**存量值**校验(v1.9.23 codex R26-P1#1):界/脏/有限/正负与 `contract_decimal`
    同一张表,但**不量化**、返回原精度值。

    「校验」与「归一化」必须拆开:contract_decimal 是**纯新输入/可损量化的
    派生值**的归一化(写入前量化,history 与落盘一致);磁盘上已存在的金额
    (现有 shares/cost、pending 的 sell_shares/old_cost/buy_amount),以及包含
    存量份额的加减结果,额外精度都必须保留并实际参与计算(user_cache_guard
    契约明文)。拿量化值算会与 CRUD 即时路径分叉 —— codex 实测 cost=0.00001
    的即时卖出与 pending 结算 PnL 相差 1e10;shares=0.001 的全卖 pending 被
    结算侧判「量化后为 0」永远归档。`need_pos` 的 kind 检查**原值** > 0。"""
    lo, hi, _places, need_pos = _MONEY_CONTRACT[kind]
    if is_dirty_zero(v):
        return None, "无法解析"
    d = strict_decimal(v)
    if d is None:
        return None, "无法解析"
    if d < lo:
        return None, "为负" if lo == _ZERO_D else f"低于下界 {lo}"
    if d > hi:
        return None, f"超出契约上限 {hi}"
    if need_pos and d <= 0:
        return None, "非正"
    return d, None


def holding_total_cost(item: Any) -> tuple[Decimal | None, str | None]:
    """读取持仓总成本真源；兼容投影必须由 1.0 loader 显式完成。"""
    if not isinstance(item, dict):
        return None, "行结构非法"
    if "total_cost" not in item:
        return None, "缺失"
    return stored_decimal(item.get("total_cost"), "total_cost")


def money_state_token(v: Any) -> str:
    """金额槽位的**状态令牌**(R26-P1#2):保留原值精度与 Dirty 身份。

    快照指纹 / monitor cache key 此前用 `str(D(v, PLACES_*))` —— 量化把
    shares 0 → 0.001 折叠成同一 token,清仓零点被锁死、5s monitor cache 同样碰撞。
    数值令牌从 `Decimal.as_tuple()` 无损去尾零:数值等价但字面不同的形态
    (Decimal('100') vs '100.00')仍同 token(这正是当年引入量化的动机),而不同
    数值绝不折叠;Dirty / 解析不出各有独立形态。

    不能用 `Decimal.normalize()`:它会先按当前 Decimal context(默认 28 位)舍入,
    两个只在第 29 位不同的合法存量值会碰成同一 token,重新引入状态漏检。"""
    if v is None:
        return "∅"
    if is_dirty_zero(v):
        return "dirty0"
    d = strict_decimal(v)
    if d is None:
        return f"raw:{v!r}"
    if d.is_zero():
        return "num:0"
    parts = d.as_tuple()
    digits = list(parts.digits)
    exponent = parts.exponent
    while digits[-1] == 0:
        digits.pop()
        exponent += 1
    coefficient = "".join(str(x) for x in digits)
    sign = "-" if parts.sign else "+"
    return f"num:{sign}{coefficient}e{exponent}"


def shares_close_leq(a: Decimal, b: Decimal) -> bool:
    """份额关系 `a ≤ b`(带 SHARES_REL_EPSILON 容差)—— engine 结算与 health 诊断
    必须同一把尺,否则 1000.0005 vs 1000 一边"正常结算"一边"宣称持续失败"。"""
    return a <= b + SHARES_REL_EPSILON


_DCA_AMOUNT_CAP = MAX_AMOUNT


def parse_dca_amount(v: Any) -> tuple[Decimal | None, str | None]:
    """定投金额的**单一**归一/校验函数(R22-P2#1):schema(写入)/ cron(执行)/
    health(诊断)三处共用,返回 `(量化后金额, None)` 或 `(None, 原因)`。

    此前三处各写一遍:schema 有「量化后 ≥ 0.01」,cron/health 没有 ——
    `amount="0.001"` 写不进(422)但手改磁盘后 health 假绿、cron 判 invalid,
    三方结论互相矛盾。原因文案与 schema 历史文案逐字对齐,写入侧报错不变。"""
    d = None if is_dirty_zero(v) else strict_decimal(v)
    if d is None:
        return None, "非法"
    if d <= 0 or d > _DCA_AMOUNT_CAP:
        return None, "超出范围"
    try:
        q = d.quantize(PLACES_MONEY)
    except (InvalidOperation, DecimalOverflowError):
        return None, "非法"
    if q <= 0:
        return None, "量化后须至少为 0.01"
    return q, None


def strict_decimal(v: Any) -> Decimal | None:
    """严格解析:解析不出**有限** Decimal 一律返回 None,绝不兜 0 —— 与 `D()` 契约相反。

    ★ v1.9.23 codex R10-P1#3:入账/逆推链此前拿 `D()` 当"校验"用 —— 可 `D()` 对
    None / bool / NaN / 非法串 / 未知类型全部「按 0 兜底 + warning、不抛」,于是
    `nav="坏值"` 变 0 记出 `-base_nav` 的巨额假亏损、`rate="坏值"` 变 0 把真实
    净值差覆盖成 0、`shares="坏值"` 变 0 份再被 pending 逆推出正份额照常入账
    (三条探针全部实测坐实)。凡是「值坏了必须**拒绝**而不是**当 0**」的地方用本函数。

    None / 空串 / bool / dict / list / NaN / ±Infinity / 非法字符串 → None。
    调用方自行决定 None 的语义(跳过该事件 / 判该行不可计算),本函数不打日志
    (事件循环里逐条 warning 会刷屏,可观测性由调用方按自己的粒度做)。
    """
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, Decimal):
        return v if v.is_finite() else None
    if isinstance(v, int):
        return Decimal(v)
    if isinstance(v, float):
        return Decimal(str(v)) if math.isfinite(v) else None
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return None
        try:
            result = Decimal(s)
        except (InvalidOperation, ValueError):
            return None
        return result if result.is_finite() else None
    return None


def D(v: Any, places: Decimal | None = None) -> Decimal:
    """把任意数值安全地转成 Decimal。

    - None / 非法值 / 非有限值(NaN / ±Infinity) → Decimal("0")
    - float 先走 str()，避免 Decimal(0.1) 的二进制表达式漂移
    - bool 显式排除（它是 int 子类，防止 True/False 被当作 1/0 参与金额运算）
    - places 非 None 时按该精度 quantize（截到固定位数）

    v1.6.16(deep-audit):float('nan')/'NaN' 字符串/Decimal('NaN') 等非有限值过去会
    穿过本函数(NaN 还能绕过 quantize 的 DecimalOverflow 保护),经 JSON 往返复活后在
    下游比较(如 `D(shares) > 0`)抛 InvalidOperation。备份恢复路径(json.loads 认 NaN
    字面量)即可触发列表接口 500。这里统一在 quantize 前做 is_finite 兜底,与 docstring 一致。
    """
    if v is None:
        result = _ZERO
    elif isinstance(v, bool):
        result = _ZERO
    elif isinstance(v, Decimal):
        result = v
    elif isinstance(v, int):
        result = Decimal(v)
    elif isinstance(v, float):
        result = Decimal(str(v))
    elif isinstance(v, str):
        s = v.strip()
        if not s:
            result = _ZERO
        else:
            try:
                result = Decimal(s)
            except (InvalidOperation, ValueError):
                logger.warning("D() 解析失败,按 0 兜底: %r", v)
                result = _ZERO
    else:
        logger.warning("D() 不支持的类型 %s,按 0 兜底: %r", type(v).__name__, v)
        result = _ZERO
    # v1.6.16:非有限值(NaN / ±Infinity)统一按 0 兜底 —— 覆盖 float('nan'/'inf')、
    # str 'NaN'/'inf'/'Infinity'(都是合法 Decimal 字面量,不会进上面的 except)、
    # 以及直接传入的 Decimal('NaN')(走 isinstance(Decimal) 分支原样返回)三个口子。
    # NaN.quantize() 不抛异常会绕过下面的 DecimalOverflow 保护,必须在此拦下。
    if not result.is_finite():
        logger.warning("D() 收到非有限值(NaN/Inf),按 0 兜底: %r", v)
        result = _ZERO
    # 统一走 quantize:不要在 None/空串/异常路径 early return 而绕过 places
    # (旧实现 D("", PLACES_COST) → Decimal("0") 而非 Decimal("0.0000"),
    # 导致同语义零值产生不同字符串,污染 cache key 与序列化输出)
    if places is not None:
        try:
            return result.quantize(places)
        except InvalidOperation as e:
            raise DecimalOverflowError("数值超出可表示范围或精度") from e
    return result


def optional_finite_float(v: Any) -> float | None:
    """**展示域**「可缺失数值」转换:合法有限数值 → float,缺失 / 非法 → None。

    与 `D()` 的**金额域**语义刻意互补,不要混用:
    - `D()` 服务「要参与求和的钱」,缺失 / 非法一律兜底成 `Decimal("0")`,金额不能是 None;
    - 本函数服务「要渲染给人看的比率」(如 est_rate 估值涨跌 %),**「没有数据」与「数值是 0」
      必须可区分** —— 前端按 None 渲染占位「—」、按 0.0 渲染「0.00%」。

    旧写法 `float(x) if isinstance(x, (int, float)) else 0.0` 把「字段缺失 / 抓取失败」
    静默呈现成「今日 0.00%」,与真实平盘不可区分(展示层撒谎),故统一收口到本函数。

    口径:
    - None / 空串 / 不可解析的字符串 / 其他类型 → None
    - NaN / ±Infinity(含 float、Decimal、"nan"/"inf" 字面量)→ None(非有限值无法展示)
    - bool → None。它是 int 子类,`float(True)` 会变成 1.0 凭空造出「+1.00%」;
      金额域 `D()` 同样显式排除,两边口径一致。
    - 合法 0 / "0" / Decimal("0") → 0.0(**保留**,不当成缺失)
    """
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, str):
        v = v.strip()
        if not v:
            return None
    elif not isinstance(v, (int, float, Decimal)):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return f if math.isfinite(f) else None


def default_redeem_fee_rate(holding_days: int | None) -> Decimal:
    """通用赎回费档表 —— **兜底**,只在取不到本基金赎回费率表时使用(准确费率以基金合同为准)。

    卖出没填费率时优先按本基金费率表(天天基金 FundRateInfo,见 core.redeem_fee)+ 先进先出批次计费;本表用于:
    取不到费率表时逐批定档(依据 generic_fifo),以及批次对不上时按首笔买入日整笔定档(依据 generic_first_buy)。
    取证中 55 只能解析费率表的基金没有一只与本表完全一致(只有 <7 天 1.5% 全部吻合)。

    holding_days 为 None → 0（缺少持仓起始日,保守不扣费）
    < 7 天   → 1.5%
    < 30 天  → 0.5%
    < 365 天 → 0.25%
    ≥ 365 天 → 0
    """
    if holding_days is None or holding_days < 0:
        return _ZERO
    if holding_days < 7:
        return Decimal("0.015")
    if holding_days < 30:
        return Decimal("0.005")
    if holding_days < 365:
        return Decimal("0.0025")
    return _ZERO


def subscription_shares(amount: Decimal, fee_rate: Decimal, nav: Decimal, *,
                        truncate: bool = False) -> tuple[Decimal, Decimal, Decimal]:
    """申购金额 → `(申购费, 净申购额, 确认份额)`,按金额申购的唯一份额公式(待结算买入结算 / 定投直接落账共用)。

    - 申购费 = 金额 − 金额 /(1 + 费率),**ROUND_HALF_UP 到分**;
    - 净申购额 = 金额 − 申购费;
    - 份额 = 净申购额 / 净值,**ROUND_HALF_UP 到 0.01 份**;`truncate=True`(基金在
      `config.SHARE_TRUNCATE_CODES` 里)时改为 ROUND_DOWN 截断。

    费用先舍入到分，再由净申购额计算份额。费用和份额均以显式指定的舍入方式保留两位小数。
    入参由调用方保证为已校验的 Decimal(金额 > 0、净值 > 0、费率 ∈ [0, 1])。
    """
    fee = (amount - amount / (Decimal(1) + fee_rate)).quantize(PLACES_MONEY, rounding=ROUND_HALF_UP)
    net = amount - fee
    shares = (net / nav).quantize(PLACES_SHARES, rounding=ROUND_DOWN if truncate else ROUND_HALF_UP)
    return fee, net, shares


# ══ 定点展开长度上限(v1.14.1)══════════════════════════════════════════════════
# Decimal 落盘 / 审计 / 响应统一写成 `format(d, "f")` 定点串。指数极小的值(如 `0E-999999999`:数值就是 0,
# 允许为 0 的字段的范围校验都放行它)展开后是「0.」加近十亿个 0 —— 十几个字节的输入换来 1 GB 级字符串,足以撑爆进程内存,
# 写成功还会留下一份超大的资金文件。范围校验管不到展开长度,所以单独设两道闸:
#   - 接口输入(`decimal_input_bounded`,web/schemas 的每个小数字段都过它):定点展开不超过
#     MAX_DECIMAL_INPUT_LEN 个字符,且指数绝对值不超过它。按各字段范围上限算,最长的是总成本 1e24 带 8 位小数
#     (34 字符);总成本规整后实际最长 29 字符。64 留足余量。
#   - 序列化兜底(`decimal_default`):数量级超过 10^±MAX_DECIMAL_TEXT_LEN 的值拒绝展开。运算结果至多 28 位
#     有效数字;float 转来的值数量级不超过 ±324;溢出探针(tests/test_money_overflow_probe.py)要求 1e310 这类
#     311 位的值照常渲染成定点串 —— 都远小于它,越过只可能是畸形指数。上传备份恢复是原样落盘、不经接口
#     schema,同一判据在动盘前预检(web/services/ops_service.py),保证恢复进来的文件还能再存回去。
#     注意 MAX_DECIMAL_TEXT_LEN 限的是数量级(`adjusted()`,最高位是 10 的几次方),不是输出字符数:输出至多比
#     有效数字个数多 1026 个字符,有效数字本身很长的值照常写出(float 最小正数精确转来有 751 位有效数字、
#     定点串 1076 个字符)。它挡的是「十几个字节换来上亿字符」的放大,不负责截断长输入。
MAX_DECIMAL_INPUT_LEN = 64
MAX_DECIMAL_TEXT_LEN = 1024


def decimal_fixed_len(d: Decimal) -> int:
    """`format(d, "f")` 的字符数:按符号 / 有效数字个数 / 指数算出,不实际展开。只接受有限 Decimal。"""
    sign, digits, exponent = d.as_tuple()
    count = len(digits)
    if exponent >= 0:
        # 系数为 0 时定点串恒为 "0",与指数无关;否则是全部数字后面补 exponent 个 0。
        body = 1 if d.is_zero() else count + exponent
    else:
        places = -exponent
        # 小数位数不少于数字个数时前面补 "0.";否则只多一个小数点。
        body = places + 2 if count <= places else count + 1
    return body + (1 if sign else 0)


def decimal_input_bounded(d: Decimal) -> bool:
    """接口输入的位数闸:有限,且定点展开长度与指数绝对值都不超过 MAX_DECIMAL_INPUT_LEN。"""
    if not d.is_finite():
        return False
    return (abs(d.as_tuple().exponent) <= MAX_DECIMAL_INPUT_LEN
            and decimal_fixed_len(d) <= MAX_DECIMAL_INPUT_LEN)


def decimal_over_text_limit(d: Decimal) -> bool:
    """有限 Decimal 的数量级是否超出序列化上限(10^±MAX_DECIMAL_TEXT_LEN):`decimal_default` 拒绝展开的判据。

    只看 `adjusted()`,不逐位取数 —— 序列化钩子在每个 Decimal 上都会走一遍。"""
    return abs(d.adjusted()) > MAX_DECIMAL_TEXT_LEN


def decimal_default(obj: Any) -> Any:
    """json.dump 的 default 钩子：Decimal → 定点字符串；其他未知类型抛 TypeError 以暴露问题。

    v1.6.16(deep-audit 纵深防御):非有限 Decimal(NaN/Inf)会被 format(.,"f") 写成
    字面量 "NaN"/"Infinity" 落盘,下次 load → D() 复活成特殊 Decimal 污染数据。正常路径下
    D() 已把非有限值兜底为 0,此处是写盘最后一道兜底:遇到非有限 Decimal 记 warning 并写 "0",
    不让脏值落盘(allow_nan=False 拦不住这种经 default 钩子序列化的 Decimal,故须在此拦)。

    v1.14.1:数量级超过 10^±MAX_DECIMAL_TEXT_LEN 的值(畸形指数,见上「定点展开长度上限」)抛
    DecimalOverflowError、不展开 —— 整次写盘 / 响应失败而原文件不动,不把它改写成别的数值。接口输入已在
    schema 层拦下、上传备份在恢复前预检,这里兜住其余来源(手改文件、脚本)。
    """
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            logger.warning("decimal_default 收到非有限 Decimal(%r),写盘按 0 兜底", obj)
            return "0"
        if decimal_over_text_limit(obj):
            raise DecimalOverflowError("Decimal 数量级超出序列化上限,拒绝展开")
        return format(obj, "f")
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def persisted_form(value: Any) -> str:
    """按落盘口径序列化(v1.12.23):与写盘同一个 `decimal_default`、键排序、紧凑分隔。

    内存里的金额常是 Decimal(如 monitor 写进缓存的官净 nav),读盘回来是定点字符串;判断「两份
    数据落盘后是否同一份内容」须比较这个形态，不能直接 `==`。无法序列化照常抛 TypeError /
    ValueError(与写盘一致)。
    """
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      default=decimal_default)


def same_persisted(a: Any, b: Any) -> bool:
    """两份数据落盘后是否相同：先走 `==` 快路径，再比 `persisted_form`;无法序列化按不同处理。"""
    if a == b:
        return True
    try:
        return persisted_form(a) == persisted_form(b)
    except (TypeError, ValueError):
        return False
