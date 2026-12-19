"""v1.6.6:web.services.error_history_service 单测。

主要锁两件事:
1. error_history 乱序时(monitor stale write / 回填 / 并发覆盖)latest_diff / mae_5 /
   mae_20 / history_preview 必须按 date 取最新 N,不能按 append 顺序。
2. 非持仓基金(shares <= 0)不进入 payload —— 用户看报表是为了校准实际持仓。
"""
from __future__ import annotations

from unittest.mock import patch

from web.services.error_history_service import (
    _summarize_history,
    build_error_history_payload,
)
import pytest
from tests.store_helpers import FakeStore

# ── v1.10.18 T57:业务链 store 必传。本模块用内存 FakeStore,每个测试刷新一份;
#    原先 monkeypatch / patch 模块级 `load_funds` 的写法改成打在 STORE 上。
STORE = FakeStore()


@pytest.fixture(autouse=True)
def _fresh_store():
    global STORE
    STORE = FakeStore()


class TestSummarizeHistorySort:
    """_summarize_history 必须按 date 排序后再切窗口。"""

    def test_latest_diff_picks_max_date_not_append_order(self):
        """乱序 history:hist[0]=最新大误差、hist[-1]=最老小误差;旧实现拿 [-1] 漏算。"""
        history = [
            {"date": "2026-05-20", "diff": 1.5, "source": "拟合(海外)"},  # 真"最新"
            {"date": "2026-05-15", "diff": 0.5, "source": "实时"},
            {"date": "2026-05-01", "diff": 0.1, "source": "实时"},          # hist[-1] 但日期最老
        ]
        summary = _summarize_history(history)
        # 修前 latest_diff = 0.1(错);修后 1.5(对)
        assert summary["latest_diff"] == 1.5
        assert summary["samples"] == 3

    def test_negative_diff_preserved_in_latest(self):
        """latest_diff 是 signed,负值(估低)按 date 取最新时正负要保留。"""
        history = [
            {"date": "2026-05-01", "diff": 0.5},   # hist[0] 老但正
            {"date": "2026-05-20", "diff": -1.2},  # 真"最新" 负
        ]
        summary = _summarize_history(history)
        assert summary["latest_diff"] == -1.2

    def test_mae_5_window_picks_top_5_by_date(self):
        """超过 5 个样本时 mae_5 必须按 date 降序取最近 5 个的 |diff| 平均。"""
        # 7 个样本,旧实现按 append 顺序取 [-5:];这里故意把"按 date 真最近 5"
        # 散布在 hist 中间,验证 sort 后取末尾 5 才正确。
        history = [
            {"date": "2026-05-25", "diff": 0.1},  # 真最新
            {"date": "2026-05-01", "diff": 5.0},  # 老 + 大误差
            {"date": "2026-05-24", "diff": 0.2},
            {"date": "2026-05-23", "diff": 0.3},
            {"date": "2026-05-22", "diff": 0.4},
            {"date": "2026-05-21", "diff": 0.5},
            {"date": "2026-05-02", "diff": 4.0},  # 老 + 大误差
        ]
        summary = _summarize_history(history)
        # 近 5(按 date):05-21..05-25 → |diff| = [0.5, 0.4, 0.3, 0.2, 0.1] → MAE = 0.3
        assert summary["mae_5"] == 0.3
        # 近 20:全部 7 个 → MAE = (0.1+5.0+0.2+0.3+0.4+0.5+4.0)/7 ≈ 1.5
        assert abs(summary["mae_20"] - (0.1 + 5.0 + 0.2 + 0.3 + 0.4 + 0.5 + 4.0) / 7) < 1e-4
        # max_abs_diff 是全样本最大,不受窗口影响
        assert summary["max_abs_diff"] == 5.0

    def test_history_preview_is_recent_5_ascending(self):
        """history_preview 必须是按 date 升序的最近 5 条 raw 记录 —— 前端
        DetailDrawer reverse 后才能把最新一条顶到表头。"""
        history = [
            {"date": "2026-05-25", "diff": 0.5, "source": "拟合"},
            {"date": "2026-05-01", "diff": 0.1, "source": "实时"},
            {"date": "2026-05-24", "diff": 0.4, "source": "拟合"},
            {"date": "2026-05-23", "diff": 0.3, "source": "拟合"},
            {"date": "2026-05-22", "diff": 0.2, "source": "拟合"},
            {"date": "2026-05-21", "diff": 0.1, "source": "拟合"},
        ]
        preview = _summarize_history(history)["history_preview"]
        # 切了 5 条
        assert len(preview) == 5
        # 升序:第一条最老(05-21),最后一条最新(05-25)
        assert [p["date"] for p in preview] == [
            "2026-05-21", "2026-05-22", "2026-05-23", "2026-05-24", "2026-05-25",
        ]
        # 注意:05-01 那条被挤出窗口

    def test_missing_date_does_not_pollute_latest(self):
        """缺 date / 空 date 字段的样本字典序为 "",排到序首,不会被当成"最新"。"""
        history = [
            {"diff": 99.0, "source": "脏数据"},        # 缺 date
            {"date": "2026-05-15", "diff": 0.5},
            {"date": "2026-05-20", "diff": 1.0},       # 真"最新"
            {"date": "", "diff": 88.0},                # 空 date
        ]
        summary = _summarize_history(history)
        # latest 是 05-20 那条,不是脏数据 99.0
        assert summary["latest_diff"] == 1.0
        # 但 samples 仍 4(脏数据 diff 可解析)
        assert summary["samples"] == 4

    def test_empty_history_returns_zero_block(self):
        assert _summarize_history([]) == {
            "samples": 0,
            "mae_5": None,
            "mae_20": None,
            "max_abs_diff": None,
            "latest_diff": None,
            "source_dist": {},
            "history_preview": [],
        }

    def test_bad_diff_values_skipped(self):
        """非 dict / 非数 diff / 缺 diff 字段跳过,不污染分母。"""
        history = [
            {"date": "2026-05-20", "diff": 0.5},
            None,                                       # 非 dict
            {"date": "2026-05-19", "diff": "bad"},      # 非数
            {"date": "2026-05-18"},                     # 缺 diff
            {"date": "2026-05-17", "diff": 0.3},
        ]
        summary = _summarize_history(history)
        assert summary["samples"] == 2

    def test_source_dist_counts_all_sources(self):
        """source_dist 统计全样本(不仅近 5),反映此基金主要走哪条估值路径。"""
        history = [
            {"date": "2026-05-20", "diff": 0.5, "source": "拟合(海外)"},
            {"date": "2026-05-19", "diff": 0.4, "source": "拟合(海外)"},
            {"date": "2026-05-18", "diff": 0.3, "source": "实时"},
            {"date": "2026-05-17", "diff": 0.2},   # 缺 source → 计 "未知"
        ]
        summary = _summarize_history(history)
        assert summary["source_dist"] == {"拟合(海外)": 2, "实时": 1, "未知": 1}


