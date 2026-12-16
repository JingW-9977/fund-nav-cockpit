"""V5.23 H1/H2 专项回归:多 pending_sells + is_clear 顺序 + _today_sell_pnl_adj 量纲。

锁住三条不变量:
- H2: 同一只基金多条 pending_sells,中途任一条 is_clear 不应让后续条目读到错误的
  item['cost'] = 0(每条结算用自己存的 old_cost,清零必须等循环结束)。
- H1: _today_sell_pnl_adj 的 history 分支与 pending 分支 add_est 量纲一致(都是
  份额×净值×est_rate/100),不能一边率值一边绝对差。
- 异常隔离:某条 pending 数据坏掉时整条保留,不影响其他条结算(原 per-item try/except 行为)。
"""
from datetime import date
from decimal import Decimal

from core.engine.monitor import LiveMonitorEngine
from core.money import D
from core.timeutil import today_bjt


def _make_act(today_str, base_nav="1.0000", nav="1.0500"):
    """构造 cache[code]['actual']:date 用 YYYY-MM-DD 与 history sell_date 对齐。"""
    return {"date": today_str, "base_nav": D(base_nav), "nav": D(nav), "rate": 5.0}


class TestSettlePendingSellsClearOrder:
    """H2: 多条 pending_sells,is_clear 不能在循环内立刻清零。"""

    def test_multi_pending_with_is_clear_uses_each_old_cost(self):
        """两条 pending 结算:第一条 is_clear=True,第二条普通。
        两条都必须用各自存的 old_cost 算 PNL,不能因 cost 中途被清零而读到 0。
        """
        engine = LiveMonitorEngine()
        # nav_date 必须 > 任意 sell_date,才能让 sell_nav 走 base_nav 分支(已落账价格)
        # sell_date 用 20240110/20240111,nav_date 用 20240115
        act = {"date": "2024-01-15", "base_nav": D("2.0000"), "nav": D("2.1000"), "rate": 5.0}
        item = {
            "code": "000001",
            "name": "测试基金",
            "cost": D("1.5000"),  # 此值不应被结算时读取(每条 ps 用自己的 old_cost)
            # v1.6.51:全清挂 pending 后 shares 即被 sell_fund 清零;结算时 shares≈0 → 抹 cost 成立。
            "shares": D("0"),
            "pending_sells": [
                # 第一条:清仓
                {"sell_date": "2024-01-10", "sell_shares": "30", "old_cost": "1.4000",
                 "fee_rate": "0.005", "is_clear": True},
                # 第二条:普通,old_cost 与第一条不同
                {"sell_date": "2024-01-11", "sell_shares": "20", "old_cost": "1.6000",
                 "fee_rate": "0.005", "is_clear": False},
            ],
        }
        cache = {"000001": {"actual": act}}

        # 因为 today 不能等于 sell_date(line 183 的 today_settle <= sell_date 会跳过),
        # 这里只能信赖 today != sell_date(实测时今天>2024年才有意义,2026 是真的)
        assert str(date.today()) > "2024-01-11", "测试假设今天日期 > 2024-01-11"

        # v0.5.53 hotfix:返回 (settled_msgs, dirty);两条都结算成功 → dirty=True
        # v1.6.16:多日 gap → 显式给出锁外预取的精确 sell_date 净值(=旧 base_nav 2.0,断言不变)
        exact = {("000001", "20240110"): D("2.0000"), ("000001", "20240111"): D("2.0000")}
        settled_msgs, dirty = engine._settle_pending_sells([item], cache, exact_navs=exact)
        assert len(settled_msgs) == 2
        assert dirty is True

        # 不变量 1: 两条都进 history
        assert "history" in item
        assert len(item["history"]) == 2

        # 不变量 2: 每条 PNL 用各自 old_cost (sell_nav = base_nav = 2.0)
        # 第一条:30 * 2.0 * (1 - 0.005) - 30 * 1.4 = 59.7 - 42.0 = 17.70
        # 第二条:20 * 2.0 * (1 - 0.005) - 20 * 1.6 = 39.8 - 32.0 = 7.80
        pnls = sorted(float(h["pnl"]) for h in item["history"])
        assert pnls[0] == 7.80, f"普通卖出 PNL 应是 7.80(用 old_cost=1.6),实得 {pnls[0]}"
        assert pnls[1] == 17.70, f"清仓 PNL 应是 17.70(用 old_cost=1.4),实得 {pnls[1]}"

        # 不变量 3: 循环结束后 cost 才清零(any_clear 标志位)
        assert item["cost"] == Decimal("0")

        # 不变量 4: pending_sells 清空(两条都结算了)
        assert "pending_sells" not in item

    def test_multi_pending_no_clear_keeps_cost(self):
        """两条 pending 都是普通(非 clear)结算,item['cost'] 不应被清零。"""
        engine = LiveMonitorEngine()
        act = {"date": "2024-01-15", "base_nav": D("2.0000"), "nav": D("2.1000"), "rate": 5.0}
        item = {
            "code": "000002", "name": "测试基金2",
            "cost": D("1.5000"),
            "shares": D("100"),
            "pending_sells": [
                {"sell_date": "2024-01-10", "sell_shares": "10", "old_cost": "1.4000",
                 "fee_rate": "0", "is_clear": False},
                {"sell_date": "2024-01-11", "sell_shares": "20", "old_cost": "1.6000",
                 "fee_rate": "0", "is_clear": False},
            ],
        }
        cache = {"000002": {"actual": act}}
        exact = {("000002", "20240110"): D("2.0000"), ("000002", "20240111"): D("2.0000")}
        settled_msgs, dirty = engine._settle_pending_sells([item], cache, exact_navs=exact)
        assert len(settled_msgs) == 2
        assert dirty is True
        # 没有 is_clear=True,cost 必须保持原值
        assert item["cost"] == D("1.5000")
        assert len(item["history"]) == 2

    def test_clear_then_rebuy_does_not_wipe_cost(self):
        """v1.6.51 治本不变量:全清挂 pending 后、结算前用户**又加仓**(shares>0),
        T+1 结算 is_clear=True 条目时**绝不能**把新加仓的 cost 抹成 0。

        这正是 v1.6.35 用三层守门拦死「全清 + 留空净值」的故障链;治本后由结算时
        的 shares≈0 守卫拦住:shares>0 → 期间已加仓 → 保留新仓均价。
        """
        engine = LiveMonitorEngine()
        act = {"date": "2024-01-15", "base_nav": D("2.0000"), "nav": D("2.1000"), "rate": 5.0}
        item = {
            "code": "000009", "name": "清仓后加仓基金",
            # 全清挂 pending 时 sell_fund 把 shares 清零;随后 buy_fund 加仓 → shares=50、
            # cost=2.0(新仓均价,old_shares=0 不参与加权)。结算时 shares>0,cost 必须保留。
            "cost": D("2.0000"), "shares": D("50"),
            "pending_sells": [
                {"sell_date": "2024-01-10", "sell_shares": "100", "old_cost": "1.4000",
                 "fee_rate": "0", "is_clear": True},
            ],
        }
        cache = {"000009": {"actual": act}}
        exact = {("000009", "20240110"): D("2.0000")}
        settled_msgs, dirty = engine._settle_pending_sells([item], cache, exact_navs=exact)
        assert len(settled_msgs) == 1
        assert dirty is True
        # 关键不变量:新加仓 cost 不被抹零
        assert item["cost"] == D("2.0000"), f"全清后加仓的 cost 被误抹:{item['cost']}"
        assert item["shares"] == D("50")
        assert "pending_sells" not in item

    def test_partial_failure_isolates_per_item(self):
        """中间一条 pending 数据坏掉(缺 sell_date 字段触发 KeyError),其他条仍应正常结算,
        坏的那条保留在 pending_sells 等下次重试。

        注意:不能用 'BAD' 字符串当 sell_shares,因为 D('BAD') 走 money.py 的 0 兜底
        不会触发异常分支;必须制造硬性错误(KeyError / TypeError)才能进 except。
        """
        engine = LiveMonitorEngine()
        act = {"date": "2024-01-15", "base_nav": D("2.0000"), "nav": D("2.1000"), "rate": 5.0}
        bad_ps = {"sell_shares": "20", "old_cost": "1.6000", "fee_rate": "0", "is_clear": False}  # 缺 sell_date
        item = {
            "code": "000003", "name": "坏数据基金",
            "cost": D("1.5000"),
            # v1.6.51:第 3 条 is_clear=True 触发抹 cost,前提是结算时 shares≈0(无后续加仓)
            "shares": D("0"),
            "pending_sells": [
                {"sell_date": "2024-01-10", "sell_shares": "10", "old_cost": "1.4000",
                 "fee_rate": "0", "is_clear": False},
                bad_ps,
                {"sell_date": "2024-01-12", "sell_shares": "5", "old_cost": "1.5000",
                 "fee_rate": "0", "is_clear": True},
            ],
        }
        cache = {"000003": {"actual": act}}
        exact = {("000003", "20240110"): D("2.0000"), ("000003", "20240112"): D("2.0000")}
        settled_msgs, dirty = engine._settle_pending_sells([item], cache, exact_navs=exact)

        # 第 1、3 条结算(history 2 条),第 2 条保留
        assert len(item["history"]) == 2
        assert item.get("pending_sells") == [bad_ps]
        # 第 3 条 is_clear=True,触发 cost 清零
        assert item["cost"] == Decimal("0")
        # v0.5.53 hotfix:settled 成功 + bad_ps retry_count 递增 → dirty=True
        assert len(settled_msgs) == 2
        assert dirty is True
        # bad_ps 异常分支应注入 retry_count + last_error,且 < MAX_RETRY 时留在 pending_sells
        assert bad_ps.get("retry_count") == 1
        assert "last_error" in bad_ps

    def test_retry_count_archives_to_failed_pending(self):
        """retry_count 累积到 PENDING_SELL_MAX_RETRY 时,坏条目应被搬到 failed_pending,
        从 pending_sells 移除,停止下次重试。dirty=True 保证 _try_settle_pending 会 save。

        v0.5.53 hotfix 锁住的不变量:retry_count 必须随 dirty 持久化,否则 MAX_RETRY 永远不触发。
        """
        from core.engine.monitor import PENDING_SELL_MAX_RETRY

        engine = LiveMonitorEngine()
        act = {"date": "2024-01-15", "base_nav": D("2.0000"), "nav": D("2.1000"), "rate": 5.0}
        # 缺 sell_date → KeyError 进 except 分支;预置 retry_count = MAX_RETRY-1,
        # 这次跑完 retry_count=MAX_RETRY 应触发归档
        bad_ps = {
            "sell_shares": "20", "old_cost": "1.6000", "fee_rate": "0",
            "retry_count": PENDING_SELL_MAX_RETRY - 1,
        }
        item = {
            "code": "000004", "name": "归档基金",
            "cost": D("1.5000"), "shares": D("100"),
            "pending_sells": [bad_ps],
        }
        cache = {"000004": {"actual": act}}
        settled_msgs, dirty = engine._settle_pending_sells([item], cache)

        # settled 失败但归档发生 → 必须 dirty 让调用方 save
        assert settled_msgs == []
        assert dirty is True
        # bad_ps 应从 pending_sells 移除(不再无限重试)
        assert "pending_sells" not in item or item["pending_sells"] == []
        # 应入 failed_pending,retry_count 递增到 MAX_RETRY
        assert "failed_pending" in item
        assert len(item["failed_pending"]) == 1
        assert item["failed_pending"][0]["retry_count"] == PENDING_SELL_MAX_RETRY
        assert "last_error" in item["failed_pending"][0]


