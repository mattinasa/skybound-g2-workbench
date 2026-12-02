"""T4 工作台控件：场景选择 / 需求参数 / 策略 / 校验拦截 / 运行 / 结果导出。

职责边界（重要）：
    本模块只做三件事——收集参数、拼装指令或直接调用 T5 执行层、展示与导出。
    仿真本身走两条明确的路径之一：
      · T5 直跑：ui_workbench -> t5.service -> SUMO -> result.json（不消耗 LLM）
      · 对话 Agent：ui_workbench 拼指令 -> app_chat 的 chat_turn -> MCP -> SUMO
    两条路径写同一个产物目录 runs/session_chat，读同一份 result.json，
    所以顶部指标卡 / 主区结果面板 / 导出区永远只有一个数。

挂载方式：
    app_chat.py 的 sidebar 中调用 render_workbench_sidebar()，
    主区调用 render_t5_result_panel()，
    并在 chat_input 处消费 st.session_state["pending_prompt"]。

数据来源（全部是仓库里已有的文件，不新增格式）：
    scenes/index.json            -> 场景清单
    scenes/<id>/scene.json       -> param_ranges / tls.strategies / 文件路径
    scenes/<id>/net.net.xml      -> 可选起终点边（from/to 下拉）
"""

from __future__ import annotations

import csv
import io
import json
import os
import subprocess
import sys
import time
import traceback
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote
from xml.etree import ElementTree as ET

import requests
import streamlit as st
from streamlit.components.v1 import iframe

PROJECT_ROOT = Path(__file__).resolve().parent
SCENES_DIR = PROJECT_ROOT / "scenes"
INDEX_PATH = SCENES_DIR / "index.json"
RUN_DIR = PROJECT_ROOT / "runs" / "session_chat"

# t5 执行层：只有这一条路径可以真正启动 SUMO 并产出验收指标
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
try:
    from t5 import service as t5_service
except Exception as _t5_exc:  # pragma: no cover - 环境缺 t5 时降级为纯对话链路
    t5_service = None
    _T5_IMPORT_ERROR = str(_t5_exc)
else:
    _T5_IMPORT_ERROR = ""

# Agent 决策轨迹（只有对话链路会写；T5 直跑没有，面板自动隐藏）
try:
    from agent import trace as agent_trace
except Exception:  # pragma: no cover - 轨迹模块缺失不该拖垮工作台
    agent_trace = None

# T4 标准文件导入：把外部 net/rou/csv 翻译成能被 T5 直接跑的 scene.json
try:
    import scene_import
except Exception as _import_exc:  # pragma: no cover
    scene_import = None
    _IMPORT_MODULE_ERROR = str(_import_exc)
else:
    _IMPORT_MODULE_ERROR = ""


# T3 的两个服务（可用环境变量覆盖，便于换端口/换机器）
LIVE_BASE = os.environ.get("T3_LIVE_BASE", "http://127.0.0.1:8765")
MAP_URL = os.environ.get("T3_MAP_URL", "http://127.0.0.1:5180")
#: 双地图并排：右侧（对照策略）回放服务的 API 基址，左侧复用 LIVE_BASE（8765）
COMPARE_API_SECOND = os.environ.get("T3_COMPARE_API", "http://127.0.0.1:8766")

# check_scene.py 由一组随场景包下发，位置不固定，按顺序找
CHECK_SCENE_CANDIDATES = [
    PROJECT_ROOT / "check_scene.py",
    PROJECT_ROOT / "tools" / "check_scene.py",
    PROJECT_ROOT / "_incoming" / "scene_pack_1104" / "SkyBound_Scene" / "check_scene.py",
]

_EDGE_CACHE: dict[str, list[str]] = {}


# --------------------------------------------------------------------------
# 场景元数据读取
# --------------------------------------------------------------------------
def load_scene_index() -> list[dict[str, Any]]:
    """读取 scenes/index.json 里的场景清单；文件缺失时返回空列表。"""
    if not INDEX_PATH.exists():
        return []
    try:
        data = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []
    scenes = data.get("scenes") or []
    return [s for s in scenes if isinstance(s, dict) and s.get("id")]


def load_scene_meta(scene_id: str) -> dict[str, Any]:
    """读取 scenes/<id>/scene.json；读不到就退回 index.json 里的那条记录。"""
    path = SCENES_DIR / scene_id / "scene.json"
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            pass
    for entry in load_scene_index():
        if entry.get("id") == scene_id:
            return entry
    return {}


def _scene_file(scene: dict[str, Any], key: str) -> Path | None:
    """把 scene.json 里的相对路径解析成绝对路径（相对项目根目录）。"""
    raw = scene.get(key)
    if not raw:
        return None
    p = Path(raw)
    return p if p.is_absolute() else PROJECT_ROOT / p


def read_net_edges(net_path: Path | None) -> list[str]:
    """从 net.net.xml 提取可通行边 id（排除内部边 ':' 开头）。"""
    if net_path is None or not net_path.exists():
        return []
    key = f"{net_path}:{net_path.stat().st_mtime}"
    if key in _EDGE_CACHE:
        return _EDGE_CACHE[key]
    edges: list[str] = []
    try:
        for _, el in ET.iterparse(str(net_path), events=("end",)):
            if el.tag == "edge":
                eid = el.get("id", "")
                if eid and not eid.startswith(":"):
                    edges.append(eid)
            el.clear()
    except ET.ParseError:
        return []
    _EDGE_CACHE[key] = edges
    return edges


# --------------------------------------------------------------------------
# 校验拦截（先本地静态检查，再复用一组的 check_scene.py）
# --------------------------------------------------------------------------
def validate_scene(scene: dict[str, Any], params: dict[str, Any],
                   engine: str = "agent") -> list[tuple[str, str]]:
    """返回 [(level, message)]，level 取 'error' / 'warn' / 'ok'。

    engine="t5" 时只校验 T5 真正会用到的东西：路网文件、参数范围、进出口边。
    T5 自己生成 trips / routes / cfg，所以场景里那三个文件是否齐全不影响它，
    用同一套校验会把能跑的场景误判成"缺车流文件"。
    """
    issues: list[tuple[str, str]] = []

    net = _scene_file(scene, "net")
    routes = _scene_file(scene, "routes")
    cfg = _scene_file(scene, "cfg")

    if net is None:
        issues.append(("error", "scene.json 里没有 net 字段，无法确定路网文件。"))
    elif not net.exists():
        issues.append(("error", f"路网文件不存在：{net.name}"))
    else:
        issues.append(("ok", f"路网存在：{net.name}"))

    if engine == "t5":
        # T5 的需求完全由 scene.json 的进出口边决定，缺了就无法配对
        entries = scene.get("entry_edges") or []
        exits = scene.get("exit_edges") or []
        if not entries or not exits:
            issues.append(("error", "场景缺少入口/出口边，无法生成需求。"))
        elif len(entries) != len(exits):
            issues.append(
                ("warn", f"进口 {len(entries)} 个、出口 {len(exits)} 个，按对向直行配对。")
            )
        else:
            issues.append(("ok", f"进出口各 {len(entries)} 条，可自动配对成 OD。"))
    else:
        if cfg is not None:
            if not cfg.exists():
                issues.append(("error", f"配置文件不存在：{cfg.name}"))
            else:
                ref = _cfg_net_reference(cfg)
                if ref and net is not None and Path(ref).name != net.name:
                    issues.append(
                        ("warn", f"{cfg.name} 引用的路网是 {ref}，与场景登记的 {net.name} 不一致。")
                    )

        if routes is not None and not routes.exists():
            issues.append(("error", f"车流文件不存在：{routes.name}"))

        # 车流起终点是否真实存在于路网
        edge_ids = set(read_net_edges(net))
        if routes is not None and routes.exists() and edge_ids:
            missing = _unknown_flow_edges(routes, edge_ids)
            if missing:
                for edge in sorted(missing)[:5]:
                    issues.append(("error", f"车流里用到了路网中不存在的边 id：{edge}"))
            else:
                issues.append(("ok", "车流起终点在路网中均存在。"))

    # 参数范围（直接对 param_ranges 校验）
    ranges = scene.get("param_ranges") or {}
    for key, spec in ranges.items():
        if key not in params or not isinstance(spec, dict):
            continue
        value = params[key]
        lo, hi = spec.get("min"), spec.get("max")
        unit = spec.get("unit", "")
        if lo is not None and value < lo:
            issues.append(("error", f"{key}={value} 小于下限 {lo} {unit}".strip()))
        elif hi is not None and value > hi:
            issues.append(("error", f"{key}={value} 超过上限 {hi} {unit}".strip()))
    if params.get("vph") is not None and params["vph"] <= 0:
        issues.append(("error", "流量必须为正数。"))

    return issues


def _cfg_net_reference(cfg_path: Path) -> str | None:
    try:
        root = ET.parse(str(cfg_path)).getroot()
        for tag in ("net-file", "net_file"):
            el = root.find(f".//{tag}")
            if el is not None and el.get("value"):
                return el.get("value")
    except (ET.ParseError, OSError):
        return None
    return None


def _unknown_flow_edges(routes_path: Path, edge_ids: set[str]) -> set[str]:
    missing: set[str] = set()
    try:
        for _, el in ET.iterparse(str(routes_path), events=("end",)):
            if el.tag in {"flow", "trip", "vehicle"}:
                for attr in ("from", "to"):
                    edge = el.get(attr)
                    if edge and edge not in edge_ids:
                        missing.add(edge)
            el.clear()
    except ET.ParseError:
        return missing
    return missing


def find_check_scene() -> Path | None:
    for candidate in CHECK_SCENE_CANDIDATES:
        if candidate.exists():
            return candidate
    return None


# 一组的脚本把文件名写死成 single.*，其它命名的场景跑它只会得到"缺失核心文件"的假报错
CHECKER_EXPECTED_FILES = ("single.sumocfg", "single.net.xml", "single.rou.xml")


def checker_supports_scene(scene_dir: Path) -> bool:
    """该场景目录是否符合一组校验脚本的文件命名约定。"""
    return all((scene_dir / name).exists() for name in CHECKER_EXPECTED_FILES)


def run_check_scene(checker: Path, cwd: Path | None = None,
                    target: Path | str | None = None) -> tuple[int, str]:
    """调用一组的校验脚本，返回 (returncode, 合并后的输出)。

    一组的脚本按"检查当前目录的核心文件"设计，所以 cwd 必须传场景目录
    （scenes/<id>），否则脚本在 tools/ 里找不到 sumocfg/net/rou。
    target 是可选的单文件校验对象（脚本的 argv[1]），传相对路径时会基于 cwd 解析。
    退出码 0 = 通过，非 0 = 未通过（2026-11-05 起脚本失败会返回 1）。
    """
    argv = [sys.executable, str(checker)]
    if target is not None:
        argv.append(str(target))
    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd or checker.parent),
            capture_output=True,
            text=True,
            # 一组的脚本输出 ❌，管道默认是 ANSI 代码页会把它冲崩；两边统一 UTF-8
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return 1, f"调用 check_scene.py 失败：{exc}"
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


