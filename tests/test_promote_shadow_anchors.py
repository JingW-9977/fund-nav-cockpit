"""v1.8.2 影子锚晋升脚本端到端测试(scripts/promote_shadow_anchors.py)。

importlib 载脚本 + monkeypatch DATA_DIR(users 布局 + overrides 文件动态跟随)/cache/审计路径,验证:
dry-run 不写盘只记审计、execute 武装后真写 anchor_overrides + 备份、execute 未武装降级 dry-run、
rollback 整段恢复晋升前 override。v1.9.0:写目标从 funds.json item.strategy 迁到全局
anchor_overrides.json,持仓评估范围 = 全部用户并集。
"""
import importlib.util
import json
from datetime import date, timedelta
from pathlib import Path

import pytest

import core.config as cfg
from core import anchor_overrides
from tests.valuation_fixtures import candidate_rows

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "promote_shadow_anchors.py"
_spec = importlib.util.spec_from_file_location("promote_shadow_anchors", _SCRIPT)
promote = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(promote)


def _mk(n, diff, end="2026-06-15"):
    d0 = date.fromisoformat(end)
    return [{"date": (d0 - timedelta(days=(n - 1 - i))).isoformat(),
             "est": round(1.0 + diff, 4), "official": 1.0, "diff": diff} for i in range(n)]


def _cache():
    return {
        "009860": {
            "strategy": {"anchor": "sz399986", "anchor_source": "keyword"},
            "candidate_errors": {"fit": candidate_rows('fit', _mk(8, 0.5))},
            "shadow_errors": {"sz399987": _mk(8, 0.2)},
            "error_history": [{"date": "2026-06-10", "diff": 0.1}] * 8,
        }
    }


def _setup(tmp_path, monkeypatch, *, strategy=None):
    # DATA_DIR → tmp:users_root()/overrides_file() 动态跟随,不碰真实 data/
    monkeypatch.setattr(cfg, "DATA_DIR", tmp_path)
    audit_p = tmp_path / "audit.jsonl"
    user_dir = tmp_path / "users" / "admin"
    user_dir.mkdir(parents=True)
    funds_p = user_dir / "funds.json"
    funds_p.write_text(json.dumps({"_schema_version": "1.0", "funds": [
        {"code": "009860", "name": "易方达中证银行", "shares": "100"},
    ]}, ensure_ascii=False), encoding="utf-8")
    if strategy:
        anchor_overrides.set_override("009860", strategy)
    monkeypatch.setattr(promote, "DATA_DIR", tmp_path)       # 备份落 tmp
    monkeypatch.setattr(promote, "_AUDIT_FILE", audit_p)
    monkeypatch.setattr(promote, "load_cache", lambda: _cache())
    monkeypatch.setattr(promote, "peek_all_shadow_candidate_names",
                        lambda: {"009860": {"sz399987": "中证银行AH"}})
    return funds_p, audit_p


def _override():
    return anchor_overrides.load_overrides().get("009860")


def _audit(audit_p):
    return [json.loads(x) for x in audit_p.read_text(encoding="utf-8").splitlines() if x.strip()]


def test_dry_run_records_audit_no_write(tmp_path, monkeypatch):
    _, audit_p = _setup(tmp_path, monkeypatch)
    monkeypatch.delenv("FC_AUTO_PROMOTE_ANCHORS", raising=False)
    monkeypatch.setattr("sys.argv", ["promote"])  # 无 --execute = dry-run
    assert promote.main() == 0
    assert _override() is None                        # 未写 overrides
    lines = _audit(audit_p)
    assert len(lines) == 1 and lines[0]["executed"] is False
    assert lines[0]["to_anchor"] == "sz399987" and lines[0]["delta_mae"] == 0.3


