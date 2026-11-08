"""用一组 V1.2 的 run_scene 跑一遍，再用 T5 内核重算同一份 tripinfo，对账。

为什么需要这个脚本
------------------
一组 V1.2 自带指标计算，二组也有一套。两套代码算出两个数，验收时没法解释。
这个脚本让两边读**同一份 tripinfo.xml**：一组算一遍、T5 算一遍，逐项比差值。
差值超过容差就退出码 1，可以挂进 CI 或提交前门禁。

用法
----
    .venv\\Scripts\\python.exe tools\\crosscheck_group1.py
    .venv\\Scripts\\python.exe tools\\crosscheck_group1.py --cfg scenes/cross_test/cross.sumocfg
    .venv\\Scripts\\python.exe tools\\crosscheck_group1.py --json

注意
----
一组 run_scene 只接受 .sumocfg（静态场景包）。T5 动态生成的 twin_junction、
preset_grid3x3 没有 cfg，不在本脚本范围内——它们本来就该走 T5 自己的门禁。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GROUP1_DIR = ROOT / "integration" / "group1_v12"
DEFAULT_OUT = ROOT / "runs" / "_crosscheck_g1"

#: 一组保留 3 位小数、T5 保留 4 位，差值在 0.01 以内视为同一口径
TOLERANCE = 0.011


def _load_group1():
    """按路径导入一组的 run_scene，不装成包、不改他们的代码。"""
    if str(GROUP1_DIR) not in sys.path:
        sys.path.insert(0, str(GROUP1_DIR))
    sys.path.insert(0, str(ROOT))
    import run_scene as g1  # noqa: PLC0415

    return g1


def crosscheck(cfg: Path, end: float = 600, seed: int = 42,
               out_dir: Path | None = None) -> dict:
    """跑一组入口，再用 T5 内核算同一份 tripinfo，返回对照结果。"""
    g1 = _load_group1()
    from t5 import metrics as t5m  # noqa: PLC0415

    out = Path(out_dir or DEFAULT_OUT / cfg.stem)
    out.mkdir(parents=True, exist_ok=True)

    group1 = g1.run_scene(str(cfg), end=end, seed=seed, out_dir=str(out))
    tripinfo = Path(group1["tripinfo"])
    trips = t5m.parse_tripinfo(str(tripinfo))

    t5_values = {
        "mean_speed_m_s": t5m.mean_speed(trips).get("distance_weighted"),
        "completed_trips": len(trips),
        "avg_waiting_time_s": t5m.waiting_stats(trips).get("avg_waiting_time_s"),
        "avg_travel_time_s": t5m.waiting_stats(trips).get("avg_travel_time_s"),
        "avg_time_loss_s": t5m.waiting_stats(trips).get("avg_time_loss_s"),
    }
    g1_values = {
        "mean_speed_m_s": group1["metrics"].get("mean_speed_m_s"),
        "completed_trips": group1["metrics"].get("completed_trips"),
        "avg_waiting_time_s": group1["metrics"].get("avg_waiting_time_s"),
        "avg_travel_time_s": group1["metrics"].get("avg_travel_time_s"),
        "avg_time_loss_s": group1["metrics"].get("avg_time_loss_s"),
    }

    rows = []
    for name, g1_value in g1_values.items():
        t5_value = t5_values.get(name)
        if isinstance(g1_value, (int, float)) and isinstance(t5_value, (int, float)):
            diff = round(float(t5_value) - float(g1_value), 6)
            ok = abs(diff) <= TOLERANCE
        else:
            diff, ok = None, g1_value == t5_value
        rows.append({"metric": name, "group1": g1_value, "t5": t5_value,
                     "diff": diff, "ok": ok})

    return {
        "cfg": str(cfg),
        "tripinfo": str(tripinfo),
        "output_dir": str(out),
        "seed": seed,
        "end_s": end,
        "rows": rows,
        "ok": all(row["ok"] for row in rows),
    }


def _print(report: dict) -> None:
    print(f"场景 {report['cfg']}")
    print(f"同一份 tripinfo: {report['tripinfo']}")
    print(f"{'指标':<22}{'一组 V1.2':>14}{'T5 内核':>14}{'差值':>12}  结果")
    for row in report["rows"]:
        flag = "一致" if row["ok"] else "不一致"
        print(f"{row['metric']:<22}{str(row['group1']):>14}{str(row['t5']):>14}"
              f"{str(row['diff']):>12}  {flag}")
    print()
    print("结论：两套实现读同一份 tripinfo，口径一致。" if report["ok"]
          else "结论：存在超差指标，先不要拿去验收。")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="一组 V1.2 与 T5 指标对账")
    parser.add_argument("--cfg", default=str(ROOT / "scenes" / "single_test" / "single.sumocfg"))
    parser.add_argument("--end", type=float, default=600)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out", default=None, help="产物目录，默认 runs/_crosscheck_g1/<场景>")
    parser.add_argument("--json", action="store_true", help="额外输出机器可读 JSON")
    args = parser.parse_args(argv)

    cfg = Path(args.cfg).expanduser().resolve()
    if not cfg.is_file():
        print(f"找不到 cfg：{cfg}")
        return 2
    try:
        report = crosscheck(cfg, end=args.end, seed=args.seed,
                            out_dir=Path(args.out) if args.out else None)
    except Exception as exc:  # noqa: BLE001
        print(f"对账失败：{exc}")
        return 2

    _print(report)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
