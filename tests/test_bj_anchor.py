"""v1.13.6 放行 `bj` 前缀境内锚(北证50 `bj899050`)。

锁住:判据放行与形状拒绝、手动锚冷启动 / 换锚(文案「北证50拟合」)、报价池与热流需求收下 bj、
qt 批次解析 bj 行、市场家族归 cn(北交所与沪深同 A 股日历、同 9:30–15:00 交易时段)。
上游样本一律夹具(测试进程禁外网);bj 行取自 2026-11-02 腾讯 qt 实测,见 `tests/test_iopv_parse.py`。
"""
from types import SimpleNamespace

import pytest

from core import anchor_overrides, config
from core.data import DataFetcher
from core.engine import quote_stream as qs
from core.engine.monitor import LiveMonitorEngine
from core.valuation import evidence_ledger, regions
from tests.test_iopv_parse import LINES
from web.services import fund_service

BSE50 = "bj899050"
BSE50_FUND = {"code": "017513", "name": "广发北证50成份指数C"}


def _eng():
    return LiveMonitorEngine()


@pytest.fixture
def override_table(monkeypatch):
    """显式手动锚注入通道 = 全局 anchor_overrides 表(monkeypatch 成内存表);自动解析缓存置空。"""
    table = {}
    monkeypatch.setattr(anchor_overrides, "load_overrides", lambda: table)
    monkeypatch.setattr("core.engine.monitor.peek_all_resolved", lambda: {})
    return table


def test_bj_code_is_domestic_and_valid_anchor():
    assert config.is_domestic_qt(BSE50)
    assert config.is_valid_anchor(BSE50)
    assert _eng()._is_valid_anchor(BSE50)
    assert fund_service._valid_anchor(BSE50)      # 详情页手动改锚写入口(admin)同一真源


@pytest.mark.parametrize("bad", ["bj899050\n", "bj12345", "BJ899050", "bj8990500", " bj899050", 899050])
def test_malformed_bj_codes_still_rejected(bad):
    assert not config.is_valid_anchor(bad)
    assert not _eng()._is_valid_anchor(bad)
    assert not fund_service._valid_anchor(bad)


def test_manual_override_cold_start_uses_bse50_desc(override_table):
    override_table["017513"] = {"anchor": BSE50}
    cache = {}
    _eng()._init_strategies([dict(BSE50_FUND)], cache)
    strat = cache["017513"]["strategy"]
    assert strat["anchor"] == BSE50
    assert strat["algo_id"] == "INDEX"
    assert strat["anchor_source"] == "manual"
    assert strat["desc"] == "北证50拟合"


def test_manual_override_replaces_default_anchor_and_clears_samples(override_table):
    """计划文件真实路径:默认锚 BASIC/sh000300/default → 手动 bj899050,换锚清旧锚样本前向重攒。"""
    cache = {"017513": {
        "strategy": {"algo_id": "BASIC", "anchor": "sh000300", "desc": "沪深300拟合", "anchor_source": "default"},
        "strategy_ts": 1.0,
        "error_history": [{"date": "2026-10-30", "diff": 0.5}],
        "candidate_errors": {"fit": [{"date": "2026-10-30", "diff": 0.5}]},
    }}
    override_table["017513"] = {"anchor": BSE50, "desc": "北证50拟合"}
    _eng()._init_strategies([dict(BSE50_FUND)], cache)
    entry = cache["017513"]
    assert entry["strategy"]["anchor"] == BSE50
    assert entry["strategy"]["anchor_source"] == "manual"
    assert entry["strategy"]["desc"] == "北证50拟合"
    assert entry["strategy_ts"] != 1.0
    assert "error_history" not in entry and "candidate_errors" not in entry


def test_bj_anchor_enters_quote_pool(monkeypatch):
    monkeypatch.setattr("core.engine.monitor.peek_all_shadow_candidates", lambda applied=None: {})
    cache = {"017513": {"strategy": {"algo_id": "INDEX", "anchor": BSE50, "desc": "北证50拟合"}}}
    assert BSE50 in _eng()._collect_needed_qt_codes([dict(BSE50_FUND)], cache)


def test_quote_stream_registers_bj_demand():
    stream = qs.QuoteStream(period_seconds=3600.0)
    try:
        stream.register_demand({BSE50, "bj12345"}, set())
        assert BSE50 in stream._demand_qt
        assert "bj12345" not in stream._demand_qt
    finally:
        stream.stop(timeout=2.0)


def test_price_batch_parses_bj_row():
    """请求路径与热流共用 `_request_price_batch` → `_parse_price_line`,bj 行不按前缀过滤。"""
    seen = []

    class _Session:
        def get(self, url, timeout=None):
            seen.append(url)
            return SimpleNamespace(text=LINES[BSE50] + "\n")

    result, ok = DataFetcher()._request_price_batch([BSE50], session=_Session())
    assert ok is True
    assert seen == ["https://qt.gtimg.cn/q=bj899050"]
    assert result == {BSE50: {"price": 900.0, "change_pct": 1.0, "date": "20260112",
                              "time": "1500", "volume": 100.0}}


def test_bj_anchor_is_cn_family_not_overseas():
    strategy = {"algo_id": "INDEX", "anchor": BSE50, "desc": "北证50拟合"}
    assert LiveMonitorEngine._replay_session_family(BSE50) == "cn"
    contract = evidence_ledger.target_market_contract(strategy=strategy, fund_labels=(BSE50_FUND["name"],))
    assert (contract["session_family"], contract["bucket"]) == ("cn", "domestic")
    assert regions.detect_overseas(dict(BSE50_FUND), strategy) is False
    assert regions.is_overnight_target(BSE50_FUND["name"], BSE50, BSE50_FUND["code"]) is False
    assert regions.classify_market_group(BSE50_FUND["name"]) == "A股"
