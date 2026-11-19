"""自检：不接大模型，验证「改车流 → 真跑 SUMO → 写统一出口 → 地图可用」这条链。

为什么要有这个自检
------------------
对话链路要接大模型才能跑，验收前想确认"接线本身是不是通的"就得有 Key、有网。
这个脚本把 LLM 那一步摘掉，按对话链路**同样的顺序**调同样的 agent 动作与 provider：
    LOAD_SCENE → MODIFY(set_demand) → RUN → t5.unify.export

只跳过 stdio 传输层（provider 函数直接在本进程调），逻辑是同一份。
用它可以确认三件事：
    1. cfg 里的流量/时长是不是按用户原话（randomTrips --period = 3600/vph）
    2. fcd.xml / tls_states.xml 有没有跟着这次运行一起产出（地图能不能画）
    3. result.json 的数字是不是来自这一次的 tripinfo（同源，不重跑）

跑法（项目根目录）：
    .venv\\Scripts\\python.exe tools/check_chat_unify.py
产物落在 runs/_e2e_chat/，可以直接指给回放服务看画面。
"""

import asyncio
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "providers"))
os.chdir(ROOT)

from agent.agent_mcp import ChatSUMOAgentMCP  # noqa: E402
from agent.state import AgentState  # noqa: E402
from t5 import unify  # noqa: E402

import provider_sumo_builder as psb  # noqa: E402
import provider_sumo_runner as psr  # noqa: E402
import provider_traffic_generator as ptg  # noqa: E402

GOAL = "单路口场景，车流改成 300 辆/小时，仿真 300 秒"


class LocalUplink:
    """把 provider 的工具函数直接当 MCP 工具用（不经过 stdio）。"""

    TOOLS = {
        "build_routes_random": ptg.build_routes_random.fn,
        "write_sumocfg": psb.write_sumocfg.fn,
        "run": psr.run.fn,
    }

    async def call(self, name, args, timeout=None):
        fn = self.TOOLS.get(name)
        if fn is None:
            raise RuntimeError(f"未注册的本地工具: {name}")
        return fn(**args)


async def main() -> int:
    work = (ROOT / "runs" / "_e2e_chat").resolve()
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)

    agent = ChatSUMOAgentMCP(LocalUplink())
    state = AgentState.create(goal=GOAL, workspace=str(work))

    loaded = await agent._action_load_scene({"scene_id": "single_tls"}, state)
    print("[LOAD]", loaded["message"], flush=True)

    demand = await agent._action_modify({"op": "set_demand", "vph": 300}, state)
    print("[MODIFY]", demand.get("message") if isinstance(demand, dict) else demand, flush=True)

    run_info = await agent._action_run(state, {})
    print("[RUN]", run_info, flush=True)

    info = unify.export(
        work,
        scene_id="single_tls",
        vph=(state.context.get("demand") or {}).get("vph"),
        duration=state.context.get("duration_s"),
        demand_source=(state.context.get("demand") or {}).get("source"),
    )
    metrics = info["result"]["metrics"]
    print("[ARTIFACTS]", {k: v for k, v in info["artifacts"].items()}, flush=True)
    print(
        "[RESULT]",
        f"vph={info['result']['meta']['params']['vph']}",
        f"duration={info['result']['meta']['params']['duration_s']}",
        f"speed={metrics['mean_speed_ms']['value']:.4f}",
        f"completed={metrics['vehicles_completed']}",
        f"map_ready={info['map_ready']}",
        f"tls_ready={info['tls_ready']}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(asyncio.run(main()))
