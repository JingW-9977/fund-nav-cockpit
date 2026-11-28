"""v1.15.3(v1.14.1 遗留尾巴):上传备份里超长 JSON 整数 → 400,不落通用 500、不动盘。"""
import pytest
from fastapi import HTTPException

from web.services import ops_service


def test_oversized_integer_backup_is_400():
    payload = b'{"_schema_version": "1.1", "funds": [{"code": "000001", "shares": ' + b"1" * 5000 + b"}]}"
    with pytest.raises(HTTPException) as ei:
        ops_service._parse_backup_payload_or_400("funds.json", payload)
    assert ei.value.status_code == 400
    assert "无法解析的数值" in ei.value.detail


def test_invalid_json_still_400():
    with pytest.raises(HTTPException) as ei:
        ops_service._parse_backup_payload_or_400("funds.json", b"{not json")
    assert ei.value.status_code == 400 and "不是合法 JSON" in ei.value.detail
