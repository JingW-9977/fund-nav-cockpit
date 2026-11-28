"""估值候选注册表:「有哪些候选、各是什么身份、各自担什么角色」的唯一定义处(v1.15.2,统一估值系统分支三)。

此前候选名单是散在各处的三元组 ``("gsz", "fit", "hybrid")``。现在分两组登记:

- **基础候选**(``GROUP_BASE``):``fit``。证据在估值缓存的 ``candidate_errors`` 表里。
  v1.16.0 起只剩这一个:``gsz``(天天基金盘中估值)与 ``hybrid``(gsz 与 fit 的混合)依赖的数据 2026-07 已下线,
  两者退役——不再产出、不参加择源、不写新证据。fit 的公式版本不动,证据连续、不清表。
  退役候选登记在 ``retired_candidates()``,只用来读历史(误差历史里的旧行按它们最后的公式版本认身份);
  缓存里它们的旧表原样留在盘上,不再读、不改、不删。
- **记账台候选**(``GROUP_LAB``):候选记账台(境内 ``cn``、港股截面 ``hk``、美股截面 ``us``)的各个候选。
  证据在各自只追加的记录层里(``data/candidate_lab*/ledger``),**不写**估值缓存的候选误差表,
  **不参加**现有择源;它们只经「冠军管理 + 按基金代码的展示开关」进入页面估值。身份直接取自
  ``core.candidate_lab.contract`` / ``overseas`` 的定义,这里不另抄一份。

各处遍历候选时按角色取名单,不再自己写三元组:

==========================  =================================================
``base_methods()``          基础候选,固定顺序(写表、快照、对外列表都按它)
``default_pool()``          现有误差驱动择源的默认候选池
``cache_evidence_methods``  证据写进估值缓存 ``candidate_errors`` 的候选
``select_tiebreak()``       择源平手时的优先级
==========================  =================================================

记账台候选按需载入(函数内 import):本模块被 ``constants`` 引用,而记账台合同又引用证据账本,
在模块顶层互相 import 会成环。
"""
from __future__ import annotations

from dataclasses import dataclass

GROUP_BASE = "base"
GROUP_LAB = "lab"
EVIDENCE_QUANT_CACHE = "quant_cache"
EVIDENCE_LAB_LEDGER = "lab_ledger"
LAB_NAMES = ("cn", "hk", "us")


@dataclass(frozen=True)
class Candidate:
    name: str
    group: str                    # base | lab
    family: str                   # 基础候选是自己的名字;记账台候选是 tracking / combination / fixed_income / constant
    formula_version: str
    evidence: str                 # 证据放在哪:quant_cache | lab_ledger
    lab: str = ""                 # 记账台候选属于哪个实例:cn | hk | us
    grandfather_version: str = ""  # 基础候选:v1.9.30 上线时无版本存量行归属的公式版本
    in_default_pool: bool = False  # 是否参加现有误差驱动择源
    tiebreak: int = 0             # 择源平手优先级,小的在前


# 基础候选。顺序即 ``base_methods()`` 的顺序,与改注册表之前的 ``_CANDIDATE_METHODS`` 相同。
# 公式版本的沿革(只在公式、FX 合成或会计日拓扑变化时升;升了该候选的运行时证据清空重攒):
#   - v1.9.30 上线:无版本的存量行归 ``grandfather_version``,它是固定值,不是「当前版本」的别名。
#   - 同目标净值日候选门与 FX 新鲜度门改变了可比样本,当时的三候选升到现在的版本、前向重攒。
_BASE = (
    Candidate("fit", GROUP_BASE, "fit", "fit_fx_nav_v3", EVIDENCE_QUANT_CACHE,
              grandfather_version="fit_fx_nav_v2", in_default_pool=True, tiebreak=0),
)
_BASE_BY_NAME = {item.name: item for item in _BASE}

