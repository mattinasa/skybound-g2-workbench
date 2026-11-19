# providers/builder_fastmcp.py
import sys, logging
import time
logging.basicConfig(stream=sys.stderr, level=logging.INFO)

import os, json, subprocess, re
import xml.etree.ElementTree as ET
import numpy as np
from geopy.distance import geodesic
import requests

from typing import Dict, Any, Optional, Sequence
from NetGenerate.net_generate import NetGenerate

# FastMCP pseudocode style: if your version uses fastmcp.Server/fastmcp.tool,
# replace accordingly.
from fastmcp import FastMCP

mcp = FastMCP("sumo-builder")

OVERPASS_ENDPOINTS = [
    # "https://overpass-api.de/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://api.openstreetmap.fr/oapi/interpreter",
]

def _open_log(out_dir: str, name: str):
    os.makedirs(out_dir, exist_ok=True)
    return open(os.path.join(out_dir, name), "w", encoding="utf-8")

# --- NEW UTILITY (optional, for consistent output dir naming) ---
def _safe_city_dir(city_name: str) -> str:
    s = city_name.strip().lower()
    s = re.sub(r"[^a-z0-9]+", "_", s)
    return s.strip("_")

def compute_bbox_geodesic(lat, lon, distance_miles):
    radius_m = float(distance_miles) * 1609.344
    center = (lat, lon)

    north = geodesic(meters=radius_m).destination(center, 0)
    south = geodesic(meters=radius_m).destination(center, 180)
    east  = geodesic(meters=radius_m).destination(center, 90)
    west  = geodesic(meters=radius_m).destination(center, 270)

    bbox = np.array([
        west.longitude,
        south.latitude,
        east.longitude,
        north.latitude,
    ])

    return np.round(bbox, 6)

def download_osm_by_bbox(
    bbox: Sequence[float],
    out_dir: str,
    prefix: str = "osm",
    timeout_s: int = 180,
    max_retries: int = 2,
) -> str:
    """
    bbox = [west, south, east, north]
    return saved .osm.xml path
    """
    west, south, east, north = map(float, bbox)
    os.makedirs(out_dir, exist_ok=True)
    osm_path = os.path.join(out_dir, f"{prefix}.osm.xml")

    query = f"""
    [out:xml][timeout:{timeout_s}];
    (
      way["highway"]({south},{west},{north},{east});
      >;
    );
    out body;
    """

    last_err = None
    for endpoint in OVERPASS_ENDPOINTS:
        for attempt in range(max_retries):
            try:
                logging.info(
                    "Overpass request started: endpoint=%s attempt=%s/%s bbox=%s timeout=%ss",
                    endpoint,
                    attempt + 1,
                    max_retries,
                    [west, south, east, north],
                    timeout_s + 30,
                )
                resp = requests.post(
                    endpoint,
                    data=query.encode("utf-8"),
                    headers={
                        "User-Agent": "ChatSUMO/1.0",
                        "Content-Type": "text/plain; charset=utf-8",
                        "Accept-Encoding": "gzip",
                    },
                    timeout=timeout_s + 30,
                )
                resp.raise_for_status()

                content = resp.content
                if not content.strip():
                    raise RuntimeError("Empty OSM response")

                with open(osm_path, "wb") as f:
                    f.write(content)

                logging.info(
                    "Overpass request succeeded: endpoint=%s bytes=%s saved_to=%s",
                    endpoint,
                    len(content),
                    osm_path,
                )
                return osm_path
            except Exception as e:
                last_err = e
                logging.warning(
                    "Overpass request failed: endpoint=%s attempt=%s/%s error=%s",
                    endpoint,
                    attempt + 1,
                    max_retries,
                    e,
                )
                time.sleep(1.5 * (attempt + 1))

    raise RuntimeError(f"OSM download failed for bbox={bbox}: {last_err}")