class TestSettleNavSelection:
    """v1.6.16(deep-audit):pending 卖出按 sell_date 精确取价,多日 gap 不再盲取 base_nav。"""

    def _item(self, code, sell_date, shares="100", old_cost="1.5", is_clear=False):
        return {
            "code": code, "name": f"基金{code}", "cost": D(old_cost), "shares": D(shares),
            "pending_sells": [{"sell_date": sell_date, "sell_shares": shares,
                               "old_cost": old_cost, "fee_rate": "0", "is_clear": is_clear}],
        }

    def test_same_day_uses_nav(self):
        # nav_date == sell_date → 用 act["nav"](sell_date 当日净值)
        engine = LiveMonitorEngine()
        act = {"date": "2024-01-11", "base_date": "2024-01-10", "base_nav": D("2.0"), "nav": D("2.1"), "rate": 5.0}
        item = self._item("S1", "2024-01-11")
        settled_msgs, dirty = engine._settle_pending_sells([item], {"S1": {"actual": act}})
        assert len(settled_msgs) == 1
        assert item["history"][0]["nav"] == D("2.1000")  # = act.nav
        assert item["history"][0]["pnl"] == D("60.00")    # 100*2.1 - 100*1.5

    def test_adjacent_publish_day_uses_base_nav(self):
        # nav_date 是 sell_date 紧邻下一发布日(base_date == sell_date)→ 用 base_nav,无需精确预取
        engine = LiveMonitorEngine()
        act = {"date": "2024-01-12", "base_date": "2024-01-11", "base_nav": D("2.0"), "nav": D("2.1"), "rate": 5.0}
        item = self._item("S2", "2024-01-11")
        settled_msgs, dirty = engine._settle_pending_sells([item], {"S2": {"actual": act}})
        assert len(settled_msgs) == 1
        assert item["history"][0]["nav"] == D("2.0000")  # = act.base_nav(已验证 == sell_date 净值)
        assert item["history"][0]["pnl"] == D("50.00")    # 100*2.0 - 100*1.5

    def test_multiday_gap_without_exact_keeps_pending(self):
        # 多日 gap(base_date != sell_date 且 nav_date != sell_date)且未提供精确净值 →
        # **不结算**,保留 pending 下轮重试,绝不按错误的 base_nav 落账(本次修复的核心不变量)。
        engine = LiveMonitorEngine()
        act = {"date": "2024-01-15", "base_date": "2024-01-12", "base_nav": D("2.0"), "nav": D("2.1"), "rate": 5.0}
        item = self._item("S3", "2024-01-10")
        settled_msgs, dirty = engine._settle_pending_sells([item], {"S3": {"actual": act}})
        assert settled_msgs == []
        assert "history" not in item or item["history"] == []
        # pending 仍在,等下轮(预取到精确净值后)再结算
        assert len(item["pending_sells"]) == 1
        assert item["pending_sells"][0]["sell_date"] == "2024-01-10"

    def test_multiday_gap_with_exact_settles_at_exact_not_base(self):
        # 多日 gap 提供精确 sell_date 净值 → 按精确值结算(1.9),而非旧实现误用的 base_nav(2.0)
        engine = LiveMonitorEngine()
        act = {"date": "2024-01-15", "base_date": "2024-01-12", "base_nav": D("2.0"), "nav": D("2.1"), "rate": 5.0}
        item = self._item("S4", "2024-01-10")
        exact = {("S4", "20240110"): D("1.9")}
        settled_msgs, dirty = engine._settle_pending_sells([item], {"S4": {"actual": act}}, exact_navs=exact)
        assert len(settled_msgs) == 1
        assert item["history"][0]["nav"] == D("1.9000")  # 精确 sell_date 净值,非 base_nav 2.0
        assert item["history"][0]["pnl"] == D("40.00")    # 100*1.9 - 100*1.5

    def test_legacy_act_without_base_date_gap_keeps_pending(self):
        # 向后兼容:老缓存 act 无 base_date 字段 → base_date 视作 ""(不匹配)→ gap → 无精确则保留。
        # (真实流程下 _prefetch_settle_navs 会先按 sell_date 取到精确净值再传入,故能正确结算)
        engine = LiveMonitorEngine()
        act = {"date": "2024-01-15", "base_nav": D("2.0"), "nav": D("2.1"), "rate": 5.0}  # 无 base_date
        item = self._item("S5", "2024-01-10")
        settled_msgs, dirty = engine._settle_pending_sells([item], {"S5": {"actual": act}})
        assert settled_msgs == []
        assert len(item["pending_sells"]) == 1


