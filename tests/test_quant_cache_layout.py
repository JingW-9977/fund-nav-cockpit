"""估值缓存 v6 分片与显式迁移回归。"""
import json
from decimal import Decimal
import subprocess
import sys
import time

import pytest

from core import cache_schema, config, quant_cache_store as store


@pytest.fixture
def shard_cache(tmp_path, monkeypatch):
    cache_file = tmp_path / "quant_engine_cache.json"
    monkeypatch.setattr(config, "CACHE_FILE", cache_file)
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    store._memo.clear()
    return cache_file


def test_empty_install_creates_manifest_and_scoped_view(shard_cache):
    assert config.load_cache_view(["a"]) == {"_version": config.CACHE_VERSION,
                                             "_entry_versions": {}}
    config.save_cache({"a": {"value": 1}, "b": {"value": 2}})
    manifest = json.loads(store.manifest_path(shard_cache).read_text())
    assert manifest == {"layout": 6, "entry_schema": "5.1", "tombstones": {}}
    assert set(config.load_cache_view(["a"])) == {"_version", "_entry_versions", "a"}
    assert set(config.load_cache()) == {"_version", "_entry_versions", "a", "b"}


def test_disjoint_cas_and_deleted_tombstone(shard_cache):
    config.save_cache({"a": {"value": 0}, "b": {"value": 0}})
    left = config.load_cache_view(["a"])
    right = config.load_cache_view(["b"])
    stale = config.load_cache_view(["a"])
    left["a"]["value"] = 1
    right["b"]["value"] = 2
    assert config.save_cache(left) == set()
    assert config.save_cache(right) == set()
    stale["a"]["value"] = 3
    assert config.save_cache(stale) == {"a"}
    assert config.prune_cache_entries(["a"]) == {"a"}
    left["a"]["value"] = 4
    assert config.save_cache(left) == {"a"}
    assert left.deleted_conflicts == {"a"}
    assert "a" not in config.load_cache()
    assert config.load_cache()["b"]["value"] == 2


def test_stat_identity_sees_external_replace_without_wait(shard_cache):
    config.save_cache({"a": {"value": 1}})
    assert config.load_cache_view(["a"])["a"]["value"] == 1
    entry = store.entry_path(shard_cache, "a")
    config.save_json_file(entry, {"version": 2, "entry": {"value": 9}})
    assert config.load_cache_view(["a"])["a"]["value"] == 9
    assert config.cache_entry_file_identity("a") == (store.identity(entry), 0)


def test_corrupt_entry_refuses_overwrite_without_backup(shard_cache):
    config.save_cache({"a": {"value": 1}})
    old = config.load_cache_view(["a"])
    store.entry_path(shard_cache, "a").write_text("{bad", encoding="utf-8")
    old["a"]["value"] = 2
    assert config.save_cache(old) is None
    assert old.commit_failed
    assert store.entry_path(shard_cache, "a").read_text() == "{bad"


def test_legacy_preflight_and_explicit_migration_rollback(shard_cache):
    legacy = {"_version": config.CACHE_VERSION,
              "_entry_versions": {"a": 4, "gone": 6},
              "a": {"value": 1}}
    shard_cache.write_text(json.dumps(legacy), encoding="utf-8")
    assert config.load_cache_view(["a"])["a"]["value"] == 1
    with pytest.raises(RuntimeError, match="尚未迁移"):
        config.require_quant_cache_layout_v6()
    script = "scripts/migrate_quant_cache_layout.py"
    dry = subprocess.run([sys.executable, script, "--cache-file", str(shard_cache)],
                         capture_output=True, text=True)
    assert dry.returncode == 0 and "entries=1" in dry.stderr
    assert not store.directory(shard_cache).exists()
    execute = subprocess.run([sys.executable, script, "--cache-file", str(shard_cache),
                              "--execute", "--writers-stopped"], capture_output=True, text=True)
    assert execute.returncode == 0, execute.stderr
    assert not shard_cache.exists()
    assert config.load_cache_view(["a"])["a"]["value"] == 1
    assert config.load_cache_view(["a"]).versions["a"] == 4
    assert config.load_cache_view(["gone"]).versions["gone"] == 6
    rollback = subprocess.run([sys.executable, script, "--cache-file", str(shard_cache),
                               "--rollback", "--writers-stopped"], capture_output=True, text=True)
    assert rollback.returncode == 0, rollback.stderr
    assert json.loads(shard_cache.read_text()) == legacy
    assert list(shard_cache.parent.glob("quant_cache.rollback-*"))


