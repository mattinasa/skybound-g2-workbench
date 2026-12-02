# app_chat.py
import os, json, asyncio, logging, re, sys, time, shutil
import streamlit as st
from pathlib import Path
import xml.etree.ElementTree as ET
import plotly.graph_objects as go

# === Project-local modules (rename according to your path layout) ===
from agent.state import AgentState, KPI
from agent.mcp_uplink import MCPUplink
from agent.agent_mcp import ChatSUMOAgentMCP, demand_from_text
# from agent.policy import PolicyEngine
from mcp import StdioServerParameters

# T4 工作台控件（场景/需求/策略/校验/导出），独立成模块以减少 app_chat 的改动面
import ui_workbench
# T4 对比区条件一致性判定（纯逻辑，可单测）
import compare_conditions
# 统一出口：把本次对话真的跑出来的产物翻译成 result.json（不重跑仿真）
from t5 import service as t5_service
from t5 import unify as t5_unify
# Agent 决策轨迹：与 result.json 同目录落盘，供评审/复盘直接看"谁决策、调了什么"
from agent import trace as agent_trace

logging.basicConfig(stream=sys.stderr, level=logging.INFO)

WORKSPACE = Path("./runs/session_chat")
SAVED_SIMULATIONS_DIR = Path("./saved_simulation")

# ---- Providers (kept consistent with run_demo_mcp.py) ----
def _normalize_sumo_home(raw_path: str | None) -> str | None:
    if not raw_path:
        return None

    raw = raw_path.strip()
    if not raw:
        return None

    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = (Path.cwd() / path).resolve()
    else:
        path = path.resolve()

    if path.name in {"sumo", "sumo-gui"} and path.parent.name == "bin":
        return str(path.parent.parent)
    if path.name in {"bin", "tools"}:
        return str(path.parent)
    return str(path)


def _build_sumo_environment() -> tuple[dict[str, str], str | None, str | None]:
    env = dict(os.environ, PYTHONUNBUFFERED="1")
    configured_home = _normalize_sumo_home(st.session_state.get("sumo_home_input"))
    if not configured_home:
        return env, None, None

    sumo_home = Path(configured_home)
    if not sumo_home.exists():
        return env, None, f"SUMO path does not exist: {sumo_home}"

    bin_dir = sumo_home / "bin"
    tools_dir = sumo_home / "tools"
    if not bin_dir.exists() and not tools_dir.exists():
        return env, None, (
            f"`{sumo_home}` does not look like a SUMO installation. "
            "Expected `bin/` or `tools/` inside that directory."
        )

    env["SUMO_HOME"] = str(sumo_home)

    if bin_dir.exists():
        path_entries = [str(bin_dir), env.get("PATH", "")]
        env["PATH"] = os.pathsep.join(entry for entry in path_entries if entry)

    if tools_dir.exists():
        pythonpath_entries = [str(tools_dir), env.get("PYTHONPATH", "")]
        env["PYTHONPATH"] = os.pathsep.join(entry for entry in pythonpath_entries if entry)
        if str(tools_dir) not in sys.path:
            sys.path.append(str(tools_dir))

    os.environ["SUMO_HOME"] = str(sumo_home)
    if bin_dir.exists():
        os.environ["PATH"] = env["PATH"]
    if tools_dir.exists():
        os.environ["PYTHONPATH"] = env["PYTHONPATH"]

    return env, str(sumo_home), None


def stdio_params(pyfile: str) -> StdioServerParameters:
    env, _, _ = _build_sumo_environment()
    return StdioServerParameters(
        command=sys.executable,
        args=[pyfile],
        cwd=os.getcwd(),
        env=env,
    )

def _reset_run_workspace(path: str = "./runs/session_chat") -> None:
    """Delete previous run artifacts and recreate the workspace dir."""
    try:
        if os.path.exists(path):
            shutil.rmtree(path, ignore_errors=True)
        os.makedirs(path, exist_ok=True)
        logging.info("Workspace reset: %s", path)
    except Exception as e:
        logging.warning("Failed to reset workspace %s: %s", path, e)

def _build_providers() -> list[StdioServerParameters]:
    return [
        stdio_params("providers/provider_sumo_builder.py"),
        stdio_params("providers/provider_sumo_runner.py"),
        stdio_params("providers/provider_metrics.py"),
        stdio_params("providers/provider_sumo_modifier.py"),
        stdio_params("providers/provider_traffic_generator.py"),
    ]


FALLBACK_TOOL_MAP = {
    "build_net_from_realworld": 0,
    "build_net_from_roundabout": 0,
    "build_routes_random": 0,
    "write_sumocfg": 0,
    "run": 1,
    "tripinfo_mean_speed": 2,
    "tripinfo_travel_time_summary": 2,
    "emissions_total": 2,
    "edgedata_density_summary": 2,
    "edge_set_speed": 3,
    "tls_apply_program": 3,
    "cfg_add_additional": 3,
    "generate_flow_route": 5,
}

# ---- Convert each step into a human-readable narration ----
def narrate_step(action: str, params: dict, observation, kpi: KPI | None) -> str:
    a = action.upper()
    if a == "BUILD_NET":
        if isinstance(observation, dict):
            net_path = observation.get("net", "OK")
            attempts = observation.get("attempts")
            if attempts:
                return f"Network file built: `{net_path}` (attempt {attempts}/3)."
            return f"Network file built: `{net_path}`."
        return f"Network file built: `{observation}`."
    if a == "LOAD_SCENE":
        if isinstance(observation, dict) and observation.get("status") == "ok":
            scene_id = observation.get("scene_id")
            extra = observation.get("message") or ""
            return f"已加载场景 `{scene_id}`。{extra}"
        return f"Loaded scenario."
    if a == "BUILD_ROUTES":
        return "Generated random routes and wrote the SUMO config."
    if a == "RUN":
        if isinstance(observation, dict):
            event_results = observation.get("event_results") or []
            if event_results:
                first = event_results[0]
                if first.get("status") == "completed":
                    queue_text = "queue formed" if first.get("queue_formed") else "no clear queue formed"
                    vehicle_id = (first.get("control_params") or {}).get("selected_vehicle_id") or first.get("vehicle_id")
                    return (
                        "▶Simulation finished. "
                        f"Controlled vehicle `{vehicle_id}` on `{first.get('road_name')}`; {queue_text} "
                        f"(max followers={first.get('max_queue_length', 0)})."
                    )
                return f"▶Simulation finished. Event status: {first.get('message') or first.get('status')}."
        return "▶Simulation finished. (log saved)"
    if a == "ANALYZE":
        ms = (kpi.mean_speed if kpi else None)
        if ms is not None:
            return f"Mean speed ≈ {ms:.3f} m/s ({ms*3.6:.1f} km/h)."
        return "Analyzed results."
    if a == "MODIFY":
        # if "patch" in observation:
        #     p = observation["patch"]
        #     return f"Modified edge {p.get('edge_id')}."
        
        return f"Applied a modification {observation}."
    if a == "STOP":
        if isinstance(observation, dict) and observation.get("requires_user_input") == True:
            user_req = observation.get("user_request")
            instructions = user_req.get("instructions")
            return f"Awaiting your input: {instructions}"

        if isinstance(observation, str):
            if observation == "stopped by planner":
                return "Done."
            return f"ℹ{observation}"

        return "Done."
    return f"ℹ{action} finished."


