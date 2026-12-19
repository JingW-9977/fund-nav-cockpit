"""互认业绩比较基准真源。管理员核过份额文件后逐只登记，独立于估值参照。

一只份额一条带版本的原子记录；撤销仍保留版本，防止旧表单在撤销后重建。
接口通过中证官方衍生关系确认人民币全收益指数。基准生效日前不作比较。
"""
from __future__ import annotations

import json
import re
import uuid

from core import benchmark_catalog, config, hk_mutual


class BenchmarkChanged(ValueError):
    """提交的版本或香港份额身份已经变化。"""


def _path(code):
    if not hk_mutual.is_mutual(code) or code != code.strip():
        raise ValueError("互认代码非法")
    return config.DATA_DIR / "hk_mutual" / f"{code}.benchmark.json"


def _checked(raw, code):
    if (not isinstance(raw, dict) or raw.get("schema") != "mutual_benchmark_v1"
            or raw.get("code") != code or not isinstance(raw.get("hk_code"), str)
            or not re.fullmatch("[0-9]{10}", raw["hk_code"])
            or not isinstance(raw.get("revision"), str) or not re.fullmatch("[a-f0-9]{32}", raw["revision"])):
        raise ValueError("互认基准记录损坏")
    price = raw.get("price_anchor")
    total = raw.get("total_code")
    since = raw.get("effective_from")
    if not (price == total == since == ""):
        if (not benchmark_catalog.csi_price_code_from_qt(price)
                or not benchmark_catalog.is_valid_csi_index_code(total)):
            raise ValueError("互认全收益指数身份无效")
        hk_mutual._day(since)
    return {key: raw[key] for key in ("hk_code", "price_anchor", "total_code", "effective_from", "revision")}


def read(code):
    try:
        raw = json.loads(_path(code).read_bytes())
    except FileNotFoundError:
        return {"hk_code": "", "price_anchor": "", "total_code": "", "effective_from": "", "revision": ""}
    return _checked(raw, code)


def save(code, hk_code, *, price_anchor, total_code, effective_from, expected):
    path = _path(code)
    with config.state_file_lock(path):
        old = read(code)
        if (expected != old["revision"] or (old["total_code"] and old["hk_code"] != hk_code)
                or (not total_code and not old["total_code"])):
            raise BenchmarkChanged("业绩基准或香港份额已变化，请重新核对")
        data = {"schema": "mutual_benchmark_v1", "code": code, "hk_code": hk_code,
                "price_anchor": price_anchor, "total_code": total_code,
                "effective_from": effective_from, "revision": uuid.uuid4().hex}
        checked = _checked(data, code)
        config.save_json_file(path, data, mode=0o600)
        if read(code) != checked:
            raise OSError("互认基准写入后核对不符")
        return checked


def resolve(code, fetcher):
    """返回 (独立登记是否存在, 可用于比较的全收益身份)。失核时不套用估值参照。"""
    current = read(code)
    if not current["total_code"]:
        return False, None
    profile = hk_mutual.local_profile(code)
    if not profile or profile["hk_code"] != current["hk_code"]:
        return True, None
    index = fetcher.resolve_csi_total_return_index(current["price_anchor"])
    if not index or index["code"] != current["total_code"]:
        return True, None
    return True, {**index, "effective_from": current["effective_from"]}
