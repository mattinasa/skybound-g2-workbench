"""T3 probe: read live vehicle positions and traffic-light states through TraCI."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "tools"))
from find_sumo import find_sumo_home  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--cfg",
        default=str(ROOT / "scenes" / "single_tls" / "sim.sumocfg"),
        help="SUMO configuration file",
    )
    parser.add_argument("--steps", type=int, default=20, help="number of simulation steps to record")
    parser.add_argument("--every", type=int, default=5, help="print one console sample every N steps")
    parser.add_argument("--gui", action="store_true", help="open SUMO-GUI instead of headless SUMO")
    parser.add_argument(
        "--output",
        default=str(ROOT / "runs" / "t3_probe" / "frames.jsonl"),
        help="JSONL output path",
    )
    return parser


def snapshot(traci, sim_time: float, scene_geometry: dict | None = None) -> dict:
    vehicle_ids = traci.vehicle.getIDList()
    vehicles = []
    for vehicle_id in vehicle_ids[:200]:
        x, y = traci.vehicle.getPosition(vehicle_id)
        vehicles.append(
            {
                "id": vehicle_id,
                "x": round(float(x), 3),
                "y": round(float(y), 3),
                "speed_ms": round(float(traci.vehicle.getSpeed(vehicle_id)), 3),
                "angle_deg": round(float(traci.vehicle.getAngle(vehicle_id)), 2),
            }
        )

    traffic_lights = []
    for tls_id in traci.trafficlight.getIDList():
        traffic_lights.append(
            {
                "id": tls_id,
                "phase": int(traci.trafficlight.getPhase(tls_id)),
                "state": traci.trafficlight.getRedYellowGreenState(tls_id),
            }
        )

    frame = {
        "time_s": round(float(sim_time), 3),
        "vehicle_count": len(vehicle_ids),
        "vehicles": vehicles,
        "traffic_lights": traffic_lights,
    }
    if scene_geometry is not None:
        frame["scene"] = scene_geometry
    return frame


def read_scene_geometry(traci) -> dict:
    lanes = {}
    for lane_id in traci.lane.getIDList():
        lanes[lane_id] = {
            "shape": [[round(float(x), 3), round(float(y), 3)] for x, y in traci.lane.getShape(lane_id)],
            "length_m": round(float(traci.lane.getLength(lane_id)), 3),
        }
    junctions = []
    for jid in traci.junction.getIDList():
        if jid.startswith(":"):
            continue
        x, y = traci.junction.getPosition(jid)
        junctions.append({"id": jid, "x": round(float(x), 3), "y": round(float(y), 3)})
    return {
        "lane_count": len(lanes),
        "lanes": lanes,
        "traffic_light_ids": list(traci.trafficlight.getIDList()),
        "junctions": junctions,
    }


def main() -> int:
    args = build_parser().parse_args()
    import traci

    sumo_home = Path(os.environ.get("SUMO_HOME") or find_sumo_home() or "")
    if not sumo_home.is_dir():
        print("ERROR: 未找到 SUMO。请设置 SUMO_HOME。", file=sys.stderr)
        return 2

    binary_name = "sumo-gui.exe" if args.gui and os.name == "nt" else "sumo.exe" if os.name == "nt" else "sumo"
    sumo_binary = sumo_home / "bin" / binary_name
    cfg = Path(args.cfg).resolve()
    output = Path(args.output).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)

    env = dict(os.environ)
    env["SUMO_HOME"] = str(sumo_home)
    env["PATH"] = str(sumo_home / "bin") + os.pathsep + env.get("PATH", "")
    os.environ.update(env)

    command = [
        str(sumo_binary),
        "-c",
        str(cfg),
        "--no-step-log",
        "true",
        "--summary-output",
        str(output.parent / "summary.xml"),
        "--tripinfo-output",
        str(output.parent / "tripinfo.xml"),
    ]

    frame_count = 0
    try:
        traci.start(command, label="t3_probe")
        geometry = read_scene_geometry(traci)
        with output.open("w", encoding="utf-8") as stream:
            for step in range(args.steps + 1):
                frame = snapshot(traci, traci.simulation.getTime(), geometry if step == 0 else None)
                stream.write(json.dumps(frame, ensure_ascii=False) + "\n")
                frame_count += 1
                if step % max(1, args.every) == 0:
                    states = ", ".join(
                        f"{item['id']}={item['state']}" for item in frame["traffic_lights"]
                    )
                    print(
                        f"t={frame['time_s']:.0f}s  车辆数={frame['vehicle_count']}  "
                        f"信号={states or '无'}"
                    )
                if step < args.steps:
                    traci.simulationStep()
    finally:
        try:
            traci.close()
        except Exception:
            pass

    print(f"OK: wrote {frame_count} frames to {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
