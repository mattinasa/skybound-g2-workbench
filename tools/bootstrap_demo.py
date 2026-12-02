"""把仓库内置的演示运行产物补给第一次打开工作台的人。

为什么需要：``runs/`` 被 .gitignore 忽略（每次仿真都在写，不能入库）。
结果就是组员 clone 下来双击启动，工作台能开，但结果面板、地图回放全是空的，
看起来像"跑不起来"。这里把仓库内置的演示数据复制到运行目录，让第一次打开就有数可看：

    demo/session_chat/ → runs/session_chat/     单跑结果（地图 + 主面板）
    demo/compare/      → runs/compare/          双策略对比（对比页面）
    demo/series/series_*/ → runs/series_*/      多轮实验汇总（曲线 + 逐点表 + 结论）
    demo/agent_trace.json → runs/session_chat/  对话链路的决策轨迹（Agent 评审证据）

每一类都只在**运行目录还没有对应结果**时动手，绝不覆盖别人刚跑出来的结果；
多轮实验的判断是"runs/ 下没有任何 series_*/series.json"，有一次真跑就整体跳过。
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
DEMO_COMPARE_DIR = ROOT / "demo" / "compare"
DEFAULT_COMPARE_DIR = ROOT / "runs" / "compare"
DEMO_TRACE = ROOT / "demo" / "agent_trace.json"
DEMO_SERIES_DIR = ROOT / "demo" / "series"
DEFAULT_SERIES_DIR = ROOT / "runs"      # 多轮实验产物直接落在 runs/series_*

# result.json 的 artifacts 里记的是文件名，复制后按运行目录重写
ARTIFACT_KEYS = ("tripinfo", "summary", "edgedata", "fcd", "tls_states", "queue", "net", "routes", "cfg")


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


def bootstrap_compare(compare_dir: Path = DEFAULT_COMPARE_DIR,
                      demo_dir: Path = DEMO_COMPARE_DIR,
                      force: bool = False) -> tuple[bool, str]:
    """对比页面的演示数据：demo/compare → runs/compare。

    目录结构必须和真跑出来的一致（compare.json + 每策略一个子目录），
    否则页面在"演示数据"和"真跑数据"之间会走两套逻辑——那种代码必出 bug。
    """
    if not demo_dir.is_dir() or not (demo_dir / "compare.json").is_file():
        return False, "没有内置对比演示数据，跳过"

    if (compare_dir / "compare.json").is_file() and not force:
        return False, "对比目录里已有结果，保持不动"

    compare_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(demo_dir / "compare.json", compare_dir / "compare.json")
    copied = 1
    for sub in sorted(p for p in demo_dir.iterdir() if p.is_dir()):
        dest = compare_dir / sub.name
        if dest.is_dir():
            shutil.rmtree(dest, ignore_errors=True)
        dest.mkdir(parents=True, exist_ok=True)
        for src in sub.iterdir():
            if src.is_file():
                shutil.copy2(src, dest / src.name)
                copied += 1
        _rewrite_artifact_paths(dest / "result.json", dest)

    # compare.json 里的 result_json / run_dir 也要指向本机的对比目录
    manifest = compare_dir / "compare.json"
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = None
    if isinstance(data, dict):
        for row in data.get("rows") or []:
            name = row.get("strategy")
            if not name:
                continue
            row["run_dir"] = f"runs/compare/{name}"
            row["result_json"] = f"runs/compare/{name}/result.json"
        manifest.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    return True, f"已放入对比演示数据（{copied} 个文件）：actuated vs static，600 veh/h × 600 s"


def bootstrap_agent_trace(run_dir: Path = DEFAULT_RUN_DIR,
                          demo_trace: Path = DEMO_TRACE,
                          force: bool = False) -> tuple[bool, str]:
    """Agent 决策轨迹样例：只在运行目录还没有时补，不覆盖真跑轨迹。"""
    if not demo_trace.is_file():
        return False, "没有内置 Agent 轨迹样例，跳过"
    dest = run_dir / "agent_trace.json"
    if dest.is_file() and not force:
        return False, "运行目录已有 Agent 轨迹，保持不动"
    run_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(demo_trace, dest)
    return True, "已放入 Agent 决策轨迹样例（模型 DeepSeek · 4 步工具链）"


def bootstrap_series(runs_dir: Path = DEFAULT_SERIES_DIR,
                     demo_dir: Path = DEMO_SERIES_DIR,
                     force: bool = False) -> tuple[bool, str]:
    """多轮实验汇总快照：demo/series/series_* → runs/series_*。

    展示端 series_candidates() 只扫 runs/series_*/series.json，没有就整块不渲染。
    目录名必须原样保留（带生成时间戳）：展示端按目录名倒序并从名字解析时间做
    下拉标签；snapshot 里的 run_dir / result_json 写的也是同一个目录名，改了就对不上。

    只在 runs/ 下没有任何 series_*/series.json 时动手，绝不覆盖现场真跑结果。
    """
    if not demo_dir.is_dir():
        return False, "没有内置多轮实验快照，跳过"

    snapshots = sorted(
        d for d in demo_dir.iterdir()
        if d.is_dir() and d.name.startswith("series_") and (d / "series.json").is_file()
    )
    if not snapshots:
        return False, "内置多轮实验快照不完整（缺 series_*/series.json），跳过"

    if not force and any(p.is_file() for p in runs_dir.glob("series_*/series.json")):
        return False, "已有现场多轮实验结果，保持不动"

    runs_dir.mkdir(parents=True, exist_ok=True)
    copied = 0
    for src_dir in snapshots:
        dest = runs_dir / src_dir.name
        dest.mkdir(parents=True, exist_ok=True)
        for src in src_dir.iterdir():
            if src.is_file():
                shutil.copy2(src, dest / src.name)
                copied += 1
    names = "、".join(d.name for d in snapshots)
    return True, f"已放入多轮实验演示汇总（{copied} 个文件）：{names}；非现场运行产物"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="把内置演示运行产物复制到运行目录")
    parser.add_argument("--run-dir", default=str(DEFAULT_RUN_DIR))
    parser.add_argument("--demo-dir", default=str(DEMO_DIR))
    parser.add_argument("--compare-dir", default=str(DEFAULT_COMPARE_DIR))
    parser.add_argument("--compare-demo-dir", default=str(DEMO_COMPARE_DIR))
    parser.add_argument("--series-dir", default=str(DEFAULT_SERIES_DIR))
    parser.add_argument("--series-demo-dir", default=str(DEMO_SERIES_DIR))
    parser.add_argument("--force", action="store_true", help="运行目录已有结果也覆盖")
    parser.add_argument("--quiet", action="store_true", help="没有动作时不打印")
    args = parser.parse_args(argv)

    did, msg = bootstrap(Path(args.run_dir), Path(args.demo_dir), args.force)
    if did or not args.quiet:
        print(f"[demo] {msg}")

    did_c, msg_c = bootstrap_compare(Path(args.compare_dir), Path(args.compare_demo_dir), args.force)
    if did_c or not args.quiet:
        print(f"[demo] {msg_c}")

    did_t, msg_t = bootstrap_agent_trace(Path(args.run_dir), DEMO_TRACE, args.force)
    if did_t or not args.quiet:
        print(f"[demo] {msg_t}")

    did_s, msg_s = bootstrap_series(Path(args.series_dir), Path(args.series_demo_dir), args.force)
    if did_s or not args.quiet:
        print(f"[demo] {msg_s}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