def test_execute_armed_writes_strategy(tmp_path, monkeypatch):
    _, audit_p = _setup(tmp_path, monkeypatch)
    monkeypatch.setenv("FC_AUTO_PROMOTE_ANCHORS", "1")
    monkeypatch.setattr("sys.argv", ["promote", "--execute"])
    assert promote.main() == 0
    s = _override()
    assert s["anchor"] == "sz399987"
    assert s["anchor_source"] == "shadow_promoted"
    assert s["promoted_from_anchor"] == "sz399986" and s["promoted_from_source"] == "keyword"
    assert "promoted_at" in s
    phases = [r.get("phase") for r in _audit(audit_p)]
    assert "pending" in phases and "committed" in phases   # 两阶段事务
    assert _audit(audit_p)[-1]["executed"] is True         # 末条 committed
    # v1.9.23 P2#6:原写法是 `assert glob(...) or True` —— `or True` 让它恒为真,等于没断言。
    # 真实行为是确定的:_backup_overrides 在 overrides 文件不存在/为空时**直接 return**,
    # 本用例(首次晋升,_setup 未预置 override)因此不该产生任何备份。备份为空是"没东西可备",
    # 不是"备份坏了" —— 见下面 test_execute_backs_up_existing_overrides 的正向对照。
    assert list(tmp_path.glob("anchor_overrides.json.promote-bak-*")) == []


def test_restore_auto_sentinel_promotes_and_rolls_back_to_auto(tmp_path, monkeypatch):
    _, audit_p = _setup(tmp_path, monkeypatch, strategy={
        "anchor": "__restore_auto__", "restore_auto": True, "request_token": "req-1",
    })
    monkeypatch.setenv("FC_AUTO_PROMOTE_ANCHORS", "1")
    monkeypatch.setattr("sys.argv", ["promote", "--execute"])
    assert promote.main() == 0
    promoted = _override()
    assert promoted["anchor"] == "sz399987"
    assert promoted["anchor_source"] == "shadow_promoted"
    assert "restore_auto" not in promoted and "request_token" not in promoted
    committed = [r for r in _audit(audit_p) if r.get("phase") == "committed"][-1]
    assert committed["from_strategy"] is None

    monkeypatch.setattr("sys.argv", ["promote", "--rollback", "009860"])
    assert promote.main() == 0
    assert _override() is None


def test_execute_backs_up_existing_overrides(tmp_path, monkeypatch):
    """正向对照:overrides 文件已存在时,execute 写前必须留一份带时间戳的备份,
    且内容 = 晋升**前**的原文(备份成了新值就等于没备份,rollback 无从下手)。"""
    # 预置一个**已晋升过**的 override(anchor 与 cache 锚一致 → 不触发「刚改锚」跳过;
    # source=shadow_promoted → 可再评估,manual 会被 evaluate 的来源守门拦下)
    _setup(tmp_path, monkeypatch,
           strategy={"anchor": "sz399986", "anchor_source": "shadow_promoted"})
    before = anchor_overrides.overrides_file().read_bytes()
    monkeypatch.setenv("FC_AUTO_PROMOTE_ANCHORS", "1")
    monkeypatch.setattr("sys.argv", ["promote", "--execute"])
    assert promote.main() == 0
    assert _override()["anchor"] == "sz399987"          # 前提:这一轮真的晋升了

    baks = list(tmp_path.glob("anchor_overrides.json.promote-bak-*"))
    assert len(baks) == 1
    assert baks[0].read_bytes() == before


def test_execute_without_env_is_dry_run(tmp_path, monkeypatch):
    _, audit_p = _setup(tmp_path, monkeypatch)
    monkeypatch.delenv("FC_AUTO_PROMOTE_ANCHORS", raising=False)
    monkeypatch.setattr("sys.argv", ["promote", "--execute"])  # 旗有、env 无 → 降级
    assert promote.main() == 0
    assert _override() is None          # 武装闸拦下,未写
    assert _audit(audit_p)[0]["executed"] is False


