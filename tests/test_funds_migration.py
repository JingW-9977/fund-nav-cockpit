"""funds.json schema 迁移单元测试。

覆盖 _migrate_funds_payload 的迁移链:
- pre-1.0 → 1.0:pending_sell (单 dict) → pending_sells (list)
- 已是 1.0 时幂等
- 异常输入兜底(非 dict / 缺 funds 字段)
"""
import json
import os
from decimal import Decimal

import pytest

from core import config
from scripts import migrate_total_cost as migration

# T57:全局 load_funds() / save_funds() 包装已删;这里测的是按路径原语(*_at),
# 仍借 config.FUNDS_FILE / FUNDS_LOCK 两个模块属性当临时路径与锁(monkeypatch 到 tmp_path)。


class TestMigrationLogic:
    def test_legacy_pending_sell_migrated(self):
        payload = {
            "funds": [
                {
                    "code": "001",
                    "name": "测试基金",
                    "shares": "100",
                    "cost": "1.0",
                    "pending_sell": {
                        "sell_shares": "50",
                        "sell_date": "2026-05-08",
                        "old_shares": "100",
                        "old_cost": "1.0",
                        "fee_rate": "0.005",
                    },
                }
            ]
        }
        migrated, changed = config._migrate_funds_payload(payload)
        assert changed is True
        assert migrated["_schema_version"] == "1.0"
        item = migrated["funds"][0]
        assert "pending_sell" not in item
        assert isinstance(item["pending_sells"], list)
        assert len(item["pending_sells"]) == 1
        assert item["pending_sells"][0]["sell_date"] == "2026-05-08"

    def test_legacy_appends_to_existing_pending_sells(self):
        payload = {
            "funds": [
                {
                    "code": "002",
                    "pending_sell": {"sell_shares": "10", "sell_date": "2026-05-08"},
                    "pending_sells": [{"sell_shares": "20", "sell_date": "2026-05-09"}],
                }
            ]
        }
        migrated, _ = config._migrate_funds_payload(payload)
        item = migrated["funds"][0]
        assert "pending_sell" not in item
        assert len(item["pending_sells"]) == 2
        # 原有的在前,legacy 追加在后
        assert item["pending_sells"][0]["sell_date"] == "2026-05-09"
        assert item["pending_sells"][1]["sell_date"] == "2026-05-08"

    def test_no_pending_sell_still_stamps_version(self):
        payload = {"funds": [{"code": "003", "shares": "100", "cost": "1.0"}]}
        migrated, changed = config._migrate_funds_payload(payload)
        assert changed is True  # 版本号从 0 → 1.0
        assert migrated["_schema_version"] == "1.0"
        # funds 内容不动
        assert migrated["funds"][0]["code"] == "003"
        assert "pending_sell" not in migrated["funds"][0]
        assert "pending_sells" not in migrated["funds"][0]

    def test_already_v1_is_idempotent(self):
        payload = {
            "_schema_version": "1.0",
            "funds": [{"code": "004", "shares": "100", "cost": "1.0"}],
        }
        migrated, changed = config._migrate_funds_payload(payload)
        assert changed is False
        assert migrated["_schema_version"] == "1.0"

    def test_empty_payload_initialized(self):
        migrated, changed = config._migrate_funds_payload({})
        assert changed is True
        assert migrated["_schema_version"] == "1.0"
        # 空 funds 字段也行,加载后续不爆
        assert migrated.get("funds", []) == []

    def test_non_dict_input_returns_default(self):
        migrated, changed = config._migrate_funds_payload([])  # type: ignore[arg-type]
        assert changed is True
        assert migrated["_schema_version"] == config.FUNDS_SCHEMA_VERSION
        assert migrated["funds"] == []

    def test_skips_non_dict_fund_entries(self):
        # 防御:funds 数组里偶尔出现非 dict 不能崩
        payload = {"funds": [{"code": "005"}, "garbage", None, {"code": "006"}]}
        migrated, _ = config._migrate_funds_payload(payload)
        assert migrated["_schema_version"] == "1.0"
        assert len(migrated["funds"]) == 4  # 不剔除,只跳过迁移


