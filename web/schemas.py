import re
from datetime import date as _date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext  # noqa: F401 (Decimal 供其余校验用)
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, Field, PrivateAttr, field_validator, model_validator

from core.money import (
    MAX_DECIMAL_INPUT_LEN, MAX_TOTAL_COST, PLACES_PNL, contract_decimal, decimal_input_bounded, parse_dca_amount,
    strict_decimal,
)
from core.timeutil import today_bjt
from core.valuation.regions import MARKET_GROUPS

_DATE_PATTERN = re.compile(r'^\d{4}-\d{2}-\d{2}$')
# 规范基金代码(与 core.fund_sanitizer._CANONICAL_CODE_RE / fund_ops._FUND_CODE_RE 同规则)
_FUND_CODE_RE = re.compile(r'\d{6}')
# 基金交易日期合理下界：早于 2000 年的记录基本是录错（公募基金 1998 起步，留 2 年缓冲）
_MIN_DATE = _date(2000, 1, 1)
# 含 HTML/控制字符的名称在前端虽已 escape，但写入时拒绝可降低后续渠道（导出 Excel、第三方集成等）
# 误把字段当成已转义内容的风险。
_NAME_FORBIDDEN = re.compile(r'[<>\x00-\x1f\x7f]')


def holding_pnl_amount_text(value: Decimal) -> str:
    """持有收益通过普通 JSON 路由时也固定两位，正负半分向远离零的方向舍入。"""
    with localcontext() as ctx:
        ctx.prec = max(ctx.prec, value.adjusted() + 4)  # 为整数进位及两位小数留足空间
        amount = value.quantize(PLACES_PNL, rounding=ROUND_HALF_UP)
    return format(amount, "f") if amount else "0.00"


def _bounded_decimal(v: Decimal) -> Decimal:
    """小数输入的位数闸(v1.14.1):拒绝展开后过长或指数畸形的值,见 core.money「定点展开长度上限」。

    `0E-999999999` 数值为 0,能通过 ge / le 与 [0, 1] 之类的范围校验,但落盘、审计、响应都会把它展开成
    近 1 GB 的定点串。本文件的小数字段一律标 `BoundedDecimal`,不直接标 `Decimal`
    (tests/test_decimal_text_bound.py 逐字段核对)。dca / cash_dividend 里的金额走 core.money 的
    量化契约,写回的是量化后的值,不经本闸。
    """
    if not decimal_input_bounded(v):
        raise ValueError(f'数值位数超出允许范围(展开后不超过 {MAX_DECIMAL_INPUT_LEN} 个字符)')
    return v


BoundedDecimal = Annotated[Decimal, AfterValidator(_bounded_decimal)]


def _normalize_code_list(cls, v):
    """批量接口的 codes:**先 strip 再校验六位**,并把规范化后的值返回给服务层。

    ★ v1.9.23 codex R9-P2:原来三份一模一样的「六位数字正则」直接打**原串**,
    于是 `" 005827 "` 在 schema 层就 422 —— 而单只路径 `_normalize_code` 是先 strip 的。
    同一个 code,单只能改、批量报格式错,口径分叉。规范化后返回,服务层拿到的就是
    与 `canonical_code` 同一形态的身份,重排 rank / 批量删除都能命中。

    与 `fund_ops.validate_fund_code` 同一条规则(严格六位数字),只是这里作用在**列表**上,
    且把 strip 结果写回 —— 校验器返回什么,payload 里就是什么。
    """
    out = []
    for c in v:
        s = (c or '').strip() if isinstance(c, str) else ''
        if not _FUND_CODE_RE.fullmatch(s):
            raise ValueError(f'基金代码格式不正确: {c!r}')
        out.append(s)
    return out


