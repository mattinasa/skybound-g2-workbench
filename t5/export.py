"""T5 导出：把一次或多次运行的 result.json 汇总成 CSV / Excel。

V1 验收要求「指标对比导出」，run_case.py 负责算，这里负责把结果拉成表。

用法
----
    # 导出指定几次运行
    python t5/export.py runs/t5_compare/actuated/result.json runs/t5_compare/static/result.json

    # 扫描目录下所有 result.json（含子目录）
    python t5/export.py --scan runs

    # 指定输出路径
    python t5/export.py --scan runs --out runs/all_runs.csv

输出列固定（前端表格直接读 CSV 即可）：
    scene, strategy, vph, duration_s, seed, mean_speed_ms, mean_speed_kmh,
    mean_of_ratios, summary_last_row, avg_waiting_time_s, max_waiting_time_s,
    avg_travel_time_s, avg_time_loss_s, vehicles_inserted, vehicles_completed,
    completion_rate, throughput_vph, finished_at, result_json
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path
from typing import Any

COLUMNS = [
    "scene",
    "strategy",
    "vph",
    "duration_s",
    "seed",
    "mean_speed_ms",
    "mean_speed_kmh",
    "mean_of_ratios",
    "summary_last_row",
    "avg_waiting_time_s",
    "max_waiting_time_s",
    "avg_travel_time_s",
    "avg_time_loss_s",
    "vehicles_inserted",
    "vehicles_completed",
    "completion_rate",
    "throughput_vph",
    "finished_at",
    "result_json",
]


def flatten(result: dict[str, Any], source: Path) -> dict[str, Any]:
    meta = result.get("meta", {}) or {}
    params = meta.get("params", {}) or {}
    metrics = result.get("metrics", {}) or {}
    speed = metrics.get("mean_speed_ms", {}) or {}
    alternatives = speed.get("alternatives", {}) or {}
    return {
        "scene": meta.get("scene_id"),
        "strategy": params.get("strategy") or "default",
        "vph": params.get("vph"),
        "duration_s": params.get("duration_s"),
        "seed": params.get("seed"),
        "mean_speed_ms": speed.get("value"),
        "mean_speed_kmh": speed.get("kmh"),
        "mean_of_ratios": alternatives.get("mean_of_ratios"),
        "summary_last_row": alternatives.get("summary_last_row"),
        "avg_waiting_time_s": metrics.get("avg_waiting_time_s"),
        "max_waiting_time_s": metrics.get("max_waiting_time_s"),
        "avg_travel_time_s": metrics.get("avg_travel_time_s"),
        "avg_time_loss_s": metrics.get("avg_time_loss_s"),
        "vehicles_inserted": metrics.get("vehicles_inserted"),
        "vehicles_completed": metrics.get("vehicles_completed"),
        "completion_rate": metrics.get("completion_rate"),
        "throughput_vph": metrics.get("throughput_vph"),
        "finished_at": meta.get("finished_at"),
        "result_json": str(source),
    }


def collect(paths: list[Path], scan: Path | None) -> list[Path]:
    found: list[Path] = [p for p in paths if p.is_file()]
    if scan is not None:
        if not scan.exists():
            raise FileNotFoundError(f"目录不存在: {scan}")
        found.extend(sorted(scan.rglob("result.json")))
    # 去重保序
    seen: set[str] = set()
    unique: list[Path] = []
    for path in found:
        key = str(path.resolve()).lower()
        if key in seen:
            continue
        seen.add(key)
        unique.append(path)
    return unique


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="把 result.json 汇总导出为 CSV")
    parser.add_argument("results", nargs="*", help="result.json 路径（可多个）")
    parser.add_argument("--scan", default=None, help="扫描该目录下所有 result.json")
    parser.add_argument("--out", default="runs/t5_export.csv", help="输出 CSV 路径")
    args = parser.parse_args(argv)

    files = collect([Path(p) for p in args.results], Path(args.scan) if args.scan else None)
    if not files:
        print("没有找到 result.json。先用 t5/run_case.py 跑一次，或检查 --scan 目录。", file=sys.stderr)
        return 2

    rows: list[dict[str, Any]] = []
    for path in files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            print(f"跳过无法解析的文件 {path}: {exc}", file=sys.stderr)
            continue
        rows.append(flatten(data, path))

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    # utf-8-sig 让 Excel 双击打开不乱码
    with out.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)

    print(f"已导出 {len(rows)} 条记录 -> {out}")
    if rows:
        print()
        header = f"{'场景':<14}{'策略':<11}{'流量':>7}{'均速m/s':>10}{'等待s':>9}{'完成率':>8}"
        print(header)
        print("-" * len(header))
        for row in rows:
            rate = row["completion_rate"]
            rate_text = f"{rate:.1%}" if isinstance(rate, (int, float)) else "-"
            speed = row["mean_speed_ms"]
            speed_text = f"{speed:.3f}" if isinstance(speed, (int, float)) else "-"
            wait = row["avg_waiting_time_s"]
            wait_text = f"{wait:.2f}" if isinstance(wait, (int, float)) else "-"
            vph = row["vph"]
            vph_text = f"{vph:g}" if isinstance(vph, (int, float)) else "-"
            print(
                f"{str(row['scene']):<14}{str(row['strategy']):<11}{vph_text:>7}"
                f"{speed_text:>10}{wait_text:>9}{rate_text:>8}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
