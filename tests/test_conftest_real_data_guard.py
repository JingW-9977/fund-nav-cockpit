'`tests/conftest.py` 三道「真实 data/ 保护」自己的回归。'
from pathlib import Path

import pytest

from tests.conftest import REAL_DATA_DIR, _assert_not_real_data


# ════════════════════════════════════════════════════════════════════════════
# ① 根重定向 —— R9 主防线
# ════════════════════════════════════════════════════════════════════════════

def test_every_writable_runtime_path_is_redirected():
    """★ 这条是整套保护的**主断言**:凡是运行时会写的路径,一个都不许落在真实 data/。

    新增可写状态文件时,如果它没从 `core.config.DATA_DIR` 派生,这里会红 ——
    那正是要在合并前知道的事(而不是等某天测试把用户数据写坏)。
    """
    from core import anchor_overrides, config, nav_confirm_log
    from core.engine import anchor_resolver, official_write_journal
    from core.user_store import UserStore
    from web import audit, auth

    from core.valuation import champion_display, champion_state, display_evidence, display_switch, evidence_ledger
    from core.valuation import ledger_v3, profile_store
    from web.services import system_fund_scope

    probes = {
        "evidence_ledger": evidence_ledger.DEFAULT_PATH,
        "ledger_v3": ledger_v3.directory(evidence_ledger.DEFAULT_PATH),
        "champion_state": champion_state.STATE_DIR,
        "champion_display": champion_display.DATA_DIR,
        "display_evidence": display_evidence.DISPLAY_EVIDENCE_FILE,
        "display_switch": display_switch.SWITCH_FILE,
        "profile_store": profile_store.PROFILE_FILE,
        "system_fund_scope": system_fund_scope.DATA_DIR,
        "config.DATA_DIR": config.DATA_DIR,
        "official_write_journal": official_write_journal.journal_path(),
        "config.FUNDS_FILE": config.FUNDS_FILE,
        "config.CACHE_FILE": config.CACHE_FILE,
        # ★ R10-P1#4:FUNDS_LOCK 在 import 期就用真实路径构造(取锁时 open(...,"w") 会
        # 创建/清空真实 data/funds.json.lock,还可能与正跑着的服务争锁),conftest 必须
        # 整体重建;事后审计恰好忽略 .lock 后缀,这条只能靠这里的断言看住。
        "config.FUNDS_LOCK._lock_path": config.FUNDS_LOCK._lock_path,
        "auth.AUTH_FILE": auth.AUTH_FILE,
        "auth.SESSION_DIR": auth.SESSION_DIR,
        "audit.AUDIT_FILE": audit.AUDIT_FILE,
        "UserStore.history_file": UserStore("probe").history_file,   # T57:全局 SNAPSHOT_FILE 已删
        "nav_confirm_log._LOG_FILE": nav_confirm_log._LOG_FILE,
        "anchor_resolver._CACHE_FILE": anchor_resolver._CACHE_FILE,
        "UserStore.funds_file": UserStore("probe").funds_file,
        "anchor_overrides.overrides_file()": anchor_overrides.overrides_file(),
    }
    leaked = {
        name: str(p) for name, p in probes.items()
        if Path(p).resolve() == REAL_DATA_DIR or REAL_DATA_DIR in Path(p).resolve().parents
    }
    assert not leaked, f"这些可写路径没跟着 DATA_DIR 走(多半是硬编码了 __file__ / 'data'): {leaked}"


def test_redirect_happens_before_collection_not_in_a_fixture():
    """`web.audit` 在 **import 期**就打开审计日志 —— 任何 fixture 都晚于它。

    所以重定向必须挂在 `pytest_configure`。这里断言钩子确实存在(而不是被人挪回
    fixture),顺带把「为什么不能是 fixture」钉在测试里。
    """
    import tests.conftest as cft
    assert hasattr(cft, "pytest_configure")
    from web import audit
    assert Path(audit.AUDIT_FILE).parent != REAL_DATA_DIR


# ════════════════════════════════════════════════════════════════════════════
# ② 写入口拦截 —— 纵深(根挪走后本该永不触发)
# ════════════════════════════════════════════════════════════════════════════

def test_guard_rejects_paths_under_real_data_dir():
    for rel in ("funds.json", "funds.json.bak", ".fc_auth.json",
                "users/alice/funds.json"):
        with pytest.raises(AssertionError, match="试图写真实数据目录"):
            _assert_not_real_data(REAL_DATA_DIR / rel)


def test_guard_rejects_the_data_dir_itself_and_relative_forms():
    with pytest.raises(AssertionError):
        _assert_not_real_data(REAL_DATA_DIR)
    with pytest.raises(AssertionError):
        _assert_not_real_data(REAL_DATA_DIR / "users" / ".." / "funds.json")


def test_guard_allows_tmp_and_unrelated_paths(tmp_path):
    _assert_not_real_data(tmp_path / "funds.json")
    _assert_not_real_data(REAL_DATA_DIR.parent / "docs" / "LOGIC.md")
    # 前缀相同但不是同一目录 —— 误伤会逼人关掉闸门
    _assert_not_real_data(REAL_DATA_DIR.parent / "data_backup" / "funds.json")


