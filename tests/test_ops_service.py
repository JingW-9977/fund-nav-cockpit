"""备份 / 恢复服务测试。"""
import io
import json
import warnings
import zipfile

import pytest
from fastapi import HTTPException

from core import config
from web.services import ops_service
from web.services import snapshot_service


# T57:业务链 store 必传 —— 每条用例一个临时 DATA_DIR 下的真 UserStore("tester"),
# funds / history 文件就是它的 funds_file / history_file(不再有全局 FUNDS_FILE / SNAPSHOT_FILE)。
STORE = None


@pytest.fixture
def tmp_funds(tmp_path, monkeypatch):
    """临时 DATA_DIR 下的真 UserStore:构造 funds.json + .fc_portfolio_history.json。"""
    global STORE
    from core.user_store import UserStore
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    STORE = UserStore("tester")
    STORE.ensure_dirs()
    funds_file = STORE.funds_file
    snap_file = STORE.history_file
    funds_file.write_text(json.dumps({
        "_schema_version": "1.0",
        "funds": [{"code": "100001", "name": "测试", "shares": "100", "cost": "1.0"}],
    }), encoding="utf-8")
    snap_file.write_text("[]", encoding="utf-8")
    return funds_file, snap_file


def _make_funds_zip(funds_payload: dict, history_payload: list | None = None) -> bytes:
    """构造一个跟 build_backup_zip 输出形态一致的 zip。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("funds.json", json.dumps(funds_payload, ensure_ascii=False))
        if history_payload is not None:
            zf.writestr(".fc_portfolio_history.json", json.dumps(history_payload))
    return buf.getvalue()


class TestBuildBackupZip:
    def test_zip_contains_both(self, tmp_funds):
        funds_file, snap_file = tmp_funds
        fname, data = ops_service.build_backup_zip(store=STORE)
        assert fname.startswith("fund-cockpit-backup-")
        assert fname.endswith(".zip")
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            names = zf.namelist()
            assert "funds.json" in names
            assert ".fc_portfolio_history.json" in names
            for n in names:
                assert "/" not in n and "\\" not in n

    def test_earnings_ledger_is_archived_but_never_restored(self, tmp_funds):
        # 收益日历固化账本不可重算：随 zip 归档；上传恢复只回写 funds.json，不会用旧账本覆盖新账本。
        ledger = STORE.earnings_ledger_file
        ledger.write_text('{"schema": "monthly_earnings_ledger_v1", "enabled_from": "2026-10-12", "days": {}}',
                          encoding="utf-8")
        _fname, data = ops_service.build_backup_zip(store=STORE)
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            assert ".fc_earnings_ledger.json" in zf.namelist()
        newer = ('{"schema": "monthly_earnings_ledger_v1", "enabled_from": "2026-10-12", '
                 '"days": {"2026-10-12": "1.00"}}')
        ledger.write_text(newer, encoding="utf-8")
        ops_service.restore_from_uploaded_bytes("backup.zip", data, store=STORE)
        assert ledger.read_text(encoding="utf-8") == newer

    def test_no_files_raises(self, tmp_funds):
        funds_file, snap_file = tmp_funds
        funds_file.unlink()
        snap_file.unlink()
        with pytest.raises(Exception) as exc:
            ops_service.build_backup_zip(store=STORE)
        assert "无可备份" in str(exc.value)


class TestRestoreFromUploadedBytes:
    """v0.5.62 取代旧的 restore_from_backup(.bak 列表恢复)— 改为接受用户上传的本地文件。"""

    def test_restore_from_uploaded_zip(self, tmp_funds):
        """上传 build_backup_zip 形态的 zip,funds.json 被写回 + 当前滚到 .bak。"""
        funds_file, _ = tmp_funds
        original_current = funds_file.read_bytes()
        new_payload = {
            "_schema_version": "1.0",
            "funds": [
                {"code": "200001", "name": "新A", "shares": "50", "cost": "2.0"},
                {"code": "200002", "name": "新B", "shares": "30", "cost": "1.5"},
            ],
        }
        zip_bytes = _make_funds_zip(new_payload, history_payload=[])

        result = ops_service.restore_from_uploaded_bytes("backup.zip", zip_bytes, store=STORE)
        assert result["ok"] is True
        assert result["fund_count"] == 2
        assert "zip:backup.zip" in result["source"]
        # funds.json 现在应该是 zip 里的内容
        on_disk = json.loads(funds_file.read_text(encoding="utf-8"))
        codes = {f["code"] for f in on_disk["funds"]}
        assert codes == {"200001", "200002"}
        # 原 funds.json 滚到 .bak
        bak = funds_file.with_name(funds_file.name + ".bak")
        assert bak.read_bytes() == original_current

    def test_restore_detaches_old_amount_but_keeps_quotes_and_dividends(self, tmp_funds):
        from decimal import Decimal
        from web.services.daily_pnl_service import _compute_position_daily_pnl
        funds_path, _ = tmp_funds
        payload = json.loads(funds_path.read_text())
        payload["funds"][0].update(shares="50", created="2026-11-02")
        snapshot = {"date": "20261118", "daily_est_pnl": "2", "est_rate": 2, "est_nav": "1.02"}
        with STORE.lock:
            STORE.save_user_cache({"100001": {"intraday_pnl_snapshot": snapshot, "div_events": {"full": True}},
                                   "999999": {"intraday_pnl_snapshot": snapshot}})
        ops_service.restore_from_uploaded_bytes("funds.json", json.dumps(payload).encode(), STORE)
        cache = STORE.load_user_cache()
        assert set(cache) == {"100001"}
        assert cache["100001"]["div_events"] == {"full": True}
        assert cache["100001"]["intraday_pnl_snapshot"] == {
            "date": "20261118", "est_rate": 2, "est_nav": "1.02", "recalculate_amount": True}
        cache["100001"]["actual"] = {"date": "2026-11-18", "nav": "1.03", "base_nav": "1"}
        result = _compute_position_daily_pnl(
            "100001", cache, {}, "20261118", Decimal(50), Decimal("1.03"), Decimal("51.5"),
            Decimal(50), item=STORE.load_funds()[0])
        assert result["estimated_daily_pnl"] == 1
        assert result["official_daily_pnl"] == 1.5

    def test_restore_requires_process_lock_before_changing_files(self, tmp_funds, monkeypatch):
        funds_path, _ = tmp_funds
        before = funds_path.read_bytes()
        def refuse():
            raise RuntimeError("模拟跨进程锁不可用")
        monkeypatch.setattr(STORE.lock, "require_process_lock", refuse)
        with pytest.raises(RuntimeError, match="模拟跨进程锁不可用"):
            ops_service.restore_from_uploaded_bytes("funds.json", before, STORE)
        assert funds_path.read_bytes() == before
        assert not funds_path.with_suffix(".json.bak").exists()

    def test_restore_rolls_back_cache_and_funds_together(self, tmp_funds, monkeypatch):
        funds_path, _ = tmp_funds
        with STORE.lock:
            STORE.save_user_cache({"100001": {"intraday_pnl_snapshot": {"daily_est_pnl": "2"}}})
        before = {p: p.read_bytes() for p in (funds_path, STORE.user_cache_file)}
        replace = ops_service._replace_with_retry

        def fail_funds_swap(src, dst):
            if dst == funds_path and src.name.endswith(".restore.tmp"):
                raise OSError("模拟持仓替换失败")
            return replace(src, dst)

        monkeypatch.setattr(ops_service, "_replace_with_retry", fail_funds_swap)
        with pytest.raises(HTTPException):
            ops_service.restore_from_uploaded_bytes("funds.json", before[funds_path], STORE)
        assert {p: p.read_bytes() for p in before} == before

    def test_restore_from_uploaded_raw_json(self, tmp_funds):
        """直接上传 funds.json(裸 json,非 zip)同样工作。"""
        funds_file, _ = tmp_funds
        new_payload = {
            "_schema_version": "1.0",
            "funds": [{"code": "300001", "name": "X", "shares": "10", "cost": "1.0"}],
        }
        raw = json.dumps(new_payload, ensure_ascii=False).encode("utf-8")

        result = ops_service.restore_from_uploaded_bytes("funds.json", raw, store=STORE)
        assert result["ok"] is True
        assert result["fund_count"] == 1
        assert "json:funds.json" in result["source"]
        on_disk = json.loads(funds_file.read_text(encoding="utf-8"))
        assert on_disk["funds"][0]["code"] == "300001"

    def test_legacy_payload_migrated_on_upload(self, tmp_funds):
        """上传 pre-1.0 备份只迁到 1.0，留待显式总成本迁移。"""
        funds_file, _ = tmp_funds
        legacy = {
            "funds": [{
                "code": "400001", "name": "迁基金", "shares": "100", "cost": "1.0",
                "pending_sell": {
                    "sell_shares": "10", "sell_date": "2026-05-09",
                    "old_shares": "100", "old_cost": "1.0", "fee_rate": "0.005",
                },
            }]
        }
        raw = json.dumps(legacy).encode("utf-8")
        result = ops_service.restore_from_uploaded_bytes("legacy.json", raw, store=STORE)
        assert result["fund_count"] == 1
        on_disk = json.loads(funds_file.read_text(encoding="utf-8"))
        item = on_disk["funds"][0]
        assert "pending_sell" not in item
        assert isinstance(item["pending_sells"], list)
        assert "total_cost" not in item
        assert on_disk["_schema_version"] == "1.0"

    def test_rejects_schema_1_1_backup_missing_total_cost(self, tmp_funds):
        funds_file, _ = tmp_funds
        original = funds_file.read_bytes()
        broken = {
            "_schema_version": "1.1",
            "funds": [{"code": "400001", "name": "缺真源", "shares": "1", "cost": "1"}],
        }
        with pytest.raises(Exception) as exc:
            ops_service.restore_from_uploaded_bytes(
                "broken-1.1.json", json.dumps(broken).encode("utf-8"), store=STORE,
            )
        assert "缺少 total_cost" in str(exc.value)
        assert funds_file.read_bytes() == original

    def test_rejects_unknown_explicit_schema_before_writing(self, tmp_funds):
        funds_file, _ = tmp_funds
        original = funds_file.read_bytes()
        payload = {"_schema_version": "9.9", "funds": []}
        with pytest.raises(Exception) as exc:
            ops_service.restore_from_uploaded_bytes(
                "future.json", json.dumps(payload).encode("utf-8"), store=STORE,
            )
        assert "仅接受 1.0/1.1" in str(exc.value)
        assert funds_file.read_bytes() == original

    def test_rejects_empty_upload(self, tmp_funds):
        funds_file, _ = tmp_funds
        original = funds_file.read_bytes()
        with pytest.raises(Exception) as exc:
            ops_service.restore_from_uploaded_bytes("empty.json", b"", store=STORE)
        assert "为空" in str(exc.value)
        assert funds_file.read_bytes() == original  # 当前未被覆盖

    def test_rejects_too_large(self, tmp_funds):
        """超过 MAX_UPLOAD_BYTES 直接 413,不动盘。"""
        funds_file, _ = tmp_funds
        original = funds_file.read_bytes()
        huge = b"x" * (ops_service.MAX_UPLOAD_BYTES + 1)
        with pytest.raises(Exception) as exc:
            ops_service.restore_from_uploaded_bytes("huge.json", huge, store=STORE)
        assert ("过大" in str(exc.value)) or ("413" in str(exc.value))
        assert funds_file.read_bytes() == original

    def test_rejects_corrupted_json_without_touching_disk(self, tmp_funds):
        """坏 JSON 在动盘前 raise,当前 funds.json + 现有 .bak 完全不动。"""
        funds_file, _ = tmp_funds
        original_funds = funds_file.read_bytes()
        # 预先放一份 .bak,验证不被滚到 .bak.1
        bak = funds_file.with_name(funds_file.name + ".bak")
        bak.write_text("preexisting", encoding="utf-8")
        bak_original = bak.read_bytes()

        with pytest.raises(Exception) as exc:
            ops_service.restore_from_uploaded_bytes("broken.json", b"{'not json,,,", store=STORE)
        assert "不是合法 JSON" in str(exc.value)

        assert funds_file.read_bytes() == original_funds
        assert bak.read_bytes() == bak_original
        assert not funds_file.with_name(funds_file.name + ".bak.1").exists()

    def test_rejects_json_top_level_not_object(self, tmp_funds):
        funds_file, _ = tmp_funds
        original = funds_file.read_bytes()
        with pytest.raises(Exception) as exc:
            ops_service.restore_from_uploaded_bytes("array.json", b"[1,2,3]", store=STORE)
        assert "不是 JSON 对象" in str(exc.value)
        assert funds_file.read_bytes() == original

    def test_rejects_json_missing_funds_field(self, tmp_funds):
        funds_file, _ = tmp_funds
        original = funds_file.read_bytes()
        bad = json.dumps({"_schema_version": "1.0", "junk": []}).encode("utf-8")
        with pytest.raises(Exception) as exc:
            ops_service.restore_from_uploaded_bytes("missing.json", bad, store=STORE)
        assert "缺少 funds 列表" in str(exc.value)
        assert funds_file.read_bytes() == original

    def test_rejects_corrupted_zip(self, tmp_funds):
        """PK 头但内容损坏 — 当 zip 解析失败时拒绝。"""
        funds_file, _ = tmp_funds
        original = funds_file.read_bytes()
        with pytest.raises(Exception) as exc:
            # PK 头 + 垃圾内容
            ops_service.restore_from_uploaded_bytes("broken.zip", b"PK\x03\x04 garbage", store=STORE)
        assert "不是合法 zip" in str(exc.value)
        assert funds_file.read_bytes() == original

    def test_rejects_zip_without_funds_json(self, tmp_funds):
        """zip 里没有 funds.json 成员 — 拒绝。"""
        funds_file, _ = tmp_funds
        original = funds_file.read_bytes()
        # 构造一个只含其它文件的合法 zip
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("readme.txt", "no funds here")
        with pytest.raises(Exception) as exc:
            ops_service.restore_from_uploaded_bytes("nofunds.zip", buf.getvalue(), store=STORE)
        assert "未找到 funds.json" in str(exc.value)
        assert funds_file.read_bytes() == original

    def test_rejects_zip_with_duplicate_funds_json(self, tmp_funds):
        """关键回归(v0.5.62 codex P2-3):zip 含多个 funds.json 成员时拒绝,
        防止攻击者构造 'size 小的占位 + size 大的真 payload' 绕过解压上限。
        """
        funds_file, _ = tmp_funds
        original = funds_file.read_bytes()
        buf = io.BytesIO()
        # Python zipfile 写 duplicate name 时只发 UserWarning(不 error),这里
        # 故意构造非法 zip 测拒绝路径,抑制构造侧的提示噪声
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("funds.json", json.dumps({"funds": []}))
                zf.writestr("funds.json", json.dumps({"funds": [{"code": "999"}]}))
        with pytest.raises(Exception) as exc:
            ops_service.restore_from_uploaded_bytes("dup.zip", buf.getvalue(), store=STORE)
        assert "funds.json 成员" in str(exc.value) or "拒绝" in str(exc.value)
        assert funds_file.read_bytes() == original

    def test_rejects_zip_with_corrupted_member_data(self, tmp_funds, monkeypatch):
        """关键回归(v0.5.62 codex P2):zip 中央目录合法但 funds.json 成员
        解压失败时(损坏的 deflate 流 / CRC 失配 / 加密未解锁),应转 400
        而不是让 zlib.error / BadZipFile / RuntimeError 逃出变 500。

        用 monkeypatch 注入 zlib.error 比构造 CRC 被篡改的真实 zip 更精确
        且不依赖 stdlib zipfile 的实现细节。
        """
        import zlib
        funds_file, _ = tmp_funds
        original = funds_file.read_bytes()
        # 构造形态正常的 zip(infolist 能列出 funds.json,大小检查能过)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("funds.json", json.dumps({"funds": [{"code": "X"}]}))

        original_read = zipfile.ZipFile.read

        def fake_read(self, name, pwd=None):
            target = name.filename if isinstance(name, zipfile.ZipInfo) else name
            if target == "funds.json":
                raise zlib.error("Error -3 while decompressing: invalid block type")
            return original_read(self, name, pwd)

        monkeypatch.setattr(zipfile.ZipFile, "read", fake_read)

        with pytest.raises(Exception) as exc:
            ops_service.restore_from_uploaded_bytes("badcrc.zip", buf.getvalue(), store=STORE)
        assert "解压失败" in str(exc.value)
        assert funds_file.read_bytes() == original

    def test_zip_with_corrupted_funds_json_inside_rejects_without_touching_disk(self, tmp_funds):
        """zip 合法但内部 funds.json 是坏 JSON — 仍在动盘前拒绝。"""
        funds_file, _ = tmp_funds
        original = funds_file.read_bytes()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("funds.json", "{'broken,,,,")
        with pytest.raises(Exception) as exc:
            ops_service.restore_from_uploaded_bytes("inner-broken.zip", buf.getvalue(), store=STORE)
        assert "不是合法 JSON" in str(exc.value)
        assert funds_file.read_bytes() == original

    def test_restore_invalidates_read_caches(self, tmp_funds, monkeypatch):
        """v0.5.59 行为延续:恢复后必须 invalidate funds/monitor/positions 等读缓存。"""
        funds_file, _ = tmp_funds
        called = {}
        from web import cache_state
        monkeypatch.setattr(
            cache_state, "invalidate_read_cache",
            lambda *names, scope=None: called.setdefault("names", set()).update(names)
        )
        new_payload = {"_schema_version": "1.0", "funds": [{"code": "X", "name": "y"}]}
        ops_service.restore_from_uploaded_bytes(
            "x.json", json.dumps(new_payload).encode("utf-8")
        , store=STORE)
        assert called["names"] >= {"funds", "monitor", "positions"}

    def test_restore_invalidates_today_snapshot(self, tmp_funds):
        """v1.6.16(deep-audit):恢复整体替换 funds.json 后,必须清今日快照标记,否则
        record_daily_snapshot 因 _LAST_SNAP_DATE['d']==today 早退,走势图今日点固化为恢复前市值。"""
        from core.timeutil import today_bjt
        # 预置:今天已记过快照(标记 = today;v1.9.0 起按 scope 分槽 = 用户名)
        snapshot_service._LAST_SNAP_DATE[STORE.username] = str(today_bjt())
        new_payload = {"_schema_version": "1.0", "funds": [{"code": "X", "name": "y"}]}
        ops_service.restore_from_uploaded_bytes(
            "x.json", json.dumps(new_payload).encode("utf-8")
        , store=STORE)
        # 恢复后标记被清空 → 下次 monitor 会用新持仓重写今日点
        assert snapshot_service._LAST_SNAP_DATE == {}


class TestRestoreRejectsBloatedNumbers:
    """v1.14.1:备份里数量级畸形的数值(如 "0E-999999999")在动盘前拒绝。

    恢复是原样落盘:这种值十几个字节就能进资金文件,loader 读成 Decimal 后,下一次保存要么把它展开成
    近 1 GB 的定点串(修复前),要么被序列化兜底拒绝、该账户从此写不了盘。恢复进来的备份必须能再存回去。
    """

    _BASE = {"code": "300001", "name": "X", "shares": "10", "cost": "1.0"}

    @pytest.mark.parametrize(("where", "fund"), [
        ("funds[0].shares", {**_BASE, "shares": "0E-999999999"}),
        ("funds[0].cost", {**_BASE, "cost": "1E-999999999"}),
        ("funds[0].history[0].fee_rate", {**_BASE, "history": [
            {"type": "buy", "date": "2026-01-05", "shares": "10", "nav": "1.0", "fee_rate": "0E-999999999"}]}),
        # 在途买入不在 loader 的金额键表里,结算时才被解析成 Decimal —— 预检不按键表筛
        ("funds[0].pending_buys[0].fee_rate", {**_BASE, "pending_buys": [
            {"buy_amount": "100.00", "fee_rate": "1E-999999999", "buy_date": "2026-01-05"}]}),
        ("funds[0].dca.amount", {**_BASE, "dca": {"amount": "1E+999999", "freq": "daily"}}),
        ("funds[0].shares", {**_BASE, "shares": 10 ** 1100}),          # JSON 超大整数
        ("funds[0].shares", {**_BASE, "shares": "9" * 1100}),          # 不带指数的超长数字串
    ], ids=["shares", "cost", "history-fee", "pending-buy-fee", "dca-amount", "huge-int", "long-digits"])
    def test_rejected_before_touching_disk(self, tmp_funds, where, fund):
        funds_file, _ = tmp_funds
        original = funds_file.read_bytes()
        raw = json.dumps({"_schema_version": "1.0", "funds": [fund]}, ensure_ascii=False).encode("utf-8")

        with pytest.raises(HTTPException) as exc:
            ops_service.restore_from_uploaded_bytes("funds.json", raw, store=STORE)

        assert exc.value.status_code == 400
        assert f"{where} 数值位数超出可表示范围" in exc.value.detail
        assert funds_file.read_bytes() == original
        assert not funds_file.with_name(funds_file.name + ".bak").exists()

    def test_free_text_and_ordinary_exponent_values_still_restore(self, tmp_funds):
        """名称 / 标签 / 分组只是文本,长得像畸形数字也照常恢复;正常的指数记法数值不受影响。"""
        funds_file, _ = tmp_funds
        fund = {**self._BASE, "name": "0E-999999999", "user_tags": ["1E+99999"], "group": "1E-99999",
                "shares": "1E+2", "cost": "1.5e0"}
        raw = json.dumps({"_schema_version": "1.0", "funds": [fund]}, ensure_ascii=False).encode("utf-8")

        result = ops_service.restore_from_uploaded_bytes("funds.json", raw, store=STORE)

        assert result["ok"] is True
        on_disk = json.loads(funds_file.read_text(encoding="utf-8"))["funds"][0]
        assert on_disk["name"] == "0E-999999999" and on_disk["user_tags"] == ["1E+99999"]
        assert on_disk["shares"] == "1E+2" and on_disk["cost"] == "1.5e0"
