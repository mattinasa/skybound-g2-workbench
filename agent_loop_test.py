"""Full agent-loop test: LLM planner + all MCP providers, mirroring the Streamlit chat turn.

Usage (project root):
    set SUMO_HOME=C:\\Program Files (x86)\\SUMO
    set OPENAI_API_KEY=... ; set OPENAI_BASE_URL=https://api.deepseek.com ; set OPENAI_MODEL=deepseek-chat
    .venv\\Scripts\\python.exe agent_loop_test.py "your prompt"
"""
from __future__ import annotations

import asyncio
import os
import sys

from mcp import StdioServerParameters

from agent.agent_mcp import ChatSUMOAgentMCP
from agent.mcp_uplink import MCPUplink
from agent.state import AgentState

ROOT = os.path.dirname(os.path.abspath(__file__))
WS = os.path.join(ROOT, "runs", "session_chat")


def _stdio(pyfile: str) -> StdioServerParameters:
    env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONPATH="")
    return StdioServerParameters(command=sys.executable, args=[pyfile], cwd=ROOT, env=env)


PROVIDERS = [
    "providers/provider_sumo_builder.py",
    "providers/provider_sumo_runner.py",
    "providers/provider_metrics.py",
    "providers/provider_sumo_modifier.py",
    "providers/provider_traffic_generator.py",
]


async def main(goal: str) -> None:
    os.makedirs(WS, exist_ok=True)
    state = AgentState.create(goal, WS)
    async with MCPUplink([_stdio(p) for p in PROVIDERS]) as uplink:
        agent = ChatSUMOAgentMCP(uplink, llm=None)
        await agent.run_until_done(state, max_steps=8)

    print("\n===== STEP LOG =====")
    for i, rec in enumerate(state.history, 1):
        obs = str(rec.observation)
        print(f"{i}. {rec.action} params={rec.params}")
        print(f"   obs: {obs[:300]}")
        if rec.kpi:
            print(f"   KPI mean_speed={rec.kpi.mean_speed}")
    print("\nDONE.")


if __name__ == "__main__":
    goal = sys.argv[1] if len(sys.argv) > 1 else (
        "Build a synthetic preset intersection network (no OSM download), "
        "then run 600 seconds and report average speed"
    )
    asyncio.run(main(goal))
