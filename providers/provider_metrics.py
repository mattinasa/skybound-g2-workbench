# providers/provider_metrics.py
# FastMCP metrics provider (no stdout pollution; JSON-only returns)
import os
import sys
import logging
import xml.etree.ElementTree as ET
from typing import Dict, Any, List, Tuple, Optional

try:
    from fastmcp import FastMCP
except ImportError:
    # Compatibility with the older package name.
    from mcp.server.fastmcp import FastMCP  # type: ignore

logging.basicConfig(stream=sys.stderr, level=logging.INFO)
mcp = FastMCP("traffic-metrics")


# ---------------------------
# Helpers (pure functions)
# ---------------------------

def _require_file(path: str, name: str) -> None:
    if not path or not os.path.isfile(path):
        raise FileNotFoundError(f"{name} not found: {path}")

def _parse_tripinfo(tripinfo_xml: str) -> List[ET.Element]:
    _require_file(tripinfo_xml, "tripinfo xml")
    root = ET.parse(tripinfo_xml).getroot()
    return list(root.iter("tripinfo"))

def _parse_edgedata(edgedata_xml: str) -> List[Tuple[str, float]]:
    _require_file(edgedata_xml, "edgedata xml")
    root = ET.parse(edgedata_xml).getroot()
    pairs: List[Tuple[str, float]] = []
    for interval in root.findall("interval"):
        for edge in interval.findall("edge"):
            eid = edge.get("id")
            density = float(edge.get("density", "0"))
            if eid:
                pairs.append((eid, density))
    return pairs

def _get_edge_name_from_net(net_file: str, edge_id: str) -> str:
    # optional nicety; if missing, just return None/edge_id
    try:
        _require_file(net_file, "net file")
        root = ET.parse(net_file).getroot()
        for e in root.findall("edge"):
            if e.get("id") == edge_id:
                return e.get("name") or edge_id
    except Exception:
        pass
    return edge_id

# ---------------------------
# Tools
# ---------------------------

@mcp.tool()
def health() -> Dict[str, Any]:
    """Liveness probe."""
    return {"ok": True}


@mcp.tool()
def tripinfo_mean_speed(path: str, unit: str = "m/s") -> Dict[str, Any]:
    """
    Compute mean speed from routeLength/duration.
    Returns two possible interpretations:
      - mean_of_ratios: average of (L/T) for each vehicle
      - distance_weighted: total distance / total duration (recommended)
    unit: "m/s" or "km/h"
    """
    trips = _parse_tripinfo(path)

    speeds: list[float] = []
    sum_L = 0.0  # meters
    sum_T = 0.0  # seconds

    for t in trips:
        L = float(t.get("routeLength", "0"))   # meters
        T = float(t.get("duration", "0"))      # seconds
        if T > 0:
            speeds.append(L / T)               # m/s
            sum_L += L
            sum_T += T

    mean_of_ratios = (sum(speeds) / len(speeds)) if speeds else 0.0
    distance_weighted = (sum_L / sum_T) if sum_T > 0 else 0.0

    # Unit conversion.
    factor = 3.6 if unit == "km/h" else 1.0
    return {
        "value": 
            mean_of_ratios * factor,
        "count": len(speeds),
        "source": os.path.abspath(path),
    }


@mcp.tool()
def tripinfo_travel_time_summary(path: str, top_n: int = 10) -> Dict[str, Any]:
    """
    Summarize travel times:
      - average duration (s)
      - top-N longest trips: [(trip_id, duration_s)]
    """
    trips = _parse_tripinfo(path)
    durations: Dict[str, float] = {}
    for t in trips:
        tid = t.get("id") or ""
        if not tid:
            continue
        durations[tid] = float(t.get("duration", "0"))
    if not durations:
        return {
            "avg_travel_time_s": 0.0,
            "top_longest": [],
            "count": 0,
            "source": os.path.abspath(path),
        }
    avg_tt = sum(durations.values()) / len(durations)
    top = sorted(durations.items(), key=lambda kv: kv[1], reverse=True)[: max(0, top_n)]
    return {
        "avg_travel_time_s": avg_tt,
        "top_longest": [{"trip_id": k, "duration_s": v} for k, v in top],
        "count": len(durations),
        "source": os.path.abspath(path),
    }