############################# mcp tools below #############################
@mcp.tool()
def build_from_realworld(
    city_name: str,
    volume: int,
    distance_miles: float,
    out_dir: Optional[str] = None
) -> Dict[str, Any]:
    city_key = _safe_city_dir(city_name)
    out_dir = out_dir or os.path.abspath(os.path.join("runs", city_key))
    os.makedirs(out_dir, exist_ok=True)
    logging.info(
        "Starting real-world build: city=%s city_key=%s volume=%s distance_miles=%s out_dir=%s",
        city_name,
        city_key,
        volume,
        distance_miles,
        out_dir,
    )

    generator = NetGenerate(city_key, volume)

    lat, lon = generator.get_lat_lon(city_name)
    bbox = compute_bbox_geodesic(lat, lon, distance_miles)
    logging.info("Computed bbox for %s: %s", city_name, bbox.tolist())

    osm_path = download_osm_by_bbox(bbox, out_dir=out_dir, prefix=city_key)
    net_path = generator.convert_osm_to_sumo(osm_path=osm_path, out_dir=out_dir)
    logging.info("SUMO network conversion succeeded: net=%s", net_path)

    return {
        "status": "success",
        "city": city_name,
        "city_key": city_key,
        "center": {"lat": lat, "lon": lon},
        "bbox": {
            "west": float(bbox[0]),
            "south": float(bbox[1]),
            "east": float(bbox[2]),
            "north": float(bbox[3]),
        },
        "artifacts": {
            "osm": osm_path,
            "net": net_path,
            "output_dir": out_dir,
        },
    }

@mcp.tool()
def build_net_from_roundabout(radius: int = 35, lanes: int = 1, out_dir: str = "./runs/tmp") -> Dict[str, Any]:
    """Build a small synthetic preset network (offline, no OSM download).

    NOTE: SUMO 1.28 removed netgenerate's `--roundabout` option, so this now
    generates an equivalent small priority grid ("preset intersection block").
    `radius` is reused as the block length in meters between junctions.
    """
    os.makedirs(out_dir, exist_ok=True)
    net = os.path.join(out_dir, "net.net.xml")
    block_len = max(50, int(radius))
    cmd = [
        "netgenerate",
        "--grid",
        "--grid.number", "3",
        "--grid.length", str(block_len),
        "--default-junction-type", "priority",
        "--default.lanenumber", str(max(1, int(lanes))),
        "-o", net,
    ]
    log_path = os.path.join(out_dir, "netgenerate.log")
    with open(log_path, "w", encoding="utf-8") as logf:
        subprocess.run(
            cmd,
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=logf,
            stderr=logf,
        )
    return {"net": net, "log": log_path}

