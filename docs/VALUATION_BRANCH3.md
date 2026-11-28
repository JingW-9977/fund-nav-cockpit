# 候选评分与展示

预测、配对、评估和页面展示分别记录。解读页面时需要核对基金、目标净值日期、候选版本与当时可用的模型参数。

core/valuation/champion.py 负责候选比较；champion_state.py 保存状态，champion_display.py 与 display_switch.py 处理展示接入。