# --------------------------------------------------------------------------
# 指令拼装
# --------------------------------------------------------------------------
def build_instruction(scene_id: str, scene: dict[str, Any], params: dict[str, Any],
                      strategy: str | None, from_edge: str | None, to_edge: str | None) -> str:
    """把表单内容压成一句给 agent 的英文指令（planner 是英文提示词）。"""
    parts = [f"Use the existing scenario '{scene_id}' from the scenes folder."]

    files = []
    for key, label in (("net", "net"), ("routes", "routes"), ("cfg", "cfg")):
        p = _scene_file(scene, key)
        if p is not None:
            files.append(f"{label}={p.as_posix()}")
    if files:
        parts.append("Files: " + ", ".join(files) + ".")

    demand = []
    if params.get("vph") is not None:
        demand.append(f"vehsPerHour={params['vph']}")
    if params.get("flows") is not None:
        demand.append(f"flows={params['flows']}")
    if from_edge:
        demand.append(f"from={from_edge}")
    if to_edge:
        demand.append(f"to={to_edge}")
    if demand:
        parts.append("Demand: " + ", ".join(demand) + ".")

    run_bits = []
    if params.get("duration_s") is not None:
        run_bits.append(f"duration={params['duration_s']}s")
    if params.get("seed") is not None:
        run_bits.append(f"seed={params['seed']}")
    if run_bits:
        parts.append("Run settings: " + ", ".join(run_bits) + " (keep them fixed for reproducibility).")

    if strategy:
        parts.append(f"Signal control strategy: {strategy}. Apply it before running.")

    parts.append("Then run the simulation and analyze the results.")
    return " ".join(parts)