def _extract_error_message(observation) -> str | None:
    if isinstance(observation, str):
        if observation.startswith("ERROR:"):
            return observation[len("ERROR:"):].strip()
        return None

    if isinstance(observation, dict):
        if observation.get("status") == "error":
            return str(observation.get("error") or observation.get("message") or "Unknown error")
        if observation.get("error"):
            return str(observation["error"])

    return None


def _default_dashboard_metrics() -> dict:
    return {
        "mean_speed": {"value": "N/A", "delta": None, "raw": None},
        "travel_time": {"value": "N/A", "delta": None, "raw": None},
        "co2": {"value": "N/A", "delta": None, "raw": None},
        "completed_trips": {"value": "N/A", "delta": None, "raw": None},
    }


def _default_scenario_snapshot() -> dict | None:
    return None


def _format_number(value: float) -> str:
    if float(value).is_integer():
        return f"{int(value):,}"
    return f"{value:,.1f}"


def _format_delta(current: float | None, previous: float | None, unit: str, decimals: int = 1) -> str | None:
    if current is None or previous is None:
        return None

    delta = float(current) - float(previous)
    sign = "+" if delta > 0 else ""
    return f"{sign}{delta:.{decimals}f} {unit}"


def _metric_unit(metric_key: str) -> str:
    return {
        "mean_speed": "m/s",
        "travel_time": "s",
        "co2": "t",
        "completed_trips": "trips",
    }[metric_key]


def _metric_decimals(metric_key: str) -> int:
    return {
        "mean_speed": 3,
        "travel_time": 1,
        "co2": 3,
        "completed_trips": 0,
    }[metric_key]


def _build_scenario_snapshot(prompt: str | None = None) -> dict | None:
    metrics = st.session_state.get("dashboard_metrics", _default_dashboard_metrics())
    raw_metrics = {
        key: value.get("raw")
        for key, value in metrics.items()
    }
    if not any(v is not None for v in raw_metrics.values()):
        return None

    return {
        "label": prompt or "Scenario",
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "metrics": metrics,
        # T4: 记录本次运行的工作台条件（场景/需求/时长/种子/策略），
        # 供对比区校验"同条件"——验收要求两种策略在相同条件下运行。
        "settings": _current_workbench_settings(),
    }


def _current_workbench_settings() -> dict | None:
    """取本次运行的工作台条件；未通过工作台运行时返回 None。"""
    settings = st.session_state.get("active_run_settings")
    if not settings:
        return None
    return {
        "scene": settings.get("scene"),
        "strategy": settings.get("strategy"),
        "params": dict(settings.get("params") or {}),
    }


def _demand_label(params: dict) -> str:
    """把需求参数渲染成可读文本（vph 与 flows 二选一）。

    实现在 compare_conditions.demand_label，这里保留旧名以免影响外部调用。
    """
    return compare_conditions.demand_label(params)


def _condition_rows(base_s: dict, curr_s: dict) -> list[dict]:
    """逐项比较两次运行的条件，返回供渲染的行（见 compare_conditions.condition_rows）。"""
    return compare_conditions.condition_rows(base_s, curr_s)


def _render_condition_check(baseline: dict, current: dict) -> bool:
    """显示条件一致性校验块；返回两次运行是否满足同条件。"""
    base_s = baseline.get("settings")
    curr_s = current.get("settings")
    if not base_s or not curr_s:
        st.warning(
            "至少有一次运行未通过工作台发起，无法记录运行条件，"
            "本对比不满足『同条件』验收要求。建议两次都从侧边栏工作台点「用这些设置运行」。"
        )
        return False

    rows = _condition_rows(base_s, curr_s)
    st.markdown("**条件一致性校验**")
    st.table([{k: v for k, v in row.items() if not k.startswith("_")} for row in rows])

    mismatched = compare_conditions.mismatched_items(rows)
    if mismatched:
        st.error(
            f"本次对比条件不一致（{'、'.join(mismatched)}），"
            "指标差异不能归因于策略，**结论无效**。请锁定相同的场景 / 需求 / 时长 / 种子后重新运行。"
        )
        return False

    st.success("两次运行满足同条件（场景 / 交通需求 / 时长 / 种子一致），指标差异可归因于信号策略。")
    return True


def _render_scenario_compare() -> None:
    baseline = st.session_state.get("compare_baseline")
    current = st.session_state.get("latest_scenario")
    if not baseline or not current:
        return

    st.markdown("### Scenario Compare")
    st.caption(
        f"Baseline: {baseline['label']} ({baseline['timestamp']})  |  "
        f"Current: {current['label']} ({current['timestamp']})"
    )

    _render_condition_check(baseline, current)

    compare_rows = []
    metric_labels = {
        "mean_speed": "Mean speed",
        "travel_time": "Travel time",
        "co2": "Total CO2",
        "completed_trips": "Completed trips",
    }

    for metric_key, label in metric_labels.items():
        base_metric = baseline["metrics"].get(metric_key, {})
        curr_metric = current["metrics"].get(metric_key, {})
        base_raw = base_metric.get("raw")
        curr_raw = curr_metric.get("raw")

        diff = _format_delta(
            curr_raw,
            base_raw,
            _metric_unit(metric_key),
            decimals=_metric_decimals(metric_key),
        )

        better = "Tie"
        if base_raw is not None and curr_raw is not None:
            if metric_key in {"mean_speed", "completed_trips"}:
                if curr_raw > base_raw:
                    better = "Current"
                elif curr_raw < base_raw:
                    better = "Baseline"
            else:
                if curr_raw < base_raw:
                    better = "Current"
                elif curr_raw > base_raw:
                    better = "Baseline"

        compare_rows.append(
            {
                "Metric": label,
                "Baseline": base_metric.get("value", "N/A"),
                "Current": curr_metric.get("value", "N/A"),
                "Delta": diff or "N/A",
                "Better": better,
            }
        )

    st.table(compare_rows)


