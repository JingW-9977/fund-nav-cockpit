"""离线性能工具不能在参数帮助阶段打开真实审计日志。"""

import subprocess
import sys
from pathlib import Path


def test_help_does_not_import_audit():
    """独立进程核验，避免测试进程已导入 web.audit 掩盖副作用。"""
    root = Path(__file__).resolve().parents[1]
    code = """
import runpy
import sys
sys.argv = ["scripts/benchmark_dashboard_storage.py", "--help"]
try:
    runpy.run_path(sys.argv[0], run_name="__main__")
except SystemExit as exc:
    assert exc.code == 0
assert "web.audit" not in sys.modules
"""
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=root,
        capture_output=True, text=True, check=False, timeout=10,
    )
    assert result.returncode == 0, result.stderr