def _validate_date_str(v):
    if v is None:
        return v
    if not _DATE_PATTERN.match(v):
        raise ValueError('日期格式须为 YYYY-MM-DD')
    try:
        d = _date.fromisoformat(v)
    except ValueError as e:
        raise ValueError(f'日期非法: {e}') from e
    today = today_bjt()
    if d > today:
        raise ValueError('日期不能晚于今天')
    if d < _MIN_DATE:
        raise ValueError(f'日期不能早于 {_MIN_DATE.isoformat()}')
    return v


_EXPECTED_HOLDING_KEYS = frozenset({'shares', 'total_cost', 'cash_dividend', 'cash_dividend_date'})


def _validate_trade_date_str(v):
    """买卖成交日的格式与下限校验,不限制未来。

    待结算买卖的成交日可以是下一交易日(15:00 后或休市日下单,前端按交易日历算出后明确带上日期);
    未来日期是否为日历算出的合法目标由服务层结合当前交易日复核,即时成交的未来日期由各 payload 的
    model_validator 拒绝。
    """
    if v is None:
        return v
    if not _DATE_PATTERN.match(v):
        raise ValueError('日期格式须为 YYYY-MM-DD')
    try:
        d = _date.fromisoformat(v)
    except ValueError as e:
        raise ValueError(f'日期非法: {e}') from e
    if d < _MIN_DATE:
        raise ValueError(f'日期不能早于 {_MIN_DATE.isoformat()}')
    return v


def _validate_name(v):
    if v is None:
        return v
    if _NAME_FORBIDDEN.search(v):
        raise ValueError('名称含非法字符（HTML 标签或控制字符）')
    return v


# v1.8.3:市场分组视图系统 tab 用 'mkt:' 前缀(core/valuation classify_market_group 的 A股/美股/
# 海外其他)。保留该前缀 —— 用户分组名不得占用,否则前端 isMarketTab 会把同名手动分组误路由进
# 市场过滤分支(按 market_group 比对而非 watchMeta.group,显示错行/空)。单条 + 批量改组共用此校验。
_RESERVED_GROUP_PREFIX = 'mkt:'
# v1.8.12 #2:前端 tab 字符串空间里的内建字面量也保留 —— 分组 tab 值 = 分组名本身
# (FundsTabs setTab(g)),同名分组会被 filterFundsRows 的内建分支吞掉(如分组叫
# 'holding' → 点它显示的是持仓列表,且「持仓」与该分组 tab 同时高亮)。中文别名一并
# 保留,防未来内建 tab 中文化 / 用户按界面文案起名撞车。
_RESERVED_GROUP_NAMES = frozenset({
    'all', 'summary', 'holding', 'watch',
    '汇总', '持仓', '自选', '全部',
})


def _validate_group_name(v):
    if v is None:
        return v
    v = v.strip()
    if _NAME_FORBIDDEN.search(v):
        raise ValueError('分组名含非法字符')
    if v.startswith(_RESERVED_GROUP_PREFIX):
        raise ValueError(f'分组名不能以「{_RESERVED_GROUP_PREFIX}」开头(系统市场分组保留前缀)')
    if v.lower() in _RESERVED_GROUP_NAMES:
        raise ValueError(f'「{v}」是系统视图保留名,请换一个分组名')
    return v


class FundCreatePayload(BaseModel):
    code: str = Field(..., pattern=r'^\d{6}$')
    name: str | None = Field(None, max_length=100)
    # m14: 与 FundUpdatePayload 同口径,挡巨数畸形输入
    shares: BoundedDecimal = Field(Decimal("0"), ge=0, le=Decimal("1e15"))
    cost: BoundedDecimal = Field(Decimal("0"), ge=0, le=Decimal("1e9"))
    total_cost: BoundedDecimal | None = Field(None, ge=0, le=MAX_TOTAL_COST)
    created: str | None = None

    @model_validator(mode='after')
    def check_cost_source(self):
        if self.total_cost is not None and self.cost != Decimal("0"):
            raise ValueError('cost 与 total_cost 不能同时提交')
        return self

    @field_validator('created')
    @classmethod
    def check_created(cls, v):
        return _validate_date_str(v)

    @field_validator('name')
    @classmethod
    def check_name(cls, v):
        return _validate_name(v)


