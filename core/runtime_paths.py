"""只计算默认目录。离线分析工具可导入，不加载配置、不创建文件。"""
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parents[1] / "data"
