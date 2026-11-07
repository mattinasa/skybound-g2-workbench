"""T4 标准文件导入：把外部路网 / 车流 / 需求表变成一份**能被 T5 直接跑**的场景包。

为什么不能"直接把用户的车流文件喂给 SUMO"
--------------------------------------
``t5.run_case.run_one`` 的需求**永远是自己生成的**：它读 scene.json 里的
``entry_edges`` / ``exit_edges``，按「进口 → 对向出口」配成 OD，再用 vph 写 trips。
上传的 ``.rou.xml`` 只作为「入口/出口边从哪来、总流量是多少」的依据，不会被原样执行。

所以导入做的是**翻译**，不是搬运：

    .net.xml  +（.rou.xml | .csv | 无）
        -> 解析真实边界边 / 解析 OD 对
        -> 生成 scene.json（entry_edges / exit_edges 带 side）
        -> 登记进 scenes/index.json
        -> t5.service.run_once() 当普通预设场景跑，产物目录与预设完全一致

关于 ``side``
------------
``t5.run_case.pair_demand`` 只认 东/西/南/北 四个方向（``OPPOSITE`` 表），
遇到 ``西南`` 这类斜向值会**退化到第一个出口**（实测 twin_junction 6 个进口有 5 个受影响）。
因此本模块统一把 side 归一成 4 向，并且：

* 进口 side = 车辆**驶来**的方向（反向延长线落在哪个方位）；
* 出口 side = **进口 side 的对向**（保证 T5 配对出来就是我们导入的那条 OD）。

出口的几何方位另存在 ``side_geometric`` 里备查——转向路径（L 形）的出口几何方位
和对向 key 不一致，只写 side 会配错，这一点在 scene.json 的 warnings 里会写明。
"""

from __future__ import annotations

import csv
import json
import re
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

PROJECT_ROOT = Path(__file__).resolve().parent
SCENES_DIR = PROJECT_ROOT / "scenes"
INDEX_PATH = SCENES_DIR / "index.json"
TOOLS_DIR = PROJECT_ROOT / "tools"

# tools/make_scene.py 是仓库里既有的场景生成器，这里复用它的 net/routes 解析，
# 避免"导入一套解析、脚本一套解析"两份实现漂移。
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))
import make_scene as _ms  # noqa: E402

CARDINAL = ("东", "西", "南", "北")
OPPOSITE = {"东": "西", "西": "东", "南": "北", "北": "南"}

#: 一组样例 / check_scene.py 使用的表头
CSV_HEADER_GROUP1 = ["from_edge", "to_edge", "begin_s", "end_s", "vehs_per_hour"]
#: V1 差距清单里写的表头
CSV_HEADER_DOC = ["from_edge", "to_edge", "vph", "begin", "end"]


class ImportProblem(RuntimeError):
    """可预期的导入失败（缺路网、边 id 不存在、OD 走不通……）。"""


# --------------------------------------------------------------------------
# 文件分类
# --------------------------------------------------------------------------
def classify(name: str) -> str:
    """按文件名判断上传的是哪一类（net / routes / cfg / csv / add / other）。"""
    low = name.lower()
    if low.endswith(".net.xml"):
        return "net"
    if low.endswith(".rou.xml") or low.endswith(".routes.xml"):
        return "routes"
    if low.endswith(".sumocfg") or low.endswith(".cfg"):
        return "cfg"
    if low.endswith(".csv") or low.endswith(".tsv"):
        return "csv"
    if low.endswith(".add.xml"):
        return "add"
    return "other"


def safe_scene_id(net_name: str, taken: set[str] | None = None) -> str:
    """由路网文件名派生一个合法且不重复的场景 id（只留小写字母数字下划线）。"""
    stem = Path(net_name).name
    for suffix in (".net.xml", ".xml"):
        if stem.lower().endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    slug = re.sub(r"[^0-9a-zA-Z_]+", "_", stem).strip("_").lower() or "scene"
    base = f"import_{slug}"
    if taken is None:
        return base
    candidate, n = base, 2
    while candidate in taken:
        candidate = f"{base}_{n}"
        n += 1
    return candidate