class MutualBenchmarkPayload(BaseModel, extra="forbid"):
    """管理员已按当前份额文件核对的人民币全收益业绩基准。三项留空表示撤销。"""
    price_anchor: str = Field(pattern=r"^(?:|(?:sh|sz)[0-9]{6})$")
    total_code: str = Field(pattern=r"^(?:|[A-Z0-9]{6,20})$")
    effective_from: str = Field(max_length=10)
    expected: str = Field(pattern=r"^(?:|[a-f0-9]{32})$")
    confirmed: bool = Field(strict=True)

    @model_validator(mode="after")
    def check_binding(self):
        if not self.confirmed:
            raise ValueError("需要管理员确认业绩基准")
        if self.price_anchor:
            if not self.total_code or not self.effective_from:
                raise ValueError("业绩基准代码和生效日缺失")
            _validate_date_str(self.effective_from)
        elif self.total_code or self.effective_from or not self.expected:
            raise ValueError("撤销需要有效的旧版本且基准三项均留空")
        return self


class FundUpdatePayload(BaseModel):
    mutual_benchmark: MutualBenchmarkPayload | None = None
    name: str | None = Field(None, max_length=100)
    # m14: 与 BuyPayload/SellPayload 同口径设上界,挡巨数畸形输入
    shares: BoundedDecimal | None = Field(None, ge=0, le=Decimal("1e15"))
    cost: BoundedDecimal | None = Field(None, ge=0, le=Decimal("1e9"))
    total_cost: BoundedDecimal | None = Field(None, ge=0, le=MAX_TOTAL_COST)
    created: str | None = None
    # v1.0 阶段5:基金元信息(都可选;不传=不改)。
    user_tags: list[str] | None = Field(None, max_length=20)  # 手动标签;[] = 清空
    group: str | None = Field(None, max_length=20)            # 分组;'' = 移出分组
    dca: dict | None = None                                   # 定投计划 {amount, freq[, day]};{} = 清除
    anchor: str | None = Field(None, max_length=20)           # v1.7.4 手动锚覆盖(高级纠正);'' = 恢复自动适配
    # 香港互认份额登记外币口径的参照指数时说明份额是否人民币对冲(对冲份额估值不叠加汇率);
    # 目录名称已写明的可不传。普通基金不使用。
    anchor_fx_hedge: Literal["hedged", "unhedged"] | None = None
    anchor_family: Literal["tracking", "combination", "fixed_income"] | None = None
    # v1.8.12 #11:市场归属手动覆盖(A股/美股/海外其他);'' = 恢复按名自动派生。
    # 冷门海外基金名不含关键字会误落 A股(v1.8.3 押后项①),类比 anchor 手动锚给改口。
    market_group: str | None = Field(None, max_length=10)
    # v1.12.59:已收现金分红 {amount, date}(截至 date 已收的现金分红合计，照渠道 App 填);{} = 清除，不传 = 不改。
    cash_dividend: dict | None = None
    # v1.14.2:调整持仓的写入前提 {shares, total_cost, cash_dividend, cash_dividend_date} —— 调整弹窗折算所
    # 依据的「当前持仓」。保存时与盘上不一致(别处买卖、定投 / 在途落账、另一设备改过)即 409,不拿旧依据
    # 覆盖新持仓。清空持仓必须带齐四项，由服务层在写锁内检查。
    expected: dict | None = None
    expected_dca: dict | None = None  # 写定投时必传，{} 表示打开编辑器时没有定投
    # 只在用户核对过延迟记账清单、明确确认本次持仓已包括实际扣款时传入。
    cost_review_revision: str | None = Field(None, pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode='after')
    def check_cost_source(self):
        if self.cost is not None and self.total_cost is not None:
            raise ValueError('cost 与 total_cost 不能同时提交')
        return self

    @field_validator('created')
    @classmethod
    def check_created(cls, v):
        return _validate_date_str(v)

    @field_validator('name')
    @classmethod
    def check_name(cls, v):
        return _validate_name(v)

    @field_validator('user_tags')
    @classmethod
    def check_user_tags(cls, v):
        if v is None:
            return v
        out = []
        for t in v:
            t = str(t).strip()
            if not t:
                continue
            if len(t) > 12:
                raise ValueError('单个标签不超过 12 字')
            if _NAME_FORBIDDEN.search(t):
                raise ValueError('标签含非法字符')
            if t not in out:
                out.append(t)
        return out

    @field_validator('group')
    @classmethod
    def check_group(cls, v):
        return _validate_group_name(v)

    @field_validator('market_group')
    @classmethod
    def check_market_group(cls, v):
        # v1.8.12 #11:None=不改;''=恢复自动派生;其余必须是三桶字面量之一
        # (MARKET_GROUPS,core/valuation/regions.py 单一真源)。
        if v is None:
            return v
        v = v.strip()
        if v and v not in MARKET_GROUPS:
            raise ValueError(f'市场归属须为 {"/".join(MARKET_GROUPS)} 之一(留空恢复自动)')
        return v

    @field_validator('cash_dividend')
    @classmethod
    def check_cash_dividend(cls, v):
        if v is None:
            return v
        if not isinstance(v, dict):
            raise ValueError('已收现金分红格式错误')
        if not v:
            return {}  # 空字典 = 清除
        if set(v) - {'amount', 'date'}:
            raise ValueError('已收现金分红只接受 amount 与 date')
        raw_amount = v.get('amount')
        if isinstance(raw_amount, float):
            raise ValueError('已收现金分红金额须以十进制字符串提交')
        amount, why = contract_decimal(raw_amount, 'cash_dividend')
        if amount is None:
            raise ValueError(f'已收现金分红金额{why}')
        day = v.get('date')
        if not isinstance(day, str):
            raise ValueError('已收现金分红截至日期须为 YYYY-MM-DD')
        return {'amount': amount, 'date': _validate_date_str(day)}

    @field_validator('expected')
    @classmethod
    def check_expected(cls, v):
        if v is None:
            return v
        if not isinstance(v, dict) or not v:
            raise ValueError('持仓依据格式错误')
        if set(v) - _EXPECTED_HOLDING_KEYS:
            raise ValueError('持仓依据只接受 shares / total_cost / cash_dividend / cash_dividend_date')
        out = {}
        for key in ('shares', 'total_cost', 'cash_dividend'):
            if key not in v:
                continue
            raw = v[key]
            if raw is None and key in ('cash_dividend', 'total_cost'):
                # cash_dividend 为 null:依据里没有填写已收现金分红。
                # total_cost 为 null(v1.15.5):依据里的总成本读不出(有份额、成本缺失或异常,正在弹窗里补正)。
                out[key] = None
                continue
            if isinstance(raw, bool) or not isinstance(raw, (str, int, float)):
                raise ValueError('持仓依据须为数字')
            number = strict_decimal(str(raw))
            if number is None or number < 0 or not decimal_input_bounded(number):
                raise ValueError('持仓依据须为 ≥ 0 的数字')
            out[key] = number
        if 'cash_dividend_date' in v:
            day = v['cash_dividend_date']
            if day is not None and not (isinstance(day, str) and _DATE_PATTERN.match(day)):
                raise ValueError('持仓依据的分红截至日期须为 YYYY-MM-DD')
            out['cash_dividend_date'] = day
        return out

    @field_validator('expected_dca')
    @classmethod
    def check_expected_dca(cls, v):
        # 编辑前的旧计划可能正是要修复的对象（如周定投执行日越界）。
        # 只接收有限的原始字段作为比对依据，新计划仍须通过完整校验。
        if v is not None and (set(v) - {'amount', 'freq', 'day', 'fee_rate', 'mutual_hk'} or any(
            type(value) not in (str, int, float, type(None)) or len(str(value)) > 128 for value in v.values()
        )):
            raise ValueError('定投依据格式错误')
        return v

    @field_validator('dca')
    @classmethod
    def check_dca(cls, v):
        if v is None:
            return v
        if not isinstance(v, dict):
            raise ValueError('定投计划格式错误')
        if not v:
            return {}  # 空字典 = 清除定投
        # R22-P2#1:金额判据收成 core.money.parse_dca_amount(schema/cron/health 三处
        # 共用同一函数,原因文案与本处历史文案逐字一致,写入侧报错不变)。
        amount, why = parse_dca_amount(v.get('amount'))
        if amount is None:
            raise ValueError(f'定投金额{why}')
        freq = v.get('freq')
        if freq not in ('weekly', 'monthly', 'daily'):
            raise ValueError('定投频率须为 weekly、monthly 或 daily')
        out: dict = {'amount': amount, 'freq': freq}
        if 'fee_rate' in v:
            fee = strict_decimal(v['fee_rate'])
            if fee is None or not decimal_input_bounded(fee) or not 0 <= fee <= 1:
                raise ValueError('定投申购费率须在 0 与 1 之间')
            out['fee_rate'] = format(fee, 'f')
        # 每天定投无"执行日"概念,忽略传入的 day;weekly/monthly **必填**并校验。
        # ★ v1.9.23 codex R20-P1#2:此前 day 可省略,但 cron(compute_planned)把缺
        # day 判永久 invalid、跳过补录 —— 写入侧允许创建一个执行侧永远拒绝的计划,
        # 首方契约自相矛盾。收口:写入时就拒绝,UI 同步改为必填。
        if freq != 'daily':
            day = v.get('day')
            if day is None:
                raise ValueError('weekly/monthly 定投须指定执行日 day')
            # R21-P2#1:严格整数 —— int(1.5) 静默截 1、int(True)=1,经 str 中转拒绝
            try:
                day = int(str(day).strip())
            except (TypeError, ValueError) as e:
                raise ValueError('定投日非法') from e
            lo, hi = (1, 7) if freq == 'weekly' else (1, 28)
            if not (lo <= day <= hi):
                raise ValueError(f'定投日须在 {lo}~{hi}')
            out['day'] = day
        return out


