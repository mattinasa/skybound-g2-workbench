#!/usr/bin/env python3
"""SkyBound 场景自动校验脚本 V1.2

用法:
    python check_scene.py                          # 校验当前目录全部 .sumocfg
    python check_scene.py cross.sumocfg            # 校验指定配置
    python check_scene.py bad_cases                # 校验目录内全部 .sumocfg

输出契约（与 V1.1 保持一致，供二组后台调用）:
    最后一行一定是 JSON: {"status": "success|error", "errors": N, "items": [...]}
    退出码: 0 = 通过, 1 = 未通过

V1.2 变更:
    1. 被引用的 net/rou/add 文件按 .sumocfg 所在目录解析，不再依赖调用方 cwd。
    2. 修复 Windows GBK 终端下 emoji 导致的 UnicodeEncodeError。
    3. 补齐 README 承诺的 demand.csv 数字格式、负流量、时间窗检查。
    4. 增加 route / routeDistribution / via / trip / vehicle 的道路 ID 检查。
    5. 支持一次传入多个路径和目录。
"""

from __future__ import annotations

import csv
import glob
import json
import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any


REQUIRED_COLUMNS = ["from_edge", "to_edge", "begin_s", "end_s", "vehs_per_hour"]
OK = "✅"
BAD = "❌"
LINE = "=" * 56


def _utf8_stdout() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        # Python < 3.7 or a redirected stream that cannot be reconfigured.
        pass


def _split_values(raw: str | None) -> list[str]:
    if not raw:
        return []
    text = raw.replace(",", " ")
    return [part for part in text.split() if part]


def _resolve(base: Path, raw: str) -> Path:
    path = Path(raw)
    return path if path.is_absolute() else (base / path).resolve()


def _cfg_values(root: ET.Element, tag: str) -> list[str]:
    element = root.find(f".//{tag}")
    if element is None:
        return []
    return _split_values(element.get("value"))


def _cfg_end(root: ET.Element) -> float | None:
    element = root.find(".//time/end")
    if element is None or not element.get("value"):
        return None
    try:
        return float(element.get("value"))
    except ValueError:
        return None


def _external_edges(net_path: Path, items: list[dict[str, str]]) -> set[str]:
    try:
        root = ET.parse(net_path).getroot()
    except ET.ParseError as exc:
        items.append({"file": str(net_path), "message": f"路网 XML 解析失败: {exc}"})
        return set()
    except OSError as exc:
        items.append({"file": str(net_path), "message": f"路网读取失败: {exc}"})
        return set()

    edges: set[str] = set()
    for edge in root.findall("edge"):
        edge_id = edge.get("id")
        if not edge_id or edge_id.startswith(":"):
            continue
        if edge.get("function") == "internal":
            continue
        edges.add(edge_id)
    return edges


def _check_edges(
    values: list[str],
    edge_ids: set[str],
    file: str,
    label: str,
    items: list[dict[str, str]],
) -> None:
    for edge_id in values:
        if edge_id not in edge_ids:
            items.append({"file": file, "message": f"{label} '{edge_id}' 在路网中找不到"})


def _check_route_file(
    route_path: Path,
    edge_ids: set[str],
    items: list[dict[str, str]],
) -> None:
    try:
        root = ET.parse(route_path).getroot()
    except ET.ParseError as exc:
        items.append({"file": str(route_path), "message": f"车流 XML 解析失败: {exc}"})
        return
    except OSError as exc:
        items.append({"file": str(route_path), "message": f"车流读取失败: {exc}"})
        return

    defined_routes: set[str] = set()
    for route in root.findall("route"):
        route_id = route.get("id")
        if route_id:
            defined_routes.add(route_id)
        _check_edges(
            _split_values(route.get("edges")),
            edge_ids,
            str(route_path),
            f"route [{route_id or '?'}] 中的道路",
            items,
        )
    for distribution in root.findall("routeDistribution"):
        dist_id = distribution.get("id")
        if dist_id:
            defined_routes.add(dist_id)

    for tag in ("flow", "trip", "vehicle"):
        for element in root.findall(tag):
            element_id = element.get("id") or "?"
            prefix = f"{tag} [{element_id}]"

            from_edge = (element.get("from") or "").strip()
            to_edge = (element.get("to") or "").strip()
            if from_edge:
                _check_edges([from_edge], edge_ids, str(route_path), f"{prefix} 起点", items)
            if to_edge:
                _check_edges([to_edge], edge_ids, str(route_path), f"{prefix} 终点", items)
            _check_edges(
                _split_values(element.get("via")),
                edge_ids,
                str(route_path),
                f"{prefix} 途经",
                items,
            )

            route_ref = (element.get("route") or "").strip()
            if route_ref and route_ref not in defined_routes:
                items.append(
                    {"file": str(route_path), "message": f"{prefix} 引用的 route '{route_ref}' 未定义"}
                )

            child_route = element.find("route")
            if child_route is not None:
                _check_edges(
                    _split_values(child_route.get("edges")),
                    edge_ids,
                    str(route_path),
                    f"{prefix} 子 route 中的道路",
                    items,
                )