def test_context_scope_preserves_zero_arg_loader_and_current_check(shard_cache):
    config.save_cache({"a": {"value": 1}, "b": {"value": 2}})
    with config.cache_read_scope(["a"]):
        view = config.load_cache()
        readonly = config.load_cache_readonly()
    assert "a" in view and "b" not in view
    assert "a" in readonly and "b" not in readonly
    assert config.view_is_current(view)
    config.save_cache({"b": {"value": 3}})
    assert config.view_is_current(view)
    config.save_cache({"a": {"value": 4}})
    assert not config.view_is_current(view)


def test_offline_backup_is_diagnostic_only_for_corrupt_entry(shard_cache):
    config.save_cache({"a": {"value": 1}, "b": {"value": 2}})
    from scripts.migrate_quant_cache_layout import backup_layout
    backup_layout(shard_cache)
    backup = store.directory(shard_cache).with_name("quant_cache.bak")
    assert json.loads((backup / "entries" / "a.json").read_text())["entry"] == {"value": 1}
    damaged = store.entry_path(shard_cache, "a")
    damaged.write_text("{bad", encoding="utf-8")
    with pytest.raises(ValueError, match="损坏"):
        config.load_cache_view(["a"])
    assert config.load_cache_view(["b"])["b"]["value"] == 2
    assert damaged.read_text() == "{bad"