def test_hooks_are_installed_including_the_backup_rotating_one():
    """★ R9:`save_funds_at` 必须**单独**被钩。

    它先轮转 `.bak` / `.bak.1`,**再**调 `save_json_file` → `_atomic_write_json`。
    只钩写原语的话,抛出来时备份链已经被改坏了 —— 「funds.json 哈希没变」不等于没事。
    """
    from core import config
    from web.services import snapshot_service
    assert config._atomic_write_json.__name__ == "guarded_atomic"
    assert config.save_funds_at.__name__ == "guarded_save_funds_at"
    assert snapshot_service._save_history.__name__ == "guarded_save_history"


def test_save_funds_at_is_blocked_before_touching_backups():
    """打真实路径 → 必须在**动备份之前**抛,`.bak` / `.bak.1` 一个都不许被创建/改动。"""
    from core import config
    target = REAL_DATA_DIR / "__guard_probe_should_never_exist.json"
    baks = [target.with_name(target.name + ".bak"), target.with_name(target.name + ".bak.1")]
    assert not target.exists() and not any(b.exists() for b in baks)
    with pytest.raises(AssertionError, match="试图写真实数据目录"):
        config.save_funds_at(target, [])
    assert not target.exists(), "守门抛了但文件已被创建 —— 拦截点太靠后"
    assert not any(b.exists() for b in baks), "备份链已被动过 —— 拦截点在轮转之后"


def test_atomic_write_primitive_is_blocked():
    from core import config
    target = REAL_DATA_DIR / "__guard_probe_should_never_exist.json"
    assert not target.exists()
    with pytest.raises(AssertionError, match="试图写真实数据目录"):
        config.save_json_file(target, {"x": 1})
    assert not target.exists()


# ════════════════════════════════════════════════════════════════════════════
# ③ 事后审计 —— 兜底
# ════════════════════════════════════════════════════════════════════════════

def test_audit_covers_the_whole_data_tree_including_backups():
    """R8 那版是固定名单 + `data/*.json` glob,漏掉 `.bak` / `users/**` / 新文件名。

    改成整棵树 + 只排噪声后缀,备份链的改动才看得见(R9 点名的正是这一类)。
    """
    from tests.conftest import _AUDIT_IGNORE_SUFFIXES, _AUDITED_TREES
    assert _AUDITED_TREES == ("data",)
    assert ".log" in _AUDIT_IGNORE_SUFFIXES and ".pid" in _AUDIT_IGNORE_SUFFIXES
    # 备份链**不在**排除名单里
    assert ".bak" not in _AUDIT_IGNORE_SUFFIXES


def test_fingerprint_sees_new_changed_removed_and_backup_files(tmp_path, monkeypatch):
    import tests.conftest as cft
    (tmp_path / "data").mkdir()
    f = tmp_path / "data" / "funds.json"
    f.write_text('{"a":1}', encoding="utf-8")
    monkeypatch.setattr(cft, "PROJECT_ROOT", tmp_path)

    first = cft._fingerprint()
    assert cft._fingerprint() == first, "同内容必须同指纹,否则事后审计恒红"

    f.write_text('{"a":2}', encoding="utf-8")
    assert cft._fingerprint() != first, "内容变了却没看出来 → 审计恒绿"

    # 备份链:R9 点名的「funds.json 没变但 .bak 被改掉」必须能看见
    (tmp_path / "data" / "funds.json.bak").write_text("old", encoding="utf-8")
    assert "data/funds.json.bak" in cft._fingerprint()
    # 子目录(多用户布局)也在
    (tmp_path / "data" / "users" / "alice").mkdir(parents=True)
    (tmp_path / "data" / "users" / "alice" / "funds.json").write_text("{}", encoding="utf-8")
    assert "data/users/alice/funds.json" in cft._fingerprint()
    # 噪声后缀不收(本机跑着服务时一直在变,收进来全是假阳性)
    (tmp_path / "data" / "x.log").write_text("x", encoding="utf-8")
    (tmp_path / "data" / "x.pid").write_text("1", encoding="utf-8")
    fp = cft._fingerprint()
    assert "data/x.log" not in fp and "data/x.pid" not in fp
    # session 目录不收(每次登录都在写)
    (tmp_path / "data" / ".fc_sessions").mkdir()
    (tmp_path / "data" / ".fc_sessions" / "abc").write_text("s", encoding="utf-8")
    assert "data/.fc_sessions/abc" not in cft._fingerprint()
    # 文件消失也要看得出来(值从哈希变 None,而不是 KeyError)
    f.unlink()
    assert cft._fingerprint().get("data/funds.json") is None


def test_real_data_dir_points_at_the_repo_data_folder():
    assert REAL_DATA_DIR.name == "data"
    assert REAL_DATA_DIR == Path(__file__).resolve().parent.parent / "data"


def test_ledger_guard_rejects_real_path_before_creating_layout_lock():
    from core.valuation import ledger_v3
    assert ledger_v3.layout_guard.__name__ == "guarded_layout"
    with pytest.raises(AssertionError, match="真实数据目录"):
        with ledger_v3.layout_guard(REAL_DATA_DIR / "probe.json"):
            pytest.fail("不应取到真实目录的锁")


def test_journal_text_writer_guard_before_open():
    # 只构造上下文，不进入、不触发任何实际写入。
    from core import config
    with pytest.raises(AssertionError, match="试图写真实数据目录"):
        config.atomic_text_writer(REAL_DATA_DIR / "official_stream_write.json", mode=0o600)
