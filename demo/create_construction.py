"""Create the north-approach construction preset.

Run from the repository root:
    python demo/create_construction.py

The source package is copied first.  Only one lane on the north incoming edge
is slowed to 0.1 m/s, so the second lane remains available to traffic.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
SCENES_DIR = ROOT / "scenes"
SOURCE_DIR = SCENES_DIR / "single_tls"
TARGET_DIR = SCENES_DIR / "construction"

ET.register_namespace("xsi", "http://www.w3.org/2001/XMLSchema-instance")


def _assert_inside(path: Path, parent: Path) -> None:
    path.resolve().relative_to(parent.resolve())


def _find_north_incoming_edge(root: ET.Element) -> ET.Element:
    """Choose the external edge with the largest north-to-centre y delta."""
    junctions: dict[str, tuple[float, float]] = {}
    for element in root:
        if element.tag.rsplit("}", 1)[-1] != "junction":
            continue
        jid = element.get("id", "")
        if not jid or jid.startswith(":"):
            continue
        try:
            junctions[jid] = (float(element.get("x", "nan")), float(element.get("y", "nan")))
        except ValueError:
            continue

    candidates: list[tuple[float, float, ET.Element]] = []
    for edge in root:
        if edge.tag.rsplit("}", 1)[-1] != "edge" or edge.get("function") == "internal":
            continue
        source, target = edge.get("from"), edge.get("to")
        if source not in junctions or target not in junctions:
            continue
        delta_y = junctions[source][1] - junctions[target][1]
        if delta_y > 0:
            # Prefer the edge whose source junction is physically furthest
            # north.  This disambiguates top0A0 from the equally long
            # A0bottom0 edge in a symmetric intersection.
            candidates.append((junctions[source][1], delta_y, edge))
    if not candidates:
        raise ValueError("无法从路网几何中识别北进口边")
    candidates.sort(key=lambda pair: (pair[0], pair[1]), reverse=True)
    edge = candidates[0][2]
    lanes = [child for child in edge if child.tag.rsplit("}", 1)[-1] == "lane"]
    if len(lanes) < 2:
        raise ValueError(f"北进口边 {edge.get('id')} 少于两条车道，无法安全封闭一条")
    return edge


def _write_scene_metadata(path: Path, edge_id: str, lane_id: str) -> None:
    source_meta = json.loads((SOURCE_DIR / "scene.json").read_text(encoding="utf-8"))
    source_meta.update(
        {
            "id": "construction",
            "name": "北进口占道施工场景",
            "net": "scenes/construction/net.net.xml",
            "routes": "scenes/construction/routes.rou.xml",
            "cfg": "scenes/construction/sim.sumocfg",
            "description": "单路口北进口一条车道占道施工，保留另一条车道通行；车流保持 600 veh/h。",
            "default_params": {
                "routes": {"mode": "vph", "vph": 600, "seed": 42},
                "run": {"duration_s": 600},
            },
            "construction": {
                "edge_id": edge_id,
                "closed_lane_id": lane_id,
                "restriction": "speed=0.1 m/s",
                "open_lanes": 1,
            },
        }
    )
    path.write_text(json.dumps(source_meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def create_construction(force: bool = False) -> dict[str, Any]:
    if not SOURCE_DIR.is_dir():
        raise FileNotFoundError(f"找不到源场景: {SOURCE_DIR}")
    _assert_inside(TARGET_DIR, SCENES_DIR)
    if TARGET_DIR.exists():
        if not force:
            raise FileExistsError(f"目标已存在: {TARGET_DIR}; 使用 --force 重建")
        shutil.rmtree(TARGET_DIR)
    shutil.copytree(SOURCE_DIR, TARGET_DIR)

    source_net = SOURCE_DIR / "net.net.xml"
    target_net = TARGET_DIR / "net.net.xml"
    tree = ET.parse(source_net)
    root = tree.getroot()
    north_edge = _find_north_incoming_edge(root)
    lanes = [child for child in north_edge if child.tag.rsplit("}", 1)[-1] == "lane"]
    closed_lane = min(lanes, key=lambda lane: int(lane.get("index", "0")))
    closed_lane.set("speed", "0.1")
    tree.write(target_net, encoding="UTF-8", xml_declaration=True)

    _write_scene_metadata(
        TARGET_DIR / "scene.json",
        north_edge.get("id", ""),
        closed_lane.get("id", ""),
    )
    return {
        "target": TARGET_DIR,
        "edge_id": north_edge.get("id"),
        "closed_lane_id": closed_lane.get("id"),
        "open_lane_count": len(lanes) - 1,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true", help="replace scenes/construction")
    args = parser.parse_args()
    try:
        result = create_construction(force=args.force)
    except (OSError, ValueError, ET.ParseError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"Created {result['target']}")
    print(f"  north edge: {result['edge_id']}")
    print(f"  slowed lane: {result['closed_lane_id']} (speed=0.1 m/s)")
    print(f"  open lanes: {result['open_lane_count']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