def test_migration_preserves_zero_version(shard_cache):
    shard_cache.write_text(json.dumps({"_version": config.CACHE_VERSION,
                                       "a": {"value": 1}}), encoding="utf-8")
    result = subprocess.run([sys.executable, "scripts/migrate_quant_cache_layout.py",
                             "--cache-file", str(shard_cache), "--execute", "--writers-stopped"],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    view = config.load_cache_view(["a"])
    assert view["a"]["value"] == 1
    assert view.versions["a"] == 0
    view["a"]["value"] = 2
    assert config.save_cache(view) == set()
    assert config.load_cache_view(["a"]).versions["a"] == 1


def test_migration_rejects_unknown_top_level_metadata(shard_cache):
    shard_cache.write_text(json.dumps({"_version": config.CACHE_VERSION,
                                       "_unknown": {"history": 1},
                                       "a": {"value": 1}}), encoding="utf-8")
    result = subprocess.run([sys.executable, "scripts/migrate_quant_cache_layout.py",
                             "--cache-file", str(shard_cache), "--execute", "--writers-stopped"],
                            capture_output=True, text=True)
    assert result.returncode == 1
    assert shard_cache.exists()
    assert not store.directory(shard_cache).exists()


def test_storage_metadata_scans_only_when_requested(shard_cache):
    config.save_cache({"a": {"value": 1}})
    fast = config.cache_storage_metadata()
    assert fast == {"layout": 6, "bytes": None, "mtime_ns": None}
    scanned = config.cache_storage_metadata(scan_entries=True)
    assert scanned["layout"] == 6
    assert scanned["bytes"] > 0
    assert scanned["mtime_ns"] is not None


def test_online_backup_does_not_override_corrupt_authority(shard_cache):
    config.save_cache({"a": {"value": 1}})
    config.save_cache({"a": {"value": 2}})
    backup = store.directory(shard_cache).with_name("quant_cache.bak") / "entries" / "a.json"
    assert json.loads(backup.read_text()) == {"version": 1, "entry": {"value": 1}}
    stale = config.load_cache_view(["a"])
    damaged = store.entry_path(shard_cache, "a")
    damaged.write_text("{broken", encoding="utf-8")
    with pytest.raises(ValueError, match="损坏"):
        config.load_cache_view(["a"])
    with pytest.raises(ValueError, match="损坏"):
        config.load_cache()
    stale["a"]["value"] = 3
    assert config.save_cache(stale) is None
    assert stale.commit_failed
    with pytest.raises(ValueError, match="损坏"):
        config.prune_cache_entries(["a"])
    assert damaged.read_text() == "{broken"
    assert json.loads(backup.read_text())["version"] == 1


def test_migration_resume_after_directory_switch_fault(shard_cache, monkeypatch):
    from scripts import migrate_quant_cache_layout as migration
    shard_cache.write_text(json.dumps({"_version": config.CACHE_VERSION,
                                       "_entry_versions": {"a": 3},
                                       "a": {"value": 1}}), encoding="utf-8")
    real_replace = migration.os.replace
    tripped = {"value": False}

    def fail_archive(source, target):
        if source == shard_cache and not tripped["value"]:
            tripped["value"] = True
            raise OSError("fault after directory switch")
        return real_replace(source, target)

    monkeypatch.setattr(migration.os, "replace", fail_archive)
    with pytest.raises(OSError):
        migration.migrate(shard_cache)
    assert store.directory(shard_cache).exists()
    assert shard_cache.exists()
    assert (shard_cache.parent / "quant_cache.migrating").exists()
    with pytest.raises(RuntimeError):
        config.load_cache()
    monkeypatch.setattr(migration.os, "replace", real_replace)
    migration.resume(shard_cache)
    assert not shard_cache.exists()
    assert config.read_cache_at(shard_cache)["a"] == {"value": 1}
    assert not (shard_cache.parent / "quant_cache.migrating").exists()


def test_rollback_resume_after_old_file_restore_fault(shard_cache, monkeypatch):
    from scripts import migrate_quant_cache_layout as migration
    shard_cache.write_text(json.dumps({"_version": config.CACHE_VERSION,
                                       "a": {"value": 1}}), encoding="utf-8")
    migration.migrate(shard_cache)
    real_replace = migration.os.replace
    tripped = {"value": False}

    def fail_restore(source, target):
        if str(source).endswith(".migrated") and not tripped["value"]:
            tripped["value"] = True
            raise OSError("fault after directory archive")
        return real_replace(source, target)

    monkeypatch.setattr(migration.os, "replace", fail_restore)
    with pytest.raises(OSError):
        migration.rollback(shard_cache)
    assert (shard_cache.parent / "quant_cache.rollbacking").exists()
    assert list(shard_cache.parent.glob("quant_cache.rollback-*"))
    monkeypatch.setattr(migration.os, "replace", real_replace)
    migration.rollback(shard_cache)
    assert shard_cache.exists()
    assert not (shard_cache.parent / "quant_cache.rollbacking").exists()
    assert json.loads(shard_cache.read_text())["a"] == {"value": 1}


def test_shard_and_backup_permissions(shard_cache):
    import stat
    config.save_cache({"a": {"value": 1}})
    config.save_cache({"a": {"value": 2}})
    root = store.directory(shard_cache)
    backup = root.with_name("quant_cache.bak") / "entries" / "a.json"
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert stat.S_IMODE((root / "entries").stat().st_mode) == 0o700
    assert stat.S_IMODE(store.manifest_path(shard_cache).stat().st_mode) == 0o600
    assert stat.S_IMODE(store.entry_path(shard_cache, "a").stat().st_mode) == 0o600
    assert stat.S_IMODE(backup.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600


def test_compact_entry_round_trip_preserves_decimal(shard_cache):
    from decimal import Decimal
    config.save_cache({"a": {"nav": Decimal("1.2345"), "history": [1, 2, 3]}})
    entry = store.entry_path(shard_cache, "a")
    raw = entry.read_text(encoding="utf-8")
    assert "\n" not in raw
    assert len(raw) < 90
    assert json.loads(raw)["entry"]["nav"] == "1.2345"
    assert config.read_cache_at(shard_cache)["a"]["nav"] == "1.2345"


def test_scoped_metric_uses_only_selected_entry_bytes(shard_cache, monkeypatch):
    from web.services import monitor_service
    config.save_cache({"a": {"value": 1}, "b": {"large": "x" * 1000}})
    measured = []
    monkeypatch.setattr(monitor_service, "record_metric",
                        lambda name, value: measured.append((name, value)))
    with config.cache_read_scope(["a"]):
        monitor_service._record_monitor_cache_size()
    assert measured == [(
        "monitor_cache_scoped_entry_bytes",
        store.entry_path(shard_cache, "a").stat().st_size,
    )]


@pytest.mark.parametrize("tombstones", [
    {"a": True}, {"a": -1}, {"": 2}, {"_version": 2},
])
def test_invalid_manifest_tombstone_fails_closed(shard_cache, tombstones):
    manifest = store.manifest_path(shard_cache)
    manifest.parent.mkdir(mode=0o700)
    manifest.write_text(json.dumps({"layout": 6, "entry_schema": config.CACHE_VERSION,
                                    "tombstones": tombstones}))
    with pytest.raises(ValueError, match="墓碑无效"):
        config.load_cache_view(["a"])


def test_boolean_entry_version_is_corrupt(shard_cache):
    config.save_cache({"a": {"value": 1}})
    entry = store.entry_path(shard_cache, "a")
    entry.write_text(json.dumps({"version": True, "entry": {"value": 2}}))
    with pytest.raises(ValueError, match="损坏"):
        config.read_cache_at(shard_cache, codes=["a"])
    config.save_cache({"a": {"value": 3}})
    assert json.loads(entry.read_text())["version"] is True


def test_full_and_scoped_snapshots_reject_same_version_external_replace(shard_cache):
    config.save_cache({"a": {"value": 1}})
    full = config.load_cache()
    scoped = config.load_cache_view(["a"])
    assert full.file_identities["a"] == scoped.file_identities["a"]
    entry = store.entry_path(shard_cache, "a")
    config._save_quant_json_file(entry, {"version": 1, "entry": {"value": 9}})
    full["a"]["value"] = 2
    scoped["a"]["value"] = 3
    assert config.save_cache(full) == {"a"}
    assert config.save_cache(scoped) == {"a"}
    assert config.save_cache(scoped) == {"a"}
    assert not config.view_is_current(scoped)
    assert config.load_cache_view(["a"])["a"]["value"] == 9


def test_deleted_baseline_conflicts_even_if_version_matches_tombstone(shard_cache):
    config.save_cache({"a": {"value": 1}})
    stale = config.load_cache_view(["a"])
    assert config.prune_cache_entries(["a"]) == {"a"}
    tombstone = store.read_manifest(shard_cache, config.CACHE_VERSION)["tombstones"]["a"]
    stale.versions["a"] = tombstone
    stale.file_identities["a"] = (None, tombstone)
    stale["a"]["value"] = 2
    assert config.save_cache(stale) == {"a"}
    assert stale.deleted_conflicts == {"a"}
    assert "a" not in config.load_cache_view(["a"])


def test_full_snapshot_can_add_truly_new_entry(shard_cache):
    full = config.load_cache()
    assert full.file_identities == {}
    full["a"] = {"value": 1}
    assert config.save_cache(full) == set()
    assert config.load_cache_view(["a"])["a"]["value"] == 1


def test_raw_code_identity_keeps_distinct_cache_and_amounts(shard_cache):
    """脏代码仍是原始身份，不裁剪、不合并官方缓存与金额。"""
    from core.fund_sanitizer import addressable_codes

    codes = ["005827", " 005827 ", "00 0002", "中文", "a/b", "../escape", "_private"]
    funds = [{"code": code, "total_cost": str(100 + index)}
             for index, code in enumerate(codes)]
    assert addressable_codes(funds) == set(codes)
    config.save_cache({code: {"official_cost": row["total_cost"], "value": index}
                       for index, (code, row) in enumerate(zip(codes, funds))})
    full = config.load_cache()
    assert {code: full[code]["official_cost"] for code in codes} == {
        code: row["total_cost"] for code, row in zip(codes, funds)}
    assert config.read_cache_at(shard_cache, codes=codes) == {
        "_version": config.CACHE_VERSION,
        "_entry_versions": full["_entry_versions"],
        **{code: full[code] for code in codes},
    }
    for code in codes:
        scoped = config.load_cache_view([code])
        assert scoped[code] == full[code]
        assert scoped.file_identities[code] == full.file_identities[code]
    assert funds[1]["code"] == " 005827 "
    assert funds[1]["total_cost"] == "101"


def test_special_paths_are_bound_and_cannot_escape(shard_cache):
    """路径只含受控文件名，普通与哈希身份不会撞名。"""
    root = store.directory(shard_cache) / "entries"
    codes = ["a", " a ", "../outside", "/tmp/elsewhere", "_private",
             "中文", "a\\b", "x" * 300]
    paths = [store.entry_path(shard_cache, code) for code in codes]
    assert len(set(paths)) == len(codes)
    assert all(path.parent == root and path.name.endswith(".json") for path in paths)
    assert all(path.resolve().is_relative_to(root.resolve()) for path in paths)
    config.save_cache({code: {"value": index} for index, code in enumerate(codes)})
    special = store.entry_path(shard_cache, "../outside")
    payload = json.loads(special.read_text(encoding="utf-8"))
    assert payload["code"] == "../outside"
    payload["code"] = "other"
    config._save_quant_json_file(special, payload)
    with pytest.raises(ValueError, match="损坏"):
        config.load_cache_view(["../outside"])
    with pytest.raises(ValueError, match="损坏"):
        config.load_cache()


def test_special_code_cas_prune_tombstone_and_backup(shard_cache):
    code = " 005827 "
    config.save_cache({code: {"value": 1}})
    stale = config.load_cache_view([code])
    config.save_cache({code: {"value": 2}})
    backup = store.directory(shard_cache).with_name("quant_cache.bak") / "entries" / store.entry_path(shard_cache, code).name
    assert json.loads(backup.read_text())["code"] == code
    stale[code]["value"] = 3
    assert config.save_cache(stale) == {code}
    fresh = config.load_cache_view([code])
    assert config.prune_cache_entries([code]) == {code}
    assert store.read_manifest(shard_cache, config.CACHE_VERSION)["tombstones"][code] == 3
    fresh[code]["value"] = 4
    assert config.save_cache(fresh) == {code}
    assert fresh.deleted_conflicts == {code}
    assert code not in config.load_cache_view([code])
    assert config.save_cache({code: {"value": 5}}) == set()
    assert config.load_cache_view([code]).versions[code] == 4


def test_migration_preserves_special_code_and_tombstone(shard_cache):
    from scripts import migrate_quant_cache_layout as migration

    code = " 005827 "
    gone = "../gone"
    source = {"_version": config.CACHE_VERSION,
              "_entry_versions": {code: 4, gone: 7},
              code: {"official_cost": "123.45"}}
    shard_cache.write_text(json.dumps(source, ensure_ascii=False), encoding="utf-8")
    assert migration.plan(shard_cache)["entries"] == 1
    migration.migrate(shard_cache)
    view = config.load_cache_view([code, gone])
    assert view[code]["official_cost"] == "123.45"
    assert view.versions == {code: 4, gone: 7}
    assert gone not in view
    migration.backup_layout(shard_cache)
    backup = store.directory(shard_cache).with_name("quant_cache.bak")
    assert (backup / "entries" / store.entry_path(shard_cache, code).name).exists()


def test_legacy_view_retries_after_replace_before_identity(shard_cache, monkeypatch):
    """旧布局内容读完到取身份之间替换时，视图重读并绑定新内容。"""
    old = {"_version": config.CACHE_VERSION, "a": {"value": 1}}
    new = {"_version": config.CACHE_VERSION, "a": {"value": 2}}
    shard_cache.write_text(json.dumps(old), encoding="utf-8")
    original_load = config.load_cache
    calls = 0

    def replaced_once():
        nonlocal calls
        view = original_load()
        calls += 1
        if calls == 1:
            config.save_json_file(shard_cache, new)
        return view

    monkeypatch.setattr(config, "load_cache", replaced_once)
    view = config.load_cache_view(["a"])
    assert calls == 2
    assert view["a"]["value"] == 2
    assert view.file_identities["a"] == (store.identity(shard_cache), None)
    assert config.view_is_current(view)


def test_entry_symlink_cannot_read_or_write_outside_layout(shard_cache, tmp_path):
    config.save_cache({"a": {"value": 1}})
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"version": 9, "entry": {"value": 99}}))
    entry = store.entry_path(shard_cache, "a")
    entry.unlink()
    entry.symlink_to(outside)
    with pytest.raises(ValueError, match="符号链接"):
        config.load_cache_view(["a"])
    with pytest.raises(ValueError, match="损坏"):
        config.load_cache()
    config.save_cache({"a": {"value": 2}})
    assert json.loads(outside.read_text())["entry"]["value"] == 99