class TestMigrationOnDisk:
    def test_dca_amount_loads_and_persists_as_decimal_string(self, tmp_path, monkeypatch):
        funds_file = tmp_path / "funds.json"
        funds_file.write_text(json.dumps({
            "_schema_version": "1.1",
            "funds": [{
                "code": "100001", "name": "基金A", "shares": "1", "cost": "1",
                "total_cost": "1.00",
                "dca": {"amount": 2.675, "freq": "daily"},
            }],
        }), encoding="utf-8")
        monkeypatch.setattr(config, "FUNDS_FILE", funds_file)
        from threading import Lock
        monkeypatch.setattr(config, "FUNDS_LOCK", Lock())

        loaded = config.load_funds_at(config.FUNDS_FILE, config.FUNDS_LOCK)
        assert loaded[0]["dca"]["amount"] == Decimal("2.68")
        with config.FUNDS_LOCK:
            config.save_funds_at(config.FUNDS_FILE, loaded)
        on_disk = json.loads(funds_file.read_text(encoding="utf-8"))
        assert on_disk["funds"][0]["dca"]["amount"] == "2.68"

    def test_load_funds_projects_migration_without_persisting(self, tmp_path, monkeypatch):
        funds_file = tmp_path / "funds.json"
        legacy = {
            "funds": [
                {
                    "code": "100001",
                    "name": "基金A",
                    "shares": "100",
                    "cost": "1.0",
                    "pending_sell": {
                        "sell_shares": "30",
                        "sell_date": "2026-05-09",
                        "old_shares": "100",
                        "old_cost": "1.0",
                        "fee_rate": "0.005",
                    },
                }
            ]
        }
        funds_file.write_text(json.dumps(legacy), encoding="utf-8")
        monkeypatch.setattr(config, "FUNDS_FILE", funds_file)
        # 用 fresh Lock 避开模块级单例(虽然这里串行不会真冲突)
        from threading import Lock
        monkeypatch.setattr(config, "FUNDS_LOCK", Lock())

        loaded = config.load_funds_at(config.FUNDS_FILE, config.FUNDS_LOCK)
        assert len(loaded) == 1
        item = loaded[0]
        assert "pending_sell" not in item
        assert isinstance(item["pending_sells"], list)
        # 结构与总成本只在内存投影；资金迁移必须显式执行。
        assert item["total_cost"] == Decimal("100.00")
        on_disk = json.loads(funds_file.read_text(encoding="utf-8"))
        assert "_schema_version" not in on_disk
        assert "pending_sell" in on_disk["funds"][0]

    def test_save_funds_writes_schema_version(self, tmp_path, monkeypatch):
        funds_file = tmp_path / "funds.json"
        monkeypatch.setattr(config, "FUNDS_FILE", funds_file)
        from threading import Lock
        monkeypatch.setattr(config, "FUNDS_LOCK", Lock())

        config.save_funds_at(config.FUNDS_FILE, [{
            "code": "200001", "name": "X", "shares": "10", "cost": "1.0",
            "total_cost": "10.00",
        }])
        on_disk = json.loads(funds_file.read_text(encoding="utf-8"))
        assert on_disk["_schema_version"] == config.FUNDS_SCHEMA_VERSION
        assert on_disk["funds"][0]["code"] == "200001"

    def test_save_current_schema_rejects_missing_total_cost(self, tmp_path):
        funds_file = tmp_path / "funds.json"
        rows = [{"code": "200001", "name": "X", "shares": "10", "cost": "1.0"}]

        with pytest.raises(config.FundsSchemaIncompleteError, match="缺少 total_cost"):
            config.save_funds_at(funds_file, rows)
        assert not funds_file.exists()

    def test_load_funds_legacy_projection_does_not_take_write_lock(self, tmp_path, monkeypatch):
        """1.1 起旧文件读取是纯投影，不取写锁、不重读后落盘。"""
        funds_file = tmp_path / "funds.json"
        funds_file.write_text("{}", encoding="utf-8")  # 文件得存在,迁移落盘分支才进
        monkeypatch.setattr(config, "FUNDS_FILE", funds_file)
        from threading import RLock
        monkeypatch.setattr(config, "FUNDS_LOCK", RLock())

        legacy_payload = {
            "funds": [
                {
                    "code": "001", "name": "基金A", "shares": "100", "cost": "1.0",
                    "pending_sell": {
                        "sell_shares": "10", "sell_date": "2026-05-09",
                        "old_shares": "100", "old_cost": "1.0", "fee_rate": "0.005",
                    },
                }
            ]
        }
        latest_payload = {
            "_schema_version": "1.0",
            "funds": [
                {
                    "code": "001", "name": "基金A", "shares": "100", "cost": "1.0",
                    "pending_sells": [{
                        "sell_shares": "10", "sell_date": "2026-05-09",
                        "old_shares": "100", "old_cost": "1.0", "fee_rate": "0.005",
                    }],
                },
                # 别处在 A 等锁期间新写入的基金 — 锁外那份 fl 不含此项
                {"code": "002", "name": "基金B(锁等待期间被别处写入)",
                 "shares": "200", "cost": "2.0"},
            ],
        }
        # R10:loader 改为直接 open + json.load(要区分 missing / decode_error),
        # 不再走 load_json_file,旧的「stub load_json_file 两次返回不同 payload」够不着
        # 真实链了。改用真实文件 + 「取锁那一刻别处写入最新状态」的锁对象模拟并发:
        # 锁外快照读到 legacy(判需迁移)→ 进锁瞬间磁盘被换成 v1.0 最新态 → 锁内重读
        # 必须以最新态为准(且 v1.0 无需再迁移 → 不写盘,磁盘保持别处写入的内容)。
        funds_file.write_text(json.dumps(legacy_payload, ensure_ascii=False), encoding="utf-8")

        class _SwapOnAcquire:
            def __enter__(self):
                funds_file.write_text(
                    json.dumps(latest_payload, ensure_ascii=False), encoding="utf-8")
            def __exit__(self, *args):
                return False

        monkeypatch.setattr(config, "FUNDS_LOCK", _SwapOnAcquire())
        loaded = config.load_funds_at(config.FUNDS_FILE, config.FUNDS_LOCK)
        codes = {item["code"] for item in loaded}
        assert codes == {"001"}
        on_disk = json.loads(funds_file.read_text(encoding="utf-8"))
        assert {i["code"] for i in on_disk["funds"]} == {"001"}


