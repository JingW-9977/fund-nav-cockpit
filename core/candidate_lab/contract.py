"""候选记账台的合同常量:候选身份、公式版本、取数与时间规则、评价协议摘要。

这里的每一项都属于「第一条合格样本之前必须定下来的」内容(docs/CANDIDATE_LAB.md)。
改公式、训练窗口、收缩、先验、约束或因子集合,必须升对应候选的 ``formula_version``;
升版本后该候选的样本从头再攒,旧版本的记录原样保留、不改写。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from core.candidate_lab import factors
from core.valuation import evidence_ledger

CONTRACT_VERSION = "candidate_lab_contract_v1"
RECORD_SCHEMA = 1

# ── 时间规则(方案 6.6) ────────────────────────────────────────────────
# 境内收盘截面:北京时间目标净值日当天,CAPTURE_WINDOW_START ≤ 时刻 < CAPTURE_WINDOW_END。
# 起点留 2 分钟落定缓冲,与现有参考净值影子(core/valuation/anchor_iopv.py)同一口径。
CAPTURE_WINDOW_START_HHMM = "1502"
CAPTURE_WINDOW_END_HHMM = "1530"
# 报价自身的时间必须已到收盘。
CLOSE_QUOTE_MIN_HHMM = "1500"
SESSION_FAMILY = "cn"
CAPTURE_PHASE = evidence_ledger.CAPTURE_PHASE_SESSION_CLOSED
QUOTE_SOURCE = "tencent_qt"

RATE_DIGITS = 4
PARAM_DIGITS = 6

# 一次采样至少要有这么大比例的代码拿到合格的收盘报价,否则本次不写、留给窗口内的下一次补跑。
QUOTE_MIN_VALID_COVERAGE = 0.8

# 参数快照超过这么多个交易日没更新,需要参数的候选当天不出预测(只留系数 1 的对照)。
SNAPSHOT_MAX_AGE_TRADING_DAYS = 5

# ── 训练规则(属于公式的一部分) ────────────────────────────────────────
TRAIN_WINDOW = 120
TRAIN_MIN_ROWS = 60
# 跟踪型系数:向先验收缩的单因子回归。
TRACK_RIDGE = 10.0
TRACK_BETA_MIN = 0.3
TRACK_BETA_MAX = 2.0
TRACK_PRIOR_PASSIVE = 0.95
TRACK_PRIOR_DEFAULT = 1.0
# 组合型:非负回归,以现行锚为先验。
COMBO_RIDGE = 30.0
COMBO_MAX_SINGLE_WEIGHT = 1.3          # 单因子权重上限
COMBO_MAX_VOL_RATIO = 1.25             # 预测波动不超过基金自身波动的这个倍数
COMBO_MAX_ACTIVE_FACTORS = 16          # 有效因子个数上限
COMBO_MAX_NIGHTLY_CHANGE = 0.25        # 相邻两晚权重变动上限(各因子变动绝对值之和)
COMBO_ACTIVE_WEIGHT = 0.02             # 计入「有效因子」的最小权重
COMBO_LEG_WEIGHT = 0.005               # 低于它的权重清零;高于它的因子缺行情即判缺腿
# 固收型:去中心后的非负回归,截距取残差中心。
FI_RIDGE = 0.05
FI_LEG_WEIGHT = 0.001                  # 固收因子低于它的权重清零
# 单日涨跌超过这些幅度的行不进训练(与离线回放一致)。
OUTLIER_RATE_EQUITY = 25.0
OUTLIER_RATE_FI_NAV = 10.0
OUTLIER_RATE_FI_FACTOR = 15.0

INDEPENDENCE_MARKET = "market_fx_model"            # 与现行拟合同一条行情主干
INDEPENDENCE_FIXED_INCOME = "fixed_income_market_model"


@dataclass(frozen=True)
class CandidateSpec:
    name: str
    family: str            # tracking | combination | fixed_income | constant
    formula_version: str
    applies: str           # anchored | fixed_income | none
    pool: str              # "" | core | ext | fi | fi_few
    needs_params: bool
    intercept: str         # "" | median | mean
    independence_group: str
    input_lineage: tuple[str, ...]


CANDIDATES = (
    CandidateSpec("lab_track_unit", "tracking", "lab_track_unit_v1", "anchored", "", False, "",
                  INDEPENDENCE_MARKET, ("market_index", "etf_reference_nav", "single_anchor")),
    CandidateSpec("lab_track_beta", "tracking", "lab_track_beta_w120_l10_v1", "anchored", "", True, "",
                  INDEPENDENCE_MARKET, ("market_index", "etf_reference_nav", "single_anchor", "rolling_beta")),
    CandidateSpec("lab_combo_core", "combination", "lab_combo_core_w120_l30_v1", "anchored", "core", True, "",
                  INDEPENDENCE_MARKET, ("market_index", "rolling_weights")),
    CandidateSpec("lab_combo_ext", "combination", "lab_combo_ext_w120_l30_v1", "anchored", "ext", True, "",
                  INDEPENDENCE_MARKET, ("market_index", "rolling_weights")),
    CandidateSpec("lab_fi_median", "fixed_income", "lab_fi_median_w120_r005_v1", "fixed_income", "fi", True,
                  "median", INDEPENDENCE_FIXED_INCOME,
                  ("official_nav_history", "cn_market_indices", "rolling_weights")),
    CandidateSpec("lab_fi_mean", "fixed_income", "lab_fi_mean_w120_r005_v1", "fixed_income", "fi", True,
                  "mean", INDEPENDENCE_FIXED_INCOME,
                  ("official_nav_history", "cn_market_indices", "rolling_weights")),
    CandidateSpec("lab_fi_few", "fixed_income", "lab_fi_few_median_w120_r005_v1", "fixed_income", "fi_few", True,
                  "median", INDEPENDENCE_FIXED_INCOME,
                  ("official_nav_history", "cn_market_indices", "rolling_weights")),
    # 净值恒定型:只限摊余成本法货币基金。现在没有可靠的事实来源判定这类基金,所以没有基金
    # 准入,不产生记录;保留纯函数与身份,正式分类(分支三)之后才可能启用。
    CandidateSpec("lab_constant", "constant", "lab_constant_v1", "none", "", False, "",
                  "constant", ("none",)),
)
CANDIDATE_BY_NAME = {spec.name: spec for spec in CANDIDATES}


def source_fingerprint(spec: CandidateSpec) -> str:
    """来源指纹:行情来源 + 因子清单摘要。清单或来源变了,指纹就变。"""
    if spec.pool:
        return f"{QUOTE_SOURCE}:pool:{spec.pool}:{factors.pool_digest(spec.pool)}"
    return f"{QUOTE_SOURCE}:single_anchor"


def identity(spec: CandidateSpec, fund_code: str, target_nav_date: str, *, anchor: str = "") -> dict:
    """一条预测的身份。轴的名字与现有证据账本(evidence_ledger._identity_payload)一一对应,

    以后把候选接进注册表时按这个对应关系对接,不重算旧预测、不改写旧身份。
    ``display_policy_version`` 这一轴在旁路记账阶段恒为空:候选还没有参与展示。
    """
    normalized = evidence_ledger.candidate_contract(
        spec.name, formula_version=spec.formula_version, family=spec.family, variant=spec.name,
    )
    if not normalized:
        raise ValueError(f"候选身份不合法: {spec.name}")
    return {
        "fund_code": str(fund_code),
        "candidate": spec.name,
        "candidate_family": normalized["candidate_family"],
        "candidate_variant": normalized["candidate_variant"],
        "formula_version": spec.formula_version,
        "alignment_mode": evidence_ledger.alignment_mode_for(fund_code, SESSION_FAMILY),
        "basket_fingerprint": "",
        "source_fingerprint": source_fingerprint(spec),
        "target_nav_date": str(target_nav_date),
        "capture_phase": CAPTURE_PHASE,
        "display_policy_version": "",
        "candidate_identity": f"anchor:{anchor}" if anchor else "",
        "session_family": SESSION_FAMILY,
        "is_backfill": False,
    }


def canonical_json(value) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def digest(value) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


_PROTOCOL_PATH = Path(__file__).with_name("eval_protocol_v1.json")


def load_protocol() -> dict:
    with _PROTOCOL_PATH.open("r", encoding="utf-8") as handle:
        protocol = json.load(handle)
    if not isinstance(protocol, dict) or protocol.get("protocol") != "candidate_lab_eval_v1":
        raise ValueError("评价协议文件不可用")
    return protocol


def protocol_digest() -> str:
    """最小评价协议的摘要:每个采样批次都把它记进账本,协议一改摘要就变。"""
    return digest(load_protocol())


def contract_summary() -> dict:
    """写进每个采样批次的合同身份:候选全集、公式版本、清单摘要、协议摘要。"""
    return {
        "contract_version": CONTRACT_VERSION,
        "record_schema": RECORD_SCHEMA,
        "protocol": load_protocol()["protocol"],
        "protocol_digest": protocol_digest(),
        "candidates": {
            spec.name: {
                "family": spec.family,
                "formula_version": spec.formula_version,
                "source_fingerprint": source_fingerprint(spec),
            }
            for spec in CANDIDATES
        },
    }


def contract_digest() -> str:
    return digest(contract_summary())


def candidates_digest() -> str:
    """候选定义的摘要(公式版本 + 来源指纹,不含评价协议)。参数快照记下它:候选定义变了,旧参数不再使用。"""
    return digest(contract_summary()["candidates"])
