"""估值内核(valuation core)。

v1.0 重构 M1 起把"低误差估值"逻辑从 core/engine/monitor.py 抽到这里,形成不依赖持仓
(shares/cost)的纯估值核心;取数、结算与写缓存的编排仍在 monitor。架构边界见 docs/ARCHITECTURE.md。

主要子模块:
- models.py:估值契约 Candidate / ValuationResult
- constants.py:估值调参(误差/band/FX/置信度阈值)
- candidates.py / ensemble.py / evaluation.py:候选生成、误差驱动择源、误差与可信度评估
- 其余为影子锚、海外分场、证据账本等专项模块

依赖方向约束:本包只依赖 core.config / core.money / core.timeutil 等支撑层,
**绝不** import 持仓 / 结算 / web 任何符号。
"""