class TestRawStatusLoader:
    """v1.9.23 codex R11-P1#2:`load_funds_raw_with_status_at` 的三条契约 ——
    原始值原样透出(不 Decimal 化)/ 不迁移 / 绝不写盘;三态判据与业务 loader 同源。"""

    def test_raw_values_survive_untouched(self, tmp_path):
        funds_file = tmp_path / "funds.json"
        payload = {"_schema_version": "1.0", "funds": [
            {"code": "100001", "name": "基金A", "shares": "坏值", "cost": "NaN"},
            {"code": "100002", "name": "基金B", "shares": 100, "cost": "1.5000"},
        ]}
        text = json.dumps(payload, ensure_ascii=False)
        funds_file.write_text(text, encoding="utf-8")

        fl, status = config.load_funds_raw_with_status_at(funds_file)
        assert status == config.FUNDS_STATUS_OK
        # 业务 loader 会把这两个值 D() 兜成 Decimal("0") —— raw 链必须原样透出
        assert fl[0]["shares"] == "坏值"
        assert fl[0]["cost"] == "NaN"
        assert fl[1]["shares"] == 100 and not isinstance(fl[1]["shares"], Decimal)
        assert funds_file.read_text(encoding="utf-8") == text, "raw 读绝不写盘"

    def test_raw_does_not_migrate_legacy_schema(self, tmp_path):
        funds_file = tmp_path / "funds.json"
        text = json.dumps({"funds": [
            {"code": "100001", "name": "基金A", "shares": "100", "cost": "1.0",
             "pending_sell": {"sell_shares": "30", "sell_date": "2026-05-09"}},
        ]}, ensure_ascii=False)
        funds_file.write_text(text, encoding="utf-8")

        fl, status = config.load_funds_raw_with_status_at(funds_file)
        assert status == config.FUNDS_STATUS_OK
        # 不迁移:legacy 单值 pending_sell 原样在,health 才能如实报「有未迁移条目」
        assert "pending_sell" in fl[0]
        assert "pending_sells" not in fl[0]
        assert funds_file.read_text(encoding="utf-8") == text, \
            "raw 读在可迁移旧 schema 上也绝不触发迁移落盘"

    def test_raw_status_triage_matches_business_loader(self, tmp_path):
        cases = [
            ("not json {", config.FUNDS_STATUS_DECODE_ERROR),
            ("", config.FUNDS_STATUS_DECODE_ERROR),
            ("null", config.FUNDS_STATUS_LIST_INVALID),
            ("[]", config.FUNDS_STATUS_LIST_INVALID),
            ('"str"', config.FUNDS_STATUS_LIST_INVALID),
            ('{"funds": 42}', config.FUNDS_STATUS_LIST_INVALID),
            ('{}', config.FUNDS_STATUS_OK),
        ]
        for i, (text, expected) in enumerate(cases):
            funds_file = tmp_path / f"funds-{i}.json"
            funds_file.write_text(text, encoding="utf-8")
            fl, status = config.load_funds_raw_with_status_at(funds_file)
            assert status == expected, f"case {text!r}"
            assert fl == [], f"case {text!r} 非常规态必须返回空列表"
            assert funds_file.read_text(encoding="utf-8") == text, \
                f"case {text!r} 损坏态绝不写盘(R10 铁律)"

    def test_raw_missing_file_is_clean_empty(self, tmp_path):
        fl, status = config.load_funds_raw_with_status_at(tmp_path / "absent.json")
        assert (fl, status) == ([], config.FUNDS_STATUS_OK)