async def _refresh_dashboard_metrics(uplink: MCPUplink, state: AgentState) -> None:
    tripinfo_path = os.path.join(state.workspace, "tripinfo.xml")
    if not os.path.exists(tripinfo_path):
        return

    mean_speed_res = await uplink.call("tripinfo_mean_speed", {"path": tripinfo_path})
    travel_time_res = await uplink.call(
        "tripinfo_travel_time_summary", {"path": tripinfo_path}
    )
    emissions_res = await uplink.call("emissions_total", {"path": tripinfo_path, "unit": "kg"})

    mean_speed = mean_speed_res.get("value")
    avg_travel_time = travel_time_res.get("avg_travel_time_s")
    trips_count = travel_time_res.get("count") or emissions_res.get("trips_count")
    co2_total = (emissions_res.get("totals") or {}).get("CO2_abs")/1000
    previous_metrics = st.session_state.get("dashboard_metrics", _default_dashboard_metrics())

    previous_mean_speed = previous_metrics.get("mean_speed", {}).get("raw")
    previous_travel_time = previous_metrics.get("travel_time", {}).get("raw")
    previous_co2 = previous_metrics.get("co2", {}).get("raw")
    previous_completed_trips = previous_metrics.get("completed_trips", {}).get("raw")

    st.session_state["dashboard_metrics"] = {
        "mean_speed": {
            "value": f"{float(mean_speed):.3f} m/s" if mean_speed is not None else "N/A",
            "delta": _format_delta(mean_speed, previous_mean_speed, "m/s", decimals=3),
            "raw": float(mean_speed) if mean_speed is not None else None,
        },
        "travel_time": {
            "value": f"{float(avg_travel_time):.1f} s" if avg_travel_time is not None else "N/A",
            "delta": _format_delta(avg_travel_time, previous_travel_time, "s", decimals=1),
            "raw": float(avg_travel_time) if avg_travel_time is not None else None,
        },
        "co2": {
            "value": f"{float(co2_total):.3f} t" if co2_total is not None else "N/A",
            "delta": _format_delta(co2_total, previous_co2, "t", decimals=3),
            "raw": float(co2_total) if co2_total is not None else None,
        },
        "completed_trips": {
            "value": _format_number(float(trips_count)) if trips_count is not None else "N/A",
            "delta": _format_delta(trips_count, previous_completed_trips, "trips", decimals=0),
            "raw": float(trips_count) if trips_count is not None else None,
        },
    }


def render_top_metrics(mean_speed_slot, travel_time_slot, co2_slot, completed_trips_slot) -> None:
    metrics = st.session_state.get("dashboard_metrics", _default_dashboard_metrics())
    mean_speed_slot.metric(
        "Mean speed",
        metrics["mean_speed"]["value"],
        metrics["mean_speed"]["delta"],
    )
    travel_time_slot.metric(
        "Travel time",
        metrics["travel_time"]["value"],
        metrics["travel_time"]["delta"],
    )
    co2_slot.metric(
        "Total CO2",
        metrics["co2"]["value"],
        metrics["co2"]["delta"],
    )
    completed_trips_slot.metric(
        "Completed trips",
        metrics["completed_trips"]["value"],
        metrics["completed_trips"]["delta"],
    )


def _stage_label(action: str | None) -> tuple[str, float]:
    mapping = {
        "LOAD_SCENE": ("Loading scenario", 0.15),
        "BUILD_NET": ("Building network", 0.25),
        "BUILD_ROUTES": ("Generating routes", 0.45),
        "RUN": ("Running simulation", 0.70),
        "ANALYZE": ("Analyzing results", 0.90),
        "MODIFY": ("Applying modification", 0.55),
        "STOP": ("Finishing up", 1.0),
    }
    return mapping.get(action or "", ("Preparing run", 0.10))


def render_loading_status(status_slot, stage: str, detail: str = "", progress: float = 0.0, tone: str = "info") -> None:
    with status_slot.container():
        st.markdown("### Current Step")
        progress = max(0.0, min(1.0, progress))
        st.progress(progress)
        message = f"**{stage}**"
        if detail:
            message += f"  \n{detail}"

        if tone == "error":
            st.error(message)
        elif tone == "success":
            st.success(message)
        else:
            st.info(message)


def _log_tti_event(tti_log: list[dict], t0: float, ev_type: str, **kwargs) -> None:
    tti_log.append({
        "ts": time.time(),
        "t_rel": time.time() - t0,
        "type": ev_type,
        **kwargs,
    })


def _get_or_create_agent_state(user_text: str) -> AgentState:
    if "agent_state" not in st.session_state:
        st.session_state.agent_state = AgentState.create(
            goal=user_text, workspace="./runs/session_chat"
        )
    state: AgentState = st.session_state.agent_state
    state.goal = user_text
    return state


def _sync_selected_edge_to_state(state: AgentState) -> None:
    selected_edge = st.session_state.get("selected_edge")
    if isinstance(selected_edge, dict) and selected_edge.get("edge_id"):
        state.context["selected_edge"] = {
            "edge_id": selected_edge.get("edge_id"),
            "edge_name": selected_edge.get("edge_name"),
            "lanes": selected_edge.get("lanes"),
            "speed_limit": selected_edge.get("speed_limit"),
            "net_path": selected_edge.get("net_path"),
        }
    else:
        state.context.pop("selected_edge", None)


_HTML_TAG_RE = re.compile(r"</?[A-Za-z][^>\n]*>")


def _sanitize_md(text) -> str:
    """Strip raw HTML (incl. LLM <think> tags) that crashes Streamlit's DOM.

    Known failure mode: NotFoundError: Failed to execute 'insertBefore' on 'Node'
    when markdown containing HTML-like tags is re-rendered on rerun.
    """
    if not isinstance(text, str):
        return text
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S | re.I)
    text = re.sub(r"<think>.*$", "", text, flags=re.S | re.I)
    return _HTML_TAG_RE.sub("", text)


def _record_step_error(error_message: str, progress: float, status_slot) -> None:
    st.session_state["last_run_failed"] = True
    st.session_state["last_run_error"] = error_message
    render_loading_status(
        status_slot,
        "Run failed",
        error_message,
        progress,
        tone="error",
    )
    with st.chat_message("assistant"):
        st.error(f"ChatSUMO stopped because of an error: {_sanitize_md(error_message)}")
    st.session_state.history.append(
        ("assistant", f"**Error:** {_sanitize_md(error_message)}")
    )


def _planner_llm():
    """对话规划用的模型配置。

    没有 Key 就返回 None，规划器会退回规则并在界面上明确提示——不静默降级。
    """
    if not os.environ.get("OPENAI_API_KEY"):
        return None
    return {
        "base_url": os.environ.get("OPENAI_BASE_URL") or "https://api.deepseek.com",
        "model": os.environ.get("OPENAI_MODEL") or "deepseek-chat",
    }


