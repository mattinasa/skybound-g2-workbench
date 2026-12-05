"""动态网格路网模块：按自然语言参数生成任意 N×N 信号网格 + 逐进口车流 + 多路口配时。

设计红线（与 chat_sim.py 一致）
--------------------------------
1. 大模型只输出结构化参数，本模块用 netgenerate / 固定模板生成所有 XML；
   模型不接触任何 SUMO XML / 代码。
2. 跟驰/换道/公交/信号全部 SUMO 内置 rule-based：不写 carFollowModel /
   laneChangeModel；信号用 netgenerate 原生 4 相位 state 模板 + 配时参数，
   actuated 用 SUMO 内置感应控制（minDur/maxDur + gap 参数）。
3. 所有参数白名单钳制；路网几何、信号 state、进口边全部从真实 net.xml 读取，
   不臆造边名/车道数/坐标。

对外接口
--------
    resolve_runtime(params, out_dir, tools, log) -> dict
        统一运行时场景：{scene_id, net:Path, scene:dict, pairs, dynamic,
                        edge_flows:dict, flow_desc:dict}
    build_tls_additional(runtime, strategy, params, out_dir, log) -> Path
        为路网每个信号路口生成 actuated/static 附加文件（支持配时参数）
    resolve_event_edge(runtime, spec) -> dict | None
        把「北第一个进口」/ N2C / 直接 edge id 解析成进口边信息
    event_marker(runtime, edge_info, params) -> dict
        从路网真实几何算占道标注坐标

    generate_grid_net(n, length_m, attach_m, out_dir, netgenerate) -> Path
    scene_from_net(net, scene_id) -> dict
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

# 方向中文 <-> 边界节点前缀（netgenerate 网格：bottom/top/left/right + 索引）
SIDE_OF_PREFIX = {
    "bottom": "南", "top": "北", "left": "西", "right": "东",
}
SIDE_KEYS = ("北", "南", "东", "西")
# 中文方向 -> 该方向进口边在几何轴上的排序键（北/南按 x，东/西按 y）
CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
          "1": 1, "2": 2, "3": 3, "4": 4, "5": 5}


# --------------------------------------------------------------------------
# 路网生成
# --------------------------------------------------------------------------
def _tls_junction_ids(n: int) -> list[str]:
    """netgenerate 网格路口 id：字母=x 列(A..)，数字=y 行(0..)。"""
    return [f"{chr(65 + col)}{row}" for col in range(n) for row in range(n)]


def generate_grid_net(n: int, length_m: float, attach_m: float,
                      out_dir: Path, netgenerate: Path) -> Path:
    """用 netgenerate 生成 n×n 带信号网格路网，返回 net 文件。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    net = out_dir / "net.net.xml"
    tls_ids = _tls_junction_ids(n)
    cmd = [
        str(netgenerate), "--grid",
        "--grid.number", str(n),
        "--grid.length", f"{length_m:g}",
        "--grid.attach-length", f"{attach_m:g}",
        "--tls.set", ",".join(tls_ids),
        "--output-file", str(net),
    ]
    # SUMO netgenerate 在后台服务进程里会 rc=5（无输出）：其子进程需要
    # SUMO_HOME 环境变量（命令行 shell 里有、后台进程没有）。显式注入。
    env = os.environ.copy()
    sumo_home = netgenerate.parent.parent  # .../SUMO/bin/netgenerate.exe -> .../SUMO
    if sumo_home.is_dir():
        env["SUMO_HOME"] = str(sumo_home)

    last_err = ""
    for attempt in range(3):
        if net.is_file():
            try:
                net.unlink()
            except OSError:
                pass
        proc = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL, cwd=str(out_dir), timeout=120, env=env,
        )
        if proc.returncode == 0 and net.is_file():
            return net
        last_err = (f"rc={proc.returncode} "
                    f"out={(proc.stdout or '')[-300:]} err={(proc.stderr or '')[-300:]}")
    raise RuntimeError(
        f"netgenerate({n}x{n}) 连续 3 次失败：{last_err} "
        f"cmd={' '.join(str(x) for x in cmd)}"
    )


