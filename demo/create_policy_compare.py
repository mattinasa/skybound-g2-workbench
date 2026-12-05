"""Create the 2x2 policy-before and policy-after presets.

Run from the repository root:
    python demo/create_policy_compare.py

The after network is rebuilt with SUMO netconvert from node/edge XML extracted
from single_test/net.net.xml.  netconvert writes all junction internals and
connection tags, including the new diagonal shortcut.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
DEMO_DIR = ROOT / "demo"
SCENES_DIR = ROOT / "scenes"
SOURCE_DIR = SCENES_DIR / "single_test"
BEFORE_DIR = SCENES_DIR / "policy_before"
AFTER_DIR = SCENES_DIR / "policy_after"
NEW_EDGES = ("B0A1_policy", "A1B0_policy")
SHORTCUT_SPEED = "20.0"  # m/s; a designed urban bypass with a higher design speed


def _sumo_tool(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    sumo_home = Path(str(__import__("os").environ.get("SUMO_HOME", "")))
    for candidate in (sumo_home / "bin" / f"{name}.exe", sumo_home / "bin" / name):
        if candidate.is_file():
            return str(candidate)
    raise FileNotFoundError(f"找不到 SUMO 工具 {name}，请确认 SUMO_HOME 或 PATH")


def _copy_target(target: Path, force: bool) -> None:
    if target.exists():
        if not force:
            raise FileExistsError(f"目标已存在: {target}; 使用 --force 重建")
        shutil.rmtree(target)
    target.resolve().relative_to(SCENES_DIR.resolve())
    shutil.copytree(SOURCE_DIR, target)


def _tag(element: ET.Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _rewrite_routes(path: Path) -> None:
    tree = ET.parse(path)
    root = tree.getroot()
    flows = [element for element in root if _tag(element) == "flow"]
    if not flows:
        raise ValueError(f"车流文件没有 flow: {path}")
    for flow in flows:
        flow.set("vehsPerHour", "800")
    ET.indent(root, space="    ")
    tree.write(path, encoding="UTF-8", xml_declaration=True)


def _rewrite_cfg(path: Path) -> None:
    tree = ET.parse(path)
    root = tree.getroot()
    output = next((child for child in root if _tag(child) == "output"), None)
    if output is None:
        output = ET.SubElement(root, "output")
    existing = {_tag(child) for child in output}
    if "summary-output" not in existing:
        ET.SubElement(output, "summary-output", {"value": "summary.xml"})
    if "tripinfo-output" not in existing:
        ET.SubElement(output, "tripinfo-output", {"value": "tripinfo.xml"})
    ET.indent(root, space="    ")
    tree.write(path, encoding="UTF-8", xml_declaration=True)


def _source_graph(source_net: Path) -> tuple[ET.Element, ET.Element]:
    root = ET.parse(source_net).getroot()
    nodes = ET.Element("nodes")
    for junction in root:
        if _tag(junction) != "junction" or junction.get("id", "").startswith(":"):
            continue
        attrs = {
            "id": junction.get("id", ""),
            "x": junction.get("x", "0"),
            "y": junction.get("y", "0"),
            "type": junction.get("type", "priority"),
        }
        if junction.get("fringe"):
            attrs["fringe"] = junction.get("fringe", "")
        ET.SubElement(nodes, "node", attrs)

    edges = ET.Element("edges")
    for edge in root:
        if _tag(edge) != "edge" or edge.get("function") == "internal":
            continue
        lanes = [child for child in edge if _tag(child) == "lane"]
        if not edge.get("from") or not edge.get("to") or not lanes:
            continue
        ET.SubElement(
            edges,
            "edge",
            {
                "id": edge.get("id", ""),
                "from": edge.get("from", ""),
                "to": edge.get("to", ""),
                "priority": edge.get("priority", "-1"),
                "numLanes": str(len(lanes)),
                "speed": lanes[0].get("speed", "13.89"),
            },
        )

    # The lower-right to upper-left diagonal is useful for the default
    # A0B0 -> A1A0 demand: it bypasses B0B1 + B1A1.
    ET.SubElement(
        edges,
        "edge",
        {"id": "B0A1_policy", "from": "B0", "to": "A1", "priority": "0", "numLanes": "2", "speed": SHORTCUT_SPEED},
    )
    ET.SubElement(
        edges,
        "edge",
        {"id": "A1B0_policy", "from": "A1", "to": "B0", "priority": "0", "numLanes": "2", "speed": SHORTCUT_SPEED},
    )
    return nodes, edges


def _shortcut_connections() -> ET.Element:
    """Force both lanes to feed and leave the new shortcut.

    netconvert's geometry-only connection builder assigns the sharp left turn
    from A0B0 to only one lane.  At high demand that silently turns a two-lane
    edge into a one-lane bottleneck.  These explicit connections preserve both
    lanes through the policy movement while netconvert still creates the
    internal junction links and conflict metadata.
    """
    connections = ET.Element("connections")
    for lane in (0, 1):
        ET.SubElement(
            connections,
            "connection",
            {
                "from": "A0B0",
                "to": "B0A1_policy",
                "fromLane": str(lane),
                "toLane": str(lane),
            },
        )
        ET.SubElement(
            connections,
            "connection",
            {
                "from": "B0A1_policy",
                "to": "A1A0",
                "fromLane": str(lane),
                "toLane": str(lane),
            },
        )
    return connections


def _build_after_net(source_net: Path, target_net: Path) -> None:
    nodes, edges = _source_graph(source_net)
    with tempfile.TemporaryDirectory(prefix="policy_net_", dir=str(DEMO_DIR)) as tmp:
        tmp_dir = Path(tmp)
        nodes_path = tmp_dir / "policy.nod.xml"
        edges_path = tmp_dir / "policy.edg.xml"
        connections_path = tmp_dir / "policy.con.xml"
        ET.indent(nodes, space="    ")
        ET.indent(edges, space="    ")
        connections = _shortcut_connections()
        ET.indent(connections, space="    ")
        ET.ElementTree(nodes).write(nodes_path, encoding="UTF-8", xml_declaration=True)
        ET.ElementTree(edges).write(edges_path, encoding="UTF-8", xml_declaration=True)
        ET.ElementTree(connections).write(
            connections_path, encoding="UTF-8", xml_declaration=True
        )
        command = [
            _sumo_tool("netconvert"),
            "--node-files", str(nodes_path),
            "--edge-files", str(edges_path),
            "--connection-files", str(connections_path),
            "--output-file", str(target_net),
            "--no-turnarounds", "true",
            # The source net was generated with limitTurnSpeed=5.50.  That
            # legacy value makes the new diagonal's 135-degree turns crawl;
            # the policy scenario allows a normal urban lateral acceleration.
            "--junctions.limit-turn-speed", "100",
        ]
        completed = subprocess.run(command, cwd=str(ROOT), capture_output=True, text=True)
        if completed.returncode != 0:
            raise RuntimeError(
                "netconvert 失败:\n" + (completed.stderr or completed.stdout or "无日志")
            )

    generated = ET.parse(target_net).getroot()
    edge_ids = {
        e.get("id") for e in generated if _tag(e) == "edge" and e.get("id")
    }
    if not set(NEW_EDGES).issubset(edge_ids):
        raise RuntimeError("生成的 after 路网缺少新增 diagonal edge")
    connections = [e for e in generated if _tag(e) == "connection"]
    for edge_id in NEW_EDGES:
        if not any(c.get("from") == edge_id or c.get("to") == edge_id for c in connections):
            raise RuntimeError(f"新增 edge {edge_id} 没有对应 connection")
    for lane in ("0", "1"):
        if not any(
            c.get("from") == "A0B0"
            and c.get("to") == "B0A1_policy"
            and c.get("fromLane") == lane
            and c.get("toLane") == lane
            for c in connections
        ):
            raise RuntimeError(f"A0B0 到 B0A1_policy 缺少车道 {lane} 的 connection")
        if not any(
            c.get("from") == "B0A1_policy"
            and c.get("to") == "A1A0"
            and c.get("fromLane") == lane
            and c.get("toLane") == lane
            for c in connections
        ):
            raise RuntimeError(f"B0A1_policy 到 A1A0 缺少车道 {lane} 的 connection")


def _edge_metadata(net_path: Path) -> list[dict[str, Any]]:
    root = ET.parse(net_path).getroot()
    result: list[dict[str, Any]] = []
    for edge in root:
        if _tag(edge) != "edge" or edge.get("function") == "internal":
            continue
        lanes = [child for child in edge if _tag(child) == "lane"]
        if not edge.get("id") or not lanes:
            continue
        first = lanes[0]
        item: dict[str, Any] = {
            "id": edge.get("id"),
            "from": edge.get("from"),
            "to": edge.get("to"),
            "lanes": len(lanes),
            "speed_ms": float(first.get("speed", "13.89")),
            "length_m": float(first.get("length", "0")),
            "name": None,
        }
        result.append(item)
    return result


def _write_scene_metadata(target: Path, scene_id: str, name: str, description: str) -> None:
    scene = json.loads((SOURCE_DIR / "scene.json").read_text(encoding="utf-8"))
    net_path = target / "single.net.xml"
    scene.update(
        {
            "id": scene_id,
            "name": name,
            "net": f"scenes/{scene_id}/single.net.xml",
            "routes": f"scenes/{scene_id}/single.rou.xml",
            "cfg": f"scenes/{scene_id}/single.sumocfg",
            "description": description,
            "default_params": {
                "routes": {"mode": "vph", "vph": 800, "seed": 42},
                "run": {"duration_s": 600},
            },
            "cfg_outputs": ["summary", "tripinfo"],
            "warnings": [
                warning for warning in scene.get("warnings", [])
                if "tripinfo-output" not in warning
            ],
        }
    )
    edges = _edge_metadata(net_path)
    scene["edges"] = edges
    scene["edge_count"] = len(edges)
    scene["junction_count"] = sum(
        1 for element in ET.parse(net_path).getroot()
        if _tag(element) == "junction" and not element.get("id", "").startswith(":")
    )
    (target / "scene.json").write_text(
        json.dumps(scene, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def create_policy_compare(force: bool = False) -> dict[str, Path]:
    if not SOURCE_DIR.is_dir():
        raise FileNotFoundError(f"找不到源场景: {SOURCE_DIR}")
    _copy_target(BEFORE_DIR, force)
    _copy_target(AFTER_DIR, force)

    for target in (BEFORE_DIR, AFTER_DIR):
        _rewrite_routes(target / "single.rou.xml")
        _rewrite_cfg(target / "single.sumocfg")

    _write_scene_metadata(
        BEFORE_DIR,
        "policy_before",
        "2x2现状对比",
        "2x2 网格现状场景，保持原有路网，车流为 800 veh/h。",
    )
    _build_after_net(SOURCE_DIR / "single.net.xml", AFTER_DIR / "single.net.xml")
    _write_scene_metadata(
        AFTER_DIR,
        "policy_after",
        "2x2新开支路",
        "2x2 网格政策场景，在 B0 与 A1 之间新增双向对角支路，车流为 800 veh/h。",
    )
    return {"before": BEFORE_DIR, "after": AFTER_DIR}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true", help="替换两个目标场景")
    args = parser.parse_args()
    try:
        targets = create_policy_compare(force=args.force)
    except (OSError, ValueError, ET.ParseError, RuntimeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"Created {targets['before']}")
    print(f"Created {targets['after']}; new edges: {', '.join(NEW_EDGES)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
