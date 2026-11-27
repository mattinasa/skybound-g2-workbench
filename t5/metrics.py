"""T5 指标计算：把 SUMO 的 tripinfo / summary 变成 V1 验收用的指标。

设计原则
--------
1. **纯函数、无副作用**：只读文件、返回 dict，方便单测和前端复用。
2. **口径不隐藏**：平均速度同时给出三种算法，并在 result.json 里标明推荐口径
   与另外两种的差值。V1 验收前必须和第一组钉死用哪个，代码不做隐含选择。
3. **不依赖 MCP / LLM**：直接读 XML 文件，命令行就能跑。

三种平均速度口径的由来（实测 single_test 场景的差异）
------------------------------------------------------
- ``distance_weighted``  ΣrouteLength / Σduration
  物理含义：全网车辆的平均行驶速度，推荐作为验收指标。
- ``mean_of_ratios``     mean(routeLength_i / duration_i)
  先算每辆车自己的速度再求平均，慢车权重被放大，通常略高于前者。
- ``summary_last_row``   summary.xml 最后一行的 meanSpeed
  **这是仿真结束瞬间仍在场的少数车辆的平均值，不是全程平均**。
  第一组 README 第 6 节推荐用它，实测比真平均值低约 1%，
  且随仿真时长/残余车辆数漂移。仅作对照，不得作为验收指标。

用法
----
    from t5.metrics import compute_result
    result = compute_result(tripinfo_path, summary_path, meta={...})

单独测试：
    python t5/metrics.py runs/t5_case/tripinfo.xml
"""

from __future__ import annotations

import math
import os
import xml.etree.ElementTree as ET
from typing import Any

SCHEMA_VERSION = 1

#: 验收推荐口径。改这个常量等于改验收标准，必须在群里公告。
RECOMMENDED_SPEED_METHOD = "distance_weighted"

#: SUMO 的 queue-output 只给"排队长度（米）"，不给车辆数。
#: 本项目所有车是同一个 vType（length 5.0 + minGap 2.5），
#: 排队长度 = Σ(车长+车头间距)，所以 米→辆 是线性换算：veh = length / 7.5。
#: 换 vType 就必须同步改这里，否则排队车辆数会整体按比例偏。
DEFAULT_VEH_SPACING_M = 7.5


# --------------------------------------------------------------------------
# 解析
# --------------------------------------------------------------------------
def _require_file(path: str | None, name: str) -> str:
    if not path or not os.path.isfile(path):
        raise FileNotFoundError(f"{name} 不存在: {path}")
    return path


def parse_tripinfo(path: str) -> list[dict[str, Any]]:
    """读取 tripinfo.xml，每辆车一条记录。

    注意：默认只包含**已经到达终点**的车辆。被堵在路上没跑完的车不在里面，
    所以 ``vehicles_completed`` 会小于总发车数，这本身是有意义的指标。
    """
    _require_file(path, "tripinfo.xml")
    root = ET.parse(path).getroot()
    trips: list[dict[str, Any]] = []
    for node in root.iter("tripinfo"):
        attrs = node.attrib
        trips.append(
            {
                "id": attrs.get("id"),
                "depart": _f(attrs.get("depart")),
                "arrival": _f(attrs.get("arrival")),
                "duration": _f(attrs.get("duration")),
                "routeLength": _f(attrs.get("routeLength")),
                "waitingTime": _f(attrs.get("waitingTime")),
                "timeLoss": _f(attrs.get("timeLoss")),
                "speed": _f(attrs.get("speed")),
                "devices": attrs.get("devices"),
                "vType": attrs.get("vType"),
            }
        )
    return trips


def parse_summary(path: str) -> list[dict[str, Any]]:
    """读取 summary.xml 的时间步序列（每秒一行）。"""
    _require_file(path, "summary.xml")
    root = ET.parse(path).getroot()
    steps: list[dict[str, Any]] = []
    for node in root.iter("step"):
        steps.append(
            {
                "time": _f(node.get("time")),
                "loaded": _f(node.get("loaded")),
                "inserted": _f(node.get("inserted")),
                "running": _f(node.get("running")),
                "waiting": _f(node.get("waiting")),
                "ended": _f(node.get("ended")),
                "meanWaitingTime": _f(node.get("meanWaitingTime")),
                "meanSpeed": _f(node.get("meanSpeed")),
                "meanTravelTime": _f(node.get("meanTravelTime")),
                "halting": _f(node.get("halting")),
            }
        )
    return steps