class TestMigrationSaveKeepsRawAmounts:
    """v1.9.23 codex R12-P1:迁移落盘只做**结构**迁移,金额保持盘上原值。

    此前 `_funds_snapshot` 先就地 Decimal 化再返回,迁移分支把洗过的行写回磁盘 ——
    legacy 文件上任意一次业务**读**就把 shares="坏值" 永久落成 "0",真实金额与
    health 刚报告的诊断证据被同一个请求覆盖销毁。
    """

    def test_migration_write_back_preserves_unparseable_amounts(self, tmp_path, monkeypatch):
        funds_file = tmp_path / "funds.json"
        funds_file.write_text(json.dumps({
            "funds": [{
                "code": "100001", "name": "基金A", "shares": "坏值", "cost": "1.5000",
                "pending_sell": {"sell_shares": "30", "sell_date": "2026-05-09"},
            }],
        }, ensure_ascii=False), encoding="utf-8")
        monkeypatch.setattr(config, "FUNDS_FILE", funds_file)
        from threading import Lock
        monkeypatch.setattr(config, "FUNDS_LOCK", Lock())

        loaded = config.load_funds_at(config.FUNDS_FILE, config.FUNDS_LOCK)
        # 业务内存视图照旧:D() 兜 0 保住聚合链
        assert loaded[0]["shares"] == Decimal("0")
        assert "pending_sells" in loaded[0]

        on_disk = json.loads(funds_file.read_text(encoding="utf-8"))
        row = on_disk["funds"][0]
        # 结构与金额都只在内存投影；盘上证据逐字保留。
        assert "_schema_version" not in on_disk
        assert "pending_sell" in row and "pending_sells" not in row
        assert row["shares"] == "坏值", f"迁移落盘把脏金额洗掉了: {row['shares']!r}"
        assert row["cost"] == "1.5000"


