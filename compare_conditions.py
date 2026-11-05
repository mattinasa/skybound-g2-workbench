"""对比区"同条件"判定的纯逻辑（不依赖 Streamlit，便于单测）。

验收要求：两种信号策略必须在**相同条件**下各跑一次，指标差异才能归因于策略。
所以对比区要把两次运行的条件逐项摆出来，并明确哪些不一致。

设计约定：
    - 场景 / 交通需求 / 仿真时长 / 随机种子  → 必须一致（参与判定）
    - 信号策略                              → 对比变量本身，只展示、不判定
"""

from __future__ import annotations

# 参与一致性判定的字段，与 _render_condition_check 的提示文案保持一致
CHECKED_ITEMS = ("场景", "交通需求", "仿真时长 (s)", "随机种子")


def _param(params: dict, key: str):
    """参数键兼容：工作台写的是 duration_s，早期快照里出现过 duration。"""
    if key == "duration_s":
        if "duration_s" in params:
            return params.get("duration_s")
        return params.get("duration")
    return params.get(key)


def demand_label(params: dict) -> str:
    """把需求参数渲染成可读文本（vph 与 flows 二选一）。"""
    if "vph" in params and params.get("vph") is not None:
        return f"流量 vph={params['vph']} veh/h"
    if "flows" in params and params.get("flows") is not None:
        return f"车辆数 flows={params['flows']}"
    return "未指定"


def condition_rows(base_s: dict, curr_s: dict) -> list[dict]:
    """逐项比较两次运行的条件，返回供渲染的行。

    信号策略是对比变量（对比的目的就是比较两种策略），只展示、不参与判定。
    所有值统一转成字符串，避免 st.table 的列混合类型导致 Arrow 序列化失败。
    """
    bp = base_s.get("params") or {}
    cp = curr_s.get("params") or {}
    pairs = [
        # (条件项, baseline 值, current 值, 是否参与一致性判定)
        ("场景", base_s.get("scene"), curr_s.get("scene"), True),
        ("交通需求", demand_label(bp), demand_label(cp), True),
        ("仿真时长 (s)", _param(bp, "duration_s"), _param(cp, "duration_s"), True),
        ("随机种子", _param(bp, "seed"), _param(cp, "seed"), True),
        (
            "信号策略（对比变量）",
            base_s.get("strategy") or "无信号灯",
            curr_s.get("strategy") or "无信号灯",
            False,
        ),
    ]
    rows = []
    for name, base, curr, checked in pairs:
        # 两侧都缺省时不算不一致：早期快照可能没记录时长，不能误报
        both_missing = base is None and curr is None
        same = base == curr
        rows.append({
            "条件项": name,
            "Baseline": "未记录" if base is None else str(base),
            "Current": "未记录" if curr is None else str(curr),
            "一致": "✓" if same else ("—" if not checked else "✗"),
            "_checked": checked,
            "_mismatch": bool(checked and not same and not both_missing),
        })
    return rows


def mismatched_items(rows: list[dict]) -> list[str]:
    """取出不一致的条件项名称，用于拼错误提示。"""
    return [r["条件项"] for r in rows if r.get("_mismatch")]


def is_same_condition(base_s: dict | None, curr_s: dict | None) -> bool:
    """两次运行是否满足同条件；任一缺少条件记录都判为不满足。"""
    if not base_s or not curr_s:
        return False
    return not mismatched_items(condition_rows(base_s, curr_s))
