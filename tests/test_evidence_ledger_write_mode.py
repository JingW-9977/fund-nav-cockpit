"""写权模式下证据账本的调用权限拆分(任务书 §8.1 第 5 项;复审 P1-4)。

周期只经 ``append_observations`` 追加观测，从不配对;官净流在误差表提交后经 ``pair_official_outcomes`` 用已提交的
官方值配对。覆盖两种到达顺序、迟到数据不补造官净前预测、锁外读盘、严格配对入口的失败语义。数据均为虚构。
"""
from __future__ import annotations

import fcntl
import json
import os
from types import MappingProxyType

import pytest

from core import config
from core import quant_cache_store as qstore
from core.valuation import evidence_ledger as ledger
from core.valuation import ledger_v3

CODE = "017730"
OTHER = "005827"
DAY = "2026-08-03"
NEXT_DAY = "2026-08-04"


def _obs(code=CODE, *, target=DAY, estimate=0.42, captured_at="2026-08-03T07:00:00Z",
         candidate="holding_top10", known=False):
    row, reasons = ledger.make_observation_with_reasons(
        code=code,
        candidate=candidate,
        formula_version="holding_v2",
        basket_fingerprint="basket-a",
        target_nav_date=target,
        estimate=estimate,
        capture_phase=ledger.CAPTURE_PHASE_SESSION_CLOSED,
        session_family="cn",
        eligible=True,
        display_policy_version="display_policy_v1",
        captured_at=captured_at,
        official_known_at_capture=known,
    )
    assert not reasons
    return row


class _Reader:
    """可控的盘上官净读盘器：记录每次调用，可设已提交日期或让它失败。"""

    def __init__(self, committed=None, *, fail=False, hook=None):
        self.committed = {code: set(days) for code, days in (committed or {}).items()}
        self.fail = fail
        self.hook = hook
        self.calls = []

    def __call__(self, codes):
        self.calls.append(tuple(codes))
        if self.hook is not None:
            self.hook(codes)
        if self.fail:
            raise OSError("模拟缓存读取失败")
        return {code: frozenset(self.committed[code]) for code in codes if code in self.committed}


@pytest.fixture(params=["v2", "v3"])
def ledger_path(request, tmp_path):
    path = tmp_path / "valuation_replay_ledger.json"
    if request.param == "v3":
        ledger_v3.initialize(ledger_v3.directory(path))
    return path


def _append(path, rows, reader, *, now="2026-08-03T08:00:00Z"):
    return ledger.append_observations(
        [(row["fund_code"], row) for row in rows],
        committed_official_dates=reader, path=path, now=now,
    )


def _fund(path, code=CODE):
    return ledger.read_store(path)["funds"].get(code, {"pending": [], "paired": []})


def _snapshot(path):
    """账本落盘内容的字节快照(单文件或 v3 目录树)。"""
    root = ledger_v3.directory(path)
    if not root.exists():
        return path.read_bytes() if path.exists() else None
    return {
        str(item.relative_to(root)): item.read_bytes()
        for item in sorted(root.rglob("*")) if item.is_file()
    }


# ── 周期只追加 ─────────────────────────────────────────────────────────────


def test_append_has_no_official_input_and_never_pairs(ledger_path):
    early = _obs(target=DAY)
    assert _append(ledger_path, [early], _Reader()) == {
        "observed": 1, "paired": 0, "written": True, "late_dropped": 0, "unverified_dropped": 0,
    }
    # 官净流已提交 DAY 的官净：周期下一轮只带来 NEXT_DAY 的新观测，旧 pending 不会被周期配上。
    result = _append(ledger_path, [_obs(target=NEXT_DAY)], _Reader({CODE: {DAY}}))
    assert result["observed"] == 1 and result["paired"] == 0
    fund = _fund(ledger_path)
    assert {row["target_nav_date"] for row in fund["pending"]} == {DAY, NEXT_DAY}
    assert fund["paired"] == []


def test_append_requires_a_disk_reader(ledger_path):
    with pytest.raises(ledger.LedgerError, match="读盘器"):
        ledger.append_observations([(CODE, _obs())], committed_official_dates=None, path=ledger_path)


# ── 顺序一：预测先到，官净后提交 ───────────────────────────────────────────


