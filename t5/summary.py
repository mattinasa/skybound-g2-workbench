"""实验小结自动生成：把 result.json / compare.json 拼成一页 Markdown。

设计原则
--------
- 纯函数，不碰 Streamlit、不发网络请求、不调模型：同一份 JSON 永远出同一段文字，
  组会小结可复现，也不受 Key / 断网影响。
- 只写已有的数，不编数字：字段缺失显示「—」；判据写在结论里，不用「综合评分」
  这种说不清的词。
- 口径写进正文：速度用 distance_weighted（ΣrouteLength / Σduration），排队只统计
  进口道、按 7.5 m/辆折算——评审问起来，小结里自带答案。
"""

from __future__ import annotations

from typing import Any

#: 单次运行的指标行：(字段路径, 展示名, 单位, 小数位)
_SINGLE_FIELDS: tuple[tuple[str, str, str, int], ...] = (
    ("mean_speed_ms", "平均速度", "m/s", 2),
    ("avg_waiting_time_s", "平均等待", "s", 2),
    ("max_waiting_time_s", "最长等待", "s", 2),
    ("avg_travel_time_s", "平均行程", "s", 2),
    ("avg_time_loss_s", "时间损失", "s", 2),
    ("halted_share", "停车占比", "", 3),
    ("vehicles_completed", "完成车辆", "辆", 0),
    ("vehicles_inserted", "投放车辆", "辆", 0),
    ("completion_rate", "完成率", "", 3),
    ("throughput_vph", "折算通行能力", "veh/h", 1),
    ("avg_queue_veh", "平均排队", "辆", 2),
    ("max_queue_veh", "峰值排队", "辆", 2),
)

#: 对比表字段（与 ui_workbench.COMPARE_FIELDS 一致，缺项显示 —）
_COMPARE_FIELDS: tuple[tuple[str, str, str, int], ...] = (
    ("mean_speed_ms", "平均速度", "m/s", 2),
    ("avg_waiting_time_s", "平均等待", "s", 2),
    ("avg_travel_time_s", "平均行程", "s", 1),
    ("avg_time_loss_s", "时间损失", "s", 1),
    ("vehicles_completed", "完成车辆", "辆", 0),
    ("avg_queue_veh", "平均排队", "辆", 2),
    ("max_queue_veh", "峰值排队", "辆", 2),
)


def _fmt(value: Any, digits: int) -> str:
    """数字格式化；None / 非数字 / 空串一律「—」，绝不显示成 0。"""
    if value is None:
        return "—"
    try:
        return f"{float(value):,.{digits}f}"
    except (TypeError, ValueError):
        return "—"


def _pct(row: dict[str, Any], base: dict[str, Any], key: str) -> float | None:
    """相对基准的变化百分比：优先用 compare.json 给好的，缺的现场补算。"""
    given = (row.get("delta_vs_first") or {}).get(f"{key}_pct")
    if isinstance(given, (int, float)):
        return float(given)
    a, b = row.get(key), base.get(key)
    if not isinstance(a, (int, float)) or not isinstance(b, (int, float)) or b == 0:
        return None
    return (a - b) / abs(b) * 100.0


def _condition(params: dict[str, Any], prefix: str = "实验条件") -> str:
    """拼一行条件：有就写、没有不写，避免出现一串 None。"""
    bits: list[str] = []
    if params.get("scene_id"):
        bits.append(f"场景 `{params['scene_id']}`")
    vph = params.get("vph")
    if isinstance(vph, (int, float)):
        per, approaches = params.get("vph_per_approach"), params.get("approaches")
        tail = f"（每进口 {per:g} × {approaches} 进口）" if isinstance(per, (int, float)) and approaches else ""
        bits.append(f"流量 {vph:g} veh/h{tail}")
    duration = params.get("duration_s", params.get("duration"))
    if isinstance(duration, (int, float)):
        bits.append(f"仿真时长 {duration:g} s")
    if params.get("seed") is not None:
        bits.append(f"随机种子 {params['seed']}")
    strategy = params.get("strategy")
    if strategy:
        bits.append(f"信号策略 `{strategy}`")
    return f"**{prefix}**：" + "；".join(bits) if bits else ""


def _verdict(rows: list[dict[str, Any]]) -> str:
    """一句话结论：判据写明（按平均速度），与页面对比区同一口径。"""
    if len(rows) < 2:
        return ""
    base = rows[0]
    ranked = [r for r in rows if isinstance(r.get("mean_speed_ms"), (int, float))]
    if not ranked:
        return ""
    best = max(ranked, key=lambda r: r["mean_speed_ms"])
    best_name = str(best.get("strategy") or "?")
    base_name = str(base.get("strategy") or "基准")
    if best is base:
        return f"按平均速度判定，基准 `{base_name}` 仍是最快的，其余策略没有带来改善。"
    parts: list[str] = []
    for key, label in (("mean_speed_ms", "均速"), ("avg_waiting_time_s", "平均等待"),
                       ("avg_travel_time_s", "平均行程")):
        p = _pct(best, base, key)
        if p is not None:
            parts.append(f"{label} {p:+.1f}%")
    done, base_done = best.get("vehicles_completed"), base.get("vehicles_completed")
    if isinstance(done, (int, float)) and isinstance(base_done, (int, float)):
        diff = done - base_done
        if abs(diff) >= 1:
            parts.append(f"完成车辆 {diff:+.0f} 辆")
    detail = "、".join(parts) if parts else "各项指标见上表"
    return f"按平均速度判定 `{best_name}` 更优：相对 `{base_name}`，{detail}。"