class TestSavePreservesDirtyAmountRows:
    """v1.9.23 codex R13-P1:整表落盘(save_funds_at 单一咽喉)对「本次写入未触碰、
    盘上金额本就解析不出」的行还原盘上原件 —— CRUD / monitor 结算 / DCA 任何写入者
    改基金 B,都不许把基金 A 的 shares="坏值" 落成 "0"。"""

    def _seed(self, tmp_path, monkeypatch, rows):
        funds_file = tmp_path / "funds.json"
        funds_file.write_text(json.dumps(
            {"_schema_version": "1.1", "funds": rows}, ensure_ascii=False), encoding="utf-8")
        monkeypatch.setattr(config, "FUNDS_FILE", funds_file)
        from threading import Lock
        monkeypatch.setattr(config, "FUNDS_LOCK", Lock())
        return funds_file

    @staticmethod
    def _dirty():
        return {"code": "111111", "name": "脏金额", "shares": "坏值", "cost": "1.5000",
                "total_cost": "150.00"}

    @staticmethod
    def _clean():
        return {"code": "000001", "name": "正常", "shares": "100.00", "cost": "1.2345",
                "total_cost": "123.45"}

    def test_untouched_dirty_row_survives_full_table_save(self, tmp_path, monkeypatch):
        funds_file = self._seed(tmp_path, monkeypatch, [self._dirty(), self._clean()])
        fl = config.load_funds_at(config.FUNDS_FILE, config.FUNDS_LOCK)
        assert fl[0]["shares"] == Decimal("0"), "业务内存视图仍按 D() 兜 0"
        fl[1]["shares"] = Decimal("50.00")          # 模拟任意写入者:只改另一行
        with config.FUNDS_LOCK:
            config.save_funds_at(config.FUNDS_FILE, fl)
        on_disk = json.loads(funds_file.read_text(encoding="utf-8"))["funds"]
        assert on_disk[0]["shares"] == "坏值", f"未触碰行的脏金额被洗掉: {on_disk[0]['shares']!r}"
        assert on_disk[0]["cost"] == "1.5000"
        assert on_disk[1]["shares"] == "50.00", "写入者自己的修改必须照常落盘"

    def test_touching_other_fields_keeps_dirty_slot(self, tmp_path, monkeypatch):
        """★ R14 语义升级(槽位级):写入者改脏金额行的**其它字段**(如分组),
        未显式赋值的脏金额槽位仍保真 —— R13 的「触碰行整行归写入者」残留消除。"""
        funds_file = self._seed(tmp_path, monkeypatch, [self._dirty()])
        fl = config.load_funds_at(config.FUNDS_FILE, config.FUNDS_LOCK)
        fl[0]["group"] = "核心仓"                    # 只动分组,没动 shares
        with config.FUNDS_LOCK:
            config.save_funds_at(config.FUNDS_FILE, fl)
        on_disk = json.loads(funds_file.read_text(encoding="utf-8"))["funds"]
        assert on_disk[0]["group"] == "核心仓"
        assert on_disk[0]["shares"] == "坏值", "没被显式赋值的脏槽位不许连带洗掉"

    def test_explicit_zero_assignment_wins_over_restore(self, tmp_path, monkeypatch):
        """★ R14-P1#1 反例①:写入者**显式**把脏 shares 修成 0 —— 值上与洗数结果
        无法区分,R13 的值比较把用户的修复静默还原成 "坏值"。对象身份判定下,
        显式赋值(哪怕是零)是新对象 → 写入者赢。"""
        funds_file = self._seed(tmp_path, monkeypatch, [self._dirty()])
        fl = config.load_funds_at(config.FUNDS_FILE, config.FUNDS_LOCK)
        fl[0]["shares"] = Decimal("0.00")            # 用户显式修复:新对象,值恰等于洗数结果
        with config.FUNDS_LOCK:
            config.save_funds_at(config.FUNDS_FILE, fl)
        on_disk = json.loads(funds_file.read_text(encoding="utf-8"))["funds"]
        assert on_disk[0]["shares"] == "0.00", \
            f"用户显式修成 0 被还原成脏值: {on_disk[0]['shares']!r}"

    def test_duplicate_legit_row_is_never_mismatched(self, tmp_path, monkeypatch):
        """★ R14-P1#1 反例②:重复 code —— 第一行脏 "坏值",第二行合法 "0"
        (恰好等于脏行的洗数形态)。删掉脏行后,R13 的值匹配把剩下的合法行
        误认成脏行副本、磁盘变回 "坏值"。对象身份判定下登记绑行对象,零碰撞。"""
        dirty = self._dirty()
        # ★ 合法行与脏行的洗数形态**逐字段一致**(同 name 同 cost,仅 shares "0" vs "坏值")
        # —— 这是 R13 值比较的真实碰撞面;字段有任何差异值比较就不相等,测不到该 bug。
        legit = {"code": dirty["code"], "name": dirty["name"], "shares": "0",
                 "cost": dirty["cost"], "total_cost": "0"}
        funds_file = self._seed(tmp_path, monkeypatch, [dirty, legit])
        fl = config.load_funds_at(config.FUNDS_FILE, config.FUNDS_LOCK)
        fl.pop(0)                                    # 删掉脏行(get_fund_index 命中第一行)
        with config.FUNDS_LOCK:
            config.save_funds_at(config.FUNDS_FILE, fl)
        on_disk = json.loads(funds_file.read_text(encoding="utf-8"))["funds"]
        assert len(on_disk) == 1
        assert on_disk[0]["shares"] == "0", \
            f"合法行被误匹配成已删脏行的洗数副本: {on_disk[0]['shares']!r}"

    def test_replaced_container_belongs_to_the_writer(self, tmp_path, monkeypatch):
        """写入者整个换掉容器(item["dca"] = 新 dict):旧容器里的脏槽位登记失效,
        新容器归写入者 —— 不许把旧脏值还原进新容器。"""
        dirty = {"code": "111113", "name": "脏定投", "shares": "1", "cost": "1",
                 "total_cost": "1.00",
                 "dca": {"amount": "坏值", "freq": "daily"}}
        funds_file = self._seed(tmp_path, monkeypatch, [dirty])
        fl = config.load_funds_at(config.FUNDS_FILE, config.FUNDS_LOCK)
        fl[0]["dca"] = {"amount": Decimal("500.00"), "freq": "weekly"}   # 整容器替换
        with config.FUNDS_LOCK:
            config.save_funds_at(config.FUNDS_FILE, fl)
        on_disk = json.loads(funds_file.read_text(encoding="utf-8"))["funds"]
        assert on_disk[0]["dca"] == {"amount": "500.00", "freq": "weekly"}

    def test_deleted_dirty_row_stays_deleted(self, tmp_path, monkeypatch):
        funds_file = self._seed(tmp_path, monkeypatch, [self._dirty(), self._clean()])
        fl = config.load_funds_at(config.FUNDS_FILE, config.FUNDS_LOCK)
        fl.pop(0)                                    # 写入者删掉了脏金额行
        with config.FUNDS_LOCK:
            config.save_funds_at(config.FUNDS_FILE, fl)
        on_disk = json.loads(funds_file.read_text(encoding="utf-8"))["funds"]
        assert [r["code"] for r in on_disk] == ["000001"], "还原逻辑不许复活已删除的行"

    def test_nested_dirty_slots_are_also_preserved(self, tmp_path, monkeypatch):
        """字段图谱单一真源(_iter_money_slots):嵌套槽位(history/pending/dca)的
        脏金额同样受保真保护,不只顶层 shares/cost。"""
        dirty = {"code": "111112", "name": "嵌套脏", "shares": "1", "cost": "1",
                 "total_cost": "1.00",
                 "history": [{"type": "buy", "date": "2026-01-05", "shares": "NaN",
                              "nav": "1.0", "pnl": None}],
                 "dca": {"amount": "坏值", "freq": "daily"}}
        funds_file = self._seed(tmp_path, monkeypatch, [dirty, self._clean()])
        fl = config.load_funds_at(config.FUNDS_FILE, config.FUNDS_LOCK)
        fl[1]["shares"] = Decimal("50.00")
        with config.FUNDS_LOCK:
            config.save_funds_at(config.FUNDS_FILE, fl)
        on_disk = json.loads(funds_file.read_text(encoding="utf-8"))["funds"]
        assert on_disk[0]["history"][0]["shares"] == "NaN"
        assert on_disk[0]["dca"]["amount"] == "坏值"


