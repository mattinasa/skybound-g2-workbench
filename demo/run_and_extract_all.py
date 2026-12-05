"""Run construction and policy presets, then extract tripinfo metrics.

Run from the repository root:
    python demo/run_and_extract_all.py

Results are written to demo/presets/all_scenarios_results.json.  SUMO output
files stay inside each scene directory, while per-run logs are kept below
demo/presets/logs.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
SCENES_DIR = ROOT / "scenes"
OUTPUT_DIR = ROOT / "demo" / "presets"
LOG_DIR = OUTPUT_DIR / "logs"
RESULT_PATH = OUTPUT_DIR / "all_scenarios_results.json"
SCENARIOS = (
    ("construction", "北进口占道施工场景"),
    ("policy_before", "2x2现状对比"),
    ("policy_after", "2x2新开支路"),
)


def _sumo() -> str:
    found = shutil.which("sumo")
    if found:
        return found
    sumo_home = Path(os.environ.get("SUMO_HOME", ""))
    for candidate in (sumo_home / "bin" / "sumo.exe", sumo_home / "bin" / "sumo"):
        if candidate.is_file():
            return str(candidate)
    raise FileNotFoundError("找不到 sumo，请确认 SUMO_HOME 或 PATH")


def _tag(element: ET.Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _read_tripinfo(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"SUMO 没有生成 tripinfo.xml: {path}")
    root = ET.parse(path).getroot()
    trips = [element for element in root if _tag(element) == "tripinfo"]
    if not trips:
        return {
            "completed_vehicles": 0,
            "average_speed_mps": 0.0,
            "average_speed_kmh": 0.0,
            "average_waiting_time_s": 0.0,
            "total_route_length_m": 0.0,
            "total_duration_s": 0.0,
        }

    total_length = sum(float(item.get("routeLength", "0")) for item in trips)
    total_duration = sum(float(item.get("duration", "0")) for item in trips)
    total_waiting = sum(float(item.get("waitingTime", "0")) for item in trips)
    count = len(trips)
    average_speed = total_length / total_duration if total_duration > 0 else 0.0
    return {
        "completed_vehicles": count,
        "average_speed_mps": round(average_speed, 6),
        "average_speed_kmh": round(average_speed * 3.6, 6),
        "average_waiting_time_s": round(total_waiting / count, 6),
        "total_route_length_m": round(total_length, 6),
        "total_duration_s": round(total_duration, 6),
    }


def _run_one(scene_id: str, label: str, sumo_path: str) -> dict[str, Any]:
    scene_dir = SCENES_DIR / scene_id
    cfg = scene_dir / ("sim.sumocfg" if scene_id == "construction" else "single.sumocfg")
    tripinfo = scene_dir / "tripinfo.xml"
    summary = scene_dir / "summary.xml"
    if not scene_dir.is_dir() or not cfg.is_file():
        raise FileNotFoundError(f"场景或配置不存在: {scene_dir}, {cfg}")
    for stale in (tripinfo, summary):
        if stale.exists():
            stale.unlink()

    command = [sumo_path, "-c", str(cfg), "--seed", "42", "--no-step-log", "true"]
    completed = subprocess.run(
        command,
        cwd=str(scene_dir),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    log_path = LOG_DIR / f"{scene_id}.log"
    log_path.write_text(
        (completed.stdout or "") + ("\n" + completed.stderr if completed.stderr else ""),
        encoding="utf-8",
    )
    if completed.returncode != 0:
        tail = (completed.stderr or completed.stdout or "")[-4000:]
        raise RuntimeError(f"SUMO 运行失败 ({scene_id})，日志: {log_path}\n{tail}")

    metrics = _read_tripinfo(tripinfo)
    return {
        "id": scene_id,
        "name": label,
        "scene_dir": f"scenes/{scene_id}",
        "config": str(cfg.relative_to(ROOT)),
        "tripinfo": str(tripinfo.relative_to(ROOT)),
        "log": str(log_path.relative_to(ROOT)),
        "metrics": metrics,
    }


def run_all() -> dict[str, Any]:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    sumo_path = _sumo()
    results = [_run_one(scene_id, label, sumo_path) for scene_id, label in SCENARIOS]
    data = {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "metric_definitions": {
            "average_speed_mps": "sum(routeLength) / sum(duration)",
            "average_waiting_time_s": "sum(waitingTime) / completed_vehicles",
            "completed_vehicles": "tripinfo.xml 中 tripinfo 元素数量",
        },
        "scenarios": results,
    }
    RESULT_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return data


def main() -> int:
    try:
        data = run_all()
    except (OSError, ValueError, ET.ParseError, RuntimeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"Wrote {RESULT_PATH}")
    for item in data["scenarios"]:
        metrics = item["metrics"]
        print(
            f"  {item['id']}: completed={metrics['completed_vehicles']}, "
            f"speed={metrics['average_speed_kmh']:.2f} km/h, "
            f"waiting={metrics['average_waiting_time_s']:.2f} s"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