class ReorderPayload(BaseModel):
    """拖拽重排:新顺序的 code 列表;未列出的保持原序接在后面(服务端兜底)。"""
    codes: list[str] = Field(..., max_length=1000)

    _codes = field_validator('codes')(_normalize_code_list)


# v1.6.8 P1-5:批量删除 / 批量更新元信息。前端 useFundsActions bulkDelete/bulkMove
# 现在逐条 DELETE/PUT,N 大时慢且失败信息散;改单次 POST 批量入口,服务端 per-code
# try/except + partial 返回。max_length=100 给批量上限防滥(单次操作不该删/改 100+)。
# 旧页面缺版本时由服务层返回可审计的 409，不能静默写入。
class BatchDeletePayload(BaseModel):
    expected_revision: str | None = Field(None, min_length=1, max_length=128)
    codes: list[str] = Field(..., min_length=1, max_length=100)

    _codes = field_validator('codes')(_normalize_code_list)


class BatchUpdatePayload(BaseModel):
    """批量改元信息。当前只支持 group(批量移动分组场景);后续要扩 tags / dca 时
    在这里加可选字段 + 服务层映射到 FundUpdatePayload。"""
    expected_revision: str | None = Field(None, min_length=1, max_length=128)
    codes: list[str] = Field(..., min_length=1, max_length=100)
    group: str | None = Field(None, max_length=20)

    _codes = field_validator('codes')(_normalize_code_list)

    @field_validator('group')
    @classmethod
    def check_group(cls, v):
        return _validate_group_name(v)


