"""v1.8.5 买入 pending 路径专项:_settle_pending_buys + _prefetch 扩 pending_buys + _try_settle_pending 接线。

对称 test_engine_pending_sells,锁住:
- 结算加权 cost 与 web.fund_ops.buy_fund **同口径**(成本含申购费 ≈ 扣款总额 amount)。
- 三档选价复用 _resolve_settle_nav(同日 nav / 紧邻 base_nav / 多日 gap exact),取不到价保留重试。
- per-item 异常隔离 + retry_count 上限 PENDING_BUY_MAX_RETRY → 归档 failed_pending_buys。
- 脏数据防御:非 dict 条目直接归档、retry_count 容错读取、buy_amount 严格解析、settle_nav<=0 / 量化份额为 0 守门。
- _prefetch_settle_navs 同时扫 pending_buys(buy_date 作结算日),与同日 sell 去重共用一次取价。
- 不动 cost 抹零 / is_clear(买入无清仓对偶)。
"""

import pytest

from core.engine.monitor import PENDING_BUY_MAX_RETRY, LiveMonitorEngine
from core.money import D
from core.timeutil import today_bjt
from web.fund_ops import buy_fund
from tests.store_helpers import FakeStore


def _act(nav_date, base_date=None, base_nav="1.0000", nav="1.0500"):
    a = {"date": nav_date, "base_nav": D(base_nav), "nav": D(nav), "rate": 5.0}
    if base_date is not None:
        a["base_date"] = base_date
    return a


def _pending_buy(buy_date, amount="1000.00", fee_rate="0", retry_count=None, src=None):
    e = {"buy_amount": amount, "fee_rate": fee_rate, "buy_date": buy_date}
    if retry_count is not None:
        e["retry_count"] = retry_count
    if src is not None:
        e["src"] = src
    return e


