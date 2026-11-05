"""Preflight checks for the shared ChatSUMO baseline."""

from __future__ import annotations

import argparse
import importlib.metadata as metadata
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def _status(level: str, label: str, detail: str = "") -> None:
    print(f"[{level}] {label}" + (f": {detail}" if detail else ""))


def _check_python() -> bool:
    version = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    if sys.version_info[:2] == (3, 12):
        _status("OK", "Python", version)
        return True
    _status("WARN", "Python", f"{version}；团队基线推荐 3.12.x")
    return True


def _check_packages() -> bool:
    required = [
        "mcp",
        "fastmcp",
        "pydantic",
        "streamlit",
        "numpy",
        "openai",
        "sumolib",
        "traci",
    ]
    missing: list[str] = []
    for package in required:
        try:
            metadata.version(package)
        except metadata.PackageNotFoundError:
            missing.append(package)

    if missing:
        _status("FAIL", "Python 依赖", "缺少 " + ", ".join(missing) + "，请运行 setup_team_env.bat")
        return False

    pydantic_version = metadata.version("pydantic")
    if pydantic_version != "2.12.5":
        _status(
            "FAIL",
            "Pydantic 版本",
            f"{pydantic_version} 与 MCP 1.16 不兼容；需要 2.12.5",
        )
        return False

    _status("OK", "Python 依赖", f"pydantic={pydantic_version}")
    return True


def _check_sumo() -> bool:
    sys.path.insert(0, str(ROOT / "tools"))
    try:
        from find_sumo import find_sumo_home

        home = find_sumo_home()
    finally:
        sys.path.pop(0)

    if not home:
        _status("FAIL", "SUMO", "未找到；安装 SUMO 1.28 或在 local_env.bat 设置 SUMO_HOME")
        return False

    binary = home / "bin" / ("sumo.exe" if os.name == "nt" else "sumo")
    if not binary.is_file():
        _status("FAIL", "SUMO", f"{home} 下没有 bin/sumo")
        return False
    try:
        result = subprocess.run(
            [str(binary), "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except OSError as exc:
        _status("FAIL", "SUMO", str(exc))
        return False

    first_line = (result.stdout or result.stderr).splitlines()[0] if result.stdout or result.stderr else "未知版本"
    _status("OK", "SUMO", f"{home} | {first_line.strip()}")
    return result.returncode == 0


def _check_scenes() -> bool:
    required = [
        ROOT / "scenes" / "single_tls" / "net.net.xml",
        ROOT / "scenes" / "single_tls" / "routes.rou.xml",
        ROOT / "scenes" / "single_tls" / "sim.sumocfg",
        ROOT / "scenes" / "single_tls" / "tls_static.add.xml",
        ROOT / "scenes" / "single_tls" / "tls_actuated.add.xml",
    ]
    missing = [str(path.relative_to(ROOT)) for path in required if not path.is_file()]
    if missing:
        _status("FAIL", "场景文件", "缺少 " + ", ".join(missing))
        return False
    _status("OK", "场景文件", "single_tls 静态/感应控制场景完整")
    return True


def _check_optional_tools() -> None:
    node = shutil.which("node")
    npm = shutil.which("npm")
    if node and npm:
        _status("OK", "前端工具", f"node={node}")
    else:
        _status("WARN", "前端工具", "未找到 Node.js/npm；只影响 T3/T4 的网页开发")

    if os.environ.get("OPENAI_API_KEY"):
        _status("OK", "模型 Key", "已设置（不显示内容）")
    else:
        _status("WARN", "模型 Key", "未设置；V1 仿真仍可运行，自然语言规划走规则回退")


def _check_secret_leaks() -> bool:
    suspicious = ROOT / "lab" / "set_env.bat"
    if suspicious.exists():
        text = suspicious.read_text(encoding="utf-8", errors="ignore")
        if re.search(r"sk-[A-Za-z0-9_-]{20,}", text):
            _status("FAIL", "密钥安全", "lab/set_env.bat 含明文 Key；删除并吊销该 Key")
            return False
    _status("OK", "密钥安全", "未发现当前文件中的明文模型 Key")
    return True


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--quick", action="store_true", help="只做本地环境检查")
    parser.parse_args()

    print(f"ChatSUMO baseline: {ROOT}")
    results = [
        _check_python(),
        _check_packages(),
        _check_sumo(),
        _check_scenes(),
        _check_secret_leaks(),
    ]
    _check_optional_tools()

    if all(results):
        print("\n预检通过。下一步：python smoke_test_pipeline.py")
        return 0
    print("\n预检未通过。先修复 [FAIL] 项，不要继续追代码问题。")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