def _planner_label(state: AgentState) -> str:
    """这一步是谁决策的：模型，还是模型不可用后的规则回退。"""
    mode = state.context.get("planner")
    if mode == "llm":
        model = state.context.get("planner_model") or "model"
        return f"模型 {model}"
    if mode == "rule":
        return "规则回退"
    return ""


def _render_step_update(rec, status_slot, planner_label: str = "") -> tuple[str, float]:
    action = rec.action
    reason = _sanitize_md(rec.thought or "")
    stage, progress = _stage_label(action)
    render_loading_status(status_slot, stage, reason, progress)

    badge = f" ({planner_label})" if planner_label else ""
    with st.chat_message("assistant"):
        st.markdown(f"**Planner**{badge} -> `{action}` · {reason}")

    return action, progress


def _persist_tti_log(state: AgentState, tti_log: list[dict]) -> None:
    tti_path = Path(state.workspace) / "tti_log.json"
    with open(tti_path, "w") as f:
        json.dump(tti_log, f, indent=2)


async def _run_agent_steps(agent: ChatSUMOAgentMCP, state: AgentState, status_slot, tti_log: list[dict], t0: float, max_steps: int = 8) -> None:
    warned_rule_fallback = False
    for _ in range(max_steps):
        _log_tti_event(tti_log, t0, "action_start")
        await agent.step(state)

        if not state.history:
            raise RuntimeError("Agent step completed without producing a history record.")

        rec = state.history[-1]
        planner_label = _planner_label(state)
        _log_tti_event(
            tti_log,
            t0,
            "action_end",
            action=rec.action,
            planner=state.context.get("planner"),
            planner_model=state.context.get("planner_model"),
            planner_error=state.context.get("planner_error"),
        )

        # 模型不可用时只提示一次：这是"以为没接大模型"的真正原因，必须让人看见。
        if not warned_rule_fallback and state.context.get("planner") == "rule":
            warned_rule_fallback = True
            detail = state.context.get("planner_error") or "未知原因"
            st.warning(
                "本次是规则回退规划，不是模型规划：" + str(detail)
                + "。请检查 local_env.bat 里的 OPENAI_API_KEY，"
                "以及启动脚本中的 OPENAI_BASE_URL / OPENAI_MODEL。"
            )

        action, progress = _render_step_update(rec, status_slot, planner_label)

        error_message = _extract_error_message(rec.observation)
        if error_message:
            _record_step_error(error_message, progress, status_slot)
            break

        message = narrate_step(action, rec.params or {}, rec.observation, rec.kpi)
        with st.chat_message("assistant"):
            st.markdown(_sanitize_md(message))

        _persist_tti_log(state, tti_log)

        if action == "STOP":
            break


def _export_unified_run(state: AgentState) -> dict:
    """把本次对话**真的跑出来的**产物翻译成统一出口，并同步指标卡与地图。

    关键：这里不重跑仿真。面板读数与地图轨迹都来自这一次的 tripinfo/fcd，
    否则"同源"只是口号——两次发车时刻不同，平均速度必然对不上。

    返回给页面用的摘要（成功/失败、数字、地图有没有切过去）。
    """
    run_dir = Path(state.workspace or WORKSPACE)
    demand = state.context.get("demand") or {}
    scene_id = state.context.get("loaded_scene")

    # 对话里换了场景就同步回侧边栏。否则左侧还停在旧场景，结果面板会弹
    # 「数字来自 A、你选的是 B」——用户会以为必须先手动设好场景才能对话。
    # 走 wb_pending_scene 而不是直接写 wb_scene_label：后者已经被 selectbox
    # 实例化，渲染期间赋值会报 "cannot be modified after instantiated"。
    if scene_id:
        st.session_state["wb_jump_preset"] = True
        st.session_state["wb_pending_scene"] = scene_id

    if not scene_id:
        # 没走 LOAD_SCENE（自己建网/建车流）时，用侧边栏选中的场景标注这次结果，
        # 让面板能对上"我在哪个场景里跑的这一句"；取不到就留空。
        try:
            scene_id = ui_workbench._selected_scene_id()
        except Exception:  # noqa: BLE001 - 纯标注用途，取不到不影响结果
            scene_id = None

    try:
        info = t5_unify.export(
            run_dir,
            scene_id=scene_id,
            vph=demand.get("vph"),
            # LOAD_SCENE 时从 scene.json 挑出的信号策略（actuated 优先）；
            # 对照实验必须知道"这个数是哪套配时跑出来的"
            strategy=state.context.get("strategy"),
            duration=state.context.get("duration_s"),
            demand_source=demand.get("source"),
        )
    except (t5_unify.UnifyError, FileNotFoundError, ValueError) as exc:
        return {"ok": False, "reason": "no_run", "message": str(exc)}
    except Exception as exc:  # noqa: BLE001 - 翻译失败不该让整轮对话报错
        logging.exception("unify export failed: %s", exc)
        return {"ok": False, "reason": "error", "message": f"统一出口写入失败：{exc}"}

    result = info["result"]
    result["_out_dir"] = str(run_dir.resolve())
    metrics = result.get("metrics") or {}
    speed = (metrics.get("mean_speed_ms") or {}).get("value")

    # 结果面板读的是 session_state 里的这份，不刷新它面板就会停在上一次 T5 直跑。
    st.session_state["t5_result"] = result
    st.session_state["t5_comparison"] = None
    st.session_state["t5_error"] = None
    st.session_state["t5_note"] = "本次结果来自对话链路，与地图回放是同一次仿真。"

    # 指标卡以 result.json 为准（与「本次运行结果」面板、导出区同一份数据）；
    # CO2 不在结果口径里，保留 _refresh_dashboard_metrics 之前算的值。
    current = dict(st.session_state.get("dashboard_metrics") or _default_dashboard_metrics())
    current.update(t5_service.dashboard_patch(result, current))
    st.session_state["dashboard_metrics"] = current

    map_ok, map_msg = False, "本次 cfg 没有导出 fcd.xml"
    if info["map_ready"]:
        try:
            map_ok, map_msg = ui_workbench._live_reload(run_dir)
        except Exception as exc:  # noqa: BLE001 - 回放服务没起不该影响对话
            map_ok, map_msg = False, f"回放服务不可用：{exc}"

    params = (result.get("meta") or {}).get("params") or {}
    # 兜底校验：用户说了流量、但这次跑的不是那个数（例如场景自带固定需求），
    # 必须当面说清，否则又会变成"我说 300、跑出来 400"的静默差错。
    requested = demand_from_text(getattr(state, "goal", "") or "")
    demand_warning = None
    if requested and (params.get("vph") is None or int(params["vph"]) != requested):
        actual = params.get("vph")
        demand_warning = (
            f"原话里的 {requested} veh/h 这次没有生效"
            f"（本次实际：{f'{int(actual)} veh/h' if actual else '场景自带固定需求'}）。"
            "要按这个流量跑，请再说一句「车流改成 "
            f"{requested} 辆/小时」，让它重建车流后再仿真。"
        )

    return {
        "ok": True,
        "metrics": {
            "speed": float(speed) if speed is not None else None,
            "completed": metrics.get("vehicles_completed"),
            "vph": params.get("vph"),
            "duration": params.get("duration_s"),
            "demand_source": params.get("demand_source"),
        },
        "demand_warning": demand_warning,
        "map_ok": map_ok,
        "map_msg": map_msg,
        "result_path": info["result_path"],
    }