class TestSettlePendingBuysCostParity:
    """结算加权 cost 必须与 buy_fund 同口径:成本含申购费,fresh / 加权两路都对得上。"""

    def test_fresh_position_cost_equals_settle_nav_with_fee(self):
        # 全新自选(shares=0):amount=1001、fee=0.001 → net=1000、shares=1000/2=500,
        # cost_nav = 2.0*(1.001) = 2.002 → cost=2.0020。验「成本含申购费」。
        engine = LiveMonitorEngine()
        act = _act("2024-01-15", base_date="2024-01-14", base_nav="2.0000", nav="2.1000")
        item = {"code": "B1", "name": "新建仓", "shares": D("0"), "cost": D("0"), "total_cost": D("0"),
                "pending_buys": [_pending_buy("2024-01-14", amount="1001.00", fee_rate="0.001")]}
        msgs, dirty = engine._settle_pending_buys([item], {"B1": {"actual": act}})
        assert len(msgs) == 1
        assert dirty is True
        # net = 1001/1.001 = 1000;shares = 1000/2.0 = 500.00
        assert item["shares"] == D("500.00")
        # cost_nav = 2.0 * 1.001 = 2.002
        assert item["cost"] == D("2.0020")
        # history 落一笔 buy,带 src="pending"
        assert len(item["history"]) == 1
        h = item["history"][0]
        assert h["type"] == "buy" and h["src"] == "pending"
        assert h["date"] == "2024-01-14"
        assert h["shares"] == D("500.00")
        assert h["nav"] == D("2.0000")  # 紧邻发布日 → base_nav
        # 结清 → pending_buys 字段删除
        assert "pending_buys" not in item

    def test_parity_with_buy_fund_weighted(self):
        """核心不变量:pending 结算的 shares/cost 与「先算出份额再走 buy_fund」逐位相等。"""
        engine = LiveMonitorEngine()
        act = _act("2024-01-15", base_date="2024-01-14", base_nav="2.0000", nav="2.1000")
        # 已有 1000 份 @ cost 2.5;pending 买入 amount=3003、fee=0.001、结算价 base_nav=2.0
        item = {"code": "B2", "name": "加权", "shares": D("1000"), "cost": D("2.5"), "total_cost": D("2500"),
                "pending_buys": [_pending_buy("2024-01-14", amount="3003.00", fee_rate="0.001")]}
        msgs, dirty = engine._settle_pending_buys([item], {"B2": {"actual": act}})
        assert len(msgs) == 1

        # 用 buy_fund 走「等价即时买入」对照:net=3003/1.001=3000,shares=3000/2=1500
        twin = {"code": "B2", "name": "加权", "shares": D("1000"), "cost": D("2.5"), "total_cost": D("2500"), "history": []}
        buy_fund(twin, D("1500.00"), D("2.0000"), fee_rate=D("0.001"), buy_date="2024-01-14")
        assert item["shares"] == twin["shares"]
        assert item["cost"] == twin["cost"]

    def test_default_fee_rate_path(self):
        # entry 无显式 fee → 入队时 _enqueue_pending_buy 已写 DEFAULT_BUY_FEE_RATE;这里直接给 0 验纯额。
        engine = LiveMonitorEngine()
        act = _act("2024-01-15", base_date="2024-01-14", base_nav="2.0000")
        item = {"code": "B3", "name": "零费", "shares": D("0"), "cost": D("0"), "total_cost": D("0"),
                "pending_buys": [_pending_buy("2024-01-14", amount="1000.00", fee_rate="0")]}
        engine._settle_pending_buys([item], {"B3": {"actual": act}})
        assert item["shares"] == D("500.00")
        assert item["cost"] == D("2.0000")

    def test_shares_follow_bank_rounding(self):

        engine = LiveMonitorEngine()
        act = _act("2026-08-19", base_date="2026-08-18", base_nav="1.25", nav="1.36")
        item = {"code": "990201", "name": "示例基金", "shares": D("0"), "cost": D("0"), "total_cost": D("0"),
                "pending_buys": [_pending_buy("2026-08-18", amount="37.50", fee_rate="0.01")]}
        msgs, _ = engine._settle_pending_buys([item], {"990201": {"actual": act}})
        assert len(msgs) == 1
        assert item["shares"] == D("29.70")
        assert item["history"][0]["shares"] == D("29.70")
        assert item["total_cost"] == D("37.50")

    def test_dca_prediction_source_survives_settlement(self):
        engine = LiveMonitorEngine()
        act = _act("2024-01-15", base_date="2024-01-14", base_nav="2.0000")
        item = {"code": "B4", "name": "海外定投", "shares": D("0"), "cost": D("0"), "total_cost": D("0"),
                "pending_buys": [_pending_buy(
                    "2024-01-14", src="dca_prediction",
                )]}

        engine._settle_pending_buys([item], {"B4": {"actual": act}})

        assert item["history"][0]["src"] == "dca_prediction"

    def test_dca_prediction_settlement_keeps_amount_and_check_mark(self):
        """v1.15.3(Review R1):结算时记下实际扣款总额(撤销按它减回),在途时做的「核对无误」带进流水。"""
        engine = LiveMonitorEngine()
        act = _act("2024-01-15", base_date="2024-01-14", base_nav="2.0000")
        pending = _pending_buy("2024-01-14", src="dca_prediction")
        pending["dca_checked"] = "2024-01-14"
        item = {"code": "B5", "name": "海外定投", "shares": D("0"), "cost": D("0"), "total_cost": D("0"),
                "pending_buys": [pending, _pending_buy("2024-01-14", amount="50.00")]}

        engine._settle_pending_buys([item], {"B5": {"actual": act}})

        settled = {h.get("src"): h for h in item["history"]}
        assert settled["dca_prediction"]["dca_checked"] == "2024-01-14"
        assert D(settled["dca_prediction"]["amount"]) == D(pending["buy_amount"])
        assert "amount" not in settled["pending"] and "dca_checked" not in settled["pending"]


