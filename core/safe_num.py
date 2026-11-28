"""数值安全转换真源(v1.9.26)。

**为什么需要它** —— JSON 的整数字面量没有位数上限,`json.loads` 把它解析成 Python
`int`(同样无上限);而 `float` 有范围上限,于是

    float(10**309)          → OverflowError: int too large to convert to float
    math.isfinite(10**309)  → OverflowError(同上)
    f"{10**309:.2f}"        → OverflowError(int.__format__ 内部要转 float)
    10**309 * 1.5           → OverflowError(int 与 float 混算要先转 float)

`OverflowError` 是 `except (TypeError, ValueError)` **捕不到**的第三类异常,而全库
既有写法几乎清一色只捕那两类 —— 这就是本模块要收口的那一类缺陷。

**边界(已实测)**:只有「JSON 整数字面量」这一条路径会抛。文本解析与 JSON 浮点
字面量都只得到 `inf`,被 `math.isfinite` 守门正常挡住:

    float("9" * 400)  → inf        (腾讯行情 / 天天基金的文本切片解析走这条)
    json.loads('1e400') → inf      (JSON 浮点字面量)
    json.loads('999…9') → int      (★ 唯一会抛的形态)

因此上游网络文本解析层(`core/data.py` / `gold.py` / `fx_rates.py` 的
`float(parts[N])`、`float(nav_str)`)不在暴露面内;真暴露面
是「读本地可手改 JSON」的代码 —— `data/quant_engine_cache.json`、
`data/users/*/funds.json` 等。

**三个函数分管三半**:
- `safe_finite` 管**单个输入** —— 能不能安全变成有限 float(str / bool 放不放行由调用点定);
- `strict_finite` 管**「本来就该是数」的字段** —— 在 `safe_finite` 之上再显式排 bool 与
  非 int/float 类型(v1.10.13 加,见其 docstring);
- `finite_mean` 管**聚合出口** —— 每条样本都有限,不代表它们的**和**有限
  (`sum([1e308, 1e308])` 静默成 `inf`、`statistics.fmean` 直接抛)。

仍**不负责**的:两个有限输入做减法/乘法产出 `inf`(实测 `1e308 - (-1e308)`),
那要在各自产出侧守 —— 见 `core/valuation/evaluation.py` 写入 `error_history` 前的检查。

**与既有专用 helper 的关系(v1.9.26 逐个点名,别混用也别硬收敛)**:
- `core.money.optional_finite_float` —— **展示域**「可缺失数值」,口径比本模块**更严**:
  显式排 bool(防 `float(True)` 凭空造出 +1.00%)、只收 int/float/Decimal/str。
  它**本来就捕了 OverflowError**,是全库唯一一个原本正确的,不需要也不应该改。
  「要渲染给人看的比率」继续用它,不要换成 safe_finite。
  与下面的 `strict_finite` 的差别只在**收什么类型**:它收 `Decimal` 与 `"0.5"` 这类字符串
  (展示域常见于用户输入 / 旧 schema),`strict_finite` 只收 int/float。选哪个看字段契约:
  「本来写的就是 JSON number」用 strict_finite,「可能是串、也要渲染」用它。
- `core.valuation.holding_basket._finite_float` / `holding_candidate._finite_float` ——
  与本模块**完全同构**(float + isfinite → None),v1.9.26 已改为委托本函数。
- `web.services.error_history_service._safe_float` /
  `web.services.snapshot_service._to_float` —— **故意不收敛**:它们没有 isfinite 那一步,
  `inf` 会原样返回,而调用点(如 `_to_float(shares) > 0` 的持仓判定)依赖这个既有行为。v1.9.26 只给它们补 `OverflowError`,
  isfinite 语义差异保持原样。
"""
import math