async def _finalize_chat_turn(
    uplink: MCPUplink,
    state: AgentState,
    user_text: str,
    status_slot,
    tti_log: list[dict] | None = None,
    t0: float | None = None,
) -> None:
    if not st.session_state.get("last_run_failed", False):
        await _refresh_dashboard_metrics(uplink, state)
        # 先算指标（含 CO2），再用统一出口的数覆盖速度/行程时间/完成车辆，
        # 保证顶部卡与 result.json 逐位一致。
        st.session_state["chat_export"] = _export_unified_run(state)
        latest_snapshot = _build_scenario_snapshot(user_text)
        if latest_snapshot:
            st.session_state["latest_scenario"] = latest_snapshot
        render_loading_status(status_slot, "Run complete", "Artifacts and KPIs are ready.", 1.0, tone="success")

    # 决策轨迹：成功和失败都落盘。Agent 研发赛道要看的就是这段——
    # 谁做的决策、调了哪些工具、参数从哪来、最终指向哪份 result.json。
    try:
        export_info = st.session_state.get("chat_export") or {}
        trace = agent_trace.build_trace(
            state,
            user_text,
            tti_log,
            elapsed_s=(time.time() - t0) if t0 is not None else None,
            result_json=export_info.get("result_path"),
        )
        agent_trace.write_trace(state.workspace, trace)
        st.session_state["agent_trace"] = trace
    except Exception:  # noqa: BLE001 - 轨迹写失败不该让一次成功运行报错
        logging.exception("agent trace write failed")


# ---- One complete turn: from user language to execution and reply ----
async def chat_turn(user_text: str, status_slot):
    tti_log = []
    t0 = time.time()
    # 这一轮的起点：页面用它判断 result.json 是"刚写的"还是"上一轮的"
    st.session_state["_turn_started_at"] = t0
    st.session_state["last_run_failed"] = False
    st.session_state["last_run_error"] = None
    render_loading_status(status_slot, "Connecting to providers", "Starting ChatSUMO run...", 0.05)
    _log_tti_event(tti_log, t0, "user_input", text=user_text)
    
    try:
        providers = _build_providers()
        async with MCPUplink(providers, fallback_tool_map=FALLBACK_TOOL_MAP) as uplink:
            state = _get_or_create_agent_state(user_text)
            _sync_selected_edge_to_state(state)
            agent = ChatSUMOAgentMCP(uplink, llm=_planner_llm())
            await _run_agent_steps(agent, state, status_slot, tti_log, t0)
            await _finalize_chat_turn(uplink, state, user_text, status_slot, tti_log, t0)
    except Exception as e:
        logging.exception("chat_turn failed: %s", e)
        st.session_state["last_run_failed"] = True
        st.session_state["last_run_error"] = str(e)
        render_loading_status(status_slot, "Run failed", str(e), 1.0, tone="error")
        with st.chat_message("assistant"):
            st.error(f"ChatSUMO stopped because of an error: {e}")
        st.session_state.history.append(("assistant", f"**Error:** {e}"))

def _net_from_cfg(cfg_path: str) -> str | None:
    """Return absolute path to the net file referenced by a .sumocfg."""
    cfg_abs = os.path.abspath(cfg_path)
    root = ET.parse(cfg_abs).getroot()
    netfile_el = root.find(".//net-file")
    if netfile_el is None:
        return None
    rel = netfile_el.get("value", "").strip()
    return os.path.abspath(os.path.join(os.path.dirname(cfg_abs), rel))


def _parse_edge_mean_speeds(edgedata_path: str) -> dict[str, float]:
    if not edgedata_path or not os.path.exists(edgedata_path):
        return {}

    root = ET.parse(edgedata_path).getroot()
    speed_by_edge: dict[str, list[float]] = {}

    for interval in root.findall("interval"):
        for edge in interval.findall("edge"):
            edge_id = edge.get("id")
            speed_raw = edge.get("speed")
            if not edge_id or speed_raw is None:
                continue
            try:
                speed = float(speed_raw)
            except (TypeError, ValueError):
                continue
            speed_by_edge.setdefault(edge_id, []).append(speed)

    return {
        edge_id: sum(values) / len(values)
        for edge_id, values in speed_by_edge.items()
        if values
    }


def _speed_color(speed: float | None) -> str:
    if speed is None:
        return "#64748b"
    if speed < 4:
        return "#dc2626"
    if speed < 8:
        return "#f97316"
    if speed < 12:
        return "#eab308"
    if speed < 16:
        return "#84cc16"
    return "#22c55e"


def _format_edge_selection(properties: dict | None) -> str:
    if not properties:
        return "Click a road on the map to view the currently selected edge here."

    speed = properties.get("mean_speed")
    speed_text = f"{float(speed):.2f} m/s" if speed is not None else "unavailable"
    return (
        f"**Selected edge:** `{properties.get('edge_id', '-')}`  \n"
        f"**Road name:** {properties.get('edge_name') or '-'}  \n"
        f"**Mean speed:** {speed_text}  \n"
        f"**Speed limit:** {properties.get('speed_limit', '-')} m/s  \n"
        f"**Lanes:** {properties.get('lanes', '-')}"
    )


def _extract_edge_selection(map_state: dict | None, edge_lookup: dict[str, dict]) -> dict | None:
    if not map_state:
        return None

    feature = map_state.get("last_active_drawing")
    if isinstance(feature, dict):
        properties = feature.get("properties")
        if isinstance(properties, dict) and properties.get("edge_id"):
            return properties

    tooltip_edge = map_state.get("last_object_clicked_tooltip")
    if isinstance(tooltip_edge, str):
        return edge_lookup.get(tooltip_edge)

    popup_edge = map_state.get("last_object_clicked_popup")
    if isinstance(popup_edge, str):
        return edge_lookup.get(popup_edge)

    return None


