"""End-to-end smoke test for the ChatSUMO-Agent toolchain (no LLM needed).

Runs: build roundabout net -> random routes -> write sumocfg -> simuate 600s -> read mean speed.
Usage (from project root, with SUMO_HOME set):
    .venv\\Scripts\\python.exe smoke_test_pipeline.py
"""
from __future__ import annotations

import asyncio
import os
import sys
import time

from mcp import StdioServerParameters

from agent.mcp_uplink import MCPUplink

ROOT = os.path.dirname(os.path.abspath(__file__))
WS = os.path.join(ROOT, "runs", "smoke_test")


def _stdio(pyfile: str) -> StdioServerParameters:
    env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONPATH="")
    return StdioServerParameters(command=sys.executable, args=[pyfile], cwd=ROOT, env=env)


async def main() -> None:
    os.makedirs(WS, exist_ok=True)
    providers = [
        _stdio("providers/provider_sumo_builder.py"),
        _stdio("providers/provider_traffic_generator.py"),
        _stdio("providers/provider_sumo_runner.py"),
        _stdio("providers/provider_metrics.py"),
    ]
    async with MCPUplink(providers) as mcp:
        print("[1/5] building roundabout network ...")
        res = await mcp.call("build_net_from_roundabout", {"radius": 35, "lanes": 1, "out_dir": WS})
        net = res.get("net")
        print("      net =", net)
        assert net and os.path.isfile(net), f"net build failed: {res}"

        print("[2/5] generating random routes (800 flows) ...")
        t0 = time.time()
        res = await mcp.call("build_routes_random", {"net": net, "flows": 800, "out_dir": WS}, timeout=1200.0)
        routes = res.get("routes")
        print(f"      routes = {routes}  ({time.time() - t0:.0f}s)")
        assert routes and os.path.isfile(routes), f"route build failed: {res}"

        print("[3/5] writing sumocfg ...")
        cfg = os.path.join(WS, "sim.sumocfg")
        tripinfo = os.path.join(WS, "tripinfo.xml")
        res = await mcp.call(
            "write_sumocfg",
            {"net": os.path.abspath(net), "routes": os.path.abspath(routes),
             "options": {"tripinfo_output": os.path.abspath(tripinfo)}},
        )
        print("      cfg =", res.get("cfg"))
        assert res.get("cfg"), f"cfg write failed: {res}"

        print("[4/5] running SUMO for 600s (headless) ...")
        res = await mcp.call(
            "run",
            {"cfg_path": os.path.abspath(res["cfg"]), "gui": False, "step_limit": 600,
             "outputs": ["tripinfo"], "event_specs": []},
            timeout=600.0,
        )
        print("      run result keys =", list(res.keys()))

        print("[5/5] reading mean speed ...")
        res = await mcp.call("tripinfo_mean_speed", {"path": tripinfo})
        val = res.get("value")
        print("      mean_speed =", val, "m/s =", round(float(val) * 3.6, 1), "km/h")
        assert val is not None, f"analysis failed: {res}"

    print("\nSMOKE TEST PASSED — toolchain is working end to end.")


if __name__ == "__main__":
    asyncio.run(main())
