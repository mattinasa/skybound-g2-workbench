# -*- coding: utf-8 -*-
"""阶段 4：读结果——自己算一遍平均速度，再用工具算一遍，对照看是否一致。

先手算（理解含义），再调工具（理解封装），这是搞懂 tripinfo 最快的方式。

用法：
    python lab\\s4_read_results.py
    python lab\\s4_read_results.py runs\\lab_s2a\\tripinfo.xml
对应源码：providers/provider_metrics.py -> tripinfo_mean_speed()
"""
import os
import sys
import xml.etree.ElementTree as ET

import _labkit

ROOT = _labkit.setup_path()


def main() -> None:
    path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, "runs", "lab_s2a", "tripinfo.xml")
    path = path if os.path.isabs(path) else os.path.abspath(path)

    print("=" * 72)
    print("阶段 4：读取仿真结果")
    print("=" * 72)
    print("结果文件：", path)

    if not os.path.isfile(path):
        print("\n[!] 文件不存在。请先完成阶段 3（用 sumo -c ... 跑一次仿真），或把路径作为参数传进来。")
        return

    root = ET.parse(path).getroot()
    trips = root.findall("tripinfo")
    print(f"车辆总数：{len(trips)} 辆（每个 <tripinfo> 就是一辆车的完整行程记录）\n")

    print("[单辆车长什么样] 前 3 辆车的原始字段：")
    for t in trips[:3]:
        print("   id={id:<12} depart={depart:<7} arrival={arrival:<7} duration={duration:<7} "
              "routeLength={routeLength:<8} waitingTime={waitingTime}".format(**t.attrib))
    print()

    # ---- 手算 -----------------------------------------------------------
    sum_len = sum(float(t.get("routeLength", 0)) for t in trips)
    sum_dur = sum(float(t.get("duration", 0)) for t in trips)
    ratios = [float(t.get("routeLength", 0)) / float(t.get("duration", 1)) for t in trips if float(t.get("duration", 0)) > 0]

    manual_ratio = sum(ratios) / len(ratios) if ratios else 0.0          # 每辆车速度的平均
    manual_weighted = sum_len / sum_dur if sum_dur else 0.0              # 总距离 / 总时间

    print("[手算] 两种口径，含义不同，别混用：")
    print(f"   口径A  mean_of_ratios     = 每辆车各自速度求平均        = {manual_ratio:8.3f} m/s  ({manual_ratio * 3.6:6.1f} km/h)")
    print(f"   口径B  distance_weighted  = 所有车总里程 / 总耗时        = {manual_weighted:8.3f} m/s  ({manual_weighted * 3.6:6.1f} km/h)")
    print(f"   总里程 {sum_len:.0f} m   总耗时 {sum_dur:.0f} s   车数 {len(trips)}")
    print()

    # ---- 工具算 ---------------------------------------------------------
    import provider_metrics
    mean_speed = _labkit.raw(provider_metrics.tripinfo_mean_speed)
    tool_res = mean_speed(path=path, unit="m/s")
    print("[工具] tripinfo_mean_speed() 返回：")
    for k, v in tool_res.items():
        if isinstance(v, float):
            print(f"   {k:<22} = {v:8.3f}")
        else:
            print(f"   {k:<22} = {v}")
    print()
    print("【注意 1】工具的 value 等于上面的【口径A】，不是口径B。")
    print("   打开 providers/provider_metrics.py 第 76-104 行你会看到：")
    print("   distance_weighted 这个变量算出来了，但 return 里根本没用到 ——")
    print("   而它自己的 docstring 写着 'distance_weighted (recommended)'。这是源码的真实遗留 bug。")
    print()
    print("【注意 2】这就是你们 V1 必须拍板的事：平均速度到底按哪个口径报。")
    print("   交通工程里通常用口径B（总里程/总耗时，等价于路段平均车速）；")
    print("   口径A 会让慢车权重被放大。两种差 3% 左右，但两组人各算各的就会对不上账。")


if __name__ == "__main__":
    main()
