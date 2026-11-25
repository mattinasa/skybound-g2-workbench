"""跑通一组下发的 4 个坏样本，逐条核对报错文案。

用途：
    1. 手工自测：`python tools/run_bad_cases.py`
    2. 回归测试：test_workbench.py 会调用 run_all() 断言全部通过

为什么需要它：
    check_scene.py 按"检查当前目录的核心文件"设计，必须把 cwd 切到
    scenes/<scene_id>/ 再跑；文件路径作为 argv[1] 传入。这些细节一旦被
    改动（比如有人把脚本挪走），坏样本就会静默失效——本脚本负责盯住。

退出码：全部符合预期 0，否则 1。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CHECKER = ROOT / "tools" / "check_scene.py"
BAD_DIR = ROOT / "bad_cases"
# 坏样本里的边 id 都是 single_test 的，所以必须在它目录下跑
SCENE_CWD = ROOT / "scenes" / "single_test"

# (样本文件, 期望出现在输出里的片段) —— 文案即前端提示，改动前先改这里的预期
CASES: list[tuple[str, tuple[str, ...]]] = [
    (
        "bad_missing_net.sumocfg",
        ("❌ 错误：配置文件中引用的路网文件 '不存在路网' 不存在！",),
    ),
    (
        "bad_xml_format.rou.xml",
        ("❌ 车流解析失败: no element found",),
    ),
    (
        "bad_wrong_edge.rou.xml",
        ("❌ 致命错误：起点 '不存在道路' 在路网中找不到！",),
    ),
    (
        "bad_csv_data.csv",
        (
            "❌ 错误：CSV表头不符合规范",
            "❌ 第 4 行：流量不能为负数 (当前值: -50.0)。",
        ),
    ),
]


def run_case(name: str) -> tuple[int, str]:
    # 管道在 Windows 上默认按 ANSI 代码页编码，check_scene.py 输出的 ❌ 会把它
    # 冲崩（父进程只看到 UnicodeEncodeError），所以两边都说好 UTF-8。
    proc = subprocess.run(
        [sys.executable, str(CHECKER), str(BAD_DIR / name)],
        cwd=str(SCENE_CWD),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def run_all(verbose: bool = True) -> list[dict]:
    """返回每个样本的结果；expected 为空表示应当通过（有 ❌ 即失败）。"""
    results = []
    for name, expects in CASES:
        code, output = run_case(name)
        missing = [e for e in expects if e not in output]
        # 坏样本必须被判失败：退出码非 0 且至少出现一条 ❌
        ok = code != 0 and "❌" in output and not missing
        results.append({
            "case": name,
            "ok": ok,
            "exit": code,
            "missing": missing,
            "output": output,
        })
        if verbose:
            flag = "PASS" if ok else "FAIL"
            print(f"[{flag}] {name}  (exit={code})")
            for m in missing:
                print(f"       缺少预期文案: {m}")
            if not ok and code == 0:
                print("       期望非 0 退出码，实际 0：失败没有被上报给调用方")
            print("-" * 60)
    return results


def main() -> int:
    print(f"校验脚本: {CHECKER}")
    print(f"工作目录: {SCENE_CWD}")
    print("=" * 60)
    results = run_all()
    failed = [r for r in results if not r["ok"]]
    if failed:
        print(f"FAILED：{len(failed)}/{len(results)} 个坏样本未按预期报错")
        for r in failed:
            print(f"\n===== {r['case']} 完整输出 =====")
            print(r["output"])
        return 1
    print(f"OK：{len(results)}/{len(results)} 个坏样本都给出了预期提示")
    return 0


if __name__ == "__main__":
    sys.exit(main())
