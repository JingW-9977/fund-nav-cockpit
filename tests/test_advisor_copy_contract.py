"""只检查顾问功能的运行时文案与配置，避免把全站通用提示当成交易建议。"""
import ast
import json
import re
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCOPE = re.compile(r"advi(?:ce|sor|ser)|rebalance|portfolio[_-]?health|组合健康|再平衡|顾问", re.I)
BANNED = re.compile(r"必须|请|禁止|禁买|禁卖|暂停|不允许|block_until|forbid_")
# 注释和字面量在同一次扫描里处理，保留 URL 内的 //。
TEXT = re.compile(r"""//[^\n]*|/\*.*?\*/|(?P<quote>['"\x60])(?P<value>(?:\\.|(?!(?P=quote)).)*)(?P=quote)|>(?P<jsx>[^<>{}]+)<""", re.S)


def _python_strings(source):
    tree = ast.parse(source)
    docs = {node.body[0].value for node in ast.walk(tree)
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and ast.get_docstring(node, clean=False) is not None}
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node not in docs:
            yield node.lineno, node.value


def _json_strings(value):
    if isinstance(value, str):
        yield 1, value
    elif isinstance(value, (dict, list)):
        for item in (value.values() if isinstance(value, dict) else value):
            yield from _json_strings(item)


def _strings(path, source):
    if path.suffix == ".py":
        yield from _python_strings(source)
    elif path.suffix == ".json":
        yield from _json_strings(json.loads(source))
    else:
        for match in TEXT.finditer(source):
            value = match["value"] or match["jsx"]
            if value:
                yield source.count("\n", 0, match.start()) + 1, value


def violations(root):
    for folder in ("core", "web", "frontend/src", "config", "policies"):
        for file in (root / folder).rglob("*"):
            path = file.relative_to(root)
            if file.suffix not in {".py", ".ts", ".tsx", ".js", ".jsx", ".json"} or not SCOPE.search(str(path)):
                continue
            if ".test." in file.name or ".spec." in file.name or "__tests__" in path.parts:
                continue
            for line, value in _strings(path, file.read_text(encoding="utf-8")):
                hit = BANNED.search(value)
                if hit:
                    yield f"{path}:{line} 顾问文案含「{hit[0]}」，请改成描述当前情况或提出建议，不能阻断操作"


def test_advisor_copy_is_non_blocking():
    problems = sorted(violations(ROOT))
    assert not problems, "\n".join(problems)


@pytest.mark.parametrize("name,source,word", [
    ("core/valuation/advice.py", 'def message(): return f"必须{action}"', "必须"),
    ("web/services/rebalance.py", 'return_text = "禁卖"', "禁卖"),
    ("frontend/src/PortfolioHealth.tsx", "export const x = <p>暂停买入</p>", "暂停"),
    ("frontend/src/Advisor.ts", "const text = '不允许操作'", "不允许"),
    ("config/advisor.json", '{"rule": {"value": "block_until"}}', "block_until"),
])
def test_planted_advisor_copy_is_reported(tmp_path, name, source, word):
    target = tmp_path / name
    target.parent.mkdir(parents=True)
    target.write_text(source, encoding="utf-8")
    problem, = violations(tmp_path)
    assert name in problem and word in problem and "建议" in problem


def test_unrelated_prompts_comments_and_examples_are_ignored(tmp_path):
    for name, source in {
        "web/auth.py": 'login = "请先登录"',
        "core/advisor.py": '"""禁止交易提醒"""\n# 禁卖\nmsg = "建议核对"',
        "frontend/src/Advice.tsx": "// 禁买\nexport const x = <p>当前偏高</p>",
        "frontend/src/Advice.test.ts": "expect(text).not.toContain('禁止')",
    }.items():
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source, encoding="utf-8")
    assert not list(violations(tmp_path))
