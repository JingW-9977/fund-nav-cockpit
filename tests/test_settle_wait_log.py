"""待结算买卖等目标日净值时的提示：同一笔等待只记一条普通信息，不再每轮刷新记一条警告。

净值日 < 买卖日是正常等待(例如 QDII 晚一两天出净值),此前每轮都 `logger.warning` 一次，把真警报淹掉。
这里钉住：同一笔等待重复结算只记一条 INFO、不记 WARNING;净值日前进后再记一条;买入、卖出两侧一致;
键集合满了清空重来;等待期间在途条目原样保留。
"""
import logging

import pytest

from core.engine import monitor as monitor_mod
from core.engine.monitor import LiveMonitorEngine
from core.money import D


def _act(nav_date):
    return {"date": nav_date, "base_date": "2024-01-12", "base_nav": D("2.0000"), "nav": D("2.1000"), "rate": 5.0}


def _buy_row():
    return {"code": "990101", "name": "虚构买入基金", "shares": D("100"), "cost": D("1.0000"), "total_cost": D("100"),
            "pending_buys": [{"buy_amount": "1000.00", "fee_rate": "0", "buy_date": "2024-01-17"}]}


def _sell_row():
    return {"code": "990102", "name": "虚构卖出基金", "shares": D("70"), "cost": D("1.5000"), "total_cost": D("105"),
            "pending_sells": [{"sell_date": "2024-01-17", "sell_shares": "30", "old_cost": "1.5000",
                               "fee_rate": "0", "is_clear": False}]}


@pytest.fixture(autouse=True)
def fresh_keys():
    monitor_mod._SETTLE_WAIT_LOGGED.clear()
    yield
    monitor_mod._SETTLE_WAIT_LOGGED.clear()


def _wait_records(caplog, text):
    return [r for r in caplog.records if r.name == monitor_mod.logger.name and text in r.getMessage()]


def test_buy_wait_logged_once_as_info(caplog):
    caplog.set_level(logging.DEBUG, logger=monitor_mod.logger.name)
    item = _buy_row()
    engine = LiveMonitorEngine()
    for _ in range(3):
        msgs, _dirty = engine._settle_pending_buys([item], {"990101": {"actual": _act("2024-01-15")}})
        assert msgs == []
    records = _wait_records(caplog, "买入结算跳过")
    assert [r.levelno for r in records] == [logging.INFO]
    assert "nav_date(20240115) < buy_date(20240117)" in records[0].getMessage()
    assert item["pending_buys"][0]["buy_date"] == "2024-01-17"          # 在途原样保留
    assert (item["shares"], item["cost"]) == (D("100"), D("1.0000"))
    engine._settle_pending_buys([item], {"990101": {"actual": _act("2024-01-16")}})
    assert [r.levelno for r in _wait_records(caplog, "买入结算跳过")] == [logging.INFO, logging.INFO]
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING and "结算跳过" in r.getMessage()]


def test_sell_wait_logged_once_as_info(caplog):
    caplog.set_level(logging.DEBUG, logger=monitor_mod.logger.name)
    item = _sell_row()
    engine = LiveMonitorEngine()
    for _ in range(3):
        msgs, _dirty = engine._settle_pending_sells([item], {"990102": {"actual": _act("2024-01-15")}})
        assert msgs == []
    records = _wait_records(caplog, "结算跳过")
    assert [r.levelno for r in records] == [logging.INFO]
    assert "nav_date(20240115) < sell_date(20240117)" in records[0].getMessage()
    assert item["pending_sells"][0]["sell_date"] == "2024-01-17"
    assert item["shares"] == D("70")


def test_key_set_is_bounded(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=monitor_mod.logger.name)
    monkeypatch.setattr(monitor_mod, "_SETTLE_WAIT_LOGGED_LIMIT", 2)
    for nav_date in ("20240110", "20240111", "20240112"):
        monitor_mod._log_settle_wait("buy", "990103", "虚构", nav_date, "20240117")
    assert len(monitor_mod._SETTLE_WAIT_LOGGED) == 1                    # 满了清空重来
    monitor_mod._log_settle_wait("buy", "990103", "虚构", "20240110", "20240117")
    assert len(_wait_records(caplog, "买入结算跳过")) == 4              # 清掉的键再出现时多记一条