def render_clickable_network_map(net_path: str, map_key: str):
    """
    Render a clickable Leaflet map for geo-enabled SUMO networks.
    Returns the currently selected edge properties or None.
    """
    try:
        import folium
        from streamlit_folium import st_folium
        from sumolib.net import readNet
    except Exception as e:
        raise RuntimeError(
            "Clickable map requires folium, streamlit-folium, and sumolib."
        ) from e

    net = readNet(net_path)
    if not (hasattr(net, "hasGeoProj") and net.hasGeoProj()):
        raise RuntimeError("Clickable map currently requires a geo-enabled SUMO network.")

    edge_mean_speeds = _parse_edge_mean_speeds(
        os.path.join(os.path.dirname(net_path), "edgedata.xml")
    )
    selected_edge = st.session_state.get("selected_edge")
    selected_edge_id = None
    if isinstance(selected_edge, dict) and selected_edge.get("net_path") == os.path.abspath(net_path):
        selected_edge_id = selected_edge.get("edge_id")

    features = []
    edge_lookup: dict[str, dict] = {}
    latitudes = []
    longitudes = []

    for edge in net.getEdges():
        if edge.isSpecial() or edge.getFunction() == "internal":
            continue

        shape = edge.getShape()
        if not shape:
            continue

        coords = []
        for x, y in shape:
            lon, lat = net.convertXY2LonLat(x, y)
            coords.append([lon, lat])
            longitudes.append(lon)
            latitudes.append(lat)

        if not coords:
            continue

        mean_speed = edge_mean_speeds.get(edge.getID())
        properties = {
            "edge_id": edge.getID(),
            "edge_name": edge.getName() or "",
            "mean_speed": round(mean_speed, 2) if mean_speed is not None else None,
            "speed_limit": round(edge.getSpeed(), 2),
            "lanes": edge.getLaneNumber(),
            "color": _speed_color(mean_speed),
            "selected": edge.getID() == selected_edge_id,
            "net_path": os.path.abspath(net_path),
        }
        edge_lookup[edge.getID()] = properties
        features.append(
            {
                "type": "Feature",
                "properties": properties,
                "geometry": {"type": "LineString", "coordinates": coords},
            }
        )

    if not features or not latitudes or not longitudes:
        raise RuntimeError("No geo edges available for interactive selection.")

    fmap = folium.Map(
        location=[sum(latitudes) / len(latitudes), sum(longitudes) / len(longitudes)],
        zoom_start=13,
        tiles="OpenStreetMap",
        control_scale=True,
    )

    def _style(feature):
        props = feature["properties"]
        is_selected = props.get("selected", False)
        return {
            "color": props.get("color", "#64748b"),
            "weight": 7 if is_selected else 4,
            "opacity": 1.0 if is_selected else 0.8,
        }

    folium.GeoJson(
        {"type": "FeatureCollection", "features": features},
        style_function=_style,
        highlight_function=lambda _: {"weight": 8, "color": "#38bdf8", "opacity": 1.0},
        tooltip=folium.GeoJsonTooltip(
            fields=["edge_id", "edge_name", "mean_speed", "speed_limit", "lanes"],
            aliases=["Edge ID", "Road", "Mean speed", "Speed limit", "Lanes"],
            sticky=True,
            labels=True,
        ),
        popup=folium.GeoJsonPopup(
            fields=["edge_id"],
            aliases=["Selected"],
            labels=True,
        ),
        name="network",
    ).add_to(fmap)

    map_state = st_folium(
        fmap,
        key=map_key,
        use_container_width=True,
        height=560,
        returned_objects=[
            "last_active_drawing",
            "last_object_clicked_tooltip",
            "last_object_clicked_popup",
        ],
    )
    return _extract_edge_selection(map_state, edge_lookup)


def render_interactive_network_map(net_path: str):
    """
    Render an interactive Plotly map from a SUMO .net.xml.
    Uses lon/lat when geo projection is available; otherwise falls back to XY space.
    """
    try:
        from sumolib.net import readNet
    except Exception as e:
        raise RuntimeError("sumolib is required to render the interactive map.") from e

    net = readNet(net_path)
    edge_mean_speeds = _parse_edge_mean_speeds(
        os.path.join(os.path.dirname(net_path), "edgedata.xml")
    )
    use_geo = hasattr(net, "hasGeoProj") and net.hasGeoProj()
    traces: dict[str, dict[str, list]] = {}
    center_x = []
    center_y = []

    for edge in net.getEdges():
        if edge.isSpecial() or edge.getFunction() == "internal":
            continue

        shape = edge.getShape()
        if not shape:
            continue

        mean_speed = edge_mean_speeds.get(edge.getID())
        color = _speed_color(mean_speed)
        trace = traces.setdefault(color, {"x": [], "y": [], "hover": []})

        speed_text = (
            f"mean speed: {mean_speed:.2f} m/s<br>"
            if mean_speed is not None
            else "mean speed: unavailable<br>"
        )
        label = (
            f"edge: {edge.getID()}<br>"
            f"name: {edge.getName() or '-'}<br>"
            f"{speed_text}"
        ) + (
            f"speed limit: {edge.getSpeed():.2f} m/s<br>"
            f"lanes: {edge.getLaneNumber()}"
        )

        for x, y in shape:
            if use_geo:
                lon, lat = net.convertXY2LonLat(x, y)
                trace["x"].append(lon)
                trace["y"].append(lat)
                center_x.append(lon)
                center_y.append(lat)
            else:
                trace["x"].append(x)
                trace["y"].append(y)
                center_x.append(x)
                center_y.append(y)
            trace["hover"].append(label)

        trace["x"].append(None)
        trace["y"].append(None)
        trace["hover"].append(None)

    if not center_x or not center_y:
        raise RuntimeError("No plottable edges found in the network.")

    if use_geo:
        fig = go.Figure()
        for color, trace in traces.items():
            fig.add_trace(
                go.Scattermapbox(
                    lon=trace["x"],
                    lat=trace["y"],
                    mode="lines",
                    line={"width": 3.5, "color": color},
                    hovertext=trace["hover"],
                    hoverinfo="text",
                    showlegend=False,
                )
            )
        fig.update_layout(
            mapbox={
                "style": "open-street-map",
                "center": {"lon": sum(center_x) / len(center_x), "lat": sum(center_y) / len(center_y)},
                "zoom": 13,
            },
            margin={"l": 0, "r": 0, "t": 0, "b": 0},
            height=520,
        )
    else:
        fig = go.Figure()
        for color, trace in traces.items():
            fig.add_trace(
                go.Scattergl(
                    x=trace["x"],
                    y=trace["y"],
                    mode="lines",
                    line={"width": 2.5, "color": color},
                    hovertext=trace["hover"],
                    hoverinfo="text",
                    showlegend=False,
                )
            )
        fig.update_layout(
            margin={"l": 0, "r": 0, "t": 0, "b": 0},
            height=520,
            xaxis={"visible": False},
            yaxis={"visible": False, "scaleanchor": "x", "scaleratio": 1},
            plot_bgcolor="#0f172a",
            paper_bgcolor="#0f172a",
        )

    fig.add_annotation(
        x=0.01,
        y=0.02,
        xref="paper",
        yref="paper",
        text="Speed legend: red < 4, orange < 8, yellow < 12, lime < 16, green >= 16 m/s, gray = unavailable",
        showarrow=False,
        align="left",
        font={"size": 11, "color": "#e5e7eb"},
        bgcolor="rgba(15,23,42,0.85)",
    )

    return fig