class TestLegacyProjectionDoesNotWrite:
    """旧 schema 的业务读取只使用锁外快照做内存投影。"""

    def test_read_never_enters_migration_write_lock(self, tmp_path, monkeypatch):

        funds_file = tmp_path / "funds.json"
        legacy_text = json.dumps({"funds": [
            {"code": "000001", "name": "旧", "shares": "1", "cost": "1"}]}, ensure_ascii=False)
        latest_text = json.dumps({"_schema_version": "1.0", "funds": [
            {"code": "000002", "name": "新", "shares": "1", "cost": "1",
             "dca": {"amount": "1e99", "freq": "daily"}}]}, ensure_ascii=False)
        funds_file.write_text(legacy_text, encoding="utf-8")   # 锁外快照:需迁移
        monkeypatch.setattr(config, "FUNDS_FILE", funds_file)

        class _SwapOnAcquire:
            def __enter__(self):
                funds_file.write_text(latest_text, encoding="utf-8")
            def __exit__(self, *args):
                return False

        monkeypatch.setattr(config, "FUNDS_LOCK", _SwapOnAcquire())
        fl = config.load_funds_at(config.FUNDS_FILE, config.FUNDS_LOCK)
        assert [r["code"] for r in fl] == ["000001"]
        on_disk = json.loads(funds_file.read_text(encoding="utf-8"))
        assert on_disk["funds"][0]["code"] == "000001"


