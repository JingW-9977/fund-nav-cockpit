"""监控引擎边界场景的纯防御测试,不依赖 FETCHER 外部 API。

`_resolve_official_rate` 只有一条命中路径:境内基金的最新官净日不早于行情日(今天的净值已公布)。
(v1.16.0 之前另有两条依赖盘中估值 GSZ 的路径与「海外 GSZ 过期」判断,随 GSZ 清理删除,对应用例一并删掉。)
"""
from core.engine.monitor import LiveMonitorEngine


class TestResolveOfficialRate:
    def test_no_price_date_is_not_official(self):
        rate, src, pub_date = LiveMonitorEngine._resolve_official_rate(
            act={"rate": 1.0}, nav_date="20240115",
            is_overseas=False, max_price_date="",
        )
        assert rate == 0.0
        assert src == ""
        assert pub_date == ""

    def test_official_path_when_nav_aligned(self):
        # nav_date >= max_price_date,is_overseas=False → 官方分支,published_date == nav_date
        rate, src, pub_date = LiveMonitorEngine._resolve_official_rate(
            act={"rate": 0.8}, nav_date="20240115",
            is_overseas=False, max_price_date="20240115",
        )
        assert rate == 0.8
        assert src == "官方"
        assert pub_date == "20240115"

    def test_path_a_blocked_when_act_date_mismatches_nav_date(self):
        'v0.5.65 codex review #4:契约守门 — act.date 与 nav_date 不一致时。'
        # act 是昨日 NAV (20260511),nav_date 是今日 (20260512) → 不一致 → path A 应跳过。
        # is_overseas=False + max_price_date=20260512 满足其他条件 → 最终返非官方 ("", 0.0, "")。
        rate, src, pub_date = LiveMonitorEngine._resolve_official_rate(
            act={"rate": 0.8, "date": "20260511"}, nav_date="20260512",
            is_overseas=False, max_price_date="20260512",
        )
        assert src != "官方", "act.date != nav_date 时不能返回官方分支"
        assert rate == 0.0
        assert pub_date == ""

    def test_overseas_fund_is_never_official_here(self):
        """海外基金的官净不在这里判为「今日官方」(展示走海外回显状态机)。"""
        rate, src, pub_date = LiveMonitorEngine._resolve_official_rate(
            act={"rate": 0.8, "date": "20260512"}, nav_date="20260512",
            is_overseas=True, max_price_date="20260512",
        )
        assert (rate, src, pub_date) == (0.0, "", "")

    def test_nav_older_than_price_date_is_not_official(self):
        rate, src, pub_date = LiveMonitorEngine._resolve_official_rate(
            act={"rate": 0.8, "date": "20260511"}, nav_date="20260511",
            is_overseas=False, max_price_date="20260512",
        )
        assert (rate, src, pub_date) == (0.0, "", "")

    def test_path_a_works_when_act_date_missing(self):
        """v0.5.65 codex review #4 守门后兼容:act.date 缺失时 fallback act_date = nav_date,
        保留向后兼容(老 act 字段缺失的路径,直接信 nav_date 是 published 日期)。
        """
        rate, src, pub_date = LiveMonitorEngine._resolve_official_rate(
            act={"rate": 0.8},  # 无 "date" 字段
            nav_date="20260512",
            is_overseas=False, max_price_date="20260512",
        )
        assert src == "官方", "act.date 缺失时应 fallback,不破坏老兼容路径"
        assert rate == 0.8
        assert pub_date == "20260512"
