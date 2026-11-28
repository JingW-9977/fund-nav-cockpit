"""docs/API.md 必须覆盖 web/routes 中每一条现存路由(2026-09 总分支 ①:曾缺 12 个端点仍被标为现行契约)。"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_ROUTE_RE = re.compile(r'@(?:router|spa_router)\.(get|post|put|delete|patch)\("([^"]+)"')


def _routes():
    for path in sorted((ROOT / "web" / "routes").glob("*.py")):
        for method, route in _ROUTE_RE.findall(path.read_text(encoding="utf-8")):
            yield method.upper(), route


def test_every_route_is_documented_with_its_method():
    doc = (ROOT / "docs" / "API.md").read_text(encoding="utf-8")
    missing = []
    for method, route in _routes():
        pattern = re.escape(f"{method} {route}")
        pattern = re.sub(r"\\\{[^}]*\\\}", r"\\{[^}]*\\}", pattern)  # {code} 与 {path:path} 等参数名不强求一致
        if not re.search(pattern, doc):
            missing.append(f"{method} {route}")
    assert not missing, "docs/API.md 缺少这些路由: " + ", ".join(missing)