def test_special_code_migration_resume_keeps_exact_identity(shard_cache, monkeypatch):
    from scripts import migrate_quant_cache_layout as migration

    code = "00 0002"
    shard_cache.write_text(json.dumps({
        "_version": config.CACHE_VERSION, "_entry_versions": {code: 5},
        code: {"official_cost": "51.25"},
    }), encoding="utf-8")
    original_replace = migration.os.replace
    tripped = False

    def fail_archive(source, target):
        nonlocal tripped
        if source == shard_cache and not tripped:
            tripped = True
            raise OSError("fault after directory switch")
        return original_replace(source, target)

    monkeypatch.setattr(migration.os, "replace", fail_archive)
    with pytest.raises(OSError):
        migration.migrate(shard_cache)
    monkeypatch.setattr(migration.os, "replace", original_replace)
    migration.resume(shard_cache)
    view = config.load_cache_view([code])
    assert view[code]["official_cost"] == "51.25"
    assert view.versions[code] == 5
    assert store.entry_path(shard_cache, code).name.startswith("__code_")


@pytest.mark.parametrize("code", ["_version", "_entry_versions"])
def test_reserved_fund_code_has_empty_cache_identity(shard_cache, code):
    """保留名作为脏 funds code 时不被误当成缓存 entry，也不会打断整轮读。"""
    config.save_cache({"a": {"value": 1}})
    view = config.load_cache_view([code, "a"])
    assert view["a"]["value"] == 1
    assert set(view) == {"_version", "_entry_versions", "a"}
    assert view.file_identities[code] == (None, 0)
    assert config.cache_entry_file_identity(code) == (None, 0)
    assert config.view_is_current(view)
    assert config.load_cache_readonly_view([code]) == {
        "_version": config.CACHE_VERSION, "_entry_versions": {}}


