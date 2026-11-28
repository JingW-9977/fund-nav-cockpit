"""正式启动与部署前的存储布局守门回归。"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from core import config, quant_cache_store
from core.valuation import evidence_ledger, ledger_v3
from web import main


@pytest.fixture
def storage_paths(tmp_path, monkeypatch):
    cache_file = tmp_path / "quant_engine_cache.json"
    ledger_file = tmp_path / "valuation_replay_ledger.json"
    monkeypatch.setattr(config, "CACHE_FILE", cache_file)
    return cache_file, ledger_file


def _make_quant_v6(cache_file):
    root = quant_cache_store.directory(cache_file)
    (root / "entries").mkdir(parents=True)
    config.save_json_file(root / "_manifest.json", {
        "layout": 6, "entry_schema": config.CACHE_VERSION, "tombstones": {},
    })


def test_empty_install_initializes_both_layouts(storage_paths):
    cache_file, ledger_file = storage_paths
    main._ensure_storage_layouts()
    manifest = quant_cache_store.read_manifest(cache_file, config.CACHE_VERSION)
    assert manifest["layout"] == 6
    assert (quant_cache_store.directory(cache_file) / "entries").is_dir()
    assert ledger_v3.read_store(ledger_v3.directory(ledger_file)) == {
        "_schema_version": evidence_ledger.SCHEMA_VERSION, "funds": {},
    }
    main._ensure_storage_layouts()


def test_old_layout_refuses_before_initializing_other_empty_layout(storage_paths):
    cache_file, ledger_file = storage_paths
    ledger_file.write_text('{"_schema_version":2,"funds":{}}', encoding="utf-8")
    with pytest.raises(RuntimeError, match="旧证据账本"):
        main._ensure_storage_layouts()
    assert not quant_cache_store.directory(cache_file).exists()
    assert not ledger_v3.directory(ledger_file).exists()

    ledger_file.unlink()
    cache_file.write_text('{"_version":"5.1","_entry_versions":{}}', encoding="utf-8")
    with pytest.raises(RuntimeError, match="旧估值缓存"):
        main._ensure_storage_layouts()
    assert not ledger_v3.directory(ledger_file).exists()


@pytest.mark.parametrize("damage", ("cache_manifest", "cache_entries", "ledger_meta", "ledger_funds"))
def test_corrupt_existing_directory_refuses_start(storage_paths, damage):
    cache_file, ledger_file = storage_paths
    _make_quant_v6(cache_file)
    ledger_v3.initialize(ledger_v3.directory(ledger_file))
    if damage == "cache_manifest":
        (quant_cache_store.directory(cache_file) / "_manifest.json").write_text("{bad", encoding="utf-8")
    elif damage == "cache_entries":
        (quant_cache_store.directory(cache_file) / "entries").rmdir()
    elif damage == "ledger_meta":
        (ledger_v3.directory(ledger_file) / "_meta.json").write_text("{bad", encoding="utf-8")
    else:
        (ledger_v3.directory(ledger_file) / "funds").rmdir()
    with pytest.raises((RuntimeError, ValueError, evidence_ledger.LedgerError)):
        main._ensure_storage_layouts()


def test_migrated_layouts_pass_without_rewriting(storage_paths):
    cache_file, ledger_file = storage_paths
    _make_quant_v6(cache_file)
    ledger_v3.initialize(ledger_v3.directory(ledger_file))
    cache_manifest = quant_cache_store.manifest_path(cache_file)
    ledger_meta = ledger_v3.directory(ledger_file) / "_meta.json"
    before = cache_manifest.read_bytes(), ledger_meta.read_bytes()
    main._ensure_storage_layouts()
    assert before == (cache_manifest.read_bytes(), ledger_meta.read_bytes())


def _remote_guard_script(target: Path) -> str:
    source = Path("scripts/deploy.sh").read_text(encoding="utf-8")
    dollar, newline, slash = chr(36), chr(10), chr(92)
    prefix = '  if ! ssh "' + dollar + 'FC_DEPLOY_HOST" "' + newline
    start = source.index(prefix, source.index("# ③s")) + len(prefix)
    end = source.index(newline + '"; then', start)
    script = source[start:end].replace("root='" + dollar + "FC_DEPLOY_DIR'",
                                       f"root='{target}'")
    return script.replace(slash + '"', '"').replace(slash + dollar, dollar)


def test_deploy_readonly_guard_rejects_old_layout_before_staging(tmp_path):
    target = tmp_path / "remote"
    data = target / "data"
    data.mkdir(parents=True)
    old = data / "valuation_replay_ledger.json"
    old.write_text('{"_schema_version":2,"funds":{}}', encoding="utf-8")
    result = subprocess.run(["bash", "-c", _remote_guard_script(target)],
                            capture_output=True, text=True, check=False)
    assert result.returncode == 3
    assert old.exists()
    assert not (target / "frontend").exists()


def test_deploy_readonly_guard_accepts_empty_and_migrated_layouts(tmp_path):
    target = tmp_path / "remote"
    assert subprocess.run(["bash", "-c", _remote_guard_script(target)], check=False).returncode == 0
    data = target / "data"
    (data / "quant_cache" / "entries").mkdir(parents=True)
    (data / "quant_cache" / "_manifest.json").write_text("{}", encoding="utf-8")
    (data / "valuation_ledger" / "funds").mkdir(parents=True)
    (data / "valuation_ledger" / "_meta.json").write_text("{}", encoding="utf-8")
    assert subprocess.run(["bash", "-c", _remote_guard_script(target)], check=False).returncode == 0


def test_lifespan_rejects_storage_before_other_startup(monkeypatch):
    import asyncio

    calls = []

    def reject_storage():
        calls.append("storage")
        raise RuntimeError("legacy storage")

    monkeypatch.setattr(main, "_ensure_storage_layouts", reject_storage)
    monkeypatch.setattr(main, "ensure_multi_user_layout", lambda: calls.append("users"))
    monkeypatch.setattr(main.quote_stream, "start", lambda: calls.append("quotes"))
    monkeypatch.setattr(main.storage_maintenance, "start", lambda: calls.append("maintenance"))

    async def enter():
        async with main._lifespan(main.app):
            pass

    with pytest.raises(RuntimeError, match="legacy storage"):
        asyncio.run(enter())
    assert calls == ["storage"]


def test_deploy_readonly_guard_rejects_legacy_cache_and_incomplete_directory(tmp_path):
    target = tmp_path / "remote"
    data = target / "data"
    data.mkdir(parents=True)
    cache = data / "quant_engine_cache.json"
    cache.write_text("{}", encoding="utf-8")
    assert subprocess.run(["bash", "-c", _remote_guard_script(target)],
                          check=False, capture_output=True).returncode == 3
    cache.unlink()
    (data / "valuation_ledger").mkdir()
    assert subprocess.run(["bash", "-c", _remote_guard_script(target)],
                          check=False, capture_output=True).returncode == 3


def test_startup_ledger_path_follows_runtime_cache_path(storage_paths, tmp_path, monkeypatch):
    cache_file, ledger_file = storage_paths
    unrelated = tmp_path / "other" / "valuation_replay_ledger.json"
    unrelated.parent.mkdir()
    unrelated.write_text("sentinel", encoding="utf-8")
    monkeypatch.setattr(evidence_ledger, "DEFAULT_PATH", unrelated)
    main._ensure_storage_layouts()
    assert ledger_v3.directory(ledger_file).is_dir()
    assert unrelated.read_text(encoding="utf-8") == "sentinel"
    assert not ledger_v3.directory(unrelated).exists()


def test_startup_refuses_interrupted_rollback_as_empty_install(storage_paths):
    cache_file, ledger_file = storage_paths
    marker = ledger_v3.rollback_state_path(ledger_file)
    marker.write_text("{}", encoding="utf-8")
    with pytest.raises(RuntimeError, match="回滚未完成"):
        main._ensure_storage_layouts()
    assert not quant_cache_store.directory(cache_file).exists()
    assert not ledger_v3.directory(ledger_file).exists()


def test_deploy_guard_refuses_interrupted_rollback(tmp_path):
    target = tmp_path / "remote"
    data = target / "data"
    data.mkdir(parents=True)
    (data / "valuation_ledger.rollback-state.json").write_text("{}", encoding="utf-8")
    result = subprocess.run(["bash", "-c", _remote_guard_script(target)],
                            capture_output=True, text=True, check=False)
    assert result.returncode == 3
    assert "回滚未完成" in result.stderr


@pytest.mark.parametrize("marker_name", ("quant_cache.migrating", "quant_cache.rollbacking"))
def test_deploy_guard_refuses_quant_layout_transition(tmp_path, marker_name):
    target = tmp_path / "remote"
    data = target / "data"
    data.mkdir(parents=True)
    marker = data / marker_name
    marker.write_text("{}", encoding="utf-8")
    result = subprocess.run(["bash", "-c", _remote_guard_script(target)],
                            capture_output=True, text=True, check=False)
    assert result.returncode == 3
    assert marker.read_text(encoding="utf-8") == "{}"
    assert not (target / "frontend").exists()


@pytest.mark.parametrize("damage", ("partition", "current", "extra_file"))
def test_sidecar_fund_damage_does_not_block_startup_or_get_overwritten(storage_paths, damage):
    """旁路证据损坏不拖垮主服务，但损坏内容仍拒绝覆盖。"""
    import json
    from tests.test_ledger_v3 import _observation

    cache_file, ledger_file = storage_paths
    main._ensure_storage_layouts()
    root = ledger_v3.directory(ledger_file)
    row = _observation()
    evidence_ledger.flush_observations([("017730", row)], {}, path=ledger_file)
    fund = ledger_v3.fund_directory(root, "017730")
    pointer = fund / "CURRENT"
    if damage == "partition":
        current = json.loads(pointer.read_bytes())
        damaged = fund / "generations" / current["generation"] / "pending.json"
    elif damage == "current":
        damaged = pointer
    else:
        damaged = root / "funds" / "unexpected.txt"
    damaged.write_bytes(b"broken sidecar")
    before = damaged.read_bytes(), pointer.read_bytes()
    main._ensure_storage_layouts()
    with pytest.raises(evidence_ledger.LedgerError):
        evidence_ledger.read_store(ledger_file)
    if damage != "extra_file":
        with pytest.raises(evidence_ledger.LedgerError):
            evidence_ledger.flush_observations(
                [("017730", _observation(date="2026-08-04"))], {}, path=ledger_file,
            )
    assert (damaged.read_bytes(), pointer.read_bytes()) == before


@pytest.mark.parametrize("layout", ("quant", "ledger"))
def test_empty_install_recovers_initialization_exception(storage_paths, monkeypatch, layout):
    """发布目录前失败不会留下半个正式布局，下次启动可直接恢复。"""
    cache_file, ledger_file = storage_paths
    if layout == "quant":
        original = config.save_json_file
        def fail_manifest(path, value, **kwargs):
            if Path(path).name == "_manifest.json":
                raise OSError("initialization interrupted")
            return original(path, value, **kwargs)
        monkeypatch.setattr(config, "save_json_file", fail_manifest)
    else:
        original = ledger_v3._write_atomic
        def fail_meta(path, payload):
            if Path(path).name == "_meta.json":
                raise OSError("initialization interrupted")
            return original(path, payload)
        monkeypatch.setattr(ledger_v3, "_write_atomic", fail_meta)
    with pytest.raises(OSError, match="initialization interrupted"):
        main._ensure_storage_layouts()
    failed_root = (quant_cache_store.directory(cache_file) if layout == "quant"
                   else ledger_v3.directory(ledger_file))
    assert not failed_root.exists()
    assert not list(cache_file.parent.glob(".*.init-*"))
    if layout == "quant":
        monkeypatch.setattr(config, "save_json_file", original)
    else:
        monkeypatch.setattr(ledger_v3, "_write_atomic", original)
    main._ensure_storage_layouts()
    assert quant_cache_store.read_manifest(cache_file, config.CACHE_VERSION)["layout"] == 6
    assert ledger_v3.read_store(ledger_v3.directory(ledger_file))["funds"] == {}
