"""Validate and register policy_before/policy_after in scenes/index.json."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
SCENES_DIR = ROOT / "scenes"
INDEX_PATH = SCENES_DIR / "index.json"
SCENE_IDS = ("policy_before", "policy_after")
NEW_EDGES = {"B0A1_policy", "A1B0_policy"}


def _tag(element: ET.Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _path(raw: Any, field: str) -> Path:
    if not isinstance(raw, str) or not raw:
        raise ValueError(f"{field} 必须是非空路径")
    result = (ROOT / raw).resolve() if not Path(raw).is_absolute() else Path(raw).resolve()
    result.relative_to(ROOT.resolve())
    if not result.is_file():
        raise FileNotFoundError(f"{field} 不存在: {result}")
    return result


def validate_scene(scene_id: str) -> dict[str, Any]:
    scene_path = SCENES_DIR / scene_id / "scene.json"
    if not scene_path.is_file():
        raise FileNotFoundError(scene_path)
    scene = json.loads(scene_path.read_text(encoding="utf-8"))
    required = {
        "id", "name", "type", "net", "routes", "cfg", "default_params",
        "param_ranges", "tls", "entry_edges", "exit_edges",
    }
    missing = sorted(required - set(scene))
    if missing:
        raise ValueError(f"{scene_id} 缺少字段: {', '.join(missing)}")
    if scene["id"] != scene_id or scene["type"] != "preset":
        raise ValueError(f"{scene_id} 的 id/type 不符合 preset 规范")
    net, routes, cfg = (_path(scene[key], key) for key in ("net", "routes", "cfg"))
    net_root = ET.parse(net).getroot()
    edge_ids = {
        e.get("id") for e in net_root
        if _tag(e) == "edge" and e.get("id") and not e.get("id", "").startswith(":")
    }
    for key in ("entry_edges", "exit_edges"):
        if not scene[key]:
            raise ValueError(f"{scene_id}.{key} 为空")
        for edge in scene[key]:
            if edge.get("id") not in edge_ids or not edge.get("side"):
                raise ValueError(f"{scene_id}.{key} 含无效边: {edge}")
    route_root = ET.parse(routes).getroot()
    flows = [element for element in route_root if _tag(element) == "flow"]
    if not flows or any(flow.get("vehsPerHour") != "800" for flow in flows):
        raise ValueError(f"{scene_id} 的所有 flow 必须为 800 veh/h")
    cfg_root = ET.parse(cfg).getroot()
    output = next((child for child in cfg_root if _tag(child) == "output"), None)
    if output is None or not any(_tag(child) == "tripinfo-output" for child in output):
        raise ValueError(f"{scene_id} 的 sumocfg 缺少 tripinfo-output")
    if scene_id == "policy_after":
        if not NEW_EDGES.issubset(edge_ids):
            raise ValueError("policy_after 缺少新增对角边")
        connections = [e for e in net_root if _tag(e) == "connection"]
        for edge_id in NEW_EDGES:
            if not any(c.get("from") == edge_id or c.get("to") == edge_id for c in connections):
                raise ValueError(f"policy_after 的 {edge_id} 缺少 connection")
    return scene


def _entry(scene_id: str, scene: dict[str, Any]) -> dict[str, Any]:
    tls = scene.get("tls") or {}
    return {
        "id": scene_id,
        "name": scene["name"],
        "type": scene["type"],
        "scene": f"scenes/{scene_id}/scene.json",
        "net": scene["net"],
        "routes": scene["routes"],
        "cfg": scene["cfg"],
        "default_params": scene["default_params"],
        "description": scene["description"],
        "has_tls": bool(tls.get("has_tls")),
        "strategies": [
            s.get("id") for s in tls.get("strategies", [])
            if isinstance(s, dict) and s.get("id")
        ],
    }


def _atomic_write(data: dict[str, Any]) -> None:
    fd, tmp = tempfile.mkstemp(prefix=".index.", suffix=".tmp", dir=str(SCENES_DIR))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, INDEX_PATH)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def register() -> list[str]:
    scenes = {scene_id: validate_scene(scene_id) for scene_id in SCENE_IDS}
    data = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
    entries = data.get("scenes")
    if not isinstance(entries, list):
        raise ValueError("index.json 缺少 scenes 列表")
    actions: list[str] = []
    for scene_id in SCENE_IDS:
        matches = [i for i, item in enumerate(entries) if isinstance(item, dict) and item.get("id") == scene_id]
        if len(matches) > 1:
            raise ValueError(f"index.json 中重复出现 {scene_id}")
        entry = _entry(scene_id, scenes[scene_id])
        if matches:
            entries[matches[0]] = entry
            actions.append(f"updated {scene_id}")
        else:
            entries.append(entry)
            actions.append(f"added {scene_id}")
    data["updated_at"] = date.today().isoformat()
    _atomic_write(data)
    return actions


def main() -> int:
    check_only = "--check-only" in sys.argv[1:]
    try:
        scenes = {scene_id: validate_scene(scene_id) for scene_id in SCENE_IDS}
        actions = ["checked " + scene_id for scene_id in SCENE_IDS]
        if not check_only:
            actions = register()
    except (OSError, ValueError, json.JSONDecodeError, ET.ParseError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    for action in actions:
        print(f"OK: {action}")
    print("  names: " + ", ".join(scenes[s]["name"] for s in SCENE_IDS))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
