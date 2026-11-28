"""v1.8.0 影子锚锦标赛开关与相关模型开关(纯函数,零 IO/零网络)。

影子锚前向累积(estimate_one→record_shadow_errors)把每个候选锚的 would-be fit 误差攒进
cache[code]['shadow_errors'][qt],供 `core/valuation/promotion.py` 与离线脚本
`scripts/promote_shadow_anchors.py` 带证据晋升。v1.12.62 删除首页「值得切到 X」待办建议后,
原供它挑实证胜出者的 `pick_shadow_winner` 一并删除。
"""
from __future__ import annotations

import os

from core.safe_num import safe_finite
from core.valuation import holding_basket


def shadow_enabled() -> bool:
    """影子锚锦标赛总开关(`FC_SHADOW_ANCHORS`,默认开)。**共享 helper**——读侧(api_service 派生
    shadow_winner)与写侧(monitor 前向累积)同源,关掉即**整体**停旁路:不再写 shadow_errors,
    也不再据历史 shadow_errors 给「值得切到 X」(回落 v1.7.9 F10 分歧)。每次读 env,支持运行时切换。"""
    return os.environ.get("FC_SHADOW_ANCHORS", "1") != "0"


def model_shadow_enabled() -> bool:
    """持仓穿透模型影子(holding_top10,v1.8.14 M3)总开关(`FC_MODEL_SHADOW`,默认开)。

    关掉即停旁路:monitor 不再抓白名单基金的前十持仓/个股行情,也不再写 pending.model_shadow
    与 model_shadow_diag;既有 model_shadow_errors 历史样本保留不清。与 shadow_enabled 相互
    独立(锚影子与模型影子是两条旁路)。每次读 env,支持运行时切换。"""
    return os.environ.get("FC_MODEL_SHADOW", "1") != "0"


def iopv_shadow_enabled() -> bool:
    """境内 ETF 锚 IOPV 影子(`anchor_iopv`,2026-10)开关(`FC_IOPV_SHADOW`,默认开)。

    与 ``FC_MODEL_SHADOW`` **同时**开启才写:本开关只给 IOPV 影子单独的回滚粒度,关掉它
    不影响持仓穿透影子。关闭即停写 pending.model_shadow['anchor_iopv'] 与其诊断状态,旧槽里的
    该键随槽重写洗掉、配对侧剥键不再入 model_shadow_errors;历史样本保留不清。每次读 env。
    """
    return os.environ.get("FC_IOPV_SHADOW", "1") != "0"


def holding_candidate_enabled() -> bool:
    """持仓穿透主选择开关(`FC_HOLDING_CANDIDATE`,默认开)。

    与 ``FC_MODEL_SHADOW`` 分离:关闭本开关只让 holding_top10 退出主选择，持仓抓取、
    pending.model_shadow 与前向误差样本仍继续积累，便于快速回滚后继续观察。
    每次读 env，支持运行时切换。
    """
    return os.environ.get("FC_HOLDING_CANDIDATE", "1") != "0"


def fx_fallback_enabled() -> bool:
    """假期 FX 保底分层总开关(`FC_FX_FALLBACK`,默认开,v1.10.23)。

    关闭即整体回到 v1.10.22 行为:不写 `last_fresh_fx`、不走 L2 收盘回补 / L3 参考值、
    场次记录不带 fx_mode 族字段、槽不写 learning_block / fx_recovery、累计不做
    reference / 整段 FX 补算。回滚只需 `FC_FX_FALLBACK=0` 重启。每次读 env,支持运行时切换。
    """
    return os.environ.get("FC_FX_FALLBACK", "1") != "0"


def holding_amp_enabled() -> bool:
    """持仓穿透幅度校准开关(`FC_HOLDING_AMP`,默认开,v1.9.14)。

    关闭只让中选输出退回 raw(不再乘 rolling β),白名单、中选评分、记账
    (amp_beta/diff_amp 字段)均不受影响 —— 快速退出校准、保留 challenger 与证据积累。
    每次读 env,支持运行时切换。
    """
    return os.environ.get("FC_HOLDING_AMP", "1") != "0"


_HOLDING_AMP_CANARY_FLAGS = {"017730": "FC_HOLDING_AMP_017730"}
_HOLDING_AMP_BIAS_EXCEPTION_FLAGS = {
    "017730": "FC_HOLDING_AMP_017730_BIAS_EXCEPTION",
}


def holding_amp_canary_enabled(code: str) -> bool:
    """逐基金 amp canary 开关；只认显式 ``1``，未知基金与缺省均 fail-closed。

    ``FC_HOLDING_AMP`` 仍是总 kill-switch。逐基金开关默认关闭，因此代码发布本身不会
    改变主估值；环境变量需重启服务后才进入新进程。
    """
    flag = _HOLDING_AMP_CANARY_FLAGS.get(str(code or ""))
    return bool(
        flag
        and holding_amp_enabled()
        and os.environ.get(flag, "0") == "1"
    )