# --------------------------------------------------------------------------
# 解析：OD 对 / CSV
# --------------------------------------------------------------------------
def _parse_xml(path: Path, what: str) -> ET.Element:
    """解析 XML 并把 ElementTree 的英文报错翻成能看懂的中文。

    不包这一层的话，一个截断的 rou 会在页面上显示
    ``ParseError: no element found: line 5, column 0``——学生看不懂，
    也不知道该改哪一行。
    """
    try:
        return ET.parse(str(path)).getroot()
    except ET.ParseError as exc:
        line, col = getattr(exc, "position", (0, 0))
        raise ImportProblem(
            f"{what}的 XML 解析失败：第 {line} 行第 {col} 列附近标签不完整"
            f"（常见原因：文件被截断、标签没闭合、或复制时少了最后几行）。"
            f"原始信息：{exc}"
        ) from exc
    except OSError as exc:
        raise ImportProblem(f"读不到{what}文件：{exc}") from exc


def read_od_pairs(path: Path) -> list[dict[str, Any]]:
    """从 rou.xml 里读出有序去重的 (from, to, vph) 列表。

    支持三种写法：
      * ``<flow from= to= vehsPerHour= number= begin= end=>``
      * ``<trip from= to=>``
      * ``<vehicle><route edges="a b c"/></vehicle>``（duarouter 输出）
    """
    root = _parse_xml(path, "车流文件")
    pairs: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for node in root.findall("flow") + root.findall("trip") + root.findall("vehicle"):
        src, dst = node.get("from"), node.get("to")
        if not (src and dst):
            route = node.find("route")
            if route is not None and route.get("edges"):
                edges = route.get("edges").split()
                src = src or edges[0]
                dst = dst or edges[-1]
        if not (src and dst):
            continue
        if (src, dst) in seen:
            continue
        seen.add((src, dst))
        vph = node.get("vehsPerHour")
        pairs.append(
            {
                "from": src,
                "to": dst,
                "vph": float(vph) if vph else None,
                "begin": float(node.get("begin")) if node.get("begin") else None,
                "end": float(node.get("end")) if node.get("end") else None,
                "number": int(node.get("number")) if node.get("number") else None,
            }
        )
    return pairs


def read_demand_csv(path: Path) -> tuple[list[dict[str, Any]], list[str]]:
    """读需求表，返回 (行, 提示)。两套表头都兼容，但会告诉调用方实际用了哪套。"""
    notes: list[str] = []
    raw = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    if not raw:
        raise ImportProblem("CSV 是空文件。")
    delimiter = "\t" if path.suffix.lower() == ".tsv" else ","
    reader = csv.DictReader(raw, delimiter=delimiter)
    header = [h.strip() for h in (reader.fieldnames or [])]

    if header == CSV_HEADER_GROUP1:
        vph_key, begin_key, end_key = "vehs_per_hour", "begin_s", "end_s"
        notes.append("表头符合一组规范（from_edge,to_edge,begin_s,end_s,vehs_per_hour）。")
    elif header == CSV_HEADER_DOC:
        vph_key, begin_key, end_key = "vph", "begin", "end"
        notes.append("表头是清单里写的 from_edge,to_edge,vph,begin,end，已按同样含义解析。")
    else:
        # 空列名要显式标出来：一组给的坏样本 bad_csv_data.csv 第一列表头就是空的，
        # 直接拼会显示成"不认识：、to_edge、…"，看不出到底缺了哪一列。
        shown = "、".join(h if h else "<空列名>" for h in header) or "<没有表头行>"
        raise ImportProblem(
            f"CSV 表头不认识：{shown}\n"
            f"支持两套：{','.join(CSV_HEADER_GROUP1)} 或 {','.join(CSV_HEADER_DOC)}"
        )

    rows: list[dict[str, Any]] = []
    for index, row in enumerate(reader, start=2):
        row = {(k or "").strip(): (v or "").strip() for k, v in row.items()}
        src, dst = row.get("from_edge", ""), row.get("to_edge", "")
        if not (src and dst):
            notes.append(f"第 {index} 行缺少 from_edge / to_edge，已跳过。")
            continue
        try:
            vph = float(row.get(vph_key) or 0)
        except ValueError:
            notes.append(f"第 {index} 行流量不是数字，已跳过。")
            continue
        if vph <= 0:
            notes.append(f"第 {index} 行流量 {vph:g} 不是正数，已跳过。")
            continue
        rows.append(
            {
                "from": src,
                "to": dst,
                "vph": vph,
                "begin": _to_float(row.get(begin_key)),
                "end": _to_float(row.get(end_key)),
                "number": None,
            }
        )
    if not rows:
        raise ImportProblem("CSV 里没有一条可用的记录（检查 from_edge / to_edge / 流量）。")
    return rows, notes


