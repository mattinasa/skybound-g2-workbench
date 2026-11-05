# providers/provider_traffic_generator.py
import os, sys, logging, subprocess
logging.basicConfig(stream=sys.stderr, level=logging.INFO)

from typing import Dict, Any
import xml.etree.ElementTree as ET
import sumolib
from fastmcp import FastMCP

# Initialize FastMCP server
mcp = FastMCP("sumo-traffic-generator")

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

@mcp.tool()
def generate_flow_route(net_path: str, from_edge: str, to_edge: str, vph: int, route_output_path: str) -> Dict[str, Any]:
    """
    Generates a SUMO route file with a simple continuous traffic flow from one edge to another.
    
    Args:
        net_path: Path to the .net.xml file (for validation, though not used in simple flow generation).
        from_edge: The ID of the starting edge (street).
        to_edge: The ID of the ending edge (street).
        vph: Vehicles per hour (flow rate).
        route_output_path: The path where the new .rou.xml file should be saved.
    """
    
    # Calculate vehicle flow rate (vehicles per second) for the 'period' attribute
    # Assuming a 3600 second simulation time for a full hour flow
    
    tree = ET.parse(net_path)
    root = tree.getroot()
    from_edges = []
    to_edges = []
    for edge in root.findall("edge"):
        if edge.get("name") == from_edge:
            from_edges.append(edge)
        if edge.get("name") == to_edge:
            to_edges.append(edge)

    from_edge_id = from_edges[0].get("id")
    
    # fromedge = net.getEdge(fromedge_id)

    to_edge_id = to_edges[0].get("id")
    # toedge = net.getEdge(toedge_id)

    # route_edges = net.getOptimalPath(fromEdge=fromedge, toEdge=toedge)
    # route = [e.getID() for e in route_edges[0]]
    
    trips = os.path.join(route_output_path, "trips.trips.xml")
    logging.info(f"Generating trips file at {trips}")
    
    routes = os.path.join(route_output_path, "routes.rou.xml")
    logging.info(f"Generating routes file at {routes}")

    period = max(1.0, 3600 / max(1, vph))

    trips_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
                        <routes>
                        <flow id="od_0"
                                begin="0"
                                end="3600"
                                from="{from_edge_id}"
                                to="{to_edge_id}"
                                period="{period:.2f}"/>
                        </routes>
                        """
    with open(trips, "w", encoding="utf-8") as f:
        f.write(trips_xml)

    cmd = [
        "duarouter",
        "-n", net_path,
        "-t", trips,
        "-o", routes,
        "--ignore-errors",
        "--repair",
    ]
    logging.info(f"Running duarouter with command: {' '.join(cmd)}")
    try:
        with _open_log(route_output_path, "duarouter.log") as logf:
            subprocess.run(cmd, check=True, stdout=logf, stderr=logf, stdin=subprocess.DEVNULL)
        
        return {
                "success": True, 
                "message": f"Generated flow file '{route_output_path}' with {vph} VPH.",
                "route_path": route_output_path,
                "flow_definition": f"Flow from {from_edge} to {to_edge} at {vph} VPH."
            }
    except Exception as e:
        return {"success": False, "error": str(e)}

#     # Generate the XML content for a flow definition
#     # This defines a stream of vehicles (type 'car') traveling from the 'from_edge'
#     # to the 'to_edge' with a fixed rate over the entire simulation (end="3600").
#     # We use a simple route definition for a shortest path between the two edges.
#     xml_content = f"""<?xml version="1.0" encoding="UTF-8"?>
# <routes xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:noNamespaceSchemaLocation="http://sumo.dlr.de/xsd/routes_file.xsd">

#     <vType id="car" accel="2.0" decel="4.5" sigma="0.5" length="5.0" minGap="2.5" maxSpeed="13.9" />

#     <route id="flow_route" edges="{' '.join(route)}" />

#     <flow id="flow" 
#           route="flow_route" 
#           type="car" 
#           begin="0" 
#           end="3600" 
#           vehsPerHour="{vph}"
#     />

# </routes>
# """
    
#     try:
#         net_abs = net_path if os.path.isabs(net_path) else os.path.abspath(net_path)
#         cfg_dir = os.path.dirname(net_abs)
        
#         route_file = os.path.join(cfg_dir, route_output_path)
#         with open(route_file, 'w') as f:
#             f.write(xml_content)
        
#         return {
#             "success": True, 
#             "message": f"Generated flow file '{route_output_path}' with {vph} VPH.",
#             "route_path": route_output_path,
#             "flow_definition": f"Flow from {from_edge} to {to_edge} at {vph} VPH."
#         }
#     except Exception as e:
#         return {"success": False, "error": str(e)}

@mcp.tool()
def build_routes_duarouter(
    net: str,
    trips: str,
    out_dir: str = "./runs/tmp",
    routing_algorithm: str = "dijkstra",
) -> dict:
    """
    Convert trips/flows to executable routes using duarouter.
    """
    os.makedirs(out_dir, exist_ok=True)
    routes = os.path.join(out_dir, "routes.rou.xml")

    cmd = [
        "duarouter",
        "-n", net,
        "-t", trips,
        "-o", routes,
        "--routing-algorithm", routing_algorithm,
        "--ignore-errors",
        "--repair",
    ]

    with _open_log(out_dir, "duarouter.log") as logf:
        subprocess.run(cmd, check=True, stdout=logf, stderr=logf, stdin=subprocess.DEVNULL)

    return {
        "routes": routes,
        "trips": trips,
        "net": net,
        "algorithm": routing_algorithm,
        "log": os.path.join(out_dir, "duarouter.log"),
    }

@mcp.tool()
def build_routes_random(
    net: str,
    flows: int,
    out_dir: str = "./runs/tmp",
    period: float | None = None,
) -> Dict[str, Any]:
    """period: average departure interval in seconds. If omitted, derived from flows."""
    os.makedirs(out_dir, exist_ok=True)
    out_dir_abs = os.path.abspath(out_dir)
    rou = os.path.join(out_dir_abs, "routes.rou.xml")
    net_abs = os.path.abspath(net)
    trips = _sumo_tool("randomTrips.py")
    # period/flows -> average departure interval (seconds per vehicle)
    interval = float(period) if period else 1.0 * 3600 / flows
    cmd = [sys.executable, trips, "-n", net_abs, "-o", rou, "--period", str(interval), "--seed", "42"]
    logging.info("Generating routes with command: %s", " ".join(cmd))
    with _open_log(out_dir_abs, "randomTrips.log") as logf:
        subprocess.run(
            cmd, check=True, stdout=logf, stderr=logf, cwd=out_dir_abs,
            stdin=subprocess.DEVNULL,  # avoid inheriting the MCP JSON-RPC pipe on Windows
        )
    return {"routes": rou, "trips_path": os.path.abspath(trips), "log": os.path.join(out_dir_abs, "randomTrips.log")}

if __name__ == "__main__":
    mcp.run(show_banner=False)
