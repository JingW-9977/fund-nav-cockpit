"""为数值算法测试构造当前公式的候选证据，版本迁移测试自行声明旧版本。"""
from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from core.valuation.constants import _CANDIDATE_FORMULA_VERSIONS


def candidate_rows(method, rows):
    """只补测试证据缺省的公式身份；显式旧版本和异常输入保持原样。"""
    if method not in _CANDIDATE_FORMULA_VERSIONS or not isinstance(rows, list):
        return rows
    return [
        {"formula_version": _CANDIDATE_FORMULA_VERSIONS[method], **row}
        if isinstance(row, dict) else row for row in rows
    ]


def select_triplet(candidate_rates, candidate_errors, *args, **kwargs):
    """生产择源入口 `ensemble.select_error_driven_details` 的 `(method, rate, correction)` 投影;
    不够资格返回 None。原生产侧同形兼容壳已删除,测试统一经由真实入口。"""
    from core.valuation import ensemble

    selected = ensemble.select_error_driven_details(candidate_rates, candidate_errors, *args, **kwargs)
    if selected is None:
        return None
    return selected.method, selected.rate, selected.correction


def session_timestamp(day):
    """历史估值测试统一取美东当日中午，同时落在香港当日。"""
    return datetime.strptime(day, "%Y%m%d").replace(hour=10, tzinfo=ZoneInfo("America/New_York")).timestamp()


@contextmanager
def fx_at_session(rates, day):
    """给历史场景提供同日汇率与独立源时钟，不绕过生产日期/新鲜度校验。"""
    timestamp = session_timestamp(day)
    snapshot = {pair: {**info, "ts": timestamp} for pair, info in rates.items()}
    with patch("core.valuation.fx_quality.time", SimpleNamespace(time=lambda: timestamp)):
        yield snapshot
