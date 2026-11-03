# -*- coding: utf-8 -*-
"""阶段 1：只调用本地大模型（LLM），完全不碰 SUMO、不碰任何工具。

目的：让你亲眼看到"自然语言 -> 结构化决策(JSON)"这一步是怎么发生的，
      并且确认这一步根本没有启动仿真。

用法：
    python lab\\s1_llm_only.py
    python lab\\s1_llm_only.py "Build a traffic network in Troy with 1000 vehicles"
    python lab\\s1_llm_only.py "Change the speed limit of Main Street to 30 km/h"

对应源码：agent/llm_planner.py
"""
import asyncio
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from agent.state import AgentState                    # noqa: E402
from agent.llm_planner import decide_next_action      # noqa: E402

DEFAULT_PROMPT = (
    "Build a synthetic preset intersection network (no OSM download), "
    "then run 600 seconds and report average speed"
)


async def main() -> None:
    prompt = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_PROMPT

    key = os.environ.get("OPENAI_API_KEY", "")
    print("=" * 72)
    print("阶段 1：本地模型调用（只做决策，不执行任何工具）")
    print("=" * 72)
    print("模型地址 OPENAI_BASE_URL =", os.environ.get("OPENAI_BASE_URL"))
    print("模型名称 OPENAI_MODEL    =", os.environ.get("OPENAI_MODEL"))
    print("密钥     OPENAI_API_KEY  =", ("***" + key[-4:]) if key else "未设置（将走规则回退）")
    print()
    print("[输入] 用户的自然语言：")
    print("   " + prompt)
    print()

    state = AgentState.create(prompt, os.path.join(ROOT, "runs", "lab_s1"))
    plan = await decide_next_action(None, state)

    print("[输出] 模型给出的下一步决策（JSON）：")
    print(json.dumps(plan, ensure_ascii=False, indent=2))
    print()

    # ---- 白名单过滤演示：模型想给的 vs 真正被保留的 -----------------------
    try:
        raw_params = json.loads(plan.get("raw") or "{}").get("params", {})
    except Exception:
        raw_params = {}
    kept = plan.get("params", {}) or {}
    dropped = [k for k in raw_params if k not in kept]
    if dropped:
        print("【本次实测的重点】模型原本给了这些参数，但被白名单过滤掉了：", dropped)
        print("   原因：agent/llm_planner.py 的 ALLOWED_ACTIONS 里 BUILD_NET 只允许")
        print("   type / city_name / distance_miles / volume 四个键，radius 和 lanes 不在其中。")
        print("   => 这正是你们做'让用户自由调参数'时最先要改的地方。")
        print()

    print("【观察点】")
    print("  1. action 只能是 6 个值之一：BUILD_NET / BUILD_ROUTES / RUN / ANALYZE / MODIFY / STOP")
    print("     这份'能力白名单'写在 agent/llm_planner.py 的 ALLOWED_ACTIONS 里（第 16-85 行）")
    print("  2. params 就是将来要原样丢给工具的参数（city_name / volume / steps ...）")
    print("  3. 此刻 SUMO 一次都没启动过 —— 模型只负责'决定下一步'，'执行'是阶段 2 的事")
    print()
    print("【可以自己试】把 prompt 换成别的句子，看 action 怎么变：")
    print('    python lab\\s1_llm_only.py "Increase the traffic volume to 1200 vehicles per hour"')
    print('    python lab\\s1_llm_only.py "Simulate a concert letting out"   <- 超出能力，看它怎么答')


if __name__ == "__main__":
    asyncio.run(main())
