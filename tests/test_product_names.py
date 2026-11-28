"""v1.15.3(11-10 审查 P2):产品身份按权威产品名判,不跟某个账户改过的展示名走。"""
import json

import pytest

from core import config
from core.valuation import overnight_identity, product_names


def _write_profile(root, funds):
    payload = {"schema": 1, "updated_at": "2026-11-13T00:00:00Z", "rules": "profile_rules_v1", "funds": {}}
    for code, short in funds.items():
        payload["funds"][code] = {
            "name": short, "facts": {"short_name": short}, "fetched_at": "x", "allocation_fetched_at": "x",
            "classified_on": "2026-11-13",
            "result": {"decision": "tracking", "step": 1, "reasons": [], "dims": {}, "rules": "profile_rules_v1"},
        }
    (root / "valuation_profile.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    return tmp_path


def test_identity_name_prefers_official_short_name(data_dir):
    _write_profile(data_dir, {"999001": "某某纳斯达克100指数(QDII)A"})
    assert product_names.identity_name("999001", "我的定投一号") == "某某纳斯达克100指数(QDII)A"
    assert product_names.identity_name("999002", "我的定投二号") == "我的定投二号"
    # 改名后身份不变:展示名去掉了海外关键字,权威名仍判隔夜
    ident = overnight_identity.classify(product_names.identity_name("999001", "我的定投一号"), None, "999001")
    assert ident == overnight_identity.OVERNIGHT


def test_missing_or_bad_profile_falls_back_to_display_name(data_dir):
    assert product_names.identity_name("999001", "展示名") == "展示名"
    (data_dir / "valuation_profile.json").write_text("{坏的", encoding="utf-8")
    assert product_names.identity_name("999001", "展示名") == "展示名"


def test_cache_follows_file_changes(data_dir):
    _write_profile(data_dir, {"999001": "旧简称"})
    assert product_names.official_name("999001") == "旧简称"
    _write_profile(data_dir, {"999001": "新的官方简称"})
    assert product_names.official_name("999001") == "新的官方简称"


def test_purchase_status_from_profile(data_dir):
    _write_profile(data_dir, {"999001": "某基金"})
    payload = json.loads((data_dir / "valuation_profile.json").read_text(encoding="utf-8"))
    payload["funds"]["999001"]["facts"]["sgzt"] = "暂停申购"
    (data_dir / "valuation_profile.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    assert product_names.purchase_status("999001") == "暂停申购"
    assert product_names.purchase_status("999002") is None