class TestSettleBuyNavSelection:
    """三档选价复用 _resolve_settle_nav,口径与 sell 一致。"""

    def _item(self, code, buy_date, amount="1000.00"):
        return {"code": code, "name": f"基金{code}", "shares": D("0"), "cost": D("0"), "total_cost": D("0"),
                "pending_buys": [_pending_buy(buy_date, amount=amount, fee_rate="0")]}

    def test_same_day_uses_nav(self):
        engine = LiveMonitorEngine()
        act = _act("2024-01-11", base_date="2024-01-10", base_nav="2.0", nav="2.5")
        item = self._item("N1", "2024-01-11")
        msgs, _ = engine._settle_pending_buys([item], {"N1": {"actual": act}})
        assert len(msgs) == 1
        # nav_date == buy_date → 用 act.nav=2.5 → shares=1000/2.5=400
        assert item["history"][0]["nav"] == D("2.5000")
        assert item["shares"] == D("400.00")

    def test_adjacent_uses_base_nav(self):
        engine = LiveMonitorEngine()
        act = _act("2024-01-12", base_date="2024-01-11", base_nav="2.0", nav="2.5")
        item = self._item("N2", "2024-01-11")
        msgs, _ = engine._settle_pending_buys([item], {"N2": {"actual": act}})
        assert item["history"][0]["nav"] == D("2.0000")  # base_nav
        assert item["shares"] == D("500.00")

    def test_multiday_gap_without_exact_keeps_pending(self):
        engine = LiveMonitorEngine()
        act = _act("2024-01-15", base_date="2024-01-12", base_nav="2.0", nav="2.1")
        item = self._item("N3", "2024-01-10")
        msgs, _ = engine._settle_pending_buys([item], {"N3": {"actual": act}})
        assert msgs == []
        assert "history" not in item or item["history"] == []
        assert len(item["pending_buys"]) == 1  # 保留下轮重试

    def test_multiday_gap_with_exact_settles(self):
        engine = LiveMonitorEngine()
        act = _act("2024-01-15", base_date="2024-01-12", base_nav="2.0", nav="2.1")
        item = self._item("N4", "2024-01-10")
        exact = {("N4", "20240110"): D("1.9")}
        msgs, _ = engine._settle_pending_buys([item], {"N4": {"actual": act}}, exact_navs=exact)
        assert len(msgs) == 1
        assert item["history"][0]["nav"] == D("1.9000")  # 精确价非 base_nav
        # shares = 1000/1.9 → quantize 2 位
        assert item["shares"] == (D("1000.00") / D("1.9")).quantize(D("0.01"))

    def test_future_buy_date_not_settled(self):
        # buy_date == today(today_settle <= buy_date)→ 结算窗未到,保留
        engine = LiveMonitorEngine()
        today = str(today_bjt())  # 被测代码按北京日判定,不能用本机时区 date.today()
        act = _act(today)
        item = self._item("N5", today)
        msgs, _ = engine._settle_pending_buys([item], {"N5": {"actual": act}})
        assert msgs == []
        assert len(item["pending_buys"]) == 1