def test_rollback_restores_pre_promotion(tmp_path, monkeypatch):
    _, audit_p = _setup(tmp_path, monkeypatch)
    monkeypatch.setenv("FC_AUTO_PROMOTE_ANCHORS", "1")
    monkeypatch.setattr("sys.argv", ["promote", "--execute"])
    assert promote.main() == 0
    assert _override()["anchor"] == "sz399987"
    # 回滚:恢复晋升前 override(本例 = null → 回自动解析)
    monkeypatch.setattr("sys.argv", ["promote", "--rollback", "009860"])
    assert promote.main() == 0
    assert _override() is None
    assert _audit(audit_p)[-1]["reason"] == "rollback"


def test_rollback_twice_is_idempotent(tmp_path, monkeypatch):
    _, audit_p = _setup(tmp_path, monkeypatch)
    monkeypatch.setenv("FC_AUTO_PROMOTE_ANCHORS", "1")
    monkeypatch.setattr("sys.argv", ["promote", "--execute"])
    assert promote.main() == 0
    monkeypatch.setattr("sys.argv", ["promote", "--rollback", "009860"])
    assert promote.main() == 0
    n_after_first = len(_audit(audit_p))
    assert promote.main() == 0                        # 再回滚 = no-op
    assert len(_audit(audit_p)) == n_after_first      # 不再追加审计
    assert _override() is None


def test_execute_audit_failure_blocks_write(tmp_path, monkeypatch):
    # codex 安全点①:execute 审计失败必须阻断写盘(否则 overrides 改了、审计没落、rollback 无依据)
    _setup(tmp_path, monkeypatch)
    # 审计目标指向不存在的目录 → strict append 抛 FileNotFoundError(OSError 子类)
    monkeypatch.setattr(promote, "_AUDIT_FILE", tmp_path / "missing_dir" / "audit.jsonl")
    monkeypatch.setenv("FC_AUTO_PROMOTE_ANCHORS", "1")
    monkeypatch.setattr("sys.argv", ["promote", "--execute"])
    assert promote.main() == 1                # 审计失败 → main 捕获 → 返回 1
    assert _override() is None                # overrides 未被改(审计先落、抛在批量写前)


def test_execute_save_failure_leaves_no_committed(tmp_path, monkeypatch):
    # codex 安全点(反方向):批量写失败 → overrides 没改,审计只有 pending、无 committed,rollback 不认
    _, audit_p = _setup(tmp_path, monkeypatch)
    monkeypatch.setenv("FC_AUTO_PROMOTE_ANCHORS", "1")

    def _boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(promote.anchor_overrides, "update_overrides", _boom)
    monkeypatch.setattr("sys.argv", ["promote", "--execute"])
    assert promote.main() == 1                        # 批量写抛 → main 捕获返回 1
    assert _override() is None                        # 未改盘
    phases = [r.get("phase") for r in _audit(audit_p)]
    assert "pending" in phases and "committed" not in phases   # 有意图、无 committed
    # rollback 只认 committed → 此刻无可回滚
    monkeypatch.setattr("sys.argv", ["promote", "--rollback", "009860"])
    assert promote.main() == 0
    assert _override() is None


def test_execute_revalidates_against_concurrent_edit(tmp_path, monkeypatch):
    # codex 三轮 TOCTOU:预览评估达标,但窗口期管理员把锚手动改了(overrides 变)→ 复评跳过,
    # 不拿旧 decision 覆盖手动变更
    _, audit_p = _setup(tmp_path, monkeypatch)
    monkeypatch.setenv("FC_AUTO_PROMOTE_ANCHORS", "1")
    real_load = promote.anchor_overrides.load_overrides
    calls = {"n": 0}

    def _staged_load():
        calls["n"] += 1
        if calls["n"] == 2:   # 第 2 次 = 复评读;模拟窗口期并发写:管理员把锚改成手动 sz399999
            return {"009860": {"anchor": "sz399999"}}
        return real_load()

    monkeypatch.setattr(promote.anchor_overrides, "load_overrides", _staged_load)
    monkeypatch.setattr("sys.argv", ["promote", "--execute"])
    assert promote.main() == 0
    # 复评:overrides 锚 sz399999 ≠ cache 锚 sz399986 → 跳过,未晋升;真实文件未被覆盖成 sz399987
    assert _override() is None   # update_overrides 未被调(真实 overrides 文件仍空)
    phases = [r.get("phase") for r in _audit(audit_p)] if audit_p.exists() else []
    assert "committed" not in phases