@mcp.tool()
def write_sumocfg(net: str, routes: str, options: Dict[str, Any] | None = None) -> Dict[str, Any]:
    import os
    options = options or {}

    net_abs = net if os.path.isabs(net) else os.path.abspath(net)
    rou_abs = routes if os.path.isabs(routes) else os.path.abspath(routes)

    cfg_dir = os.path.dirname(net_abs)
    os.makedirs(cfg_dir, exist_ok=True)

    # cfg 与产物默认写到哪里：调用方可用 cfg_path 指定运行目录，
    # 否则会落在路网旁边——对"场景包"来说那等于把冻结的场景配置覆盖掉。
    out_dir = options.get("out_dir")
    if out_dir:
        out_dir = out_dir if os.path.isabs(out_dir) else os.path.abspath(out_dir)
        os.makedirs(out_dir, exist_ok=True)
    else:
        out_dir = cfg_dir

    tripinfo = options.get("tripinfo_output", os.path.join(out_dir, "tripinfo.xml"))
    tripinfo_abs = tripinfo if os.path.isabs(tripinfo) else os.path.abspath(tripinfo)
    
    # 地图回放要的两项：逐秒车辆位置（fcd）与逐秒信号状态（tls_states）。
    # 它们只是"多记一份日志"，不改变车辆运动，因此不影响指标；
    # 但少了它们，对话跑完就只能看数字、看不了地图。
    fcd = options.get("fcd_output", os.path.join(out_dir, "fcd.xml"))
    fcd_abs = fcd if os.path.isabs(fcd) else os.path.abspath(fcd)
    summary_out = options.get("summary_output", os.path.join(out_dir, "summary.xml"))
    summary_abs = summary_out if os.path.isabs(summary_out) else os.path.abspath(summary_out)
    tls_states_name = "tls_states.xml"

    edge_data_file = options.get("edge_data_file", os.path.join(out_dir, "edgedata.xml"))
    edge_data_abs = edge_data_file if os.path.isabs(edge_data_file) else os.path.abspath(edge_data_file)
    edge_additional = options.get("edge_additional_file", os.path.join(out_dir, "edge_data.add.xml"))
    edge_additional_abs = (
        edge_additional if os.path.isabs(edge_additional) else os.path.abspath(edge_additional)
    )
    edge_data_period = int(options.get("edge_data_period", 60))

    cfg = options.get("cfg_path") or os.path.join(out_dir, "sim.sumocfg")
    cfg = cfg if os.path.isabs(cfg) else os.path.abspath(cfg)

    # 场景自带的 additional 文件（如 tls_actuated.add.xml 信号策略）。
    # 这里是整份重写 cfg 的唯一入口，调用方不带就等于把策略挤掉——
    # 信号会静默退回路网内嵌的出厂配时，对照实验的变量就混了。
    extra_additional = [
        item if os.path.isabs(item) else os.path.abspath(item)
        for item in (options.get("additional_files") or [])
        if item
    ]

    additional_root = ET.Element("additional")
    ET.SubElement(
        additional_root,
        "edgeData",
        {
            "id": "dump_edge_speed",
            "period": str(edge_data_period),
            "file": edge_data_abs,
            "excludeEmpty": "true",
        },
    )
    # 信号状态单独导出：fcd 只记车辆，不带灯色，地图回放两者都要
    for tls_id in options.get("tls_ids") or []:
        if not tls_id:
            continue
        ET.SubElement(
            additional_root,
            "timedEvent",
            {
                "type": "SaveTLSStates",
                "source": str(tls_id),
                "dest": tls_states_name,
            },
        )
    ET.indent(additional_root)
    ET.ElementTree(additional_root).write(
        edge_additional_abs,
        encoding="utf-8",
        xml_declaration=True,
    )

    cfg_root = ET.Element("configuration")
    input_node = ET.SubElement(cfg_root, "input")
    ET.SubElement(input_node, "net-file", {"value": net_abs})
    ET.SubElement(input_node, "route-files", {"value": rou_abs})
    additional_files = [edge_additional_abs] + extra_additional
    ET.SubElement(
        input_node, "additional-files", {"value": ",".join(additional_files)}
    )
    time_node = ET.SubElement(cfg_root, "time")
    ET.SubElement(time_node, "begin", {"value": str(int(options.get("begin", 0)))})
    ET.SubElement(time_node, "end", {"value": str(int(options.get("end", 600)))})
    report_node = ET.SubElement(cfg_root, "report")
    ET.SubElement(report_node, "tripinfo-output", {"value": tripinfo_abs})
    ET.SubElement(report_node, "summary-output", {"value": summary_abs})
    ET.SubElement(report_node, "fcd-output", {"value": fcd_abs})
    ET.SubElement(report_node, "device.emissions.probability", {"value": "1.0"})
    ET.indent(cfg_root)
    ET.ElementTree(cfg_root).write(cfg, encoding="utf-8", xml_declaration=True)

    return {"cfg": cfg, "edge_data": edge_data_abs, "additional": edge_additional_abs}

if __name__ == "__main__":
    # Run over stdio (simplest for local development); you can also switch to
    # srv.run_http(host, port).
    mcp.run(show_banner=False)