class TestPrefetchSettleNavs:
    """v1.6.16 review:_prefetch_settle_navs 仅对多日 gap 取精确净值、用 ISO sell_date 调用、返回 dwjz。"""

    def _item(self, code, sell_date):
        return {"code": code, "pending_sells": [
            {"sell_date": sell_date, "sell_shares": "100", "old_cost": "1.5", "fee_rate": "0", "is_clear": False}]}

    def test_gap_fetches_exact_nav(self, monkeypatch):
        from core.data import FETCHER
        eng = LiveMonitorEngine()
        calls = []
        monkeypatch.setattr(FETCHER, "get_settle_nav",
                            lambda code, d: (calls.append((code, d)), (d, D("1.9")))[1])
        # 多日 gap:nav_date 20240115、base_date 20240112、sell_date 20240110
        act = {"date": "2024-01-15", "base_date": "2024-01-12", "base_nav": D("2.0"), "nav": D("2.1")}
        out = eng._prefetch_settle_navs([self._item("G1", "2024-01-10")], {"G1": {"actual": act}})
        assert out == {("G1", "20240110"): ("20240110", D("1.9"))}   # v1.14.3:(净值日, dwjz)
        assert calls == [("G1", "2024-01-10")]          # 用原始 ISO sell_date 调用

    def test_adjacent_and_sameday_skip_fetch(self, monkeypatch):
        from core.data import FETCHER
        eng = LiveMonitorEngine()
        calls = []
        monkeypatch.setattr(FETCHER, "get_settle_nav",
                            lambda code, d: (calls.append((code, d)), (d, D("2")))[1])
        # 紧邻下一发布日(base_date==sell_date)+ 同日(nav_date==sell_date)都不取价
        adj = {"date": "2024-01-12", "base_date": "2024-01-11", "base_nav": D("2.0"), "nav": D("2.1")}
        same = {"date": "2024-01-11", "base_date": "2024-01-10", "base_nav": D("2.0"), "nav": D("2.1")}
        out = eng._prefetch_settle_navs(
            [self._item("A", "2024-01-11"), self._item("S", "2024-01-11")],
            {"A": {"actual": adj}, "S": {"actual": same}},
        )
        assert out == {}
        assert calls == []   # 常见路径零网络


