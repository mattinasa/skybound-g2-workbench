"""Generate a scene package (scene.json + index.json) from SUMO files.

Run:
    python tools/make_scene.py --net path/to/net.xml --id my_scene --name "中文名"
    python tools/make_scene.py --net ... --routes path/to/routes.xml --cfg path/to/sim.sumocfg

Output:
    scenes/<id>/net.net.xml        (copied)
    scenes/<id>/routes.rou.xml     (copied, if --routes given)
    scenes/<id>/sim.sumocfg        (copied, if --cfg given)
    scenes/<id>/scene.json
    scenes/index.json              (merged)

Why a script instead of hand-written JSON: 场景描述、路网、路线三处一旦手写就会不一致。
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


# ---------------------------------------------------------------- net 解析

def _junctions(root):
    out = {}
    for j in root.findall("junction"):
        if j.get("type") == "internal" or (j.get("id") or "").startswith(":"):
            continue
        try:
            out[j.get("id")] = (float(j.get("x")), float(j.get("y")))
        except (TypeError, ValueError):
            continue
    return out


def _edge_record(e):
    """车道信息在 <lane> 子元素上，不在 <edge> 属性上（netgenerate 不写 numLanes）。"""
    lanes = e.findall("lane")
    speeds = [float(l.get("speed")) for l in lanes if l.get("speed")]
    lengths = [float(l.get("length")) for l in lanes if l.get("length")]
    return {
        "id": e.get("id"),
        "from": e.get("from"),
        "to": e.get("to"),
        "lanes": len(lanes) or int(e.get("numLanes") or 1),
        "speed_ms": max(speeds) if speeds else float(e.get("speed") or 0),
        "length_m": max(lengths) if lengths else 0.0,
        "name": e.get("name") or None,
    }


def _center(junctions):
    xs = [c[0] for c in junctions.values()]
    ys = [c[1] for c in junctions.values()]
    return ((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2)


def _dist(point, center):
    return ((point[0] - center[0]) ** 2 + (point[1] - center[1]) ** 2) ** 0.5


def _pos_label(jid, junctions):
    xs = [c[0] for c in junctions.values()]
    ys = [c[1] for c in junctions.values()]
    x, y = junctions[jid]
    mx, my = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
    tol = 1e-6
    ns = "南" if y < my - tol else ("北" if y > my + tol else "")
    ew = "西" if x < mx - tol else ("东" if x > mx + tol else "")
    return (ew + ns) or "中心"


def _travel(dx, dy):
    if abs(dx) >= abs(dy):
        return "东行" if dx > 0 else "西行"
    return "北行" if dy > 0 else "南行"


def _geometric_entries(edges, junctions):
    """几何法：从边界驶向中心方向的边。对无内核的 2x2 环网会失效，故只作补充。"""
    center = _center(junctions)
    xs = [c[0] for c in junctions.values()]
    ys = [c[1] for c in junctions.values()]
    eps = 1e-6

    def perimeter(j):
        x, y = junctions[j]
        return (
            abs(x - min(xs)) < eps or abs(x - max(xs)) < eps
            or abs(y - min(ys)) < eps or abs(y - max(ys)) < eps
        )

    res = []
    for rec in edges:
        f, t = rec["from"], rec["to"]
        if f not in junctions or t not in junctions:
            continue
        if not perimeter(f):
            continue
        if _dist(junctions[t], center) < _dist(junctions[f], center) - eps:
            res.append(rec["id"])
    return res


def _geometric_exits(edges, junctions):
    """几何法：从内侧驶向边界的边（入口的反向）。"""
    center = _center(junctions)
    xs = [c[0] for c in junctions.values()]
    ys = [c[1] for c in junctions.values()]
    eps = 1e-6

    def perimeter(j):
        x, y = junctions[j]
        return (
            abs(x - min(xs)) < eps or abs(x - max(xs)) < eps
            or abs(y - min(ys)) < eps or abs(y - max(ys)) < eps
        )

    res = []
    for rec in edges:
        f, t = rec["from"], rec["to"]
        if f not in junctions or t not in junctions:
            continue
        if not perimeter(t):
            continue
        if _dist(junctions[f], center) < _dist(junctions[t], center) - eps:
            res.append(rec["id"])
    return res


# ---------------------------------------------------------------- 需求解析

def _read_cfg(path):
    info = {"end_s": None, "net": None, "routes": None, "outputs": []}
    root = ET.parse(path).getroot()

    def val(tag):
        n = root.find(f".//{tag}")
        return n.get("value") if n is not None else None

    end = val("end")
    info["end_s"] = int(float(end)) if end not in (None, "") else None
    info["net"] = val("net-file")
    info["routes"] = val("route-files")
    for tag, key in (("summary-output", "summary"), ("tripinfo-output", "tripinfo"),
                     ("edgedata-output", "edgedata"), ("vehroute-output", "vehroute")):
        if val(tag):
            info["outputs"].append(key)
    return info


def _read_routes(path):
    root = ET.parse(path).getroot()
    from_edges, to_edges, vph = [], [], []
    total = 0
    for node in root.findall("flow") + root.findall("vehicle") + root.findall("trip"):
        f, t = node.get("from"), node.get("to")
        if f and f not in from_edges:
            from_edges.append(f)
        if t and t not in to_edges:
            to_edges.append(t)
        if node.get("vehsPerHour"):
            vph.append(float(node.get("vehsPerHour")))
        if node.get("number"):
            total += int(node.get("number"))
    return {"from_edges": from_edges, "to_edges": to_edges,
            "vph": vph, "flows": total or None}


# ---------------------------------------------------------------- 组装

def build(net_path, scene_id, name, routes_path=None, cfg_path=None,
          default_flows=600, default_seconds=600):
    root = ET.parse(net_path).getroot()
    junctions = _junctions(root)
    edges = [_edge_record(e) for e in root.findall("edge")
             if e.get("function") != "internal"]
    by_id = {e["id"]: e for e in edges}

    cfg = _read_cfg(cfg_path) if cfg_path else {"end_s": None, "outputs": [], "routes": None}
    dem = _read_routes(routes_path) if routes_path else {
        "from_edges": [], "to_edges": [], "vph": [], "flows": None}

    # 入口优先取需求文件里的 from 边（这是"真实入口"），几何法只作为补充候选
    entry_ids = [i for i in dem["from_edges"] if i in by_id]
    exit_ids = [i for i in dem["to_edges"] if i in by_id]
    entry_ids += [i for i in _geometric_entries(edges, junctions) if i not in entry_ids]
    exit_ids += [i for i in _geometric_exits(edges, junctions) if i not in exit_ids]

    def rec(eid, primary, kind):
        r = dict(by_id[eid])
        f, t = r["from"], r["to"]
        side_j = f if kind == "entry" else t
        r["label"] = f"{_pos_label(side_j, junctions)}侧{'入口' if kind == 'entry' else '出口'}"
        r["side"] = _pos_label(side_j, junctions)
        r["travel"] = _travel(junctions[t][0] - junctions[f][0],
                              junctions[t][1] - junctions[f][1])
        r["primary"] = primary
        return r

    entries = [rec(i, i in dem["from_edges"], "entry") for i in entry_ids]
    exits = [rec(i, i in dem["to_edges"], "exit") for i in exit_ids]

    duration = cfg["end_s"] or default_seconds
    if dem["vph"]:
        demand = {"mode": "vph", "vph": int(dem["vph"][0]), "seed": 42}
    elif dem["flows"]:
        demand = {"mode": "flows", "flows": dem["flows"], "seed": 42}
    else:
        demand = {"mode": "flows", "flows": default_flows, "seed": 42}

    warnings = []
    if not any(e.get("name") for e in edges):
        warnings.append("所有边都没有 name 属性：只能用 edge id 引用，不能用街道名。")
    if cfg_path and "tripinfo" not in cfg["outputs"]:
        warnings.append("cfg 未配置 tripinfo-output：平均速度/行程时间指标无法计算，需补输出。")
    if not routes_path:
        warnings.append("未提供 routes 文件：只能随机生成车流，无法复现指定起终点。")

    scene = {
        "schema_version": 1,
        "id": scene_id,
        "name": name,
        "type": "preset",
        "net": f"scenes/{scene_id}/{os.path.basename(net_path)}",
        "routes": f"scenes/{scene_id}/{os.path.basename(routes_path)}" if routes_path else None,
        "cfg": f"scenes/{scene_id}/{os.path.basename(cfg_path)}" if cfg_path else None,
        "description": f"{len(junctions)} 个路口 / {len(edges)} 条边的 SUMO 路网。",
        "default_params": {
            "routes": demand,
            "run": {"duration_s": duration},
        },
        "param_ranges": {
            "vph": {"min": 1, "max": 3600, "unit": "veh/h"},
            "flows": {"min": 1, "max": 5000, "unit": "veh"},
            "duration_s": {"min": 60, "max": 7200, "unit": "s"},
            "seed": {"min": 0, "max": 999999},
        },
        "junction_count": len(junctions),
        "edge_count": len(edges),
        "cfg_outputs": cfg["outputs"],
        "warnings": warnings,
        "entry_edges": entries,
        "exit_edges": exits,
        "edges": edges,
    }

    scene_dir = os.path.join(SCENES_DIR, scene_id)
    os.makedirs(scene_dir, exist_ok=True)
    for src in (net_path, routes_path, cfg_path):
        if not src:
            continue
        dst = os.path.join(scene_dir, os.path.basename(src))
        if os.path.abspath(src) != os.path.abspath(dst):
            shutil.copyfile(src, dst)

    with open(os.path.join(scene_dir, "scene.json"), "w", encoding="utf-8") as f:
        json.dump(scene, f, ensure_ascii=False, indent=2)
        f.write("\n")

    index_path = os.path.join(SCENES_DIR, "index.json")
    index = {"schema_version": 1, "scenes": []}
    if os.path.isfile(index_path):
        with open(index_path, encoding="utf-8") as f:
            index = json.load(f)

    summary = {
        "id": scene_id,
        "name": name,
        "type": "preset",
        "scene": f"scenes/{scene_id}/scene.json",
        "net": scene["net"],
        "routes": scene["routes"],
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
    ap.add_argument("--routes")
    ap.add_argument("--cfg")
    ap.add_argument("--flows", type=int, default=600)
    ap.add_argument("--seconds", type=int, default=600)
    args = ap.parse_args()

    scene, index = build(args.net, args.id, args.name, args.routes, args.cfg,
                         args.flows, args.seconds)
    print(f"[ok] {scene['id']}: {scene['junction_count']} 路口 / {scene['edge_count']} 边 / "
          f"{len(scene['entry_edges'])} 入口 / {len(scene['exit_edges'])} 出口")
    print(f"     默认参数 {json.dumps(scene['default_params'], ensure_ascii=False)}")
    for w in scene["warnings"]:
        print(f"     [warn] {w}")
    print(f"[ok] index.json 共 {len(index['scenes'])} 个场景")


if __name__ == "__main__":
    main()