def test_prediction_first_then_stream_pairs_exactly_once(ledger_path):
    row = _obs(estimate=0.42)
    reader = _Reader()
    assert _append(ledger_path, [row], reader)["observed"] == 1
    assert reader.calls == [(CODE,)], "新增观测要先在锁外读盘核对"

    assert ledger.pair_official_outcomes(
        {CODE: {DAY: 0.3}}, path=ledger_path, now="2026-08-03T13:00:00Z",
    ) == {"paired": 1, "written": True}
    fund = _fund(ledger_path)
    assert fund["pending"] == []
    (paired,) = fund["paired"]
    assert paired["id"] == row["id"] and paired["official"] == 0.3 and paired["diff"] == 0.12
    assert paired["paired_at"] == "2026-08-03T13:00:00Z"

    before = _snapshot(ledger_path)
    # 重复投递(含 YYYYMMDD 写法)与周期重复观测都不再改账本。
    assert ledger.pair_official_outcomes(
        {CODE: {"20260803": 0.3}}, path=ledger_path,
    ) == {"paired": 0, "written": False}
    late_reader = _Reader({CODE: {DAY}})
    assert _append(ledger_path, [row], late_reader)["written"] is False
    assert late_reader.calls == [], "全是重复观测时不读盘"
    assert _snapshot(ledger_path) == before


def test_stream_pairing_between_probe_and_insert_self_heals(ledger_path):
    """读盘后、入账前官净流恰好跑完整条配对：该行暂留 pending,下次以全部已提交官方值配对时补上一次。"""
    row = _obs()

    def stream_finishes_meanwhile(_codes):
        # 读盘器在账本锁外调用，这里能直接跑官净流的配对而不死锁。
        assert ledger.pair_official_outcomes({CODE: {DAY: 0.3}}, path=ledger_path)["paired"] == 0

    assert _append(ledger_path, [row], _Reader(hook=stream_finishes_meanwhile))["observed"] == 1
    assert [item["id"] for item in _fund(ledger_path)["pending"]] == [row["id"]]
    assert ledger.pair_official_outcomes({CODE: {DAY: 0.3}}, path=ledger_path)["paired"] == 1
    assert ledger.pair_official_outcomes({CODE: {DAY: 0.3}}, path=ledger_path)["paired"] == 0
    assert [item["id"] for item in _fund(ledger_path)["paired"]] == [row["id"]]


# ── 顺序二：官净先提交，旧视图的观测晚到 ─────────────────────────────────


def test_official_committed_first_stale_observation_is_not_a_preofficial_prediction(ledger_path):
    reader = _Reader({CODE: {DAY}})
    result = _append(ledger_path, [_obs(target=DAY), _obs(target=NEXT_DAY)], reader)
    assert result["observed"] == 1 and result["late_dropped"] == 1
    assert [row["target_nav_date"] for row in _fund(ledger_path)["pending"]] == [NEXT_DAY]
    # 官净流随后(或重试)配对 DAY:没有可配的行，不会凭迟到数据造出官净前样本。
    assert ledger.pair_official_outcomes({CODE: {DAY: 0.3}}, path=ledger_path) == {
        "paired": 0, "written": False,
    }
    assert _fund(ledger_path)["paired"] == []


def test_late_observation_never_overwrites_the_earlier_genuine_one(ledger_path):
    early = _obs(estimate=0.40, captured_at="2026-08-03T07:00:00Z")
    assert _append(ledger_path, [early], _Reader())["observed"] == 1
    # 同 id、更新更晚的采集本会覆盖旧行；官净已落盘后不得覆盖。
    late = _obs(estimate=0.55, captured_at="2026-08-03T12:30:00Z")
    assert late["id"] == early["id"]
    result = _append(ledger_path, [late], _Reader({CODE: {DAY}}))
    assert result["late_dropped"] == 1 and result["written"] is False
    assert ledger.pair_official_outcomes({CODE: {DAY: 0.3}}, path=ledger_path)["paired"] == 1
    (paired,) = _fund(ledger_path)["paired"]
    assert paired["estimate"] == 0.40 and paired["captured_at"] == "2026-08-03T07:00:00Z"


