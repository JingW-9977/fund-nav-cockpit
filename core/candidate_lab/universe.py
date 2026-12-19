"""参评基金、适用候选与最小准入事实。

范围只限「净值按 A 股当日收盘计」的基金:用现有证据账本的同一份市场判定
(``evidence_ledger.target_market_contract_for``,v1.16.0 起带正式资料里的官方证据),挂境内 ETF 代理锚的海外基金因此不在范围内。

准入事实不知道的一律记「诊断」,不进合格样本;资格在采样时按规则定下,事后不按误差好坏改。
"""
from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

from core import trading_calendar
from core.mutual_identity import is_mutual
from core.candidate_lab import contract, factors
from core.funds_schema import addressable_rows, display_name_or_code
from core.valuation import evidence_ledger, mutual_sessions

# 每日披露:目标日之前最近 20 个交易日里至少有这么多天有官方净值。
DAILY_LOOKBACK_DAYS = 20
DAILY_MIN_DAYS = 15
# 建仓期的保守判定:已知净值历史不足这么多条。
BUILD_UP_MIN_HISTORY = 60
_FOREIGN_TOKENS = ("美元", "美汇", "美钞", "港币", "港元", "USD", "HKD")


def fund_names(data_dir) -> dict:
    """各账户持仓与自选的基金名称(只取 code → 展示名,首见为准)。不读份额、成本和交易。"""
    names = {}
    users = Path(data_dir) / "users"
    if not users.is_dir():
        return names
    for path in sorted(users.glob("*/funds.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        rows = payload.get("funds") if isinstance(payload, dict) else payload
        for item in addressable_rows(rows if isinstance(rows, list) else []):
            names.setdefault(item["code"].strip(), display_name_or_code(item))
    return names


def mutual_ready(code, entry):
    """只在证明身份且手工登记仍有效时收互认份额，不能凭前缀或旧策略加入。"""
    if not is_mutual(code):
        return True
    from core.hk_mutual import daily_excluded
    return not daily_excluded(entry, code)


def registration(code, entry):
    """同一份额的一次登记，用策略生效时间隔开撤回后又改回同一参照的样本。"""
    if not is_mutual(code) or not mutual_ready(code, entry):
        return {}
    strat = entry["strategy"]
    return {"mutual_registration": {
        "anchor": strat["anchor"], "hedged": strat.get("fx_hedged"),
        "started": str(entry.get("strategy_ts", "")),
    }}


def mean_profile(prof):
    return (prof.get("mutual_registration") or {}).get("anchor") == mutual_sessions.MEAN


def learning_gate(prof, day):
    """均值按共同净值日，市场因子另核对参照市场的场次。"""
    market = "mean" if mean_profile(prof) else (prof.get("lab") or prof.get("session_family"))
    return mutual_sessions.learning_gate(day, market)


def training_nav(prof, nav):
    """跨市场多场收益不能和单场行情配对训练。"""
    if not is_mutual(prof.get("code")):
        return nav
    return {day: value for day, value in nav.items() if not learning_gate(prof, day)}


def profile(code: str, name: str, entry) -> dict:
    """一只基金的市场归属与锚(不含需要净值历史的事实)。"""
    if not mutual_ready(code, entry):
        return {"code": code, "name": name, "session_family": "unknown", "anchor": "", "bucket": "unknown"}
    strategy = entry.get("strategy") if isinstance(entry, dict) else None
    strategy = strategy if isinstance(strategy, dict) else {}
    market = evidence_ledger.target_market_contract_for(code, strategy=strategy, fund_labels=(name,) if name else ())
    anchor = strategy.get("anchor")
    anchor = anchor if factors.is_domestic_code(anchor) else ""
    return {
        "code": code,
        "name": name,
        "algo_id": str(strategy.get("algo_id") or ""),
        "anchor": anchor,
        "anchor_source": str(strategy.get("anchor_source") or ""),
        "session_family": market["session_family"],
        "session_family_source": market["session_family_source"],
        "bucket": market["bucket"],
        **registration(code, entry),
        "currency": "foreign" if not is_mutual(code) and any(token in name for token in _FOREIGN_TOKENS) else "CNY",
    }


def applicable(prof: dict) -> list:
    """这只基金要记哪些候选。只看市场归属、锚和固收归类,不看历史误差。"""
    if prof["session_family"] != contract.SESSION_FAMILY:
        return []
    specs = []
    for spec in contract.CANDIDATES:
        if spec.applies == "anchored" and prof["anchor"]:
            specs.append(spec)
        elif spec.applies == "fixed_income" and prof["bucket"] == "bond_fof":
            specs.append(spec)
    return specs


def trading_days_before(day: date, count: int) -> list[str]:
    """``day`` 之前最近 ``count`` 个 A 股交易日(不含 ``day``),从近到远。日历未覆盖时抛 NotImplementedError。"""
    out, cursor, guard = [], day, 0
    while len(out) < count:
        cursor -= timedelta(days=1)
        guard += 1
        if guard > count * 4 + 40:
            raise RuntimeError("交易日回溯超出范围")
        if trading_calendar.is_trading_day(cursor):
            out.append(cursor.isoformat())
    return out


def admission(prof: dict, nav_rows, target: date) -> tuple[dict, list[str]]:
    """最小准入事实 → ``(事实, 不合格原因)``。原因为空才算事实层面合格。"""
    rows = nav_rows if isinstance(nav_rows, dict) else {}
    recent = trading_days_before(target, DAILY_LOOKBACK_DAYS)
    seen = sum(1 for day in recent if day in rows)
    facts = {
        "session_family": prof["session_family"],
        "session_family_source": prof["session_family_source"],
        "currency": prof["currency"],
        "nav_date_rule": evidence_ledger.alignment_mode_for(prof["code"], prof["session_family"]),
        "daily_disclosure": "observed" if seen >= DAILY_MIN_DAYS else "unknown",
        "daily_seen": seen,
        "build_up": "possible" if len(rows) < BUILD_UP_MIN_HISTORY else "no",
        "history_rows": len(rows),
    }
    reasons = []
    if is_mutual(prof["code"]):
        facts["mutual_registration"] = prof["mutual_registration"]
        gate = learning_gate(prof, target.isoformat())
        if gate:
            reasons.append(gate)
    if facts["session_family"] != contract.SESSION_FAMILY:
        reasons.append("session_not_cn")
    if facts["currency"] != "CNY":
        reasons.append("currency_not_cny")
    if facts["daily_disclosure"] != "observed":
        reasons.append("daily_disclosure_unknown")
    if facts["build_up"] != "no":
        reasons.append("possible_build_up")
    return facts, reasons
