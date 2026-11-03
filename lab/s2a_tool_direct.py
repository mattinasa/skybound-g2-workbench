# -*- coding: utf-8 -*-
"""阶段 2A：直接调用"工具函数"——看清一件事：所谓工具，就是一个普通 Python 函数。

这一步完全跳过 LLM，也跳过 MCP 协议，就是普通的 import + 调用。
你会看到它顺手把 SUMO 自带的 netgenerate / randomTrips 两个命令行程序跑起来。

用法：python lab\\s2a_tool_direct.py
产物：runs/lab_s2a/  （net.net.xml / routes.rou.xml / sim.sumocfg / edge_data.add.xml）
对应源码：
    providers/provider_sumo_builder.py     -> build_net_from_roundabout / write_sumocfg
    providers/provider_traffic_generator.py-> build_routes_random
"""
import os
import time

import _labkit

ROOT = _labkit.setup_path()

import provider_sumo_builder as builder              # noqa: E402
import provider_traffic_generator as generator       # noqa: E402

build_net = _labkit.raw(builder.build_net_from_roundabout)
write_cfg = _labkit.raw(builder.write_sumocfg)
build_routes = _labkit.raw(generator.build_routes_random)

OUT = os.path.join(ROOT, "runs", "lab_s2a")


def main() -> None:
    os.makedirs(OUT, exist_ok=True)
    print("=" * 72)
    print("阶段 2A：直接调用工具函数（不经过 LLM，不经过 MCP）")
    print("=" * 72)
    print("产物目录：", OUT)
    print()

    # ---- 工具 1：建路网 ---------------------------------------------------
    t0 = time.time()
    net = build_net(radius=80, lanes=1, out_dir=OUT)["net"]
    print(f"[1/3] 建路网   build_net_from_roundabout()  {time.time() - t0:5.1f}s")
    print(f"      -> {net}")
    print("      内部实际执行了：netgenerate --grid --grid.number 3 --grid.length 80 ...")
    print()

    # ---- 工具 2：造车流 ---------------------------------------------------
    t0 = time.time()
    routes = build_routes(net=net, flows=600, out_dir=OUT)["routes"]
    print(f"[2/3] 造车流   build_routes_random()        {time.time() - t0:5.1f}s")
    print(f"      -> {routes}")
    print("      内部实际执行了：randomTrips.py（造行程）+ duarouter（算最短路径）")
    print()

    # ---- 工具 3：写仿真配置 -----------------------------------------------
    t0 = time.time()
    cfg = write_cfg(net=net, routes=routes, options={})["cfg"]
    print(f"[3/3] 写配置   write_sumocfg()              {time.time() - t0:5.1f}s")
    print(f"      -> {cfg}")
    print("      这一步只是拼一个 XML，把'路网 + 路线 + 输出设置'串起来")
    print()

    print("【现在去看文件】用 VS Code 打开 runs\\lab_s2a\\ 里的三个文件：")
    print("    net.net.xml     搜 <edge  —— 每条 edge 就是一段路，有 id / from / to / numLanes / speed")
    print("    routes.rou.xml  搜 <vehicle 或 <flow —— 每辆车的出发时间、起终点、完整路径")
    print("    sim.sumocfg     就是 SUMO 的'启动说明书'，只有 3 个 input + 1 个 report")
    print()
    print("【关键认知】工具没有任何魔法：它就是一个 Python 函数，函数里 subprocess 调 SUMO 的命令行程序。")
    print("【下一步】阶段 3，自己用命令行把 SUMO 跑起来 —— 连 Python 都不用了。")


if __name__ == "__main__":
    main()