def test_legacy_reserved_code_stays_metadata_not_fund_entry(shard_cache):
    shard_cache.write_text(json.dumps({
        "_version": config.CACHE_VERSION, "_entry_versions": {},
        "a": {"value": 1},
    }), encoding="utf-8")
    view = config.load_cache_view(["_version", "_entry_versions", "a"])
    assert set(view) == {"_version", "_entry_versions", "a"}
    assert view["a"]["value"] == 1
    assert config.view_is_current(view)


def test_unpaired_unicode_surrogate_code_round_trips(shard_cache):
    """JSON 可解码的孤立代理码点也维持原始键，不污染文件名。"""
    code = "\ud800"
    config.save_cache({code: {"value": 7}})
    path = store.entry_path(shard_cache, code)
    assert path.name.startswith("__code_")
    assert json.loads(path.read_text(encoding="utf-8"))["code"] == code
    assert config.load_cache_view([code])[code]["value"] == 7
    assert config.load_cache()[code]["value"] == 7
    assert config.prune_cache_entries([code]) == {code}
    assert store.read_manifest(shard_cache, config.CACHE_VERSION)["tombstones"][code] == 2


def test_online_backup_symlink_refuses_external_write(shard_cache, tmp_path):
    config.save_cache({"a": {"value": 1}})
    outside = tmp_path / "outside"
    outside.mkdir()
    backup_root = store.directory(shard_cache).with_name("quant_cache.bak")
    backup_root.symlink_to(outside, target_is_directory=True)
    config.save_cache({"a": {"value": 2}})
    assert config.load_cache_view(["a"])["a"]["value"] == 1
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize("code", ["a", " 005827 "])
def test_backup_preserves_retained_tombstone_after_recreation(shard_cache, code):
    """删后重建的旧墓碑保留；离线备份应逐项复制合法的新版本。"""
    from scripts import migrate_quant_cache_layout as migration

    assert config.save_cache({code: {"value": 1}}) == set()
    assert config.prune_cache_entries([code]) == {code}
    assert config.save_cache({code: {"value": 2}}) == set()
    manifest = store.read_manifest(shard_cache, config.CACHE_VERSION, mutable=True)
    view = config.load_cache_view([code])
    assert view.versions[code] > manifest["tombstones"][code]
    migration.backup_layout(shard_cache)
    backup = store.directory(shard_cache).with_name("quant_cache.bak")
    assert json.loads((backup / "_manifest.json").read_text()) == manifest
    name = store.entry_path(shard_cache, code).name
    assert (backup / "entries" / name).read_bytes() == store.entry_path(shard_cache, code).read_bytes()
    assert store.read_manifest(shard_cache, config.CACHE_VERSION) == manifest


