"""正式分类的结果文件(v1.15.2,统一估值系统分支三;合同第 6 节)。

``data/valuation_profile.json`` 由 ``scripts/valuation_profile.py`` 单写、原子替换;冠军管理与每周报告只读。

    {"schema": 1, "updated_at": "2026-12-20T00:10:00Z", "rules": "profile_rules_v1",
     "funds": {"110020": {"name": "…", "facts": {…}, "fetched_at": "…", "allocation_fetched_at": "…",
                          "classified_on": "2026-12-20",
                          "result": {"decision": "tracking", "step": 5, "reasons": [], "dims": {…},
                                     "rules": "profile_rules_v1"}}}}

读不懂 = 没有分类:所有基金都当作「待核」,冠军管理不晋升任何候选(宁可不换,也不按猜的类型换)。
"""
from __future__ import annotations

import json
from pathlib import Path

from core.config import DATA_DIR, save_json_file
from core.valuation import profile

PROFILE_FILE = Path(DATA_DIR) / "valuation_profile.json"
SCHEMA = 1
_MAX_BYTES = 16 * 1024 * 1024
_TOP_KEYS = frozenset({"schema", "updated_at", "rules", "funds"})
_FUND_KEYS = frozenset({"name", "facts", "fetched_at", "allocation_fetched_at", "classified_on", "result"})
# 可有可无的键:产品档案(法定全称、管理人、跟踪标的)与披露持仓的取数时间
_OPTIONAL_FUND_KEYS = frozenset({"detail_fetched_at", "holdings_fetched_at"})


class ProfileFormatError(ValueError):
    """分类结果文件结构不对。"""


class ProfileUnreadableError(ProfileFormatError):
    """文件在、这一次读不出来(I/O 错误)——不是内容坏了。

    是 ``ProfileFormatError`` 的子类:只关心「拿不到分类」的调用方不用改;按文件身份缓存结果的调用方
    (``market_facts``)要把它和「内容读不懂」分开,前者不能缓存。
    """


def parse(payload) -> dict:
    """严格校验 → ``funds`` 映射。"""
    if not isinstance(payload, dict) or set(payload) != _TOP_KEYS:
        raise ProfileFormatError("top-level keys do not match the schema")
    if payload["schema"] != SCHEMA or isinstance(payload["schema"], bool):
        raise ProfileFormatError("unknown schema")
    if not isinstance(payload["updated_at"], str) or not isinstance(payload["rules"], str):
        raise ProfileFormatError("bad header")
    funds = payload["funds"]
    if not isinstance(funds, dict):
        raise ProfileFormatError("funds must be an object")
    for code, row in funds.items():
        if not isinstance(code, str) or not isinstance(row, dict) \
                or not _FUND_KEYS <= set(row) <= _FUND_KEYS | _OPTIONAL_FUND_KEYS:
            raise ProfileFormatError(f"{code}: keys do not match the schema")
        result = row["result"]
        if not isinstance(result, dict) or result.get("decision") not in profile.DECISIONS:
            raise ProfileFormatError(f"{code}: unknown decision")
        if not isinstance(row["facts"], dict) or not isinstance(result.get("dims"), dict):
            raise ProfileFormatError(f"{code}: facts and dims must be objects")
        for key in ("name", "fetched_at", "allocation_fetched_at", "classified_on", *sorted(
                _OPTIONAL_FUND_KEYS & set(row))):
            if not isinstance(row[key], str):
                raise ProfileFormatError(f"{code}: {key} must be a string")
    return funds


def empty_payload() -> dict:
    return {"schema": SCHEMA, "updated_at": "", "rules": profile.RULES_VERSION, "funds": {}}


def read_payload(path: Path | None = None, *, missing_ok: bool = True) -> dict:
    """读出并校验；默认允许文件不存在，返回空白。结构不对抛 ``ProfileFormatError``。"""
    target = Path(path) if path is not None else PROFILE_FILE
    try:
        raw = target.read_bytes()
    except FileNotFoundError:
        if not missing_ok:
            raise
        return empty_payload()
    except OSError as exc:
        # 路径是个目录、没有权限、磁盘出错……对读的人来说都是「拿不到分类」,与读不懂同样处理;
        # 用子类标出「文件在、这一次读不出来」,按文件身份缓存结果的调用方据此不缓存、下次重读。
        raise ProfileUnreadableError(f"profile file is unreadable: {type(exc).__name__}") from exc
    if len(raw) > _MAX_BYTES:
        raise ProfileFormatError("profile file is too large")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ProfileFormatError("profile file is not valid JSON") from exc
    parse(payload)
    return payload


def allowed_families(path: Path | None = None) -> dict:
    """``{代码: 冠军管理里允许晋升的候选类别}``;不估、待核、净值恒定型是空串。

    只认按当前判定规则版本分出来的结果:规则升了版本而文件还没重分的,当作待核。读不懂抛 ``ProfileFormatError``。
    """
    return _allowed_families(read_payload(path))


def _allowed_families(payload: dict) -> dict:
    out = {}
    for code, row in payload["funds"].items():
        result = row["result"]
        current = result.get("rules") == profile.RULES_VERSION
        out[code] = profile.allowed_family(result) if current else ""
    return out


def build_up_floors(path: Path | None = None) -> dict:
    """``{代码: 建仓期结束后的第一天}``;募集结束日不可用的基金不在里面。读不懂、读不出抛 ``ProfileFormatError``。"""
    return _build_up_floors(read_payload(path))


def promotion_inputs(path: Path) -> tuple[dict, dict, set[str]]:
    """从同一份正式分类提取类别、建仓期下限和海外跟踪型名单。"""
    payload = read_payload(path, missing_ok=False)
    tracking = {code for code, row in payload["funds"].items() if profile.is_overseas_tracking(row["result"])}
    return _allowed_families(payload), _build_up_floors(payload), tracking


def _build_up_floors(payload: dict) -> dict:
    out = {}
    for code, row in payload["funds"].items():
        floor = profile.build_up_floor(row["facts"])
        if floor:
            out[code] = floor
    return out


def share_groups(path: Path | None = None) -> dict:
    """同一组合的各份额:``{钥匙: [代码, …]}``,只列两只以上的组。读不懂、读不出抛 ``ProfileFormatError``。

    关系来自正式产品资料(管理人 + 法定全称,``profile.share_key``);资料没取到的基金不归进任何一组。
    """
    groups = {}
    for code, row in read_payload(path)["funds"].items():
        key = profile.share_key(row["facts"])
        if key:
            groups.setdefault(key, []).append(code)
    return {key: sorted(codes) for key, codes in sorted(groups.items()) if len(codes) > 1}


def portfolio_of(path: Path | None = None) -> dict:
    """``{代码: 这一组里代码最小的那只}``,只含归了组的基金。统计按「组合 + 日期」去重时用。"""
    return {code: codes[0] for codes in share_groups(path).values() for code in codes}


def write_payload(payload: dict, path: Path | None = None) -> None:
    parse(payload)
    target = Path(path) if path is not None else PROFILE_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    save_json_file(target, payload, mode=0o600)