class TestPendingSellsDefense:
    """v0.5.54:回归 codex 三项警告对应的不变量。
    合上 v0.5.53 引入但有缺陷的防御层 —— 让 retry/归档对脏数据真正生效。
    """

    def test_non_dict_pending_directly_archived(self):
        """pending_sells 含非 dict 条目(如字符串/None)时,原版会在 except 里再抛
        TypeError 把整轮结算搞崩。v0.5.54 前置 isinstance 检查,直接归档保留 raw。
        """
        engine = LiveMonitorEngine()
        act = {"date": "2024-01-15", "base_nav": D("2.0"), "nav": D("2.1"), "rate": 5.0}
        good_ps = {"sell_date": "2024-01-10", "sell_shares": "10", "old_cost": "1.4",
                   "fee_rate": "0", "is_clear": False}
        item = {
            "code": "C1", "name": "防御基金1", "cost": D("1.5"), "shares": D("100"),
            "pending_sells": ["不是dict的字符串", good_ps, None],
        }
        cache = {"C1": {"actual": act}}
        exact = {("C1", "20240110"): D("2.0")}
        settled_msgs, dirty = engine._settle_pending_sells([item], cache, exact_navs=exact)

        assert dirty is True
        # 好条目结算成功
        assert len(settled_msgs) == 1
        assert len(item.get("history", [])) == 1
        # 两个坏条目入 failed_pending,带 original_type
        archived = item.get("failed_pending", [])
        assert len(archived) == 2
        types = sorted(a["original_type"] for a in archived)
        assert types == ["NoneType", "str"]
        # 坏条目不会回到 pending_sells 重试
        assert "pending_sells" not in item

    def test_retry_count_corrupt_value_recovers(self):
        """retry_count 在磁盘上若是 "bad" / None / "3.0",原版 int(...) 会再抛
        TypeError/ValueError,把整轮结算搞崩。v0.5.54 容错读取退回 0。
        """
        engine = LiveMonitorEngine()
        act = {"date": "2024-01-15", "base_nav": D("2.0"), "nav": D("2.1"), "rate": 5.0}
        # 缺 sell_date 触发 KeyError → 进 except;retry_count 是非法字符串
        bad_ps = {"sell_shares": "10", "old_cost": "1.4", "retry_count": "bad"}
        item = {
            "code": "C2", "name": "容错基金", "cost": D("1.5"), "shares": D("100"),
            "pending_sells": [bad_ps],
        }
        cache = {"C2": {"actual": act}}
        settled_msgs, dirty = engine._settle_pending_sells([item], cache)

        assert settled_msgs == []
        assert dirty is True
        # "bad" 当 0 处理,这次跑完应是 1(< MAX_RETRY,留在 pending_sells)
        assert bad_ps["retry_count"] == 1
        assert "last_error" in bad_ps
        assert item.get("pending_sells") == [bad_ps]
        # 没归档(还没到 MAX)
        assert "failed_pending" not in item

    def test_strict_decimal_rejects_bad_sell_shares(self):
        """sell_shares="BAD" 在原版会被 D() 静默兜底成 0,生成份额=0 的 history
        并把 pending 移除(假装结算成功)。v0.5.54 严格解析让其进 except 走重试。
        """
        engine = LiveMonitorEngine()
        act = {"date": "2024-01-15", "base_nav": D("2.0"), "nav": D("2.1"), "rate": 5.0}
        bad_ps = {"sell_date": "2024-01-10", "sell_shares": "BAD", "old_cost": "1.4",
                  "fee_rate": "0", "is_clear": False}
        item = {
            "code": "C3", "name": "脏份额基金", "cost": D("1.5"), "shares": D("100"),
            "pending_sells": [bad_ps],
        }
        cache = {"C3": {"actual": act}}
        # 提供精确净值让其越过 nav 解析、进到 sell_shares 严格解析(本测试要验的脏份额路径)
        exact = {("C3", "20240110"): D("2.0")}
        settled_msgs, dirty = engine._settle_pending_sells([item], cache, exact_navs=exact)

        assert settled_msgs == []
        assert dirty is True
        # 没生成假的 history 条目
        assert "history" not in item or item["history"] == []
        # 进重试路径
        assert bad_ps["retry_count"] == 1
        # R24-P1#2:金额改走 core 契约(_contract → ValueError: … 无法解析),
        # 锁行为契约(不结算+retry)而非异常类名
        assert "无法解析" in bad_ps["last_error"]
        assert item["pending_sells"] == [bad_ps]

    def test_strict_decimal_rejects_empty_old_cost(self):
        """old_cost="" / None 同样不能被 D() 吞成 0,否则 PnL 算成全额(sell_amount-0=正盈利),
        给用户假的"清仓白赚"history,掩盖数据问题。
        """
        engine = LiveMonitorEngine()
        act = {"date": "2024-01-15", "base_nav": D("2.0"), "nav": D("2.1"), "rate": 5.0}
        bad_ps = {"sell_date": "2024-01-10", "sell_shares": "10", "old_cost": "",
                  "fee_rate": "0", "is_clear": False}
        item = {
            "code": "C4", "name": "空成本基金", "cost": D("1.5"), "shares": D("100"),
            "pending_sells": [bad_ps],
        }
        cache = {"C4": {"actual": act}}
        exact = {("C4", "20240110"): D("2.0")}
        settled_msgs, dirty = engine._settle_pending_sells([item], cache, exact_navs=exact)

        assert settled_msgs == []
        assert dirty is True
        assert "history" not in item or item["history"] == []
        assert bad_ps["retry_count"] == 1
        # R24-P1#2:金额改走 core 契约(_contract → ValueError: … 无法解析),
        # 锁行为契约(不结算+retry)而非异常类名
        assert "无法解析" in bad_ps["last_error"]