def safe_finite(value) -> float | None:
    """任意值 → 有限 float;不可转 / 非有限(inf、nan)→ None。

    ★ 职责边界(v1.9.26 评审拍板,勿扩权):本函数**只**回答「能不能安全变成有限
    float」。**字符串与 bool 放不放行,由调用点原有守门决定** ——

        safe_finite("0.5")  → 0.5    (与内建 float() 一致)
        safe_finite(True)   → 1.0    (bool 是 int 子类)
        safe_finite(10**309)→ None   (本模块存在的理由)
        safe_finite(float("inf")) → None

    原本用 `isinstance(x, (int, float)) and not isinstance(x, bool)` 拒掉 str/bool
    的调用点(如 `compute_estimate_band` 的 fit_mae 兜底、`classify_confidence` 的
    selected_residual_mae)**必须保留那层 isinstance**,否则 `"0.5"` 会被悄悄放行,
    属行为漂移。反过来,原本不排 bool 的记录路径也维持原样,不在这里额外收紧。

    返回 `None` 作为统一的「不可用」信号,与既有 `continue` / 跳过 / 兜底语义直接对应。
    """
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) else None


def strict_finite(value) -> float | None:
    """**严格数值字段**的有限 float:只收 `int` / `float`(显式排 `bool`),其余一律 `None`。

    v1.10.13。适用面:契约上「本来写的就是 JSON number」的字段 —— 脏 cache / 旧版本
    可能把它写成 `true` / `"0.5"` / `{"a": 1}`,而调用点要的是「拿不到数就当缺」。

        strict_finite(0.5)        → 0.5
        strict_finite(True)       → None   ← `isinstance(True, int)` 为真,safe_finite 会给 1.0
        strict_finite("0.5")      → None   ← safe_finite 会给 0.5
        strict_finite(10**309)    → None
        strict_finite(float("nan")) → None

    **为什么不直接用 safe_finite**:`safe_finite` 的契约明说「str 与 bool 放不放行由调用点
    决定」,于是每个需要排 bool 的调用点各写一遍 `isinstance(x, bool) or not isinstance(...)`,
    写漏一处就出现「`true` 变成 +1.00%」这种凭空造数(v1.10.13 独立 Review 提示 2 的
    原始现场:盘后失真守门的 raw 读取漏排 bool,而同批 W3 的官方 echo 排了)。收口成一个
    helper 后,同一批口径只有一处定义。

    与 `core.money.optional_finite_float` 的分工见模块 docstring:那个收 Decimal 与字符串
    (展示域),本函数只收 int/float(严格数值域)。
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return safe_finite(value)


def finite_mean(values) -> float | None:
    """有限均值;空序列 / 求和溢出 / 结果非有限 → None。

    ★ **单个样本有限不代表它们的和有限**(v1.9.26 codex round-1 P1)。三种翻车形态都实测过:

        sum([1e308, 1e308])              → inf        (内建 sum 静默溢出,不抛)
        statistics.fmean([1e308, 1e308]) → OverflowError: intermediate overflow in fsum
        (10**309 + 10**309) / 2          → OverflowError(int 无上限,除法才转 float)

    而写入侧**会合法放行** `1e308` 这样的样本(它本身有限,`safe_finite` 放行)。于是
    「每条样本都过了守门」的误差表,一聚合就产出 `inf` 或当场抛 —— 前者进 payload 后被
    `json.dumps(allow_nan=False)` 打成 500(见 `web/decimal_utils.py` 的默认响应类),
    后者直接 500。评审实测链路:`record_error_history` ×2 → `_summarize_history`
    → `GET /api/error-history` → 500。

    所以凡是「聚合结果要进 payload / 落盘 / 参与后续判定」的均值都走本函数,
    返回 `None` = 「这批样本算不出可用均值」,与既有的「样本不足 → None」同归一路。
    """
    if not values:
        return None
    try:
        return safe_finite(sum(values) / len(values))
    except (OverflowError, TypeError, ValueError, ZeroDivisionError):
        return None