def _parse_shape(raw: str | None) -> list[tuple[float, float]]:
    if not raw:
        return []
    try:
        return [tuple(float(v) for v in pt.split(",")[:2]) for pt in raw.split()]
    except (ValueError, TypeError):
        return []


def scene_from_net(net: Path, scene_id: str) -> dict[str, Any]:
    """从真实 net.xml 解析入口/出口边、信号 state 模板、路口坐标。"""
    root = ET.parse(net).getroot()
    junctions: dict[str, dict] = {}
    for jn in root.iter("junction"):
        jid = jn.get("id") or ""
        if jid.startswith(":"):
            continue
        try:
            jx, jy = float(jn.get("x", 0)), float(jn.get("y", 0))
        except (TypeError, ValueError):
            continue
        junctions[jid] = {"id": jid, "x": jx, "y": jy}

    def boundary_side(node: str) -> str | None:
        for pref, side in SIDE_OF_PREFIX.items():
            if node.startswith(pref):
                return side
        return None

    entries: list[dict] = []
    exits: list[dict] = []
    for e in root.findall("edge"):
        src, dst = e.get("from", ""), e.get("to", "")
        src_side, dst_side = boundary_side(src), boundary_side(dst)
        lanes = e.findall("lane")
        shape = _parse_shape(lanes[0].get("shape")) if lanes else []
        length = round(float(lanes[0].get("length", 0.0)), 2) if lanes else 0.0
        if src_side and dst in junctions and dst not in ("",):
            # 边界 -> 内部路口 = 进口（车由外向内）
            entries.append({
                "id": e.get("id"), "side": src_side, "from": src, "to": dst,
                "lanes": len(lanes), "speed_ms": 13.89, "length_m": length,
                "shape": shape,
            })
        elif src in junctions and dst_side:
            exits.append({
                "id": e.get("id"), "side": dst_side, "from": src, "to": dst,
                "lanes": len(lanes), "speed_ms": 13.89, "length_m": length,
                "shape": shape,
            })

    # 每条边一个 lane 时 side 由边界前缀给出；内部相连边（如 A0A1）不算进口。
    # 信号 state 模板：从每个 tlLogic 的相位读 state + 基础 duration。
    tls_states: dict[str, list[dict]] = {}
    for tl in root.findall("tlLogic"):
        tid = tl.get("id")
        if not tid:
            continue
        phases = []
        for ph in tl.findall("phase"):
            try:
                dur = float(ph.get("duration", 0))
            except (TypeError, ValueError):
                dur = 0.0
            phases.append({"duration": dur, "state": ph.get("state", "")})
        tls_states[tid] = phases

    bounds_pts = [p for e in entries + exits for p in e["shape"]]
    xs = [p[0] for p in bounds_pts] or [0.0]
    ys = [p[1] for p in bounds_pts] or [0.0]
    return {
        "id": scene_id,
        "type": "dynamic_grid",
        "net": str(net),
        "entry_edges": entries,
        "exit_edges": exits,
        "junctions": junctions,
        "tls_states": tls_states,
        "tls_ids": list(tls_states),
        "bounds": {"min_x": min(xs), "max_x": max(xs),
                   "min_y": min(ys), "max_y": max(ys)},
        "junction_count": len([j for j in junctions if j[0].isalpha()]),
    }


# --------------------------------------------------------------------------
# 逐进口车流映射
# --------------------------------------------------------------------------
def build_edge_flows(scene: dict, direction_flows: dict[str, float]) -> dict[str, float]:
    """把每个方向的合计流量均分到该方向所有进口边；返回 {edge_id: vph}。"""
    flows: dict[str, float] = {}
    for side in SIDE_KEYS:
        edges = [e for e in scene["entry_edges"] if e["side"] == side]
        if not edges:
            continue
        total = float(direction_flows.get(side, 0.0))
        per = total / len(edges)
        for e in edges:
            flows[e["id"]] = round(per, 2)
    return flows


