"""时区工具:统一用 BJT 计算"今天",避免跨 TZ 部署(海外 VPS / UTC 容器)
在 BJT 0-8 点错把昨天当今天,导致 sell_date 比对等业务时间点错位。

monitor / fund_ops / snapshot / 服务层都通过 today_bjt() 取日期,
不再用 date.today()(后者读 OS 本地 TZ)。
"""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, timedelta, timezone

BJT = timezone(timedelta(hours=8))

# v1.13.0(首页永不重建 阶段 A):本上下文内 `now_bjt()` / `today_bjt()` 的钉死时刻;None = 实时钟。
# 只由 `clock_override` 设置,给纯计算入口(`LiveMonitorEngine.estimate_rows`)注入「同一轮同一瞬间」用;
# 生产的完整周期不设置,行为与此前逐字相同。
_CLOCK_OVERRIDE: ContextVar = ContextVar("fc_clock_override", default=None)


def now_bjt() -> datetime:
    """北京时间(UTC+8)的当前 aware datetime。

    v1.9.15:给需要「同一请求同一钟快照」的 payload 使用，避免先取
    today_bjt() 再取另一个时刻作 as_of，恰跨零点时产生日期分裂。
    v1.13.0:处于 `clock_override` 上下文时返回被钉死的时刻(换算到 BJT)。
    """
    pinned = _CLOCK_OVERRIDE.get()
    if pinned is not None:
        return pinned.astimezone(BJT)
    return datetime.now(BJT)


@contextmanager
def clock_override(now):
    """把本上下文内的 `now_bjt()` / `today_bjt()` 钉在 `now`(aware datetime)。

    `now=None` 时什么都不做(直接 yield),调用方不必为「实时钟」写分支。只影响经本模块函数取钟的
    代码;直接调 `datetime.now()` 的地方不受影响(它们各自另有注入口,如 `market_times_from(now=)`)。
    ContextVar 语义:只对当前线程 / 任务可见,线程池 worker 拿不到,退出即还原。
    """
    if now is None:
        yield
        return
    if not isinstance(now, datetime) or now.tzinfo is None:
        raise ValueError("clock_override 需要 aware datetime")
    token = _CLOCK_OVERRIDE.set(now)
    try:
        yield
    finally:
        _CLOCK_OVERRIDE.reset(token)


def today_bjt() -> date:
    """北京时间(UTC+8)的当前日期。"""
    return now_bjt().date()


def parse_ymd(value):
    """磁盘上的日期串 → `date`;不是可解析的日期(含非 str)一律 `None`,永不抛。

    容忍两种历史格式:`YYYY-MM-DD`(v1.0 起写入的规范形态)与 `YYYYMMDD`(更早的遗留)。
    v1.9.23 codex R8-P1#2:此前 health 有一份、`fund_service` 改建仓日期直接拿**字符串**比 ——
    后者既会在 `date` 是 int 时 `TypeError: '>' not supported between 'str' and 'int'`
    把接口打 500,也会在两种格式混用时给出无意义的字典序结论
    (`"2026-01-06" < "20260101"`,因为 `'-' < '0'`)。日期口径收成这一份。
    """
    if not isinstance(value, str):
        return None
    s = value.strip()
    try:
        if len(s) == 10 and s[4] == "-" and s[7] == "-":
            return date.fromisoformat(s)
        if len(s) == 8 and s.isdigit():
            return date(int(s[:4]), int(s[4:6]), int(s[6:8]))
    except (ValueError, IndexError):
        return None
    return None


_YMD_SORT_UNPARSEABLE = (1, 0)


def ymd_sort_key(value):
    """任意日期值 → **可比较的排序键**,永不抛。

    ★ v1.9.23 codex R19-P1#3:`parse_ymd` 认两种格式(`YYYY-MM-DD` 与遗留
    `YYYYMMDD`),但多个消费方仍拿**原值**直接 sort / 取最小值。混格式时字典序
    与日历序相反(`'-'`(0x2D) < `'0'`(0x30),于是 `"2026-12-31" < "20260102"`
    为真,实测把 12-31 排到 01-02 前面),份额时间线因此按错误顺序生成;混入
    int 日期更是 `TypeError: '<' not supported between 'int' and 'str'`,把基金
    列表 / 持有期 / 历史抽屉 / 交易导出四条链一起打 500。

    合法日期按真实日历排序;不可解析的(缺失 / 非法 / 非 str)一律排在**最后**
    且彼此不再互相比较(全部映射到同一个常量键),既不抛也不会插到合法日期中间
    冒充某个时点。调用方若需要「有非法日期就整体不可信」,应另做守门 —— 本函数
    只保证排序本身不出错。
    """
    d = parse_ymd(value)
    return (0, d.toordinal()) if d is not None else _YMD_SORT_UNPARSEABLE


def ymd_sort_key_desc(value):
    """`ymd_sort_key` 的**降序**版:合法日期新→旧,不可解析仍沉底。

    ★ v1.9.23 codex R20-P1#3:`sort(key=ymd_sort_key, reverse=True)` 会把设计成
    「沉底」的非法日期一起翻到**最前**(reverse 翻的是整个序列)。降序场景必须用
    本函数 + 不带 reverse,让「合法日期倒序、非法仍在最后」同时成立。"""
    d = parse_ymd(value)
    return (0, -d.toordinal()) if d is not None else _YMD_SORT_UNPARSEABLE


def ymd_dash(value):
    """任意日期值 → 规范 `YYYY-MM-DD` 串;解析不出返回 None。

    消费方拿磁盘日期做 dict key / 与机器写入的 dash 日期比较前,先过这一层 ——
    排序键只救排序,**后续使用值**不归一化的话,legacy `20260101` 当 key 查不到
    dash 键、int 日期直接 unhashable/TypeError(R20-P1#3)。"""
    d = parse_ymd(value)
    return d.strftime("%Y-%m-%d") if d is not None else None