class _TradePayload(BaseModel):
    """普通请求仍按四位净值校验。互认按回单原始位数核对官净，防金额与持仓精度丢失。"""

    _exact_nav: Decimal | None = PrivateAttr(default=None)

    @model_validator(mode="wrap")
    @classmethod
    def remember_nav(cls, raw, handler):
        data = handler(raw)
        if isinstance(raw, dict) and data.nav is not None:
            exact = strict_decimal(raw.get("nav"))
            if exact is not None and decimal_input_bounded(exact) and exact != data.nav:
                data._exact_nav = exact
        return data

    def for_fund(self, code):
        from core.mutual_identity import is_mutual

        if self._exact_nav is not None and is_mutual(code):
            return self.model_copy(update={"nav": self._exact_nav})
        return self


class BuyPayload(_TradePayload):
    # v1.8.5:买入双模式 —— 即时(shares+nav 都给,当场加权落账)/ pending(只给 amount,留空
    #   份额净值,申购下单当天还没出净值时也能录,等官净公布由 monitor 自动算份额落账,对称 sell)。
    #   shares/nav 由必填(...)降为可选,互斥由 model_validator check_buy_mode 守门;
    #   gt=0 上界仍保留做防御纵深(阻断巨数畸形输入,Decimal 不溢出但 quantize/计算成本上去)。
    shares: BoundedDecimal | None = Field(None, gt=0, le=Decimal("1e15"))
    nav: BoundedDecimal | None = Field(None, gt=0, le=Decimal("1e9"))
    # v1.8.5 pending 买入:申购扣款总金额(含申购费,与券商 App 输入口径一致)。只在 pending 模式给;
    #   结算时 申购费=amount−amount/(1+fee_rate) HALF_UP 到分、shares=(amount−申购费)/settle_nav HALF_UP 到 0.01
    #   (core.money.subscription_shares,口径见 monitor._settle_pending_buys)。
    amount: BoundedDecimal | None = Field(None, gt=0, le=Decimal("1e9"))
    date: str | None = None
    cutoff_mode: Literal['before15', 'after15'] | None = None


    fee_rate: BoundedDecimal | None = None

    @field_validator('date')
    @classmethod
    def check_date(cls, v):
        # v1.14.2:待结算买入允许未来的「下一交易日」目标 —— 买入弹窗在 15:00 后或休市日下单时按交易日历
        # 算出成交日并明确带上,此前这里一律拒绝未来日期,盘后录入的待结算买入全部 422。是否为日历算出的
        # 合法目标由 fund_service 结合服务端当前交易日复核;即时买入的未来日期由 check_buy_mode 拒绝。
        return _validate_trade_date_str(v)

    @field_validator('fee_rate')
    @classmethod
    def check_fee_rate(cls, v):
        if v is None:
            return v
        if v < 0 or v > 1:
            raise ValueError('申购费率必须在 [0, 1] 区间')
        return v

    # ★ R24-P1#2:金额过 core 契约(单一真源)并**写回量化后值** —— 此前
    # shares=0.001 通过 gt=0,落盘量化成 0.00 而 history 记 0.001(账实分叉);
    # amount=0.001 生成 buy_amount=0.00 的必失败 pending。
    @field_validator('shares')
    @classmethod
    def check_shares_contract(cls, v):
        if v is None:
            return v
        q, why = contract_decimal(v, "shares")
        if q is None:
            raise ValueError(f'买入份额{why}')
        return q

    @field_validator('nav')
    @classmethod
    def check_nav_contract(cls, v):
        if v is None:
            return v
        q, why = contract_decimal(v, "nav")
        if q is None:
            raise ValueError(f'净值{why}')
        return q

    @field_validator('amount')
    @classmethod
    def check_amount_contract(cls, v):
        if v is None:
            return v
        q, why = contract_decimal(v, "amount")
        if q is None:
            raise ValueError(f'申购金额{why}')
        return q

    @model_validator(mode='after')
    def check_buy_mode(self):
        # v1.8.5:即时(shares+nav)与 pending(amount)两模式互斥,各自必填项齐全。
        #   - pending:给 amount 时不许再带 shares/nav(避免歧义:既录金额又录份额无法判定走哪条)。
        #   - 即时:不给 amount 时 shares 与 nav 必须同时给(还原旧契约,缺一即拒,而非被静默兜底)。
        if self.amount is not None:
            if self.shares is not None or self.nav is not None:
                raise ValueError('金额(待结算)模式与份额+净值(即时)模式互斥,不能同时提供')
        elif self.shares is None or self.nav is None:
            raise ValueError('即时买入需同时提供份额与净值;延迟结算请只填金额(amount)')
        elif self.date is not None and _date.fromisoformat(self.date) > today_bjt():
            # 字段校验已保证 date 可解析;未来成交日还没有净值,只能走待结算。
            raise ValueError('即时买入日期不能晚于今天；未来成交日请只填金额，按待结算处理')
        return self


