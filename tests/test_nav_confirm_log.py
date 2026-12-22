'v1.9.12 入账账本(core/nav_confirm_log)+ 入账口径聚合(compute_booked_daily_pnl)。'
import copy
import json
import os
from decimal import Decimal

import pytest

from core import nav_confirm_log as ncl
from web.services.daily_pnl_service import _shares_asof_nav_date, compute_booked_daily_pnl


@pytest.fixture
def log_file(tmp_path, monkeypatch):
    f = tmp_path / "nav_confirm_log.json"
    monkeypatch.setattr(ncl, "_LOG_FILE", f)
    ncl._reset_mem_cache()
    yield f
    ncl._reset_mem_cache()


def _act(date, nav, base_nav, rate=1.0, base_date=None, prev_rate=None):
    act = {"date": date, "nav": Decimal(nav), "base_nav": Decimal(base_nav), "rate": rate}
    if base_date is not None:
        act["base_date"] = base_date
    if prev_rate is not None:
        act["prev_rate"] = prev_rate
    return act


def test_load_log_memo_isolated_views_and_external_write(log_file, monkeypatch):
    """身份未变只解析一次；调用方修改与外部覆写都不能污染/绕过 memo。"""
    first_payload = {"meta": {"version": 1}, "funds": {"000001": {"events": []}}}
    second_payload = {"meta": {"version": 2}, "funds": {"000001": {"events": []}}}
    log_file.write_text(json.dumps(first_payload), encoding="utf-8")
    original = ncl.load_json_file
    calls = {"count": 0}

    def counted(*args, **kwargs):
        calls["count"] += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(ncl, "load_json_file", counted)
    first = ncl.load_log()
    first["meta"]["version"] = 99
    assert ncl.load_log()["meta"]["version"] == 1
    assert calls["count"] == 1

    before = log_file.stat()
    log_file.write_text(json.dumps(second_payload), encoding="utf-8")
    # tmpfs can give two rapid same-size writes identical mtime/ctime; make the
    # external in-place update visible to the stat-based memo identity.
    os.utime(log_file, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
    after = log_file.stat()
    assert (after.st_dev, after.st_ino, after.st_size) == (
        before.st_dev, before.st_ino, before.st_size,
    )
    assert after.st_mtime_ns != before.st_mtime_ns
    assert ncl.load_log()["meta"]["version"] == 2
    assert calls["count"] == 2


@pytest.mark.parametrize("damaged", [[], None, {"events": {}}, {"events": None, "last_seen_date": "2026-10-09"}])
def test_strict_booking_only_checks_its_own_funds(log_file, damaged):
    """官净流逐只入账:别的基金项坏了原样写回、不挡路;自己的坏了照旧拒写。旧流程整批写入仍要求整本合法。"""
    act = {"date": "2026-10-12", "nav": "1.1", "base_nav": "1.0", "base_date": "2026-10-09", "rate": 10.0}
    good = {"last_seen_date": "2026-10-09", "last_seen_nav": "1.0", "last_seen_rate": 0.1, "events": []}
    before = {"funds": {"990901": good, "990902": damaged}}
    log_file.write_text(json.dumps(before), encoding="utf-8")
    raw = log_file.read_bytes()
    with pytest.raises(RuntimeError, match="已拒绝覆盖"):
        ncl.observe_codes({"990902": act}, today_iso="2026-10-12", booked_days={"990902": "2026-10-12"})
    assert ncl.observe_batch({"990901": act}, "2026-10-12") == 0 and log_file.read_bytes() == raw
    ncl._reset_mem_cache()
    assert ncl.observe_codes({"990901": act}, today_iso="2026-10-12", booked_days={"990901": "2026-10-12"}).appended == 1
    after = json.loads(log_file.read_text(encoding="utf-8"))
    assert after["funds"]["990902"] == damaged and len(after["funds"]["990901"]["events"]) == 1
    with pytest.raises(ncl.LogUnreadable):
        ncl.load_log_view(("990902",), strict=True)
    assert ncl.load_log_view(("990901", "990903"), strict=True)["funds"].keys() == {"990901"}


def test_load_log_missing_and_corrupt_never_reuse_old_snapshot(log_file):
    log_file.write_text('{"funds":{"000001":{"events":[]}}}', encoding="utf-8")
    assert "000001" in ncl.load_log()["funds"]

    log_file.unlink()
    assert ncl.load_log() == {}

    log_file.write_text('{"funds":', encoding="utf-8")
    assert ncl.load_log() == {}


@pytest.mark.parametrize("body", ['{"funds":', "[]", '{"funds": 7}', None])
def test_unreadable_log_is_never_cached_as_empty(log_file, monkeypatch, body):
    """读不出与「还没有账本」分得开；一次 I/O 错误过后，同一份文件要能重新读出来。"""
    assert ncl.load_log_view(("000001",), strict=True)["funds"] == {}          # 还没有账本:正常的空
    good = '{"funds":{"000001":{"events":[]}}}'
    log_file.write_text(good if body is None else body, encoding="utf-8")
    with monkeypatch.context() as patch:
        if body is None:
            def broken(*_args):
                raise OSError("虚构 I/O 错误")
            patch.setattr(ncl, "load_json_file", broken)
        with pytest.raises(ncl.LogUnreadable):
            ncl.load_log_view(("000001",), strict=True)
        assert ncl.load_log_view(("000001",))["funds"] == {} and ncl.booking_pairs("2026-10-13") == ({}, None)
    if body is None:
        assert "000001" in ncl.load_log_view(("000001",), strict=True)["funds"]


def test_load_log_view_copies_only_requested_funds(log_file):
    log_file.write_text(
        '{"schema":"v1","funds":{"A":{"events":[]},"B":{"events":[]}}}',
        encoding="utf-8",
    )
    view = ncl.load_log_view(["A"])
    assert view == {"schema": "v1", "funds": {"A": {"events": []}}}
    view["funds"]["A"]["events"].append({"bad": True})
    assert ncl.load_log_view(["A"])["funds"]["A"]["events"] == []


class TestObserveBatch:
    @pytest.mark.parametrize("raw", [
        b'{"funds":', b'[]', b'null', b'{"funds": []}',
        b'{"funds": {"000001": []}}',
        b'{"funds": {"000001": {"events": {}}}}',
    ])
    def test_broken_existing_ledger_is_never_overwritten(self, log_file, raw):
        """已有账本读失败或根结构错误时，本轮观测 fail-closed 并保留原字节。"""
        log_file.write_bytes(raw)

        assert ncl.observe_batch(
            {"000001": _act("2026-07-17", "2.0", "1.9")},
            today_iso="2026-07-18",
        ) == 0

        assert log_file.read_bytes() == raw

    def test_first_sight_records_baseline_without_event(self, log_file):
        n = ncl.observe_batch({"000001": _act("2026-07-17", "2.0", "1.9")}, today_iso="2026-07-18")
        assert n == 0
        log = ncl.load_log()
        assert log["funds"]["000001"]["last_seen_date"] == "2026-07-17"
        assert log["funds"]["000001"]["events"] == []

    def test_advance_appends_event_booked_today(self, log_file):
        ncl.observe_batch({"000001": _act("2026-07-17", "2.0", "1.9")}, today_iso="2026-07-18")
        n = ncl.observe_batch({"000001": _act("2026-07-20", "2.2", "2.0")}, today_iso="2026-07-20")
        assert n == 1
        ev = ncl.load_log()["funds"]["000001"]["events"]
        assert len(ev) == 1
        assert ev[0]["nav_date"] == "2026-07-20"
        assert ev[0]["booked_date"] == "2026-07-20"
        # Decimal 经 _json_default 序列化为定点字符串
        assert Decimal(ev[0]["nav"]) == Decimal("2.2")
        assert Decimal(ev[0]["base_nav"]) == Decimal("2.0")

    def test_same_date_and_regression_are_noop(self, log_file):
        ncl.observe_batch({"000001": _act("2026-07-17", "2.0", "1.9")}, today_iso="2026-07-18")
        assert ncl.observe_batch({"000001": _act("2026-07-17", "2.0", "1.9")},
                                 today_iso="2026-07-19") == 0
        # 数据源抖动返旧净值:不产事件、baseline 不回退
        assert ncl.observe_batch({"000001": _act("2026-07-15", "1.8", "1.7")},
                                 today_iso="2026-07-19") == 0
        log = ncl.load_log()
        assert log["funds"]["000001"]["last_seen_date"] == "2026-07-17"
        assert log["funds"]["000001"]["events"] == []

    def test_mem_fast_path_survives_repeat_calls(self, log_file):
        ncl.observe_batch({"000001": _act("2026-07-17", "2.0", "1.9")}, today_iso="2026-07-18")
        mtime = log_file.stat().st_mtime_ns
        # 无前进重复观测走进程内快路径:文件零写入
        for _ in range(3):
            assert ncl.observe_batch({"000001": _act("2026-07-17", "2.0", "1.9")},
                                     today_iso="2026-07-18") == 0
        assert log_file.stat().st_mtime_ns == mtime

    def test_garbage_input_returns_zero(self, log_file):
        assert ncl.observe_batch({}, today_iso="2026-07-20") == 0
        assert ncl.observe_batch({"x": None}, today_iso="2026-07-20") == 0
        assert ncl.observe_batch({"x": {"date": None}}, today_iso="2026-07-20") == 0
        assert ncl.observe_batch({"x": {"date": "bad"}}, today_iso="2026-07-20") == 0

    def test_multi_day_gap_bridged(self, log_file):
        """codex round-3 P1-a:一次前进跨多净值日 → 桥接事件补中间段,两段合计全额不漏。"""
        ncl.observe_batch({"000001": _act("2026-07-15", "1.0", "0.99")}, today_iso="2026-07-16")
        n = ncl.observe_batch(
            # rate 与净值差自洽(0.1/1.1≈9.09%),不触发 round-4 分红判定
            {"000001": _act("2026-07-17", "1.2", "1.1", rate=9.09, base_date="2026-07-16")},
            today_iso="2026-07-20")
        assert n == 2
        ev = ncl.load_log()["funds"]["000001"]["events"]
        assert [e["nav_date"] for e in ev] == ["2026-07-16", "2026-07-17"]
        # 桥接段:last_seen(07-15) nav 1.0 → base_nav 1.1;主段 1.1 → 1.2
        assert Decimal(ev[0]["base_nav"]) == Decimal("1.0")
        assert Decimal(ev[0]["nav"]) == Decimal("1.1")
        assert ev[0]["gap_from"] == "2026-07-15"
        # 聚合两段求和 = 全额 0.2/份
        r = compute_booked_daily_pnl([{"code": "000001", "shares": "50"}],
                                     ncl.load_log(), "2026-07-20")
        assert r["per_code"]["000001"]["amount"] == Decimal("50") * Decimal("0.2")

    def test_bridge_carries_prev_rate_when_single_step_verified(self, log_file):
        """codex round-6 P2-a:prev_rate 反推前净值 ≈ last_seen_nav → 桥接带复权 rate。"""
        ncl.observe_batch({"000001": _act("2026-07-15", "1.0", "0.99")}, today_iso="2026-07-16")
        ncl.observe_batch(
            # base_nav 1.1 / (1+10%) = 1.0 = last_seen → 单披露步坐实,桥接 rate=10.0
            {"000001": _act("2026-07-17", "1.2", "1.1", rate=9.09,
                            base_date="2026-07-16", prev_rate=10.0)},
            today_iso="2026-07-20")
        ev = ncl.load_log()["funds"]["000001"]["events"]
        assert ev[0]["gap_from"] == "2026-07-15"
        assert ev[0]["rate"] == 10.0

    def test_bridge_rate_none_when_multi_step(self, log_file):
        """prev_rate 反推与 last_seen 不吻合(缺口跨多披露步)→ rate=None 维持净值差。"""
        ncl.observe_batch({"000001": _act("2026-07-14", "0.9", "0.89")}, today_iso="2026-07-15")
        ncl.observe_batch(
            # 1.1/(1+10%) = 1.0 ≠ last_seen 0.9 → 多步缺口,不带 rate
            {"000001": _act("2026-07-17", "1.2", "1.1", rate=9.09,
                            base_date="2026-07-16", prev_rate=10.0)},
            today_iso="2026-07-20")
        ev = ncl.load_log()["funds"]["000001"]["events"]
        assert ev[0]["gap_from"] == "2026-07-14"
        assert ev[0]["rate"] is None

    def test_contiguous_advance_no_bridge(self, log_file):
        """base_date == last_seen(正常逐日披露)→ 只有主事件,无桥接。"""
        ncl.observe_batch({"000001": _act("2026-07-16", "1.0", "0.99")}, today_iso="2026-07-17")
        n = ncl.observe_batch(
            {"000001": _act("2026-07-17", "1.1", "1.0", base_date="2026-07-16")},
            today_iso="2026-07-20")
        assert n == 1
        ev = ncl.load_log()["funds"]["000001"]["events"]
        assert [e["nav_date"] for e in ev] == ["2026-07-17"]

    def test_legacy_baseline_without_nav_skips_bridge(self, log_file):
        """老账本无 last_seen_nav → 桥接段算不出,只记主事件(优雅降级)。"""
        from core.config import save_json_file
        save_json_file(ncl._LOG_FILE, {"funds": {"000001": {
            "last_seen_date": "2026-07-15", "events": []}}})
        ncl._reset_mem_cache()
        n = ncl.observe_batch(
            {"000001": _act("2026-07-17", "1.2", "1.1", base_date="2026-07-16")},
            today_iso="2026-07-20")
        assert n == 1
        ev = ncl.load_log()["funds"]["000001"]["events"]
        assert [e["nav_date"] for e in ev] == ["2026-07-17"]

    def test_retention_prunes_old_events(self, log_file):
        ncl.observe_batch({"000001": _act("2026-01-01", "1.0", "0.9")}, today_iso="2026-01-01")
        ncl.observe_batch({"000001": _act("2026-01-02", "1.1", "1.0")}, today_iso="2026-01-02")
        # 远期再入账一条:写路径顺手剪掉超 _RETENTION_DAYS 的旧事件
        ncl.observe_batch({"000001": _act("2026-07-20", "2.0", "1.9")}, today_iso="2026-07-20")
        ev = ncl.load_log()["funds"]["000001"]["events"]
        assert [e["booked_date"] for e in ev] == ["2026-07-20"]


class TestComputeBookedDailyPnl:
    def test_cold_start_empty_log(self):
        funds = [{"code": "A", "shares": "100"}]
        r = compute_booked_daily_pnl(funds, {}, "2026-07-20")
        assert r["booked_date"] is None
        assert r["per_code"] == {}
        assert r["booked_count"] == 0 and r["booked_missing_count"] == 1

    def _log(self, events_by_code):
        return {"funds": {c: {"last_seen_date": "x", "events": evs}
                          for c, evs in events_by_code.items()}}

    def test_adding_to_imported_position_never_earns_the_opening_day(self):
        item = {"code": "990001", "created": "2026-03-10", "shares": "100"}
        log = self._log({"990001": [{"nav_date": "2026-03-10", "booked_date": "2026-03-11",
                                     "nav": "1.1", "base_nav": "1", "rate": 10}]})

        def booked():
            return compute_booked_daily_pnl([item], log, "2026-03-11")["per_code"]["990001"]["amount"]

        assert booked() == 0
        item.update(shares="150", history=[{"type": "buy", "date": "2026-03-11", "shares": "50"}])
        assert booked() == 0
        assert _shares_asof_nav_date(item, "2026-03-11") == 100
        item["history"].extend([{"type": "buy", "date": "2026-03-06", "shares": "30"},
                                {"type": "sell", "date": "2026-03-09", "shares": "10"}])
        item["pending_sells"] = [{"sell_date": "2026-03-09", "sell_shares": "5"}]
        assert booked() == Decimal("1.5")

    def test_latest_booked_date_wins_and_missing_counted(self):
        log = self._log({
            "A": [{"nav_date": "2026-07-20", "booked_date": "2026-07-20", "nav": "2.2", "base_nav": "2.0"}],
            "B": [{"nav_date": "2026-07-18", "booked_date": "2026-07-18", "nav": "1.1", "base_nav": "1.0"}],
        })
        funds = [{"code": "A", "shares": "100"}, {"code": "B", "shares": "50"}]
        r = compute_booked_daily_pnl(funds, log, "2026-07-20")
        assert r["booked_date"] == "2026-07-20"
        assert r["per_code"]["A"]["amount"] == Decimal("20.0")
        assert "B" not in r["per_code"]  # B 最新入账日无事件 → 计 missing
        assert r["booked_count"] == 1 and r["booked_missing_count"] == 1

    def test_same_day_multi_events_sum(self):
        # FOF 一晚补披露两天:两条事件同 booked_date,金额求和、nav_dates 升序
        log = self._log({"A": [
            {"nav_date": "2026-07-19", "booked_date": "2026-07-21", "nav": "1.05", "base_nav": "1.00"},
            {"nav_date": "2026-07-20", "booked_date": "2026-07-21", "nav": "1.10", "base_nav": "1.05"},
        ]})
        r = compute_booked_daily_pnl([{"code": "A", "shares": "50"}], log, "2026-07-21")
        assert r["per_code"]["A"]["amount"] == Decimal("5.0")
        assert r["per_code"]["A"]["nav_dates"] == ["2026-07-19", "2026-07-20"]

    def test_future_booked_date_ignored(self):
        log = self._log({"A": [
            {"nav_date": "2026-07-20", "booked_date": "2026-07-22", "nav": "2.2", "base_nav": "2.0"},
            {"nav_date": "2026-07-18", "booked_date": "2026-07-18", "nav": "2.0", "base_nav": "1.9"},
        ]})
        r = compute_booked_daily_pnl([{"code": "A", "shares": "10"}], log, "2026-07-20")
        assert r["booked_date"] == "2026-07-18"
        assert r["per_code"]["A"]["amount"] == Decimal("1.0")

    def test_held_only_and_bad_rows_skipped(self):
        log = self._log({
            "A": [{"nav_date": "2026-07-20", "booked_date": "2026-07-20", "nav": "2.2", "base_nav": "2.0"}],
            "Z": [{"nav_date": "2026-07-20", "booked_date": "2026-07-20", "nav": "9", "base_nav": "8"}],
        })
        funds = [
            {"code": "A", "shares": "100"},
            {"code": "Z", "shares": "0"},          # 未持仓:不入账不计 missing
            {"code": "B", "shares": "not-a-num"},  # 脏行:跳过
            {"shares": "10"},                       # 缺 code:跳过
        ]
        r = compute_booked_daily_pnl(funds, log, "2026-07-20")
        assert set(r["per_code"]) == {"A"}
        assert r["booked_count"] == 1 and r["booked_missing_count"] == 0

    def test_interim_buy_uses_nav_period_shares(self):
        """codex round-1 P1:晚披露期间新买的份额不得白得历史净值收益。"""
        log = self._log({"A": [
            {"nav_date": "2026-07-17", "booked_date": "2026-07-20", "nav": "2.0", "base_nav": "1.9"},
        ]})
        funds = [{"code": "A", "shares": "300",
                  "history": [{"type": "buy", "date": "2026-07-15", "shares": "100"},
                              {"type": "buy", "date": "2026-07-20", "shares": "200"}]}]
        r = compute_booked_daily_pnl(funds, log, "2026-07-20")
        # 只有 07-15 买的 100 份享 07-17 涨跌;07-20 新买 200 份逆推剔除
        assert r["per_code"]["A"]["amount"] == Decimal("100") * Decimal("0.1")

    def test_bridge_with_trades_in_gap_skipped(self):
        """codex round-6 P2-b:缺口内有买卖的桥接事件整段 Δ 无法归属 → 保守跳过,主事件照记。"""
        log = self._log({"A": [
            {"nav_date": "2026-07-16", "booked_date": "2026-07-20", "nav": "1.1",
             "base_nav": "1.0", "rate": None, "gap_from": "2026-07-14"},
            {"nav_date": "2026-07-17", "booked_date": "2026-07-20", "nav": "1.2",
             "base_nav": "1.1", "rate": None},
        ]})
        funds = [{"code": "A", "shares": "150",
                  "history": [{"type": "buy", "date": "2026-07-10", "shares": "100"},
                              {"type": "buy", "date": "2026-07-15", "shares": "50"}]}]
        r = compute_booked_daily_pnl(funds, log, "2026-07-20")
        # 桥接(gap 07-14→07-16,内含 07-15 买入)跳过;主事件 07-17 用 150 份 × 0.1
        assert r["per_code"]["A"]["amount"] == Decimal("150") * Decimal("0.1")
        assert r["per_code"]["A"]["nav_dates"] == ["2026-07-17"]

    def test_bridge_event_is_skipped_when_history_container_is_broken(self):
        """★ v1.9.23 codex R8-P1#1:坏容器必须 **fail-closed 跳过**,不是照记。

        R7 那版(本用例的上一稿)把 fail-open 锁成了绿灯:容器坏 → 读不出流水 →
        `_has_trades_in_gap` 判「缺口内无交易」→ 桥接照记。方向反了 ——
        同一行数据,**流水读得出来时反而跳过、读不出来时反而入账**:

            history=[{"type":"buy","date":"2026-07-15"}]  → 跳过(正确)
            history=7(同一笔交易还在盘上,只是读不出来) → 旧版入账 15.0
        """
        log = self._log({"A": [
            {"nav_date": "2026-07-16", "booked_date": "2026-07-20", "nav": "1.1",
             "base_nav": "1.0", "rate": None, "gap_from": "2026-07-14"},
        ]})
        # 对照组:流水干净且缺口内确有买入 → 跳过
        clean = [{"code": "A", "shares": "150",
                  "history": [{"type": "buy", "date": "2026-07-15", "shares": "50"}]}]
        assert compute_booked_daily_pnl(clean, log, "2026-07-20")["per_code"] == {}
        # 坏容器:同样跳过,且这只基金记进「待披露」而不是凭空多一笔收益
        for bad in (7, {"k": "v"}, "字符串", True, 0.5, None):
            r = compute_booked_daily_pnl(
                [{"code": "A", "shares": "150", "history": bad}], log, "2026-07-20")
            assert r["per_code"] == {}, f"history={bad!r} 仍在入账 —— fail-open"
            assert r["booked_missing_count"] == 1

    def test_broken_containers_block_reverse_derivation_entirely(self):
        """R8-P1#1 的另一半:`_shares_asof_nav_date` 遇坏容器返回 None = 不可计算。

        它不只是 gap 分支的事 —— **普通(非桥接)事件**同样要跳过:逆推份额本来就是
        为了修正「晚披露期间买卖过」才做的,流水读不出来时拿当前份额去乘 Δnav,
        记出来的是一笔**已知不可信**的账,而入账口径的数是要跟银行对的。
        """
        log = self._log({"A": [
            {"nav_date": "2026-07-17", "booked_date": "2026-07-20", "nav": "1.1", "base_nav": "1.0"},
        ]})
        base = {"code": "A", "shares": "150",
                "pending_sells": [{"sell_date": "2026-07-18", "sell_shares": "30"}],
                "failed_pending": [{"sell_date": "2026-07-19", "sell_shares": "20"}]}
        # 干净:150 现份额 + 已扣未落账的 50 → 净值日适用 200 份
        assert compute_booked_daily_pnl([dict(base)], log, "2026-07-20")[
            "per_code"]["A"]["amount"] == Decimal("200") * Decimal("0.1")
        # 逆推依赖的三个容器各坏一个 + legacy 单值坏掉,都必须跳过
        for field, bad in (("history", 7), ("pending_sells", "x"),
                           ("failed_pending", {"k": 1}), ("pending_sell", "不是 dict")):
            r = compute_booked_daily_pnl([{**base, field: bad}], log, "2026-07-20")
            assert r["per_code"] == {}, f"{field}={bad!r} 仍在入账"
        # 买入侧容器不参与逆推(还没结算、不影响当前份额)→ 坏了也不该拦
        for field in ("pending_buys", "failed_pending_buys"):
            r = compute_booked_daily_pnl([{**base, field: 7}], log, "2026-07-20")
            assert r["per_code"]["A"]["amount"] == Decimal("200") * Decimal("0.1"), \
                f"{field} 与份额逆推无关,不该被误伤(过度 fail-closed 也是 bug)"

    def test_non_dict_entries_also_block_the_reverse_derivation(self):
        """★ v1.9.23 codex R9-P1#1:R8 只验了**容器外壳**,条目那层还是漏的。

        `rows_of` 会静默过滤掉非 dict 条目 —— 于是 `history=[7]` 又被解释成
        「确定没有交易」,桥接与普通事件双双照记(实测都入账 15.0)。
        同一个坑往里挪了一层:收口收到哪一层,fail-open 就退到下一层。
        """
        bridge = self._log({"A": [
            {"nav_date": "2026-07-16", "booked_date": "2026-07-20", "nav": "1.1",
             "base_nav": "1.0", "rate": None, "gap_from": "2026-07-14"},
        ]})
        plain = self._log({"A": [
            {"nav_date": "2026-07-17", "booked_date": "2026-07-20", "nav": "1.1", "base_nav": "1.0"},
        ]})
        for field in ("history", "pending_sells", "failed_pending"):
            row = {"code": "A", "shares": "150", field: [7]}
            assert compute_booked_daily_pnl([row], bridge, "2026-07-20")["per_code"] == {}, field
            assert compute_booked_daily_pnl([row], plain, "2026-07-20")["per_code"] == {}, field

    def test_unreadable_key_fields_also_block_the_reverse_derivation(self):
        """条目是 dict 但**关键字段读不出来**同样算不可计算。

        `history=[{"type":"buy","date":"坏日期"}]` 时 `_digits8` 返回空,那一行被
        `if not hd: continue` 悄悄跳过 —— 等于这笔买入不存在。份额侧更隐蔽:
        项目的 `D()` 对非法值是**按 0 兜底 + warning**、不抛,所以 `shares="不是数"`
        会静默变成 0 份(R9 这一版第一稿就漏在这里,探针显示它仍然照记)。
        """
        plain = self._log({"A": [
            {"nav_date": "2026-07-17", "booked_date": "2026-07-20", "nav": "1.1", "base_nav": "1.0"},
        ]})
        bad_rows = [
            {"history": [{"type": "buy", "date": "坏日期", "shares": "50"}]},
            {"history": [{"type": "buy", "date": "2026-07-01", "shares": "不是数"}]},
            {"history": [{"type": "buy", "date": "2026-07-01", "shares": {"x": 1}}]},
            {"history": [{"type": "buy", "date": "2026-07-01", "shares": "NaN"}]},
            {"pending_sells": [{"sell_date": "x", "sell_shares": "1"}]},
            {"failed_pending": [{"sell_date": "2026-07-01", "sell_shares": "坏"}]},
            {"pending_sell": {"sell_date": "x", "sell_shares": "1"}},
        ]
        for extra in bad_rows:
            row = {"code": "A", "shares": "150", **extra}
            assert compute_booked_daily_pnl([row], plain, "2026-07-20")["per_code"] == {}, extra

    def test_reverse_derivation_is_not_over_blocked(self):
        """反向锚:过度 fail-closed 也是 bug —— 干净数据必须照常入账。"""
        plain = self._log({"A": [
            {"nav_date": "2026-07-17", "booked_date": "2026-07-20", "nav": "1.1", "base_nav": "1.0"},
        ]})


        fine_rows = [
            {},                                                        # 完全没有流水
            {"history": []},
            {"history": [{"type": "buy", "date": "2026-07-01", "shares": 50}]},        # int
            {"history": [{"type": "sell", "date": "2026-07-01", "shares": 10.5}]},     # float
            {"history": [{"type": "buy", "date": "20260701", "shares": "50"}]},        # 紧凑日期
            {"history": [{"type": "buy", "date": " 2026-07-01 ", "shares": "50"}]},    # 日期带空白
            {"pending_buys": [7]}, {"failed_pending_buys": [7]},                       # 买入侧不影响份额
            {"pending_sells": [{"sell_date": "2026-07-18", "sell_shares": "30"}]},     # 合法 pending
            {"pending_sell": {"sell_date": "2026-07-18", "sell_shares": "30"}},        # legacy 单值
        ]
        for extra in fine_rows:
            row = {"code": "A", "shares": "150", **extra}
            assert compute_booked_daily_pnl([row], plain, "2026-07-20")["per_code"], extra
        # 行级 shares 缺失 = watchlist 兼容按 0(不算坏);无 pending 可加回 → 0 份不入账,
        # 但也**不该**报 broken —— 直接验守门本身。
        from web.services.daily_pnl_service import _reverse_inputs_broken
        assert _reverse_inputs_broken({"code": "A", "history": []}) is False

    def test_r10_missing_or_unknown_fields_block_instead_of_defaulting(self):

        plain = self._log({"A": [
            {"nav_date": "2026-07-17", "booked_date": "2026-07-20", "nav": "1.1", "base_nav": "1.0"},
        ]})
        blocked = [
            {"history": [{"type": "buy", "date": "2026-07-01"}]},                     # 缺份额
            {"history": [{"type": "sell", "date": "2026-07-01", "shares": ""}]},      # 空串份额
            {"history": [{"type": "buy", "date": "2026-07-01", "shares": "0"}]},      # 0 份
            {"history": [{"type": "buy", "date": "2026-07-01", "shares": "-5"}]},     # 负份额
            {"history": [{"type": "dividend", "date": "2026-07-01", "amount": "1"}]}, # 未知 type
            {"history": [{"date": "2026-07-01", "shares": "50"}]},                    # 缺 type
            {"history": [{"type": "buy", "date": "2026-99-99", "shares": "50"}]},     # 非法日历日
            {"history": [{"type": "buy", "date": "x2026-07-01", "shares": "50"}]},    # 前缀垃圾日期
            {"pending_sells": [{"sell_date": "2026-07-18"}]},                         # pending 缺份额
            {"pending_sells": [{"sell_date": "2026-07-18", "sell_shares": "0"}]},     # pending 0 份
            {"shares": "坏值",
             "pending_sells": [{"sell_date": "2026-07-18", "sell_shares": "30"}]},    # 行级脏份额
            {"shares": "-1"},                                                         # 行级负份额
        ]
        for extra in blocked:
            row = {"code": "A", "shares": "150", **extra}
            assert compute_booked_daily_pnl([row], plain, "2026-07-20")["per_code"] == {}, extra

    def test_dividend_day_uses_adjusted_rate(self):
        """codex round-4 P1:除息日净值差含除权跌幅,改用复权 rate 记收益(分红加回)。"""
        log = self._log({"A": [
            # 派现 0.5/份:净值 1.5→1.0,官方日涨幅(复权)+1.0% → 真收益 = 1.5×1% = 0.015/份
            {"nav_date": "2026-07-20", "booked_date": "2026-07-20",
             "nav": "1.0", "base_nav": "1.5", "rate": 1.0},
        ]})
        r = compute_booked_daily_pnl([{"code": "A", "shares": "1000"}], log, "2026-07-20")
        assert r["per_code"]["A"]["amount"] == Decimal("1000") * Decimal("1.5") * Decimal("0.01")

    def test_normal_day_keeps_exact_nav_diff(self):
        """常规日 rate 与净值差一致(舍入带内)→ 仍用精确净值差,不引入 rate 舍入误差。"""
        log = self._log({"A": [
            # Δ=0.2/2.0=+10.00%,rate 给 10.0 → 一致,用 Δnav 精确值
            {"nav_date": "2026-07-20", "booked_date": "2026-07-20",
             "nav": "2.2", "base_nav": "2.0", "rate": 10.0},
        ]})
        r = compute_booked_daily_pnl([{"code": "A", "shares": "100"}], log, "2026-07-20")
        assert r["per_code"]["A"]["amount"] == Decimal("20.0")

    def test_cleared_before_disclosure_still_booked(self):

        log = self._log({
            "A": [{"nav_date": "2026-07-20", "booked_date": "2026-07-20", "nav": "2.2", "base_nav": "2.0"}],
            "C": [{"nav_date": "2026-07-17", "booked_date": "2026-07-20", "nav": "1.1", "base_nav": "1.0"}],
        })
        funds = [
            {"code": "A", "shares": "100"},
            # C:07-10 买 100 份,07-19 全卖(净值日 07-17 之后)→ 当前 0 份,但 07-17 涨跌
            # 属于当时持有的 100 份,披露日(07-20)仍应入账
            {"code": "C", "shares": "0",
             "history": [{"type": "buy", "date": "2026-07-10", "shares": "100"},
                         {"type": "sell", "date": "2026-07-19", "shares": "100"}]},
        ]
        r = compute_booked_daily_pnl(funds, log, "2026-07-20")
        assert r["booked_date"] == "2026-07-20"
        assert r["per_code"]["A"]["amount"] == Decimal("20.0")
        assert r["per_code"]["C"]["amount"] == Decimal("100") * Decimal("0.1")
        assert r["booked_count"] == 2
        # missing 只数当前持仓:A 已入账 → 0(C 已清仓不算"待披露")
        assert r["booked_missing_count"] == 0

    def test_long_cleared_fund_does_not_resurface(self):
        """久清基金(无逆推份额)的新披露不复活成入账,也不干扰 booked_date 判定。"""
        log = self._log({
            "Z": [{"nav_date": "2026-07-20", "booked_date": "2026-07-20", "nav": "9", "base_nav": "8"}],
            "A": [{"nav_date": "2026-07-18", "booked_date": "2026-07-18", "nav": "2.1", "base_nav": "2.0"}],
        })
        funds = [{"code": "A", "shares": "10"}, {"code": "Z", "shares": "0"}]
        r = compute_booked_daily_pnl(funds, log, "2026-07-20")
        # Z 无份额可归属 → 其 07-20 事件无效,booked_date 落在 A 的 07-18
        assert r["booked_date"] == "2026-07-18"
        assert set(r["per_code"]) == {"A"}

    def test_broken_event_amount_skipped(self):
        log = self._log({"A": [
            {"nav_date": "2026-07-20", "booked_date": "2026-07-20", "nav": None, "base_nav": "2.0"},
        ]})
        r = compute_booked_daily_pnl([{"code": "A", "shares": "10"}], log, "2026-07-20")
        # 金额算不出的半坏事件整条无效(round-2 起在 booked_date 判定前过滤)——
        # 不入账、也不带出一个空总数的入账日
        assert r["booked_date"] is None
        assert r["per_code"] == {}
        assert r["booked_missing_count"] == 1

    def test_r10_dirty_event_values_never_book_via_zero_fallback(self):
        """★ R10-P1#3:事件字段不能拿 `D()` 当校验 —— 它对坏值兜 0 不抛。

        探针实测三种假账:nav="坏值" → 0 → 记出 -base_nav×份额的巨额假亏损(-150);
        nav=0/负 同一形态;nav_date 读不出来 → 拿当前份额记一笔归属不明的收益。
        改严格解析后这些事件必须**整条跳过**(宁可 missing 等下轮披露)。
        """
        bad_events = [
            {"nav": "坏值", "base_nav": "1.5"},
            {"nav": "1.6", "base_nav": "坏值"},
            {"nav": "0", "base_nav": "1.5"},                    # 净值恒正,0 只能是坏数据
            {"nav": "-1.6", "base_nav": "1.5"},
            {"nav": "NaN", "base_nav": "1.5"},
            {"nav": True, "base_nav": "1.5"},                   # bool 被 D() 当 0
            {"nav": "1.6", "base_nav": "1.5", "nav_date": "x2026-07-19"},
            {"nav": "1.6", "base_nav": "1.5", "nav_date": None},
            {"nav": "1.6", "base_nav": "1.5", "booked_date": "2026-99-99"},  # 假日历入账日
        ]
        for ev in bad_events:
            full = {"nav_date": "2026-07-20", "booked_date": "2026-07-20", **ev}
            r = compute_booked_daily_pnl(
                [{"code": "A", "shares": "100"}], self._log({"A": [full]}), "2026-07-20")
            assert r["per_code"] == {}, ev

    def test_r10_dirty_rate_keeps_true_nav_diff_instead_of_zeroing(self):
        """★ R10-P1#3 后半:rate="坏值" 此前被 `D()` 兜成 0 → 触发分红修正分支 →
        delta = base×0 = 0,**真实净值差被覆盖成 0**(探针实测 +10 → 0)。
        rate 脏值的正确语义 = 「没有可用的复权 rate」→ 保持净值差口径。"""
        for bad_rate in ("坏值", "NaN", {}, True):
            log = self._log({"A": [
                {"nav_date": "2026-07-20", "booked_date": "2026-07-20",
                 "nav": "1.6", "base_nav": "1.5", "rate": bad_rate},
            ]})
            r = compute_booked_daily_pnl([{"code": "A", "shares": "100"}], log, "2026-07-20")
            assert r["per_code"]["A"]["amount"] == Decimal("100") * Decimal("0.1"), bad_rate


class TestSharesAsofNavDate:
    """codex round-1 P1:事件净值日适用份额逆推(D 日买入不享 D 日涨跌,D 日卖出仍享)。"""

    def test_no_history_returns_current(self):
        assert _shares_asof_nav_date({"shares": "100"}, "2026-07-17") == Decimal("100")

    def test_buy_on_or_after_nav_date_reversed(self):
        item = {"shares": "300", "history": [
            {"type": "buy", "date": "2026-07-10", "shares": "100"},
            {"type": "buy", "date": "2026-07-17", "shares": "80"},   # 净值日当天买:不享当日
            {"type": "buy", "date": "2026-07-19", "shares": "120"},  # 之后买:不享
        ]}
        assert _shares_asof_nav_date(item, "2026-07-17") == Decimal("100")

    def test_sell_on_or_after_nav_date_added_back(self):
        item = {"shares": "50", "history": [
            {"type": "buy", "date": "2026-07-10", "shares": "100"},
            {"type": "sell", "date": "2026-07-17", "shares": "50"},  # 净值日当天卖:按当日净值赎回,仍享
        ]}
        assert _shares_asof_nav_date(item, "2026-07-17") == Decimal("100")

    def test_pending_sell_added_back(self):
        # v1.6.37 sell 立扣 shares、history 未落账 → pending_sells 的 sell_date≥净值日要加回
        item = {"shares": "60", "history": [{"type": "buy", "date": "2026-07-10", "shares": "100"}],
                "pending_sells": [{"sell_date": "2026-07-18", "sell_shares": "40"}]}
        assert _shares_asof_nav_date(item, "2026-07-17") == Decimal("100")

    def test_negative_reconstruction_falls_back_to_current(self):
        # 流水不自洽(分红再投等未记流水):逆推出负 → 回退当前份额,保守不劣于旧行为
        item = {"shares": "10", "history": [{"type": "buy", "date": "2026-07-19", "shares": "999"}]}
        assert _shares_asof_nav_date(item, "2026-07-17") == Decimal("10")

    def test_no_history_created_gate(self):
        """codex round-3 P1-b:无买入流水的导入持仓,建仓日(含当日)前的净值日 → 0 份。"""
        item = {"shares": "100", "created": "2026-07-18"}
        assert _shares_asof_nav_date(item, "2026-07-17") == Decimal("0")
        assert _shares_asof_nav_date(item, "2026-07-18") == Decimal("0")
        assert _shares_asof_nav_date(item, "2026-07-19") == Decimal("100")

    def test_earlier_transactions_untouched(self):
        item = {"shares": "150", "history": [
            {"type": "buy", "date": "2026-07-10", "shares": "100"},
            {"type": "buy", "date": "2026-07-16", "shares": "50"},
        ]}
        assert _shares_asof_nav_date(item, "2026-07-17") == Decimal("150")


class TestCalendarDateGuards:
    """codex round-4 P2:形状合法但日历非法/未来的日期不得推进 baseline。"""

    def test_illegal_calendar_date_ignored(self, log_file):
        ncl.observe_batch({"000001": _act("2026-07-17", "2.0", "1.9")}, today_iso="2026-07-18")
        n = ncl.observe_batch({"000001": _act("9999-99-99", "2.2", "2.0")}, today_iso="2026-07-20")
        assert n == 0
        log = ncl.load_log()
        assert log["funds"]["000001"]["last_seen_date"] == "2026-07-17"
        # 后续真实前进不受毒化,照常入账
        n = ncl.observe_batch({"000001": _act("2026-07-20", "2.2", "2.0")}, today_iso="2026-07-20")
        assert n == 1

    def test_future_date_ignored(self, log_file):
        ncl.observe_batch({"000001": _act("2026-07-17", "2.0", "1.9")}, today_iso="2026-07-18")
        # 形状/日历都合法但晚于观测日:净值日不可能在未来,视为上游脏值
        n = ncl.observe_batch({"000001": _act("2099-01-01", "9.9", "9.0")}, today_iso="2026-07-20")
        assert n == 0
        assert ncl.load_log()["funds"]["000001"]["last_seen_date"] == "2026-07-17"


class TestPositionsColdStartWiring:
    """codex round-7 P2:冷启动(booked_date=None)不给 position 行挂 booked 字段 ——
    前端 computeStat/compact 以「字段是否存在」判 booked 模式,挂 null 会错切到 `--`。"""

    def _fixture(self):
        fund_list = [{"code": "000001", "name": "测试基金", "shares": "100",
                      "cost": "1", "created": "2026-01-01"}]
        cache = {"000001": {"actual": {"nav": "1.1", "base_nav": "1.0",
                                       "date": "2026-07-20", "rate": 10.0}}}
        monitor_data = {"fund_list": fund_list, "results": []}
        return fund_list, cache, monitor_data

    def test_cold_start_omits_booked_fields(self, monkeypatch):
        from web import fund_ops
        fund_list, cache, monitor_data = self._fixture()
        monkeypatch.setattr("core.nav_confirm_log.load_log_view", lambda _codes: {})
        out = fund_ops._build_positions_from_cache(cache, fund_list, monitor_data)
        assert out["booked_date"] is None
        assert out["booked_daily_pnl"] is None
        assert "booked_daily_pnl" not in out["positions"][0]
        assert "booked_nav_dates" not in out["positions"][0]

    def test_warm_ledger_attaches_row_fields(self, monkeypatch):
        from web import fund_ops
        fund_list, cache, monitor_data = self._fixture()
        log = {"funds": {"000001": {"last_seen_date": "2026-07-20", "events": [
            {"nav_date": "2026-07-20", "booked_date": "2026-07-20",
             "nav": "1.1", "base_nav": "1.0", "rate": 10.0}]}}}
        monkeypatch.setattr("core.nav_confirm_log.load_log_view", lambda _codes: log)
        out = fund_ops._build_positions_from_cache(cache, fund_list, monitor_data)
        assert out["booked_date"] == "2026-07-20"
        assert abs(out["positions"][0]["booked_daily_pnl"] - 10.0) < 1e-9
        assert out["positions"][0]["booked_nav_dates"] == ["2026-07-20"]
        assert abs(out["booked_daily_pnl"] - 10.0) < 1e-9

    def test_rejected_future_date_books_when_it_arrives(self, log_file):
        """codex round-9 P2:被未来闸拒收的日期不得进 mem 快路径缓存 ——
        同一净值日到期后必须照常入账,不能被"已见过"跳过。"""
        ncl.observe_batch({"000001": _act("2026-07-17", "2.0", "1.9")}, today_iso="2026-07-18")
        # 上游返未来日期 07-21(今天 07-20):拒收
        assert ncl.observe_batch({"000001": _act("2026-07-21", "2.2", "2.0")},
                                 today_iso="2026-07-20") == 0
        # 次日 07-21 到期,同一 act 再来:必须正常入账(修复前被 mem 快路径跳过)
        assert ncl.observe_batch({"000001": _act("2026-07-21", "2.2", "2.0")},
                                 today_iso="2026-07-21") == 1
        ev = ncl.load_log()["funds"]["000001"]["events"]
        assert [e["nav_date"] for e in ev] == ["2026-07-21"]

    def test_incomplete_observation_retries_next_cycle(self, log_file):
        """codex round-10 P1:要素不全的观测不推进 baseline —— 同日补全后照常入账。"""
        ncl.observe_batch({"000001": _act("2026-07-17", "2.0", "1.9")}, today_iso="2026-07-18")
        # 前进日 07-20 但 base_nav 缺失(上游瞬时残缺):不推进、不入账
        broken = {"date": "2026-07-20", "nav": Decimal("2.2"), "base_nav": None, "rate": 10.0}
        assert ncl.observe_batch({"000001": broken}, today_iso="2026-07-20") == 0
        assert ncl.load_log()["funds"]["000001"]["last_seen_date"] == "2026-07-17"
        # 下轮同日完整观测:必须正常入账(修复前被 date<=last 拒掉,该日永久丢失)
        assert ncl.observe_batch({"000001": _act("2026-07-20", "2.2", "2.0")},
                                 today_iso="2026-07-20") == 1
        ev = ncl.load_log()["funds"]["000001"]["events"]
        assert [e["nav_date"] for e in ev] == ["2026-07-20"]

    def test_no_change_no_disk_write(self, log_file):
        """无任何变更的慢路径调用不空写盘(mem 清空后重入也只读不写)。"""
        ncl.observe_batch({"000001": _act("2026-07-17", "2.0", "1.9")}, today_iso="2026-07-18")
        mtime = log_file.stat().st_mtime_ns
        ncl._reset_mem_cache()  # 强制走慢路径
        assert ncl.observe_batch({"000001": _act("2026-07-17", "2.0", "1.9")},
                                 today_iso="2026-07-18") == 0
        assert log_file.stat().st_mtime_ns == mtime


class TestRevisionEvents:
    'v1.12.44。'

    def _booked(self, funds=None, today="2026-10-23"):
        funds = funds or [{"code": "000001", "shares": "100"}]
        return compute_booked_daily_pnl(funds, ncl.load_log(), today)

    def _amount(self, today, funds=None):
        r = self._booked(funds, today)
        assert r["booked_date"] == today
        return r["per_code"]["000001"]["amount"]

    def _all_events(self):
        return ncl.load_log()["funds"]["000001"]["events"]

    def _phantom_1019(self, nav="2.0850", rate=0.0, today="2026-10-21"):
        ncl.observe_batch({"000001": _act("2026-10-16", "2.0850", "2.1420", rate=-2.66)}, today_iso="2026-10-17")
        assert ncl.observe_batch({"000001": _act("2026-10-19", nav, "2.0850", rate=rate)}, today_iso=today) == 1

    def test_phantom_then_real_same_date_is_revised(self, log_file):
        self._phantom_1019()
        # 上游撤回:最新又回到 10-16 —— 不产事件、不回退
        assert ncl.observe_batch({"000001": _act("2026-10-16", "2.0850", "2.1420", rate=-2.66)},
                                 today_iso="2026-10-21") == 0
        assert ncl.observe_batch({"000001": _act("2026-10-19", "2.0400", "2.0850", rate=-2.16)},
                                 today_iso="2026-10-22") == 1
        rev = self._all_events()[-1]
        assert rev["nav_date"] == "2026-10-19" and rev["booked_date"] == "2026-10-22"
        assert rev["revision_of"] == "2026-10-19"
        assert Decimal(rev["nav"]) == Decimal("2.0400") and Decimal(rev["base_nav"]) == Decimal("2.0850")
        assert rev["rate"] == -2.16
        assert Decimal(rev["replaces"]["nav"]) == Decimal("2.0850") and rev["replaces"]["rate"] == 0.0
        ent = ncl.load_log()["funds"]["000001"]
        assert ent["last_seen_date"] == "2026-10-19" and Decimal(ent["last_seen_nav"]) == Decimal("2.0400")
        assert self._amount("2026-10-22") == Decimal("100") * Decimal("-0.0450")

    def test_same_date_revision_keeps_dividend_adjustment(self, log_file):
        """Review R1 P1:真值是除息日(派 0.10、复权涨幅 0)→ 修订不记派现造成的净值落差。"""
        self._phantom_1019(nav="2.1000", rate=0.72)          # 占位行当初记了 +0.015/份
        assert ncl.observe_batch({"000001": _act("2026-10-19", "1.9850", "2.0850", rate=0.0)},
                                 today_iso="2026-10-22") == 1
        assert self._amount("2026-10-22") == Decimal("100") * Decimal("-0.0150"), "只冲掉占位的 +0.015,不记派现落差"
        assert Decimal(ncl.load_log()["funds"]["000001"]["last_seen_nav"]) == Decimal("1.9850")

    def test_same_dividend_delta_moves_baseline_without_event(self, log_file):
        """占位 0 元、真值除息复权后也是 0:入账 Δ 不变不产事件,但基线净值换成真值。"""
        self._phantom_1019()
        assert ncl.observe_batch({"000001": _act("2026-10-19", "1.9850", "2.0850", rate=0.0)},
                                 today_iso="2026-10-22") == 0
        ent = ncl.load_log()["funds"]["000001"]
        assert Decimal(ent["last_seen_nav"]) == Decimal("1.9850") and len(ent["events"]) == 1

    def test_advance_revision_keeps_dividend_adjustment(self, log_file):
        """Review R1 P1(前进路径):10-19 真值除息与 10-20 同批到达,修订一笔带上游该行涨幅。"""
        self._phantom_1019(nav="2.1000", rate=0.72)          # 占位行当初记了 +0.015/份
        assert ncl.observe_batch(
            {"000001": _act("2026-10-20", "1.9950", "1.9850", rate=0.50, base_date="2026-10-19", prev_rate=0.0)},
            today_iso="2026-10-22") == 2
        # 冲掉占位 +0.015(真值复权涨幅 0,不记派现落差)+ 主事件 +0.01
        assert self._amount("2026-10-22") == Decimal("100") * (Decimal("-0.0150") + Decimal("0.0100"))

    def test_missing_rate_filled_later_revises_dividend_day(self, log_file):
        """Review R2 P1:首次披露涨幅缺("--")按净值差记了 −0.10;涨幅补全为复权 0 → 修订 +0.10。"""
        ncl.observe_batch({"000001": _act("2026-10-16", "2.0850", "2.1420", rate=-2.66)}, today_iso="2026-10-17")
        ncl.observe_batch({"000001": _act("2026-10-19", "1.9850", "2.0850", rate=None)}, today_iso="2026-10-19")
        assert self._amount("2026-10-19") == Decimal("100") * Decimal("-0.1000")
        assert ncl.observe_batch({"000001": _act("2026-10-19", "1.9850", "2.0850", rate=0.0)},
                                 today_iso="2026-10-20") == 1
        assert self._amount("2026-10-20") == Decimal("100") * Decimal("0.1000")

    def test_missing_rate_filled_on_normal_day_is_not_noise(self, log_file):
        ncl.observe_batch({"000001": _act("2026-10-16", "2.0", "1.9", rate=5.26)}, today_iso="2026-10-17")
        ncl.observe_batch({"000001": _act("2026-10-19", "2.1", "2.0", rate=None)}, today_iso="2026-10-19")
        assert ncl.observe_batch({"000001": _act("2026-10-19", "2.1", "2.0", rate=5.0)},
                                 today_iso="2026-10-20") == 0, "补全的涨幅与净值差一致,Δ 不变不产 0 元事件"

    def test_rate_dropping_to_missing_keeps_dividend_adjustment(self, log_file):
        ncl.observe_batch({"000001": _act("2026-10-16", "2.0850", "2.1420", rate=-2.66)}, today_iso="2026-10-17")
        ncl.observe_batch({"000001": _act("2026-10-19", "1.9850", "2.0850", rate=0.0)}, today_iso="2026-10-19")
        assert ncl.observe_batch({"000001": _act("2026-10-19", "1.9850", "2.0850", rate=None)},
                                 today_iso="2026-10-20") == 0, "上游涨幅抖成 \"--\" 不把复权修正降级成净值差"

    def test_nav_change_with_missing_rate_does_not_carry_phantom_rate(self, log_file):
        """净值变了而涨幅缺:不沿用占位行的涨幅 0(否则真值涨跌会被当成「除息、复权 0」吞掉)。"""
        self._phantom_1019()
        assert ncl.observe_batch({"000001": _act("2026-10-19", "2.0400", "2.0850", rate=None)},
                                 today_iso="2026-10-22") == 1
        assert self._amount("2026-10-22") == Decimal("100") * Decimal("-0.0450")
        # 涨幅随后补全且与净值差一致:Δ 不变,不再产事件
        assert ncl.observe_batch({"000001": _act("2026-10-19", "2.0400", "2.0850", rate=-2.16)},
                                 today_iso="2026-10-22") == 0

    def test_zero_delta_observation_then_missing_rate_is_not_a_false_loss(self, log_file):
        """Review R3 P1:占位 0 元 → 真值除息复权 0(Δ 不变不产事件,入账那笔仍是占位值)→ 上游涨幅抖成 "--":
        沿用的是上次看到的(真值 1.9850、涨幅 0),不是入账那笔的占位净值 —— 不得记出 −0.10 假亏损。"""
        self._phantom_1019()
        assert ncl.observe_batch({"000001": _act("2026-10-19", "1.9850", "2.0850", rate=0.0)},
                                 today_iso="2026-10-22") == 0
        ent = ncl.load_log()["funds"]["000001"]
        assert Decimal(ent["last_seen_nav"]) == Decimal("1.9850") and ent["last_seen_rate"] == 0.0
        assert ncl.observe_batch({"000001": _act("2026-10-19", "1.9850", "2.0850", rate=None)},
                                 today_iso="2026-10-22") == 0
        assert len(self._all_events()) == 1
        assert ncl.load_log()["funds"]["000001"]["last_seen_rate"] == 0.0, "\"--\" 抖动不覆盖已知涨幅"

    def test_advance_after_zero_delta_observation_with_missing_prev_rate(self, log_file):
        """前进路径同理:真值除息复权 0 已看到但未产事件,下一日与「前一行涨幅缺」同批到达 —— 沿用上次看到的涨幅。"""
        self._phantom_1019()
        ncl.observe_batch({"000001": _act("2026-10-19", "1.9850", "2.0850", rate=0.0)}, today_iso="2026-10-22")
        assert ncl.observe_batch(
            {"000001": _act("2026-10-20", "1.9950", "1.9850", rate=0.50, base_date="2026-10-19", prev_rate=None)},
            today_iso="2026-10-23") == 1, "只有主事件,不为 10-19 记假亏损修订"
        assert self._amount("2026-10-23") == Decimal("100") * Decimal("0.0100")

    def test_missing_rate_then_jitter_then_fill_then_jitter(self, log_file):
        """真值先以缺涨幅出现(按净值差修订 −0.10)→ 再抖缺不动 → 补全为复权 0 修订 +0.10 → 再抖缺不动。"""
        self._phantom_1019()
        steps = [(None, 1), (None, 0), (0.0, 1), (None, 0)]
        for rate, expected in steps:
            ncl._reset_mem_cache()  # 每步都走慢路径(相当于进程重启后再观测),不让快路径掩盖判定
            assert ncl.observe_batch({"000001": _act("2026-10-19", "1.9850", "2.0850", rate=rate)},
                                     today_iso="2026-10-22") == expected, rate
        assert self._amount("2026-10-22") == Decimal("0"), "−0.10 与 +0.10 相抵,真值复权 0"

    def test_new_nav_with_missing_rate_resets_seen_rate(self, log_file):
        """净值变了而涨幅缺:上次看到的涨幅一并记成缺,不把占位行的涨幅留给后续沿用。"""
        self._phantom_1019()
        ncl.observe_batch({"000001": _act("2026-10-19", "2.0400", "2.0850", rate=None)}, today_iso="2026-10-22")
        ent = ncl.load_log()["funds"]["000001"]
        assert Decimal(ent["last_seen_nav"]) == Decimal("2.0400") and ent["last_seen_rate"] is None

    def test_legacy_entry_borrows_booked_rate_for_missing_rate(self, log_file):
        """老账本没有 last_seen_rate:入账那笔与上次看到的净值一致时借它的涨幅,"--" 抖动不降级。"""
        log_file.write_text(json.dumps({"funds": {"000001": {
            "last_seen_date": "2026-10-19", "last_seen_nav": "1.9850",
            "events": [{"nav_date": "2026-10-19", "booked_date": "2026-10-19", "nav": "1.9850",
                        "base_nav": "2.0850", "rate": 0.0}],
        }}}), encoding="utf-8")
        assert ncl.observe_batch({"000001": _act("2026-10-19", "1.9850", "2.0850", rate=None)},
                                 today_iso="2026-10-20") == 0
        ent = ncl.load_log()["funds"]["000001"]
        assert ent["last_seen_rate"] == 0.0 and len(ent["events"]) == 1

    def test_core_delta_matches_aggregation_formula(self):
        """core 侧判「入账一笔变没变」的单份 Δ 必须与聚合端 _official_per_share_delta 逐值相同。"""
        from web.services.daily_pnl_service import _official_per_share_delta
        cases = []
        for nav, base in (("2.04", "2.0850"), ("1.9850", "2.0850"), ("2.1", "2.0"), ("1.0", "1.0")):
            for rate in (None, 0.0, -2.16, -2.11, -2.21, 5.0, 4.95, 5.06, "1.5", "--", True):
                cases.append({"nav": nav, "base_nav": base, "rate": rate})
        for case in cases:
            expected = _official_per_share_delta(case) if case["rate"] not in ("--", True) else \
                _official_per_share_delta({**case, "rate": None})
            assert ncl._per_share_delta(case) == expected, case

    def test_numerically_equal_nav_is_not_a_revision(self, log_file):
        ncl.observe_batch({"000001": _act("2026-10-16", "2.0", "1.9", rate=5.26)}, today_iso="2026-10-17")
        ncl.observe_batch({"000001": _act("2026-10-19", "2.085", "2.0", rate=4.25)}, today_iso="2026-10-20")
        mtime = log_file.stat().st_mtime_ns
        ncl._reset_mem_cache()
        assert ncl.observe_batch({"000001": _act("2026-10-19", "2.0850", "2.0", rate=4.25)},
                                 today_iso="2026-10-21") == 0
        # 涨幅一边缺(上游 "--")不算改动
        assert ncl.observe_batch({"000001": _act("2026-10-19", "2.0850", "2.0", rate=None)},
                                 today_iso="2026-10-21") == 0
        assert len(self._all_events()) == 1 and log_file.stat().st_mtime_ns == mtime

    def test_rate_only_revision_is_booked(self, log_file):
        """净值不变、上游改了涨幅(如事后补认除息)→ 也是修订:Δ 按新涨幅的分红修正重算。"""
        ncl.observe_batch({"000001": _act("2026-10-16", "2.0", "1.9", rate=5.26)}, today_iso="2026-10-17")
        ncl.observe_batch({"000001": _act("2026-10-19", "2.0", "2.1", rate=-4.76)}, today_iso="2026-10-20")
        assert ncl.observe_batch({"000001": _act("2026-10-19", "2.0", "2.1", rate=0.0)},
                                 today_iso="2026-10-21") == 1
        # 当初 −0.1/份;新一笔按复权涨幅 0 → 0;修订 +0.1
        assert self._amount("2026-10-21") == Decimal("100") * Decimal("0.1")

    def test_fast_path_does_not_hide_a_same_date_revision(self, log_file):
        ncl.observe_batch({"000001": _act("2026-10-16", "2.0", "1.9")}, today_iso="2026-10-17")
        # rate 与净值差自洽(0.1/2.0 = 5%),不触发分红背离判定
        assert ncl.observe_batch({"000001": _act("2026-10-19", "2.1", "2.0", rate=5.0)},
                                 today_iso="2026-10-20") == 1
        # 进程内镜像已记住 10-19;同日改值仍须走慢路径补记
        assert ncl.observe_batch({"000001": _act("2026-10-19", "2.2", "2.0", rate=10.0)},
                                 today_iso="2026-10-20") == 1
        mtime = log_file.stat().st_mtime_ns
        assert ncl.observe_batch({"000001": _act("2026-10-19", "2.2", "2.0", rate=10.0)},
                                 today_iso="2026-10-20") == 0
        assert log_file.stat().st_mtime_ns == mtime, "同值重复观测仍走零 IO 快路径"
        r = self._booked(today="2026-10-20")
        assert r["per_code"]["000001"]["amount"] == Decimal("100") * Decimal("0.2")
        assert r["per_code"]["000001"]["nav_dates"] == ["2026-10-19"], "同净值日的主事件与修订事件不重复列日期"

    def test_advance_over_revised_base_books_difference_first(self, log_file):
        self._phantom_1019()
        assert ncl.observe_batch(
            {"000001": _act("2026-10-20", "2.0600", "2.0400", rate=0.98, base_date="2026-10-19", prev_rate=-2.16)},
            today_iso="2026-10-22") == 2
        ev = self._all_events()
        assert [(e["nav_date"], e.get("revision_of")) for e in ev[-2:]] == [
            ("2026-10-19", "2026-10-19"), ("2026-10-20", None)]
        r = self._booked(today="2026-10-22")
        # 修订 −0.045 + 主事件 +0.02 = 净变化 2.06 − 2.085
        assert r["per_code"]["000001"]["amount"] == Decimal("100") * Decimal("-0.0250")
        assert r["per_code"]["000001"]["nav_dates"] == ["2026-10-19", "2026-10-20"]

    def test_multi_day_retraction_reverses_each_day_with_its_own_shares(self, log_file):
        """Review R1 P2:冒出的 10-19、10-20 两天都入账过(中间有买入),撤回后逐日原样冲销,
        不把 10-16→10-20 的多日净值差按单日份额记。"""
        funds = [{"code": "000001", "shares": "150",
                  "history": [{"type": "buy", "date": "2026-10-10", "shares": "100"},
                              {"type": "buy", "date": "2026-10-19", "shares": "50"}]}]
        ncl.observe_batch({"000001": _act("2026-10-16", "2.0850", "2.1420", rate=-2.66)}, today_iso="2026-10-17")
        ncl.observe_batch({"000001": _act("2026-10-19", "2.1000", "2.0850", rate=0.72)}, today_iso="2026-10-19")
        ncl.observe_batch({"000001": _act("2026-10-20", "2.1200", "2.1000", rate=0.95, base_date="2026-10-19")},
                          today_iso="2026-10-20")
        assert self._amount("2026-10-19", funds) == Decimal("100") * Decimal("0.0150")   # 10-19 买入不享当日
        assert self._amount("2026-10-20", funds) == Decimal("150") * Decimal("0.0200")
        assert ncl.observe_batch(
            {"000001": _act("2026-10-21", "2.0600", "2.0850", rate=-1.2, base_date="2026-10-16")},
            today_iso="2026-10-22") == 3
        reversals = [e for e in self._all_events() if e.get("revision_of") and e.get("nav") is None]
        assert [e["nav_date"] for e in reversals] == ["2026-10-19", "2026-10-20"]
        day22 = self._amount("2026-10-22", funds)
        assert day22 == -Decimal("1.5") - Decimal("3.0") + Decimal("150") * Decimal("-0.0250")
        total = Decimal("1.5") + Decimal("3.0") + day22
        assert total == Decimal("150") * (Decimal("2.0600") - Decimal("2.0850")), "合计 = 真实净值路径"

    def test_retraction_inside_bridge_rebooks_real_prefix(self, log_file):
        """撤回点落在一段桥接(10-14→10-16)中间:冲销整段桥接后按桥接口径补回真实的 10-14→10-15。"""
        ncl.observe_batch({"000001": _act("2026-10-14", "2.20", "2.25", rate=-2.22)}, today_iso="2026-10-15")
        ncl.observe_batch({"000001": _act("2026-10-17", "2.10", "2.12", rate=-0.94, base_date="2026-10-16")},
                          today_iso="2026-10-17")
        assert [e.get("gap_from") for e in self._all_events()] == ["2026-10-14", None]
        assert ncl.observe_batch({"000001": _act("2026-10-20", "2.05", "2.15", rate=-4.65, base_date="2026-10-15")},
                                 today_iso="2026-10-21") == 4
        rebridge = [e for e in self._all_events() if e.get("nav_date") == "2026-10-15"]
        assert len(rebridge) == 1 and rebridge[0]["gap_from"] == "2026-10-14"
        total = self._amount("2026-10-17") + self._amount("2026-10-21")
        assert total == Decimal("100") * (Decimal("2.05") - Decimal("2.20"))

    def test_unbooked_baseline_revision_only_moves_baseline(self, log_file):
        """首见即冒出的值从未入账:真值再来只换基线、不产事件;后续前进从真值记起。"""
        assert ncl.observe_batch({"000001": _act("2026-10-19", "2.0850", "2.0850", rate=0.0)},
                                 today_iso="2026-10-19") == 0
        assert ncl.observe_batch({"000001": _act("2026-10-19", "2.0400", "2.0850", rate=-2.16)},
                                 today_iso="2026-10-20") == 0
        ent = ncl.load_log()["funds"]["000001"]
        assert ent["events"] == [] and Decimal(ent["last_seen_nav"]) == Decimal("2.0400")
        assert ncl.observe_batch(
            {"000001": _act("2026-10-20", "2.0600", "2.0400", rate=0.98, base_date="2026-10-19")},
            today_iso="2026-10-21") == 1
        assert self._amount("2026-10-21") == Decimal("100") * Decimal("0.0200")

    def test_contiguous_advance_with_matching_base_has_no_revision(self, log_file):
        ncl.observe_batch({"000001": _act("2026-10-19", "2.0", "1.9")}, today_iso="2026-10-20")
        assert ncl.observe_batch(
            {"000001": _act("2026-10-20", "2.1", "2.0", base_date="2026-10-19")}, today_iso="2026-10-21") == 1
        assert all("revision_of" not in e for e in self._all_events())

    def test_legacy_entry_gets_baseline_nav_without_event(self, log_file):
        log_file.write_text(json.dumps({"funds": {"000001": {"last_seen_date": "2026-10-19", "events": []}}}),
                            encoding="utf-8")
        assert ncl.observe_batch({"000001": _act("2026-10-19", "2.0", "1.9")}, today_iso="2026-10-20") == 0
        ent = ncl.load_log()["funds"]["000001"]
        assert Decimal(ent["last_seen_nav"]) == Decimal("2.0") and ent["events"] == []

    def test_dirty_replaces_is_skipped_not_booked_as_zero(self):
        log = {"funds": {"000001": {"events": [
            {"nav_date": "2026-10-19", "booked_date": "2026-10-22", "revision_of": "2026-10-19",
             "replaces": {"nav": "坏值", "base_nav": "2.0850", "rate": 0.0}, "nav": "2.04", "base_nav": "2.0850"},
            {"nav_date": "2026-10-19", "booked_date": "2026-10-22", "revision_of": "2026-10-19", "replaces": "x"},
        ]}}}
        r = compute_booked_daily_pnl([{"code": "000001", "shares": "100"}], log, "2026-10-22")
        assert r["per_code"] == {}

    def _gap_case(self, *, before_booked=True):
        """10-16 已入账(或只有首见基线)、10-21 按 10-16 当前值入账(涨幅 −1.22 相对 10-20,背离被当成分红)。"""
        if before_booked:
            ncl.observe_batch({"000001": _act("2026-10-15", "1.1117", "1.1411", rate=-2.58)}, today_iso="2026-10-15")
        ncl.observe_batch({"000001": _act("2026-10-16", "1.1234", "1.1117", rate=1.05, base_date="2026-10-15")},
                          today_iso="2026-10-16")
        ncl.observe_batch({"000001": _act("2026-10-21", "1.0932", "1.1234", rate=-1.22, base_date="2026-10-16")},
                          today_iso="2026-10-21")

    def test_inserted_predecessor_is_booked_and_survives_next_advance(self, log_file):
        """v1.12.47 Review P1:上游事后补出缺的一个净值日(涨幅为空的 10-20 行)。同日再观测 → 按桥接补记
        (10-16, 10-20]、10-21 改用新前值;下次前进(前值是 10-21 那行)不再拿 −1.22 配旧前值、把补记冲回。"""
        self._gap_case()
        assert self._amount("2026-10-21") == Decimal("100") * Decimal("1.1234") * Decimal("-1.22") / Decimal("100")
        assert ncl.observe_batch({"000001": _act("2026-10-21", "1.0932", "1.1067", rate=-1.22,
                                                 base_date="2026-10-20")}, today_iso="2026-10-22") == 2
        ev = self._all_events()[-2:]
        assert [(e["nav_date"], e.get("revision_of"), e["base_nav"], e["rate"], e.get("gap_from")) for e in ev] == [
            ("2026-10-20", None, "1.1234", None, "2026-10-16"), ("2026-10-21", "2026-10-21", "1.1067", -1.22, None)]
        assert ncl.observe_batch({"000001": _act("2026-10-22", "1.0900", "1.0932", rate=-0.29, base_date="2026-10-21",
                                                 prev_rate=-1.22)}, today_iso="2026-10-23") == 1
        assert self._amount("2026-10-23") == Decimal("100") * (Decimal("1.0900") - Decimal("1.0932"))
        total = sum(self._amount(day) for day in ("2026-10-21", "2026-10-22", "2026-10-23"))
        assert total == Decimal("100") * (Decimal("1.0900") - Decimal("1.1234")), "合计 = 真实净值路径"

    def test_inserted_predecessor_with_a_trade_in_the_gap_is_not_booked(self, log_file):
        """Review R2 P1:补记的 (10-16, 10-20] 可能跨多日,缺口内有买卖时整段份额归属不清 → 与前进桥接同一缺口闸
        不入账(宁缺不错记);10-21 那笔仍改用新前值,只记它自己那一步。"""
        funds = [{"code": "000001", "shares": "150",
                  "history": [{"type": "buy", "date": "2026-10-10", "shares": "100"},
                              {"type": "buy", "date": "2026-10-19", "shares": "50"}]}]
        self._gap_case()
        ncl.observe_batch({"000001": _act("2026-10-21", "1.0932", "1.1067", rate=-1.22, base_date="2026-10-20")},
                          today_iso="2026-10-22")
        r = self._booked(funds, "2026-10-22")
        assert r["per_code"]["000001"]["nav_dates"] == ["2026-10-21"], "缺口内有买入:桥接不入账"
        assert r["per_code"]["000001"]["amount"] == Decimal("150") * (
            Decimal("1.0932") - Decimal("1.1067") - Decimal("1.1234") * Decimal("-1.22") / Decimal("100"))

    def test_inserted_predecessor_needs_a_booked_day_before(self, log_file):
        """本日之前只有首见基线:缺口起点不明,不补记桥接,保持 v1.12.44 只修本日。"""
        self._gap_case(before_booked=False)
        n = len(self._all_events())
        ncl.observe_batch({"000001": _act("2026-10-21", "1.0932", "1.1067", rate=-1.22, base_date="2026-10-20")},
                          today_iso="2026-10-22")
        assert all(e["nav_date"] != "2026-10-20" for e in self._all_events()[n:])

    def test_revised_predecessor_is_realigned_before_next_advance(self, log_file):
        """v1.12.47:前一净值日入账后被上游改了值(本日仍是最新)→ 同日再观测修订前一日、本日改用新前值,
        合计不变;下次前进核对前一日时不再拿新涨幅配旧前值、误判分红(只修本日时会记出假修订)。"""
        ncl.observe_batch({"000001": _act("2026-10-16", "1.9", "1.8", rate=5.56)}, today_iso="2026-10-16")
        ncl.observe_batch({"000001": _act("2026-10-19", "2.0", "1.9", rate=5.26, base_date="2026-10-16")},
                          today_iso="2026-10-19")
        ncl.observe_batch({"000001": _act("2026-10-20", "2.1", "2.0", rate=5.0, base_date="2026-10-19",
                                          prev_rate=5.26)}, today_iso="2026-10-20")
        # 上游把 10-19 改成 2.02(相对 1.9 为 +6.32%),10-20 的涨幅随之变成 +3.96%
        assert ncl.observe_batch({"000001": _act("2026-10-20", "2.1", "2.02", rate=3.96, base_date="2026-10-19",
                                                 prev_rate=6.32)}, today_iso="2026-10-21") == 2
        assert [(e["nav_date"], e["revision_of"]) for e in self._all_events()[-2:]] == [
            ("2026-10-19", "2026-10-19"), ("2026-10-20", "2026-10-20")]
        assert self._amount("2026-10-21") == Decimal("0"), "前一日 +0.02、本日 −0.02,合计守恒"
        assert ncl.observe_batch({"000001": _act("2026-10-21", "2.2", "2.1", rate=4.76, base_date="2026-10-20",
                                                 prev_rate=3.96)}, today_iso="2026-10-22") == 1
        total = sum(self._amount(day) for day in ("2026-10-19", "2026-10-20", "2026-10-21", "2026-10-22"))
        assert total == Decimal("100") * (Decimal("2.2") - Decimal("1.9"))

    def test_same_date_base_older_than_booked_keeps_today_only(self, log_file):
        """前值日期早于上次入账的日子(中间那天被撤回)判不出怎么对齐:保持 v1.12.44 只修本日,不补不拆。"""
        ncl.observe_batch({"000001": _act("2026-10-16", "2.0850", "2.1420", rate=-2.66)}, today_iso="2026-10-17")
        ncl.observe_batch({"000001": _act("2026-10-19", "2.1000", "2.0850", rate=0.72, base_date="2026-10-16")},
                          today_iso="2026-10-19")
        ncl.observe_batch({"000001": _act("2026-10-20", "2.1200", "2.1000", rate=0.95, base_date="2026-10-19")},
                          today_iso="2026-10-20")
        n = len(self._all_events())
        assert ncl.observe_batch({"000001": _act("2026-10-20", "2.1200", "2.0850", rate=1.68,
                                                 base_date="2026-10-16")}, today_iso="2026-10-21") == 0
        assert len(self._all_events()) == n

    def test_fast_path_sees_a_moved_base(self, log_file):
        """v1.12.47:本日净值与涨幅都不变、只有前值变(上游补出缺的一天)也要走慢路径,不能等重启才补记。"""
        self._gap_case()
        assert ncl.observe_batch({"000001": _act("2026-10-21", "1.0932", "1.1067", rate=-1.22,
                                                 base_date="2026-10-20")}, today_iso="2026-10-22") == 2

    @pytest.mark.parametrize(("prev_rate", "kept"), [(-1.49, True), (-0.20, False)])
    def test_inserted_predecessor_keeps_its_rate_only_for_a_single_step(self, log_file, prev_rate, kept):
        """补记的那一行自带涨幅时,只有涨幅正好描述「旧前值 → 这一行」一步(反推前净值 ±0.5%)才带上,
        跨了不止一步(相对的是中间另一天)按净值差记,免得被聚合端当成分红。"""
        self._gap_case()
        ncl.observe_batch({"000001": _act("2026-10-21", "1.0932", "1.1067", rate=-1.22, base_date="2026-10-20",
                                          prev_rate=prev_rate)}, today_iso="2026-10-22")
        inserted = [e for e in self._all_events() if e["nav_date"] == "2026-10-20"]
        assert len(inserted) == 1 and inserted[0]["rate"] == (prev_rate if kept else None)
        assert self._amount("2026-10-22") == Decimal("100") * (
            Decimal("1.0932") - Decimal("1.1234") - Decimal("1.1234") * Decimal("-1.22") / Decimal("100"))

    def test_same_date_base_on_a_bridge_day_keeps_today_only(self, log_file):
        """前值那天只记过桥接(跨多日前进补的中间段,缺口内份额归属另有闸):不在这里拆,保持只修本日。"""
        ncl.observe_batch({"000001": _act("2026-10-14", "2.20", "2.25", rate=-2.22)}, today_iso="2026-10-15")
        ncl.observe_batch({"000001": _act("2026-10-17", "2.10", "2.12", rate=-0.94, base_date="2026-10-16")},
                          today_iso="2026-10-17")
        assert [e.get("gap_from") for e in self._all_events()] == ["2026-10-14", None]
        assert ncl.observe_batch({"000001": _act("2026-10-17", "2.10", "2.13", rate=-1.41,
                                                 base_date="2026-10-16")}, today_iso="2026-10-18") == 0
        assert len(self._all_events()) == 2


def test_bad_rate_survives_restart_and_only_evidence_change_revises(log_file):
    from web.services.daily_pnl_service import _booked_event_delta, _official_per_share_delta

    prior, day = "2026-07-20", "2026-07-21"
    ncl.observe_batch({"A": _act(prior, "1", "1", 0)}, prior)
    act = dict(_act(day, "1.01", "1", -2, prior), nav_event=False)
    assert _official_per_share_delta(act) * 10000 == 100
    assert _official_per_share_delta(act, nav_override="1.02") == Decimal("0.02")
    assert ncl.observe_batch({"A": act}, day) == 1
    event = ncl.load_log()["funds"]["A"]["events"][0]
    assert ncl._per_share_delta(event) * 10000 == _booked_event_delta(event) * 10000 == 100
    ncl._reset_mem_cache()
    assert ncl.observe_batch({"A": dict(act, rate=None)}, day) == 0
    assert ncl.observe_batch({"A": dict(act, rate=None, nav_event=True)}, day) == 0
    ncl._reset_mem_cache()
    assert ncl.observe_batch({"A": dict(act, rate=None, nav_event=True)}, day) == 0
    assert ncl.observe_batch({"A": act}, day) == 0
    # 只有证据变了，进程缓存也要重新判；前后两笔各用各的判据。
    assert ncl.observe_batch({"A": dict(act, nav_event=True)}, day) == 1
    revised = ncl.load_log()["funds"]["A"]["events"][-1]
    assert _booked_event_delta(revised) * 10000 == -300
    assert ncl.observe_batch({"A": act}, day) == 1
    nxt = _act("2026-07-22", "1.02", "1.01", 0.99, day, prev_rate=-2)
    assert ncl.observe_batch({"A": nxt}, nxt["date"]) == 1


def test_legacy_revision_keeps_old_calculation_and_never_edits_old_row():
    from web.services.daily_pnl_service import _booked_event_delta

    day = "2026-07-21"
    old = {"nav_date": day, "nav": "1.01", "base_nav": "1", "rate": -2, "booked_date": day}
    saved = dict(old)
    baseline = {"A": {"last_seen_date": day, "last_seen_nav": "1.01", "events": [old]}}
    act = dict(_act(day, "1.02", "1", -2), ljjz="1.22", prev_ljjz="1.20")
    revision = ncl.plan_events(baseline, {"A": act}, day).events_by_code["A"][0]
    assert old == saved
    assert _booked_event_delta(old) == Decimal("-0.02")
    assert _booked_event_delta(revision) == Decimal("0.04")


def test_next_plain_day_must_not_cancel_prior_dividend_when_previous_rate_missing(log_file):
    ncl.observe_batch({"A": _act("2026-07-20", "1", "1", 0)}, "2026-07-20")
    payout = dict(_act("2026-07-21", "0.9", "1", 0, "2026-07-20"), nav_event=True)
    assert ncl.observe_batch({"A": payout}, "2026-07-21") == 1
    ncl._reset_mem_cache()
    plain = dict(_act("2026-07-22", "0.909", "0.9", 1, "2026-07-21"), nav_event=False)
    assert ncl.observe_batch({"A": plain}, "2026-07-22") == 1
    events = ncl.load_log()["funds"]["A"]["events"]
    assert [ncl._per_share_delta(e) for e in events] == [Decimal("0"), Decimal("0.009")]


def test_corrected_predecessor_does_not_inherit_old_non_dividend_marker(log_file):
    # 原本是普通净值占位行。次日披露上日真实除息净值与复权零涨幅。
    ncl.observe_batch({"A": _act("2026-07-20", "1", "1", 0)}, "2026-07-20")
    placeholder = dict(_act("2026-07-21", "1.01", "1", 1, "2026-07-20"), nav_event=False)
    ncl.observe_batch({"A": placeholder}, "2026-07-21")
    corrected = dict(_act("2026-07-22", "0.909", "0.9", 1, "2026-07-21", 0), nav_event=False)
    assert ncl.observe_batch({"A": corrected}, "2026-07-22") == 2
    revision = ncl.load_log()["funds"]["A"]["events"][-2]
    assert ncl._per_share_delta(revision) == 0
    assert ncl._per_share_delta(revision["replaces"]) == Decimal("0.01")


class TestBookedDayAttribution:
    """官净流按「首次具备入账条件的北京日期」归属入账日(`observe_codes` / `plan_events(booked_days=...)`)。

    数据均为虚构;D 当晚可入账、D+1 才写入的一笔记在 D,官方净值日、持有收益与两日合计不变。"""

    D, D1, D2 = "2026-12-17", "2026-12-18", "2026-12-19"

    @staticmethod
    def _seed(code="000001", nav_date="2026-12-16", today="2026-12-16"):
        """首见只记基线,不产事件。"""
        result = ncl.observe_codes({code: _act(nav_date, "1.00", "0.99")}, today_iso=today,
                                   booked_days={code: today})
        assert result.appended == 0

    def _advance(self, nav="1.10", rate=10.0):
        return {"000001": _act(self.D, nav, "1.00", rate=rate, base_date="2026-12-16")}

    def test_eligible_before_midnight_written_after_is_booked_on_the_eligible_day(self, log_file):
        self._seed()
        # 12-17 的净值 23:32 已可入账,服务重启后次日 00:05 才写入
        result = ncl.observe_codes(self._advance(), today_iso=self.D1, booked_days={"000001": self.D})
        assert result.appended == 1
        assert result.events_by_code["000001"][0]["booked_date"] == self.D
        events = ncl.load_log()["funds"]["000001"]["events"]
        assert [(e["nav_date"], e["booked_date"], e.get("written_date")) for e in events] == [
            (self.D, self.D, self.D1)]
        # 重启后重放同一批:不重复入账,文件不重写
        before = log_file.read_bytes()
        again = ncl.observe_codes(self._advance(), today_iso=self.D1, booked_days={"000001": self.D})
        assert (again.appended, again.events_by_code) == (0, {})
        assert log_file.read_bytes() == before

    def test_next_day_headline_excludes_the_backdated_booking_and_previous_day_includes_it(self, log_file):
        for code in ("000001", "000002"):
            self._seed(code)
        self._seed("000003", nav_date=self.D, today=self.D)
        ncl.observe_codes({"000002": _act(self.D, "1.05", "1.00", rate=5.0, base_date="2026-12-16")},
                          today_iso=self.D, booked_days={"000002": self.D})                  # 12-17 当晚正常入账
        ncl.observe_codes(self._advance(), today_iso=self.D1, booked_days={"000001": self.D})  # 跨零点补写
        funds = [{"code": code, "shares": "100"} for code in ("000001", "000002", "000003")]
        morning = compute_booked_daily_pnl(funds, ncl.load_log(), self.D1)
        assert morning["booked_date"] == self.D, "次日还没有新入账:最新入账日仍是前一天,首页不当成今日入账"
        # 次日 20:00 000003 当天入账
        ncl.observe_codes({"000003": _act(self.D1, "0.98", "1.00", rate=-2.0, base_date=self.D)},
                          today_iso=self.D1, booked_days={"000003": self.D1})
        evening = compute_booked_daily_pnl(funds, ncl.load_log(), self.D1)
        assert evening["booked_date"] == self.D1
        assert {code: v["amount"] for code, v in evening["per_code"].items()} == {"000003": Decimal("-2.00")}
        previous = compute_booked_daily_pnl(funds, ncl.load_log(), self.D)
        assert previous["booked_date"] == self.D
        assert {code: v["amount"] for code, v in previous["per_code"].items()} == {
            "000001": Decimal("10.00"), "000002": Decimal("5.00")}
        # 两日合计与「写入当天入账」的旧归属相同:10 + 5 − 2
        assert sum(v["amount"] for r in (previous, evening) for v in r["per_code"].values()) == Decimal("13.00")

    @pytest.mark.parametrize("given,expected,written", [
        ("2026-12-19", "2026-12-18", None),            # 晚于写入当天 → 今天
        ("2026-12-10", "2026-12-17", "2026-12-18"),    # 早于净值日 → 净值日
        ("2026-12-17", "2026-12-17", "2026-12-18"),
        ("2026-12-18", "2026-12-18", None),
    ])
    def test_attribution_day_is_clamped_between_nav_date_and_today(self, given, expected, written):
        funds = {"000001": {"last_seen_date": "2026-12-16", "last_seen_nav": "1.00", "last_seen_rate": None,
                            "events": []}}
        plan = ncl.plan_events(funds, self._advance(), self.D1, booked_days={"000001": given})
        (event,) = plan.events_by_code["000001"]
        assert event["booked_date"] == expected
        assert event.get("written_date") == written
        assert ("written_date" in event) == (written is not None), "当天入账的事件结构与旧版逐字相同"

    def test_same_day_attribution_and_unlisted_codes_match_the_legacy_plan(self):
        funds = {code: {"last_seen_date": "2026-07-15", "last_seen_nav": "1.0", "last_seen_rate": None, "events": []}
                 for code in ("A", "B")}
        acts = {code: _act("2026-07-17", "1.2", "1.1", rate=9.09, base_date="2026-07-16") for code in ("A", "B")}
        legacy = ncl.plan_events(copy.deepcopy(funds), copy.deepcopy(acts), "2026-07-20")
        same = ncl.plan_events(copy.deepcopy(funds), copy.deepcopy(acts), "2026-07-20",
                               booked_days={"A": "2026-07-20", "B": "2026-07-20"})
        assert same == legacy
        mixed = ncl.plan_events(copy.deepcopy(funds), copy.deepcopy(acts), "2026-07-20",
                                booked_days={"A": "2026-07-17"})
        assert [e["booked_date"] for e in mixed.events_by_code["A"]] == ["2026-07-17", "2026-07-17"]
        assert mixed.events_by_code["B"] == legacy.events_by_code["B"], "没给归属日的基金照旧记写入当天"

    @pytest.mark.parametrize("bad,error", [
        ({"000001": "2026-13-01"}, ValueError), ({"000001": "2026-W51-4"}, ValueError),
        ({"000001": None}, ValueError), ({1: "2026-12-17"}, ValueError), (["000001"], TypeError),
    ])
    def test_unreadable_attribution_days_are_rejected(self, bad, error):
        with pytest.raises(error):
            ncl.plan_events({}, self._advance(), self.D1, booked_days=bad)

    @pytest.mark.parametrize("given", ["2026-07-17", "2026-07-16", "2026-07-15"])
    def test_bridge_and_main_event_share_the_attribution_day(self, log_file, given):
        ncl.observe_batch({"000001": _act("2026-07-15", "1.0", "0.99")}, today_iso="2026-07-16")
        result = ncl.observe_codes(
            {"000001": _act("2026-07-17", "1.2", "1.1", rate=9.09, base_date="2026-07-16")},
            today_iso="2026-07-20", booked_days={"000001": given})
        assert result.appended == 2
        events = ncl.load_log()["funds"]["000001"]["events"]
        # 下限取这次观测的净值日(07-17),不按桥接自己的净值日拆成两天
        assert [(e["nav_date"], e.get("gap_from"), e["booked_date"], e["written_date"]) for e in events] == [
            ("2026-07-16", "2026-07-15", "2026-07-17", "2026-07-20"),
            ("2026-07-17", None, "2026-07-17", "2026-07-20")]
        r = compute_booked_daily_pnl([{"code": "000001", "shares": "50"}], ncl.load_log(), "2026-07-20")
        assert r["booked_date"] == "2026-07-17"
        assert r["per_code"]["000001"]["amount"] == Decimal("50") * Decimal("0.2")

    def test_realigned_predecessor_and_revision_share_the_attribution_day(self, log_file):
        ncl.observe_batch({"000001": _act("2026-10-15", "1.1117", "1.1411", rate=-2.58)}, today_iso="2026-10-15")
        ncl.observe_batch({"000001": _act("2026-10-16", "1.1234", "1.1117", rate=1.05, base_date="2026-10-15")},
                          today_iso="2026-10-16")
        ncl.observe_batch({"000001": _act("2026-10-21", "1.0932", "1.1234", rate=-1.22, base_date="2026-10-16")},
                          today_iso="2026-10-21")
        # 上游补出 10-20 一行:10-21 当晚已可入账,次日才写入
        result = ncl.observe_codes(
            {"000001": _act("2026-10-21", "1.0932", "1.1067", rate=-1.22, base_date="2026-10-20")},
            today_iso="2026-10-22", booked_days={"000001": "2026-10-21"})
        assert result.appended == 2
        tail = ncl.load_log()["funds"]["000001"]["events"][-2:]
        assert [(e["nav_date"], e.get("revision_of"), e.get("gap_from"), e["booked_date"], e["written_date"])
                for e in tail] == [
            ("2026-10-20", None, "2026-10-16", "2026-10-21", "2026-10-22"),
            ("2026-10-21", "2026-10-21", None, "2026-10-21", "2026-10-22")]

    def test_revision_uses_its_own_attribution_day(self, log_file):
        self._seed()
        ncl.observe_codes(self._advance(), today_iso=self.D, booked_days={"000001": self.D})
        # 上游把 12-17 改成 1.08:修订后的一笔 12-18 首次可入账,12-19 才写入
        result = ncl.observe_codes(self._advance(nav="1.08", rate=8.0), today_iso=self.D2,
                                   booked_days={"000001": self.D1})
        assert result.appended == 1
        events = ncl.load_log()["funds"]["000001"]["events"]
        assert [(e["booked_date"], e.get("revision_of"), e.get("written_date")) for e in events] == [
            (self.D, None, None), (self.D1, self.D, self.D2)]
        r = compute_booked_daily_pnl([{"code": "000001", "shares": "100"}], ncl.load_log(), self.D2)
        assert r["booked_date"] == self.D1
        assert r["per_code"]["000001"]["amount"] == Decimal("-2.00")

    def test_strict_entry_raises_on_write_failure_and_keeps_the_old_file(self, log_file, monkeypatch):
        from core import config
        self._seed()
        before = log_file.read_bytes()
        original = config._replace_with_retry

        def broken(src, dst, attempts=()):
            raise OSError("模拟写盘失败")

        monkeypatch.setattr(config, "_replace_with_retry", broken)
        with pytest.raises(OSError):
            ncl.observe_codes(self._advance(), today_iso=self.D1, booked_days={"000001": self.D})
        assert log_file.read_bytes() == before
        assert [p.name for p in log_file.parent.iterdir() if p.name.endswith(".tmp")] == [], "不留半份临时文件"
        # 旧入口语义不变:失败只记日志、返回 0
        assert ncl.observe_batch(self._advance(), today_iso=self.D1) == 0
        assert log_file.read_bytes() == before
        monkeypatch.setattr(config, "_replace_with_retry", original)
        retried = ncl.observe_codes(self._advance(), today_iso=self.D1, booked_days={"000001": self.D})
        assert retried.appended == 1
        assert ncl.load_log()["funds"]["000001"]["events"][0]["booked_date"] == self.D

    @pytest.mark.parametrize("kwargs", [
        {"today_iso": "2026-12-18", "booked_days": {}},                         # 缺归属日
        {"today_iso": "2026-12-18", "booked_days": {"000001": "bad"}},
        {"today_iso": "20261218", "booked_days": {"000001": "2026-12-17"}},
    ])
    def test_strict_entry_rejects_bad_arguments_without_writing(self, log_file, kwargs):
        self._seed()
        before = log_file.read_bytes()
        with pytest.raises(ValueError):
            ncl.observe_codes(self._advance(), **kwargs)
        assert log_file.read_bytes() == before

    def test_strict_entry_raises_on_a_broken_ledger(self, log_file):
        log_file.write_bytes(b'{"funds":')
        with pytest.raises(RuntimeError):
            ncl.observe_codes(self._advance(), today_iso=self.D1, booked_days={"000001": self.D})
        assert log_file.read_bytes() == b'{"funds":'

    def test_strict_write_clears_the_legacy_fast_path_mirror(self, log_file):
        ncl.observe_batch({"000001": _act("2026-12-16", "1.00", "0.99")}, today_iso="2026-12-16")
        assert "000001" in ncl._MEM_LAST_SEEN
        ncl.observe_codes(self._advance(), today_iso=self.D1, booked_days={"000001": self.D})
        assert "000001" not in ncl._MEM_LAST_SEEN, "切回旧流程后第一次观测按盘上账本重判"

    def test_events_already_outside_retention_are_not_reported_as_written(self, log_file):
        self._seed(nav_date="2026-10-01", today="2026-10-01")
        result = ncl.observe_codes({"000001": _act("2026-10-02", "1.01", "1.00", rate=1.0, base_date="2026-10-01")},
                                   today_iso=self.D1, booked_days={"000001": "2026-10-02"})
        assert (result.appended, result.events_by_code) == (0, {})
        entry = ncl.load_log()["funds"]["000001"]
        assert entry["last_seen_date"] == "2026-10-02" and entry["events"] == []


def test_booking_pairs_count_backdated_events_from_the_day_after_writing():
    """跨零点补写的一笔(带 written_date)在写入当天不改变更新档位,次日起按入账日计入。"""
    data = {"funds": {"000001": {"events": [
        {"nav_date": "2026-12-16", "booked_date": "2026-12-16"},
        {"nav_date": "2026-12-17", "booked_date": "2026-12-17", "written_date": "2026-12-18"},
        {"nav_date": "2026-12-15", "booked_date": "2026-12-15", "written_date": "bad"},   # 写入日不明:不计
    ]}}}
    assert ncl.booking_pairs_from(data, "2026-12-18") == {"000001": [("2026-12-16", "2026-12-16")]}
    assert ncl.booking_pairs_from(data, "2026-12-19") == {
        "000001": [("2026-12-16", "2026-12-16"), ("2026-12-17", "2026-12-17")]}
