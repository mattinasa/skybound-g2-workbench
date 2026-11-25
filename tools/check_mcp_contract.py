"""MCP 契约自检：静态校验 agent 的调用与 provider 工具签名是否一致。

背景：agent 通过 MCP 调用 provider 的工具，FastMCP 会按函数签名做参数校验。
调用方多传/少传参数在运行时才炸，靠人肉测试很难覆盖。本脚本用 AST 静态比对，
几秒内给出全部不匹配的调用点。

用法（项目根目录）：
    .venv\\Scripts\\python.exe tools\\check_mcp_contract.py

退出码：0 = 全部通过；1 = 发现问题（可直接接入提交前检查）。
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Windows 下被 subprocess 调用时 stdout 是 cp936 管道，末尾的 🎉 编不了会让
# 脚本以 UnicodeEncodeError 退出——precheck 会误报"契约失败"。统一按 UTF-8 输出。
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")
PROVIDERS_DIR = ROOT / "providers"
AGENT_CALLER = ROOT / "agent" / "agent_mcp.py"
PLANNER_FILE = ROOT / "agent" / "llm_planner.py"


def _is_tool_decorator(node: ast.AST) -> bool:
    """匹配 @mcp.tool 或 @mcp.tool(...)"""
    target = node.func if isinstance(node, ast.Call) else node
    return isinstance(target, ast.Attribute) and target.attr == "tool"


def collect_tools() -> dict[str, dict]:
    """扫描 providers/**/*.py，收集被 @mcp.tool 装饰的函数签名。"""
    tools: dict[str, dict] = {}
    for path in sorted(PROVIDERS_DIR.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError as exc:
            print(f"[警告] 无法解析 {path.relative_to(ROOT)}: {exc}")
            continue
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if not any(_is_tool_decorator(d) for d in node.decorator_list):
                continue
            positional = [a.arg for a in node.args.args]
            default_count = len(node.args.defaults)
            required = set(positional[: len(positional) - default_count])
            for arg, default in zip(node.args.kwonlyargs, node.args.kw_defaults):
                if default is None:
                    required.add(arg.arg)
            tools[node.name] = {
                "params": set(positional) | {a.arg for a in node.args.kwonlyargs},
                "required": required,
                "has_kwargs": node.args.kwarg is not None,
                "location": f"{path.relative_to(ROOT).as_posix()}:{node.lineno}",
            }
    return tools


def collect_calls() -> list[dict]:
    """扫描 agent 里的 self.mcp.call("tool", {...}) 调用点。"""
    calls: list[dict] = []
    tree = ast.parse(AGENT_CALLER.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Attribute) and func.attr == "call"):
            continue
        if not node.args:
            continue
        first = node.args[0]
        if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
            continue
        payload = node.args[1] if len(node.args) > 1 else None
        keys: list[str] | None = None
        if isinstance(payload, ast.Dict):
            keys = [k.value for k in payload.keys if isinstance(k, ast.Constant)]
        calls.append(
            {
                "tool": first.value,
                "keys": keys,
                "line": node.lineno,
                "snippet": f"agent/agent_mcp.py:{node.lineno}",
            }
        )
    return calls


def collect_declared_ops() -> set[str]:
    """从 llm_planner 的提示词里提取 MODIFY 的 op 枚举。"""
    text = PLANNER_FILE.read_text(encoding="utf-8")
    # 只取 MODIFY 的 "op": {... "enum": [...]}，避免抓到 BUILD_NET 的 type 枚举
    match = re.search(r'"op":\s*\{[^}]*?"enum":\s*\[([^\]]+)\]', text)
    if not match:
        return set()
    return set(re.findall(r'"([a-z_]+)"', match.group(1)))


def collect_implemented_ops() -> set[str]:
    """从 agent_mcp 的 _action_modify 里提取已实现的 op 分支。"""
    ops: set[str] = set()
    tree = ast.parse(AGENT_CALLER.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name != "_action_modify":
            continue
        for sub in ast.walk(node):
            if not isinstance(sub, ast.Compare):
                continue
            left = sub.left
            if not (isinstance(left, ast.Name) and left.id == "op"):
                continue
            for comparator in sub.comparators:
                if isinstance(comparator, ast.Constant) and isinstance(comparator.value, str):
                    ops.add(comparator.value)
                # 别名分支写成 `if op in ("set_demand", "set_flow", ...)` 时，
                # 比较对象是 Tuple 而不是常量，之前会被漏掉——那是检查器太窄，不是代码没实现。
                elif isinstance(comparator, (ast.Tuple, ast.List, ast.Set)):
                    for element in comparator.elts:
                        if isinstance(element, ast.Constant) and isinstance(element.value, str):
                            ops.add(element.value)
    return ops


def main() -> int:
    tools = collect_tools()
    calls = collect_calls()
    declared_ops = collect_declared_ops()
    implemented_ops = collect_implemented_ops()

    problems: list[str] = []
    notes: list[str] = []

    print(f"[1/3] provider 工具定义：{len(tools)} 个")
    print(f"[2/3] agent 调用点：{len(calls)} 处")
    if not tools:
        problems.append("没有扫描到任何 @mcp.tool 工具，请确认 providers 目录结构")

    for call in calls:
        tool = call["tool"]
        if tool not in tools:
            problems.append(f"{call['snippet']}: 调用了不存在的工具 '{tool}'")
            continue
        if call["keys"] is None:
            notes.append(f"{call['snippet']}: '{tool}' 的参数是动态构造，跳过静态校验")
            continue
        spec = tools[tool]
        provided = set(call["keys"])
        extra = provided - spec["params"]
        missing = spec["required"] - provided
        if extra and not spec["has_kwargs"]:
            problems.append(
                f"{call['snippet']}: 调用 '{tool}' 多传了参数 {sorted(extra)}"
                f"（签名 {sorted(spec['params'])}，定义于 {spec['location']}）"
            )
        if missing:
            problems.append(
                f"{call['snippet']}: 调用 '{tool}' 缺少必填参数 {sorted(missing)}"
                f"（签名 {sorted(spec['params'])}，定义于 {spec['location']}）"
            )

    print(f"[3/3] MODIFY op：提示词声明 {len(declared_ops)} 个，已实现 {len(implemented_ops)} 个")
    unimplemented = declared_ops - implemented_ops
    if unimplemented:
        problems.append(
            f"llm_planner 提示词鼓励使用但 _action_modify 未实现的 op: {sorted(unimplemented)}"
        )

    print()
    for note in notes:
        print(f"  [提示] {note}")
    if problems:
        print(f"\n🚨 发现 {len(problems)} 个契约问题：")
        for index, problem in enumerate(problems, 1):
            print(f"  {index}. {problem}")
        return 1

    print("🎉 契约自检通过：所有 MCP 调用与工具签名一致")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
