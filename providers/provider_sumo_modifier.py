# providers/provider_sumo_modifier.py
import sys
import os
import logging
import xml.etree.ElementTree as ET
import subprocess
from typing import Optional, List, Dict, Any
from difflib import get_close_matches

from fastmcp import FastMCP

from Modification.remove_edge import EdgeRemove
from NetGenerate.net_generate import NetGenerate  # noqa: F401  (kept for compatibility)

logging.basicConfig(stream=sys.stderr, level=logging.INFO)
logger = logging.getLogger(__name__)

mcp = FastMCP("sumo-modifier")

def _open_log(out_dir: str, name: str):
    os.makedirs(out_dir, exist_ok=True)
    return open(os.path.join(out_dir, name), "w", encoding="utf-8")


def _sumo_tool(tool_name: str) -> str:
    sumo_home = os.environ.get("SUMO_HOME")
    if sumo_home:
        candidate = os.path.join(sumo_home, "tools", tool_name)
        if os.path.exists(candidate):
            return candidate
    raise RuntimeError(
        f"SUMO tool '{tool_name}' was not found. Set SUMO_HOME to your SUMO installation root."
    )


def _list_edge_ids(net_path: str, limit: int = 50000):
    """List non-internal edge ids from SUMO net.xml (best-effort)."""
    ids = []
    tree = ET.parse(net_path)
    root = tree.getroot()
    for e in root.findall("edge"):
        eid = e.get("id")
        if not eid:
            continue
        if eid.startswith(":"):   # internal edges
            continue
        ids.append(eid)
        if len(ids) >= limit:
            break
    return ids

def _read_sumocfg_paths(cfg_path: str) -> Dict[str, Optional[str]]:
    """Best-effort parse of common SUMO config file paths."""
    cfg_abs = os.path.abspath(cfg_path)
    tree = ET.parse(cfg_abs)
    root = tree.getroot()

    def _get(tag: str) -> Optional[str]:
        node = root.find(f"./{tag}")
        if node is None:
            return None
        return (node.get("value") or "").strip() or None

    return {
        "cfg": cfg_abs,
        "net": _get("net-file"),
        "routes": _get("route-files"),
        "additional": _get("additional-files"),
    }


def _sumocfg_add_additional(cfg_path: str, add_path: str) -> str:
    cfg_abs = os.path.abspath(cfg_path)
    add_abs = os.path.abspath(add_path)
    tree = ET.parse(cfg_abs)
    root = tree.getroot()

    add = root.find("./additional-files")
    if add is None:
        add = ET.SubElement(root, "additional-files")

    val = (add.get("value", "") or "").strip()
    parts = [p for p in val.split() if p]

    rel = os.path.relpath(add_abs, os.path.dirname(cfg_abs))
    if rel not in parts:
        parts.append(rel)
        add.set("value", " ".join(parts))
        tree.write(cfg_abs, encoding="utf-8")

    return add_abs

