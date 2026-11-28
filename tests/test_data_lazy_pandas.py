"""普通抓数进程延迟加载 pandas，两条历史接口仍返回原有的数据表。"""
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

from core.data import DataFetcher


def test_import_data_without_pandas(tmp_path):
    # 使用临时源码副本，首次导入只会在临时目录查找配置并创建数据目录。
    source = Path(__file__).resolve().parents[1] / "core"
    shutil.copytree(source, tmp_path / "core", ignore=shutil.ignore_patterns("__pycache__"))
    result = subprocess.run(
        [sys.executable, "-B", "-c", "import sys, core.data; assert 'pandas' not in sys.modules"],
        cwd=tmp_path, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr


def test_historical_nav_dataframe(monkeypatch):
    fetcher = DataFetcher()
    monkeypatch.setattr(fetcher, "get_nav_full", lambda *a, **kw: [{"FSRQ": "2026-11-02", "JZZZL": "1.25"}])
    result = fetcher.get_nav("000001")

    import pandas as pd
    expected = pd.DataFrame({"date": [pd.Timestamp("2026-11-02")], "fund_ret": [1.25]})
    pd.testing.assert_frame_equal(result, expected)
    monkeypatch.setattr(fetcher, "get_nav_full", lambda *a, **kw: [])
    pd.testing.assert_frame_equal(fetcher.get_nav("000001"), pd.DataFrame())


def test_historical_index_dataframe(monkeypatch):
    fetcher = DataFetcher()
    response = Mock()
    response.json.return_value = {"data": {"sh000300": {"day": [
        ["2026-11-02", "100", "100"], ["2026-11-03", "100", "101"],
    ]}}}
    get = Mock(return_value=response)
    monkeypatch.setattr(fetcher.session, "get", get)
    result = fetcher.get_index_kline("sh000300", "20261102", "20261103")

    import pandas as pd
    expected = pd.DataFrame({"date": [pd.Timestamp("2026-11-03")], "close": [101.0], "change_pct": [1.0]})
    pd.testing.assert_frame_equal(result, expected)
    assert fetcher.get_index_kline("sh000300", "20261102", "20261103") is result
    get.assert_called_once()