def test_backup_rejects_manifest_drift_without_rotating_previous(shard_cache, monkeypatch):
    """拷贝后的 manifest 损坏不能覆盖现有备份，且清理本轮 staging。"""
    from scripts import migrate_quant_cache_layout as migration

    config.save_cache({"a": {"value": 1}})
    migration.backup_layout(shard_cache)
    backup = store.directory(shard_cache).with_name("quant_cache.bak")
    prior = {str(item.relative_to(backup)): item.read_bytes()
             for item in backup.rglob("*") if item.is_file()}
    monkeypatch.setattr(config, "_CACHE_BACKUP_ROTATE_SECONDS", 0)
    original_copy = migration.shutil.copytree

    def corrupt_copy(source, target, *args, **kwargs):
        result = original_copy(source, target, *args, **kwargs)
        if source != store.directory(shard_cache):
            return result
        copied_manifest = target / "_manifest.json"
        payload = json.loads(copied_manifest.read_text())
        payload["tombstones"]["gone"] = 7
        copied_manifest.write_text(json.dumps(payload))
        return result

    monkeypatch.setattr(migration.shutil, "copytree", corrupt_copy)
    with pytest.raises(ValueError, match="manifest 对账失败"):
        migration.backup_layout(shard_cache)
    assert {str(item.relative_to(backup)): item.read_bytes()
            for item in backup.rglob("*") if item.is_file()} == prior
    assert not list(shard_cache.parent.glob("quant_cache.bak.staging-*"))
    assert not backup.with_name("quant_cache.bak.1").exists()


@pytest.mark.parametrize("length", [224, 229, 240, 241])
def test_long_code_migration_cas_and_backup(shard_cache, length, monkeypatch):
    """目标文件名临界长度仍能迁移、原子写入、CAS 和备份。"""
    from scripts import migrate_quant_cache_layout as migration

    monkeypatch.setattr(config, "_CACHE_BACKUP_ROTATE_SECONDS", 0)
    code = "x" * length
    shard_cache.write_text(json.dumps({
        "_version": config.CACHE_VERSION, "_entry_versions": {code: 3},
        code: {"value": 1},
    }), encoding="utf-8")
    migration.migrate(shard_cache)
    path = store.entry_path(shard_cache, code)
    assert path.name.startswith("__code_") == (length > 240)
    stale = config.load_cache_view([code])
    fresh = config.load_cache_view([code])
    fresh[code]["value"] = 2
    assert config.save_cache(fresh) == set()
    stale[code]["value"] = 3
    assert config.save_cache(stale) == {code}
    assert config.load_cache_view([code])[code]["value"] == 2
    migration.backup_layout(shard_cache)
    backup = store.directory(shard_cache).with_name("quant_cache.bak")
    assert (backup / "entries" / path.name).read_bytes() == path.read_bytes()
    assert not list(path.parent.glob(".quant-*.tmp"))