def test_skip_when_override_anchor_differs_from_cache(tmp_path, monkeypatch):
    # codex 安全点②:刚晋升(overrides 锚=新)但 monitor 未同步(cache 锚=旧 + 旧误差表)→ 跳过,
    # 不拿新身份配旧基线
    _, audit_p = _setup(
        tmp_path, monkeypatch,
        strategy={"anchor": "sz399987", "anchor_source": "shadow_promoted"})
    stale_cache = {"009860": {
        "strategy": {"anchor": "sz399986", "anchor_source": "keyword"},   # cache 仍旧锚
        "candidate_errors": {"fit": candidate_rows('fit', _mk(8, 0.5))},
        "shadow_errors": {"sz399988": _mk(8, 0.2)},                       # 有个会赢的候选(无跳过则 eligible)
        "error_history": [{"date": "2026-06-10", "diff": 0.1}] * 8,
    }}
    monkeypatch.setattr(promote, "load_cache", lambda: stale_cache)
    monkeypatch.delenv("FC_AUTO_PROMOTE_ANCHORS", raising=False)
    monkeypatch.setattr("sys.argv", ["promote"])     # dry-run
    assert promote.main() == 0
    assert not audit_p.exists() or _audit(audit_p) == []   # 被跳过 → 无 eligible → 无审计
    assert _override() == {"anchor": "sz399987", "anchor_source": "shadow_promoted"}


def test_union_covers_all_users_holdings(tmp_path, monkeypatch):
    # v1.9.0:评估范围 = 全部用户持仓并集 —— 只有 bob 持有的基金也能晋升
    _, audit_p = _setup(tmp_path, monkeypatch)
    bob_dir = tmp_path / "users" / "bob"
    bob_dir.mkdir(parents=True)
    (bob_dir / "funds.json").write_text(json.dumps({"_schema_version": "1.0", "funds": [
        {"code": "007474", "name": "华夏创业板", "shares": "10"},
    ]}, ensure_ascii=False), encoding="utf-8")
    funds = promote._held_funds_union()
    assert {f["code"] for f in funds} == {"009860", "007474"}


# ── v1.9.25 codex round-12 P2:脏 provenance 打崩晋升链 ────────────────────────


def _dirty_source_cache(src):
    """把 `_cache()` 的 anchor_source 换成脏值(quant_engine_cache 可手改)。"""
    c = _cache()
    c["009860"]["strategy"]["anchor_source"] = src
    return c


@pytest.mark.parametrize("dirty", [{"a": 1}, {"nested": {"y": 2}}, ["x"], 123, True, "bogus"])
def test_evaluate_all_survives_dirty_anchor_source(tmp_path, monkeypatch, dirty):
    """脏 anchor_source 不得打崩整轮晋升评估。

    `_current_anchor` 从 quant_engine_cache 的存量 strategy **原样**取 anchor_source,
    `evaluate_promotion` 的 source 守门是集合成员判断 —— 不可哈希的脏值(dict/list)直接抛
    `TypeError: unhashable type`,一条坏 cache 就让整轮评估崩掉。monitor 侧虽已净化,但本脚本
    是独立进程、可能早于下一轮 monitor 跑,守门必须落在 `evaluate_promotion` 入口。

    ★ 回归锁**走真实链** `_evaluate_all`(codex 明确要求):只直接测判据函数,测不出脚本这条
    取值路径 —— 上一轮就是这么漏掉的。
    """
    _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(promote, "load_cache", lambda: _dirty_source_cache(dirty))
    funds = promote._held_funds_union()
    decisions = promote._evaluate_all(
        funds, anchor_overrides.load_overrides(), _dirty_source_cache(dirty),
        {"009860": {"sz399987": "中证银行AH"}}, margin=0.15, min_samples=8)
    assert decisions, "坏 cache 不该让整轮评估消失"
    d = decisions[0]
    assert d["eligible"] is False
    assert "来源非法" in d["skip_reason"], d["skip_reason"]