class TestBuildErrorHistoryPayload:
    """build_error_history_payload 持仓过滤 + payload shape 契约。"""

    def test_default_role_never_reads_system_scope(self):
        """v1.11.3:缺省角色按普通用户 fail-closed，只返回当前账户基金。"""
        calls = []

        def other_owner_scope():
            calls.append("system")
            return {"OTHER": {"code": "OTHER", "name": "其他账户基金"}}

        with patch.object(STORE, "load_funds", return_value=[{"code": "OWN", "name": "自己的"}]), \
             patch("web.services.error_history_service.load_cache_readonly", return_value={}), \
             patch("web.services.error_history_service.system_tracked_funds",
                   side_effect=other_owner_scope):
            payload = build_error_history_payload(store=STORE)
        assert calls == []
        assert payload["scope"] == "account"
        assert [item["code"] for item in payload["items"]] == ["OWN"]

    def _run(self, fund_list, cache):
        with patch.object(STORE, "load_funds", return_value=fund_list), \
             patch("web.services.error_history_service.load_cache_readonly", return_value=cache):
            return build_error_history_payload(store=STORE)

    def test_holdings_and_watchlist_are_distinguished(self):
        """自选误差同样可见，组合聚合只统计有份额持仓。"""
        fund_list = [
            {"code": "HELD", "name": "持仓 A", "shares": "100"},
            {"code": "NOT_HELD", "name": "自选 B", "shares": "0"},   # 0 持仓
            {"code": "WATCH", "name": "观察 C"},                       # 缺 shares
        ]
        cache = {
            "HELD": {"error_history": [{"date": "2026-05-20", "diff": 0.5}]},
            "NOT_HELD": {"error_history": [{"date": "2026-05-20", "diff": 99.0}]},
            "WATCH": {"error_history": [{"date": "2026-05-20", "diff": 88.0}]},
        }
        payload = self._run(fund_list, cache)
        codes = {item["code"] for item in payload["items"]}
        assert codes == {"HELD", "NOT_HELD", "WATCH"}
        by_code = {item["code"]: item for item in payload["items"]}
        assert by_code["HELD"]["has_position"] is True
        assert by_code["NOT_HELD"]["has_position"] is False
        assert by_code["WATCH"]["has_position"] is False
        assert payload["aggregate"]["total_held"] == 1
        assert payload["aggregate"]["total_watchlist"] == 2

    def test_items_sorted_by_mae_20_desc(self):
        """items 按 mae_20 降序排,误差最大顶部。mae_20 为 None 的(无样本)排末尾。"""
        fund_list = [
            {"code": "A", "name": "小误差", "shares": "100"},
            {"code": "B", "name": "大误差", "shares": "100"},
            {"code": "C", "name": "无样本", "shares": "100"},
        ]
        cache = {
            "A": {"error_history": [{"date": "2026-05-20", "diff": 0.2}]},
            "B": {"error_history": [{"date": "2026-05-20", "diff": 1.5}]},
            "C": {},   # 无 history
        }
        payload = self._run(fund_list, cache)
        codes_order = [it["code"] for it in payload["items"]]
        # 大误差 B 在前,小误差 A 中间,无样本 C 末尾
        assert codes_order == ["B", "A", "C"]

    def test_bond_mean_history_never_reports_runtime_offset(self):
        history = [
            {"date": f"2026-05-{day:02d}", "diff": 0.4, "source": "均值"}
            for day in range(1, 29)
        ]
        payload = self._run([{"code": "B", "name": "债基", "shares": "100"}], {
            "B": {"error_history": history},
        })
        assert payload["items"][0]["error_offset"] == 0.0
        assert payload["aggregate"]["funds_with_offset"] == 0

    def test_payload_shape_keys_locked(self):
        """payload 顶层 + item + aggregate shape 契约,前端 ErrorHistoryPayload 依赖。"""
        fund_list = [{"code": "X", "name": "X", "shares": "100"}]
        cache = {"X": {"error_history": [
            {"date": "2026-05-20", "diff": 0.3, "source": "实时"},
        ], "error_offset": 0.05}}
        payload = self._run(fund_list, cache)
        # 顶层
        assert set(payload.keys()) == {"items", "aggregate", "scope"}
        assert payload["scope"] in {"system", "account"}
        # item
        item = payload["items"][0]
        required_item_keys = {
            "code", "name", "error_offset",
            "samples", "mae_5", "mae_20", "max_abs_diff", "latest_diff",
            "source_dist", "history_preview",
        }
        assert required_item_keys.issubset(item.keys()), (
            f"item 缺字段:{required_item_keys - set(item.keys())}"
        )
        # aggregate
        agg = payload["aggregate"]
        assert set(agg.keys()) == {
            "total_held", "funds_with_data", "funds_with_offset",
            "avg_mae_5", "avg_mae_20", "total_watchlist", "total_tracked",
        }
        assert agg["total_held"] == 1
        assert agg["funds_with_data"] == 1
        assert item["error_offset"] == 0.0
        assert agg["funds_with_offset"] == 0

    def test_admin_scope_reports_system_only_when_system_projection_succeeds(self):
        """scope 是前端权限文案契约；全系统成功与账户降级必须可区分。"""
        fund_list = [{"code": "OWN", "name": "本账户", "shares": "0"}]
        with patch.object(STORE, "load_funds", return_value=fund_list), \
             patch("web.services.error_history_service.load_cache_readonly", return_value={}), \
             patch("web.services.error_history_service.display_evidence.display_histories",
                   return_value={}), \
             patch("web.services.error_history_service.display_evidence.display_diagnostics",
                   return_value={}):
            with patch("web.services.error_history_service.system_tracked_funds",
                       return_value={"OTHER": {"code": "OTHER", "name": "其他账户"}}):
                system_payload = build_error_history_payload(store=STORE, viewer_role="admin")
            with patch("web.services.error_history_service.system_tracked_funds",
                       side_effect=RuntimeError("认证范围不可用")):
                account_payload = build_error_history_payload(store=STORE, viewer_role="admin")

        assert system_payload["scope"] == "system"
        assert {item["code"] for item in system_payload["items"]} == {"OWN", "OTHER"}
        assert account_payload["scope"] == "account"
        assert [item["code"] for item in account_payload["items"]] == ["OWN"]

    @pytest.mark.parametrize(
        ("viewer_role", "system_scope", "expected_scope"),
        [
            ("user", {"OTHER": {"code": "OTHER", "name": "其他账户"}}, ("OWN",)),
            ("admin", {"OTHER": {"code": "OTHER", "name": "其他账户"}},
             ("OTHER", "OWN")),
        ],
    )
    def test_cache_read_is_scoped_after_permission_scope_is_known(
            self, viewer_role, system_scope, expected_scope):
        """普通账号只读本 owner；admin 成功取得系统范围后才读跨 owner entry。"""
        import core.config as config

        seen = []

        def scoped_cache():
            seen.append(config.current_cache_read_scope())
            return {}

        with patch.object(STORE, "load_funds", return_value=[
                {"code": "OWN", "name": "本账户", "shares": "0"},
             ]), \
             patch("web.services.error_history_service.load_cache_readonly",
                   side_effect=scoped_cache), \
             patch("web.services.error_history_service.system_tracked_funds",
                   return_value=system_scope), \
             patch("web.services.error_history_service.display_evidence.display_histories",
                   return_value={}), \
             patch("web.services.error_history_service.display_evidence.display_diagnostics",
                   return_value={}):
            payload = build_error_history_payload(store=STORE, viewer_role=viewer_role)

        assert seen == [expected_scope]
        assert payload["scope"] == ("system" if viewer_role == "admin" else "account")

    def test_aggregate_empty_when_no_holdings(self):
        """无持仓时 items=[],aggregate 字段全 0 / None,不抛异常。"""
        payload = self._run([], {})
        assert payload["items"] == []
        assert payload["aggregate"] == {
            "total_held": 0, "funds_with_data": 0, "funds_with_offset": 0,
            "avg_mae_5": None, "avg_mae_20": None,
            "total_watchlist": 0, "total_tracked": 0,
        }

    def test_unsorted_cache_history_corrects_latest_via_summarize(self):
        """端到端:cache 给乱序 history,payload item.latest_diff 必须按 date 取最新。"""
        fund_list = [{"code": "Z", "name": "Z", "shares": "100"}]
        cache = {"Z": {"error_history": [
            {"date": "2026-05-25", "diff": 1.8},   # 真最新
            {"date": "2026-04-01", "diff": 0.1},   # 老
        ]}}
        payload = self._run(fund_list, cache)
        item = payload["items"][0]
        # 修前会拿 hist[-1] = 0.1;修后按 date 取 1.8
        assert item["latest_diff"] == 1.8