def test_quant_temporary_write_failure_cleans_bounded_name(tmp_path, monkeypatch):
    """替换失败后清理受控短临时名，不触碰原目标。"""
    target = tmp_path / ("x" * 240 + ".json")
    target.write_text('{"value":1}')

    def fail_replace(source, destination):
        assert source.parent == target.parent
        assert len(source.name.encode()) < 255
        assert destination == target
        raise OSError("replace failed")

    monkeypatch.setattr(config, "_replace_with_retry", fail_replace)
    with pytest.raises(OSError, match="replace failed"):
        config._save_quant_json_file(target, {"value": 2})
    assert json.loads(target.read_text()) == {"value": 1}
    assert not list(tmp_path.glob(".quant-*.tmp"))


def test_storage_stages_distinguish_unchanged_write_and_cas_conflict(shard_cache):
    """操作次数区分扫描、真实写入与 CAS 拒绝，不暴露基金身份。"""
    from collections import Counter
    from core import stage_timing
    config.save_cache({"a": {"value": 1}, "b": {"value": 2}})
    view = config.load_cache_view(["a", "b"])
    stale = config.load_cache_view(["a"])
    view["a"]["value"] = 3
    seen = []
    with stage_timing.stage_sink(lambda name, ms: seen.append((name, ms))):
        assert config.save_cache(view) == set()
    counts = Counter(name for name, _ in seen)
    assert counts["qcache_compare"] == 2
    assert counts["qcache_entry_write"] == counts["qcache_baseline_copy"] == 1
    assert counts["qcache_lock_wait"] == counts["qcache_lock_hold"] == 1
    assert all(ms >= 0 for _, ms in seen)
    assert config.load_cache_view(["a", "b"])["a"]["value"] == 3

    seen.clear()
    with stage_timing.stage_sink(lambda name, ms: seen.append((name, ms))):
        assert config.save_cache(view) == set()
    assert Counter(name for name, _ in seen)["qcache_compare"] == 2
    assert "qcache_entry_write" not in dict(seen)

    stale["a"]["value"] = 9
    seen.clear()
    with stage_timing.stage_sink(lambda name, ms: seen.append((name, ms))):
        assert config.save_cache(stale) == {"a"}
    assert "qcache_entry_write" not in dict(seen)
    assert config.load_cache_view(["a"])["a"]["value"] == 3


def test_quant_failed_fsync_is_timed_without_changing_best_effort(tmp_path, monkeypatch):
    """原有 best-effort fsync 失败仍能替换目标，计时覆盖异常区间。"""
    from core import stage_timing
    target = tmp_path / "entry.json"
    ticks = [10.0]
    monkeypatch.setattr(stage_timing.time, "perf_counter", lambda: ticks[0])
    def fail_fsync(_fd):
        ticks[0] += 0.25
        raise OSError("fsync failed")
    monkeypatch.setattr(config.os, "fsync", fail_fsync)
    seen = []
    with stage_timing.stage_sink(lambda name, ms: seen.append((name, ms))):
        config._save_quant_json_file(target, {"value": 3})
    assert dict(seen)["qcache_fsync"] == 250
    assert "qcache_replace" in dict(seen)
    assert json.loads(target.read_text()) == {"value": 3}


def test_prepared_compare_copy_and_encoding_are_outside_global_lock(shard_cache, monkeypatch):
    """准备计算不占全局锁；真实提交仍遵守既有锁内检查。"""
    config.save_cache({"a": {"value": 1}})
    config.save_cache({"a": {"value": 2}})  # 先建立轮换备份，隔离备份编码。
    view = config.load_cache_view(["a"])
    view["a"]["value"] = 3
    compared, encoded = [], []
    original_compare = store.same_persisted
    original_encode = config._encode_quant_json

    def compare(left, right):
        compared.append(config.CACHE_LOCK._is_owned())
        return original_compare(left, right)

    def encode(payload):
        encoded.append(config.CACHE_LOCK._is_owned())
        return original_encode(payload)

    monkeypatch.setattr(store, "same_persisted", compare)
    monkeypatch.setattr(config, "_encode_quant_json", encode)
    assert config.save_cache(view) == set()
    assert compared == [False]
    assert encoded == [False]
    assert config.load_cache_view(["a"])["a"]["value"] == 3


def test_prepared_payload_keeps_baseline_of_committed_value(shard_cache, monkeypatch):
    """等待提交期间视图再改动，不能将未落盘的新值登记成已提交基线。"""
    config.save_cache({"a": {"nested": {"value": 1}}})
    view = config.load_cache_view(["a"])
    view["a"]["nested"]["value"] = 2
    original = store.prepare_save

    def mutate_after_preparation(data, *args, **kwargs):
        plan = original(data, *args, **kwargs)
        data["a"]["nested"]["value"] = 3
        return plan

    monkeypatch.setattr(store, "prepare_save", mutate_after_preparation)
    assert config.save_cache(view) == set()
    assert config.load_cache_view(["a"])["a"]["nested"]["value"] == 2
    assert view.baseline["a"]["nested"]["value"] == 2
    assert view["a"]["nested"]["value"] == 3
    monkeypatch.setattr(store, "prepare_save", original)
    assert config.save_cache(view) == set()
    assert config.load_cache_view(["a"])["a"]["nested"]["value"] == 3


