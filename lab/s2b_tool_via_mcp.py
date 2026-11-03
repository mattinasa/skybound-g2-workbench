# -*- coding: utf-8 -*-
"""阶段 2B：同样的三个工具，改由 MCP 协议调用。

和 2A 做的事一模一样，区别只在"怎么调用"：
    2A：Python 里 import 进来，直接函数调用（同一进程）
    2B：把 provider 当独立子进程启动，用 JSON-RPC 发"调用请求"（跨进程）

为什么要多这一层？因为 LLM 只会"说"，它需要一个标准协议去发现"有哪些工具、
每个工具要什么参数"，MCP 就是这个协议。智能体看到的工具清单，就是这里列出来的。

用法：python lab\\s2b_tool_via_mcp.py
产物：runs/lab_s2b/（内容和 lab_s2a 一样，可以 diff 对比）
对应源码：agent/mcp_uplink.py
"""
import asyncio
import os
import sys
import time

from mcp import StdioServerParameters

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from agent.mcp_uplink import MCPUplink  # noqa: E402

OUT = os.path.join(ROOT, "runs", "lab_s2b")


def provider(script: str) -> StdioServerParameters:
    """把一个 provider 脚本声明成'可被子进程启动的 MCP 服务端'。"""
    env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONPATH="")
    return StdioServerParameters(
        command=sys.executable,
        args=[os.path.join("providers", script)],
        cwd=ROOT,
        env=env,
    )


async def main() -> None:
    os.makedirs(OUT, exist_ok=True)
    print("=" * 72)
    print("阶段 2B：通过 MCP 协议调用同一批工具")
    print("=" * 72)

    providers = [provider("provider_sumo_builder.py"), provider("provider_traffic_generator.py")]

    async with MCPUplink(providers) as mcp:
        # 连接建立时，MCP 客户端会向每个 provider 要"工具清单"（list_tools）
        print("[0] 这次连上后，智能体'看得见'的工具清单：")
        for name in sorted(mcp._tool_index.keys()):
            print("      -", name)
        print("    （界面上 LLM 能调用的，就是这些名字）")
        print()

        t0 = time.time()
        r1 = await mcp.call("build_net_from_roundabout", {"radius": 80, "lanes": 1, "out_dir": OUT})
        print(f"[1/3] build_net_from_roundabout  {time.time() - t0:5.1f}s -> {r1.get('net')}")

        t0 = time.time()
        r2 = await mcp.call("build_routes_random", {"net": r1["net"], "flows": 600, "out_dir": OUT}, timeout=300)
        print(f"[2/3] build_routes_random        {time.time() - t0:5.1f}s -> {r2.get('routes')}")

        t0 = time.time()
        r3 = await mcp.call("write_sumocfg", {"net": r1["net"], "routes": r2["routes"], "options": {}})
        print(f"[3/3] write_sumocfg              {time.time() - t0:5.1f}s -> {r3.get('cfg')}")
        print()

    print("【对比 2A 和 2B】")
    print("    runs\\lab_s2a 和 runs\\lab_s2b 里生成的文件应该几乎一样 —— 因为工具是同一份代码。")
    print("    差别只有两个：")
    print("      1. 2B 里 provider 是独立进程（任务管理器能看到 python.exe 子进程）")
    print("      2. 2B 的参数是 JSON 发过去的，所以工具必须自己声明参数类型（见 @mcp.tool 装饰器）")
    print()
    print("【这就是'工具执行'这一环的全貌】")
    print("    智能体 -> mcp_uplink.call(工具名, 参数JSON) -> 子进程里的函数 -> 真的去跑 SUMO 命令行工具")


if __name__ == "__main__":
    asyncio.run(main())
