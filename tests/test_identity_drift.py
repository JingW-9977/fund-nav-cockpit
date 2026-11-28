"""v1.12.16:读身份期间文件被并发改写(身份漂移)与文件真读不了分开归类。

漂移类(`IdentityDrift`,含 `MoneyBasisChanged`)在后台页面构建里作废重建、不计失败退避；
不可读 / 结构损坏仍是普通异常、照常按失败处理。两类都仍是 RuntimeError,请求线程
「身份读不出即 503」的既有契约不变。"""

import json
from itertools import count

import pytest

from web import dashboard_identity
from web.dashboard_identity import IdentityDrift, MoneyBasisChanged
from web.services import portfolio_returns_service


def test_money_basis_changed_is_identity_drift_and_still_runtime_error():
    assert issubclass(MoneyBasisChanged, IdentityDrift)
    assert issubclass(IdentityDrift, RuntimeError)


def test_fund_codes_changing_during_read_raises_identity_drift(tmp_path, monkeypatch):
    funds_file = tmp_path / "funds.json"
    funds_file.write_text(json.dumps({"funds": [{"code": "000001", "name": "甲", "shares": "0"}]}),
                          encoding="utf-8")
    store = type("Store", (), {"funds_file": funds_file})()
    stamps = count()
    monkeypatch.setattr(dashboard_identity, "file_identity", lambda _path: ("stamp", next(stamps)))
    with pytest.raises(IdentityDrift, match="资金代码读取期间发生变化"):
        dashboard_identity.fund_code_sets(store)


def test_fund_codes_damaged_file_is_not_drift(tmp_path):
    funds_file = tmp_path / "funds.json"
    funds_file.write_text(json.dumps({"funds": "坏结构"}), encoding="utf-8")
    store = type("Store", (), {"funds_file": funds_file})()
    with pytest.raises(ValueError):
        dashboard_identity.fund_code_sets(store)


def test_returns_token_file_that_keeps_changing_raises_identity_drift(tmp_path, monkeypatch):
    path = tmp_path / ".fc_portfolio_history.json"
    path.write_text("{}", encoding="utf-8")
    stamps = count()
    monkeypatch.setattr(portfolio_returns_service, "_stat_identity", lambda _path: ("stamp", next(stamps)))
    with pytest.raises(IdentityDrift, match="收益缓存事实文件持续变化"):
        portfolio_returns_service._memoized_file_token(
            "content", path, portfolio_returns_service._file_content_token_uncached)


def test_returns_token_unreadable_file_is_failure_not_drift(tmp_path):
    with pytest.raises(RuntimeError, match="收益缓存事实文件不可读") as raised:
        portfolio_returns_service._file_content_token_uncached(tmp_path)   # 目录:open 抛 IsADirectoryError
    assert not isinstance(raised.value, IdentityDrift)