def test_evaluate_all_still_promotes_on_valid_source(tmp_path, monkeypatch):
    """反例:合法 keyword 来源仍照常评出 eligible(锁住新守门没把正常晋升一起挡掉)。"""
    _setup(tmp_path, monkeypatch)
    decisions = promote._evaluate_all(
        promote._held_funds_union(), anchor_overrides.load_overrides(), _cache(),
        {"009860": {"sz399987": "中证银行AH"}}, margin=0.15, min_samples=8)
    assert decisions and decisions[0]["eligible"] is True, decisions
    assert decisions[0]["to_anchor"] == "sz399987"


# ── T60(v1.10.17):操作级 preflight + 批量提交前逐锚校验 + 缺候选名不合成 desc ──

def test_preflight_blocks_on_corrupt_overrides_source(tmp_path, monkeypatch, caplog):
    """真源损坏(无备份)→ load_overrides 回空但那不是真实基线:评估 / 写盘都阻断,退出码 2,无审计。"""
    _, audit_p = _setup(tmp_path, monkeypatch)
    anchor_overrides.overrides_file().write_text("{not json", encoding="utf-8")
    monkeypatch.setenv("FC_AUTO_PROMOTE_ANCHORS", "1")
    monkeypatch.setattr("sys.argv", ["promote", "--execute"])
    with caplog.at_level("ERROR"):
        assert promote.main() == 2
    assert any("preflight 阻断" in r.getMessage() and "corrupt" in r.getMessage() for r in caplog.records)
    assert not audit_p.exists()
    assert anchor_overrides.overrides_file().read_text(encoding="utf-8") == "{not json"   # 一字未动


def test_preflight_blocks_on_empty_cache_baseline(tmp_path, monkeypatch, caplog):
    """有持仓但 cache 一只都没有条目 = 意外空基线:不能让每只都静默跳过、假报「无基金达门槛」。"""
    _, audit_p = _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(promote, "load_cache", lambda: {})
    monkeypatch.setattr("sys.argv", ["promote"])
    with caplog.at_level("ERROR"):
        assert promote.main() == 2
    assert any("意外空基线" in r.getMessage() for r in caplog.records)
    assert not audit_p.exists()


def test_preflight_missing_table_is_legit_empty(tmp_path, monkeypatch, caplog):
    """overrides 文件不存在 = 合法空表(首次晋升):照常评估。"""
    _setup(tmp_path, monkeypatch)
    monkeypatch.setattr("sys.argv", ["promote"])
    with caplog.at_level("INFO"):
        assert promote.main() == 0
    assert any("合法空表" in r.getMessage() for r in caplog.records)


def test_missing_candidate_name_writes_no_desc(tmp_path, monkeypatch, caplog):
    """缺候选名:不再合成「sz399987跟踪(影子晋升)」,desc 不写(旧锚 desc 也摘掉),交 monitor 单一来源。"""
    # 已晋升锚可再评估(keyword 显式 override 会被当 manual 拦掉),旧 desc 是上一次晋升写的
    _setup(tmp_path, monkeypatch, strategy={
        "anchor": "sz399986", "desc": "旧银行指数跟踪(影子晋升)", "anchor_source": "shadow_promoted",
        "promoted_from_anchor": "sh000300", "promoted_from_source": "keyword", "promoted_at": "2026-08-01T00:00:00+08:00",
    })
    monkeypatch.setattr(promote, "peek_all_shadow_candidate_names", lambda: {})
    monkeypatch.setenv("FC_AUTO_PROMOTE_ANCHORS", "1")
    monkeypatch.setattr("sys.argv", ["promote", "--execute"])
    with caplog.at_level("INFO"):
        assert promote.main() == 0
    s = _override()
    assert s["anchor"] == "sz399987" and s["anchor_source"] == "shadow_promoted"
    assert "desc" not in s
    assert any("候选名缺失" in r.getMessage() for r in caplog.records)