class TestTodaySellPnlAdjUnits:
    """H1: history 分支与 pending 分支的 add_est 量纲一致(都用率值法)。"""

    def test_history_and_pending_use_same_est_formula(self):
        """同样的份额、同样的有效净值,history sell 与 pending sell 应贡献相同 add_est。
        这是 H1 修复后的核心不变量:不能一边 sh*(nv-base_nav)、一边 sh*nv*est/100。
        """
        today = str(today_bjt())  # 被测代码按北京日判定,不能用本机时区 date.today()
        act = {"base_nav": "1.0000", "nav": "1.0200", "rate": 2.0}
        est_rate = 2.0  # 估算涨幅 2%

        # 场景 A: 一条 history sell,nv=1.0200(=今日 nav)
        item_a = {
            "history": [{"type": "sell", "date": today, "shares": "100", "nav": "1.0200"}],
        }
        # 场景 B: 一条 pending sell,sell_shares=100(用今日 nav=1.0200 估算)
        item_b = {
            "pending_sells": [{"sell_date": today, "sell_shares": "100"}],
        }

        actual_a, est_a = LiveMonitorEngine._today_sell_pnl_adj(item_a, act, est_rate)
        actual_b, est_b = LiveMonitorEngine._today_sell_pnl_adj(item_b, act, est_rate)

        # 两边 actual 应该相等(都是 100 * (1.02 - 1.00) = 2.00)
        assert actual_a == actual_b == D("2.00")
        # 两边 est 应该相等(都是 100 * 1.02 * 2.0 / 100 = 2.04)
        # H1 bug 时:history 会拿 100*(1.02-1.00)=2.00,pending 拿 2.04,两边不等
        assert est_a == est_b == D("2.04")

    def test_est_uses_rate_not_absolute_diff(self):
        """硬卡 add_est 公式:必须是 sh * nv * est_rate / 100,不是 sh * (nv - base_nav)。"""
        today = str(today_bjt())  # 被测代码按北京日判定,不能用本机时区 date.today()
        act = {"base_nav": "1.0000", "nav": "1.0500", "rate": 5.0}
        est_rate = 3.0  # 注意 est_rate(3%) 故意 != actual rate(5%),让两个公式产生不同值

        item = {
            "history": [{"type": "sell", "date": today, "shares": "100", "nav": "1.0500"}],
        }
        _actual, est = LiveMonitorEngine._today_sell_pnl_adj(item, act, est_rate)
        # 正确(率值法):100 * 1.05 * 3.0 / 100 = 3.15
        # 错误(绝对差):100 * (1.05 - 1.00) = 5.00
        assert est == D("3.15"), (
            "add_est 必须用率值法 sh*nv*est_rate/100=3.15,"
            "若实得 5.00 说明退回到 sh*(nv-base_nav) 绝对差(H1 bug)"
        )

    def test_skips_history_other_dates(self):
        """非今天的 history sell 不参与计算。"""
        today = str(today_bjt())  # 被测代码按北京日判定,不能用本机时区 date.today()
        act = {"base_nav": "1.0000", "nav": "1.0200", "rate": 2.0}
        item = {
            "history": [
                {"type": "sell", "date": "2020-01-01", "shares": "100", "nav": "1.0200"},
                {"type": "buy", "date": today, "shares": "100", "nav": "1.0200"},  # buy 不算
            ],
        }
        actual, est = LiveMonitorEngine._today_sell_pnl_adj(item, act, 2.0)
        assert actual == D("0")
        assert est == D("0")

    def test_skips_non_dict_pending(self):
        """v1.6.63 自审扫同类(同 get_fund_history_payload 的 problem4):pending_sells 混入
        非 dict 脏条目不应 AttributeError 打挂,只计合法 dict 条目。"""
        today = str(today_bjt())  # 被测代码按北京日判定,不能用本机时区 date.today()
        act = {"base_nav": "1.0000", "nav": "1.1000", "rate": 2.0, "nav_event": False}
        item = {
            "history": [],
            "pending_sells": ["garbage", None, 42, {"sell_date": today, "sell_shares": "50"}],
        }
        actual, est = LiveMonitorEngine._today_sell_pnl_adj(item, act, 2.0)  # 不抛
        # 只有合法 dict 条目计入:actual = 50 ×(1.10 − 1.00),est = 50 × 1.10 × 2.0 / 100
        assert actual == D("50") * (D("1.1000") - D("1.0000"))
        assert est == D("50") * D("1.1000") * D("2.0") / D("100")


def test_sell_distribution_uses_same_delta_for_history_and_legacy_pending():
    day = str(today_bjt())
    act = {"date": day, "nav": "0.95", "base_nav": "1", "nav_event": True, "rate": "0"}
    pending = {"sell_date": day, "sell_shares": "100"}
    item = {"history": [{"date": day, "type": "sell", "nav": "0.96", "shares": "100"}],
            "pending_sell": pending}
    assert LiveMonitorEngine._today_sell_pnl_adj(item, act, 0)[0] == D("1")
    act["nav_event"] = False
    assert LiveMonitorEngine._today_sell_pnl_adj(item, act, 0)[0] == D("-9")