class TestSettleBuyDefense:
    """脏数据防御 + retry/归档,口径对齐 sell。"""

    def test_non_dict_archived(self):
        engine = LiveMonitorEngine()
        act = _act("2024-01-15", base_date="2024-01-14", base_nav="2.0")
        good = _pending_buy("2024-01-14", amount="1000.00", fee_rate="0")
        item = {"code": "D1", "name": "防御", "shares": D("0"), "cost": D("0"), "total_cost": D("0"),
                "pending_buys": ["脏字符串", good, None]}
        msgs, dirty = engine._settle_pending_buys([item], {"D1": {"actual": act}})
        assert dirty is True
        assert len(msgs) == 1
        archived = item.get("failed_pending_buys", [])
        assert len(archived) == 2
        assert sorted(a["original_type"] for a in archived) == ["NoneType", "str"]
        assert "pending_buys" not in item  # 好条目结清、坏条目已归档

    def test_strict_decimal_rejects_bad_amount(self):
        engine = LiveMonitorEngine()
        act = _act("2024-01-15", base_date="2024-01-14", base_nav="2.0")
        bad = _pending_buy("2024-01-14", amount="BAD", fee_rate="0")
        item = {"code": "D2", "name": "脏额", "shares": D("0"), "cost": D("0"), "total_cost": D("0"),
                "pending_buys": [bad]}
        msgs, dirty = engine._settle_pending_buys([item], {"D2": {"actual": act}})
        assert msgs == []
        assert dirty is True
        assert "history" not in item or item["history"] == []
        assert bad["retry_count"] == 1
        # R24-P1#2:金额改走 core 契约,锁行为契约而非异常类名
        assert "无法解析" in bad["last_error"]
        assert item["shares"] == D("0")  # 没动持仓

    def test_retry_count_corrupt_recovers(self):
        engine = LiveMonitorEngine()
        act = _act("2024-01-15", base_date="2024-01-14", base_nav="2.0")
        bad = _pending_buy("2024-01-14", amount="BAD", fee_rate="0", retry_count="bad")
        item = {"code": "D3", "name": "脏retry", "shares": D("0"), "cost": D("0"), "total_cost": D("0"),
                "pending_buys": [bad]}
        msgs, dirty = engine._settle_pending_buys([item], {"D3": {"actual": act}})
        assert bad["retry_count"] == 1  # "bad" 容错当 0
        assert item.get("pending_buys") == [bad]

    def test_archive_at_max_retry(self):
        engine = LiveMonitorEngine()
        act = _act("2024-01-15", base_date="2024-01-14", base_nav="2.0")
        bad = _pending_buy("2024-01-14", amount="BAD", fee_rate="0",
                           retry_count=PENDING_BUY_MAX_RETRY - 1)
        item = {"code": "D4", "name": "归档", "shares": D("0"), "cost": D("0"), "total_cost": D("0"),
                "pending_buys": [bad]}
        msgs, dirty = engine._settle_pending_buys([item], {"D4": {"actual": act}})
        assert msgs == []
        assert dirty is True
        assert "pending_buys" not in item or item["pending_buys"] == []
        assert len(item["failed_pending_buys"]) == 1
        assert item["failed_pending_buys"][0]["retry_count"] == PENDING_BUY_MAX_RETRY

    def test_zero_quantized_shares_rejected(self):
        # amount 极小 / nav 极大 → 量化份额为 0 → 进 except 重试,不写假 history
        engine = LiveMonitorEngine()
        act = _act("2024-01-15", base_date="2024-01-14", base_nav="100000")
        tiny = _pending_buy("2024-01-14", amount="0.01", fee_rate="0")
        item = {"code": "D5", "name": "微额", "shares": D("0"), "cost": D("0"), "total_cost": D("0"),
                "pending_buys": [tiny]}
        msgs, dirty = engine._settle_pending_buys([item], {"D5": {"actual": act}})
        assert msgs == []
        assert tiny["retry_count"] == 1
        assert item["shares"] == D("0")
        assert "history" not in item or item["history"] == []