def _boundary(result: dict[str, Any] | None, rows: list[dict[str, Any]]) -> str:
    """适用边界：把必须声明的限制写进小结，防止结论被当成普适真理。"""
    lines = [
        "- 结论只适用于本次条件（流量、时长、种子、路网与流向）；改变任一条件需重跑，不能外推。",
        "- 平均速度采用 `distance_weighted` = ΣrouteLength / Σduration；"
        "summary.xml 最后一行是结束瞬间的瞬时速度，不得用于验收。",
        "- 排队只统计进口道，按 7.5 m/辆（车长 5.0 + 车头间距 2.5）从 SUMO 的 "
        "`queueing_length` 折算，与车队构型绑定；出口道不计入。",
    ]
    diag = (result or {}).get("diagnostics") or {}
    running = (diag.get("demand") or {}).get("vehicles_running_at_end")
    if isinstance(running, (int, float)) and running > 0:
        lines.append(f"- 仿真结束时仍有 {running:g} 辆在途，未计入 tripinfo，完成率因此偏低；"
                     "延长仿真时长可减少该值。")
    if len(rows) >= 2:
        lines.append("- 两个策略只差信号配时，车流、种子完全相同；"
                     "感应控制的优势在低负载、流向不均衡时最明显，高饱和且各向均匀时未必成立。")
    return "\n".join(lines)


def build_summary(result: dict[str, Any] | None = None,
                  comparison: dict[str, Any] | None = None) -> str:
    """生成一页 Markdown 实验小结。

    - 只有 result：单次运行小结（条件 + 指标 + 口径 + 边界）
    - result + comparison：对比小结（条件 + 对比表 + 结论 + 边界）
    - 两者都没有：返回空串，UI 不显示下载按钮
    """
    rows = [r for r in ((comparison or {}).get("rows") or []) if isinstance(r, dict)]
    meta = (result or {}).get("meta") or {}
    result_params = meta.get("params") or {}
    comp_params = (comparison or {}).get("params") or {}
    params = comp_params or result_params
    # 单次运行的 scene_id 在 meta 层（对比版才在 params 里），补进去统一显示
    if params is result_params and meta.get("scene_id") and "scene_id" not in params:
        params = {**params, "scene_id": meta["scene_id"]}

    if not rows and not result:
        return ""

    lines: list[str] = ["# 实验小结", ""]
    cond = _condition(params)
    if cond:
        lines += [cond, ""]

    # --- 指标表 ---
    if rows:
        lines += ["## 结果对比", "",
                  "| 指标 | " + " | ".join(str(r.get("strategy") or f"策略{i+1}")
                                        for i, r in enumerate(rows)) + " | 相对基准变化 |",
                  "|---|---|---|"]
        base = rows[0]
        for key, label, unit, digits in _COMPARE_FIELDS:
            cells = [_fmt(r.get(key), digits) + (f" {unit}" if r.get(key) is not None else "")
                     for r in rows]
            pct = _pct(rows[-1], base, key) if len(rows) >= 2 else None
            delta = f"{pct:+.1f}%" if pct is not None else "—"
            lines.append(f"| {label} | " + " | ".join(cells) + f" | {delta} |")
        lines += ["", "相对基准变化一列取最后一策略相对第一策略；"
                  "均速 / 完成车辆越高越好，等待 / 行程 / 时间损失 / 排队越低越好。", ""]
        verdict = _verdict(rows)
        if verdict:
            lines += [f"**结论**：{verdict}", ""]
    elif result:
        metrics = ((result or {}).get("metrics") or {})
        speed = metrics.get("mean_speed_ms")
        speed_value = speed.get("value") if isinstance(speed, dict) else speed
        lines += ["## 结果指标", "", "| 指标 | 数值 |", "|---|---|"]
        for key, label, unit, digits in _SINGLE_FIELDS:
            raw = speed_value if key == "mean_speed_ms" else metrics.get(key)
            text = _fmt(raw, digits) + (f" {unit}" if raw is not None else "")
            lines.append(f"| {label} | {text} |")
        lines.append("")

    # --- 口径与边界 ---
    lines += ["## 指标口径与适用边界", "", _boundary(result, rows), ""]
    finished = meta.get("finished_at")
    if finished:
        lines.append(f"数据时间戳：{finished}")
    return "\n".join(lines).rstrip() + "\n"