def _write_tllogic(
    add_path: str,
    tl_id: str,
    cycle: float,
    splits: List[float],
    phases: Optional[List[str]] = None,
    offset: float = 0.0,
) -> str:
    """
    Write a fixed-time traffic light program into a standalone .add.xml file.

    Parameters
    ----------
    splits:
        Green fractions that should sum to <= 1.0. Remaining time is used for yellow/all-red.
        If you provide `phases`, this is used only to set a uniform duration per phase.
    phases:
        Optional SUMO phase strings like 'GrGr', 'ryry', etc. Must match the junction layout.
    """
    os.makedirs(os.path.dirname(add_path), exist_ok=True)

    cycle = float(cycle)
    splits = [max(0.0, float(s)) for s in (splits or [])]
    total_green = sum(splits)

    # Allocate leftover to yellow/all-red (simple default)
    yell_allred = max(0.0, 1.0 - total_green)
    greens = [max(1, int(round(cycle * s))) for s in splits] if splits else []
    yellow = int(round(cycle * min(0.10, yell_allred)))  # crude default
    allred = int(round(cycle * max(0.0, yell_allred - (yellow / cycle if cycle > 0 else 0.0))))

    lines = ["<additional>"]
    lines.append(f'  <tlLogic id="{tl_id}" type="static" programID="opt" offset="{int(offset)}">')

    if phases:
        # Use provided phase states; if durations not provided, use equal split
        per = max(1, int(round(cycle / max(1, len(phases)))))
        for p in phases:
            lines.append(f'    <phase duration="{per}" state="{p}"/>')
    else:
        # Generic placeholder phase states (works only for some simple intersections)
        if not greens:
            greens = [max(1, int(round(cycle * 0.5))), max(1, int(round(cycle * 0.5)))]
        for g in greens:
            lines.append(f'    <phase duration="{g}" state="GrGr"/>')
            if yellow:
                lines.append(f'    <phase duration="{yellow}" state="yryy"/>')
            if allred:
                lines.append(f'    <phase duration="{allred}" state="rrrr"/>')

    lines.append("  </tlLogic>")
    lines.append("</additional>")

    with open(add_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    return add_path


def _write_program_xml_as_additional(add_path: str, program_xml: str) -> str:
    """Wrap a raw <tlLogic ...>...</tlLogic> program into an <additional> file."""
    os.makedirs(os.path.dirname(add_path), exist_ok=True)

    program_xml = (program_xml or "").strip()
    if not program_xml:
        raise ValueError("program_xml is empty")

    # Accept either a full <additional>...</additional> or a raw <tlLogic ...>.
    if "<additional" in program_xml:
        content = program_xml
    else:
        content = "<additional>\n" + program_xml + "\n</additional>\n"

    # Quick sanity check: must contain tlLogic
    if "<tlLogic" not in content:
        raise ValueError("program_xml must contain a <tlLogic ...> element")

    with open(add_path, "w", encoding="utf-8") as f:
        f.write(content)

    return add_path


def _normalize_splits(demands: List[float], min_split: float = 0.05) -> List[float]:
    demands = [max(0.0, float(x)) for x in (demands or [])]
    if not demands or sum(demands) <= 0:
        return []

    total = sum(demands)
    raw = [d / total for d in demands]

    # Enforce a minimum split, then renormalize (simple, robust)
    k = len(raw)
    raw = [max(min_split, r) for r in raw]
    s = sum(raw)
    raw = [r / s for r in raw]

    # Ensure sum <= 1.0 (leave time for yellow/all-red); cap greens at 0.9
    cap = 0.90
    if sum(raw) > cap:
        raw = [r * (cap / sum(raw)) for r in raw]

    return raw


def _estimate_phase_demands_from_routes(
    route_path: str,
    phase_edge_groups: List[List[str]],
) -> List[float]:
    """Count vehicles whose route starts with an edge in each group.

    This is intentionally *simple* and fast; you can replace it later with detector-based
    demand estimation if you add E1/E2 detectors.
    """
    if not route_path or not os.path.exists(route_path):
        raise FileNotFoundError(f"route_path not found: {route_path}")

    groups = [set(g) for g in (phase_edge_groups or [])]
    if not groups:
        return []

    counts = [0.0 for _ in groups]
    tree = ET.parse(route_path)
    root = tree.getroot()

    # vehicles can be <vehicle> or <flow>. We count both as 1 by default.
    for veh in root.findall(".//vehicle") + root.findall(".//flow"):
        route = veh.find("./route")
        if route is None:
            continue
        edges = (route.get("edges") or "").strip().split()
        if not edges:
            continue
        first = edges[0]
        for i, g in enumerate(groups):
            if first in g:
                counts[i] += 1.0
                break

    return counts


# -------------------------
# MCP tools
# -------------------------

@mcp.tool()
def tls_apply_program(cfg_path: str, tl_id: str, cycle: float, splits: list[float], offset: float = 0.0) -> dict:
    """Create/attach a fixed-time TLS program for a junction.

    Notes
    -----
    - This writes an additional file `tls_<tl_id>_opt.add.xml` next to the cfg.
    - It also edits the .sumocfg to include the additional file.
    """
    cfg_abs = os.path.abspath(cfg_path)
    add_path = os.path.join(os.path.dirname(cfg_abs), f"tls_{tl_id}_opt.add.xml")
    tlf = _write_tllogic(add_path, tl_id, cycle, splits, offset=offset)
    _sumocfg_add_additional(cfg_abs, tlf)
    return {"artifacts": {"cfg": cfg_abs, "additional": tlf, "tl_id": tl_id, "splits": splits, "cycle": cycle}}


@mcp.tool()
def tls_set_program(cfg_path: str, tls_id: str, program_xml: str) -> dict:
    """Attach a custom SUMO <tlLogic> program to a .sumocfg.

    This tool matches the agent-side MODIFY op `tls_set_program` expectation.
    """
    cfg_abs = os.path.abspath(cfg_path)
    add_path = os.path.join(os.path.dirname(cfg_abs), f"tls_{tls_id}_custom.add.xml")
    addf = _write_program_xml_as_additional(add_path, program_xml)
    _sumocfg_add_additional(cfg_abs, addf)
    return {"artifacts": {"cfg": cfg_abs, "additional": addf, "tl_id": tls_id}}


@mcp.tool()
def tls_optimize_and_apply(
    cfg_path: str,
    tl_id: str,
    cycle: float = 90.0,
    min_split: float = 0.08,
    offset: float = 0.0,
    route_path: Optional[str] = None,
    phase_edge_groups: Optional[List[List[str]]] = None,
    demands: Optional[List[float]] = None,
) -> dict:
    """Traffic light optimization (simple split optimizer) + apply.

    You can drive this in two ways:
    1) Provide `demands=[...]` directly (one demand per phase).
    2) Provide `route_path` and `phase_edge_groups` to estimate demands from routes.

    The optimizer returns green splits proportional to demand, with a minimum split floor,
    and keeps 10% of cycle time reserved for intergreen (yellow/all-red).
    """
    cfg_abs = os.path.abspath(cfg_path)

    # Resolve route_path from cfg if not provided
    if route_path is None:
        cfg_info = _read_sumocfg_paths(cfg_abs)
        if cfg_info.get("routes"):
            route_path = os.path.join(os.path.dirname(cfg_abs), cfg_info["routes"])
            route_path = os.path.abspath(route_path)

    # Determine phase demands
    if demands is not None:
        phase_demands = [float(x) for x in demands]
    elif route_path and phase_edge_groups:
        phase_demands = _estimate_phase_demands_from_routes(route_path, phase_edge_groups)
    else:
        # Safe default: 2-phase equal split
        phase_demands = [1.0, 1.0]

    splits = _normalize_splits(phase_demands, min_split=float(min_split))
    if not splits:
        splits = [0.45, 0.45]  # fallback

    res = tls_apply_program(cfg_abs, tl_id, float(cycle), splits, offset=float(offset))
    res["optimization"] = {
        "method": "proportional_splits",
        "demands": phase_demands,
        "splits": splits,
        "cycle": float(cycle),
        "route_path": route_path,
    }
    return res


@mcp.tool()
def remove_edge(net_path: str, edge_id: str, volume: int, out_dir: str = "./runs/tmp") -> dict:
    """Remove an edge from the network via netconvert (and rebuild routes crudely)."""
    try:
        edge = EdgeRemove()
        logging.info(f"Removing edge {edge_id} from net {net_path}")
        # If this raises or returns an error string, handle below
        ret = edge.remove_edge_or_lane(
            net_path, edge_id, remove_lane=False, lane_index=None, out_dir=out_dir
        )

        logging.info(f"Edge removal result: {ret}")
        
        # Some implementations return a string message instead of raising
        if isinstance(ret, str) and "No edge found" in ret:
            raise ValueError(ret)

    except Exception as e:
        msg = str(e)
        if "No edge found" in msg or "No edge found with the name" in msg:
            # Provide candidates for self-healing
            try:
                all_edges = _list_edge_ids(net_path)
                candidates = get_close_matches(edge_id, all_edges, n=5, cutoff=0.6)
            except Exception:
                candidates = []
            
            return {
                "status": "error",
                "error_type": "EDGE_NOT_FOUND",
                "message": ret,
                "requested_edge_id": edge_id,
                "candidates": candidates,
                "requires_user_input": True,
                "user_request": {
                    "title": "Road/edge not found",
                    "instructions": (
                        "I cannot find the specified road/edge in the current network. "
                        "Please provide a valid origin/destination road (or pick one candidate edge_id)."
                    ),
                    "fields": ["origin_road (or from_edge)", "destination_road (or to_edge)", "vph (optional)"],
                    "candidates": candidates[:8],
                    "examples": [
                        "from_edge=... , to_edge=... , vph=600",
                        "origin road: Chamberlain Way; destination road: Albany Avenue; vph=600"
                    ],
                },
                "artifacts": {"net": net_path},
                }
        # Unknown error: pass through
        return {
            "status": "error",
            "error_type": "REMOVE_EDGE_FAILED",
            "message": msg,
            "requested_edge_id": edge_id,
            "artifacts": {"net": net_path},
        }

    routes_path = os.path.join(out_dir, "routes.rou.xml")
    
    # Only generate trips if removal succeeded
    trips_cmd = [
        sys.executable,
        _sumo_tool("randomTrips.py"),
        "-v",
        "-n",
        net_path,
        "--fringe-factor",
        "12",
        "--insertion-rate",
        str(volume),
        "-r",
        routes_path,
    ]
    with _open_log(out_dir, "remove_edge.log") as logf:
        rc = subprocess.call(trips_cmd, stdout=logf, stderr=logf, stdin=subprocess.DEVNULL)

    logging.info(f"randomTrips returned code {rc}")
    
    return {
        "status": "ok",
        "applied": (rc == 1),
        "artifacts": {
            "net": net_path,
            "edge_removed": edge_id,
            "routes": routes_path,
        },
        "warnings": [] if rc == 1 else [f"randomTrips returned code {rc} (see remove_edge.log)"],
    }


if __name__ == "__main__":
    # Run over stdio (simplest for local development); you can also switch to
    # mcp.run_http(host, port).
    mcp.run(show_banner=False)
