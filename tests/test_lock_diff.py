"""scripts/lock_diff.py:部署前比对 venv 与 requirements.lock,差异默认阻断(退出码 3)。"""
from pathlib import Path

from scripts import lock_diff

ROOT = Path(__file__).resolve().parents[1]


def test_parse_lock_reads_pins_and_normalises_names(tmp_path):
    lock = tmp_path / "requirements.lock"
    lock.write_text(
        "# header\n"
        "Chinese_Calendar==1.11.0 \\\n"
        "    --hash=sha256:abc\n"
        "pandas==3.0.6 \\\n"
        "    --hash=sha256:def\n"
        "    # via -r requirements.txt\n"
        "uvicorn[standard]==0.34.0 ; python_version >= '3.10' \\\n"
        "    --hash=sha256:ghi\n",
        encoding="utf-8",
    )
    assert lock_diff.parse_lock(lock) == {
        "chinese-calendar": "1.11.0", "pandas": "3.0.6", "uvicorn": "0.34.0",
    }


def test_diff_reports_upgrades_downgrades_and_new_packages():
    pins = {"pandas": "3.0.6", "numpy": "2.5.3", "fastapi": "0.136.3"}
    installed = {"pandas": "2.2.3", "fastapi": "0.136.3"}
    assert lock_diff.diff(pins, installed) == [   # 按包名排序输出
        "  + numpy 2.5.3(新装)",
        "  ~ pandas 2.2.3 → 3.0.6",
    ]
    assert lock_diff.diff({"fastapi": "0.136.3"}, installed) == []


def test_main_exit_codes(tmp_path, monkeypatch, capsys):
    lock = tmp_path / "requirements.lock"
    lock.write_text("fastapi==0.136.3 \\\n    --hash=sha256:x\n", encoding="utf-8")
    monkeypatch.setattr(lock_diff, "installed_versions", lambda: {"fastapi": "0.136.3"})
    assert lock_diff.main([str(lock)]) == 0
    monkeypatch.setattr(lock_diff, "installed_versions", lambda: {"fastapi": "0.141.1"})
    assert lock_diff.main([str(lock)]) == 3
    assert "fastapi 0.141.1 → 0.136.3" in capsys.readouterr().out
    empty = tmp_path / "empty.lock"
    empty.write_text("# nothing\n", encoding="utf-8")
    assert lock_diff.main([str(empty)]) == 2
    assert lock_diff.main([str(tmp_path / "missing.lock")]) == 2


def test_repo_lock_is_parseable():
    pins = lock_diff.parse_lock(ROOT / "requirements.lock")
    assert pins["fastapi"] and pins["chinese-calendar"]
    assert len(pins) >= 40