def test_disk_reader_failure_drops_only_unverifiable_funds(ledger_path):
    result = _append(ledger_path, [_obs(), _obs(OTHER)], _Reader(fail=True))
    assert result["observed"] == 0 and result["unverified_dropped"] == 2
    assert _fund(ledger_path)["pending"] == [] and _fund(ledger_path, OTHER)["pending"] == []

    def malformed(codes):
        return {CODE: "2026-08-03", OTHER: set()}  # 字符串不是日期集合：只这一只记核对失败

    result = _append(ledger_path, [_obs(), _obs(OTHER)], malformed)
    assert result["observed"] == 1 and result["unverified_dropped"] == 1
    assert _fund(ledger_path)["pending"] == []
    assert len(_fund(ledger_path, OTHER)["pending"]) == 1


def test_disk_reader_runs_outside_every_ledger_lock(ledger_path):
    """锁序：缓存锁在外、账本锁在内。读盘器被调用时不得持有任何账本锁(否则与启动闸反序)。"""
    seen = []

    def probe(codes):
        lock_files = [ledger_path.with_name(ledger_path.name + ".lock")]
        root = ledger_v3.directory(ledger_path)
        if root.exists():
            lock_files += [ledger_v3.fund_directory(root, code).with_suffix(".lock") for code in codes]
        for lock_file in lock_files:
            if not lock_file.exists():
                continue
            fd = os.open(lock_file, os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # 本进程另一句柄持锁时这里会失败
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
        seen.append(codes)
        return {}

    _append(ledger_path, [_obs()], _Reader())          # 先建出账本与基金锁文件
    assert _append(ledger_path, [_obs(target=NEXT_DAY)], probe)["observed"] == 1
    assert seen == [(CODE,)]


def test_real_cache_reader_counts_actual_and_paired_history_as_committed(ledger_path, monkeypatch, tmp_path):
    """读盘器按盘上原样条目判定：官净流只写了 actual(还没配误差表)也算已提交;过期的 actual 同样算。"""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "quant_engine_cache.json")
    config.CACHE_FILE.write_text(json.dumps({"_version": config.CACHE_VERSION}), encoding="utf-8")
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    qstore._memo.clear()
    qstore._manifest_memo.clear()
    with config.CACHE_LOCK:
        cache = config.load_cache()
        # 只写了 actual(过期很久),误差表尚未配对。
        cache[CODE] = {"actual": {"date": DAY, "nav": "1.0000", "rate": 0.3}, "actual_ts": 1.0}
        # 只有已配误差表。
        cache[OTHER] = {"error_history": [{"date": DAY, "official": 0.3, "estimate": 0.1}]}
        config.save_cache(cache)
    reader = ledger.committed_official_dates_reader(config.load_cache_raw_view)
    assert reader((CODE, OTHER, "000001")) == {CODE: frozenset({DAY}), OTHER: frozenset({DAY})}

    result = _append(ledger_path, [_obs(), _obs(OTHER), _obs("000001")], reader)
    assert result["late_dropped"] == 2 and result["observed"] == 1
    assert len(_fund(ledger_path, "000001")["pending"]) == 1
    assert _fund(ledger_path)["pending"] == [] and _fund(ledger_path, OTHER)["pending"] == []

    with pytest.raises(ledger.LedgerError, match="结构非法"):
        ledger.committed_official_dates_reader(lambda codes: MappingProxyType({CODE: ["bad"]}))((CODE,))


# ── 严格配对入口 ───────────────────────────────────────────────────────────


def test_pairing_follows_existing_rules(ledger_path):
    known = _obs(target=DAY, candidate="holding_top10", known=True)
    other_candidate = _obs(target=DAY, candidate="holding_top10_amp")
    # 已知官净时采到的观测可以留在 pending 作诊断，但永远不配对。
    ledger.flush_observations([(CODE, known), (CODE, other_candidate)], {}, path=ledger_path,
                              now="2026-08-03T08:00:00Z")
    assert ledger.pair_official_outcomes(
        {CODE: {DAY: 0.3}}, path=ledger_path, pair_candidates={"holding_top10"},
    ) == {"paired": 0, "written": False}
    assert ledger.pair_official_outcomes({CODE: {DAY: 0.3}}, path=ledger_path)["paired"] == 1
    fund = _fund(ledger_path)
    assert [row["candidate"] for row in fund["paired"]] == ["holding_top10_amp"]
    assert [row["id"] for row in fund["pending"]] == [known["id"]]


