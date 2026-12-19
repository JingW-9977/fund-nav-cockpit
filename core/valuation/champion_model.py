"""记账台候选展示的来源证据(v1.15.2,统一估值系统分支三)——不触运行时配置的纯函数部分。

展示槽 / 误差表里随展示值固化的 ``display_model``,以及按它筛展示误差,配对(``evaluation``)与主估值函数都要用;
离线报表脚本会 import ``evaluation``,而它们不允许在导入时加载运行时配置,所以这部分单独放在本模块,
只依赖注册表与来源标签词表。取开关、读参数快照、算实时涨跌幅在 ``champion_display``。
"""
from __future__ import annotations

from core.safe_num import safe_finite
from core.valuation import registry, shadow

# 展示来源标签(训练口径不带这些标签)。词表的唯一定义在 shadow.py,与 frontend/src/format.ts 的 srcShort 键对齐;
# 现行算法的训练来源带「(海外)」后缀时,展示标签带同样的后缀。
DISPLAY_BASES = shadow.CHAMPION_DISPLAY_BASES
# 「恒定」= 净值恒定型(摊余成本法货币基金),只能用展示开关手动锁定(合同 3.5)。
LABEL_BY_FAMILY = dict(zip(("tracking", "combination", "fixed_income", "constant"), DISPLAY_BASES))
OVERSEAS_SUFFIX = "(海外)"
BAND_SOURCE = "champion_resid"
# 候选接管展示时,现行算法本轮本来要展示的值与标签也盖进展示槽、随配对写进误差表(旧冠军照常记账)。
BASE_SLOT_KEYS = ("base_display_rate", "base_display_source")
BASE_ROW_KEYS = ("est_display_base", "diff_display_base", "display_source_base")
_MODEL_KEYS = frozenset({"candidate", "lab", "formula_version", "generation", "segment"})


def is_champion_source(label) -> bool:
    return isinstance(label, str) and label.removesuffix(OVERSEAS_SUFFIX) in DISPLAY_BASES


def source_label(family: str, est_source) -> str:
    suffix = OVERSEAS_SUFFIX if str(est_source or "").endswith(OVERSEAS_SUFFIX) else ""
    return LABEL_BY_FAMILY[family] + suffix


def source_for_model(model: dict, est_source) -> str:
    """来源证据 → 展示标签。按证据里**实际展示的那个候选**的类别取(缺腿降级后它可能不是开关定出的那一个)。"""
    spec = registry.lab_candidate(model["lab"], model["candidate"])
    return source_label(spec.family, est_source)


def build(*, lab: str, candidate: str, formula_version: str, generation: int, segment: int) -> dict:
    """展示槽 / 误差表随展示值固化的最小来源证据。"""
    return {"candidate": candidate, "lab": lab, "formula_version": formula_version,
            "generation": int(generation), "segment": int(segment)}


# 仅境内跟踪展示启用 ETF 基期保护；候选公式、原算法对照和其它类别的身份不变。
_ETF_POLICY = "_etf1"


def _tracking(model: dict) -> bool:
    return model["lab"] == "cn" and model["candidate"] in ("lab_track_beta", "lab_track_unit")


def display_identity(policy_version: str, model: dict) -> str:
    """这只基金被候选接管期间的展示身份:全局展示策略版本 + 实例、候选、公式版本、第几段开关。

    没被接管的基金沿用全局展示策略版本本身,不经过本函数。身份不同,展示误差就不拼在一起:
    接管前后、换了候选、关掉再打开,各算各的一段;全局版本不用为某一只基金的切换而升。
    参数代次每晚都变,不进身份(它只是追溯用的,见方案 8.2)。
    """
    if _tracking(model):
        policy_version += _ETF_POLICY
    return _format_identity(policy_version, model)


def _format_identity(policy_version: str, model: dict) -> str:
    return (f"{policy_version}+lab.{model['lab']}.{model['candidate']}"
            f"@{model['formula_version']}#s{model['segment']}")


def is_champion_identity(value) -> bool:
    return isinstance(value, str) and "+lab." in value


def identity_base(value) -> str | None:
    """候选身份里的全局展示策略版本(``+lab.`` 之前那一段);不是候选身份、或那一段是空的,返回 None。"""
    if not is_champion_identity(value):
        return None
    base, rest = value.split("+lab.", 1)
    if rest.startswith(("cn.lab_track_beta@", "cn.lab_track_unit@")):
        base = base.removesuffix(_ETF_POLICY)
    return base or None