def parse_queue(path: str, approach_edges: list[str] | None = None) -> list[dict[str, Any]]:
    """读取 queue.xml，每个时间步一条「进口道排队长度（米）」。

    SUMO 只给排队长度、不给车辆数（1.28 实测字段：queueing_length /
    queueing_time / queueing_length_experimental），车辆数由
    :func:`queue_stats` 按车头间距折算。

    ``approach_edges`` 给了就只统计进口道——排队指标只看车在路口等灯，
    不含下游出口和远处路段。lane id 形如 ``right0A0_0``，去掉 ``_<车道号>``
    就是边 id。
    """
    _require_file(path, "queue.xml")
    root = ET.parse(path).getroot()
    approach = set(approach_edges or [])
    steps: list[dict[str, Any]] = []
    for node in root.iter("data"):
        length = 0.0
        for lane in node.iter("lane"):
            lane_id = lane.get("id") or ""
            if approach and lane_id.rsplit("_", 1)[0] not in approach:
                continue
            length += _f(lane.get("queueing_length"))
        steps.append({"time": _f(node.get("timestep")), "length_m": length})
    return steps


def queue_stats(
    steps: list[dict[str, Any]], veh_spacing_m: float = DEFAULT_VEH_SPACING_M
) -> dict[str, Any]:
    """排队指标：全程逐秒的平均排队车辆数、峰值排队车辆数。

    口径（必须写进报告）：
    - 只统计**进口道**（车轮到路口等灯的地方），不含出口与远处路段
    - 「辆」= 排队长度 / 7.5 m（车长 5.0 + 车头间距 2.5），与车数成正比
    - 平均值 = 逐秒合计车辆的算术平均（含 0 的秒），不是"有排队的那些秒"的均值
    """
    if not steps:
        return {"available": False}
    counts = [step["length_m"] / veh_spacing_m for step in steps]
    lengths = [step["length_m"] for step in steps]
    return {
        "available": True,
        "avg_queue_veh": _round(_mean(counts), 2),
        "max_queue_veh": _round(max(counts), 2),
        "avg_queue_len_m": _round(_mean(lengths), 1),
        "max_queue_len_m": _round(max(lengths), 1),
        "samples": len(steps),
        "veh_spacing_m": veh_spacing_m,
    }


def _f(value: str | None) -> float:
    """SUMO 偶尔输出空字符串或 'None'，统一成 0.0。"""
    if value is None or value == "":
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


# --------------------------------------------------------------------------
# 指标
# --------------------------------------------------------------------------
def mean_speed(trips: list[dict[str, Any]]) -> dict[str, Any]:
    """两种基于 tripinfo 的平均速度口径。"""
    ratios: list[float] = []
    sum_length = 0.0
    sum_duration = 0.0
    for trip in trips:
        length = trip["routeLength"]
        duration = trip["duration"]
        if duration > 0:
            ratios.append(length / duration)
            sum_length += length
            sum_duration += duration

    mean_of_ratios = _mean(ratios)
    distance_weighted = (sum_length / sum_duration) if sum_duration > 0 else 0.0

    return {
        "distance_weighted": _round(distance_weighted),
        "mean_of_ratios": _round(mean_of_ratios),
        "sample_size": len(ratios),
        "total_distance_m": _round(sum_length, 1),
        "total_duration_s": _round(sum_duration, 1),
        "kmh": {
            "distance_weighted": _round(distance_weighted * 3.6, 2),
            "mean_of_ratios": _round(mean_of_ratios * 3.6, 2),
        },
    }


