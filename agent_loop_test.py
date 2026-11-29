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
import time

from mcp import StdioServerParameters

from agent import trace as agent_trace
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
    # 与工作台对话页同一套 planner 配置：有 Key 就真调模型，没有就规则回退。
    llm = None
    if os.environ.get("OPENAI_API_KEY"):
        llm = {
            "base_url": os.environ.get("OPENAI_BASE_URL") or "https://api.deepseek.com",
            "model": os.environ.get("OPENAI_MODEL") or "deepseek-chat",
        }
    t0 = time.time()
    async with MCPUplink([_stdio(p) for p in PROVIDERS]) as uplink:
        agent = ChatSUMOAgentMCP(uplink, llm=llm)
        await agent.run_until_done(state, max_steps=8)

    # 决策轨迹与工作台对话链路同格式落盘，评审不用开浏览器也能看到
    events = [
        {
            "type": "action_end",
            "t_rel": rec.ts - t0,
            "planner": state.context.get("planner"),
            "planner_model": state.context.get("planner_model"),
            "planner_error": state.context.get("planner_error"),
        }
        for rec in state.history
    ]
    result_path = os.path.join(WS, "result.json")
    trace = agent_trace.build_trace(
        state,
        goal,
        events,
        elapsed_s=time.time() - t0,
        result_json=result_path if os.path.isfile(result_path) else None,
    )
    trace_path = agent_trace.write_trace(WS, trace)
    print(f"\n[trace] {trace_path}")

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
