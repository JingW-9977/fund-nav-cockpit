"""锚配置仅接受显式计划，错误参数和数据不会触发写入。"""
import pytest
from scripts import set_fund_anchor as anchors

def test_requires_explicit_plan():
    with pytest.raises(SystemExit) as error:
        anchors.main([])
    assert error.value.code == 2

def test_missing_plan_is_rejected_without_writes(tmp_path):
    assert anchors.main(["--plan-file", str(tmp_path / "missing.json")]) == 1
    assert list(tmp_path.iterdir()) == []

@pytest.mark.parametrize("value", [None, 42, "", "bad.symbol"])
def test_invalid_anchor(value):
    assert not anchors._valid_anchor(value)