class TestMutualDisplayLabels:
    """互认份额的展示误差按学习表里现行的官方标签读出（评审 08 的展示一侧）；展示证据文件不改。"""

    DISPLAY = [
        {"date": "2026-12-08", "estimate": 0.1, "official": 0.3, "diff": -0.2, "source": "拟合(海外)"},
        {"date": "2026-12-09", "estimate": 0.0, "official": -0.8333, "diff": 0.8333, "source": "拟合(海外)"},
        {"date": "2026-12-10", "estimate": 0.2, "official": 0.5, "diff": -0.3, "source": "拟合(海外)"},
    ]

    def _payload(self, code, entry):
        fund_list = [{"code": code, "name": "示例环球人民币对冲", "shares": "10"}]
        with patch.object(STORE, "load_funds", return_value=fund_list), \
             patch("web.services.error_history_service.load_cache_readonly", return_value={code: entry}), \
             patch("web.services.error_history_service.display_evidence.display_histories",
                   return_value={code: [dict(row) for row in self.DISPLAY]}), \
             patch("web.services.error_history_service.display_evidence.display_diagnostics", return_value={}):
            return build_error_history_payload(store=STORE)["items"][0]["display"]

    def test_corrected_label_recomputes_display_error(self):
        # 12-09 的含息涨幅后来核实为 0：学习表已更正，展示证据里还是 -0.8333。
        entry = {"error_history": [
            {"date": "2026-12-08", "est_raw": 0.1, "official": 0.3, "diff": -0.2},
            {"date": "2026-12-09", "est_raw": 0.0, "official": 0.0, "diff": 0.0,
             "label_history": [{"official": -0.8333, "diff": 0.8333}]},
        ]}
        display = self._payload("968998", entry)
        by_day = {row["date"]: row for row in display["history_preview"]}
        assert (by_day["2026-12-09"]["official"], by_day["2026-12-09"]["diff"]) == (0.0, 0.0)
        # 没变的日子、学习表里没有的日子原样。
        assert by_day["2026-12-08"]["diff"] == -0.2 and by_day["2026-12-10"]["diff"] == -0.3
        assert display["samples"] == 3 and display["max_abs_diff"] == 0.3

    def test_voided_label_leaves_a_gap_until_verified(self):
        entry = {"error_history": [{"date": "2026-12-08", "est_raw": 0.1, "official": 0.3, "diff": -0.2}],
                 "label_voided": [{"date": "2026-12-09", "table": "error_history", "key": None,
                                   "row": {"date": "2026-12-09", "official": -0.8333}, "reason": "dividend_disputed"}]}
        display = self._payload("968998", entry)
        assert [row["date"] for row in display["history_preview"]] == ["2026-12-08", "2026-12-10"]
        assert display["samples"] == 2

    def test_ordinary_fund_display_rows_are_untouched(self):
        entry = {"error_history": [{"date": "2026-12-09", "est_raw": 0.0, "official": 0.0, "diff": 0.0}],
                 "label_voided": [{"date": "2026-12-10"}]}
        display = self._payload("990001", entry)
        by_day = {row["date"]: row for row in display["history_preview"]}
        assert by_day["2026-12-09"]["diff"] == 0.8333 and display["samples"] == 3