@mcp.tool()
def emissions_total(
    path: str,
    # In analysis.py, everything except electricity_abs is divided by 1e9
    # (g -> t?). Here we expose the unit policy as an option:
    unit: str = "g"  # Supported: "g" (SUMO raw unit, often mg depending on SUMO config), "kg", "t"
) -> Dict[str, Any]:
    """
    Sum <emissions> under each <tripinfo>.
    Keys: CO2_abs, CO_abs, NOx_abs, PMx_abs, fuel_abs, electricity_abs
    unit: convert totals to the requested mass unit (g/kg/t) except electricity_abs (unit: Wh)
    """
    trips = _parse_tripinfo(path)
    totals = {
        "CO2_abs": 0.0,
        "CO_abs": 0.0,
        "NOx_abs": 0.0,
        "PMx_abs": 0.0,
        "fuel_abs": 0.0,
        "electricity_abs": 0.0,  # Wh (no mass-unit conversion applied)
    }
    for t in trips:
        em = t.find("emissions")
        if em is None:
            continue
        for key in totals.keys():
            val = float(em.get(key, "0"))
            totals[key] += val

    # Unit conversion (assuming SUMO outputs mass in g; if your simulation uses mg,
    # first convert to g here by dividing by 1000)
    factor = 1.0
    if unit == "kg":
        factor = 1.0 / 1_000.0
    elif unit == "t":
        factor = 1.0 / 1_000_000.0

    for key in ["CO2_abs", "CO_abs", "NOx_abs", "PMx_abs", "fuel_abs"]:
        totals[key] *= factor

    return {
        "totals": totals,
        "unit": {"mass": unit, "electricity": "Wh"},
        "trips_count": len(trips),
        "source": os.path.abspath(path),
    }

@mcp.tool()
def edgedata_density_summary(
    edgedata_xml: str,
    net_file: Optional[str] = None,
    top_n: int = 10
) -> Dict[str, Any]:
    """
    Aggregate densities from edgeData output:
      - average density per edge
      - top-N edges by average density
    Optionally map edge names using net.xml if provided.
    """
    pairs = _parse_edgedata(edgedata_xml)
    if not pairs:
        return {
            "avg_density_by_edge": {},
            "top_edges": [],
            "source": os.path.abspath(edgedata_xml),
            "net_file": (os.path.abspath(net_file) if net_file else None),
        }

    # Aggregate into edge -> [densities...]
    by_edge: Dict[str, List[float]] = {}
    for eid, d in pairs:
        by_edge.setdefault(eid, []).append(d)

    avg_by_edge = {eid: (sum(vals) / len(vals)) for eid, vals in by_edge.items()}
    top = sorted(avg_by_edge.items(), key=lambda kv: kv[1], reverse=True)[: max(0, top_n)]

    # If net_file is provided, try to map edge IDs to names.
    top_records = []
    for eid, val in top:
        record = {"edge_id": eid, "avg_density_veh_per_km": val}
        if net_file:
            record["name"] = _get_edge_name_from_net(net_file, eid)
        top_records.append(record)

    return {
        "avg_density_by_edge": avg_by_edge,  # Note: this can be large; in production return only top items or paginate
        "top_edges": top_records,
        "count_edges": len(avg_by_edge),
        "source": os.path.abspath(edgedata_xml),
        "net_file": (os.path.abspath(net_file) if net_file else None),
    }


# ---------------------------
# Main
# ---------------------------
if __name__ == "__main__":
    try:
        mcp.run(show_banner=False)  # FastMCP 2.x: default STDIO
    except AttributeError:
        mcp.run_stdio() # Compatibility with older versions