def holding_amp_bias_exception_enabled(code: str) -> bool:
    '017730 全窗绝对 bias 例外开关，默认关闭且与 canary 主开关分立。'
    flag = _HOLDING_AMP_BIAS_EXCEPTION_FLAGS.get(str(code or ""))
    return bool(flag and os.environ.get(flag, "0") == "1")


# v1.12.43:可转债三指数展示 canary(core/valuation/convertible_mix.py)逐基金开关。
_CONVERTIBLE_MIX_CANARY_FLAGS = {"470058": "FC_CONVERTIBLE_MIX_470058"}


def convertible_mix_canary_enabled(code: str) -> bool:
    """逐基金三指数 canary 开关；只认显式 ``1``，未登记基金与缺省均 fail-closed。

    开关关闭时 monitor 不补订额外行情、不在后台算权重、展示照旧走现行 fit，代码发布本身
    不改变任何估值；改环境变量后须重启服务才进入新进程(与 amp canary 同)。
    """
    flag = _CONVERTIBLE_MIX_CANARY_FLAGS.get(str(code or ""))
    return bool(flag and os.environ.get(flag, "0") == "1")


# v1.10.17 Review R3 P1:写入侧唯一让 display_source ≠ est_source 的两条路径 —— fit 幅度校准(v1.9.27,
# `display_source = "拟合·校准" + 与 est_source 相同的后缀`)与 holding amp canary(v1.9.43,恒
# "持仓穿透·校准(海外)",且只在 est_source = "持仓穿透(海外)" 时出现)。校准标签只能配它自己的 raw 训练标签。
CALIBRATED_DISPLAY_FOR = {
    "拟合": "拟合·校准",
    "拟合(海外)": "拟合·校准(海外)",
    "持仓穿透(海外)": "持仓穿透·校准(海外)",
}
# v1.12.43:第三条让 display_source ≠ est_source 的路径 —— 三指数 canary 只换展示值,训练口径仍是
# 境内「拟合」;只有境内形态(canary 名单全是境内基金,海外 fit 不可能产出)。
DISPLAY_VARIANTS_FOR = {
    "拟合": frozenset({"拟合·三指数"}),
}

# v1.15.2:第四条 —— 展示开关打开的基金,展示值由候选记账台的候选给出(只换展示值)。训练口径可以是
# 现行算法的任何来源(含均值);展示标签带与训练来源相同的「(海外)」后缀。
CHAMPION_DISPLAY_BASES = ("记账台·跟踪", "记账台·组合", "记账台·固收", "记账台·恒定")

# v1.10.17 Review R4 P1:来源标签词表(单一真源;与 frontend/src/format.ts srcShort 的键集合对齐,裸值 ×
# 可选「(海外)」后缀)。RAW_SOURCE_BASES 是训练口径(进 carry / pending 槽 source);校准展示标签与
# 官方 / 均值 / legacy「实时拟合」只出现在快照 / 旧槽的展示标签里,不进 carry。
# v1.16.0:「实时 / 实时(降级) / 混合」依赖天天基金盘中估值(2026-07 下线),引擎不再产出,从训练口径里移到
# 历史标签一栏——旧快照 / 旧槽里的这些标签仍算认得的标签,只是不再能回放、不再能配记账台展示。
RAW_SOURCE_BASES = ("拟合", "持仓穿透")
_DISPLAY_ONLY_BASES = ("拟合·校准", "持仓穿透·校准", "拟合·三指数", *CHAMPION_DISPLAY_BASES)
_FALLBACK_OR_LEGACY_BASES = ("官方", "均值", "实时拟合", "实时", "实时(降级)", "混合")
KNOWN_SOURCE_LABELS = frozenset(
    f"{base}{suffix}"
    for base in (*RAW_SOURCE_BASES, *_DISPLAY_ONLY_BASES, *_FALLBACK_OR_LEGACY_BASES)
    for suffix in ("", "(海外)")
)


def known_source_label(label) -> bool:
    """`label` 是否是引擎 / web 曾产出过的来源标签(精确匹配,不做 startswith)。"""
    return isinstance(label, str) and label in KNOWN_SOURCE_LABELS


def champion_display_pair_ok(est_source, display_source) -> bool:
    """展示标签是记账台候选的,且训练来源是现行算法能产出的来源(模型来源或均值)、海外后缀一致。"""
    if not isinstance(est_source, str) or not isinstance(display_source, str):
        return False
    overseas = display_source.endswith("(海外)")
    if display_source.removesuffix("(海外)") not in CHAMPION_DISPLAY_BASES:
        return False
    if est_source.endswith("(海外)") != overseas:
        return False
    return est_source.removesuffix("(海外)") in (*RAW_SOURCE_BASES, "均值")


def source_pair_ok(est_source, display_source) -> bool:
    """(训练来源, 展示来源) 是否是写入侧能产出的组合。

    两者相等(raw;快照里两者同为展示标签)→ True;展示标签恰是该 raw 标签对应的「·校准」标签,或
    v1.12.43 起该 raw 标签登记的展示变体(境内「拟合」→「拟合·三指数」)→ True;
    v1.15.2 起记账台候选的展示标签配任一现行来源(含均值,海外后缀一致)→ True;
    其余(校准标签配错 raw / 后缀不齐 / 未知展示串)→ False —— 类型合法但语义非法的串同样让
    `startswith("…·校准")` 这类前缀判定失真,身份不可证明就不能拿它过 kill-switch。
    """
    if display_source == est_source:
        return True
    if CALIBRATED_DISPLAY_FOR.get(est_source) == display_source:
        return True
    if champion_display_pair_ok(est_source, display_source):
        return True
    return isinstance(display_source, str) and display_source in DISPLAY_VARIANTS_FOR.get(est_source, ())