class TestTotalCostRollbackDurability:
    def test_restore_fsyncs_temp_before_atomic_replace(self, tmp_path, monkeypatch):
        """回滚字节先刷入临时文件，再替换资金文件。"""
        path = tmp_path / "funds.json"
        path.write_bytes(b"changed")
        events = []
        real_fsync = os.fsync
        real_replace = config._replace_with_retry

        def record_fsync(fd):
            events.append("fsync")
            real_fsync(fd)

        def record_replace(src, dst):
            events.append("replace")
            assert src.read_bytes() == b"original"
            real_replace(src, dst)

        monkeypatch.setattr(migration.os, "fsync", record_fsync)
        monkeypatch.setattr(config, "_replace_with_retry", record_replace)
        migration._restore_original(path, b"original")

        assert events == ["fsync", "replace"]
        assert path.read_bytes() == b"original"
        assert not path.with_name(".funds.json.migration-rollback.tmp").exists()

    def test_restore_fsync_failure_preserves_target_and_error(self, tmp_path, monkeypatch):
        """刷盘失败时不替换目标，原异常上抛并清理临时文件。"""
        path = tmp_path / "funds.json"
        path.write_bytes(b"changed")

        def fail_fsync(_fd):
            raise OSError("rollback fsync failed")

        def unexpected_replace(_src, _dst):
            pytest.fail("fsync 失败后不得替换资金文件")

        monkeypatch.setattr(migration.os, "fsync", fail_fsync)
        monkeypatch.setattr(config, "_replace_with_retry", unexpected_replace)
        with pytest.raises(OSError, match="rollback fsync failed"):
            migration._restore_original(path, b"original")

        assert path.read_bytes() == b"changed"
        assert not path.with_name(".funds.json.migration-rollback.tmp").exists()
