"""Generate a scene package (scene.json + index.json) from a SUMO net file.

Run:
    python tools/make_scene.py --net runs/session_chat/net.net.xml \
        --id preset_grid3x3 --name "3x3 预设网格路口"

Output:
    scenes/<id>/net.net.xml
    scenes/<id>/scene.json
    scenes/index.json          (merged)

Why this script exists: 场景包格式必须只有一个产出源头，手写容易三处不一致。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import xml.etree.ElementTree as ET
from datetime import date

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCENES_DIR = os.path.join(ROOT, "scenes")


def _junction_coords(root: ET.Element) -> dict[str, tuple[float, float]]:
    coords = {}
    for j in root.findall("junction"):
        if j.get("type") in ("internal",):
            continue
        try:
            coords[j.get("id")] = (float(j.get("x")), float(j.get("y")))
        except (TypeError, ValueError):
            continue
    return coords


def _is_perimeter(jid: str, coords: dict[str, tuple[float, float]]) -> bool:
    xs = [c[0] for c in coords.values()]
    ys = [c[1] for c in coords.values()]
    x, y = coords[jid]
    eps = 1e-6
    return (
        abs(x - min(xs)) < eps
        or abs(x - max(xs)) < eps
        or abs(y - min(ys)) < eps
        or abs(y - max(ys)) < eps
    )


def _dist_to_center(jid: str, coords: dict[str, tuple[float, float]]) -> float:
    xs = [c[0] for c in coords.values()]
    ys = [c[1] for c in coords.values()]
    cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
    x, y = coords[jid]
    return ((x - cx) ** 2 + (y - cy) ** 2) ** 0.5


def _center_junction(coords):
    """离几何中心最近的路口，作为"主入口都指向它"的判据。"""
    return min(coords, key=lambda j: _dist_to_center(j, coords))


def _pos_label(jid: str, coords) -> str:
    """把路口坐标量化成中文方位：西南 / 南 / 东北 …"""
    xs = [c[0] for c in coords.values()]
    ys = [c[1] for c in coords.values()]
    x, y = coords[jid]
    mx, my = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
    tol = 1e-6
    ns = "南" if y < my - tol else ("北" if y > my + tol else "")
    ew = "西" if x < mx - tol else ("东" if x > mx + tol else "")
    return (ew + ns) if (ew + ns) else "中心"


def _travel_label(dx: float, dy: float) -> str:
    if abs(dx) >= abs(dy):
        return "东行" if dx > 0 else "西行"
    return "北行" if dy > 0 else "南行"


def _edge_kind(e: ET.Element, coords, center: str) -> str:
    """entry = 从边界驶向中心方向的边；exit = 从内侧驶向边界的边。"""
    frm, to = e.get("from"), e.get("to")
    if frm not in coords or to not in coords:
        return "normal"
    fp, tp = _is_perimeter(frm, coords), _is_perimeter(to, coords)
    d_from, d_to = _dist_to_center(frm, coords), _dist_to_center(to, coords)
    if fp and d_to < d_from - 1e-6:
        return "entry"
    if tp and d_to > d_from + 1e-6:
        return "exit"
    return "normal"


def build(net_path: str, scene_id: str, name: str, default_flows: int, default_seconds: int):
    root = ET.parse(net_path).getroot()
    coords = _junction_coords(root)
    center = _center_junction(coords)

    edges = [e for e in root.findall("edge") if e.get("function") != "internal"]
    entries, exits = [], []
    for e in edges:
        kind = _edge_kind(e, coords, center)
        if kind == "normal":
            continue
        frm, to = e.get("from"), e.get("to")
        fx, fy = coords[frm]
        tx, ty = coords[to]
        rec = {
            "id": e.get("id"),
            "from": frm,
            "to": to,
            "lanes": int(e.get("numLanes", 1) or 1),
            "speed_ms": float(e.get("speed", 0) or 0),
            "travel": _travel_label(tx - fx, ty - fy),
            "primary": to == center if kind == "entry" else frm == center,
        }
        if kind == "entry":
            rec["label"] = f"{_pos_label(frm, coords)}侧入口"
            rec["side"] = _pos_label(frm, coords)
            entries.append(rec)
        else:
            rec["label"] = f"{_pos_label(to, coords)}侧出口"
            rec["side"] = _pos_label(to, coords)
            exits.append(rec)

    entries.sort(key=lambda r: (not r["primary"], r["id"]))
    exits.sort(key=lambda r: (not r["primary"], r["id"]))

    scene = {
        "schema_version": 1,
        "id": scene_id,
        "name": name,
        "type": "preset",
        "net": f"scenes/{scene_id}/net.net.xml",
        "routes": None,
        "description": "离线生成的 3x3 网格路口；边没有街道名（name 属性为空），只能按 edge id 引用。",
        "default_params": {
            "routes": {"mode": "flows", "flows": default_flows, "seed": 42},
            "run": {"duration_s": default_seconds},
        },
        "param_ranges": {
            "flows": {"min": 1, "max": 5000, "unit": "veh", "desc": "仿真期间发出的总车辆数"},
            "vph": {"min": 1, "max": 3600, "unit": "veh/h", "desc": "入口小时流量（需指定入口边）"},
            "duration_s": {"min": 60, "max": 7200, "unit": "s", "desc": "仿真时长"},
            "seed": {"min": 0, "max": 999999, "desc": "随机种子，固定后结果可复现"},
        },
        "junction_count": len(coords),
        "edge_count": len(edges),
        "entry_edges": entries,
        "exit_edges": exits,
    }

    scene_dir = os.path.join(SCENES_DIR, scene_id)
    os.makedirs(scene_dir, exist_ok=True)
    dst_net = os.path.join(scene_dir, "net.net.xml")
    if os.path.abspath(net_path) != os.path.abspath(dst_net):
        shutil.copyfile(net_path, dst_net)

    with open(os.path.join(scene_dir, "scene.json"), "w", encoding="utf-8") as f:
        json.dump(scene, f, ensure_ascii=False, indent=2)

    index_path = os.path.join(SCENES_DIR, "index.json")
    if os.path.isfile(index_path):
        with open(index_path, encoding="utf-8") as f:
            index = json.load(f)
    else:
        index = {"schema_version": 1, "scenes": []}

    summary = {
        "id": scene_id,
        "name": name,
        "type": "preset",
        "scene": f"scenes/{scene_id}/scene.json",
        "net": f"scenes/{scene_id}/net.net.xml",
        "default_params": scene["default_params"],
        "description": scene["description"],
    }
    index["scenes"] = [s for s in index["scenes"] if s["id"] != scene_id] + [summary]
    index["updated_at"] = date.today().isoformat()

    with open(index_path, "w", encoding="utf-8") as f:
        json.dump(index, f, ensure_ascii=False, indent=2)
        f.write("\n")

    return scene, index


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--net", required=True)
    ap.add_argument("--id", required=True)
    ap.add_argument("--name", required=True)
    ap.add_argument("--flows", type=int, default=600)
    ap.add_argument("--seconds", type=int, default=600)
    args = ap.parse_args()

    scene, index = build(args.net, args.id, args.name, args.flows, args.seconds)
    print(f"[ok] 场景 {scene['id']}: {scene['edge_count']} 条边, "
          f"{len(scene['entry_edges'])} 个入口, {len(scene['exit_edges'])} 个出口")
    for e in scene["entry_edges"][:6]:
        print(f"     入口 {e['id']:<8} {e['label']}")
    print(f"[ok] 索引 {os.path.join('scenes', 'index.json')} 共 {len(index['scenes'])} 个场景")


if __name__ == "__main__":
    main()
