"""把一次对话运行沉淀成可展示、可评测的 Agent 决策轨迹。

为什么需要
----------
参赛赛道考的是 Agent：评委要看到的是「一句话 → 谁做的决策 → 调了哪些工具
→ 参数怎么来的 → 跑出了什么」，而不只是最后一堆指标。对话链路原本只把
步骤打印在 Streamlit 会话里，关掉页面就没了；这里把它写成运行目录下的
``agent_trace.json``，和 ``result.json`` 同源同目录。

设计原则
--------
- 只记录已经发生的事实（state.history / tti_log），不重跑、不猜测；
- 每步的 planner 来自 tti_log 的 action_end 事件，逐步进对齐，不拿最后一次
  的 planner 冒充全部步骤；
- 任何字段缺失都留 None，不编数字；
- observation 可能塞着不可序列化的对象，统一走 ``_jsonable`` 兜底。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable

TRACE_FILE = "agent_trace.json"
SCHEMA_VERSION = 1

#: 单步 reason / observation 最多留多少字符，避免轨迹文件被 SUMO 日志撑爆
_MAX_TEXT = 600


def _jsonable(value: Any, depth: int = 0) -> Any:
    """把任意步骤产物压成能写进 JSON 的值，不抛异常。"""
    if depth > 4:
        return str(value)[:_MAX_TEXT]
    if value is None or isinstance(value, (bool, int, float, str)):
        if isinstance(value, str) and len(value) > _MAX_TEXT:
            return value[:_MAX_TEXT] + "…"
        return value
    if isinstance(value, dict):
        return {str(k): _jsonable(v, depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(v, depth + 1) for v in list(value)[:50]]
    return str(value)[:_MAX_TEXT]


def _repo_relative(value: Any) -> str | None:
    """轨迹文件要能跨机器看：仓库内的路径一律写成仓库相对路径。"""
    if not value:
        return None
    path = Path(str(value))
    root = Path(__file__).resolve().parents[1]
    try:
        return path.resolve().relative_to(root).as_posix()
    except (OSError, ValueError):
        return str(value)


def _planner_events(tti_log: Iterable[dict[str, Any]] | None) -> list[dict[str, Any]]:
    events = []
    for event in tti_log or []:
        if isinstance(event, dict) and event.get("type") == "action_end":
            events.append(event)
    return events


def build_trace(
    state: Any,
    user_text: str,
    tti_log: Iterable[dict[str, Any]] | None = None,
    *,
    elapsed_s: float | None = None,
    result_json: str | None = None,
) -> dict[str, Any]:
    """把 AgentState + 计时日志整理成一份 agent_trace 字典。"""
    context = getattr(state, "context", {}) or {}
    planner_mode = context.get("planner")
    planner_model = context.get("planner_model")
    planner_error = context.get("planner_error")

    # planner 决定场景是谁认出来的；规则回退时用数据驱动的确定性锚定（L3）
    if planner_mode == "llm":
        scene_source = "模型语义匹配 + 代码校验（L1/L2）"
    elif planner_mode == "rule":
        scene_source = "规则锚定兜底（L3）"
    else:
        scene_source = None

    events = _planner_events(tti_log)
    steps: list[dict[str, Any]] = []
    for rec in getattr(state, "history", []) or []:
        # run_until_done 那条无界面链路不写 idx（全是 0），按出现顺序补号，
        # 否则四步都叫 0，评审没法对账。
        idx = int(getattr(rec, "idx", 0) or 0) or len(steps) + 1
        event = events[idx - 1] if idx - 1 < len(events) else {}
        step_planner = event.get("planner") or planner_mode
        step_error = event.get("planner_error")
        step = {
            "idx": idx,
            "action": getattr(rec, "action", None),
            "thought": getattr(rec, "thought", None),
            "params": _jsonable(getattr(rec, "params", {}) or {}),
            "observation": _jsonable(getattr(rec, "observation", None)),
            "kpi": _jsonable(getattr(rec, "kpi", None)),
            "planner": step_planner,
            "planner_model": event.get("planner_model") or (
                planner_model if step_planner == planner_mode else None
            ),
            "planner_error": str(step_error)[:_MAX_TEXT] if step_error else None,
            "elapsed_s": round(float(event.get("t_rel")), 3)
            if event.get("t_rel") is not None
            else None,
        }
        steps.append(step)

    demand = _jsonable(context.get("demand") or {})
    trace: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "user_text": user_text,
        "elapsed_s": round(float(elapsed_s), 3) if elapsed_s is not None else None,
        "planner": {
            "mode": planner_mode,
            "model": planner_model,
            "error": str(planner_error)[:_MAX_TEXT] if planner_error else None,
        },
        "scene": {
            "scene_id": context.get("loaded_scene"),
            "strategy": context.get("strategy"),
            "match_source": scene_source,
        },
        "demand": {
            "vph": demand.get("vph") if isinstance(demand, dict) else None,
            "duration_s": context.get("duration_s"),
            "detail": demand,
        },
        "steps": steps,
        "tool_call_count": len(steps),
        "result_json": _repo_relative(result_json),
    }
    return trace


def write_trace(run_dir: str | Path, trace: dict[str, Any]) -> Path:
    """把轨迹写到运行目录，与 result.json 同目录同源。"""
    base = Path(run_dir)
    base.mkdir(parents=True, exist_ok=True)
    path = base / TRACE_FILE
    path.write_text(
        json.dumps(trace, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return path


def read_trace(run_dir: str | Path) -> dict[str, Any] | None:
    """读轨迹文件；没有或不合法时返回 None，调用方据此隐藏入口。"""
    path = Path(run_dir) / TRACE_FILE
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None