def test_pairing_without_any_ledger_creates_nothing(tmp_path):
    path = tmp_path / "valuation_replay_ledger.json"
    assert ledger.pair_official_outcomes({CODE: {DAY: 0.3}}, path=path) == {"paired": 0, "written": False}
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("bad", [
    [("017730", {DAY: 0.3})],
    {CODE: [(DAY, 0.3)]},
    {CODE: {"not-a-date": 0.3}},
    {CODE: {DAY: float("nan")}},
    {CODE: {DAY: True}},
    {CODE: {DAY: 0.3, "20260803": 0.4}},
    {"_meta": {DAY: 0.3}},
    {"0177|30": {DAY: 0.3}},
])
def test_pairing_rejects_malformed_official_input(ledger_path, bad):
    _append(ledger_path, [_obs()], _Reader())
    before = _snapshot(ledger_path)
    with pytest.raises(ledger.LedgerError):
        ledger.pair_official_outcomes(bad, path=ledger_path)
    assert _snapshot(ledger_path) == before


def test_pairing_io_failure_raises_without_partial_write_then_retry_pairs_once(ledger_path, monkeypatch):
    row = _obs()
    _append(ledger_path, [row], _Reader())
    before = _snapshot(ledger_path)
    if ledger_v3.directory(ledger_path).exists():
        original = ledger_v3._write_atomic

        def fail_current(target, payload):
            if target.name == "CURRENT":
                raise OSError("模拟断电")
            return original(target, payload)

        monkeypatch.setattr(ledger_v3, "_write_atomic", fail_current)
    else:
        def fail_dump(path, store):
            raise OSError("模拟断电")

        monkeypatch.setattr(ledger, "_atomic_dump", fail_dump)
    with pytest.raises(ledger.LedgerError, match="证据配对未完成"):
        ledger.pair_official_outcomes({CODE: {DAY: 0.3}}, path=ledger_path)
    monkeypatch.undo()
    if ledger_v3.directory(ledger_path).exists():
        # 失败代次目录可能残留，但 CURRENT 与已发布分区不变。
        root = ledger_v3.directory(ledger_path)
        fund_dir = ledger_v3.fund_directory(root, CODE)
        assert (fund_dir / "CURRENT").read_bytes() == before[str((fund_dir / "CURRENT").relative_to(root))]
    else:
        assert _snapshot(ledger_path) == before
    assert [item["id"] for item in _fund(ledger_path)["pending"]] == [row["id"]]
    assert ledger.pair_official_outcomes({CODE: {DAY: 0.3}}, path=ledger_path)["paired"] == 1
    assert ledger.pair_official_outcomes({CODE: {DAY: 0.3}}, path=ledger_path)["paired"] == 0


def test_pairing_refuses_rollback_corruption_and_unmigrated_v1(tmp_path):
    path = tmp_path / "valuation_replay_ledger.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ledger.LedgerError):
        ledger.pair_official_outcomes({CODE: {DAY: 0.3}}, path=path)
    path.write_text(json.dumps({"_schema_version": ledger.LEGACY_SCHEMA_VERSION, "funds": {}}),
                    encoding="utf-8")
    with pytest.raises(ledger.LedgerError, match="schema-v1"):
        ledger.pair_official_outcomes({CODE: {DAY: 0.3}}, path=path)
    marker = ledger_v3.rollback_state_path(path)
    marker.write_text("{}", encoding="utf-8")
    with pytest.raises(ledger.LedgerError, match="回滚未完成"):
        ledger.pair_official_outcomes({CODE: {DAY: 0.3}}, path=path)


# ── 关闭 / 影子模式原路径不变 ───────────────────────────────────────────────


def test_flush_observations_contract_is_unchanged(ledger_path):
    row = _obs()
    assert ledger.flush_observations([(CODE, row)], {}, path=ledger_path, now="2026-08-03T08:00:00Z") == {
        "observed": 1, "paired": 0, "written": True,
    }
    # 原路径照旧：先配旧 pending,再并入本轮观测(同轮观测不会被同轮官净配上)。
    same_cycle = _obs(target=NEXT_DAY)
    assert ledger.flush_observations(
        [(CODE, same_cycle)], {CODE: {DAY: 0.3, NEXT_DAY: 0.1}}, path=ledger_path,
        now="2026-08-04T08:00:00Z",
    ) == {"observed": 1, "paired": 1, "written": True}
    fund = _fund(ledger_path)
    assert [item["id"] for item in fund["paired"]] == [row["id"]]
    assert [item["id"] for item in fund["pending"]] == [same_cycle["id"]]
