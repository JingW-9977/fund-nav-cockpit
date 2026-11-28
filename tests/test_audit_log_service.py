"""v1.6.44:审计日志只读分页 —— 新→旧顺序、跨轮转文件、坏行跳过、has_more/limit 语义。"""
import json

from web.services import audit_log_service as als


def _w(path, records):
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n", encoding="utf-8")


def test_pagination_newest_first_across_rotated_files(tmp_path, monkeypatch):
    main = tmp_path / ".fc_audit.log"
    monkeypatch.setattr(als, "AUDIT_FILE", main)
    # 主文件尾部 = 最新(T5);.1 是更旧的轮转文件
    _w(main, [{"ts": f"T{i}", "user": "u", "action": "login", "ok": True} for i in (3, 4, 5)])
    _w(tmp_path / ".fc_audit.log.1", [
        {"ts": "T1", "user": "u", "action": "buy", "ok": True},
        {"ts": "T2", "user": "u", "action": "sell", "ok": False},
    ])

    p1 = als.read_audit_page(offset=0, limit=2)
    assert [e["ts"] for e in p1["entries"]] == ["T5", "T4"]
    assert p1["has_more"] is True

    p2 = als.read_audit_page(offset=2, limit=10)
    assert [e["ts"] for e in p2["entries"]] == ["T3", "T2", "T1"]
    assert p2["has_more"] is False
    assert p2["entries"][1]["ok"] is False


def test_bad_lines_skipped_and_not_counted(tmp_path, monkeypatch):
    main = tmp_path / ".fc_audit.log"
    monkeypatch.setattr(als, "AUDIT_FILE", main)
    main.write_text(
        '{"ts":"T1","action":"login","ok":true}\nnot-json\n[1,2]\n{"ts":"T2","action":"buy","ok":true}\n',
        encoding="utf-8",
    )
    page = als.read_audit_page(offset=0, limit=10)
    # 坏行 / 非 dict 行跳过且不占分页位
    assert [e["ts"] for e in page["entries"]] == ["T2", "T1"]
    assert page["has_more"] is False


def test_limit_clamped_to_max(tmp_path, monkeypatch):
    main = tmp_path / ".fc_audit.log"
    monkeypatch.setattr(als, "AUDIT_FILE", main)
    _w(main, [{"ts": f"T{i}", "action": "login", "ok": True} for i in range(5)])
    page = als.read_audit_page(offset=0, limit=99999)
    assert page["limit"] == 200
    assert len(page["entries"]) == 5


def test_missing_files_return_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(als, "AUDIT_FILE", tmp_path / "nope.log")
    assert als.read_audit_page() == {"entries": [], "offset": 0, "limit": 50, "has_more": False}


def test_details_are_minimised_and_sensitive_values_never_leave_service(tmp_path, monkeypatch):
    main = tmp_path / ".fc_audit.log"
    monkeypatch.setattr(als, "AUDIT_FILE", main)
    raw_details = {
        "code": "000001",
        "shares": 21.88,
        "nav": 4.6188,
        "amount": 5000,
        "cost": 1.23,
        "pnl": -45.6,
        "fields": {"group": "私密分组", "anchor": "sh000300", "unknown": "secret"},
        "filename": "含账户名的备份.zip",
        "failed_codes": ["000002"],
        "sid": "session-prefix",
        "error": "内部异常与业务数据",
        "count": 2,
        "self": False,
        "unknown": "must-not-leave",
    }
    _w(main, [{"ts": "T1", "user": "u", "action": "sell", "ok": False, "details": raw_details}])

    details = als.read_audit_page(username="u")["entries"][0]["details"]
    assert details == {
        "code": "000001",
        "changed_fields": ["anchor", "group"],
        "shares": "••••",
        "nav": "••••",
        "amount": "••••",
        "cost": "••••",
        "pnl": "••••",
        "count": 2,
        "self": False,
        "error": True,
    }
    serialized = json.dumps(details, ensure_ascii=False)
    for secret in ("21.88", "4.6188", "5000", "私密分组", "含账户名", "000002", "session-prefix", "内部异常", "must-not-leave"):
        assert secret not in serialized

    # 读取投影不改原始审计文件，SSH 排障仍保留完整落盘记录。
    raw_record = json.loads(main.read_text(encoding="utf-8"))
    assert raw_record["details"] == raw_details


def test_details_projection_rejects_unknown_shapes_and_unsafe_code():
    assert als.project_audit_details(None) == {}
    assert als.project_audit_details([{"amount": 1}]) == {}
    assert als.project_audit_details({"code": "<script>", "error": "raw"}) == {"error": True}


def test_sensitive_projection_wins_if_maintenance_lists_overlap(monkeypatch):
    monkeypatch.setattr(als, "_SENSITIVE_DETAIL_KEYS", (*als._SENSITIVE_DETAIL_KEYS, "total"))
    assert als.project_audit_details({"total": 123_456}) == {"total": "••••"}
