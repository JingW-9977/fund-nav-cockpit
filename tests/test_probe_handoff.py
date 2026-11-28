"""只读探针与 Review handoff 的定向测试。"""
import json
import subprocess
from pathlib import Path

from scripts import prod_probe


def write_json(path: Path, value):
    """写测试夹具。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def fixture_data(tmp_path):
    """建立不含真实凭据的最小 v6 布局。"""
    write_json(tmp_path / ".fc_auth.json", {"users": {
        "alice": {"role": "user", "password_hash": "SECRET_HASH"},
        "admin": {"role": "admin"},
        "viewer": {"role": "read_only", "owner": "alice"},
    }})
    for user in ("alice", "admin"):
        write_json(tmp_path / "users" / user / "funds.json", {
            "_schema_version": "1.1", "funds": [
                {"code": "000001", "shares": "1"}, {"code": "a/b", "shares": "0"}
            ]})
    write_json(tmp_path / "quant_cache" / "_manifest.json",
               {"layout": 6, "entry_schema": "5.1", "tombstones": {}})
    write_json(tmp_path / "quant_cache" / "entries" / "000001.json", {
        "code": "000001", "version": 1, "entry": {
            "pending_estimates": {"20261008": {
                "rate": 1.2, "sessions_version": 1, "sessions": {"20261001": {
                    "session_date": "20261001", "target_nav_date": "20261008",
                    "raw_rate": 0.4, "raw_source": "fit", "updated_at": "2026-10-01 12:00",
                    "fx_mode": "fresh", "phase": "closed"}},
                "shadow": {"usNDX": 0.3}, "secret": "DO_NOT_OUTPUT",
            }},
            "intraday_carry": {"est_rate": 1.1, "secret": "DO_NOT_OUTPUT"},
            "error_history": [{"date": "20261001", "diff": 0.2}],
            "candidate_errors": {"fit": [{"date": "20261001", "diff": 0.2}]},
            "actual": {"date": "20261001", "official_window": {
                **{f"202609{i:02d}": 0.1 for i in range(1, 10)}, "20261001": 1.0
            }},
        }
    })
    hashed = prod_probe.code_filename("a/b")
    write_json(tmp_path / "quant_cache" / "entries" / f"{hashed}.json", {
        "code": "a/b", "version": 1, "entry": {}
    })
    return tmp_path


def test_probe_scope_projection_and_missing(tmp_path):
    """只读账号不重复计入；无样本显式缺失。"""
    data = fixture_data(tmp_path)
    result = prod_probe.probe(data, ["alice", "viewer", "admin"], ["000001", "a/b"], "slots")
    assert result["accounts"]["viewer"]["status"] == "excluded_role"
    assert set(result["funds"]) == {"000001", "a/b"}
    assert result["funds"]["a/b"]["slots"]["status"] == "missing"
    assert result["funds"]["000001"]["carry"]["value"]["est_rate"] == 1.1
    assert "DO_NOT_OUTPUT" not in json.dumps(result)
    assert "SECRET_HASH" not in json.dumps(result)


def test_probe_bad_binding_and_missing_files(tmp_path):
    """特殊代码绑定不符及缺失分片均不伪装成空数据。"""
    data = fixture_data(tmp_path)
    hashed = prod_probe.code_filename("a/b")
    write_json(data / "quant_cache" / "entries" / f"{hashed}.json", {
        "code": "another", "version": 1, "entry": {}
    })
    result = prod_probe.probe(data, ["alice"], ["a/b"], "errors")
    assert result["funds"]["a/b"]["status"] == "error"
    assert result["funds"]["a/b"]["error"] == "ValueError"
    (data / "quant_cache" / "entries" / f"{hashed}.json").unlink()
    result = prod_probe.probe(data, ["alice"], ["a/b"], "slots")
    assert result["funds"]["a/b"]["status"] == "missing"


def test_b1_floor_is_diagnostic(tmp_path):
    """下限影响仅是未放宽阈值诊断，不能冒充实际拒样结果。"""
    data = fixture_data(tmp_path)
    result = prod_probe.probe(data, ["alice"], ["000001"], "b1")
    b1 = result["funds"]["000001"]["b1"]
    assert b1["status"] == "ok"
    assert b1["scope"] == "latest_actual_prior_window_without_B3"
    assert any(row["floor_changes_rejection"] for row in b1["floor_affected"])


def test_ledger_watermark_digest_and_missing(tmp_path):
    """v3 仅在代次摘要匹配时输出水位，缺分片单列。"""
    import hashlib

    root = tmp_path / "valuation_ledger"
    write_json(root / "_meta.json", {"_schema_version": 3})
    assert prod_probe.ledger_watermark(tmp_path, "000001")["status"] == "missing"
    code = "000001"
    generation = "a" * 32
    fund_dir = root / "funds" / hashlib.sha256(code.encode()).hexdigest()
    digests = {}
    for name, rows in {
        "pending": [{"target_nav_date": "20261008"}],
        "paired_session_closed": [{"target_nav_date": "20261001"}],
        "paired_in_progress": [],
        "paired_ids": [],
    }.items():
        path = fund_dir / "generations" / generation / f"{name}.json"
        write_json(path, {"rows": rows})
        digests[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    write_json(fund_dir / "CURRENT", {
        "code": code, "generation": generation, "digests": digests,
        "previous": [], "pending_count": 1,
    })
    result = prod_probe.ledger_watermark(tmp_path, code)
    assert result["partitions"]["pending"]["count"] == 1
    assert result["partitions"]["paired_session_closed"]["latest_target_date"] == "20261001"
    path = fund_dir / "generations" / generation / "pending.json"
    path.write_text('{"rows":[]}', encoding="utf-8")
    import pytest
    with pytest.raises(ValueError, match="摘要"):
        prod_probe.ledger_watermark(tmp_path, code)


def test_probe_rejects_parent_symlink_and_does_not_write(tmp_path):
    """账户父目录符号链接被拒；普通巡检不改夹具文件。"""
    data = fixture_data(tmp_path)
    before = {str(path.relative_to(data)): (path.stat().st_mtime_ns, path.read_bytes())
              for path in data.rglob("*") if path.is_file()}
    result = prod_probe.probe(data, ["alice"], ["000001"], "slots")
    assert result["funds"]["000001"]["status"] == "ok"
    after = {str(path.relative_to(data)): (path.stat().st_mtime_ns, path.read_bytes())
             for path in data.rglob("*") if path.is_file()}
    assert after == before
    user_dir = data / "users" / "alice"
    user_dir.rename(data / "users" / "alice-real")
    user_dir.symlink_to(data / "users" / "alice-real", target_is_directory=True)
    result = prod_probe.probe(data, ["alice"], ["000001"], "slots")
    assert result["accounts"]["alice"]["status"] == "error"
    assert not result["complete"]


def test_probe_nested_ledger_error_sets_incomplete(tmp_path):
    """账本元数据损坏即使缓存有效，也不得报告完整。"""
    data = fixture_data(tmp_path)
    result = prod_probe.probe(data, ["alice"], ["000001"], "errors")
    assert result["funds"]["000001"]["status"] == "ok"
    assert result["funds"]["000001"]["ledger"]["status"] == "error"
    assert result["complete"] is False


def test_b1_ignores_impossible_calendar_day():
    """官方窗口的伪日期不进入 P90 分母。"""
    window = {f"202601{day:02d}": 0.1 for day in range(1, 10)}
    window["20260230"] = 12.0
    window["20260201"] = 1.0
    result = prod_probe.b1_diagnostic({"actual": {
        "date": "2026-02-01", "official_window": window}})
    assert result["status"] == "ok"
    assert result["prior_samples"] == 9
    assert result["floor_affected"][0]["p90"] == 0.1


def test_missing_hashed_binding_and_cli_incomplete(tmp_path, capsys):
    """特殊代码缺身份字段须报错，账本缺失令 CLI 非零退出。"""
    data = fixture_data(tmp_path)
    hashed = prod_probe.code_filename("a/b")
    write_json(data / "quant_cache" / "entries" / f"{hashed}.json", {
        "version": 1, "entry": {}
    })
    result = prod_probe.probe(data, ["alice"], ["a/b"], "slots")
    assert result["funds"]["a/b"]["status"] == "error"
    exit_code = prod_probe.main([
        "--data-dir", str(data), "--users", "alice", "--codes", "000001", "--mode", "errors"])
    output = json.loads(capsys.readouterr().out)
    assert exit_code == 2
    assert output["complete"] is False
    assert output["funds"]["000001"]["ledger"]["status"] == "error"


def test_auth_role_normalization_and_unknown_role(tmp_path):
    """与 web/auth.py 的 None、非字典及大小写空格兼容一致。"""
    data = fixture_data(tmp_path)
    auth_path = data / ".fc_auth.json"
    auth = json.loads(auth_path.read_text())
    auth["users"].update({
        "legacy_null": {"role": None},
        "legacy_scalar": "legacy_hash",
        "mixed_admin": {"role": " Admin "},
        "mixed_user": {"role": " user "},
        "unknown": {"role": "superuser"},
    })
    write_json(auth_path, auth)
    funds = {"_schema_version": "1.1", "funds": [{"code": "000001"}]}
    for user in ("legacy_null", "legacy_scalar", "mixed_admin", "mixed_user"):
        write_json(data / "users" / user / "funds.json", funds)
    result = prod_probe.probe(data, list(auth["users"]), ["000001"], "slots")
    for user in ("legacy_null", "legacy_scalar", "mixed_admin", "mixed_user"):
        assert result["accounts"][user]["status"] == "ok"
        assert result["accounts"][user]["codes"] == ["000001"]
    assert result["accounts"]["viewer"]["status"] == "excluded_role"
    assert result["accounts"]["unknown"]["status"] == "unknown_role"
    assert result["complete"] is False


def test_nonfinite_projection_isolated_per_fund(tmp_path):
    """一个分片的非有限投影不得吞掉另一只基金的证据。"""
    data = fixture_data(tmp_path)
    write_json(data / "quant_cache" / "entries" / "000001.json", {
        "code": "000001", "version": 1, "entry": {
            "pending_estimates": {"20261001": {"rate": float("nan")}},
        }
    })
    result = prod_probe.probe(data, ["alice"], ["000001", "a/b"], "slots")
    assert result["funds"]["000001"] == {"status": "error", "error": "ValueError"}
    assert result["funds"]["a/b"]["status"] == "ok"
    assert result["complete"] is False
    assert "NaN" not in json.dumps(result)


def test_probe_schema_constants_match_source():

    import ast

    root = Path(__file__).resolve().parents[1]
    quant_source = (root / "core" / "quant_cache_store.py").read_text()
    ledger_source = (root / "core" / "valuation" / "ledger_v3.py").read_text()

    def assignment(source, name):

        for node in ast.parse(source).body:
            if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == name for target in node.targets
            ):
                return ast.literal_eval(node.value)
        raise AssertionError(name)

    assert prod_probe.QUANT_ENTRY_SCHEMA == assignment(quant_source, "ENTRY_SCHEMA")
    assert prod_probe.LEDGER_LAYOUT == assignment(ledger_source, "LAYOUT_VERSION")
    assert f'value.get("layout") != {prod_probe.QUANT_LAYOUT}' in quant_source


def test_stdin_default_data_dir_and_infinity_isolation(tmp_path, monkeypatch, capsys):
    """stdin 执行默认定位 cwd/data；无限大字段只隔离该基金。"""
    data = fixture_data(tmp_path / "data")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(prod_probe, "__file__", "<stdin>")
    exit_code = prod_probe.main(["--users", "alice", "--codes", "000001", "--mode", "slots"])
    output = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert output["complete"] is True
    write_json(data / "quant_cache" / "entries" / "000001.json", {
        "code": "000001", "version": 1, "entry": {
            "pending_estimates": {"20261001": {"rate": 1.0}},
            "intraday_carry": {"est_rate": float("inf")},
        }
    })
    result = prod_probe.probe(data, ["alice"], ["000001", "a/b"], "slots")
    assert result["funds"]["000001"]["status"] == "error"
    assert result["funds"]["a/b"]["status"] == "ok"


def test_probe_rejects_invalid_identity_without_losing_other_accounts(tmp_path):
    """非法身份让该账户不完整，不静默过滤；其余账户证据仍可读。"""
    data = fixture_data(tmp_path)
    for invalid in (None, {"code": []}, {"code": "   "}, {"code": ""}):
        write_json(data / "users" / "alice" / "funds.json", {
            "_schema_version": "1.1", "funds": [{"code": "000001"}, invalid],
        })
        result = prod_probe.probe(data, ["alice", "admin"], ["000001"], "slots")
        assert result["accounts"]["alice"] == {"status": "error", "error": "ValueError"}
        assert result["accounts"]["admin"]["status"] == "ok"
        assert result["funds"]["000001"]["status"] == "ok"
        assert result["complete"] is False


def test_probe_direct_file_entry_from_outside_repo(tmp_path):
    """直接文件入口无需外部 PYTHONPATH，且不导入业务初始化。"""
    import sys

    data = fixture_data(tmp_path / "data")
    path = Path(prod_probe.__file__).resolve()
    result = subprocess.run([
        sys.executable, "-B", str(path), "--data-dir", str(data), "--users", "alice",
        "--codes", "000001", "--mode", "slots",
    ], cwd=tmp_path, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["complete"] is True
    assert "SECRET_HASH" not in result.stdout
