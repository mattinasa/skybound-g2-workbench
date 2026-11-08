"""按路网几何核对 / 修正 scene.json 里 entry_edges / exit_edges 的 side。

背景（2026-11-08，T4 实测发现）：
    早期 make_scene 用「junction 在全图包围盒里的方位」给 side 命名，
    角落里的 junction 会得到 西北/东南 这类斜向，而 t5.pair_demand 的
    OPPOSITE 只认 东南西北，匹配失败就退化到「第一个出口」——
    twin_junction 6 个入口 5 个打到同一出口，策略对比就失真了。

正确约定（与 single_tls / cross_test 一致，t5.run_case 按此配对）：
    side 描述的是「车流走哪个方位」，不是 junction 在图上的位置：
      出口 edge：side = 行进方向（向西开 = 西）
      入口 edge：side = 行进方向的对向（向西开 = 从东来 = 东）

用法：
    python tools/derive_sides.py --check     # 只报告，有问题退出码 1（precheck 用）
    python tools/derive_sides.py --fix       # 直接改写 scene.json
    python tools/derive_sides.py --check --scene twin_junction
"""
from __future__ import annotations

import json
import math
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OPPOSITE = {"东": "西", "西": "东", "南": "北", "北": "南"}


def travel_direction(dx: float, dy: float) -> str:
    """行进方向的主轴方位（与 make_scene._travel 同规则）。"""
    if abs(dx) >= abs(dy):
        return "东" if dx > 0 else "西"
    return "北" if dy > 0 else "南"


def expected_side(edge_elem: ET.Element, nodes: dict, kind: str) -> str | None:
    """按几何算这条边「应登记」的 side；缺坐标返回 None。"""
    frm, to = edge_elem.get("from"), edge_elem.get("to")
    if frm not in nodes or to not in nodes:
        return None
    trav = travel_direction(nodes[to][0] - nodes[frm][0], nodes[to][1] - nodes[frm][1])
    return OPPOSITE[trav] if kind == "entry_edges" else trav


def load_nodes(net_root: ET.Element) -> dict:
    return {j.get("id"): (float(j.get("x")), float(j.get("y")))
            for j in net_root.findall("junction")
            if j.get("id") and j.get("x") is not None}


def audit_scene(scene_path: Path) -> tuple[list[str], dict]:
    """返回 (问题列表, {edge_id: 正确side})。空列表 = 全部正确。"""
    scene = json.loads(scene_path.read_text(encoding="utf-8"))
    net_rel = scene.get("net")
    if not net_rel:
        return [f"{scene_path}: 缺少 net 字段，无法核对"], {}
    net_path = Path(net_rel)
    if net_path.is_absolute():
        net_file = net_path
    elif (ROOT / net_rel).is_file():  # index/scene.json 里的路径以仓库根为基准
        net_file = ROOT / net_rel
    else:  # 兼容写成相对场景目录的写法
        net_file = scene_path.parent / net_rel
    net_root = ET.parse(net_file).getroot()
    nodes = load_nodes(net_root)

    problems: list[str] = []
    fixes: dict[str, str] = {}
    for kind in ("entry_edges", "exit_edges"):
        for entry in scene.get(kind) or []:
            edge = net_root.find(f"./edge[@id='{entry.get('id')}']")
            if edge is None:
                problems.append(f"{scene_path}: 边 {entry.get('id')} 不在路网里")
                continue
            want = expected_side(edge, nodes, kind)
            if want is None:
                problems.append(f"{scene_path}: 边 {entry.get('id')} 缺 junction 坐标")
                continue
            if entry.get("side") != want:
                problems.append(
                    f"{scene_path}: {entry.get('id')} side={entry.get('side')} 应为 {want}")
                fixes[f"{kind}:{entry.get('id')}"] = want
    return problems, fixes


def apply_fixes(scene_path: Path, fixes: dict[str, str]) -> int:
    scene = json.loads(scene_path.read_text(encoding="utf-8"))
    changed = 0
    for kind in ("entry_edges", "exit_edges"):
        for entry in scene.get(kind) or []:
            key = f"{kind}:{entry.get('id')}"
            if key in fixes and entry.get("side") != fixes[key]:
                entry["side"] = fixes[key]
                # label 与 side 保持一致（纯展示字段）
                entry["label"] = f"{fixes[key]}侧{'入口' if kind == 'entry_edges' else '出口'}"
                changed += 1
    if changed:
        scene_path.write_text(
            json.dumps(scene, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return changed


def main() -> int:
    args = sys.argv[1:]
    fix = "--fix" in args
    include_imported = "--all" in args
    only = None
    if "--scene" in args:
        only = args[args.index("--scene") + 1]

    index = json.loads((ROOT / "scenes" / "index.json").read_text(encoding="utf-8"))
    entries = index.get("scenes", index) if isinstance(index, dict) else index
    total_problems = 0
    skipped_imported = 0
    for entry in entries:
        sid = entry.get("id")
        if only and sid != only:
            continue
        # 导入场景的 exit side 是 scene_import 故意按「入口对向」写的（不是几何方位），
        # 目的是让 t5.pair_demand 能配出 rou 文件里那条 OD。核对几何会误报，默认跳过。
        if entry.get("type") == "imported" and not include_imported and not only:
            skipped_imported += 1
            continue
        scene_path = ROOT / entry["scene"] if entry.get("scene") else None
        if not scene_path or not scene_path.is_file():
            continue
        problems, fixes = audit_scene(scene_path)
        if problems:
            total_problems += len(problems)
            for p in problems:
                print(f"  ✗ {p}")
            if fix and fixes:
                n = apply_fixes(scene_path, fixes)
                print(f"  ✓ 已修正 {sid} 的 {n} 处 side")
    if total_problems == 0:
        extra = f"（跳过 {skipped_imported} 个导入场景，加 --all 可一起核对）" if skipped_imported else ""
        print(f"✅ 所有场景的 side 与路网几何一致{extra}")
        return 0
    if not fix:
        print(f"\n共 {total_problems} 处 side 与几何不符。"
              f"运行 `python tools/derive_sides.py --fix` 可自动修正。")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
