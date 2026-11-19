"""把仓库内置的演示运行产物补给第一次打开工作台的人。

为什么需要：``runs/`` 被 .gitignore 忽略（每次仿真都在写，不能入库）。
结果就是组员 clone 下来双击启动，工作台能开，但结果面板、地图回放全是空的，
看起来像"跑不起来"。这里把 ``demo/session_chat/`` 的基线复制到
``runs/session_chat/``，让第一次打开就有数可看。

只在**运行目录还没有 result.json** 时动手，绝不覆盖别人刚跑出来的结果。
复制后会把 result.json 里记录的绝对路径改成本机路径（那是生成它的那台机器的
路径，拿到别人电脑上会失效）。

用法：
    .venv\\Scripts\\python.exe tools\\bootstrap_demo.py
    .venv\\Scripts\\python.exe tools\\bootstrap_demo.py --force   # 强制覆盖
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEMO_DIR = ROOT / "demo" / "session_chat"
DEFAULT_RUN_DIR = ROOT / "runs" / "session_chat"

# result.json 的 artifacts 里记的是文件名，复制后按运行目录重写
ARTIFACT_KEYS = ("tripinfo", "summary", "edgedata", "fcd", "tls_states", "net", "routes", "cfg")


def _rewrite_artifact_paths(result_path: Path, run_dir: Path) -> None:
    """把 result.json 里的绝对路径换成本机运行目录下的同名文件。"""
    try:
        data = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return

    changed = False
    artifacts = data.get("artifacts")
    if isinstance(artifacts, dict):
        for key in ARTIFACT_KEYS:
            value = artifacts.get(key)
            if not isinstance(value, str) or not value:
                continue
            name = Path(value.replace("\\", "/")).name
            local = run_dir / name
            if local.exists() and value != str(local):
                artifacts[key] = str(local)
                changed = True

    if changed:
        result_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )


def bootstrap(run_dir: Path = DEFAULT_RUN_DIR, demo_dir: Path = DEMO_DIR,
              force: bool = False) -> tuple[bool, str]:
    """返回 (是否复制, 说明)。已有运行且未 force 时返回 (False, 原因)。"""
    if not demo_dir.is_dir() or not (demo_dir / "result.json").is_file():
        return False, f"内置演示目录不存在或不完整：{demo_dir}"

    if (run_dir / "result.json").is_file() and not force:
        return False, "运行目录里已有结果，保持不动"

    run_dir.mkdir(parents=True, exist_ok=True)
    copied = 0
    for src in demo_dir.iterdir():
        if not src.is_file():
            continue
        shutil.copy2(src, run_dir / src.name)
        copied += 1

    _rewrite_artifact_paths(run_dir / "result.json", run_dir)
    return True, f"已放入内置演示数据（{copied} 个文件）：600 veh/h × 600 s，actuated"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="把内置演示运行产物复制到运行目录")
    parser.add_argument("--run-dir", default=str(DEFAULT_RUN_DIR))
    parser.add_argument("--demo-dir", default=str(DEMO_DIR))
    parser.add_argument("--force", action="store_true", help="运行目录已有结果也覆盖")
    parser.add_argument("--quiet", action="store_true", help="没有动作时不打印")
    args = parser.parse_args(argv)

    did, msg = bootstrap(Path(args.run_dir), Path(args.demo_dir), args.force)
    if did or not args.quiet:
        print(f"[demo] {msg}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