def _check_demand_csv(demand_path: Path, items: list[dict[str, str]]) -> None:
    try:
        with demand_path.open("r", encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.reader(handle))
    except OSError as exc:
        items.append({"file": str(demand_path), "message": f"CSV 读取失败: {exc}"})
        return

    header = rows[0] if rows else []
    if header != REQUIRED_COLUMNS:
        items.append(
            {
                "file": str(demand_path),
                "message": f"CSV 表头不符合规范，应为 {REQUIRED_COLUMNS}，实际为 {header}",
            }
        )
        return

    for line_no, row in enumerate(rows[1:], start=2):
        if not row or all(not cell.strip() for cell in row):
            continue
        if len(row) != len(REQUIRED_COLUMNS):
            items.append(
                {
                    "file": str(demand_path),
                    "message": f"第 {line_no} 行应为 {len(REQUIRED_COLUMNS)} 列，实际 {len(row)} 列",
                }
            )
            continue
        record = dict(zip(REQUIRED_COLUMNS, [cell.strip() for cell in row]))
        try:
            begin_s = float(record["begin_s"])
            end_s = float(record["end_s"])
            vph = float(record["vehs_per_hour"])
        except ValueError:
            items.append(
                {
                    "file": str(demand_path),
                    "message": f"第 {line_no} 行 begin_s/end_s/vehs_per_hour 必须是数字",
                }
            )
            continue
        if vph < 0:
            items.append(
                {
                    "file": str(demand_path),
                    "message": f"第 {line_no} 行流量不能为负数 (当前值: {vph:g})",
                }
            )
        if begin_s < 0 or end_s < begin_s:
            items.append(
                {
                    "file": str(demand_path),
                    "message": f"第 {line_no} 行时间窗不合法: [{begin_s:g}, {end_s:g}]",
                }
            )


def validate_cfg(cfg_path: str | os.PathLike[str]) -> dict[str, Any]:
    """Validate one .sumocfg and return the machine-readable result."""
    cfg = Path(cfg_path).expanduser().resolve()
    items: list[dict[str, str]] = []

    if not cfg.is_file():
        items.append({"file": str(cfg), "message": "配置文件不存在"})
        return {"status": "error", "errors": 1, "items": items}

    try:
        root = ET.parse(cfg).getroot()
    except ET.ParseError as exc:
        items.append({"file": str(cfg), "message": f"配置文件 XML 解析失败: {exc}"})
        return {"status": "error", "errors": 1, "items": items}

    base = cfg.parent
    net_values = _cfg_values(root, "net-file")
    route_values = _cfg_values(root, "route-files")
    additional_values = _cfg_values(root, "additional-files")

    if not net_values:
        items.append({"file": str(cfg), "message": "配置缺少 net-file"})
    if not route_values:
        items.append({"file": str(cfg), "message": "配置缺少 route-files"})

    net_paths = [_resolve(base, value) for value in net_values]
    route_paths = [_resolve(base, value) for value in route_values]
    additional_paths = [_resolve(base, value) for value in additional_values]

    for path in net_paths:
        if not path.is_file():
            items.append({"file": str(cfg), "message": f"配置引用的路网不存在: {path}"})
    for path in route_paths:
        if not path.is_file():
            items.append({"file": str(cfg), "message": f"配置引用的车流不存在: {path}"})
    for path in additional_paths:
        if not path.is_file():
            items.append({"file": str(cfg), "message": f"配置引用的附加文件不存在: {path}"})

    edge_ids: set[str] = set()
    for net_path in net_paths:
        if net_path.is_file():
            edge_ids |= _external_edges(net_path, items)

    if edge_ids:
        for route_path in route_paths:
            if route_path.is_file():
                _check_route_file(route_path, edge_ids, items)

    demand_path = base / "demand.csv"
    if demand_path.is_file():
        _check_demand_csv(demand_path, items)

    return {"status": "error" if items else "success", "errors": len(items), "items": items}


def _collect_targets(arguments: list[str]) -> list[Path]:
    targets: list[Path] = []
    for argument in arguments:
        path = Path(argument).expanduser()
        if path.is_dir():
            targets.extend(sorted(path.glob("*.sumocfg")))
        elif path.suffix.lower() == ".sumocfg":
            targets.append(path)
        else:
            print(f"{BAD} 暂不支持的文件类型: {argument}（请传 .sumocfg 或目录）")
    if not arguments:
        targets.extend(sorted(Path.cwd().glob("*.sumocfg")))
    return targets


def main() -> int:
    _utf8_stdout()
    print("🔍 SkyBound 场景校验 V1.2")
    print(LINE)

    targets = _collect_targets(sys.argv[1:])
    if not targets:
        print(f"{BAD} 没有找到任何 .sumocfg 文件")
        result = {
            "status": "error",
            "errors": 1,
            "items": [{"file": "", "message": "没有找到任何 .sumocfg 文件"}],
        }
        print(json.dumps(result, ensure_ascii=False))
        return 1

    all_items: list[dict[str, str]] = []
    checked: list[str] = []

    for target in targets:
        cfg = target.expanduser().resolve()
        checked.append(str(cfg))
        print(f"\n📦 校验场景: {cfg.name}  ({cfg})")
        result = validate_cfg(cfg)
        all_items.extend(result["items"])
        if result["status"] == "success":
            print(f"{OK} 通过")
        else:
            for item in result["items"]:
                print(f"{BAD} {item['file']}: {item['message']}")

    print("\n" + LINE)
    summary = {
        "status": "error" if all_items else "success",
        "errors": len(all_items),
        "items": all_items,
        "checked": checked,
    }
    print(json.dumps(summary, ensure_ascii=False))

    if all_items:
        print(f"\n🚨 校验未通过：共发现 {len(all_items)} 个错误")
        return 1
    print(f"\n🎉 校验通过：{len(checked)} 个场景未发现错误")
    return 0


if __name__ == "__main__":
    sys.exit(main())