def current_settings(scene_id: str, params: dict[str, Any], strategy: str | None) -> dict[str, Any]:
    """落盘用的配置快照（验收要求『保存各自配置』）。"""
    return {
        "scene": scene_id,
        "params": params,
        "strategy": strategy,
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


# --------------------------------------------------------------------------
# T5 直跑：工作台直接产出 result.json（不经过 LLM）
# --------------------------------------------------------------------------
def t5_available() -> tuple[bool, str]:
    """T5 执行层是否可用（缺依赖时不要静默失败）。"""
    if t5_service is None:
        return False, f"直接运行不可用：{_T5_IMPORT_ERROR}"
    return True, ""


def t5_demand(params: dict[str, Any]) -> tuple[float | None, str]:
    """把表单里的需求换算成 T5 要的 vph。

    T5 以"全网总流量 veh/h"为单位；用户如果用"车辆总数"口径，
    这里按 总数 / 时长 * 3600 折算，并回显一句说明，避免两边单位不一致。
    """
    if params.get("vph") is not None:
        return float(params["vph"]), ""
    flows = params.get("flows")
    duration = params.get("duration_s")
    if flows is not None and duration:
        vph = float(flows) / float(duration) * 3600
        return vph, f"车辆总数 {int(flows)} 辆 / {int(duration)} s → 折算 {vph:.0f} veh/h"
    return None, ""


def _t5_settings(scene_id: str, params: dict[str, Any], strategy: str | None,
                 vph: float | None, engine: str = "t5") -> dict[str, Any]:
    """本次运行的完整条件快照（写入 latest_scenario，供对比区判"同条件"）。"""
    merged = dict(params)
    if vph is not None:
        merged["vph"] = round(vph, 1)
        merged.pop("flows", None)
    return {
        "scene": scene_id,
        "params": merged,
        "strategy": strategy,
        "engine": engine,
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def _snapshot_from_result(result: dict[str, Any], settings: dict[str, Any]) -> dict[str, Any] | None:
    """构造与 app_chat._build_scenario_snapshot 同构的快照，让对比区可用。"""
    metrics = st.session_state.get("dashboard_metrics") or {}
    if not any((v or {}).get("raw") is not None for v in metrics.values()):
        return None
    scene_id = (result.get("meta") or {}).get("scene_id")
    return {
        "label": f"直接运行 · {scene_id}" if scene_id else "直接运行",
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "metrics": metrics,
        "settings": {
            "scene": settings.get("scene"),
            "strategy": settings.get("strategy"),
            "params": dict(settings.get("params") or {}),
        },
    }


def execute_t5_run(scene_id: str, scene: dict[str, Any], params: dict[str, Any],
                   strategy: str | None, compare: bool = False) -> None:
    """点按钮后的实际动作：校验 → 跑 SUMO → 写 session_state → rerun。

    失败只写 st.session_state["t5_error"]，不抛异常——Streamlit 里抛异常会
    变成红色堆栈页，组员看不懂，也不知道哪一步错了。
    """
    ok, reason = t5_available()
    if not ok:
        st.session_state["t5_error"] = reason
        st.rerun()
        return

    errors = [m for level, m in validate_scene(scene, params, engine="t5") if level == "error"]
    if errors:
        st.session_state["t5_error"] = "校验未通过，已拦截运行：\n" + "\n".join(f"- {m}" for m in errors)
        st.rerun()
        return

    vph, note = t5_demand(params)
    duration = params.get("duration_s")
    seed = params.get("seed")
    label = "双策略对比" if compare else (f"策略 {strategy}" if strategy else "默认信号")

    with st.spinner(f"正在运行 SUMO（{label}）…"):
        try:
            if compare:
                # 对比产物落 runs/compare（独立目录，单跑清不到）；
                # 基准策略镜像到直播目录，地图与主面板照常读得到
                data = t5_service.run_compare(
                    scene_id, vph=vph, duration=duration, seed=seed, mirror_to=RUN_DIR
                )
                result = data["_baseline_result"]
            else:
                result = t5_service.run_once(
                    scene_id, vph=vph, duration=duration, seed=seed, strategy=strategy
                )
                data = None
        except Exception as exc:  # noqa: BLE001 - 统一转成面板上的中文提示
            st.session_state["t5_error"] = f"运行失败：{exc}"
            st.session_state["t5_result"] = None
            st.session_state["t5_comparison"] = None
            st.rerun()
            return

    settings = _t5_settings(scene_id, params, strategy, vph)
    _publish_t5_result(result, data, settings, note)
    st.rerun()


def execute_series_run(scene_id: str, params: dict[str, Any], strategy: str | None) -> None:
    """多轮流量扫描：侧边栏点按钮后逐点跑 T5 并汇总 series.json。

    失败只写 st.session_state["series_error"]，不抛异常；跑完 rerun 后
    主区多轮实验面板按时间倒序自动选中最新系列。
    """
    from agent.experiment_series import normalize_spec, run_series
    from t5.series_view import parse_vph_input

    raw = st.session_state.get("wb_series_vph_list", "")
    values = parse_vph_input(raw)
    if not values:
        st.session_state["series_error"] = ("流量点请给至少两个不同的数值（空格分隔），"
                                            "例如 `300 600 900`；只扫一个点构不成趋势。")
        st.rerun()
        return
    spec = normalize_spec(
        {
            "scene_id": scene_id,
            "vph_list": values,
            "strategy": strategy or None,
            "seed": params.get("seed"),
            "duration_s": params.get("duration_s"),
        },
        "",
    )
    try:
        with st.spinner(f"正在逐点运行 SUMO（{len(spec['values'])} 个流量点）…"):
            doc = run_series(spec)
    except Exception as exc:  # noqa: BLE001 - 统一转成面板上的中文提示
        st.session_state["series_error"] = f"多轮实验失败：{exc}"
        st.rerun()
        return
    st.session_state["series_error"] = None
    st.session_state["series_doc"] = doc
    st.rerun()


def _publish_t5_result(result: dict[str, Any], comparison: dict[str, Any] | None,
                       settings: dict[str, Any], note: str) -> None:
    """把一次运行的结果写进 session_state（主区、顶部指标、导出区都读这里）。"""
    st.session_state["t5_result"] = result
    st.session_state["t5_comparison"] = comparison
    st.session_state["t5_note"] = note
    st.session_state["t5_error"] = None
    st.session_state["workbench_settings"] = settings
    st.session_state["active_run_settings"] = settings

    merged = dict(st.session_state.get("dashboard_metrics") or {})
    merged.update(t5_service.dashboard_patch(result, merged))
    st.session_state["dashboard_metrics"] = merged
    st.session_state["latest_scenario"] = _snapshot_from_result(result, settings)


def _scene_run_params(scene_id: str, scene: dict[str, Any]) -> dict[str, Any]:
    """切场景时用的需求条件：优先用侧边栏里该场景已填过的值，否则用 scene.json 默认。

    用默认值直接覆盖会让验收现场很困惑——用户明明把流量调成 600，
    点「切到该场景」却按 2424 跑了一次。
    """
    defaults = scene.get("default_params") or {}
    routes = defaults.get("routes") or {}
    run = defaults.get("run") or {}
    mode = str(routes.get("mode") or "vph")
    params: dict[str, Any] = {
        "mode": mode,
        "seed": routes.get("seed", 42),
        "duration_s": run.get("duration_s", 600),
    }
    if mode == "flows":
        params["flows"] = routes.get("flows")
    else:
        params["vph"] = routes.get("vph")
    for name in ("vph", "flows", "duration_s", "seed"):
        key = f"wb_{name}_{scene_id}"
        if key in st.session_state and st.session_state[key] is not None:
            params[name] = st.session_state[key]
    # 两种需求口径只能留一个，否则 t5_demand 会优先用 vph、把用户选的 flows 丢掉
    active_mode = str(st.session_state.get(f"wb_mode_{scene_id}") or mode)
    params["mode"] = active_mode
    if active_mode == "vph":
        params.pop("flows", None)
    else:
        params.pop("vph", None)
    return params


def _result_scene_id() -> str | None:
    """runs/session_chat 里那份 result.json 属于哪个场景（读盘，不依赖 session）。"""
    data = _load_last_result()
    if not data:
        return None
    return (data.get("meta") or {}).get("scene_id")


def _load_last_result() -> dict[str, Any] | None:
    path = RUN_DIR / "result.json"
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def restore_last_run() -> None:
    """刷新/重启页面后把上一次 T5 运行捞回来。

    session_state 一刷新就没了，但 result.json 还在盘上——
    不恢复的话 F5 一下顶部指标和结果面板全空，验收现场很容易被当成"跑挂了"。
    """
    if st.session_state.get("t5_result"):
        return
    ok, _ = t5_available()
    if not ok:
        return
    result = _load_last_result()
    if not result:
        return
    meta = result.get("meta") or {}
    params = dict(meta.get("params") or {})
    settings = _t5_settings(
        str(meta.get("scene_id") or "unknown"), params,
        params.get("strategy"), params.get("vph"),
    )
    merged = dict(st.session_state.get("dashboard_metrics") or {})
    merged.update(t5_service.dashboard_patch(result, merged))
    st.session_state["dashboard_metrics"] = merged
    st.session_state["t5_result"] = result
    st.session_state["workbench_settings"] = settings
    st.session_state["active_run_settings"] = settings
    st.session_state["latest_scenario"] = _snapshot_from_result(result, settings)


def apply_scene_to_replay(scene_id: str) -> tuple[bool, str]:
    """页面上的「切场景」：必要时先跑一次该场景，再把回放切到这份产物。

    只换目录不重跑是不行的：runs/session_chat 里存的是**上一次**运行，
    切到别的场景后那里还是旧场景的 fcd，硬切回去画面就和指标对不上了。
    """
    ok, reason = t5_available()
    if not ok:
        return False, reason

    scene = load_scene_meta(scene_id)
    reran = False
    if _result_scene_id() != scene_id:
        params = _scene_run_params(scene_id, scene)
        vph, note = t5_demand(params)
        tls = scene.get("tls") or {}
        strategy = None
        if tls.get("has_tls") and tls.get("strategies"):
            strategy = tls["strategies"][0].get("id")
        try:
            result = t5_service.run_once(
                scene_id, vph=vph, duration=params.get("duration_s"),
                seed=params.get("seed"), strategy=strategy,
            )
        except Exception as exc:  # noqa: BLE001
            return False, f"为 {scene_id} 跑仿真失败：{exc}"
        _publish_t5_result(result, None, _t5_settings(scene_id, params, strategy, vph), note)
        reran = True

    ok, msg = _live_reload(RUN_DIR)
    if not ok:
        return False, msg
    return True, ("已重跑并" if reran else "已") + msg


def _result_csv(result: dict[str, Any]) -> bytes:
    """单次结果拉成一行 CSV（utf-8-sig，Excel 双击不乱码）。"""
    try:
        from t5.export import COLUMNS, flatten
    except Exception:  # pragma: no cover - t5 缺失时不该挡下载
        return b""
    source = Path(result.get("_out_dir") or RUN_DIR) / "result.json"
    row = flatten(result, source)
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=COLUMNS, lineterminator="\n")
    writer.writeheader()
    writer.writerow(row)
    return buffer.getvalue().encode("utf-8-sig")


def _history_rows(runs_dir: Path | None = None) -> list[dict[str, Any]]:
    """扫描 runs/ 下所有 result.json，按结束时间倒序——多次运行的历史对比。"""
    try:
        from t5.export import collect, flatten
    except Exception:  # pragma: no cover - t5 缺失时不该挡导出区渲染
        return []
    root = Path(runs_dir or (PROJECT_ROOT / "runs"))
    if not root.is_dir():
        return []
    rows: list[dict[str, Any]] = []
    for path in collect([], root):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if not isinstance(data, dict) or "metrics" not in data:
            continue
        row = flatten(data, path)
        try:
            row["result_json"] = path.relative_to(PROJECT_ROOT).as_posix()
        except ValueError:
            row["result_json"] = str(path)
        rows.append(row)
    rows.sort(key=lambda r: str(r.get("finished_at") or ""), reverse=True)
    return rows


def _replay_label(row: dict[str, Any]) -> str:
    """下拉里的一行：时间 · 场景 · 策略 · 流量 · 时长 · 均速。

    只放能区分"这是哪一次运行"的信息；看不懂的字段宁可不写，也不印 None。
    """
    parts: list[str] = []
    stamp = str(row.get("finished_at") or "")
    if stamp:
        try:
            parts.append(datetime.fromisoformat(stamp).strftime("%m-%d %H:%M"))
        except ValueError:
            parts.append(stamp[:16])
    if row.get("scene"):
        parts.append(str(row["scene"]))
    if row.get("strategy"):
        parts.append(str(row["strategy"]))
    vph = row.get("vph")
    if isinstance(vph, (int, float)):
        parts.append(f"{vph:g} veh/h")
    duration = row.get("duration_s")
    if isinstance(duration, (int, float)):
        parts.append(f"{duration:g} s")
    speed = row.get("mean_speed_ms")
    if isinstance(speed, (int, float)):
        parts.append(f"{speed:.2f} m/s")
    return " · ".join(parts) or "（未命名运行）"


def replay_candidates(runs_dir: Path | None = None) -> list[dict[str, Any]]:
    """可回放的运行：目录里同时有 result.json 和 fcd.xml。

    两个都要——只有 result.json 没有轨迹，画面无从播起；只有 fcd 没有指标，
    面板上的数就和画面对不上。宁可这个运行不出现在下拉里，也不给一个半截的选项。
    """
    items: list[dict[str, Any]] = []
    seen: dict[str, int] = {}
    runs_root = Path(runs_dir) if runs_dir else (PROJECT_ROOT / "runs")
    for row in _history_rows(runs_dir):
        rel = str(row.get("result_json") or "")
        if not rel:
            continue
        path = Path(rel)
        if not path.is_absolute():
            path = PROJECT_ROOT / rel
        run_dir = path.parent
        if not (run_dir / "fcd.xml").is_file():
            continue
        # 下划线开头是测试/备份产物（_test_* / _demo_backup_*），不摆进下拉误导人
        try:
            first = run_dir.relative_to(runs_root).parts[0]
        except (ValueError, IndexError):
            first = ""
        if first.startswith("_"):
            continue
        label = _replay_label(row)
        count = seen.get(label, 0) + 1
        seen[label] = count
        items.append(
            {
                "run_dir": run_dir,
                "label": label if count == 1 else f"{label}（#{count}）",
                "finished_at": str(row.get("finished_at") or ""),
                "scene": row.get("scene"),
                "strategy": row.get("strategy"),
                "speed": row.get("mean_speed_ms"),
            }
        )
    return items


def _same_dir(left: Path | str, right: Path | str) -> bool:
    """Windows 路径大小写不敏感，比较前统一；空值一律判不等。"""
    if not left or not right:
        return False
    return os.path.normcase(str(Path(left))) == os.path.normcase(str(Path(right)))


def _history_csv(rows: list[dict[str, Any]]) -> bytes:
    """历史多行 CSV（列与 t5/export.py 完全一致，Excel 双击不乱码）。"""
    try:
        from t5.export import COLUMNS
    except Exception:  # pragma: no cover
        return b""
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=COLUMNS, lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({key: row.get(key) for key in COLUMNS})
    return buffer.getvalue().encode("utf-8-sig")


def _pct_text(value: Any) -> str:
    """变化百分比统一成字符串。

    表里"基准"是文字、其余是数字，混在一起会让 Streamlit 的 Arrow 序列化报
    "Expected bytes, got a 'float' object" 并且表格渲染不出来——
    所以这一列必须是同一种类型。
    """
    if value is None:
        return "—"
    if isinstance(value, str):
        return value
    try:
        return f"{float(value):+.2f}%"
    except (TypeError, ValueError):
        return "—"


def _comparison_rows(comparison: dict[str, Any]) -> list[dict[str, Any]]:
    """把 compare.json 的 rows 转成表格行（中文列名，带相对基准的差值）。"""
    rows = comparison.get("rows") or []
    if not rows:
        return []
    table: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        delta = row.get("delta_vs_first") or {}
        table.append(
            {
                "策略": str(row.get("strategy")),
                "平均速度 m/s": row.get("mean_speed_ms"),
                "速度变化": "基准" if index == 0 else _pct_text(delta.get("mean_speed_ms_pct")),
                "平均等待 s": row.get("avg_waiting_time_s"),
                "等待变化": "基准" if index == 0 else _pct_text(delta.get("avg_waiting_time_s_pct")),
                "平均行程 s": row.get("avg_travel_time_s"),
                "时间损失 s": row.get("avg_time_loss_s"),
                "完成车辆": row.get("vehicles_completed"),
                # 老产物没有排队字段时显示“—”，不要拿 0 冒充
                "平均排队 辆": row.get("avg_queue_veh"),
                "峰值排队 辆": row.get("max_queue_veh"),
            }
        )
    return table


#: 对比面板的指标清单：(键, 中文名, 单位, 好转方向, 小数位)
#: 顺序即展示顺序；"好转方向"决定百分比的颜色（速度涨是好事，等待涨是坏事）。
COMPARE_FIELDS: tuple[tuple[str, str, str, str, int], ...] = (
    ("mean_speed_ms", "平均速度", "m/s", "up", 2),
    ("avg_waiting_time_s", "平均等待", "s", "down", 2),
    ("avg_travel_time_s", "平均行程", "s", "down", 1),
    ("avg_time_loss_s", "时间损失", "s", "down", 1),
    ("vehicles_completed", "完成车辆", "辆", "up", 0),
    # 排队：SUMO 只给排队长度，T5 按 7.5 m/辆折算成车辆数（只算进口道）
    ("avg_queue_veh", "平均排队", "辆", "down", 2),
    ("max_queue_veh", "峰值排队", "辆", "down", 2),
)


def _fmt_number(value: Any, digits: int) -> str:
    if value is None:
        return "—"
    try:
        return f"{float(value):,.{digits}f}"
    except (TypeError, ValueError):
        return "—"


def _row_delta_pct(row: dict[str, Any], baseline: dict[str, Any], key: str) -> float | None:
    """相对基准的变化百分比。

    优先用 T5 在 compare.json 里算好的值；它只给了速度/等待/行程三项，
    时间损失和完成车辆在这里补算，免得面板上这两格永远是「—」。
    """
    given = (row.get("delta_vs_first") or {}).get(f"{key}_pct")
    if isinstance(given, (int, float)):
        return float(given)
    base = baseline.get(key)
    value = row.get(key)
    if not isinstance(base, (int, float)) or not isinstance(value, (int, float)):
        return None
    if base == 0:
        return None
    return (value - base) / abs(base) * 100.0


def _comparison_verdict(rows: list[dict[str, Any]], baseline_name: str) -> str:
    """一句话结论：谁更优、优多少。判据写明白，避免自说自话。"""
    if len(rows) < 2:
        return "只跑了一个策略，没有可比对象——再点一次「两条策略对比」或换一套策略重跑。"
    base = rows[0]
    ranked = [r for r in rows if isinstance(r.get("mean_speed_ms"), (int, float))]
    if not ranked:
        return ""
    best = max(ranked, key=lambda r: r["mean_speed_ms"])
    best_name = str(best.get("strategy") or "?")
    base_speed = base.get("mean_speed_ms")
    if best is base or (isinstance(base_speed, (int, float))
                        and best["mean_speed_ms"] <= base_speed + 1e-9):
        return f"按平均速度判定，基准 `{baseline_name}` 仍是最快的，其余策略没有带来改善。"

    parts: list[str] = []
    speed_pct = _row_delta_pct(best, base, "mean_speed_ms")
    if speed_pct is not None:
        parts.append(f"均速 {speed_pct:+.1f}%")
    wait_pct = _row_delta_pct(best, base, "avg_waiting_time_s")
    if wait_pct is not None:
        parts.append(f"平均等待 {wait_pct:+.1f}%")
    done, base_done = best.get("vehicles_completed"), base.get("vehicles_completed")
    if isinstance(done, (int, float)) and isinstance(base_done, (int, float)):
        diff = done - base_done
        if abs(diff) >= 1:
            parts.append(f"完成车辆 {diff:+.0f} 辆")
    detail = "、".join(parts) if parts else "各项指标见下表"
    return (f"按平均速度判定 `{best_name}` 更优：相对 `{baseline_name}`，{detail}。"
            "等待与行程越低越好，负值代表变短。")


def comparison_view(comparison: dict[str, Any]) -> dict[str, Any]:
    """把 compare.json 整理成「并排两栏 + 一句话结论」需要的结构。

    纯函数，不碰 streamlit，方便单测。字段一律容错：缺项显示「—」，
    不让某个键名改动把整页拖白。
    """
    rows = [r for r in (comparison.get("rows") or []) if isinstance(r, dict)]
    if not rows:
        return {"condition": "", "columns": [], "verdict": "", "baseline": ""}

    params = comparison.get("params") or {}
    baseline_name = str(rows[0].get("strategy") or comparison.get("baseline") or "基准")

    bits: list[str] = []
    if params.get("scene_id"):
        bits.append(f"场景 {params['scene_id']}")
    vph = params.get("vph")
    if isinstance(vph, (int, float)):
        bits.append(f"{vph:g} veh/h")
    duration = params.get("duration_s", params.get("duration"))
    if isinstance(duration, (int, float)):
        bits.append(f"{duration:g} s")
    if params.get("seed") is not None:
        bits.append(f"seed {params['seed']}")
    condition = ("同一条件：" + " × ".join(bits)) if bits else ""

    columns: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        is_baseline = index == 0
        items = []
        for key, label, unit, better, digits in COMPARE_FIELDS:
            raw = row.get(key)
            pct = None if is_baseline else _row_delta_pct(row, rows[0], key)
            items.append(
                {
                    "label": label,
                    "value": _fmt_number(raw, digits) + (f" {unit}" if raw is not None else ""),
                    "delta": None if is_baseline else (f"{pct:+.1f}%" if pct is not None else "—"),
                    "delta_color": "normal" if better == "up" else "inverse",
                }
            )
        columns.append(
            {
                "name": str(row.get("strategy") or f"策略{index + 1}"),
                "is_baseline": is_baseline,
                "items": items,
            }
        )

    return {
        "condition": condition,
        "columns": columns,
        "verdict": _comparison_verdict(rows, baseline_name),
        "baseline": baseline_name,
    }


def dual_map_frames(
    comparison: dict[str, Any] | None,
    map_url: str | None = None,
    first_api: str | None = None,
    second_api: str | None = None,
    root: Path | None = None,
) -> list[dict[str, str]]:
    """双地图并排的帧数据：左右各一块 iframe 的标题与 src（纯逻辑，可单测）。

    左块指基准策略、右块指对照策略。iframe 的 src 自带两个查询参数：
    ``?api=`` 让同一份地图前端连不同后端端口，``?run=`` 让它加载时调
    ``GET /api/replay?run_dir=`` 把数据源切到对应策略的产物目录。

    宁可整块不渲染，也不放一块播错东西的地图：任一行缺 ``run_dir``、
    或该目录里没有 ``fcd.xml``（画面无从播起），一律返回空列表。
    """
    rows = list((comparison or {}).get("rows") or [])
    if len(rows) < 2:
        return []
    map_url = (map_url or MAP_URL).rstrip("/")
    apis = (first_api or LIVE_BASE, second_api or COMPARE_API_SECOND)
    base = root or PROJECT_ROOT
    frames: list[dict[str, str]] = []
    for index, (row, api) in enumerate(zip(rows[:2], apis)):
        run_dir = str(row.get("run_dir") or "").strip()
        if not run_dir:
            return []
        fcd_dir = Path(run_dir)
        if not fcd_dir.is_absolute():
            fcd_dir = base / run_dir
        if not (fcd_dir / "fcd.xml").is_file():
            return []
        speed = row.get("mean_speed_ms")
        parts = [str(row.get("strategy") or "?")]
        if index == 0:
            parts.append("基准")
        if isinstance(speed, (int, float)):
            parts.append(f"{speed:.2f} m/s")
        src = f"{map_url}/?api={quote(api, safe='')}&run={quote(run_dir, safe='')}"
        frames.append({"title": " · ".join(parts), "src": src, "run_dir": run_dir})
    return frames


def _replay_api_call(api_base: str, path: str) -> tuple[bool, str, Any]:
    """调一个回放服务的 GET 接口，返回 (是否成功, 错误摘要, 响应 JSON)。"""
    try:
        resp = requests.get(f"{api_base.rstrip('/')}{path}", timeout=3)
        data = resp.json()
        return bool(data.get("ok", resp.ok)), "", data
    except Exception as exc:  # 服务没起 / 超时 / 非 JSON
        return False, f"{type(exc).__name__}: {exc}", None


def render_dual_map(comparison: dict[str, Any]) -> None:
    """对比跑完后在指标卡片下方并排两块回放地图（左基准 / 右对照）。"""
    frames = dual_map_frames(comparison)
    if not frames:
        st.caption("地图并排（可选）：需要两次对比运行都带轨迹产物（run_dir + fcd.xml），"
                   "且对照策略的回放服务已起在 8766 端口。缺任一项就只显示上面的指标。")
        return
    if not _map_reachable():
        st.caption(f"地图前端未启动（{MAP_URL} 无响应），并排画面暂不可见；"
                   "指标对比不受影响。")
        return
    left, right = st.columns(2)
    for col, frame, role in zip((left, right), frames, ("基准策略", "对照策略")):
        with col:
            st.markdown(f"**{frame['title']}**　`{role}`")
            iframe(frame["src"], height=430)
            st.link_button("⛶ 全屏观看这块地图", frame["src"], use_container_width=True,
                           help="在新标签页打开这块地图独占整页，按 F11 铺满屏幕；"
                                "回放由服务端驱动，切走再切回来画面不中断")

    # 同步控制：两个回放服务是独立进程，各播各的；这里一次点击同时管两边。
    st.caption("两个回放服务互不隶属——上面主面板的暂停只管 8765，管不到 8766。"
               "要两块画面一起动，用下面这排按钮。")
    b_pause, b_resume, b_restart, b_align = st.columns(4)
    if b_pause.button("⏸ 两边同时暂停", key="dual_pause"):
        results = [_replay_api_call(api, "/api/control?action=pause")
                   for api in (LIVE_BASE, COMPARE_API_SECOND)]
        failed = [msg for ok, msg, _ in results if not ok]
        (st.toast if not failed else st.warning)(
            "两边都已暂停" if not failed else f"部分暂停失败：{failed[0]}")
        st.rerun()
    if b_resume.button("▶ 两边同时继续", key="dual_resume"):
        results = [_replay_api_call(api, "/api/control?action=resume")
                   for api in (LIVE_BASE, COMPARE_API_SECOND)]
        failed = [msg for ok, msg, _ in results if not ok]
        (st.toast if not failed else st.warning)(
            "两边都已继续" if not failed else f"部分继续失败：{failed[0]}")
        st.rerun()
    if b_restart.button("⟲ 从头同步播", key="dual_restart"):
        for api in (LIVE_BASE, COMPARE_API_SECOND):
            _replay_api_call(api, "/api/control?action=seek&t=0")
        results = [_replay_api_call(api, "/api/control?action=start")
                   for api in (LIVE_BASE, COMPARE_API_SECOND)]
        failed = [msg for ok, msg, _ in results if not ok]
        (st.toast if not failed else st.warning)(
            "两边都已从 0 秒开始播放" if not failed else f"部分启动失败：{failed[0]}")
        st.rerun()
    if b_align.button("⇄ 对齐到基准时刻", key="dual_align"):
        ok, msg, data = _replay_api_call(LIVE_BASE, "/api/state")
        t = ((data or {}).get("state") or {}).get("time_s") if ok else None
        if not isinstance(t, (int, float)):
            st.warning(f"读不到基准（{LIVE_BASE}）的当前时刻：{msg or '响应里没有 time_s'}")
        else:
            ok2, msg2, _ = _replay_api_call(
                COMPARE_API_SECOND, f"/api/control?action=seek&t={t:g}")
            (st.toast if ok2 else st.warning)(
                f"对照已对齐到基准的 {t:g} s" if ok2 else f"对齐失败：{msg2}")
        st.rerun()


def render_comparison_block(comparison: dict[str, Any]) -> None:
    """双策略并排：左基准、右对照，每格带相对变化；完整明细表收在下面。"""
    view = comparison_view(comparison)
    st.markdown("**策略对比（同一需求、同一时长、同一随机种子）**")
    if view["condition"]:
        st.caption(view["condition"])
    if view["verdict"]:
        st.markdown(view["verdict"])
    if not view["columns"]:
        return

    for col, column in zip(st.columns(len(view["columns"])), view["columns"]):
        with col:
            with st.container(border=True):
                head = f"**{column['name']}**"
                if column["is_baseline"]:
                    head += "　`基准`"
                st.markdown(head)
                items = column["items"]
                for start in range(0, len(items), 2):
                    pair = items[start:start + 2]
                    for cell, item in zip(st.columns(len(pair)), pair):
                        with cell:
                            st.metric(
                                item["label"],
                                item["value"],
                                item["delta"],
                                delta_color=item["delta_color"],
                                border=False,
                            )

    st.caption("变化百分比相对基准策略；绿色为改善、红色为变差。"
               "速度与完成车辆越高越好，等待 / 行程 / 时间损失越低越好。")
    render_dual_map(comparison)
    with st.expander("完整对比明细（可直接抄进报告）"):
        st.dataframe(_comparison_rows(comparison), use_container_width=True, hide_index=True)


def _render_agent_trace_block(result: dict[str, Any] | None = None) -> None:
    """展示本轮对话的决策轨迹；T5 直跑不显示旧对话的轨迹。"""
    if agent_trace is None:
        return
    source = ((result or {}).get("meta") or {}).get("source")
    if source and source != "chat":
        return
    trace = st.session_state.get("agent_trace") or agent_trace.read_trace(RUN_DIR)
    if not trace:
        return

    planner = trace.get("planner") or {}
    scene = trace.get("scene") or {}
    mode = planner.get("mode") or "未记录"
    model = planner.get("model")
    who = f"模型 {model}" if mode == "llm" and model else (
        "规则回退" if mode == "rule" else mode
    )
    with st.expander("Agent 决策轨迹（谁决策 · 调了什么工具）", expanded=False):
        st.caption(
            f"原话：{trace.get('user_text') or '—'}　决策：{who}　"
            f"场景来源：{scene.get('match_source') or '—'}　"
            f"工具调用：{trace.get('tool_call_count')} 步"
        )
        if planner.get("error"):
            st.warning(f"模型规划未生效，原因：{planner['error']}")
        rows = []
        for step in trace.get("steps") or []:
            params = step.get("params") or {}
            params_text = ", ".join(f"{k}={v}" for k, v in params.items())
            rows.append({
                "步": step.get("idx"),
                "决策者": "模型" if step.get("planner") == "llm" else (
                    "规则" if step.get("planner") == "rule" else "—"
                ),
                "工具动作": step.get("action"),
                "参数": params_text[:180],
                "决策理由": str(step.get("thought") or "")[:180],
                "耗时 s": step.get("elapsed_s"),
            })
        if rows:
            st.dataframe(rows, use_container_width=True, hide_index=True)
        st.download_button(
            "下载 agent_trace.json",
            data=json.dumps(trace, ensure_ascii=False, indent=2).encode("utf-8"),
            file_name="agent_trace.json",
            mime="application/json",
            use_container_width=True,
        )


def render_t5_result_panel() -> None:
    """主区结果面板：本次运行的指标、口径、对比表与下载。

    这是 V1「跑完能看见一个数」的落点：读的是 runs/session_chat/result.json，
    与导出区、顶部指标卡同源。
    """
    error = st.session_state.get("t5_error")
    if error:
        st.error(error)
        if st.button("清除这条错误", key="t5_clear_error"):
            st.session_state["t5_error"] = None
            st.rerun()

    result = st.session_state.get("t5_result")
    if not result:
        return

    meta = result.get("meta") or {}
    params = meta.get("params") or {}
    metrics = result.get("metrics") or {}
    speed = metrics.get("mean_speed_ms") or {}
    diagnostics = result.get("diagnostics") or {}
    comparison = st.session_state.get("t5_comparison")

    title = "本次运行结果（对话）" if meta.get("source") == "chat" else "本次运行结果（直接运行）"
    st.markdown(f"### {title}")
    # 条件按"有就写、没有就不写"拼：对话链路拿不到种子/每进口流量时，
    # 不要印一串 None 出来（那会让人以为参数丢了）。
    bits = [f"场景 `{meta.get('scene_id') or '（未绑定场景）'}`"]
    if params.get("strategy"):
        bits.append(f"策略 `{params['strategy']}`")
    if params.get("vph") is not None:
        per = params.get("vph_per_approach")
        bits.append(f"流量 {params['vph']:g} veh/h" + (f"（每进口 {per:g}）" if per is not None else ""))
    if params.get("duration_s") is not None:
        bits.append(f"时长 {params['duration_s']:g} s")
    if params.get("seed") is not None:
        bits.append(f"种子 {params['seed']}")
    if params.get("demand_source"):
        bits.append(f"车流来源 {params['demand_source']}")
    bits.append(f"输出 `{result.get('_out_dir')}`")
    st.caption("　".join(bits))
    if st.session_state.get("t5_note"):
        st.caption(st.session_state["t5_note"])

    current_scene = _selected_scene_id()
    if current_scene and meta.get("scene_id") and meta["scene_id"] != current_scene:
        st.warning(f"下面这组数字来自 `{meta['scene_id']}`，你当前在侧边栏选的是 `{current_scene}`——"
                   "切场景不会自动重跑。要更新，点侧边栏「▶ 运行并出指标」，"
                   "或点上方的「切到 xxx（重跑 + 重载回放）」一次把数字和画面都切过去。")

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("平均速度（验收口径）", f"{speed.get('value')} m/s", f"{speed.get('kmh')} km/h")
    c2.metric("平均等待", f"{metrics.get('avg_waiting_time_s')} s",
              f"最长 {metrics.get('max_waiting_time_s')} s")
    rate = metrics.get("completion_rate")
    c3.metric("需求完成率", f"{rate:.1%}" if isinstance(rate, (int, float)) else "N/A",
              f"{metrics.get('vehicles_completed')} / {metrics.get('vehicles_inserted')} 辆")
    c4.metric("折算通行能力", f"{metrics.get('throughput_vph')} veh/h")

    spread = (diagnostics.get("speed_method_spread") or {}).get("spread_pct")
    alt = speed.get("alternatives") or {}
    with st.expander("指标口径（验收前必须和一组钉死这一条）", expanded=False):
        st.markdown(
            f"- **采用口径**：`{speed.get('method')}` = ΣrouteLength / Σduration"
            f" → **{speed.get('value')} m/s**\n"
            f"- 对照 1 `mean_of_ratios` = {alt.get('mean_of_ratios')} m/s\n"
            f"- 对照 2 `summary 最后一行` = {alt.get('summary_last_row')} m/s"
            "（一组 README 的算法，是结束瞬间仍在场车辆的值，**不得用于验收**）\n"
            f"- 两口径相对偏差：**{spread}%**"
        )
        if isinstance(spread, (int, float)) and spread >= 2:
            st.warning("偏差超过 2%：说明有相当比例车辆被信号显著拖慢，"
                       "报告里必须写清用的是哪个口径，否则两个人的数对不上。")

    render_summary_block(result, comparison, meta.get("scene_id"))

    if comparison:
        render_comparison_block(comparison)
        st.caption("两次运行的完整产物都在 `runs/compare/<策略>/`（含回放用的 fcd / tls_states），"
                   "单跑不会再清掉它们；对比表是 `runs/compare/compare.json`。")

    _render_agent_trace_block(result)

    downloads = st.columns(4)
    downloads[0].download_button(
        "下载 result.json",
        data=json.dumps(result, ensure_ascii=False, indent=2).encode("utf-8"),
        file_name="result.json",
        mime="application/json",
        use_container_width=True,
    )
    downloads[1].download_button(
        "下载指标 CSV",
        data=_result_csv(result),
        file_name=f"t5_{meta.get('scene_id')}.csv",
        mime="text/csv",
        use_container_width=True,
    )
    if comparison:
        downloads[2].download_button(
            "下载 compare.json",
            data=json.dumps(
                {k: v for k, v in comparison.items() if not k.startswith("_")},
                ensure_ascii=False,
                indent=2,
            ).encode("utf-8"),
            file_name="compare.json",
            mime="application/json",
            use_container_width=True,
        )
    artifacts = _run_artifacts()
    exports = _zip_all(artifacts, _settings_payload(st.session_state)) if artifacts else b""
    downloads[3].download_button(
        "打包全部产物",
        data=exports,
        file_name=f"t5_{meta.get('scene_id')}.zip",
        mime="application/zip",
        use_container_width=True,
        disabled=not artifacts,
    )


def render_summary_block(result: dict[str, Any] | None,
                         comparison: dict[str, Any] | None,
                         scene_id: str | None = None) -> None:
    """实验小结：读 result / comparison 拼一段 Markdown 并给下载（不调模型不联网）。"""
    try:
        from t5.summary import build_summary
        summary_md = build_summary(result, comparison)
    except Exception as exc:  # noqa: BLE001 - 小结是加分项，绝不能拖垮结果面板
        st.caption(f"实验小结暂不可用：{type(exc).__name__}: {exc}")
        return
    if not summary_md:
        return
    with st.expander("📋 实验小结（可直接贴进组会材料）", expanded=False):
        st.markdown(summary_md)
        st.download_button(
            "下载实验小结（Markdown）",
            data=summary_md.encode("utf-8"),
            file_name=f"实验小结_{scene_id or 'run'}.md",
            mime="text/markdown",
            use_container_width=True,
        )


def render_series_panel() -> None:
    """主区多轮实验面板：读 runs/series_*/series.json 展示曲线、逐点表与结论。

    数据契约见 docs/接口约定_series.md（夏/T5）；本面板只读不算，
    conclusion.finding / boundary 原样透传，缺字段一律「—」。
    runs 里没有多轮数据时整块不渲染，不占页面。
    """
    try:
        from t5.series_view import (chart_dataframe, conclusion_lines, series_candidates,
                                    series_table_rows)
    except Exception as exc:  # noqa: BLE001 - 展示区是加分项，不能拖垮主区
        st.caption(f"多轮实验面板暂不可用：{type(exc).__name__}: {exc}")
        return

    cands = series_candidates()
    if not cands:
        return

    st.markdown("### 多轮实验")
    if st.session_state.get("series_error"):
        st.error(st.session_state["series_error"])

    labels = [c["label"] for c in cands]
    pick = st.selectbox("数据源", labels, key="series_pick",
                        help="按生成时间倒序；刚跑完的系列会自动排在最前")
    doc = cands[labels.index(pick)]["doc"]
    run_dir = cands[labels.index(pick)]["dir"]

    import pandas as pd

    series_df = chart_dataframe(doc)
    st.line_chart(series_df, height=280)
    st.caption("曲线是 series.json 里的原始点连线，点之间没有插值；缺数的点会断线。")

    rows = series_table_rows(doc)
    st.dataframe(pd.DataFrame(rows[1:], columns=rows[0]),
                 hide_index=True, use_container_width=True)

    for line in conclusion_lines(doc):
        st.markdown(line)

    series_json = run_dir / "series.json"
    st.download_button(
        "下载 series.json",
        data=series_json.read_bytes(),
        file_name=series_json.name,
        mime="application/json",
        use_container_width=True,
        key=f"wb_series_dl_{run_dir.name}",
    )
    st.caption(f"产物目录：`{run_dir}`（含每个流量点一整套 T5 产物，可逐点回放）")


# --------------------------------------------------------------------------
# 导出的内容
# --------------------------------------------------------------------------
def _run_artifacts() -> dict[str, bytes]:
    """收集 runs/session_chat 下的产物，键为展示名。

    T5 与会话链路写同一目录、文件名不同，这里统一按"已知清单 + 通配"收集，
    不区分是谁写出来的——验收要的就是"这次运行的产物"。
    """
    artifacts: dict[str, bytes] = {}
    if t5_service is not None:
        for label, path in t5_service.list_outputs(RUN_DIR).items():
            try:
                artifacts[label] = path.read_bytes()
            except OSError:
                continue

    # 会话链路的历史命名（保持兼容，避免老包里的导出按钮变空）
    legacy = [
        ("运行日志 sumo.run.log", "sumo.run.log"),
        ("交互日志 tti_log.json", "tti_log.json"),
    ]
    for label, name in legacy:
        path = RUN_DIR / name
        if path.exists() and label not in artifacts:
            try:
                artifacts[label] = path.read_bytes()
            except OSError:
                continue
    return artifacts


def _settings_payload(session_state) -> bytes:
    payload = {
        "workbench": session_state.get("workbench_settings"),
        "latest_scenario": session_state.get("latest_scenario"),
        "compare_baseline": session_state.get("compare_baseline"),
    }
    return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")


def _zip_all(artifacts: dict[str, bytes], settings: bytes) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for label, data in artifacts.items():
            zf.writestr(label.replace(" ", "_"), data)
        zf.writestr("config.json", settings)
    return buffer.getvalue()


# --------------------------------------------------------------------------
# 侧边栏 UI
# --------------------------------------------------------------------------
def scene_label(entry: dict[str, Any]) -> str:
    """场景下拉里的一行：名字 + id（id 唯一，名字可能重复）。

    导入的场景前面加 [导入] 标记：验收时列表里混进自己上传的场景，不加标记分不清
    哪个是内置的、哪个是临时导入的（删除时也只允许删导入的）。
    """
    name = entry.get("name") or entry["id"]
    flag = "[导入] " if entry.get("type") == "imported" else ""
    return f"{flag}{name}  ({entry['id']})"


def _stash_uploads(files) -> tuple[Path, dict[str, list[Path]]]:
    """把上传的文件落到 runs/upload_<时间戳>/，返回 (目录, 按类型分组)。

    时间戳存在 session_state 里：同一次会话反复切换控件不会一直生成新目录。
    """
    stamp = st.session_state.get("wb_import_stamp")
    if not stamp:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        st.session_state["wb_import_stamp"] = stamp
    target = PROJECT_ROOT / "runs" / f"upload_{stamp}"
    target.mkdir(parents=True, exist_ok=True)
    by_kind: dict[str, list[Path]] = {}
    for item in files:
        path = target / item.name
        path.write_bytes(item.getbuffer())
        by_kind.setdefault(scene_import.classify(item.name), []).append(path)
    return target, by_kind


def render_import_panel() -> None:
    """「从文件导入」页签：解析 → 预演 OD 配对 → 登记场景 → 立刻可跑。"""
    st.markdown("**从文件导入**")
    if scene_import is None:
        st.error(f"导入模块不可用：{_IMPORT_MODULE_ERROR}")
        return

    st.caption(
        "支持三种输入：① `.net.xml` + `.rou.xml`（可选 `.sumocfg`）　"
        "② 只有 `.net.xml`（进出口按几何推断）　"
        "③ 一份 CSV 需求表（`from_edge,to_edge,vehs_per_hour` 或 `from_edge,to_edge,vph`）"
    )
    files = st.file_uploader(
        "选择文件", type=["xml", "csv", "tsv", "sumocfg"],
        accept_multiple_files=True, key="wb_import_files",
    )
    if not files:
        st.info("上传后会先解析、再用 duarouter 试算 OD 连通性；通过才允许登记为场景。")
        return

    upload_dir, by_kind = _stash_uploads(files)
    st.caption(f"已落盘：`{upload_dir.relative_to(PROJECT_ROOT).as_posix()}`")

    nets = by_kind.get("net") or []
    if len(nets) != 1:
        st.error("必须上传且只上传一个 `.net.xml` 路网文件"
                 + (f"（收到 {len(nets)} 个）" if nets else "（没收到）"))
        return
    net = nets[0]
    routes = (by_kind.get("routes") or [None])[0]
    csv_file = (by_kind.get("csv") or [None])[0]
    cfg_file = (by_kind.get("cfg") or [None])[0]
    if routes and csv_file:
        st.warning("同时上传了车流文件和 CSV：本条 OD 需求以 CSV 为准，车流文件仅留档。")

    try:
        info = scene_import.preview(net, routes_path=routes, csv_path=csv_file, cfg_path=cfg_file)
    except scene_import.ImportProblem as exc:
        st.error(f"{exc}")
        return
    except Exception as exc:  # XML 解析失败等
        st.error(f"解析失败：{type(exc).__name__}: {exc}")
        return

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("边", info["edge_count"])
    c2.metric("路口", info["junction_count"])
    c3.metric("信号灯组", info["tls_programs"])
    c4.metric("OD 对", len(info["pairs"]))
    st.caption(f"需求来源：{info['source']}")

    if info["pairs"]:
        st.dataframe(
            [{"进口": p["from"], "出口": p["to"], "veh/h": p.get("vph")} for p in info["pairs"]],
            hide_index=True, use_container_width=True,
        )
    if info["entries"]:
        pairs_text = "、".join(
            f"{e['id']}({e['side']}) → {x['id']}({x['side']})"
            for e, x in zip(info["entries"], info["exits"])
        )
        st.caption(f"将按这些方向配对生成需求：{pairs_text}")
    for note in info["notes"]:
        st.caption(f"· {note}")

    vph = st.number_input(
        "流量 vph（全网总量，均分到各进口）",
        min_value=1, max_value=20000, step=50,
        value=max(1, int(round(info["default_vph"]))), key="wb_imp_vph",
    )
    duration = st.number_input(
        "仿真时长 duration（s）",
        min_value=60, max_value=7200, step=60,
        value=max(60, int(round(info["default_duration"]))), key="wb_imp_duration",
    )
    name = st.text_input("场景显示名", value=f"导入：{net.name}", key="wb_imp_name")

    if st.button("校验并登记场景", type="primary", use_container_width=True,
                 key="wb_imp_go"):
        _run_import(net, routes, csv_file, cfg_file, upload_dir, info, name, vph, duration)


def _run_import(net, routes, csv_file, cfg_file, upload_dir, info, name, vph, duration) -> None:
    """登记 + duarouter 试算；试算不通过就回滚，不把跑不动的场景留在列表里。"""
    scene_id = scene_import.safe_scene_id(net.name, {s["id"] for s in load_scene_index()})
    routes_for_scene = routes
    try:
        if csv_file is not None:
            csv_rou = upload_dir / "demand_from_csv.rou.xml"
            scene_import.write_routes_from_pairs(info["pairs"], csv_rou, begin=0,
                                                duration=duration, seed=42)
            routes_for_scene = csv_rou
        built = scene_import.build_imported_scene(
            net, scene_id, name,
            routes_path=routes_for_scene, cfg_path=cfg_file,
            od_pairs=info["pairs"] or None,
            default_vph=vph, default_duration=duration,
        )
    except scene_import.ImportProblem as exc:
        st.error(f"登记失败：{exc}")
        return
    except Exception as exc:
        st.error(f"登记失败：{type(exc).__name__}: {exc}")
        return

    try:
        with st.spinner("正在试算实际会走的需求路径…（大路网可能要等一两分钟）"):
            ok, pairs, msg = scene_import.verify_od_pairs(net, built["scene"], vph, duration, 42)
    except Exception as exc:  # 兜底：任何意外都不能留下一个登记了却跑不动的场景
        scene_import.unregister(scene_id)
        st.error(f"试算过程出错，已撤销登记：{type(exc).__name__}: {exc}")
        return
    if not ok:
        scene_import.unregister(scene_id)
        st.error("duarouter 试算失败，已撤销登记（这个场景跑不起来，不能留在列表里）。"
                 "\n\n" + msg[:1200])
        return

    st.success(f"已登记 `{scene_id}`：将按 {len(pairs)} 条 OD 生成需求，产物与预设场景同目录。")
    st.session_state["wb_jump_preset"] = True
    st.session_state["wb_pending_scene"] = scene_id
    st.rerun()


def render_workbench_sidebar() -> None:
    """工作台侧边栏入口：兜住未预料的异常，别让整个页面跟着崩。

    背景：主区面板先于侧边栏渲染，任何一处抛异常都会中断脚本，
    表现成"侧边栏空了一半/报错"，刷新后又正常——很难定位。
    这里把异常挡在侧边栏内部，并把完整栈打到终端日志，便于排查。

    注意：st.rerun() / st.stop() 是靠抛异常实现的，必须原样放行，
    否则按钮会点了没反应。
    """
    try:
        _render_workbench_sidebar()
    except Exception as exc:  # noqa: BLE001
        if type(exc).__name__ in {"RerunException", "StopException"}:
            raise
        traceback.print_exc()
        st.error(f"工作台加载失败：{type(exc).__name__}: {exc}")
        st.caption("点浏览器刷新（F5）通常可恢复。若反复出现，请把这句话连同终端日志发给开发。")


def _render_workbench_sidebar() -> None:
    st.markdown("### 工作台")

    # 导入成功后跳回预设页并选中新场景：这两个赋值必须发生在控件实例化之前
    if st.session_state.pop("wb_jump_preset", False):
        st.session_state["wb_source"] = "预设场景"
    pending_scene = st.session_state.pop("wb_pending_scene", None)
    if pending_scene:
        for entry in load_scene_index():
            if entry["id"] == pending_scene:
                st.session_state["wb_scene_label"] = scene_label(entry)
                break

    source = st.radio(
        "输入方式",
        ["预设场景", "从文件导入"],
        horizontal=True,
        key="wb_source",
        label_visibility="collapsed",
    )
    if source == "从文件导入":
        render_import_panel()
        return

    scenes = load_scene_index()
    if not scenes:
        st.warning("没找到 scenes/index.json，场景清单为空。")
        return

    labels = {scene_label(s): s["id"] for s in scenes}
    picked_label = st.selectbox("① 选择场景", list(labels), key="wb_scene_label")
    scene_id = labels[picked_label]
    scene = load_scene_meta(scene_id)

    if scene.get("description"):
        st.caption(scene["description"])

    # 导入的场景给一个自助删除入口：验收现场试坏了也能自己收拾，不用手改 index.json
    if scene.get("type") == "imported" and scene_import is not None:
        if st.button("删除这个导入场景", key=f"wb_del_{scene_id}",
                     use_container_width=True):
            scene_import.unregister(scene_id)
            st.session_state.pop("wb_scene_label", None)
            st.toast(f"已删除 {scene_id}")
            st.rerun()

    # ---- 运行方式（决定这次走 T5 直跑还是对话 Agent）----
    st.markdown("**② 运行方式**")
    t5_ok, t5_reason = t5_available()
    run_hint = ""
    if t5_ok:
        runnable, run_hint = t5_service.check_runnable(scene_id)
        if not runnable:
            t5_ok = False
            t5_reason = run_hint
            run_hint = ""

    engine = st.radio(
        "运行方式",
        ["t5", "agent"],
        index=0 if t5_ok else 1,
        horizontal=True,
        key=f"wb_engine_{scene_id}",
        format_func=lambda k: "直接运行" if k == "t5" else "对话 Agent",
        label_visibility="collapsed",
    )
    if engine == "t5":
        st.caption("直接运行：按场景声明的进出口边生成需求 → 计算路径 → 调用 SUMO → 写出结果。"
                   "不消耗大模型额度，指标口径与验收一致。")
        if run_hint:
            st.caption(run_hint)
    else:
        if not t5_ok and t5_reason:
            st.caption(f"该场景不能直跑：{t5_reason}")
        st.caption("对话 Agent：把下面拼好的指令交给大模型规划，可做改路网 / 改信号等操作，"
                   "但会消耗 API 额度。")

    # ---- 需求参数 ----
    st.markdown("**③ 需求参数**")
    ranges = scene.get("param_ranges") or {}
    defaults = (scene.get("default_params") or {}).get("routes", {})
    run_defaults = (scene.get("default_params") or {}).get("run", {})

    params: dict[str, Any] = {}
    demand_mode = None
    if "vph" in ranges and "flows" in ranges:
        # 两种口径只能二选一，否则指令会自相矛盾
        default_mode = str(defaults.get("mode", "vph"))
        demand_mode = st.radio(
            "需求模式",
            ["vph", "flows"],
            index=0 if default_mode != "flows" else 1,
            horizontal=True,
            key=f"wb_mode_{scene_id}",
            format_func=lambda m: "按流量 veh/h" if m == "vph" else "按车辆总数",
        )
        params["mode"] = demand_mode
    elif "vph" in ranges:
        demand_mode = "vph"
        params["mode"] = "vph"
    elif "flows" in ranges:
        demand_mode = "flows"
        params["mode"] = "flows"

    if demand_mode == "vph" and "vph" in ranges:
        spec = ranges["vph"]
        params["vph"] = st.number_input(
            f"流量 vph（{spec.get('unit', 'veh/h')}）",
            min_value=int(spec.get("min", 1)),
            max_value=int(spec.get("max", 3600)),
            value=int(defaults.get("vph", 600)),
            step=50,
            key=f"wb_vph_{scene_id}",
        )
    if demand_mode == "flows" and "flows" in ranges:
        spec = ranges["flows"]
        params["flows"] = st.number_input(
            f"车辆总数 flows（{spec.get('unit', 'veh')}）",
            min_value=int(spec.get("min", 1)),
            max_value=int(spec.get("max", 5000)),
            value=int(defaults.get("flows", 600)),
            step=50,
            key=f"wb_flows_{scene_id}",
        )
    if "duration_s" in ranges:
        spec = ranges["duration_s"]
        params["duration_s"] = st.number_input(
            "仿真时长 duration（s）",
            min_value=int(spec.get("min", 60)),
            max_value=int(spec.get("max", 7200)),
            value=int(run_defaults.get("duration_s", 600)),
            step=60,
            key=f"wb_duration_{scene_id}",
        )
    if "seed" in ranges:
        spec = ranges["seed"]
        params["seed"] = st.number_input(
            "随机种子 seed（固定才能复现）",
            min_value=int(spec.get("min", 0)),
            max_value=int(spec.get("max", 999999)),
            value=int(defaults.get("seed", 42)),
            step=1,
            key=f"wb_seed_{scene_id}",
        )

    from_edge = to_edge = None
    if engine == "agent":
        edges = read_net_edges(_scene_file(scene, "net"))
        if edges:
            options = ["（不指定）"] + edges
            from_edge = st.selectbox("起点边 from_edge", options, key=f"wb_from_{scene_id}")
            to_edge = st.selectbox("终点边 to_edge", options, key=f"wb_to_{scene_id}")
            from_edge = None if from_edge == "（不指定）" else from_edge
            to_edge = None if to_edge == "（不指定）" else to_edge
    elif params.get("vph") is not None:
        st.caption(f"按场景声明的进出口自动配对，{params['vph']} veh/h 为全网总量，均分到各进口。")
    elif params.get("flows") is not None:
        _vph, _note = t5_demand(params)
        if _note:
            st.caption(_note)

    # ---- 策略 ----
    st.markdown("**④ 信号策略**")
    tls = scene.get("tls") or {}
    strategies = tls.get("strategies") or []
    strategy = None
    if not tls.get("has_tls"):
        st.caption("该场景没有信号灯，无需选择策略。")
    elif strategies:
        names = [s.get("id", "unknown") for s in strategies]
        strategy = st.radio(
            "控制策略",
            names,
            horizontal=True,
            key=f"wb_strategy_{scene_id}",
            captions=[f"{s.get('type', '')} · 周期 {s.get('cycle_s', '-')}s" for s in strategies],
        )
        if engine == "t5":
            st.caption("会把选中的策略挂进本次运行配置；"
                       "点「两条策略对比」时两条策略严格同需求、同种子。")
        else:
            st.caption("对话加载预设场景时会自动挂场景默认策略（actuated 优先），"
                       "策略来源会写进结果面板的 meta；这里的选择只影响 T5 直跑。")
    else:
        st.caption("该场景未登记可选策略。")

    if engine == "t5":
        # ---- 直接运行 ----
        st.markdown("**⑤ 运行**")
        can_compare = len(strategies) >= 2
        col_run, col_cmp = st.columns(2)
        if col_run.button("▶ 运行并出指标", use_container_width=True, type="primary",
                          key=f"wb_t5_run_{scene_id}"):
            execute_t5_run(scene_id, scene, params, strategy, compare=False)
        if col_cmp.button("两条策略对比", use_container_width=True,
                          disabled=not can_compare, key=f"wb_t5_cmp_{scene_id}",
                          help="一次跑完场景声明的全部策略并产出 compare.json" if can_compare
                          else "该场景声明的策略少于 2 个，无法对比"):
            execute_t5_run(scene_id, scene, params, strategy, compare=True)
        st.caption("结果出现在主区「本次运行结果」，与顶部指标卡、导出区共用同一份 result.json。")

        st.divider()
        st.markdown("**多轮流量扫描**")
        st.text_input("流量点（空格分隔，至少两个）", value="300 600 900",
                      key="wb_series_vph_list")
        if st.button("▶ 多轮流量扫描", use_container_width=True,
                     key=f"wb_series_run_{scene_id}",
                     help="逐点跑 T5（同需求、同时长、同种子），汇总为 series.json；"
                          "趋势结论由规则生成，不调模型"):
            execute_series_run(scene_id, params, strategy)
        st.caption("结果出现在主区「多轮实验」面板；曲线与结论读 series.json，"
                   "逐点产物在 runs/series_*/ 下可逐点回放。")
    else:
        # ---- 生成指令（对话链路）----
        st.markdown("**⑤ 生成指令**")
        instruction = build_instruction(scene_id, scene, params, strategy, from_edge, to_edge)
        st.code(instruction, language="text")

        col_a, col_b = st.columns(2)
        if col_a.button("▶ 用这些设置运行", use_container_width=True, type="primary"):
            st.session_state["pending_prompt"] = instruction
            st.session_state["workbench_settings"] = current_settings(scene_id, params, strategy)
            st.rerun()
        if col_b.button("校验拦截", use_container_width=True):
            st.session_state["wb_show_validation"] = True

    # ---- 校验结果 ----
    if st.session_state.get("wb_show_validation"):
        issues = validate_scene(scene, params, engine=engine)
        checker = find_check_scene()
        scene_dir = SCENES_DIR / scene_id
        if checker is not None and checker_supports_scene(scene_dir):
            code, output = run_check_scene(checker, scene_dir)
            lines = [ln.strip() for ln in output.splitlines() if ln.strip()]
            key_lines = [ln for ln in lines if any(k in ln for k in ("🚨", "❌", "🎉", "⚠️"))]
            summary = key_lines[-1] if key_lines else (lines[-1] if lines else "无输出")
            issues.append(("ok" if code == 0 else "error",
                           f"check_scene.py：{summary}"))
            for ln in key_lines:
                if ln.startswith("  ") or "❌" in ln:
                    issues.append(("warn" if "⚠️" in ln else "error", ln.strip()))
        elif checker is not None:
            st.caption("该场景的文件名不符合一组校验脚本的约定（single.sumocfg / single.net.xml / "
                       "single.rou.xml），本次只跑内置静态检查（文件存在性 / 边 id / 参数范围）。")

        errors = [m for lv, m in issues if lv == "error"]
        warns = [m for lv, m in issues if lv == "warn"]
        if errors:
            st.error("共发现 %d 个错误\n\n" % len(errors) + "\n".join(f"- {m}" for m in errors))
        elif warns:
            st.warning("校验通过，但有 %d 条提醒\n\n" % len(warns) + "\n".join(f"- {m}" for m in warns))
        else:
            st.success("校验完美通过")
        if find_check_scene() is None:
            st.caption("未找到一组的 check_scene.py，本次使用内置静态检查（文件存在性 / 边 id / 参数范围）。")

    # ---- 导出 ----
    st.markdown("**⑥ 导出结果**")
    artifacts = _run_artifacts()
    settings = _settings_payload(st.session_state)
    if not artifacts:
        st.caption("runs/session_chat 下还没有产物，先跑一次仿真。")
    else:
        choice = st.selectbox("选择要导出的文件", list(artifacts), key="wb_export_pick")
        st.download_button(
            "下载该文件",
            data=artifacts[choice],
            file_name=choice.split(" ")[-1],
            use_container_width=True,
        )
        st.download_button(
            "打包下载（产物 + config.json）",
            data=_zip_all(artifacts, settings),
            file_name=f"chatsumo_{scene_id}.zip",
            mime="application/zip",
            use_container_width=True,
        )
    st.download_button(
        "下载配置快照 config.json",
        data=settings,
        file_name="config.json",
        mime="application/json",
        use_container_width=True,
    )

    # ---- 历史运行对比导出（P1-1）----
    with st.expander("历史运行对比导出（扫描 runs/）"):
        history = _history_rows()
        if not history:
            st.caption("runs/ 下还没有 result.json，先跑一次仿真。")
        else:
            st.caption(f"共 {len(history)} 次运行（含 compare/ 子目录），按结束时间倒序。"
                       "换策略/换参数跑几次再来导，就能拿到一张总表。")
            view_cols = ["scene", "strategy", "vph", "duration_s", "seed", "mean_speed_ms",
                         "avg_waiting_time_s", "avg_travel_time_s", "completion_rate", "finished_at"]
            st.dataframe(
                [{key: row.get(key) for key in view_cols} for row in history],
                hide_index=True, use_container_width=True,
            )
            st.download_button(
                "下载历史对比 CSV",
                data=_history_csv(history),
                file_name=f"chatsumo_history_{datetime.now():%Y%m%d_%H%M}.csv",
                mime="text/csv",
                use_container_width=True,
            )

    # ---- 坏样本自测 ----
    with st.expander("用坏样本测错误提示"):
        uploaded = st.file_uploader("上传 .rou.xml 检验报错", type=["xml"], key="wb_bad_upload")
        if uploaded is not None:
            tmp_dir = PROJECT_ROOT / "runs" / "_upload_check"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            tmp_path = tmp_dir / uploaded.name
            tmp_path.write_bytes(uploaded.getbuffer())
            net_path = _scene_file(scene, "net")
            edge_ids = set(read_net_edges(net_path))
            missing = _unknown_flow_edges(tmp_path, edge_ids) if edge_ids else set()
            if missing:
                st.error("车流引用了路网中不存在的边：" + "、".join(sorted(missing)[:5]))
            else:
                st.success("边 id 全部有效")
            st.caption(f"已保存到 {tmp_path}")


# --------------------------------------------------------------------------
# T3 实时图层：iframe 嵌入 + 运行控制（start / pause / resume / stop / 切场景）
# 接口约定见 T3 交接文档（2026-11-05）：
#   GET /api/state                          -> {ok, state:{...}}
#   GET /api/scene?scene=<id>               -> 切场景，状态变 ready，需再 start
#   GET /api/control?action=start|pause|resume|stop
# --------------------------------------------------------------------------
def live_supported_scenes() -> set[str]:
    """地图端能显示哪些场景：默认取 scenes/index.json（新增场景不用再改代码）。

    T3 若确认某几个场景它的图层还接不了，用环境变量 T3_LIVE_SCENES=single_tls,single_test 收窄。
    """
    override = os.environ.get("T3_LIVE_SCENES", "").strip()
    if override:
        return {item.strip() for item in override.split(",") if item.strip()}
    ids = {entry["id"] for entry in load_scene_index()}
    return ids or {"single_tls", "single_test"}


_LIVE_STATUS_CN = {
    "starting": "启动中", "switching": "切换场景中", "ready": "待启动",
    "running": "运行中", "paused": "已暂停", "stopping": "停止中",
    "stopped": "已停止", "finished": "已完成", "error": "出错",
}


def _live_state(timeout: float = 3.0) -> dict[str, Any] | None:
    """读 /api/state；服务没起来就返回 None（不抛异常）。"""
    try:
        resp = requests.get(f"{LIVE_BASE}/api/state", timeout=timeout)
    except requests.RequestException:
        return None
    if not resp.ok:
        return None
    try:
        return (resp.json() or {}).get("state")
    except ValueError:
        return None


def _live_replay_info(timeout: float = 3.0) -> dict[str, Any] | None:
    """读 /api/health 里的 replay 段。

    只有 t3_replay_server.py 会返回这段，用它区分「同源回放」和
    「t3_live_server 自己起 SUMO」两种数据来源——两者画面上看不出差别，
    但一个与指标同源、一个不同源，必须让用户知道。
    """
    try:
        resp = requests.get(f"{LIVE_BASE}/api/health", timeout=timeout)
    except requests.RequestException:
        return None
    if not resp.ok:
        return None
    try:
        info = (resp.json() or {}).get("replay")
    except ValueError:
        return None
    return info if isinstance(info, dict) else None


def _live_control(action: str, timeout: float = 30.0) -> tuple[bool, str]:
    """调 /api/control；返回 (是否成功, 说明文字)。"""
    try:
        resp = requests.get(f"{LIVE_BASE}/api/control", params={"action": action}, timeout=timeout)
    except requests.RequestException as exc:
        return False, f"连不上实时服务：{exc}"
    if resp.ok:
        return True, {"start": "▶ 仿真已启动", "pause": "⏸ 已暂停",
                      "resume": "▶ 已继续", "stop": "⏹ 已停止"}.get(action, f"{action} 已下发")
    # 旧版 server 没有 stop 等动作时的兜底提示
    hint = ""
    if action == "stop":
        hint = "（若提示 Unknown control action，说明本地回放服务是旧版，需要更新服务文件）"
    return False, f"{action} 失败：{resp.text[:160]}{hint}"


def _live_switch_scene(scene_id: str, timeout: float = 30.0) -> tuple[bool, str]:
    """切 T3 端场景：GET /api/scene?scene=<id>；切换后状态变 ready。"""
    try:
        resp = requests.get(f"{LIVE_BASE}/api/scene", params={"scene": scene_id}, timeout=timeout)
    except requests.RequestException as exc:
        return False, f"连不上实时服务：{exc}"
    if resp.ok:
        try:
            data = resp.json() or {}
        except ValueError:
            return False, "切场景返回的不是 JSON"
        if data.get("ok"):
            return True, f"地图场景已切换为 {scene_id}（状态 ready）"
        return False, f"切场景失败：{data.get('error') or data}"
    return False, (f"切场景失败（HTTP {resp.status_code}）。"
                   "本地回放服务可能是旧版，需要支持 /api/scene?scene=<id> 的新版。")


def _live_reload(run_dir: Path, timeout: float = 120.0) -> tuple[bool, str]:
    """让回放服务在线换数据源：GET /api/replay?run_dir=<abs>。

    换目录要重新解析 fcd / net（几百帧、几万行 XML），超时给得比其它接口宽；
    解析失败时服务端会返回 error 并保持上一个数据源，不会把画面搞挂。
    """
    try:
        resp = requests.get(f"{LIVE_BASE}/api/replay", params={"run_dir": str(run_dir)},
                            timeout=timeout)
    except requests.RequestException as exc:
        return False, f"连不上回放服务：{exc}"
    if not resp.ok:
        try:
            detail = (resp.json() or {}).get("error")
        except ValueError:
            detail = resp.text[:200]
        return False, f"重载回放失败（HTTP {resp.status_code}）：{detail}"
    try:
        info = (resp.json() or {}).get("replay") or {}
    except ValueError:
        return False, "重载回放返回的不是 JSON"
    return True, (f"回放已切到 {info.get('scene_id')}（{info.get('frames')} 帧，"
                  f"{info.get('duration_s')} s）")


def _selected_scene_id() -> str | None:
    """读工作台当前选中的场景 id（侧边栏未渲染时返回 None）。

    注意必须用 scene_label() 拼，不能自己再写一遍格式：导入场景的 label 带 [导入] 前缀，
    手拼会导致选中导入场景时这里返回 None，实时面板的"切场景/一致性提示"整段失效。
    """
    picked = st.session_state.get("wb_scene_label")
    if not picked:
        return None
    for s in load_scene_index():
        if scene_label(s) == picked:
            return s["id"]
    return None


def _map_reachable(timeout: float = 2.0) -> bool:
    try:
        return requests.get(MAP_URL, timeout=timeout).ok
    except requests.RequestException:
        return False


def _render_replay_source_picker(replay: dict[str, Any]) -> None:
    """选一个历史运行来播——把"只能看最新一次"变成"想看哪次点哪次"。

    切换只让回放服务换数据源（GET /api/replay?run_dir=），不重跑仿真，
    所以耗时在一两秒量级，指标也不会变。
    """
    candidates = replay_candidates()
    if not candidates:
        st.caption("runs/ 下还没有带轨迹（fcd.xml）的运行可以回放——先跑一次仿真。")
        return

    current = str(replay.get("run_dir") or "")
    labels = [c["label"] for c in candidates]
    index = 0
    for i, candidate in enumerate(candidates):
        if _same_dir(candidate["run_dir"], current):
            index = i
            break

    st.markdown("**回放数据源**")
    picked = st.selectbox(
        "选择要回放的运行",
        labels,
        index=index,
        label_visibility="collapsed",
        help="只列同时有 result.json 和 fcd.xml 的运行；切换不重跑仿真，只换画面来源",
    )
    target = candidates[labels.index(picked)]
    same = _same_dir(target["run_dir"], current)
    col_btn, col_note = st.columns([1, 2])
    if col_btn.button("切到这个运行", key="live_run_apply", use_container_width=True,
                      disabled=same,
                      help="已经在播这一次" if same else "把回放切到选中的运行"):
        ok, msg = _live_reload(target["run_dir"])
        st.session_state["live_msg"] = msg
        st.session_state["live_ok"] = ok
        st.rerun()
    if current:
        try:
            shown = Path(current).relative_to(PROJECT_ROOT).as_posix()
        except ValueError:
            shown = Path(current).as_posix()
        col_note.caption(f"共 {len(candidates)} 个可回放运行　|　当前 `{shown}`")
    else:
        col_note.caption(f"共 {len(candidates)} 个可回放运行")


def render_live_map_panel() -> None:
    """实时地图面板入口：同样兜住异常（它排在侧边栏之前渲染，崩了整页都停）。"""
    try:
        _render_live_map_panel()
    except Exception as exc:  # noqa: BLE001
        if type(exc).__name__ in {"RerunException", "StopException"}:
            raise
        traceback.print_exc()
        st.warning(f"实时图层暂时不可用：{type(exc).__name__}: {exc}（指标运行不受影响）")


def _render_live_map_panel() -> None:
    """把 T3 的 Canvas 地图嵌进工作台，并提供启动/暂停/继续/停止。"""
    state = _live_state()

    with st.expander("实时车辆与信号（同源回放）", expanded=True):
        if state is None:
            st.warning("地图服务未启动。两种起法（推荐第一种）：\n\n"
                       "**同源回放**（画面与指标出自同一次仿真）\n\n"
                       "1. 先跑一次仿真：`.venv\\Scripts\\python.exe -m t5.service "
                       "--scene single_tls --vph 600 --duration 600`\n"
                       "2. 起回放服务：`.venv\\Scripts\\python.exe t3_replay_server.py`\n\n"
                       "**独立实时仿真**（地图自己起 SUMO，与指标不是同一次）\n\n"
                       "`.venv\\Scripts\\python.exe t3_live_server.py --loop`\n\n"
                       "最后双击 `start_t3_map.bat`（或 `cd frontend/t3-map && npm run dev`），刷新本页。")
            return

        replay = _live_replay_info()
        is_replay = bool(replay and replay.get("source") == "replay")

        status = state.get("status", "unknown")
        status_cn = _LIVE_STATUS_CN.get(status, status)
        sel_scene = _selected_scene_id()
        live_scene = state.get("scene_id")

        if is_replay:
            same_speed = replay.get("metrics_mean_speed_ms")
            same_veh = replay.get("metrics_vehicles_inserted")
            st.success(
                f"同源回放：画面来自 `{Path(str(replay.get('run_dir', ''))).name}` 这一次运行，"
                f"指标也读同一目录的 result.json——平均速度 {same_speed} m/s、"
                f"发车 {same_veh} 辆。两者不可能是两个数。"
            )
        else:
            st.info("独立实时仿真：地图自己起了一个 SUMO 跑场景自带需求，"
                    "与上方指标不是同一次运行（数字可能对不上）。"
                    "要同源请改用 `t3_replay_server.py`。")

        c1, c2, c3, c4 = st.columns(4)
        c1.metric("状态", status_cn)
        c2.metric("仿真时刻", f"{float(state.get('time_s') or 0):.0f} s")
        c3.metric("在路车辆", state.get("vehicle_count", 0))
        c4.metric("瞬时均速", f"{float(state.get('current_mean_speed_ms') or 0):.2f} m/s")
        if live_scene:
            st.caption(f"地图端当前场景：`{live_scene}`"
                       + (f"　|　工作台选择：`{sel_scene}`" if sel_scene else ""))

        if state.get("error"):
            st.error(f"实时服务报错：{state['error']}")

        # 场景支持与一致性提示
        unsupported = bool(
            sel_scene and sel_scene not in live_supported_scenes() and not is_replay
        )
        if is_replay:
            if sel_scene and live_scene and live_scene != sel_scene:
                st.warning(f"回放的是 `{live_scene}`，你选的是 `{sel_scene}`。"
                           "点下面这个按钮一条龙切过去：先按该场景的默认条件跑一次，"
                           "再把回放数据源换成这次运行的产物——画面与指标仍然同源。")
                if st.button(f"切到 {sel_scene}（重跑 + 重载回放）",
                             key="live_apply_scene", type="primary",
                             use_container_width=True):
                    ok, msg = apply_scene_to_replay(sel_scene)
                    st.session_state["live_msg"] = msg
                    st.session_state["live_ok"] = ok
                    st.rerun()
        elif unsupported:
            st.info(f"地图端没有登记 `{sel_scene}`（地图支持列表来自场景库）。指标运行不受影响。")
        elif sel_scene and live_scene and live_scene != sel_scene:
            st.warning(f"地图当前运行 `{live_scene}`，与你选的 `{sel_scene}` 不一致——"
                       "点「▶ 启动」会自动切到你所选场景。")

        if st.session_state.get("live_msg"):
            ok_flag = st.session_state.pop("live_ok", False)
            (st.success if ok_flag else st.error)(st.session_state.pop("live_msg"))

        b1, b2, b3, b4, b5, b6 = st.columns(6)
        # 实测（2026-11-05）：t3_live_server 停掉后 start 会返回
        # "仿真已停止，请重新启动 t3_live_server.py"——不可热重启。
        # 回放服务没有这个限制：stopped 之后 start 会从头再播。
        server_dead = status == "stopped" and not is_replay
        if b1.button("▶ 启动" if not is_replay else "▶ 从头播",
                     key="live_start", use_container_width=True,
                     type="primary", disabled=unsupported or server_dead):
            if sel_scene and sel_scene != live_scene and not is_replay:
                ok, msg = _live_switch_scene(sel_scene)
                if not ok:
                    # 切场景失败还硬启动，地图会继续播旧场景，和指标对不上
                    st.error(msg + "\n\n已阻止启动：先让地图切到当前场景，再启动。")
                    st.stop()
                st.toast(msg)
            ok, msg = _live_control("start")
            (st.toast if ok else st.error)(msg)
            st.rerun()
        if b2.button("⏸ 暂停", key="live_pause", use_container_width=True,
                     disabled=status != "running"):
            ok, msg = _live_control("pause")
            (st.toast if ok else st.error)(msg)
            st.rerun()
        if b3.button("▶ 继续", key="live_resume", use_container_width=True,
                     disabled=status != "paused"):
            ok, msg = _live_control("resume")
            (st.toast if ok else st.error)(msg)
            st.rerun()
        if b4.button("⏹ 停止", key="live_stop", use_container_width=True,
                     disabled=status not in {"running", "paused", "starting"}):
            ok, msg = _live_control("stop")
            (st.toast if ok else st.error)(msg)
            st.rerun()
        if server_dead:
            st.warning("⏹ 仿真已停止：SUMO 进程已退出，且服务端**不支持热重启**。"
                       "要再次观看实时画面，请重新运行 `t3_live_server.py --loop` 后刷新本页。")
        if b5.button("刷新状态", key="live_refresh", use_container_width=True):
            st.rerun()
        if b6.button("重载回放", key="live_reload", use_container_width=True,
                     disabled=not is_replay,
                     help="把回放切到最新一次运行（刚跑完一次仿真时点它）"):
            ok, msg = _live_reload(RUN_DIR)
            st.session_state["live_msg"] = msg
            st.session_state["live_ok"] = ok
            st.rerun()

        if is_replay:
            st.divider()
            _render_replay_source_picker(replay)

        if _map_reachable():
            iframe(MAP_URL, height=760)
            c_full, c_note = st.columns([1, 3])
            if c_full.link_button("⛶ 全屏观看", MAP_URL, use_container_width=True,
                                  help="在新标签页打开地图前端独占整页，按 F11 可铺满整个屏幕；"
                                       "看完切回本标签页，回放不会中断"):
                pass
            c_note.caption(f"画面由地图前端自行轮询 {LIVE_BASE}/api/state，无需刷新本页；"
                           f"地图地址 {MAP_URL}")
        else:
            st.info(f"实时服务已在跑，但地图前端没启动（{MAP_URL} 无响应）。"
                    "双击 `start_t3_map.bat` 或执行 `cd frontend/t3-map && npm run dev`。")