# 已退役的基础候选(v1.16.0)。公式版本停在退役时的值,永不再升;不在任何名单里(不写表、不择源、不对外列出)。
_RETIRED = (
    Candidate("gsz", GROUP_BASE, "gsz", "fundgz_gsz_v2", EVIDENCE_QUANT_CACHE,
              grandfather_version="fundgz_gsz_v1"),
    Candidate("hybrid", GROUP_BASE, "hybrid", "hybrid_gsz_fit_fx_nav_v3", EVIDENCE_QUANT_CACHE,
              grandfather_version="hybrid_gsz_fit_fx_nav_v2"),
)


def base_candidates() -> tuple[Candidate, ...]:
    return _BASE


def base_methods() -> tuple[str, ...]:
    """基础候选的名字,固定顺序。"""
    return tuple(item.name for item in _BASE)


def default_pool() -> tuple[str, ...]:
    """现有误差驱动择源的默认候选池。"""
    return tuple(item.name for item in _BASE if item.in_default_pool)


def cache_evidence_methods() -> tuple[str, ...]:
    """证据写进估值缓存 ``candidate_errors`` 表的候选。记账台候选不在其中。"""
    return tuple(item.name for item in _BASE if item.evidence == EVIDENCE_QUANT_CACHE)


def select_tiebreak() -> tuple[str, ...]:
    """择源平手时基础候选的优先级(v1.16.0 起只有 fit;不在其中的候选,如持仓穿透,排在后面)。"""
    return tuple(item.name for item in sorted(_BASE, key=lambda item: item.tiebreak) if item.in_default_pool)


def base_formula_versions() -> dict[str, str]:
    return {item.name: item.formula_version for item in _BASE}


def base_grandfather_versions() -> dict[str, str]:
    return {item.name: item.grandfather_version for item in _BASE}


def is_base(name) -> bool:
    return name in _BASE_BY_NAME


def retired_candidates() -> tuple[Candidate, ...]:
    """已退役的基础候选(只为读历史)。"""
    return _RETIRED


def retired_methods() -> tuple[str, ...]:
    return tuple(item.name for item in _RETIRED)


def history_formula_versions() -> dict[str, str]:
    """读历史行用的公式版本:现役基础候选的当前版本 + 退役候选停下时的版本。"""
    return {item.name: item.formula_version for item in (*_BASE, *_RETIRED)}


def _lab_specs(lab: str):
    """记账台实例的候选定义(``core.candidate_lab.contract.CandidateSpec`` 序列)。"""
    if lab == "cn":
        from core.candidate_lab import contract
        return contract.CANDIDATES
    if lab in ("hk", "us"):
        from core.candidate_lab import overseas
        return overseas.CANDIDATES
    raise ValueError(f"unknown candidate lab: {lab!r}")


def lab_candidates(lab: str) -> tuple[Candidate, ...]:
    """某个记账台实例的候选,顺序与该实例的候选全集相同(评价协议里「按候选全集里的先后」用的就是它)。"""
    return tuple(
        Candidate(spec.name, GROUP_LAB, spec.family, spec.formula_version, EVIDENCE_LAB_LEDGER, lab=lab)
        for spec in _lab_specs(lab)
    )


def lab_candidate(lab: str, name) -> Candidate | None:
    for item in lab_candidates(lab):
        if item.name == name:
            return item
    return None


def get(name, *, lab: str = "") -> Candidate | None:
    """按名字查候选。记账台候选要给出实例:海外两个截面的候选同名、各自记账。"""
    if name in _BASE_BY_NAME:
        return _BASE_BY_NAME[name]
    if lab:
        return lab_candidate(lab, name)
    return None


def all_candidates() -> tuple[Candidate, ...]:
    """全部登记的候选:基础候选在前,然后按 cn / hk / us 列记账台候选。"""
    out = list(_BASE)
    for lab in LAB_NAMES:
        out.extend(lab_candidates(lab))
    return tuple(out)