def _resolve_preview_net_path(state) -> str | None:
    cfg_path = "./runs/session_chat/sim.sumocfg"
    net_path = _net_from_cfg(cfg_path) if cfg_path else None
    if not net_path or not os.path.exists(net_path):
        return None

    current_selection = st.session_state.get("selected_edge")
    if (
        isinstance(current_selection, dict)
        and current_selection.get("net_path") != os.path.abspath(net_path)
    ):
        st.session_state.selected_edge = None

    return net_path


def _render_selected_edge_caption() -> None:
    selected_edge = st.session_state.get("selected_edge")
    if selected_edge:
        edge_id = selected_edge.get("edge_id")
        st.caption(
            "You can now submit requests based on the currently selected road. "
            f"The system will automatically use edge `{edge_id}`. Example: "
            "`At 300 seconds into the simulation, make the leading vehicle suddenly slow down to an almost complete stop for 20 seconds.`"
        )
    else:
        st.caption("Tip: Click a road first to select the target edge, then submit a traffic-event instruction.")


def _render_clickable_preview(net_path: str) -> None:
    st.markdown("**Interactive network map:**")
    selected = render_clickable_network_map(
        net_path,
        map_key=f"clickable-net-{os.path.abspath(net_path)}",
    )
    if selected:
        st.session_state.selected_edge = selected

    st.markdown(_format_edge_selection(st.session_state.get("selected_edge")))
    _render_selected_edge_caption()


def _render_plotly_preview(net_path: str, clickable_error: Exception) -> None:
    fig = render_interactive_network_map(net_path)
    st.plotly_chart(fig, use_container_width=True)
    st.caption(
        "Clickable edge selection is not available in the current environment, so the UI has fallen back to Plotly view mode. "
        f"Reason: {clickable_error}"
    )


def render_network_preview_panel() -> None:
    state = st.session_state.get("agent_state")
    if not state:
        return

    try:
        net_path = _resolve_preview_net_path(state)
        if not net_path:
            return

        st.markdown("### Network Preview")
        try:
            _render_clickable_preview(net_path)
        except Exception as clickable_error:
            try:
                _render_plotly_preview(net_path, clickable_error)
            except Exception as map_error:
                st.warning(f"Failed to render interactive map: {map_error}")
    except Exception as e:
        st.warning(f"Failed to render network preview: {e}")

def render_state_panel(state):
    import streamlit as st

    st.markdown("### System State")

    last_action = None
    if state.history:
        last_action = state.history[-1].action

    kpi_dict = None
    if state.last_kpi:
        kpi_dict = state.last_kpi.to_dict()

    st.markdown(f"""
        **Goal:** {state.goal}

        **Step:** {len(state.history)}

        **Last Action:** {last_action}

        **Artifacts**
        - net: {state.artifacts.net}
        - routes: {state.artifacts.routes}
        - cfg: {state.artifacts.cfg}
        """)

    if kpi_dict:
        st.markdown("**KPI**")
        st.json(kpi_dict)


def save_current_simulation_snapshot() -> None:
    try:
        if not WORKSPACE.exists() or not any(WORKSPACE.iterdir()):
            st.warning("There are no simulation artifacts to save yet.")
            return

        SAVED_SIMULATIONS_DIR.mkdir(parents=True, exist_ok=True)
        snapshot_name = time.strftime("simulation_%Y%m%d_%H%M%S")
        snapshot_dir = SAVED_SIMULATIONS_DIR / snapshot_name
        shutil.copytree(WORKSPACE, snapshot_dir)
        st.toast(f"Saved current simulation to `{snapshot_dir}`")
    except Exception as e:
        logging.exception("Failed to save simulation snapshot: %s", e)
        st.error(f"Failed to save the current simulation: {e}")

# ------------------------------------------ Streamlit page ---------------------------------------
st.set_page_config(page_title="ChatSUMO Agent", layout="wide")

# custom CSS for modern look
st.markdown("""
<style>
/* background and font */
body {background-color: #0E1117; color: #E5E7EB; font-family: "Inter", sans-serif;}
/* chat bubbles */
.stChatMessage[data-testid="chat-message-user"] {
    background-color: #1e293b; border-radius: 16px; padding: 10px 16px;
    border-left: 4px solid #3b82f6; margin-bottom: 8px;
}
.stChatMessage[data-testid="chat-message-assistant"] {
    background-color: #111827; border-radius: 16px; padding: 10px 16px;
    border-left: 4px solid #10b981; margin-bottom: 8px;
}
/* markdown tweaks */
code, pre { font-size: 13px; background-color: #1e293b; padding: 2px 4px; border-radius: 4px; }
h1, h2, h3 { color: #60a5fa; }
hr {border: 0; height: 1px; background: #374151; margin: 0.5em 0;}
/* buttons */
button[kind="primary"] {background-color:#2563eb;}
button:hover {opacity:0.9;}
</style>
""", unsafe_allow_html=True)

# title bar
st.markdown("<h1 style='text-align:center; color:#60a5fa;'>ChatSUMO Agent</h1>", unsafe_allow_html=True)
st.caption("Conversational SUMO Simulation • Generate • Run • Analyze")
st.markdown("---")

# 刷新/重启后把上一次 T5 运行从 result.json 捞回来（session_state 会丢，盘上不会）
# 先备好默认指标结构，T5 的 patch 只覆盖它认识的几项，co2 等其余键必须留着
if "dashboard_metrics" not in st.session_state:
    st.session_state.dashboard_metrics = _default_dashboard_metrics()
ui_workbench.restore_last_run()

c1,c2,c3,c4 = st.columns(4)
mean_speed_slot = c1.empty()
travel_time_slot = c2.empty()
co2_slot = c3.empty()
completed_trips_slot = c4.empty()
render_top_metrics(mean_speed_slot, travel_time_slot, co2_slot, completed_trips_slot)
status_slot = st.empty()
render_loading_status(status_slot, "Idle", "Submit a prompt to build, run, and analyze a scenario.", 0.0)

# T3 的实时图层（iframe）+ 启动/暂停/继续
ui_workbench.render_live_map_panel()

# T5 直跑的结果面板：与顶部指标卡、导出区共用 runs/session_chat/result.json
ui_workbench.render_t5_result_panel()

