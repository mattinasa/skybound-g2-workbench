"""提交前自检（一条命令跑完所有静态检查）。

用法（项目根目录）：
    .venv\\Scripts\\python.exe tools\\precheck.py

检查项：
  0. 依赖版本体检（pydantic/mcp/fastmcp 必须与团队一致，否则必挂）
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
from importlib import metadata
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP_DIRS = {".venv", "runs", "__pycache__", "node_modules", ".git"}

# 控制台编码在 Windows 上不一定是 UTF-8，本脚本会打印 🚨，编不了会自己中断。
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

# 子脚本统一用 UTF-8 通信：它们的 stdout 是管道，默认按 ANSI 代码页编码，
# 遇到 emoji 直接崩——表现出来就是"契约检查失败"这种假故障。
_CHILD = {"encoding": "utf-8", "errors": "replace"}

# 团队锁定的版本区间。为什么不精确锁死一个点版本：
#   下界 2.11.0：mcp 1.16.0 自己声明 Requires-Dist: pydantic>=2.11.0，
#                低于它的版本 pip 会判定依赖冲突（我们曾锁 2.10.6，是错的）
#   上界 2.13  ：pydantic >=2.13 会触发 ImportError: eval_type_backport，
#                与 mcp 1.16.0 不兼容
# 区间内 2.12.5 是三人实测通过的版本，也是 requirements.txt 锁定的版本。
PINNED = {
    "pydantic": ("2.11.0", "2.13.0"),
    "mcp": ("1.16.0", "1.17.0"),
    "fastmcp": ("2.12.5", "2.13.0"),
}


def _parse(version: str) -> tuple[int, ...]:
    """'2.12.5' -> (2, 12, 5)；忽略本地/预发布后缀。"""
    core = version.split("+")[0].split("-")[0]
    parts: list[int] = []
    for piece in core.split("."):
        digit = "".join(ch for ch in piece if ch.isdigit())
        parts.append(int(digit) if digit else 0)
    return tuple(parts)


def check_env() -> list[str]:
    """依赖版本体检。版本不一致时给出可直接复制的修复命令。"""
    problems: list[str] = []
    detail: list[str] = []
    for package, (low, high) in PINNED.items():
        try:
            installed = metadata.version(package)
        except metadata.PackageNotFoundError:
            problems.append(f"未安装 {package}，请执行：pip install -r requirements.txt")
            detail.append(f"{package}=缺失")
            continue
        ok = _parse(low) <= _parse(installed) < _parse(high)
        detail.append(f"{package}={installed}{'' if ok else ' ✗'}")
        if not ok:
            problems.append(
                f"{package} 版本不符：当前 {installed}，团队要求 >={low} 且 <{high}。\n"
                f"  修复：pip install -r requirements.txt\n"
                f"  （若 pip 提示已满足，强制对齐：pip install --force-reinstall {package}=={low if package != 'pydantic' else '2.12.5'}）"
            )
    print(f"[0/4] 依赖体检：{' · '.join(detail)}")
    return problems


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
        **_CHILD,
    )
    if result.returncode != 0:
        problems.append(f"Python 编译失败：\n{result.stdout}{result.stderr}")
    print(f"[1/4] Python 编译：{len(files)} 个文件")
    return problems


def check_contract() -> list[str]:
    script = ROOT / "tools" / "check_mcp_contract.py"
    if not script.is_file():
        return ["缺少 tools/check_mcp_contract.py"]
    result = subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True, cwd=ROOT, **_CHILD
    )
    print("[2/4] MCP 契约：", "通过" if result.returncode == 0 else "失败")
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
    print(f"[3/4] 场景库：{len(entries)} 个场景")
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
        # side 与路网几何的一致性：配错会让需求全部退化到第一个出口（2026-11-08 教训）
        # 导入场景的 exit side 是 scene_import 按「入口对向」写的（为了让 pair_demand 能配出
        # rou 里那条 OD），跟几何方位本来就不同，这里跳过，避免误拦合法导入。
        scene_rel = entry.get("scene")
        if entry.get("type") != "imported" and scene_rel and (ROOT / scene_rel).is_file():
            try:
                sys.path.insert(0, str(ROOT / "tools"))
                from derive_sides import audit_scene

                side_problems, _ = audit_scene(ROOT / scene_rel)
                problems.extend(f"场景 {scene_id}：{p}" for p in side_problems)
            except Exception as exc:  # 工具本身坏了不能把门禁炸掉
                problems.append(f"场景 {scene_id} 的 side 核对工具异常: {exc}")
    return problems


def main() -> int:
    problems: list[str] = []
    problems += check_env()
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