def test_preparation_does_not_bypass_same_version_replace_cas(shard_cache, monkeypatch):
    """锁外准备后外部替换原件，即使版本号没变仍拒绝旧视图。"""
    config.save_cache({"a": {"value": 1}})
    view = config.load_cache_view(["a"])
    view["a"]["value"] = 2
    original = store.prepare_save

    def replace_after_preparation(data, *args, **kwargs):
        plan = original(data, *args, **kwargs)
        config._save_quant_json_file(store.entry_path(shard_cache, "a"),
                                    {"version": 1, "entry": {"value": 9}})
        return plan

    monkeypatch.setattr(store, "prepare_save", replace_after_preparation)
    assert config.save_cache(view) == {"a"}
    assert config.load_cache_view(["a"])["a"]["value"] == 9


@pytest.mark.parametrize("payload", [
    {}, {"nav": Decimal("1.234500")},
    {"text": "中文\ud800", "nested": [0, 1.5, None, True]},
])
def test_quant_one_shot_json_matches_streaming_bytes(tmp_path, payload):
    """一次性编码与原流式写入逐字节一致，包含 Decimal 和孤立代理码点。"""
    from io import StringIO
    expected = StringIO()
    json.dump(payload, expected, ensure_ascii=False, separators=(",", ":"), default=config._json_default)
    path = tmp_path / "entry.json"
    config._save_quant_json_file(path, payload)
    assert path.read_bytes() == expected.getvalue().encode("utf-8", "backslashreplace")


def _expired_actual_entry(**extra):
    stale = time.time() - cache_schema.ACTUAL.ttl_seconds - 60
    return {"actual": {"date": "2026-10-12", "nav": "1.1000"}, "actual_ts": stale, **extra}


def test_raw_view_keeps_expired_fields_while_readonly_view_still_cleans(shard_cache):
    """原样视图(v1.15.6,官净流影子对账用)不按有效期剔除字段;原有只读视图照旧剔除。"""
    full = _expired_actual_entry(error_history=[{"date": "2026-10-09"}])
    config.save_cache({"a": full, "b": _expired_actual_entry()})
    store._memo.clear()
    raw = config.load_cache_raw_view(["a", "b", "missing", "_version"])
    assert set(raw) == {"_version", "_entry_versions", "a", "b"}
    assert raw["a"] == full
    assert raw["b"]["actual"]["date"] == "2026-10-12", "字段全部过期的 entry 也照样返回"
    cleaned = config.load_cache_readonly_view(["a", "b"])
    assert cleaned["a"] == {"error_history": [{"date": "2026-10-09"}]} and "b" not in cleaned
    assert config.load_cache_raw_view(["a"])["a"] == full, "读原样不改盘上内容,也不受清理过的读取影响"
    with pytest.raises(TypeError):
        raw["a"] = {}
    with pytest.raises(TypeError, match="代码集合"):
        config.load_cache_raw_view("a")


def test_raw_view_reads_legacy_file_without_cleaning_or_recovery(shard_cache):
    """旧单文件布局(未迁移的开发 / 测试环境):同样原样返回;空文件与版本不符按空表,损坏抛给调用方、文件不动。"""
    full = _expired_actual_entry(error_history=[{"date": "2026-10-09"}])
    legacy = {"_version": config.CACHE_VERSION, "_entry_versions": {"a": 3}, "a": full}
    shard_cache.write_text(json.dumps(legacy), encoding="utf-8")
    raw = config.load_cache_raw_view(["a", "_version", "_entry_versions", "missing"])
    assert set(raw) == {"_version", "a"} and raw["a"] == full
    assert "actual" not in config.load_cache_view(["a"])["a"]
    assert not store.directory(shard_cache).exists(), "只读:不建分片目录"
    shard_cache.write_text(json.dumps({**legacy, "_version": "0"}), encoding="utf-8")
    assert dict(config.load_cache_raw_view(["a"])) == {"_version": config.CACHE_VERSION}
    shard_cache.write_text("", encoding="utf-8")
    assert dict(config.load_cache_raw_view(["a"])) == {"_version": config.CACHE_VERSION}
    shard_cache.write_text("{broken", encoding="utf-8")
    with pytest.raises(ValueError):
        config.load_cache_raw_view(["a"])
    assert shard_cache.read_text(encoding="utf-8") == "{broken"
    assert not list(shard_cache.parent.glob("*.bak*"))