def holding_runtime_state_allowed(entry, state, code=None) -> bool:
    """Whether a persisted holding snapshot/carry is valid under current switches.

    This is shared by the monitor replay path and web read projections.  Keeping one gate is
    important for amp canaries: the web layer must neither reject a currently enabled amp
    snapshot nor replay it after its per-fund/formula/bias-exception contract is withdrawn.
    """
    if not isinstance(state, dict):
        return False
    # v1.10.17 Review R2 P1 同类扫描:来源身份非 str(dict / list / 数值)既不能证明是 raw 也不能
    # 证明是 calibrated —— `str(dict)` 无「持仓穿透」前缀曾被当成「非 holding 状态」放行。缺 / None
    # 仍按空串(非 holding)处理,与旧快照 / 非 holding 槽的既有语义一致。
    for key in ("est_source", "display_source"):
        if state.get(key) is not None and not isinstance(state.get(key), str):
            return False
    source = str(state.get("est_source") or "")
    display_source = str(state.get("display_source") or "")
    # Review R4 P1:非空来源身份必须是已知标签 —— 相同的未知串("corrupt" / "corrupt")此前过成对校验后按
    # 「非 holding」放行,带 holding 数值与 provenance 的快照 / 槽在 FC_HOLDING_CANDIDATE=0 下仍被 web 消费。
    # 缺 / 空来源仍按旧语义(非 holding 状态,与老快照 / 老槽一致)。
    if source and not known_source_label(source):
        return False
    # Review R3 P1:有展示标签时它必须与训练来源成对(相等或恰为其「·校准」标签)——「持仓穿透(海外)」
    # 配「corrupt」/「拟合·校准(海外)」这类交叉组合此前按「非 amp 的 holding 状态」放行。缺 / 空展示标签
    # 仍按旧语义(老快照 / 未盖章槽)。
    if display_source and not source_pair_ok(source, display_source):
        return False
    # Review R4 P1:快照 `method` 键(v1.10.13)说是 holding、标签却不是 → provenance 与身份冲突,fail-closed
    # (标签被改成已知的非 holding 值时,method 是唯一还能证明「这是 holding 数值」的键)。
    if state.get("method") == holding_basket.MODEL_NAME and not source.startswith("持仓穿透"):
        return False
    is_amp = bool(
        source.startswith("持仓穿透·校准")
        or display_source.startswith("持仓穿透·校准")
        or state.get("display_candidate") == holding_basket.AMP_MODEL_NAME
    )
    if not source.startswith("持仓穿透"):
        # A calibrated holding display on top of a fit/other raw source is a corrupt mixed
        # snapshot, not a non-holding state that may bypass the holding contract.
        return not is_amp
    code_allowed = (
        code in holding_basket.AMP_RUNTIME_CANDIDATE_CODES
        and holding_amp_canary_enabled(code)
        if is_amp
        else code in holding_basket.RUNTIME_CANDIDATE_CODES
    )
    if not (
        code_allowed
        and model_shadow_enabled()
        and holding_candidate_enabled()
        and state.get("formula_version") == holding_basket.FORMULA_VERSION
        and (
            not is_amp
            or (
                state.get("display_formula_version") == holding_basket.AMP_FORMULA_VERSION
                and safe_finite(state.get("display_beta")) is not None
                and (
                    not state.get("display_bias_exception_used")
                    or holding_amp_bias_exception_enabled(code)
                )
            )
        )
    ):
        return False
    diagnostics = entry.get("model_shadow_diag") if isinstance(entry, dict) else None
    model_diag = (
        diagnostics.get(holding_basket.MODEL_NAME)
        if isinstance(diagnostics, dict) else None
    )
    current_fingerprint = (
        str(model_diag.get("basket_fingerprint") or "").strip()
        if isinstance(model_diag, dict) else ""
    )
    state_fingerprint = str(state.get("basket_fingerprint") or "").strip()
    return bool(current_fingerprint and state_fingerprint == current_fingerprint)


def fit_amp_enabled() -> bool:
    """fit 候选幅度校准开关(`FC_FIT_AMP`,默认开,v1.9.27)。

    关闭只让 fit 中选输出退回原分支(M3 保留 driven_correction / 单 fit 回退保留全局
    error_offset),白名单、误差表与 fit_amp 诊断字段的计算均不受影响。
    ★ 退出方式是**改 env 后重启服务** —— `os.environ` 是进程内的,改
    `/etc/fund-cockpit/fund-cockpit.env` 不影响运行中的进程,不是进程外动态秒切。
    """
    return os.environ.get("FC_FIT_AMP", "1") != "0"