# --------------------------------------------------------------------------
# 多路口信号附加文件（配时参数化）
# --------------------------------------------------------------------------
def build_tls_additional(runtime: dict, strategy: str, params: dict,
                         out_dir: Path, log: list[dict]) -> Path:
    """为路网每个信号路口生成 static/actuated tlLogic。

    state 相位序列直接复用路网 netgenerate 生成的模板（真实几何），只按
    cycle_s / green_split 重算 duration；actuated 给绿相位加 minDur/maxDur
    与 gap 参数，走 SUMO 内置感应控制。不手写相位灯色。
    """
    scene = runtime["scene"]
    tls_states: dict[str, list[dict]] = scene.get("tls_states") or {}
    if not tls_states:
        raise RuntimeError("路网无信号路口，无法生成信号附加文件")

    cycle = float(params.get("cycle_s", 90.0))
    split = float(params.get("green_split", 0.5))
    split = max(0.25, min(0.75, split))
    yellow = 3.0
    green_total = max(cycle - 2 * yellow, 10.0)
    g_main = round(green_total * split, 1)
    g_cross = round(green_total - g_main, 1)

    def new_duration(idx: int, orig: float) -> float:
        # 4 相位模板：0 主绿 / 1 黄 / 2 次绿 / 3 黄
        return [g_main, yellow, g_cross, yellow][idx % 4] if idx < 4 else orig

    lines = ['<?xml version="1.0" encoding="UTF-8"?>', "<additional>"]
    for tid, phases in tls_states.items():
        program = f"{strategy}_generated"
        if strategy == "actuated":
            lines.append(
                f'    <tlLogic id="{tid}" type="actuated" programID="{program}" offset="0">')
            lines.append('        <param key="max-gap" value="3.0"/>')
            lines.append('        <param key="detector-gap" value="2.0"/>')
            lines.append('        <param key="passing-time" value="2.0"/>')
        else:
            lines.append(
                f'    <tlLogic id="{tid}" type="static" programID="{program}" offset="0">')
        for idx, ph in enumerate(phases[:4]):
            dur = new_duration(idx, ph["duration"])
            state = ph["state"]
            if strategy == "actuated" and idx % 2 == 0:
                # 绿相位：感应控制，minDur 保底、maxDur 封顶
                mn = 8.0
                mx = max(float(dur) + 18.0, mn + 5.0)
                lines.append(
                    f'        <phase duration="{dur:g}" minDur="{mn:g}" maxDur="{mx:g}" '
                    f'state="{state}"/>')
            else:
                lines.append(f'        <phase duration="{dur:g}" state="{state}"/>')
        lines.append("    </tlLogic>")

    lines.append("</additional>")
    out_dir.mkdir(parents=True, exist_ok=True)
    name = f"tls_{strategy}.add.xml"
    path = out_dir / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    log.append({
        "stage": "skill", "name": "signal_program",
        "params": {"strategy": strategy, "junction_count": len(tls_states),
                   "cycle_s": cycle, "green_split": split,
                   "green_main_s": g_main, "green_cross_s": g_cross},
        "outputs": [name],
        "note": (f"SUMO 内置{'感应控制' if strategy == 'actuated' else '固定配时'}，"
                 f"{len(tls_states)} 路口，相位灯色复用路网模板"),
    })
    return path


# --------------------------------------------------------------------------
# 占道位置解析 + 标注坐标
# --------------------------------------------------------------------------
def _entry_order_key(e: dict) -> tuple:
    """进口边在几何轴上的排序键：北/南按 x 升序，东/西按 y 升序。"""
    shape = e.get("shape") or []
    if shape:
        cx = sum(p[0] for p in shape) / len(shape)
        cy = sum(p[1] for p in shape) / len(shape)
    else:
        cx = cy = 0.0
    return (cx if e["side"] in ("北", "南") else cy, e["id"])


