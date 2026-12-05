"""Validate and register scenes/construction in scenes/index.json."""

from __future__ import annotations

import argparse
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
SCENE_ID = "construction"
SCENE_DIR = SCENES_DIR / SCENE_ID


def _path(raw: Any, field: str) -> Path:
    if not isinstance(raw, str) or not raw:
        raise ValueError(f"scene.json 的 {field} 必须是非空路径")
    result = (ROOT / raw).resolve() if not Path(raw).is_absolute() else Path(raw).resolve()
    result.relative_to(ROOT.resolve())
    if not result.is_file():
        raise FileNotFoundError(f"{field} 文件不存在: {result}")
    return result


def validate() -> dict[str, Any]:
    scene_path = SCENE_DIR / "scene.json"
    if not scene_path.is_file():
        raise FileNotFoundError(scene_path)
    scene = json.loads(scene_path.read_text(encoding="utf-8"))
    required = {
        "id", "name", "type", "net", "routes", "cfg", "default_params",
        "param_ranges", "tls", "entry_edges", "exit_edges",
    }
    missing = sorted(required - set(scene))
    if missing:
        raise ValueError(f"缺少必填字段: {', '.join(missing)}")
    if scene["id"] != SCENE_ID or scene["type"] != "preset":
        raise ValueError("construction 的 id/type 不符合 preset 规范")
    net, routes, cfg = (_path(scene[k], k) for k in ("net", "routes", "cfg"))

    root = ET.parse(net).getroot()
    edges = {
        e.get("id")
        for e in root.findall("edge")
        if e.get("id") and not e.get("id", "").startswith(":")
    }
    for key in ("entry_edges", "exit_edges"):
        values = scene[key]
        if not isinstance(values, list) or not values:
            raise ValueError(f"{key} 必须是非空列表")
        for value in values:
            if value.get("id") not in edges or not value.get("side"):
                raise ValueError(f"{key} 含无效边或缺少 side: {value}")
    roadwork = scene.get("construction") or {}
    if roadwork.get("open_lanes") != 1:
        raise ValueError("construction.open_lanes 必须为 1")
    if roadwork.get("edge_id") not in edges:
        raise ValueError("construction.edge_id 不在路网中")
    if not roadwork.get("closed_lane_id"):
        raise ValueError("construction.closed_lane_id 缺失")
    ranges = scene["param_ranges"]
    for key in ("vph", "flows", "duration_s", "seed"):
        if key not in ranges or not {"min", "max"}.issubset(ranges[key]):
            raise ValueError(f"param_ranges.{key} 不完整")
    return scene


def _entry(scene: dict[str, Any]) -> dict[str, Any]:
    tls = scene.get("tls") or {}
    return {
        "id": SCENE_ID,
        "name": scene["name"],
        "type": scene["type"],
        "scene": f"scenes/{SCENE_ID}/scene.json",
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


def register() -> str:
    scene = validate()
    index = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
    entries = index.get("scenes")
    if not isinstance(entries, list):
        raise ValueError("index.json 缺少 scenes 列表")
    matches = [i for i, item in enumerate(entries) if isinstance(item, dict) and item.get("id") == SCENE_ID]
    if len(matches) > 1:
        raise ValueError(f"index.json 中重复出现 {SCENE_ID}")
    entry = _entry(scene)
    if matches:
        entries[matches[0]] = entry
        action = "updated"
    else:
        entries.append(entry)
        action = "added"
    index["updated_at"] = date.today().isoformat()
    _atomic_write(index)
    return action


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args()
    try:
        scene = validate()
        action = "checked"
        if not args.check_only:
            action = register()
    except (OSError, ValueError, json.JSONDecodeError, ET.ParseError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"OK: {action} construction; edge={scene['construction']['edge_id']}; "
          f"closed_lane={scene['construction']['closed_lane_id']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
