"""Create the peak-hour + bus preset from scenes/single_tls.

Run from the repository root:
    python demo/create_peak_bus.py

The script only reads scenes/single_tls and writes scenes/peak_bus.  Existing
output is preserved unless --force is supplied.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import xml.etree.ElementTree as ET
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCENES_DIR = ROOT / "scenes"
SOURCE_DIR = SCENES_DIR / "single_tls"
TARGET_DIR = SCENES_DIR / "peak_bus"


def _assert_inside(path: Path, parent: Path) -> None:
    """Reject accidental writes outside the intended scenes directory."""
    path.resolve().relative_to(parent.resolve())


def _write_routes(path: Path) -> None:
    """Write four 1200-vph car streams and three 300-second bus streams."""
    routes = ET.Element("routes")

    ET.SubElement(
        routes,
        "vType",
        {
            "id": "car",
            "vClass": "passenger",
            "length": "5.00",
            "minGap": "2.50",
            "maxSpeed": "13.89",
            "accel": "2.6",
            "decel": "4.5",
            "sigma": "0.5",
        },
    )
    ET.SubElement(
        routes,
        "vType",
        {
            "id": "bus",
            "vClass": "bus",
            "length": "12.00",
            "minGap": "3.00",
            "maxSpeed": "13.89",
            "accel": "1.2",
            "decel": "3.0",
            "sigma": "0.5",
        },
    )

    car_routes = {
        "W_E": ("left0A0", "A0right0"),
        "E_W": ("right0A0", "A0left0"),
        "S_N": ("bottom0A0", "A0top0"),
        "N_S": ("top0A0", "A0bottom0"),
    }
    for flow_id, (source, destination) in car_routes.items():
        ET.SubElement(
            routes,
            "flow",
            {
                "id": flow_id,
                "type": "car",
                "begin": "0",
                "end": "600",
                "vehsPerHour": "1200",
                "from": source,
                "to": destination,
                "departLane": "best",
                "departSpeed": "max",
            },
        )

    # One service on each movement; period=300 means departures at 0 and 300 s
    # during the default 600-second run.
    bus_routes = {
        "bus_straight": ("top0A0", "A0bottom0"),
        "bus_left": ("left0A0", "A0bottom0"),
        "bus_right": ("right0A0", "A0top0"),
    }
    for flow_id, (source, destination) in bus_routes.items():
        ET.SubElement(
            routes,
            "flow",
            {
                "id": flow_id,
                "type": "bus",
                "begin": "0",
                "end": "600",
                "period": "300",
                "from": source,
                "to": destination,
                "departLane": "best",
                "departSpeed": "max",
            },
        )

    ET.indent(routes, space="    ")
    ET.ElementTree(routes).write(path, encoding="UTF-8", xml_declaration=True)


def _write_scene_metadata(path: Path) -> None:
    metadata = json.loads(path.read_text(encoding="utf-8"))
    metadata.update(
        {
            "id": "peak_bus",
            "name": "早高峰 + 公交优先场景",
            "net": "scenes/peak_bus/net.net.xml",
            "routes": "scenes/peak_bus/routes.rou.xml",
            "cfg": "scenes/peak_bus/sim.sumocfg",
            "description": "单路口早高峰场景：四个方向各 1200 veh/h 小汽车，并设置直行、左转、右转三条公交线路，每 300 秒发车。",
            "default_params": {
                "routes": {"mode": "vph", "vph": 1200, "bus_period_s": 300, "seed": 42},
                "run": {"duration_s": 600},
            },
            "vehicle_types": {
                "car": {"length_m": 5.0, "accel_mps2": 2.6, "decel_mps2": 4.5},
                "bus": {"length_m": 12.0, "accel_mps2": 1.2, "decel_mps2": 3.0},
            },
            "bus_routes": [
                {"id": "bus_straight", "from": "top0A0", "to": "A0bottom0", "period_s": 300},
                {"id": "bus_left", "from": "left0A0", "to": "A0bottom0", "period_s": 300},
                {"id": "bus_right", "from": "right0A0", "to": "A0top0", "period_s": 300},
            ],
        }
    )
    path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def create_peak_bus(force: bool = False) -> Path:
    if not SOURCE_DIR.is_dir():
        raise FileNotFoundError(f"source scene not found: {SOURCE_DIR}")
    _assert_inside(TARGET_DIR, SCENES_DIR)
    if TARGET_DIR.exists():
        if not force:
            raise FileExistsError(
                f"target already exists: {TARGET_DIR}; rerun with --force to replace it"
            )
        shutil.rmtree(TARGET_DIR)

    shutil.copytree(SOURCE_DIR, TARGET_DIR)
    _write_routes(TARGET_DIR / "routes.rou.xml")
    _write_scene_metadata(TARGET_DIR / "scene.json")
    return TARGET_DIR


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true", help="replace scenes/peak_bus if it exists")
    args = parser.parse_args()
    try:
        target = create_peak_bus(force=args.force)
    except (OSError, ET.ParseError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"Created {target}")
    print(f"  routes: {target / 'routes.rou.xml'}")
    print(f"  metadata: {target / 'scene.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
