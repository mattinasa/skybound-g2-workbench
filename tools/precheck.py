"""提交前自检（一条命令跑完所有静态检查）。

用法（项目根目录）：
    .venv\\Scripts\\python.exe tools\\precheck.py

检查项：
  1. 全部 Python 文件语法编译
  2. MCP 契约（agent 调用 vs provider 工具签名、MODIFY op 覆盖）
  3. 场景库完整性（scenes/index.json 引用的场景是否存在且三件套齐全）

退出码：0 = 全部通过（可以提交）；1 = 有问题（修完再提交）。
团队规矩：push 之前必须跑一遍，红了不许提交。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP_DIRS = {".venv", "runs", "__pycache__", "node_modules", ".git"}


def check_compile() -> list[str]:
    """逐个编译，避免 py_compile 遇错即停。"""
    problems: list[str] = []
    files = [
        path
        for path in ROOT.rglob("*.py")
        if not SKIP_DIRS.intersection(path.relative_to(ROOT).parts)
    ]
    result = subprocess.run(
        [sys.executable, "-m", "compileall", "-q", str(ROOT)],
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    if result.returncode != 0:
        problems.append(f"Python 编译失败：\n{result.stdout}{result.stderr}")
    print(f"[1/3] Python 编译：{len(files)} 个文件")
    return problems


def check_contract() -> list[str]:
    script = ROOT / "tools" / "check_mcp_contract.py"
    if not script.is_file():
        return ["缺少 tools/check_mcp_contract.py"]
    result = subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True, cwd=ROOT
    )
    print("[2/3] MCP 契约：", "通过" if result.returncode == 0 else "失败")
    if result.returncode != 0:
        return [result.stdout.strip() or result.stderr.strip()]
    return []


def check_scenes() -> list[str]:
    index_path = ROOT / "scenes" / "index.json"
    if not index_path.is_file():
        return ["缺少 scenes/index.json"]
    problems: list[str] = []
    index = json.loads(index_path.read_text(encoding="utf-8"))
    entries = index if isinstance(index, list) else index.get("scenes", [])
    print(f"[3/3] 场景库：{len(entries)} 个场景")
    for entry in entries:
        scene_id = entry.get("id") or entry.get("name")
        if not scene_id:
            problems.append(f"index.json 中有条目缺少 id: {entry}")
            continue
        # 按索引里声明的路径校验（文件命名不统一，不能按扩展名猜）
        for field in ("scene", "net", "cfg"):
            rel = entry.get(field)
            if rel and not (ROOT / rel).is_file():
                problems.append(f"场景 {scene_id} 的 {field} 指向不存在的文件: {rel}")
        routes = entry.get("routes")
        if routes and not (ROOT / routes).is_file():
            problems.append(f"场景 {scene_id} 的 routes 指向不存在的文件: {routes}")
        if not entry.get("net"):
            problems.append(f"场景 {scene_id} 缺少 net 字段")
    return problems


def main() -> int:
    problems: list[str] = []
    problems += check_compile()
    problems += check_contract()
    problems += check_scenes()

    print()
    if problems:
        print(f"🚨 自检发现 {len(problems)} 类问题，修完再提交：")
        for index, problem in enumerate(problems, 1):
            print(f"\n--- {index} ---\n{problem}")
        return 1
    print("🎉 自检全部通过，可以提交")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
