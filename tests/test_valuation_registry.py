"""候选注册表(v1.15.2,统一估值系统分支三):基础候选的身份与角色、记账台候选按合同登记。

v1.16.0:基础候选只剩 fit;gsz / hybrid 随天天基金盘中估值下线而退役(只留作读历史的登记)。
"""
import re
from pathlib import Path

from core.candidate_lab import contract, overseas
from core.valuation import constants, ensemble, registry

ROOT = Path(__file__).resolve().parents[1]


def test_fit_keeps_its_name_and_formula_versions():
    """证据连续:fit 的名字、公式版本一个字都不能变,否则 candidate_errors 会被清表重攒。"""
    assert registry.base_methods() == ("fit",)
    assert registry.base_formula_versions() == {"fit": "fit_fx_nav_v3"}
    assert registry.base_grandfather_versions() == {"fit": "fit_fx_nav_v2"}


def test_roles_of_the_base_candidates():
    assert registry.default_pool() == ("fit",)             # 择源默认候选池
    assert registry.cache_evidence_methods() == ("fit",)   # 写 candidate_errors 的循环
    assert registry.select_tiebreak() == ("fit",)          # 平手优先级:现役基础候选在前
    assert registry.is_base("fit")
    assert not registry.is_base("lab_track_beta") and not registry.is_base("") and not registry.is_base(None)


def test_gsz_and_hybrid_are_retired_but_still_readable_as_history():
    """v1.16.0:退役候选不在任何现役名单里;读历史时仍按它们停下时的公式版本认身份。"""
    assert registry.retired_methods() == ("gsz", "hybrid")
    for name in registry.retired_methods():
        assert not registry.is_base(name) and registry.get(name) is None
        assert name not in registry.base_methods() and name not in registry.default_pool()
        assert name not in registry.cache_evidence_methods() and name not in registry.select_tiebreak()
        assert name not in {item.name for item in registry.all_candidates()}
    assert registry.history_formula_versions() == {
        "fit": "fit_fx_nav_v3", "gsz": "fundgz_gsz_v2", "hybrid": "hybrid_gsz_fit_fx_nav_v3",
    }
    assert [(c.name, c.grandfather_version, c.in_default_pool) for c in registry.retired_candidates()] == [
        ("gsz", "fundgz_gsz_v1", False), ("hybrid", "hybrid_gsz_fit_fx_nav_v2", False),
    ]
    assert constants._RETIRED_CANDIDATE_METHODS == registry.retired_methods()
    assert constants._HISTORY_FORMULA_VERSIONS == registry.history_formula_versions()


def test_legacy_constant_names_are_aliases_of_the_registry():
    assert constants._CANDIDATE_METHODS == registry.base_methods()
    assert constants._CANDIDATE_FORMULA_VERSIONS == registry.base_formula_versions()
    assert constants._CANDIDATE_FORMULA_GRANDFATHER_VERSIONS == registry.base_grandfather_versions()
    assert ensemble._SELECT_TIEBREAK == registry.select_tiebreak()


def test_version_maps_handed_out_are_copies():
    registry.base_formula_versions()["fit"] = "tampered"
    assert registry.base_formula_versions()["fit"] == "fit_fx_nav_v3"


def test_lab_candidates_take_their_identity_from_the_lab_contracts():
    cn = registry.lab_candidates("cn")
    assert [(c.name, c.family, c.formula_version) for c in cn] == [
        (spec.name, spec.family, spec.formula_version) for spec in contract.CANDIDATES
    ]
    for lab in ("hk", "us"):
        items = registry.lab_candidates(lab)
        assert [(c.name, c.family, c.formula_version) for c in items] == [
            (spec.name, spec.family, spec.formula_version) for spec in overseas.CANDIDATES
        ]
        assert {c.lab for c in items} == {lab}
    assert all(c.group == registry.GROUP_LAB and c.evidence == registry.EVIDENCE_LAB_LEDGER for c in cn)


def test_lab_candidates_never_join_the_existing_selector_or_the_cache_tables():
    lab_names = {c.name for c in registry.all_candidates() if c.group == registry.GROUP_LAB}
    assert lab_names and not lab_names & set(registry.default_pool())
    assert not lab_names & set(registry.cache_evidence_methods())
    assert not lab_names & set(registry.select_tiebreak())


def test_lookup_needs_the_lab_for_lab_candidates():
    assert registry.get("fit").formula_version == "fit_fx_nav_v3"
    assert registry.get("lab_track_beta") is None                      # 没说是哪个实例
    assert registry.get("lab_track_beta", lab="cn").family == "tracking"
    assert registry.get("lab_ov_combo_ext", lab="us").lab == "us"
    assert registry.get("lab_ov_combo_ext", lab="cn") is None
    assert registry.lab_candidate("hk", "nope") is None
    try:
        registry.lab_candidates("jp")
    except ValueError:
        pass
    else:
        raise AssertionError("unknown lab must be refused")


def test_all_candidates_lists_base_first_then_each_lab():
    names = [(c.lab, c.name) for c in registry.all_candidates()]
    assert names[:1] == [("", "fit")]
    assert len(names) == 1 + len(contract.CANDIDATES) + 2 * len(overseas.CANDIDATES)
    assert len(set(names)) == len(names)


def test_no_hard_coded_candidate_triple_is_left_in_the_service_code():
    """主服务与估值内核里不再自己写三候选的元组;要遍历候选就向注册表按角色要名单。"""
    triple = re.compile(r"""\(\s*["'](gsz|fit|hybrid)["']\s*,\s*["'](gsz|fit|hybrid)["']\s*,\s*["'](gsz|fit|hybrid)["']\s*\)""")
    offenders = []
    for folder in ("core", "web"):
        for path in sorted((ROOT / folder).rglob("*.py")):
            if path.name == "registry.py" and path.parent.name == "valuation":
                continue
            if triple.search(path.read_text(encoding="utf-8")):
                offenders.append(str(path.relative_to(ROOT)))
    assert offenders == []