def _to_float(value: Any) -> float | None:
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def merge_pairs(od_pairs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """同一条 (from, to) 出现多次时合并流量，保留首次出现的顺序。

    CSV 里同一个 OD 分时段写多行是常见写法（0-600 s 600 veh/h，再接一段 50 veh/h），
    直接相加会把总量算重；T5 又不支持逐条 OD，所以先合并成一条。
    """
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    order: list[tuple[str, str]] = []
    for pair in od_pairs:
        key = (pair["from"], pair["to"])
        if key not in merged:
            merged[key] = dict(pair)
            order.append(key)
            continue
        if pair.get("vph") is not None:
            merged[key]["vph"] = (merged[key].get("vph") or 0) + pair["vph"]
        end = pair.get("end")
        if end is not None:
            merged[key]["end"] = max(end, merged[key].get("end") or 0)
    return [merged[key] for key in order]


def write_routes_from_pairs(
    pairs: list[dict[str, Any]],
    out_path: Path,
    begin: float,
    duration: float,
    seed: int,
) -> Path:
    """把导入的 OD 对写成一份 rou.xml（只作为 scene.json 的 routes 留档，T5 不直接执行）。"""
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<routes xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">',
        '    <vType id="imported_car" vClass="passenger" length="5.0" minGap="2.5" '
        'maxSpeed="13.89" accel="2.6" decel="4.5" sigma="0.5"/>',
    ]
    for index, pair in enumerate(pairs, 1):
        vph = pair.get("vph") if pair.get("vph") is not None else 600.0 / max(1, len(pairs))
        end = pair.get("end") if pair.get("end") is not None else begin + duration
        lines.append(
            f'    <flow id="imp_{index}" type="imported_car" begin="{begin:g}" end="{end:g}" '
            f'vehsPerHour="{float(vph):g}" from="{pair["from"]}" to="{pair["to"]}" '
            f'departLane="best" departSpeed="max"/>'
        )
    lines.append("</routes>")
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_path


# --------------------------------------------------------------------------
# 几何：4 向方位
# --------------------------------------------------------------------------
def travel_side(dx: float, dy: float) -> str:
    """按位移主轴判断「驶向」的方位（4 向）。"""
    if abs(dx) >= abs(dy):
        return "东" if dx > 0 else "西"
    return "北" if dy > 0 else "南"


def _edge_sides(edge: dict[str, Any], junctions: dict[str, tuple[float, float]]) -> tuple[str, str]:
    """返回 (进口方位, 出口方位)。进口=驶来的方向，出口=驶向的方向。"""
    fx, fy = junctions[edge["from"]]
    tx, ty = junctions[edge["to"]]
    travel = travel_side(tx - fx, ty - fy)
    return OPPOSITE[travel], travel