def current_takeover(row, policy_version: str) -> bool:
    """一行候选接管的展示是否成组成立,且身份里的全局版本正是 ``policy_version``(离线统计只收当前版本)。"""
    return (takeover_group_ok(row)
            and row["display_policy_version"] == display_identity(policy_version, row["display_model"]))


def slot_identity_ok(slot, policy_version: str) -> bool:
    """待配对槽里盖的展示身份是否成立:要么就是全局展示策略版本,要么是与槽里来源证据、来源标签对得上的候选身份。"""
    if not isinstance(slot, dict):
        return False
    version = slot.get("display_policy_version")
    if version == policy_version:
        return True
    model = slot.get("display_model")
    return (
        is_champion_identity(version)
        and display_model_ok(model)
        and is_champion_source(slot.get("display_source"))
        and version == display_identity(policy_version, model)
    )


def claims_takeover(row) -> bool:
    """槽 / 误差表的一行有没有**任何一项**表明展示被记账台候选接管过:配对时写下的标记、展示身份、来源标签、来源证据。

    只要有一项就不能当成现行算法的展示(哪怕另外两项缺了、对不上);是否成组成立另看 ``takeover_group_ok``。
    """
    if not isinstance(row, dict):
        return False
    model = row.get("display_model")
    return (
        row.get("display_taken_over") is True
        or is_champion_identity(row.get("display_policy_version"))
        or is_champion_source(row.get("display_source"))
        or (isinstance(model, dict) and "lab" in model)
    )


def takeover_group_ok(row) -> bool:
    """候选接管的三项证据是否成组成立:身份是候选那一类、来源证据合法、标签是候选的,且身份正是这份证据算出来的。"""
    if not isinstance(row, dict):
        return False
    version, model = row.get("display_policy_version"), row.get("display_model")
    if not is_champion_identity(version) or not display_model_ok(model):
        return False
    if not is_champion_source(row.get("display_source")):
        return False
    # 已存在的旧章仍可按原身份完成配对，不能被当作当前展示重新使用。
    return version == _format_identity(version.split("+lab.", 1)[0], model)


def display_model_ok(value) -> bool:
    """槽 / 误差表里的 ``display_model`` 是否是一份合法的记账台候选证据(脏字段不做半组猜测)。"""
    if not isinstance(value, dict) or set(value) != _MODEL_KEYS:
        return False
    lab, name = value.get("lab"), value.get("candidate")
    if lab not in registry.LAB_NAMES or not isinstance(name, str):
        return False
    spec = registry.lab_candidate(lab, name)
    if spec is None or spec.family not in LABEL_BY_FAMILY or value.get("formula_version") != spec.formula_version:
        return False
    for key in ("generation", "segment"):
        number = value.get(key)
        if isinstance(number, bool) or not isinstance(number, int) or number < 0:
            return False
    return value["segment"] >= 1


def same_stream(model, other) -> bool:
    """两份证据是不是同一段展示(同实例、同候选、同公式版本、同一段开关);参数代次每晚都变,不比。"""
    if not display_model_ok(model) or not display_model_ok(other):
        return False
    return all(model[key] == other[key] for key in ("candidate", "lab", "formula_version", "segment"))


def display_residuals(error_history, *, policy_version, model) -> list[dict]:
    """误差表里这个候选在这一段开关里实际展示过的日子 → ``[{"date", "diff"}]``(diff = ``diff_display``)。

    ``policy_version`` 传这一段的展示身份(``display_identity``);行里的身份与来源证据都要对得上。

    现行算法的 raw ``diff`` 不描述候选的展示值,所以区间与可信度只看这里筛出来的行。
    """
    out = []
    for row in error_history if isinstance(error_history, list) else ():
        if not isinstance(row, dict) or not is_champion_source(row.get("display_source")):
            continue
        if row.get("display_policy_version") != policy_version:
            continue
        if not same_stream(row.get("display_model"), model):
            continue
        diff = row.get("diff_display")
        if isinstance(diff, bool) or not isinstance(diff, (int, float)):
            continue
        diff = safe_finite(diff)
        day = row.get("date")
        if diff is None or not isinstance(day, str) or len(day) != 10:
            continue
        out.append({"date": day, "diff": diff})
    return out


def display_residual_mae(rows, *, recent_n: int, min_samples: int):
    """最近 ``recent_n`` 个展示日的 |展示误差| 均值;不足 ``min_samples`` 返回 None(暖机期保守)。"""
    recent = sorted(rows, key=lambda row: row["date"], reverse=True)[:recent_n]
    if len(recent) < min_samples:
        return None
    total = sum(abs(row["diff"]) for row in recent)
    return safe_finite(total / len(recent))