class MutualRedeemTier(BaseModel):
    """按销售渠道填写，起始自然日含本日，费率是小数。"""
    model_config = {"extra": "forbid"}
    start_days: int = Field(..., strict=True, ge=0, le=36500)
    rate: BoundedDecimal = Field(..., ge=Decimal("0"), lt=Decimal("1"))


class MutualRedeemSchedule(BaseModel):
    model_config = {"extra": "forbid"}
    confirm_days: int = Field(..., strict=True, ge=0, le=10)
    tiers: list[MutualRedeemTier] = Field(..., min_length=1, max_length=20)

    @model_validator(mode='after')
    def check_bounds(self):
        days = [tier.start_days for tier in self.tiers]
        if days[0] != 0 or days != sorted(set(days)):
            raise ValueError("赎回费阶梯须从 0 天开始，起始天数逐档递增")
        return self


class SellPayload(_TradePayload):
    # 同 BuyPayload:gt=0 与 services 层 require_positive 对齐做防御纵深
    shares: BoundedDecimal | None = Field(None, gt=0, le=Decimal("1e15"))
    percent: BoundedDecimal | None = Field(None, gt=0, le=Decimal("100"))
    all: bool = False
    nav: BoundedDecimal | None = Field(None, gt=0, le=Decimal("1e9"))
    date: str | None = None
    # 前端下单时段选择；仅用于服务端复核未来 pending 成交日，不能改变即时卖出日期红线。
    cutoff_mode: Literal['before15', 'after15'] | None = None

    @field_validator('shares')
    @classmethod
    def check_shares_contract(cls, v):
        # R24-P1#2:同 BuyPayload,量化后仍须 > 0 且写回量化值
        if v is None:
            return v
        q, why = contract_decimal(v, "shares")
        if q is None:
            raise ValueError(f'卖出份额{why}')
        return q

    @field_validator('nav')
    @classmethod
    def check_nav_contract(cls, v):
        if v is None:
            return v
        q, why = contract_decimal(v, "nav")
        if q is None:
            raise ValueError(f'净值{why}')
        return q
    # 显式覆盖赎回费率（小数，如 0.005 表示 0.5%）。不传时按本基金赎回费率表（天天基金 FundRateInfo）+ 先进先出
    # 批次加权计费（core.redeem_fee / web.fund_ops._resolve_redeem_fee）；取不到费率表逐批按通用档
    # default_redeem_fee_rate，批次对不上时整笔按首笔买入日 + 通用档兜底；场内交易份额按 0。
    redeem_fee_rate: BoundedDecimal | None = None
    mutual_fee_schedule: MutualRedeemSchedule | None = None

    @field_validator('date')
    @classmethod
    def check_date(cls, v):
        # pending 卖出允许未来的「下一交易日」目标；是否为日历算出的合法目标
        # 在 fund_ops 结合服务端当前交易日复核。即时 nav 仍由 model_validator 拒绝未来。
        return _validate_trade_date_str(v)

    @field_validator('redeem_fee_rate')
    @classmethod
    def check_redeem_fee_rate(cls, v):
        if v is None:
            return v
        if v < 0 or v > 1:
            raise ValueError('赎回费率必须在 [0, 1] 区间')
        return v

    @model_validator(mode='after')
    def check_amount_mode(self):
        if self.mutual_fee_schedule is not None and self.redeem_fee_rate is not None:
            raise ValueError("赎回综合费率与渠道阶梯二选一")
        # shares / percent / all 三种数量模式互斥:三选一,避免前端同时传两个时被服务端按隐式
        # 优先级吞掉无声成功(用户以为按 shares 卖,实际 all=True 走全卖)
        modes = [
            self.shares is not None,
            self.percent is not None,
            self.all,
        ]
        present = sum(modes)
        if present == 0:
            raise ValueError('shares / percent / all 必须指定一个')
        if present > 1:
            raise ValueError('shares / percent / all 三选一,不能同时指定')
        if self.nav is not None and self.date is not None:
            try:
                if _date.fromisoformat(self.date) > today_bjt():
                    raise ValueError('即时卖出日期不能晚于今天；未来成交日请留空净值，按待结算处理')
            except ValueError as e:
                # 保留上面主动抛出的业务文案；fromisoformat 理论上已在字段校验通过。
                if str(e).startswith('即时卖出日期'):
                    raise
                raise ValueError(f'日期非法: {e}') from e
        return self

    # v1.6.51:原 check_full_clear_requires_nav 守门已删除 —— 全清 + 留空净值现与部分卖出同路径,
    # 入 pending_sells(is_clear=true)等净值公布后由 monitor 自动结算。根因(结算抹 cost)已在
    # core/engine/monitor.py _settle_pending_sells 治本(仅当结算时 shares≈0 才抹 cost)。