def test_candidate_name_present_writes_named_desc(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    monkeypatch.setenv("FC_AUTO_PROMOTE_ANCHORS", "1")
    monkeypatch.setattr("sys.argv", ["promote", "--execute"])
    assert promote.main() == 0
    assert _override()["desc"] == "中证银行AH跟踪(影子晋升)"


def test_batch_validation_rejects_whole_batch_before_pending(tmp_path, monkeypatch, caplog):
    """生成锚校验失败(如不在行情池)→ 整批不写、不写 pending 审计、退出码 2。"""
    _, audit_p = _setup(tmp_path, monkeypatch)
    real_build = promote._build_promoted_strategy

    def _bad_build(old, d, now):
        new = real_build(old, d, now)
        new["anchor"] = "zz999999"          # 既非行情池成员也非 domestic 码
        return new

    monkeypatch.setattr(promote, "_build_promoted_strategy", _bad_build)
    monkeypatch.setenv("FC_AUTO_PROMOTE_ANCHORS", "1")
    monkeypatch.setattr("sys.argv", ["promote", "--execute"])
    with caplog.at_level("ERROR"):
        assert promote.main() == 2
    assert any("生成锚校验失败" in r.getMessage() for r in caplog.records)
    assert _override() is None
    phases = [r.get("phase") for r in _audit(audit_p)] if audit_p.exists() else []
    assert "pending" not in phases and "committed" not in phases


@pytest.mark.parametrize("mutate, why", [
    (lambda n, d: n.update(anchor=d["from_anchor"]), "与当前锚相同"),
    (lambda n, d: n.update(anchor_source="manual"), "anchor_source"),
    (lambda n, d: n.pop("promoted_at"), "晋升标记"),
    (lambda n, d: n.update(desc=""), "desc 存在但为空"),
    (lambda n, d: n.update(desc="sz399987跟踪(影子晋升)"), "直显 qt_code"),
])
def test_validate_promoted_entry_rules(mutate, why):
    d = {"code": "009860", "from_anchor": "sz399986", "from_source": "keyword", "to_anchor": "sz399987", "to_name": "中证银行AH"}
    new = promote._build_promoted_strategy({}, d, "2026-09-15T20:00:00+08:00")
    assert promote._validate_promoted_entry("009860", d, new) is None
    mutate(new, d)
    assert why in (promote._validate_promoted_entry("009860", d, new) or "")


@pytest.mark.parametrize("code", ["", "   "])
def test_empty_rollback_code_is_rejected_not_promoted(monkeypatch, code):
    """`--rollback ""` 不能按假值回落去跑晋升(v1.12.25 Review P1 同类):直接参数错误退出，晋升不执行。"""
    called = []
    monkeypatch.setattr(promote, "_run_promote", lambda args: called.append(args) or 0)
    monkeypatch.setattr("sys.argv", ["promote", "--rollback", code, "--execute"])
    with pytest.raises(SystemExit) as exc:
        promote.main()
    assert exc.value.code == 2 and called == []


# ── 显著性审计(只审计不判定):单侧配对 t + Holm/Bonferroni,同一统一窗口 ──

def _mk_var(n, diffs, end="2026-06-15"):
    d0 = date.fromisoformat(end)
    return [{"date": (d0 - timedelta(days=(n - 1 - i))).isoformat(),
             "est": round(1.0 + diffs[i], 4), "official": 1.0, "diff": diffs[i]} for i in range(n)]


_FIT_DIFFS = [0.55, -0.48, 0.6, -0.42, 0.5, -0.58, 0.45, -0.52, 0.62, -0.47]
_GOOD_DIFFS = [0.1, -0.15, 0.2, -0.05, 0.12, -0.18, 0.08, -0.1, 0.15, -0.07]
_NEAR_DIFFS = [0.5, -0.5, 0.55, -0.45, 0.48, -0.55, 0.47, -0.5, 0.6, -0.45]


def _var_cache(with_second=True):
    shadow = {"sz399987": _mk_var(10, _GOOD_DIFFS)}
    if with_second:
        shadow["sz399951"] = _mk_var(10, _NEAR_DIFFS)
    return {"009860": {
        "strategy": {"anchor": "sz399986", "anchor_source": "keyword"},
        "candidate_errors": {"fit": candidate_rows('fit', _mk_var(10, _FIT_DIFFS))},
        "shadow_errors": shadow,
        "error_history": [{"date": "2026-06-10", "diff": 0.1}] * 8,
    }}


def _var_setup(tmp_path, monkeypatch, cache):
    funds_p, audit_p = _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(promote, "load_cache", lambda: cache)
    monkeypatch.setattr(promote, "peek_all_shadow_candidate_names",
                        lambda: {"009860": {"sz399987": "中证银行AH", "sz399951": "银行指数"}})
    return funds_p, audit_p


def test_significance_matches_hand_holm_and_never_changes_decision(tmp_path, monkeypatch):
    cache = _var_cache()
    _var_setup(tmp_path, monkeypatch, cache)
    decisions = promote._evaluate_all(
        promote._held_funds_union(), anchor_overrides.load_overrides(), cache,
        {"009860": {"sz399987": "中证银行AH", "sz399951": "银行指数"}}, margin=0.15, min_samples=8)
    d = decisions[0]
    entry = cache["009860"]
    direct = promote.evaluate_promotion(
        code="009860", name="易方达中证银行", current_anchor="sz399986", current_source="keyword",
        candidate_errors=entry["candidate_errors"], shadow_errors=entry["shadow_errors"],
        candidate_names={"sz399987": "中证银行AH", "sz399951": "银行指数"},
        error_history_n=8, current_name=None, margin=0.15, min_samples=8)
    assert {k: v for k, v in d.items() if k != "significance"} == direct
    assert d["eligible"] is True and d["to_anchor"] == "sz399987"
    sig = d["significance"]
    assert sig["status"] == "ok" and sig["k"] == 2 and sig["window_n"] == d["sample_count"] == 10
    assert sig["focus_anchor"] == "sz399987" and sig["margin_in_test"] is False
    p = {}
    for qt, diffs in (("sz399987", _GOOD_DIFFS), ("sz399951", _NEAR_DIFFS)):
        delta = [abs(a) - abs(b) for a, b in zip(_FIT_DIFFS, diffs)]
        p[qt] = promote.stat_inference.paired_t_one_sided(delta)["p"]
        assert sig["candidates"][qt]["p_raw"] == pytest.approx(p[qt])
    lo, hi = sorted(p.values())
    holm_lo, holm_hi = min(1.0, 2 * lo), max(min(1.0, 2 * lo), hi)
    expected_holm = holm_lo if p["sz399987"] == lo else holm_hi
    assert sig["p_holm"] == pytest.approx(expected_holm)
    assert sig["p_bonf"] == pytest.approx(min(1.0, 2 * p["sz399987"]))
    assert sig["would_pass_holm_0.10"] is (sig["p_holm"] < 0.10)
    assert sig["would_pass_holm_0.05"] is (sig["p_holm"] < 0.05)


def test_significance_k1_holm_equals_raw_and_audit_record_carries_it(tmp_path, monkeypatch, caplog):
    _, audit_p = _var_setup(tmp_path, monkeypatch, _var_cache(with_second=False))
    monkeypatch.delenv("FC_AUTO_PROMOTE_ANCHORS", raising=False)
    monkeypatch.setattr("sys.argv", ["promote"])
    with caplog.at_level("INFO", logger="promote_shadow_anchors"):
        assert promote.main() == 0
    record = _audit(audit_p)[0]
    sig = record["significance"]
    assert record["phase"] == "dryrun" and sig["k"] == 1
    assert sig["p_holm"] == pytest.approx(sig["p_raw"]) == pytest.approx(sig["p_bonf"])
    assert "仅作方向参考" in caplog.text and "显著性(审计)" in caplog.text


def test_significance_window_equals_baseline_common_stats_window(tmp_path, monkeypatch):
    """候选带基线之外的额外日期时,统一窗口仍由 baseline_common_stats 决定,n 一致。"""
    fit = _mk_var(10, _FIT_DIFFS)
    extra = _mk_var(10, _GOOD_DIFFS, end="2026-06-14")  # 错开一天:共同日 9 个
    stats = promote.baseline_common_stats(fit, {"x": extra}, recent_n=10, min_samples=8)
    sig = promote.significance_audit(fit, {"x": extra}, min_samples=8)
    assert sig["status"] == "ok" and sig["window_n"] == stats[2] == 9
    assert sig["candidates"]["x"]["mae"] == round(stats[1]["x"], 4)
    monkeypatch.setattr(promote, "baseline_common_stats", lambda *a, **k: (stats[0], stats[1], 8))
    assert promote.significance_audit(fit, {"x": extra}, min_samples=8)["status"] == "window_mismatch"
    assert promote.significance_audit(fit, {}, min_samples=8)["status"] in {"no_common_window", "window_mismatch"}


def test_constant_delta_candidate_has_no_p_but_counts_in_k(tmp_path, monkeypatch):
    fit = _mk_var(10, _FIT_DIFFS)
    constant = _mk_var(10, [abs(v) - 0.3 if v > 0 else v + 0.3 for v in _FIT_DIFFS])
    sig = promote.significance_audit(fit, {"c": constant, "g": _mk_var(10, _GOOD_DIFFS)}, min_samples=8)
    assert sig["k"] == 2
    assert sig["candidates"]["c"]["p_raw"] is None and sig["candidates"]["c"]["p_holm"] is None
    assert sig["candidates"]["g"]["p_holm"] >= sig["candidates"]["g"]["p_raw"]


def test_significance_errors_never_block_promotion_decision(tmp_path, monkeypatch):
    cache = _var_cache()
    _var_setup(tmp_path, monkeypatch, cache)

    def boom(*_a, **_k):
        raise ZeroDivisionError("boom")

    monkeypatch.setattr(promote.stat_inference, "paired_t_one_sided", boom)
    d = promote._evaluate_all(
        promote._held_funds_union(), anchor_overrides.load_overrides(), cache,
        {"009860": {"sz399987": "中证银行AH"}}, margin=0.15, min_samples=8)[0]
    assert d["eligible"] is True and d["significance"]["status"] == "error:ZeroDivisionError"


def test_no_audit_dry_run_writes_nothing_and_rejects_write_modes(tmp_path, monkeypatch):
    _, audit_p = _setup(tmp_path, monkeypatch)
    monkeypatch.delenv("FC_AUTO_PROMOTE_ANCHORS", raising=False)
    monkeypatch.setattr("sys.argv", ["promote", "--no-audit"])
    assert promote.main() == 0
    assert not audit_p.exists() and _override() is None
    for argv in (["promote", "--no-audit", "--execute"], ["promote", "--no-audit", "--rollback", "009860"]):
        monkeypatch.setattr("sys.argv", argv)
        with pytest.raises(SystemExit) as exc:
            promote.main()
        assert exc.value.code == 2
    assert not audit_p.exists()
