"""T4 工作台控件：场景选择 / 需求参数 / 策略 / 校验拦截 / 运行 / 结果导出。

职责边界（重要）：
    本模块只做三件事——收集参数、拼装指令或直接调用 T5 执行层、展示与导出。
    仿真本身走两条明确的路径之一：
      · ⚡ T5 直跑：ui_workbench -> t5.service -> SUMO -> result.json（不消耗 LLM）
      · 💬 对话 Agent：ui_workbench 拼指令 -> app_chat 的 chat_turn -> MCP -> SUMO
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
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any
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


# T3 的两个服务（可用环境变量覆盖，便于换端口/换机器）
LIVE_BASE = os.environ.get("T3_LIVE_BASE", "http://127.0.0.1:8765")
MAP_URL = os.environ.get("T3_MAP_URL", "http://127.0.0.1:5180")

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
            issues.append(("error", "场景缺 entry_edges / exit_edges，T5 无法生成需求。"))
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
        return False, f"t5 执行层不可用：{_T5_IMPORT_ERROR}"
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
        "label": f"T5 · {scene_id}",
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
                data = t5_service.run_compare(scene_id, vph=vph, duration=duration, seed=seed)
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
    st.session_state["t5_result"] = result
    st.session_state["t5_comparison"] = data
    st.session_state["t5_note"] = note
    st.session_state["t5_error"] = None
    st.session_state["workbench_settings"] = settings
    st.session_state["active_run_settings"] = settings

    merged = dict(st.session_state.get("dashboard_metrics") or {})
    merged.update(t5_service.dashboard_patch(result, merged))
    st.session_state["dashboard_metrics"] = merged
    st.session_state["latest_scenario"] = _snapshot_from_result(result, settings)
    st.rerun()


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
            }
        )
    return table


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

    st.markdown("### 📊 本次运行结果（T5 引擎）")
    st.caption(
        f"场景 `{meta.get('scene_id')}`　策略 `{params.get('strategy') or '默认'}`　"
        f"流量 {params.get('vph')} veh/h（每进口 {params.get('vph_per_approach')}）　"
        f"时长 {params.get('duration_s')} s　种子 {params.get('seed')}　"
        f"输出 `{result.get('_out_dir')}`"
    )
    if st.session_state.get("t5_note"):
        st.caption(st.session_state["t5_note"])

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

    if comparison:
        st.markdown("**策略对比（同一需求、同一时长、同一随机种子）**")
        st.dataframe(_comparison_rows(comparison), use_container_width=True, hide_index=True)
        best = max(comparison.get("rows") or [], key=lambda r: r.get("mean_speed_ms") or 0)
        st.caption(f"基准：`{comparison.get('baseline')}`　速度最高：`{best.get('strategy')}`。"
                   "百分比为相对第一个策略的变化，等待下降 / 速度上升即为改善。")

    downloads = st.columns(4)
    downloads[0].download_button(
        "⬇ result.json",
        data=json.dumps(result, ensure_ascii=False, indent=2).encode("utf-8"),
        file_name="result.json",
        mime="application/json",
        use_container_width=True,
    )
    downloads[1].download_button(
        "⬇ 指标 CSV",
        data=_result_csv(result),
        file_name=f"t5_{meta.get('scene_id')}.csv",
        mime="text/csv",
        use_container_width=True,
    )
    if comparison:
        downloads[2].download_button(
            "⬇ compare.json",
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
        "📦 打包全部产物",
        data=exports,
        file_name=f"t5_{meta.get('scene_id')}.zip",
        mime="application/zip",
        use_container_width=True,
        disabled=not artifacts,
    )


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
def render_workbench_sidebar() -> None:
    st.markdown("### 🎛️ 工作台")

    scenes = load_scene_index()
    if not scenes:
        st.warning("没找到 scenes/index.json，场景清单为空。")
        return

    labels = {f"{s.get('name') or s['id']}  ({s['id']})": s["id"] for s in scenes}
    picked_label = st.selectbox("① 选择场景", list(labels), key="wb_scene_label")
    scene_id = labels[picked_label]
    scene = load_scene_meta(scene_id)

    if scene.get("description"):
        st.caption(scene["description"])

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
        format_func=lambda k: "⚡ T5 直跑" if k == "t5" else "💬 对话 Agent",
        label_visibility="collapsed",
    )
    if engine == "t5":
        st.caption("T5：读 scene.json 的进出口边自动生成需求 → duarouter → SUMO → result.json。"
                   "不消耗大模型额度，指标口径与验收一致。")
        if run_hint:
            st.caption(run_hint)
    else:
        if not t5_ok and t5_reason:
            st.caption(f"⚠️ 该场景不能直跑：{t5_reason}")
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
        st.caption(f"T5 按场景声明的进出口自动配对，{params['vph']} veh/h 为全网总量，均分到各进口。")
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
            st.caption("T5 会把选中的策略作为 additional 文件挂进本次 cfg；"
                       "点「两条策略对比」时两条策略严格同需求、同种子。")
        else:
            st.caption("⚠️ 对话链路目前还没有把策略接到 RUN 步骤上，选择结果只写进指令和导出配置。")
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
        if col_cmp.button("🔀 两条策略对比", use_container_width=True,
                          disabled=not can_compare, key=f"wb_t5_cmp_{scene_id}",
                          help="一次跑完场景声明的全部策略并产出 compare.json" if can_compare
                          else "该场景声明的策略少于 2 个，无法对比"):
            execute_t5_run(scene_id, scene, params, strategy, compare=True)
        st.caption("结果出现在主区「本次运行结果」，与顶部指标卡、导出区共用同一份 result.json。")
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
            st.error("🚨 共发现 %d 个错误\n\n" % len(errors) + "\n".join(f"- {m}" for m in errors))
        elif warns:
            st.warning("校验通过，但有 %d 条提醒\n\n" % len(warns) + "\n".join(f"- {m}" for m in warns))
        else:
            st.success("🎉 校验完美通过")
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
            "⬇ 下载该文件",
            data=artifacts[choice],
            file_name=choice.split(" ")[-1],
            use_container_width=True,
        )
        st.download_button(
            "📦 打包下载（产物 + config.json）",
            data=_zip_all(artifacts, settings),
            file_name=f"chatsumo_{scene_id}.zip",
            mime="application/zip",
            use_container_width=True,
        )
    st.download_button(
        "🧾 下载配置快照 config.json",
        data=settings,
        file_name="config.json",
        mime="application/json",
        use_container_width=True,
    )

    # ---- 坏样本自测 ----
    with st.expander("🧪 用坏样本测错误提示"):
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
                st.error("🚨 车流引用了路网中不存在的边：" + "、".join(sorted(missing)[:5]))
            else:
                st.success("🎉 边 id 全部有效")
            st.caption(f"已保存到 {tmp_path}")


# --------------------------------------------------------------------------
# T3 实时图层：iframe 嵌入 + 运行控制（start / pause / resume / stop / 切场景）
# 接口约定见 T3 交接文档（2026-11-05）：
#   GET /api/state                          -> {ok, state:{...}}
#   GET /api/scene?scene=<id>               -> 切场景，状态变 ready，需再 start
#   GET /api/control?action=start|pause|resume|stop
# --------------------------------------------------------------------------
LIVE_SUPPORTED_SCENES = {"single_tls", "single_test"}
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
        hint = "（若提示 Unknown control action，说明本地 t3_live_server.py 是旧版，找 T3 要最新文件）"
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
                   "本地 t3_live_server.py 可能是旧版，找 T3 要支持 /api/scene?scene=<id> 的新版。")


def _selected_scene_id() -> str | None:
    """读工作台当前选中的场景 id（侧边栏未渲染时返回 None）。"""
    picked = st.session_state.get("wb_scene_label")
    if not picked:
        return None
    for s in load_scene_index():
        if f"{s.get('name') or s['id']}  ({s['id']})" == picked:
            return s["id"]
    return None


def _map_reachable(timeout: float = 2.0) -> bool:
    try:
        return requests.get(MAP_URL, timeout=timeout).ok
    except requests.RequestException:
        return False


def render_live_map_panel() -> None:
    """把 T3 的 Canvas 地图嵌进工作台，并提供启动/暂停/继续/停止。"""
    state = _live_state()

    with st.expander("🛰️ 实时车辆与信号（T3 图层）", expanded=True):
        if state is None:
            st.warning("T3 实时服务未启动。先在项目根目录跑：\n\n"
                       "`.venv\\Scripts\\python.exe t3_live_server.py --loop`\n\n"
                       "再双击 `start_t3_map.bat`（或 `cd frontend/t3-map && npm run dev`），然后刷新本页。")
            return

        status = state.get("status", "unknown")
        status_cn = _LIVE_STATUS_CN.get(status, status)
        sel_scene = _selected_scene_id()
        live_scene = state.get("scene_id")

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
        unsupported = bool(sel_scene and sel_scene not in LIVE_SUPPORTED_SCENES)
        if unsupported:
            st.info(f"T3 的实时图层目前只支持 `single_tls` / `single_test`，"
                    f"你选的 `{sel_scene}` 无法显示动态画面（指标运行不受影响）。")
        elif sel_scene and live_scene and live_scene != sel_scene:
            st.warning(f"地图当前运行 `{live_scene}`，与你选的 `{sel_scene}` 不一致——"
                       "点「▶ 启动」会自动切到你所选场景。")

        b1, b2, b3, b4, b5 = st.columns(5)
        # 实测（2026-11-05）：stop 后服务端 start 会返回
        # "仿真已停止，请重新启动 t3_live_server.py"——不可热重启。
        server_dead = status == "stopped"
        if b1.button("▶ 启动", key="live_start", use_container_width=True,
                     type="primary", disabled=unsupported or server_dead):
            if sel_scene:
                ok, msg = _live_switch_scene(sel_scene)
                (st.toast if ok else st.warning)(msg)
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
        if b5.button("🔄 刷新状态", key="live_refresh", use_container_width=True):
            st.rerun()

        if _map_reachable():
            iframe(MAP_URL, height=520)
            st.caption(f"画面由 T3 前端自行轮询 {LIVE_BASE}/api/state，无需刷新本页；"
                       f"地图地址 {MAP_URL}")
        else:
            st.info(f"实时服务已在跑，但地图前端没启动（{MAP_URL} 无响应）。"
                    "双击 `start_t3_map.bat` 或执行 `cd frontend/t3-map && npm run dev`。")
