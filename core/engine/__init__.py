"""core.engine 包入口：保留旧的 `from core.engine import X` 接口。

子模块：
- monitor.py：LiveMonitorEngine + 估值 / 结算
- gold.py：黄金板块行情（伦敦金 hf_XAU + 黄金 ETF sh518880）
"""
from core.engine.monitor import LiveMonitorEngine

__all__ = ["LiveMonitorEngine"]