# --------------------------------------------------------------------------
# 组装 scene.json
# --------------------------------------------------------------------------
def build_imported_scene(
    net_path: Path,
    scene_id: str,
    name: str,
    routes_path: Path | None = None,
    cfg_path: Path | None = None,
    od_pairs: list[dict[str, Any]] | None = None,
    default_vph: float = 600,
    default_duration: float = 600,
) -> dict[str, Any]:
    """生成并登记场景包，返回 {scene, notes, pairs}（不改动 T5 任何代码）。

    先借 ``make_scene.build`` 把 net/rou/cfg 拷进 scenes/<id>/ 并写一份基础 scene.json，
    再按 T5 的配对规则重写 entry_edges / exit_edges 的 side。
    """
    taken = {entry.get("id") for entry in _load_index()}
    if scene_id in taken:
        raise ImportProblem(f"场景 id `{scene_id}` 已存在，请换一个名字或先删除旧场景。")

    # 传了车流文件却没显式给 OD 对时，按文件里的 from/to 自动读出来
    if od_pairs is None and routes_path is not None:
        od_pairs = read_od_pairs(routes_path)
    if od_pairs:
        od_pairs = merge_pairs(od_pairs)

    scene, _index = _ms.build(
        str(net_path),
        scene_id,
        name,
        routes_path=str(routes_path) if routes_path else None,
        cfg_path=str(cfg_path) if cfg_path else None,
        default_flows=int(_flows_from_pairs(od_pairs, default_vph)),
        default_seconds=int(default_duration),
    )

    root = _parse_xml(net_path, "路网文件")
    junctions = _ms._junctions(root)
    edges = {e["id"]: e for e in scene.get("edges") or []}
    notes: list[str] = []

    if od_pairs:
        entries, exits, notes2, kept = _plan_from_pairs(od_pairs, edges, junctions)
        notes.extend(notes2)
    else:
        entries, exits = _plan_from_geometry(scene, junctions, edges)
        kept = []
        notes.append(
            "没有上传车流/需求表：入口与出口按路网几何（边界边）推断，"
            "流量按全网上限均分，与实际需求可能不同。"
        )

    scene["type"] = "imported"
    scene["entry_edges"] = entries
    scene["exit_edges"] = exits
    scene["description"] = (
        f"导入场景：{len(scene.get('edges') or [])} 条边 / "
        f"{scene.get('junction_count', 0)} 个路口；"
        f"进口 {len(entries)} 个、出口 {len(exits)} 个（按 T5 配对规则归一为 4 向）。"
    )
    scene["warnings"] = list(scene.get("warnings") or []) + notes
    scene["source"] = {
        "imported_at": datetime.now().isoformat(timespec="seconds"),
        "net": net_path.name,
        "routes": routes_path.name if routes_path else None,
        "cfg": cfg_path.name if cfg_path else None,
        "od_pairs": [f"{p['from']}->{p['to']}" for p in (od_pairs or [])],
    }
    scene["default_params"]["routes"] = {
        "mode": "vph",
        "vph": int(round(_total_vph(kept or od_pairs, default_vph))),
        "seed": 42,
    }
    scene["default_params"]["run"] = {"duration_s": int(default_duration)}

    scene_file = SCENES_DIR / scene_id / "scene.json"
    scene_file.write_text(json.dumps(scene, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _patch_index(scene_id, scene)
    return {"scene": scene, "notes": notes, "od_pairs": od_pairs or []}


def preview(
    net_path: Path,
    routes_path: Path | None = None,
    csv_path: Path | None = None,
    cfg_path: Path | None = None,
) -> dict[str, Any]:
    """不落盘地解析一遍上传的文件，给 UI 做"登记前预览"。

    这一步会真的把 OD 对算成进出口（含 side），所以坏边、表头错、XML 坏
    都会在这里抛 ``ImportProblem`` / ``ParseError``，页面就能先红字拦住。
    """
    root = _parse_xml(net_path, "路网文件")
    junctions = _ms._junctions(root)
    edge_records = [
        _ms._edge_record(e) for e in root.findall("edge") if e.get("function") != "internal"
    ]
    by_id = {e["id"]: e for e in edge_records}

    notes: list[str] = []
    if csv_path is not None:
        pairs, csv_notes = read_demand_csv(Path(csv_path))
        notes.extend(csv_notes)
        source = "CSV 需求表"
    elif routes_path is not None:
        pairs = read_od_pairs(Path(routes_path))
        source = "车流文件 .rou.xml"
    else:
        pairs = []
        source = "无（按路网几何推断）"
    pairs = merge_pairs(pairs) if pairs else []

    entries: list[dict] = []
    exits: list[dict] = []
    if pairs:
        entries, exits, plan_notes, kept = _plan_from_pairs(pairs, by_id, junctions)
        notes.extend(plan_notes)
        pairs = kept
    else:
        notes.append("没有上传车流/需求表：进出口按路网边界推断，流量均分，可能与真实需求不符。")

    duration = 600.0
    if cfg_path is not None:
        cfg = _ms._read_cfg(str(cfg_path))
        duration = float(cfg.get("end_s") or 600)
    if pairs:
        ends = [p["end"] for p in pairs if p.get("end")]
        if ends:
            duration = max([duration] + ends)

    return {
        "edge_count": len(edge_records),
        "junction_count": len(junctions),
        "has_tls": bool(_ms._read_tls(str(net_path))),
        "tls_programs": len(_ms._read_tls(str(net_path))),
        "strategies": _ms._read_strategies(str(net_path)),
        "source": source,
        "pairs": pairs,
        "entries": entries,
        "exits": exits,
        "notes": notes,
        "default_vph": _total_vph(pairs, 600.0) if pairs else 600.0,
        "default_duration": duration,
    }


def unregister(scene_id: str) -> None:
    """撤销登记（校验不通过时回滚，避免留下一个跑不动的场景）。"""
    import shutil

    shutil.rmtree(SCENES_DIR / scene_id, ignore_errors=True)
    if not INDEX_PATH.is_file():
        return
    try:
        data = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return
    data["scenes"] = [s for s in data.get("scenes") or [] if s.get("id") != scene_id]
    INDEX_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _plan_from_pairs(
    od_pairs: list[dict[str, Any]],
    edges: dict[str, dict[str, Any]],
    junctions: dict[str, tuple[float, float]],
) -> tuple[list[dict], list[dict], list[str], list[dict[str, Any]]]:
    """按导入的 OD 对生成进出口，side 用「进口方位 / 其对向」保证 T5 配对出来是同一条 OD。

    返回 (entry_edges, exit_edges, notes, 真正生效的 OD 对)。
    T5 按方向配对，一个方向只能挂一条 OD，所以同方向的重复 OD 会被丢掉——
    这也是"逐条 OD 流量"要等 T5 支持的原因。
    """
    notes: list[str] = []
    entries: list[dict[str, Any]] = []
    exits: list[dict[str, Any]] = []
    kept: list[dict[str, Any]] = []
    used_entry_side: set[str] = set()
    dropped: list[str] = []

    for pair in od_pairs:
        src, dst = pair["from"], pair["to"]
        if src not in edges or dst not in edges:
            missing = src if src not in edges else dst
            raise ImportProblem(f"边 `{missing}` 在路网里不存在（检查 from_edge / to_edge）。")
        entry_side, _ = _edge_sides(edges[src], junctions)
        _, exit_geom = _edge_sides(edges[dst], junctions)
        if entry_side in used_entry_side:
            dropped.append(f"{src}->{dst}")
            continue
        used_entry_side.add(entry_side)
        kept.append(pair)
        exit_side = OPPOSITE[entry_side]
        entries.append(_edge_view(edges[src], entry_side, "entry"))
        exits.append(_edge_view(edges[dst], exit_side, "exit", geom=exit_geom))
        if exit_geom != exit_side:
            notes.append(
                f"`{src}->{dst}` 是转向路径：出口 `{dst}` 几何朝{exit_geom}，"
                f"已把 side 记为{exit_side}（T5 只按方向配对，这样才配得出这条 OD）。"
            )

    if dropped:
        notes.append(
            "以下 OD 与前面的进口方向重复，T5 按方向配对无法区分，已跳过："
            + "、".join(dropped)
            + "。要保留请拆成两个场景，或让 T5 支持逐条 OD 流量。"
        )
    if len(entries) < len(od_pairs):
        notes.append(f"导入 {len(od_pairs)} 条 OD，实际生效 {len(entries)} 条（按方向去重）。")
    return entries, exits, notes, kept


def _plan_from_geometry(
    scene: dict[str, Any],
    junctions: dict[str, tuple[float, float]],
    edges: dict[str, dict[str, Any]],
) -> tuple[list[dict], list[dict]]:
    """没有需求文件时的兜底：用 make_scene 已经算好的边界边，side 归一成 4 向。"""
    entries: list[dict[str, Any]] = []
    exits: list[dict[str, Any]] = []
    used_entry: set[str] = set()
    used_exit: set[str] = set()

    for raw, kind, used, bucket in (
        (scene.get("entry_edges") or [], "entry", used_entry, entries),
        (scene.get("exit_edges") or [], "exit", used_exit, exits),
    ):
        for item in raw:
            edge = edges.get(item.get("id"))
            if edge is None:
                continue
            entry_side, exit_side = _edge_sides(edge, junctions)
            side = entry_side if kind == "entry" else exit_side
            if side in used:
                continue
            used.add(side)
            bucket.append(_edge_view(edge, side, kind))
    return entries, exits


def _edge_view(edge: dict[str, Any], side: str, kind: str, geom: str | None = None) -> dict[str, Any]:
    view = {
        "id": edge["id"],
        "from": edge["from"],
        "to": edge["to"],
        "side": side,
        "label": f"{side}侧{'入口' if kind == 'entry' else '出口'}",
        "primary": True,
        "lanes": edge.get("lanes", 1),
        "length_m": edge.get("length_m", 0.0),
    }
    if geom is not None:
        view["side_geometric"] = geom
    return view


def _total_vph(od_pairs: list[dict[str, Any]] | None, fallback: float) -> float:
    if not od_pairs:
        return fallback
    values = [p["vph"] for p in od_pairs if p.get("vph")]
    return sum(values) if values else fallback


def _flows_from_pairs(od_pairs: list[dict[str, Any]] | None, fallback: float) -> float:
    """flows 口径的默认值：有逐条流量就用总量，否则沿用兜底值。"""
    return _total_vph(od_pairs, fallback)


def _load_index() -> list[dict[str, Any]]:
    if not INDEX_PATH.is_file():
        return []
    try:
        data = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []
    return data.get("scenes") or []


def _patch_index(scene_id: str, scene: dict[str, Any]) -> None:
    """把 index.json 里这条记录改成导入场景该有的样子（build() 写的是 preset）。"""
    data = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
    for entry in data.get("scenes") or []:
        if entry.get("id") != scene_id:
            continue
        entry.update(
            {
                "type": "imported",
                "name": scene.get("name"),
                "scene": f"scenes/{scene_id}/scene.json",
                "net": scene.get("net"),
                "routes": scene.get("routes"),
                "default_params": scene.get("default_params"),
                "description": scene.get("description"),
                "has_tls": bool((scene.get("tls") or {}).get("has_tls")),
                "strategies": [],
            }
        )
    data["updated_at"] = datetime.now().strftime("%Y-%m-%d")
    INDEX_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------
# 校验：T5 真正会走的那条路径能不能通（比静态检查更接近真跑）
# --------------------------------------------------------------------------
def verify_od_pairs(
    net_path: Path,
    scene: dict[str, Any],
    vph: float,
    duration: float,
    seed: int = 42,
) -> tuple[bool, list[tuple[str, str]], str]:
    """用 T5 自己的 pair_demand / write_trips / duarouter 试算一遍。

    返回 (是否通过, T5 实际会用的 OD 对, 说明)。duarouter 走不通时说明里带尾部日志。
    """
    from t5.run_case import find_sumo_tools, pair_demand, run_duarouter, write_trips

    try:
        pairs = pair_demand(scene)
    except RuntimeError as exc:
        return False, [], str(exc)

    try:
        _sumo, duarouter, _home = find_sumo_tools()
    except RuntimeError as exc:  # SUMO 没装
        return False, pairs, f"找不到 SUMO 工具：{exc}"

    with tempfile.TemporaryDirectory(prefix="chatsumo_import_") as tmp:
        tmp_dir = Path(tmp)
        trips = write_trips(pairs, vph, duration, seed, tmp_dir / "trips.trips.xml")
        try:
            run_duarouter(duarouter, net_path, trips, tmp_dir / "routes.rou.xml", seed)
        except subprocess.TimeoutExpired:
            # T5 的 run_duarouter 带 timeout=180，但 TimeoutExpired 不是 RuntimeError，
            # 以前会一路穿到 UI，导致页面崩栈且已登记的场景不回滚。
            return False, pairs, (
                "duarouter 试算超过 180 s 未完成。路网可能过大或 OD 不可达，"
                "建议先拆分路网，或只用主进口导入。"
            )
        except RuntimeError as exc:
            return False, pairs, str(exc)
        except Exception as exc:  # 任何意外都当作"试算不通过"，让调用方回滚
            return False, pairs, f"duarouter 试算异常：{type(exc).__name__}: {exc}"
    return True, pairs, "T5 会按上面的 OD 生成需求，duarouter 试算连通。"


def summarize(scene: dict[str, Any]) -> dict[str, Any]:
    """给 UI 展示用的摘要。"""
    tls = scene.get("tls") or {}
    return {
        "edges": len(scene.get("edges") or []),
        "junctions": scene.get("junction_count", 0),
        "entries": len(scene.get("entry_edges") or []),
        "exits": len(scene.get("exit_edges") or []),
        "has_tls": bool(tls.get("has_tls")),
        "programs": len(tls.get("programs") or []),
        "vph": (scene.get("default_params") or {}).get("routes", {}).get("vph"),
        "duration_s": (scene.get("default_params") or {}).get("run", {}).get("duration_s"),
    }