def waiting_stats(trips: list[dict[str, Any]]) -> dict[str, Any]:
    """等待与时间损失。

    - ``waitingTime``：速度低于 0.1 m/s 的累计时长（真·停车等待）
    - ``timeLoss``：相对自由流速度损失的总时间（含减速跟驰）
    """
    waits = [t["waitingTime"] for t in trips]
    losses = [t["timeLoss"] for t in trips]
    durations = [t["duration"] for t in trips]
    return {
        "avg_waiting_time_s": _round(_mean(waits), 2),
        "max_waiting_time_s": _round(max(waits) if waits else 0.0, 2),
        "avg_time_loss_s": _round(_mean(losses), 2),
        "avg_travel_time_s": _round(_mean(durations), 2),
        # 停驶车辆占比：等待时间超过行程 50% 的车
        "halted_share": _round(
            (sum(1 for w, d in zip(waits, durations) if d > 0 and w / d > 0.5) / len(trips))
            if trips
            else 0.0,
            4,
        ),
    }


def throughput(trips: list[dict[str, Any]], duration_s: float) -> dict[str, Any]:
    """完成量与折算小时流量。"""
    completed = len(trips)
    return {
        "vehicles_completed": completed,
        "throughput_vph": _round(completed / duration_s * 3600, 1) if duration_s > 0 else 0.0,
    }


def demand_stats(steps: list[dict[str, Any]]) -> dict[str, Any]:
    """从 summary 拿需求侧数据：发了多少车、结束还在场多少。

    tripinfo 只记录**已经到达**的车，所以完成车辆数会小于发车数。
    两个数都给出，验收时被问「剩下 8 辆呢」可以立刻回答。
    """
    if not steps:
        return {"available": False}
    last = steps[-1]
    inserted = int(last["inserted"])
    ended = int(last["ended"])
    running = int(last["running"])
    return {
        "available": True,
        "vehicles_inserted": inserted,
        "vehicles_ended": ended,
        "vehicles_running_at_end": running,
        "completion_rate": _round(ended / inserted, 4) if inserted else None,
        "note": (
            "running_at_end 是仿真结束时仍在路网中的车辆：它们没跑完，"
            "因此不在 tripinfo 里，也拉低了完成率。加长仿真时长可减少该值。"
        ),
    }


def summary_snapshot(steps: list[dict[str, Any]]) -> dict[str, Any]:
    """从 summary.xml 提取对照口径（第一组 README 推荐的算法）。"""
    if not steps:
        return {"available": False}
    last = steps[-1]
    # 全程时间加权平均，作为「如果用 summary 算，正确算法」的参考
    weighted_speed = 0.0
    weight = 0.0
    for i in range(1, len(steps)):
        dt = steps[i]["time"] - steps[i - 1]["time"]
        if dt <= 0:
            continue
        weighted_speed += steps[i - 1]["meanSpeed"] * dt
        weight += dt
    return {
        "available": True,
        "last_row_mean_speed_ms": _round(last["meanSpeed"]),
        "last_row_running": int(last["running"]),
        "last_row_time_s": _round(last["time"], 1),
        "time_weighted_mean_speed_ms": _round(weighted_speed / weight) if weight > 0 else None,
        "note": (
            "last_row_mean_speed_ms 是仿真结束瞬间仍在场车辆的瞬时均值，"
            "不是全程平均；车辆被清空时该值无意义。仅作对照。"
        ),
    }