class MutualPendingVoidPayload(BaseModel):
    """仅撤销渠道未成交的互认手工记录。需明确确认服务端展示的处理方式。"""
    model_config = {"extra": "forbid"}
    void_id: str = Field(..., pattern=r"^[0-9a-f]{64}$")
    mode: Literal["remove", "restore", "confirm_holding"]


class MutualPendingCorrectionPayload(BaseModel):
    """成交日来自渠道回单；赎回实际费率随持有天数变化，另行确认。"""
    model_config = {"extra": "forbid"}
    correction_id: str = Field(..., pattern=r"^[0-9a-f]{64}$")
    date: str
    redeem_fee_rate: BoundedDecimal | None = Field(default=None, ge=0, lt=1)

    @field_validator("date")
    @classmethod
    def check_date(cls, v):
        return _validate_date_str(v)


class RetryFailedBuyPayload(BaseModel):
    model_config = {"extra": "forbid"}
    retry_id: str = Field(..., pattern=r"^[0-9a-f]{64}$")


class DcaRecordPayload(BaseModel):
    """v1.15.3:定投记录核对 / 撤销 —— 指明哪一天(YYYY-MM-DD)。格式由 core/dca_records 校验。"""
    date: str = Field(..., max_length=32)


class LoginPayload(BaseModel):
    username: str = Field(..., max_length=50)
    password: str = Field(..., max_length=128)


class ChangePasswordPayload(BaseModel):
    old_password: str = Field(..., max_length=128)
    new_password: str = Field(..., max_length=128)


class RevokeSessionPayload(BaseModel):
    # 会话 id = sha256(token) hex(64 位小写十六进制)。
    # codex P3:不在 schema 设 max_length —— Pydantic 会对超长值先回 422,与 API.md §2.6
    # 「非 64 位 hex 一律 400」契约矛盾;长度/格式统一由 auth.revoke_user_session 的
    # 全匹配 regex 校验(任何不合格 id → 400)。
    id: str
