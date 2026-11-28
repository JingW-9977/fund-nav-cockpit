"""中国政府节假日覆盖层(Plan B,纯数据:无网络、无配置、无 IO)。

chinese_calendar 上游按年发版补次年节假日;国务院办公厅次年节假日通知已在 gov.cn 发布、上游却迟迟
未发版时,在这里录入次年安排,让 ``core.trading_calendar.is_trading_day`` 在上游抛
NotImplementedError 的年份继续可判。上游一旦覆盖某年就以上游为准,覆盖层该年条目随即失效
(``tests/test_cn_calendar_overlay.py`` 逐日核对两者一致后删除条目)。流程见 docs/DEPLOY.md §9.1。

``OVERLAY_YEARS`` 每年一条::

    2027: {
        "source": "https://www.gov.cn/zhengce/...",  # 国务院办公厅通知原文 URL(仅认 www.gov.cn / gov.cn)
        "published": "2026-11-04",                   # 通知落款日(上一年或当年)
        "complete": True,                            # 整年逐日录入完毕
        "days": {                                    # holiday-cn 口径:日期 -> isOffDay
            "2027-01-01": True,                      # 放假(落在周一~周五即休市)
            "2027-02-20": False,                     # 调休补班(周末补班,交易所仍休市)
            ...
        },
    },

只认 ``is_trading_day`` 的校验通过且与上游覆盖年份**逐年连续**(上游到 N,则从 N+1 起)的条目;
缺年、不合法或不连续一律当作未覆盖,照旧抛 NotImplementedError(fail-closed),
``calendar_coverage()['overlay_invalid']`` 列出原因,verify_all / refresh_calendar --check 据此 FAIL。
覆盖层中未列出的周一~周五按开市处理,所以 ``days`` 必须与 gov.cn 通知逐日一致:录入时以本机下载的
holiday-cn 年度 JSON 为准存入 ``tests/fixtures/holiday_cn/<年>.json``,测试断言两者逐日相等;
SZSE 公布次年月表后再跑 ``scripts/calendar_audit.py --cn <年>`` 核对交易所口径。
"""
from __future__ import annotations


OVERLAY_YEARS: dict[int, dict] = {}