def resolve_event_edge(runtime: dict, spec: str | None) -> dict | None:
    """把语义位置解析成进口边：
      - 「北第一个进口」「北1」「北进口1」「N1」→ 北侧第 1 条进口
      - 「南第二个进口」「西2」等
      - cross_1x1 别名 N2C/S2C/E2C/W2C
      - 直接 edge id（如 top0A1）
    """
    scene = runtime["scene"]
    entries: list[dict] = scene["entry_edges"]
    if not spec:
        return None
    s = str(spec).strip()

    # 1) 直接 edge id
    for e in entries:
        if e["id"] == s or e["id"].upper() == s.upper():
            return e

    # 2) cross_1x1 别名（北/南/东/西 -> C），默认取第 1 个进口
    alias_side = {"N2C": "北", "S2C": "南", "E2C": "东", "W2C": "西"}
    head = s.upper().split("_")[0]
    idx = 1
    if head in alias_side:
        side = alias_side[head]
    else:
        # 3) 语义：「北第一个进口」「北2」「N1」「西进口二」
        m = re.search(r"([北南东西NSEWnsew])\s*(?:进口|侧|向)?\s*(第)?\s*([一二三四五1-5])", s)
        if not m:
            return None
        letter = m.group(1).upper()
        side = {"N": "北", "S": "南", "E": "东", "W": "西"}.get(letter, letter)
        idx = CN_NUM.get(m.group(3), 1)
    if side not in SIDE_KEYS:
        return None
    candidates = sorted([e for e in entries if e["side"] == side], key=_entry_order_key)
    if not candidates:
        return None
    return candidates[max(0, min(int(idx) - 1, len(candidates) - 1))]


def event_marker(runtime: dict, edge: dict, params: dict) -> dict:
    """从进口边真实几何算占道标注坐标（距路口中心约 45m 的进口道中心）。"""
    side = edge["side"]
    shape = edge.get("shape") or []
    # shape 从边界指向路口；取靠近路口一端往回 45m 的点
    if len(shape) >= 2:
        ax, ay = shape[-2]
        bx, by = shape[-1]
        import math
        seg = math.hypot(bx - ax, by - ay) or 1.0
        back = min(45.0, seg * 0.6)
        tx = bx - (bx - ax) / seg * back
        ty = by - (by - ay) / seg * back
        x, y = round(tx, 1), round(ty, 1)
    else:
        x = y = 0.0
    etype = params.get("event_type", "workzone")
    return {
        "edge": edge["id"], "side": side,
        "alias": f"{side}进口", "x": x, "y": y,
        "start_s": params.get("event_start_s", 0),
        "end_s": params.get("event_end_s", 0),
        "label": ("🚧 缓行拥堵区" if etype == "congestion" else "🚧 占道施工区"),
        "event_type": etype,
    }


# --------------------------------------------------------------------------
# 统一运行时解析
# --------------------------------------------------------------------------
def resolve_runtime(params: dict, out_dir: Path, tools: dict,
                    log: list[dict]) -> dict:
    """按 template 生成/加载路网，统一返回运行时场景对象。"""
    template = params.get("template", "cross_1x1")
    n = int(params.get("grid_n", 2)) if template.startswith("grid") else 1
    dynamic = template.startswith("grid")

    if dynamic:
        length = float(params.get("grid_length_m", 200.0))
        attach = float(params.get("grid_attach_m", 100.0))
        net = generate_grid_net(n, length, attach, out_dir,
                                tools["netgenerate"])
        scene = scene_from_net(net, f"grid_{n}x{n}")
        log.append({
            "stage": "skill", "name": "select_road_net", "phase": "select_road_net",
            "params": {"template": template, "grid_n": n,
                       "grid_length_m": length, "grid_attach_m": attach},
            "outputs": ["net.net.xml"],
            "note": (f"netgenerate 动态生成 {n}x{n} 信号网格（{scene['junction_count']} 路口），"
                     "几何/信号从真实路网读取，非预设拼装"),
        })
    else:
        from t5.run_case import load_scene
        scene = load_scene("single_tls")
        net = Path("scenes/single_tls/net.net.xml")
        log.append({
            "stage": "skill", "name": "select_road_net", "phase": "select_road_net",
            "params": {"template": "cross_1x1", "scene_id": "single_tls",
                       "net": "net.net.xml"},
            "outputs": ["net.net.xml"],
            "note": "选用预设校验好的十字路口 single_tls.net.xml（可复现基准）",
        })

    from t5.run_case import pair_demand
    pairs = pair_demand(scene)
    edge_flows = build_edge_flows(scene, params.get("direction_flows", {}))
    return {
        "scene_id": scene["id"],
        "net": net,
        "scene": scene,
        "pairs": pairs,
        "dynamic": dynamic,
        "grid_n": n,
        "edge_flows": edge_flows,
    }
