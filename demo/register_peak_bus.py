"""Validate and register scenes/peak_bus in scenes/index.json.

Run from the repository root:
    python demo/register_peak_bus.py

Only scenes/index.json is written.  The scene package and all referenced files
are read and validated before the index is replaced atomically.
"""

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
SCENE_ID = "peak_bus"
SCENE_DIR = SCENES_DIR / SCENE_ID

REQUIRED_SCENE_KEYS = {
    "schema_version",
    "id",
    "name",
    "type",
    "net",
    "routes",
    "cfg",
    "description",
    "default_params",
    "param_ranges",
    "tls",
    "entry_edges",
    "exit_edges",
}
REQUIRED_RANGES = {"vph", "flows", "duration_s", "seed"}


def _local_name(tag: str) -> str:
    """Return an XML tag name with an optional namespace removed."""
    return tag.rsplit("}", 1)[-1]


def _resolved_scene_path(raw: str, field: str) -> Path:
    if not isinstance(raw, str) or not raw:
        raise ValueError(f"scene.json 的 {field} 必须是非空路径")
    path = Path(raw)
    resolved = path if path.is_absolute() else ROOT / path
    try:
        resolved.resolve().relative_to(ROOT.resolve())
    except ValueError as exc:
        raise ValueError(f"scene.json 的 {field} 超出项目目录: {raw}") from exc
    return resolved


def _validate_edge_list(scene: dict[str, Any], key: str, edge_ids: set[str]) -> None:
    edges = scene.get(key)
    if not isinstance(edges, list) or not edges:
        raise ValueError(f"scene.json 的 {key} 必须是非空列表")
    for index, edge in enumerate(edges):
        if not isinstance(edge, dict):
            raise ValueError(f"{key}[{index}] 必须是对象")
        edge_id = edge.get("id")
        if not edge_id or edge_id not in edge_ids:
            raise ValueError(f"{key}[{index}] 引用了不存在的路网边: {edge_id!r}")
        if not edge.get("side"):
            raise ValueError(f"{key}[{index}] 缺少 side 字段")


def validate_scene_package() -> tuple[dict[str, Any], dict[str, Path]]:
    if not SCENE_DIR.is_dir():
        raise FileNotFoundError(f"找不到场景目录: {SCENE_DIR}")
    scene_path = SCENE_DIR / "scene.json"
    if not scene_path.is_file():
        raise FileNotFoundError(f"找不到场景元数据: {scene_path}")

    try:
        scene = json.loads(scene_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"scene.json 不是合法 JSON: {exc}") from exc
    if not isinstance(scene, dict):
        raise ValueError("scene.json 顶层必须是对象")

    missing = sorted(REQUIRED_SCENE_KEYS - set(scene))
    if missing:
        raise ValueError(f"scene.json 缺少必填字段: {', '.join(missing)}")
    if scene.get("id") != SCENE_ID:
        raise ValueError(f"scene.json 的 id 应为 {SCENE_ID!r}，实际为 {scene.get('id')!r}")
    if scene.get("type") != "preset":
        raise ValueError("peak_bus 的 type 必须为 preset")

    files = {
        field: _resolved_scene_path(scene[field], field)
        for field in ("net", "routes", "cfg")
    }
    for field, path in files.items():
        if not path.is_file():
            raise FileNotFoundError(f"scene.json 的 {field} 文件不存在: {path}")

    try:
        net_root = ET.parse(files["net"]).getroot()
    except ET.ParseError as exc:
        raise ValueError(f"路网 XML 无法解析: {exc}") from exc
    edge_ids = {
        edge.get("id")
        for edge in net_root
        if _local_name(edge.tag) == "edge"
        and edge.get("id")
        and not edge.get("id", "").startswith(":")
    }
    if not edge_ids:
        raise ValueError("路网中没有可通行的 edge")
    _validate_edge_list(scene, "entry_edges", edge_ids)
    _validate_edge_list(scene, "exit_edges", edge_ids)

    ranges = scene.get("param_ranges")
    if not isinstance(ranges, dict) or not REQUIRED_RANGES.issubset(ranges):
        raise ValueError(
            "param_ranges 必须包含: " + ", ".join(sorted(REQUIRED_RANGES))
        )
    for key in REQUIRED_RANGES:
        spec = ranges[key]
        if not isinstance(spec, dict) or "min" not in spec or "max" not in spec:
            raise ValueError(f"param_ranges.{key} 必须包含 min 和 max")
        if spec["min"] > spec["max"]:
            raise ValueError(f"param_ranges.{key} 的 min 不能大于 max")

    tls = scene.get("tls")
    if not isinstance(tls, dict) or not isinstance(tls.get("has_tls"), bool):
        raise ValueError("tls 必须包含布尔字段 has_tls")
    if not isinstance(tls.get("strategies"), list):
        raise ValueError("tls.strategies 必须是列表")

    return scene, files


def _index_entry(scene: dict[str, Any]) -> dict[str, Any]:
    tls = scene["tls"]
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
        "has_tls": bool(tls["has_tls"]),
        "strategies": [
            item.get("id")
            for item in tls.get("strategies", [])
            if isinstance(item, dict) and item.get("id")
        ],
    }


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.stem}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


def register_peak_bus() -> tuple[bool, dict[str, Any]]:
    scene, files = validate_scene_package()
    if not INDEX_PATH.is_file():
        raise FileNotFoundError(f"找不到场景索引: {INDEX_PATH}")
    try:
        index = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"index.json 不是合法 JSON: {exc}") from exc
    if not isinstance(index, dict) or not isinstance(index.get("scenes"), list):
        raise ValueError("index.json 必须包含 scenes 列表")

    entries = index["scenes"]
    matches = [i for i, entry in enumerate(entries) if isinstance(entry, dict) and entry.get("id") == SCENE_ID]
    if len(matches) > 1:
        raise ValueError(f"index.json 中存在重复的 {SCENE_ID!r} 记录")

    entry = _index_entry(scene)
    if matches:
        entries[matches[0]] = entry
        action = "updated"
    else:
        entries.append(entry)
        action = "added"
    index["updated_at"] = date.today().isoformat()
    _write_json_atomic(INDEX_PATH, index)
    return action == "added", {"action": action, "entry": entry, "files": files}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-only", action="store_true", help="只校验，不写入 index.json")
    args = parser.parse_args()
    try:
        scene, files = validate_scene_package()
        if args.check_only:
            print(
                f"OK: peak_bus scene.json 合法；entry_edges={len(scene['entry_edges'])}, "
                f"exit_edges={len(scene['exit_edges'])}; files={', '.join(str(p.name) for p in files.values())}"
            )
            return 0
        added, result = register_peak_bus()
    except (OSError, ValueError, ET.ParseError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    verb = "added" if added else "updated"
    print(f"OK: {verb} index entry for {SCENE_ID}")
    print(f"  index: {INDEX_PATH}")
    print(f"  name: {result['entry']['name']}")
    print(f"  scene: {result['entry']['scene']}")
    print(f"  has_tls: {result['entry']['has_tls']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