class TestDirtyFundRowsDoNotCrash:
    """v1.9.23 R5 P2#3(codex 第一轮):funds.json 脏行不得把 /api/error-history 打成 500。

    旧实现在 `for f in fund_list: f.get("code")` 上对非 dict 行直接 AttributeError ——
    而误差报表正是排查"数据源出问题了吗"的入口,数据一脏它就该在,不该跟着挂。

    ★ 只读净化:本服务全程只读,磁盘坏行原样保留(由 /api/health/data 的 funds_invalid
      读原始行如实上报);缺 name 的行只把展示名兜底成 code,**不跳过**,否则它的误差
      样本会从报表里消失。
    """

    def _run(self, fund_list, cache):
        from core import fund_sanitizer
        fund_sanitizer.reset_warn_state()          # 限频状态是模块级,用例间清场
        with patch.object(STORE, "load_funds", return_value=fund_list), \
             patch("web.services.error_history_service.load_cache_readonly", return_value=cache):
            return build_error_history_payload(store=STORE)

    def test_non_dict_and_codeless_rows_are_skipped(self):
        fund_list = [
            "我是脏数据",                                  # 非 dict
            None,                                          # 非 dict
            {"name": "无 code 的行", "shares": "100"},      # 缺 code
            {"code": "HELD", "name": "持仓 A", "shares": "100"},
        ]
        cache = {"HELD": {"error_history": [{"date": "2026-05-20", "diff": 0.5}]}}
        payload = self._run(fund_list, cache)
        assert [it["code"] for it in payload["items"]] == ["HELD"]
        assert payload["aggregate"]["total_held"] == 1

    def test_nameless_row_is_kept_with_code_fallback(self):
        """★ 缺 name 只兜底不跳过:它的误差样本必须仍进报表(名字降级成 code)。"""
        fund_list = [{"code": "009860", "shares": "100"}]     # 无 name
        cache = {"009860": {"error_history": [{"date": "2026-05-20", "diff": 1.2}]}}
        payload = self._run(fund_list, cache)
        assert len(payload["items"]) == 1
        item = payload["items"][0]
        assert item["code"] == "009860" and item["name"] == "009860"
        assert item["latest_diff"] == 1.2

    def test_dirty_rows_are_not_written_back(self):
        """红线:只读投影不得就地改写原始行。"""
        fund_list = ["脏", {"code": "009860", "shares": "100"}]
        self._run(fund_list, {})
        assert fund_list[0] == "脏"
        assert "name" not in fund_list[1]