def compute_result(
    tripinfo_path: str,
    summary_path: str | None = None,
    meta: dict[str, Any] | None = None,
    duration_s: float | None = None,
    edgedata_path: str | None = None,
    queue_path: str | None = None,
    approach_edges: list[str] | None = None,
) -> dict[str, Any]:
    """组装最终 result.json（V1 三种输入 → 统一出口的格式）。"""
    trips = parse_tripinfo(tripinfo_path)

    if duration_s is None:
        duration_s = max((t["arrival"] for t in trips), default=0.0)

    speed = mean_speed(trips)
    waiting = waiting_stats(trips)
    flow = throughput(trips, duration_s)

    result: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "meta": {
            "generator": "t5/metrics.py",
            **(meta or {}),
        },
        "metrics": {
            "mean_speed_ms": {
                "value": speed[RECOMMENDED_SPEED_METHOD],
                "method": RECOMMENDED_SPEED_METHOD,
                "kmh": speed["kmh"][RECOMMENDED_SPEED_METHOD],
                "alternatives": {
                    "mean_of_ratios": speed["mean_of_ratios"],
                    "summary_last_row": None,  # 下面补
                },
                "sample_size": speed["sample_size"],
            },
            **{k: v for k, v in waiting.items()},
            **flow,
        },
        "diagnostics": {
            "speed_method_spread": {
                "distance_weighted": speed["distance_weighted"],
                "mean_of_ratios": speed["mean_of_ratios"],
                "spread_pct": _spread_pct(speed["distance_weighted"], speed["mean_of_ratios"]),
                "note": (
                    "两种 tripinfo 口径的差异 <2% 说明车流速度分布均匀；"
                    "差异大说明有相当比例车辆被信号/拥堵显著拖慢，"
                    "此时 score 必须写明用哪个口径，否则不同人算出的数会对不上。"
                ),
            },
            "total_distance_m": speed["total_distance_m"],
            "total_duration_s": speed["total_duration_s"],
            "simulation_duration_s": _round(duration_s, 1),
        },
        "artifacts": {
            "tripinfo": os.path.abspath(tripinfo_path),
            "summary": os.path.abspath(summary_path) if summary_path else None,
            "edgedata": os.path.abspath(edgedata_path) if edgedata_path else None,
            "queue": os.path.abspath(queue_path) if queue_path and os.path.isfile(queue_path) else None,
        },
    }

    if queue_path and os.path.isfile(queue_path):
        q = queue_stats(parse_queue(queue_path, approach_edges))
        if q.get("available"):
            result["metrics"]["avg_queue_veh"] = q["avg_queue_veh"]
            result["metrics"]["max_queue_veh"] = q["max_queue_veh"]
            result["diagnostics"]["queue"] = {
                **q,
                "approach_edges": list(approach_edges or []),
                "note": (
                    "排队只统计进口道；车辆数按 7.5 m/辆（车长 5.0 + 车头间距 2.5）"
                    "从 SUMO 的 queueing_length 折算，与车队构型绑定。"
                ),
            }

    if summary_path:
        steps = parse_summary(summary_path)
        snap = summary_snapshot(steps)
        demand = demand_stats(steps)
        result["diagnostics"]["summary_cross_check"] = snap
        result["diagnostics"]["demand"] = demand
        if snap.get("available"):
            result["metrics"]["mean_speed_ms"]["alternatives"]["summary_last_row"] = snap[
                "last_row_mean_speed_ms"
            ]
        if demand.get("available"):
            result["metrics"]["vehicles_inserted"] = demand["vehicles_inserted"]
            result["metrics"]["vehicles_running_at_end"] = demand["vehicles_running_at_end"]
            result["metrics"]["completion_rate"] = demand["completion_rate"]

    return result


# --------------------------------------------------------------------------
# 工具
# --------------------------------------------------------------------------
def _mean(values: list[float]) -> float:
    return (sum(values) / len(values)) if values else 0.0


def _spread_pct(a: float, b: float) -> float | None:
    """两个口径的相对偏差（%），用于判断是否必须强制统一口径。"""
    base = (abs(a) + abs(b)) / 2
    if not base:
        return None
    return round(abs(a - b) / base * 100, 2)


def _round(value: float, digits: int = 4) -> float:
    if value is None or (isinstance(value, float) and (math.isnan(value) or math.isinf(value))):
        return 0.0
    return round(value, digits)


# --------------------------------------------------------------------------
# 命令行：单独算一遍，方便和 run_case.py 的输出对照
# --------------------------------------------------------------------------
def main() -> int:
    import sys

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    if len(sys.argv) < 2:
        print("用法: python t5/metrics.py <tripinfo.xml> [summary.xml]")
        return 2

    tripinfo = sys.argv[1]
    summary = sys.argv[2] if len(sys.argv) > 2 else None
    result = compute_result(tripinfo, summary)

    import json

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
