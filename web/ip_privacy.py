"""客户端 IP 的对外投影(v1.9.40 UI-SEC)。

会话文件与 `.fc_audit.log` 里继续存**原始 IP** —— 本机 SSH 排障要靠它定位来源;
但浏览器侧只需要「大概哪来的」,不需要精确地址。所以两个只读接口
(`/api/auth/sessions`、`/api/audit/log`)统一在服务端出参处调用 `mask_ip`,
原始值不出进程。

投影口径 —— 纯机械的「保留网络前缀 + 打码主机位」,不按地址类别分支
(不给回环/内网起中文别名:安全中心里「本机」已是当前会话徽标的文案,
再拿它当 IP 值会两义):

- `None` / 非 str / 空白 → `None`(前端显示为空)
- IPv4 → 保留前两段(/16),后两段打码:`203.0.113.9` → `203.0.x.x`
- IPv4-mapped IPv6(`::ffff:192.0.2.1`)→ 归一成 IPv4 再投影
- IPv6 → 保留前三组(/48)加打码位:`2001:db8:85a3::1` → `2001:db8:85a3:x`
- 解析不了的输入(旧脏行 / unix socket / 带端口的历史值)→ `(未知)`,不回显原文
"""
import ipaddress

UNKNOWN_LABEL = "(未知)"


def mask_ip(value) -> str | None:
    """把客户端 IP 投影成可对外展示的粗粒度形式。见模块 docstring 的口径表。"""
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return UNKNOWN_LABEL
    if isinstance(addr, ipaddress.IPv6Address):
        mapped = addr.ipv4_mapped
        if mapped is not None:
            addr = mapped
    if isinstance(addr, ipaddress.IPv4Address):
        a, b, _c, _d = addr.exploded.split(".")
        return f"{a}.{b}.x.x"
    # IPv6:exploded 恒为 8 组定长 4 位十六进制,取前 3 组(/48)并去掉前导零
    groups = addr.exploded.split(":")[:3]
    return ":".join(g.lstrip("0") or "0" for g in groups) + ":x"
