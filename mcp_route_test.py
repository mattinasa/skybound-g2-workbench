"""Minimal MCP-only reproduction: call build_routes_random through the MCP provider."""
import asyncio
import os
import sys
import time

from mcp import StdioServerParameters
from agent.mcp_uplink import MCPUplink

ROOT = os.path.dirname(os.path.abspath(__file__))
WS = os.path.join(ROOT, "runs", "mcp_test")


def _stdio(pyfile):
    env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONPATH="")
    return StdioServerParameters(command=sys.executable, args=[pyfile], cwd=ROOT, env=env)


async def main():
    os.makedirs(WS, exist_ok=True)
    async with MCPUplink([_stdio("providers/provider_traffic_generator.py")]) as mcp:
        print("connected; calling build_routes_random ...", flush=True)
        t = time.time()
        try:
            res = await mcp.call(
                "build_routes_random",
                {"net": os.path.join(WS, "net.net.xml"), "flows": 800, "out_dir": WS},
                timeout=60.0,
            )
            print("RESULT:", res, f"{time.time()-t:.1f}s", flush=True)
        except Exception as e:
            print("FAILED after", round(time.time() - t, 1), "s:", type(e).__name__, e, flush=True)


asyncio.run(main())