class TestPrefetchScansBuys:
    """_prefetch_settle_navs 同时扫 pending_buys(buy_date 作结算日),与同日 sell 去重。"""

    def test_buy_gap_fetches_exact(self, monkeypatch):
        from core.data import FETCHER
        eng = LiveMonitorEngine()
        calls = []
        monkeypatch.setattr(FETCHER, "get_settle_nav",
                            lambda code, d: (calls.append((code, d)), (d, D("1.9")))[1])
        act = _act("2024-01-15", base_date="2024-01-12", base_nav="2.0", nav="2.1")
        item = {"code": "P1", "shares": D("0"), "cost": D("0"), "total_cost": D("0"),
                "pending_buys": [_pending_buy("2024-01-10")]}
        out = eng._prefetch_settle_navs([item], {"P1": {"actual": act}})
        assert out == {("P1", "20240110"): ("20240110", D("1.9"))}      # v1.14.3:值带上净值所属的日期
        assert calls == [("P1", "2024-01-10")]

    def test_buy_only_fund_not_skipped(self, monkeypatch):
        # 只有 pending_buys、无 pending_sells 的基金不能被早 continue 跳过
        from core.data import FETCHER
        eng = LiveMonitorEngine()
        monkeypatch.setattr(FETCHER, "get_settle_nav", lambda code, d: (d, D("1.9")))
        act = _act("2024-01-15", base_date="2024-01-12", base_nav="2.0", nav="2.1")
        item = {"code": "P2", "shares": D("0"), "cost": D("0"), "total_cost": D("0"),
                "pending_buys": [_pending_buy("2024-01-10")]}
        out = eng._prefetch_settle_navs([item], {"P2": {"actual": act}})
        assert ("P2", "20240110") in out

    def test_same_date_buy_sell_dedup_one_fetch(self, monkeypatch):
        from core.data import FETCHER
        eng = LiveMonitorEngine()
        calls = []
        monkeypatch.setattr(FETCHER, "get_settle_nav",
                            lambda code, d: (calls.append((code, d)), (d, D("1.9")))[1])
        act = _act("2024-01-15", base_date="2024-01-12", base_nav="2.0", nav="2.1")
        item = {"code": "P3", "shares": D("0"), "cost": D("0"), "total_cost": D("0"),
                "pending_sells": [{"sell_date": "2024-01-10", "sell_shares": "100",
                                   "old_cost": "1.5", "fee_rate": "0", "is_clear": False}],
                "pending_buys": [_pending_buy("2024-01-10")]}
        out = eng._prefetch_settle_navs([item], {"P3": {"actual": act}})
        # buy/sell 同日同基金 → 去重到一个 key、只取一次
        assert out == {("P3", "20240110"): ("20240110", D("1.9"))}
        assert calls == [("P3", "2024-01-10")]


class TestTrySettlePendingWiring:
    """_try_settle_pending 端到端:同时跑 sell + buy 结算,save + 同步回写。"""

    def test_buy_settles_end_to_end(self, monkeypatch):
        eng = LiveMonitorEngine()
        act = _act("2024-01-15", base_date="2024-01-14", base_nav="2.0000", nav="2.1000")
        disk = [{"code": "E1", "name": "端到端", "shares": D("0"), "cost": D("0"), "total_cost": D("0"),
                 "pending_buys": [_pending_buy("2024-01-14", amount="1000.00", fee_rate="0")]}]
        saved = {}
        store = FakeStore(disk)                                   # T57:结算读写走 store
        monkeypatch.setattr(store, "save_funds", lambda fl: saved.update(done=True))
        # caller 的 in-memory fund_list(同 code,会被同步回写 shares/cost)
        mem = [{"code": "E1", "name": "端到端", "shares": D("0"), "cost": D("0"), "total_cost": D("0"),
                "pending_buys": [_pending_buy("2024-01-14", amount="1000.00", fee_rate="0")]}]
        msgs = eng._try_settle_pending(mem, {"E1": {"actual": act}}, store=store)
        assert len(msgs) == 1
        assert saved.get("done") is True
        # 磁盘 fresh 落账
        assert disk[0]["shares"] == D("500.00")
        assert disk[0]["cost"] == D("2.0000")
        assert "pending_buys" not in disk[0]
        # 同步回写到 in-memory:shares/cost/history 一致、pending_buys 清掉
        assert mem[0]["shares"] == D("500.00")
        assert mem[0]["cost"] == D("2.0000")
        assert "pending_buys" not in mem[0]
        assert len(mem[0]["history"]) == 1

    def test_no_pending_short_circuits(self, monkeypatch):
        eng = LiveMonitorEngine()
        store = FakeStore()
        monkeypatch.setattr(store, "load_funds", lambda: pytest.fail("不该 load"))
        monkeypatch.setattr(store, "load_funds_table", lambda: pytest.fail("不该 load"))  # v1.12.19 锁内入口
        mem = [{"code": "E2", "name": "无pending", "shares": D("100"), "cost": D("1.0"),
                "total_cost": D("100")}]
        assert eng._try_settle_pending(mem, {}, store=store) == []
