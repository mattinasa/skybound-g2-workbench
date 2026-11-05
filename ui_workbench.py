"""T4 工作台控件：场景选择 / 需求参数 / 策略 / 校验拦截 / 结果导出。

职责边界（重要）：
    本模块只做三件事——收集参数、拼装指令、展示与导出。
    不启动 SUMO、不计算任何指标，所有仿真动作仍然走 app_chat.py -> agent 那条路。

挂载方式：
    app_chat.py 的 sidebar 中调用 render_workbench_sidebar()，
    并在 chat_input 处消费 st.session_state["pending_prompt"]。

数据来源（全部是仓库里已有的文件，不新增格式）：
    scenes/index.json            -> 场景清单
    scenes/<id>/scene.json       -> param_ranges / tls.strategies / 文件路径
    scenes/<id>/net.net.xml      -> 可选起终点边（from/to 下拉）
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import time
import zipfile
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
def validate_scene(scene: dict[str, Any], params: dict[str, Any]) -> list[tuple[str, str]]:
    """返回 [(level, message)]，level 取 'error' / 'warn' / 'ok'。"""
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
# 导出的内容
# --------------------------------------------------------------------------
def _run_artifacts() -> dict[str, bytes]:
    """收集 runs/session_chat 下的产物，键为展示名。"""
    artifacts: dict[str, bytes] = {}
    if not RUN_DIR.exists():
        return artifacts
    wanted = [
        ("指标原始记录 tripinfo.xml", "tripinfo.xml"),
        ("逐边数据 edgedata.xml", "edgedata.xml"),
        ("仿真配置 sim.sumocfg", "sim.sumocfg"),
        ("车流 routes.rou.xml", "routes.rou.xml"),
        ("路网 net.net.xml", "net.net.xml"),
        ("运行日志 sumo.run.log", "sumo.run.log"),
        ("交互日志 tti_log.json", "tti_log.json"),
    ]
    for label, name in wanted:
        path = RUN_DIR / name
        if path.exists():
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

    # ---- 需求参数 ----
    st.markdown("**② 需求参数**")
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

    edges = read_net_edges(_scene_file(scene, "net"))
    from_edge = to_edge = None
    if edges:
        options = ["（不指定）"] + edges
        from_edge = st.selectbox("起点边 from_edge", options, key=f"wb_from_{scene_id}")
        to_edge = st.selectbox("终点边 to_edge", options, key=f"wb_to_{scene_id}")
        from_edge = None if from_edge == "（不指定）" else from_edge
        to_edge = None if to_edge == "（不指定）" else to_edge

    # ---- 策略 ----
    st.markdown("**③ 信号策略**")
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
        st.caption("⚠️ 基线代码目前还没有把策略接到 RUN 步骤上，选择结果会写进指令和导出配置，"
                   "但要真正改变信号配时需等运行层支持。")
    else:
        st.caption("该场景未登记可选策略。")

    # ---- 生成指令 ----
    st.markdown("**④ 生成指令**")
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
        issues = validate_scene(scene, params)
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
    st.markdown("**⑤ 导出结果**")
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