# 多轮实验面板：读 runs/series_*/series.json（曲线、逐点表、规则结论）
ui_workbench.render_series_panel()

# Replay chat history
if "history" not in st.session_state:
    st.session_state.history = []
if "last_run_failed" not in st.session_state:
    st.session_state.last_run_failed = False
if "last_run_error" not in st.session_state:
    st.session_state.last_run_error = None
if "compare_baseline" not in st.session_state:
    st.session_state.compare_baseline = _default_scenario_snapshot()
if "latest_scenario" not in st.session_state:
    st.session_state.latest_scenario = _default_scenario_snapshot()
if "selected_edge" not in st.session_state:
    st.session_state.selected_edge = None
if "sumo_home_input" not in st.session_state:
    st.session_state.sumo_home_input = os.environ.get("SUMO_HOME", "")

for role, content in st.session_state.history:
    with st.chat_message(role):
        st.markdown(_sanitize_md(content))

with st.sidebar:
    ui_workbench.render_workbench_sidebar()

    st.markdown("### SUMO Setup")
    st.text_input(
        "SUMO path / SUMO_HOME",
        key="sumo_home_input",
        placeholder="/usr/share/sumo",
        help=(
            "Enter your SUMO installation root, or paste a path inside it such as "
            "`.../sumo`, `.../sumo/bin`, or `.../sumo/bin/sumo`."
        ),
    )
    _, active_sumo_home, sumo_error = _build_sumo_environment()
    if sumo_error:
        st.error(sumo_error)
    elif active_sumo_home:
        st.success(f"Using SUMO from `{active_sumo_home}`")
    else:
        st.caption("No custom SUMO path set. ChatSUMO will use your system PATH and current environment.")

    st.markdown("### Artifacts")

    # Added state panel
    if "agent_state" in st.session_state:
        render_state_panel(st.session_state.agent_state)

    if st.button("Refresh Artifacts", use_container_width=True):
        st.rerun()

    if st.button("Save Current Simulation", use_container_width=True):
        save_current_simulation_snapshot()

    st.markdown("### Compare")
    baseline_disabled = st.session_state.get("latest_scenario") is None
    if st.button("Set Current as Baseline", use_container_width=True, disabled=baseline_disabled):
        st.session_state["compare_baseline"] = dict(st.session_state["latest_scenario"])
        st.toast("Saved current scenario as baseline.")

    if st.button("Clear Compare", use_container_width=True):
        st.session_state["compare_baseline"] = None
        st.toast("Scenario comparison cleared.")

prompt = st.chat_input("Talk to the agent (e.g., 'Generate a network...')")
if not prompt:
    # 工作台点了「用这些设置运行」，这里消费掉拼好的指令
    prompt = st.session_state.pop("pending_prompt", None)
    if prompt:
        # T4: 固定"本次运行"的条件快照——之后用户即使改动侧边栏，
        # 也不会影响本次运行在对比区里的条件记录。
        st.session_state["active_run_settings"] = st.session_state.get("workbench_settings")
if prompt:
    # Show the user message
    st.session_state.history.append(("user", prompt))
    with st.chat_message("user"):
        st.markdown(prompt)

    if not st.session_state.get("_workspace_reset"):
        _reset_run_workspace("./runs/session_chat")
        st.session_state["_workspace_reset"] = True
    
    # Execute one full turn
    asyncio.run(chat_turn(prompt, status_slot))

    # 这次对话有没有产出统一出口：有就直接报数（面板/地图都读它）；
    # 没有就明确说"面板还是上一次的"，绝不让旧结果冒充这次的结果。
    _export = st.session_state.pop("chat_export", None)
    _unified = os.path.join("runs", "session_chat", "result.json")
    _notice = None
    if not st.session_state.get("last_run_failed", False):
        if _export and _export.get("ok"):
            _m = _export.get("metrics") or {}
            _speed = _m.get("speed")
            _demand = _m.get("vph")
            _duration = _m.get("duration")
            _source = _m.get("demand_source")
            _head = (
                f"本次对话已真跑 SUMO 并写入统一出口 runs/session_chat/result.json："
                f"平均速度 {_speed:.3f} m/s，完成 {_m.get('completed')} 辆"
                if _speed is not None
                else "本次对话已真跑 SUMO 并写入统一出口 runs/session_chat/result.json"
            )
            _cond = []
            if _demand is not None:
                _cond.append(f"{float(_demand):g} veh/h")
            if _duration is not None:
                _cond.append(f"{float(_duration):g} 秒")
            if _cond:
                _head += f"（条件：{' × '.join(_cond)}"
                _head += f"，来源：{_source}）" if _source else "）"
            if _export.get("map_ok"):
                _head += "。地图已切到本次运行，车与指标同源。"
            else:
                _head += f"。地图未更新（{_export.get('map_msg')}）。"
            if _export.get("demand_warning"):
                _head += f"\n\n注意：{_export['demand_warning']}"
            _notice = ("success", _head)
        elif _export and _export.get("reason") == "error":
            _notice = ("warning", _export.get("message") or "统一出口写入失败")
        else:
            # 这次只对话/只分析，没有新的仿真产物
            _notice = (
                "info",
                "这次对话没有运行仿真（或运行未完成），因此没有新的统一出口。"
                "指标面板与地图仍显示上一次的结果。",
            )
    elif os.path.exists(_unified):
        _notice = ("info", "本次对话中断，未更新统一出口；指标面板与地图仍是上一次的结果。")

    if _notice:
        _level, _text = _notice
        getattr(st, _level)(_text)
        # 带结果的一轮写进对话记录并重跑一次：T5 结果面板与顶部卡在页面更早的位置，
        # 只有重跑才能让它们立刻显示本次产物（否则要等用户下一次操作）。
        if _export and _export.get("ok"):
            st.session_state.history.append(("assistant", _text))
            st.rerun()
    render_top_metrics(
        mean_speed_slot,
        travel_time_slot,
        co2_slot,
        completed_trips_slot,
    )
    _render_scenario_compare()

    with st.chat_message("assistant"):
        st.markdown("**What would you like to do next?**  \n"
                    "• Rerun with different demand  \n"
                    "• Modify speed limits  \n"
                    "• Analyze emissions  \n"
                    "• Show logs")

if not prompt:
    _render_scenario_compare()

if st.session_state.get("agent_state") and not st.session_state.get("last_run_failed", False):
    render_network_preview_panel()

# 侧边栏里的 T5 直跑会改写 dashboard_metrics，而顶部指标卡在侧边栏之前渲染，
# 这里补一次刷新，保证顶部卡与「本次运行结果」面板显示同一个数。
render_top_metrics(mean_speed_slot, travel_time_slot, co2_slot, completed_trips_slot)
