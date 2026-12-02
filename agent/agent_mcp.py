# agent/agent_mcp.py
"""
ChatSUMO Agent (MCP client side)

Responsibilities:
- Call the Planner to decide the next action (BUILD_NET / BUILD_ROUTES / RUN / ANALYZE / MODIFY / STOP)
- Call MCP tools through MCPUplink (tools exposed by Providers implemented with FastMCP/the official SDK)
- Update state (artifacts / KPI / history)
- Run to completion (with a max-step safety limit)

Dependencies:
- agent/state.py: AgentState, StepRecord, KPI
- agent/mcp_uplink.py: MCPUplink (provides .call(tool, args) -> dict)
- agent/llm_planner.py: decide_next_action(llm, state) -> dict
"""

from __future__ import annotations
import json
import os
import re
import inspect
import shutil
import xml.etree.ElementTree as ET
import asyncio
from pathlib import Path
from typing import Optional, Dict, Any

from agent.state import AgentState, StepRecord, KPI
from agent.llm_planner import decide_next_action
from agent.event_planner import TrafficEventPlannerAgent
from agent.scene_anchor import match_scene


# 用户原话里的车流率（veh/h）。必须带"辆/小时""veh/h""vph"这类单位，
# 否则 "仿真 600 秒" 里的 600 会被误当成流量。
_DEMAND_PATTERNS = (
    re.compile(r"(\d+(?:\.\d+)?)\s*(?:辆|台|车)\s*(?:/|每)\s*(?:小时|h)", re.I),
    re.compile(r"(\d+(?:\.\d+)?)\s*(?:vph|veh(?:s|icles?)?\s*(?:/|per)\s*h(?:our)?s?)", re.I),
    re.compile(r"每\s*(?:小时|h)\s*(\d+(?:\.\d+)?)\s*(?:辆|台|车)", re.I),
)


def demand_from_text(text: str) -> int | None:
    """从用户原话里抠出车流率；识别不到返回 None。

    模型偶尔会漏传 flows（代码里有 800 的默认值），或把"辆/小时"换算成
    发车间隔时算错。这里用原话做确定性兜底，避免演示时数字对不上。
    """
    if not text:
        return None
    for pattern in _DEMAND_PATTERNS:
        match = pattern.search(text)
        if match:
            value = float(match.group(1))
            if value > 0:
                return int(round(value))
    return None


def resolve_demand(explicit: Any, goal: str) -> tuple[int, str]:
    """定这次用多少车流，以及这个数是谁定的。

    返回 ``(veh/h, 来源)``，来源只有四种口径：
    - ``用户原话``：需求里写了流量。**即使模型给了同一个数，也算用户定的**
    - ``用户原话（覆盖模型参数）``：模型给的数与原话不一致，按原话纠正
    - ``模型参数`` / ``默认值 800``：原话没写流量，只能信模型或兜底

    为什么要单独区分"一致"这种情况：模型碰巧给对时若记成"模型参数"，
    面板上就会写"车流来源 模型参数"，演示时被问"300 是谁定的"答不上来。
    """
    requested = demand_from_text(goal or "")
    if requested is not None:
        if explicit is None or int(explicit) == requested:
            return requested, "用户原话"
        return requested, "用户原话（覆盖模型参数）"
    if explicit is not None:
        return int(explicit), "模型参数"
    return 800, "默认值 800"


# 用户原话里的仿真时长（秒）。"仿真 600 秒" 与 "300 辆/小时" 必须分开，
# 否则 600 会被当成流量、或者 300 会被当成时长。
_DURATION_PATTERNS = (
    re.compile(r"(\d+(?:\.\d+)?)\s*(?:秒|s(?![a-z])|sec(?:ond)?s?\b)", re.I),
    re.compile(r"(?:时长|持续|运行|仿真|simulate|run)\D{0,6}(\d+(?:\.\d+)?)", re.I),
)

# 口语里更常说「跑十分钟 / 5 min」，不认就会静默用默认 600 s，
# 用户以为改了其实没改。分钟统一乘 60 换算成秒。
_DURATION_MINUTE_PATTERNS = (
    re.compile(r"(\d+(?:\.\d+)?)\s*(?:分钟|分)\b", re.I),
    re.compile(r"(?:时长|持续|运行|仿真|跑|simulate|run)\D{0,6}(\d+(?:\.\d+)?)\s*(?:分钟|min(?:ute)?s?\b)", re.I),
    re.compile(r"(\d+(?:\.\d+)?)\s*min(?:ute)?s?\b", re.I),
)


def duration_from_text(text: str) -> float | None:
    """从用户原话里抠出仿真时长（秒）；识别不到返回 None。

    这个值会写进 cfg 的 <end>，是真正决定跑多久的参数——
    模型说"跑 600 秒"但 cfg 还是 600 的默认值时，用户改 300 就会静默失效。
    """
    if not text:
        return None
    # 顺序很重要：先认明确的「秒」，再认「分钟」，最后才是那种只有动词+数字的
    # 宽松写法。否则「仿真10分钟」会被宽松写法抢走，变成 10 秒。
    for pattern in _DURATION_PATTERNS[:1]:
        match = pattern.search(text)
        if match and float(match.group(1)) > 0:
            return float(match.group(1))
    for pattern in _DURATION_MINUTE_PATTERNS:
        match = pattern.search(text)
        if match and float(match.group(1)) > 0:
            return float(match.group(1)) * 60
    for pattern in _DURATION_PATTERNS[1:]:
        match = pattern.search(text)
        if match and float(match.group(1)) > 0:
            return float(match.group(1))
    return None


def tls_ids_in_net(net_path: str | None) -> list[str]:
    """路网里的信号灯 id；读不到返回空列表。

    地图回放需要逐秒灯色，而 fcd 只记车辆位置。cfg 里要给每个信号灯挂一个
    SaveTLSStates，否则对话跑完有车没灯。
    """
    if not net_path or not os.path.isfile(net_path):
        return []
    try:
        root = ET.parse(net_path).getroot()
    except (ET.ParseError, OSError):
        return []
    return [tl.get("id") for tl in root.findall("tlLogic") if tl.get("id")]



class ChatSUMOAgentMCP:
    """
    ChatSUMO Agent (calls Providers through MCP)
    - mcp: MCPUplink instance (already connected and indexed by tool)
    - llm: optional real LLM handle (passed to the planner); if omitted, a rule-based placeholder planner is used
    """

    def __init__(self, mcp, llm: Any | None = None) -> None:
        self.mcp = mcp
        self.llm = llm
        self.event_planner = TrafficEventPlannerAgent()

    def _should_pause_for_user(self, obs) -> bool:
        return isinstance(obs, dict) and obs.get("requires_user_input") is True
    
    async def step(self, state: AgentState) -> None:
        """
        Execute one "plan -> call -> observe -> record" step.
        """
        # 1) Let the Planner decide.
        plan = self.event_planner.decide_next_action(state)
        if plan is None:
            plan = decide_next_action(self.llm, state)
        if inspect.isawaitable(plan):          # Support async planners.
            plan = await plan                  # <- Important
        plan: Dict[str, Any] = plan or {}

        raw: str = plan.get("raw", "")
        action: str = plan.get("action", "STOP")
        params: Dict[str, Any] = plan.get("params", {}) or {}
        reason: str = plan.get("reason", "")
        decision = plan.get("decision", {}) or {}

        # 记录这一步是谁决策的：模型，还是模型不可用后的规则回退。
        # 不记的话界面上完全看不出来——之前就因此以为"没调用大模型"。
        if plan.get("planner"):
            state.context["planner"] = plan["planner"]
        if plan.get("planner_model"):
            state.context["planner_model"] = plan["planner_model"]
        if plan.get("planner_error"):
            state.context["planner_error"] = str(plan["planner_error"])[:300]

        # 用户说的是场景库里已有的场景，就别让模型现场造一张网
        action, params, anchored = self._anchor_scene(action, params, state)
        if anchored:
            reason = anchored
            decision = {"summary": anchored}

        # # Print the planner's decision before executing each step.
        print(f"[planner] raw={raw} | params={params}")

        ws = state.workspace
        os.makedirs(ws, exist_ok=True)

        obs: str = ""
        kpi: Optional[KPI] = None
        
        try:
            # 2) Call MCP tools according to the chosen action.
            if action == "BUILD_NET":
                net_path, attempts = await self._action_build_net(ws, params)
                state.artifacts.net = net_path
                obs = {"net": net_path, "attempts": attempts, "status": "ok"}

            elif action == "LOAD_SCENE":
                obs = await self._action_load_scene(params, state)

            elif action == "BUILD_ROUTES":
                if not state.artifacts.net:
                    raise RuntimeError("BUILD_ROUTES requires an existing net first")
                rou_path, cfg_path = await self._action_build_routes_and_cfg(
                    ws, state, params
                )
                state.artifacts.routes = rou_path
                state.artifacts.cfg = cfg_path
                obs = f"routes -> {rou_path}; cfg -> {cfg_path}"
                
            elif action == "RUN":
                if not state.artifacts.cfg:
                    raise RuntimeError("RUN requires an existing cfg first")
                run_info = await self._action_run(state, params)
                obs = run_info

            elif action == "ANALYZE":
                tripinfo = os.path.join(ws, "tripinfo.xml")
                mean_speed = await self._action_analyze_mean_speed(tripinfo)
                kpi = KPI(mean_speed=mean_speed)
                obs = f"KPI mean_speed={mean_speed:.3f}"
            
            elif action == "MODIFY":
                # You can extend more modify capabilities here as needed
                # (requires a sumo-traci provider):
                # - tls_set_program
                # - edge_set_speed
                # - remove_edge
                print(f"[agent] MODIFY with params={params}")
                modification = await self._action_modify(params, state)
                obs = modification

            elif action == "PLAN_SERIES":
                # 多轮实验：agent 只设计（哪些流量点），执行走 T5 确定性路径，
                # 不碰对话链路的 randomTrips 口径，保住「同参数可复现」。
                print(f"[agent] PLAN_SERIES with params={params}")
                obs = await self._action_plan_series(params, state)
            
            if kpi:
                state.last_kpi = kpi
                last = state.context.get("last_mean_speed")
                state.context["last_mean_speed"] = kpi.mean_speed
                if last is not None and abs(kpi.mean_speed - last) < 0.5:
                    # Append a STOP record.
                    state.last_kpi = kpi
                    state.history.append(StepRecord(
                        thought="KPI CONVERGED",
                        action="STOP", params={}, observation="delta<0.5s", kpi=kpi
                    ))
                    return

            elif action == "STOP":
                obs = "stopped by planner"

            # else:
            #     obs = f"unknown action: {action}"

        except Exception as e:
            obs = f"ERROR: {e}"

        # 3) Write to history.
        if self._should_pause_for_user(obs):
            # Do not continue with any fallback / next step here.
            # Just record the observation so the outer run loop can see a "paused" state.
            state.history.append(StepRecord(
                thought = "awaiting_user_input",
                action="STOP",
                params=params,
                observation=obs,
                kpi=None
            ))
            return state

        state.history.append(StepRecord(thought = reason, action=action, params=params, observation=obs, kpi=kpi))
        return state

    def _anchor_scene(
        self, action: str, params: Dict[str, Any], state: AgentState
    ) -> tuple[str, Dict[str, Any], str]:
        """把「用户说的是已有场景，模型却要现场建网」这一种改回来。

        只在还没有路网、模型选了 BUILD_NET 时介入：命中场景别名就换成
        LOAD_SCENE。用户真要一张新路网（「生成一个 3x3 网格」）时
        scene_anchor 不会命中，仍然照模型的意思建。
        """
        if action != "BUILD_NET" or state.artifacts.net:
            return action, params, ""

        hit = match_scene(state.goal)
        if hit is None:
            return action, params, ""

        scene_id, keyword = hit
        load_params: Dict[str, Any] = {"scene_id": scene_id}
        # 用户原话里的流量要一起带过去：只加载场景会用场景默认车流
        # （single_tls 是 2424 veh/h），和他说"300 辆/小时"就对不上。
        vph = demand_from_text(state.goal)
        if vph:
            load_params["vph"] = int(vph)
        return (
            "LOAD_SCENE",
            load_params,
            f'用户说的"{keyword}"对应预设场景 {scene_id}，直接加载，不现场建网',
        )


    async def run_until_done(
        self, state: AgentState, max_steps: int = 10
    ) -> AgentState:
        """
        Run step() repeatedly until STOP or the max step limit is reached.
        """
        for _ in range(max_steps):
            await self.step(state)
            if state.history and state.history[-1].action == "STOP":
                break
        return state

    # -------------------------
    # Private action handlers (invoked through MCP)
    # -------------------------

    async def _action_load_scene(self, params: Dict[str, Any], state: AgentState) -> Dict[str, Any]:
        """加载预设/导入场景包（V1 核心能力：对话可调用已有场景）。

        场景库位于 scenes/index.json，由 make_scene.py 维护。
        本动作不经过 MCP（纯文件操作），直接把场景三件套的绝对路径
        写入 state.artifacts，后续 BUILD_ROUTES / RUN / ANALYZE 照常工作。
        """
        scene_id = str(params.get("scene_id") or "").strip()
        if not scene_id:
            raise ValueError("LOAD_SCENE requires scene_id")

        index_path = Path(__file__).resolve().parent.parent / "scenes" / "index.json"
        if not index_path.is_file():
            raise RuntimeError(f"场景库不存在: {index_path}")
        index = json.loads(index_path.read_text(encoding="utf-8"))
        entries = index if isinstance(index, list) else index.get("scenes", [])

        scene = next((e for e in entries if str(e.get("id")) == scene_id), None)
        if scene is None:
            available = ", ".join(str(e.get("id")) for e in entries)
            raise ValueError(
                f"未知场景 '{scene_id}'。可用场景: {available or '（空）'}"
            )

        root = index_path.parent
        project_root = root.parent

        def _resolve(rel: Any) -> Optional[str]:
            if not rel:
                return None
            # 索引里的路径相对仓库根（scenes/xxx/...），也兼容相对 scenes/ 目录的写法
            for base in (project_root, root):
                path = (base / rel).resolve()
                if path.is_file():
                    return str(path)
            raise RuntimeError(f"场景 '{scene_id}' 缺少文件: {rel}")

        net_path = _resolve(scene.get("net"))
        routes_path = _resolve(scene.get("routes"))
        cfg_path = _resolve(scene.get("cfg"))

        # 场景包里的信号策略（scene.json tls.strategies）不该只躺在目录里：
        # cfg 没引用它时 SUMO 跑的是路网内嵌的出厂 static，actuated 等于摆设。
        # 这里按"actuated 优先"挑一个，挂进运行 cfg，并记进 context——
        # 之后 set_demand 重建 cfg 时也要原样带回去，否则策略又丢了。
        strategy_file, strategy_id = self._scene_tls_program(root, scene_id)

        # 场景只有 net+routes 没有 cfg（如 twin_junction / cross_test）：
        # 自动生成一份带 tripinfo 输出的配置，保证加载后一定能直接 RUN。
        # 一组交付的 cfg 只输出 summary，也走这里重新生成更保险。
        auto_cfg = False
        if cfg_path is None and net_path and routes_path:
            cfg_path = self._write_scene_cfg(
                scene, net_path, routes_path, state, extra_additional=[strategy_file] if strategy_file else []
            )
            auto_cfg = True
        elif cfg_path is not None:
            # 场景包里的 cfg 是冻结文件：复制到运行目录再改，绝不就地覆盖。
            cfg_path = self._copy_scene_cfg(
                cfg_path, net_path, routes_path, state,
                extra_additional=[strategy_file] if strategy_file else [],
            )

        state.artifacts.net = net_path
        state.artifacts.routes = routes_path
        state.artifacts.cfg = cfg_path
        state.context["loaded_scene"] = scene_id
        if strategy_file:
            state.context["scene_additional"] = [strategy_file]
            state.context["strategy"] = strategy_id

        # 对话里说"单路口场景，车流 300 辆/小时"：加载场景后要立刻按这句话重建车流，
        # 否则跑的是场景默认流量（2424），用户看到的数和他说的话对不上。
        demand_note = ""
        # 模型不一定把流量放进 params（它可能只说"加载场景"就把流量漏了），
        # 所以以用户原话为准：原话里给了 300 辆/小时就按 300 重建，
        # 没给才用场景默认值。
        want_vph = params.get("vph") or demand_from_text(getattr(state, "goal", "") or "")
        if want_vph:
            try:
                applied = await self._action_modify(
                    {"op": "set_demand", "vph": int(want_vph)}, state
                )
                if isinstance(applied, dict) and applied.get("status") == "ok":
                    routes_path = applied.get("routes") or routes_path
                    cfg_path = applied.get("cfg") or cfg_path
                    state.artifacts.routes = routes_path
                    state.artifacts.cfg = cfg_path
                    demand_note = f"，车流已按原话重建为 {int(want_vph)} veh/h"
                else:
                    demand_note = f"；车流重建未生效（{applied}）"
            except Exception as exc:  # 场景本身仍可跑，别因为改车流失败整条链路断掉
                demand_note = f"；车流重建失败（{exc}），仍用场景默认车流"

        if routes_path and cfg_path:
            suffix = "（配置已按场景默认参数自动生成，可直接 RUN）" if auto_cfg else "（含路由与配置，可直接 RUN）"
        elif net_path:
            suffix = "（缺路由，需先 BUILD_ROUTES）"
        else:
            suffix = "（缺路网，无法运行）"

        return {
            "status": "ok",
            "scene_id": scene_id,
            "name": scene.get("name"),
            "net": net_path,
            "routes": routes_path,
            "cfg": cfg_path,
            "cfg_auto_generated": auto_cfg,
            "has_tls": bool(scene.get("has_tls")),
            "message": f"场景 {scene_id} 已加载{suffix}{demand_note}",
        }

    def _write_scene_cfg(
        self,
        scene: Dict[str, Any],
        net_path: str,
        routes_path: str,
        state: AgentState,
        extra_additional: list[str] | None = None,
    ) -> str:
        """为只有 net+routes 的场景生成运行配置（含 tripinfo，指标可算）。"""
        defaults = (scene.get("default_params") or {}).get("run") or {}
        duration = defaults.get("duration_s", 600)
        # 用户说了"仿真 X 秒"就以原话为准，别让场景默认值压过去
        text_duration = duration_from_text(getattr(state, "goal", "") or "")
        if text_duration:
            duration = text_duration
        workspace = getattr(state, "workspace", None) or os.path.join("runs", "scene")
        os.makedirs(workspace, exist_ok=True)
        cfg_path = os.path.join(workspace, f"scene_{scene.get('id')}.sumocfg")
        self._ensure_local_net(net_path, workspace)
        tls_dump = self._tls_dump_file(net_path, workspace)
        additional_parts = [item for item in (extra_additional or []) if item]
        if tls_dump:
            additional_parts.append(tls_dump)
        additional = ""
        if additional_parts:
            joined = ",".join(os.path.abspath(p) for p in additional_parts)
            additional = f'\n        <additional-files value="{joined}"/>'
        cfg = f"""<?xml version="1.0" encoding="UTF-8"?>
<configuration>
    <input>
        <net-file value="{net_path}"/>
        <route-files value="{routes_path}"/>{additional}
    </input>
    <time>
        <begin value="0"/>
        <end value="{duration:g}"/>
    </time>
    <output>
        <tripinfo-output value="tripinfo.xml"/>
        <summary-output value="summary.xml"/>
        <edgedata-output value="edgedata.xml"/>
        <fcd-output value="fcd.xml"/>
    </output>
    <processing>
        <time-to-teleport value="300"/>
    </processing>
    <report>
        <no-step-log value="true"/>
    </report>
</configuration>
"""
        with open(cfg_path, "w", encoding="utf-8") as handle:
            handle.write(cfg)
        state.context["duration_s"] = float(duration)
        return cfg_path

    def _scene_tls_program(self, scenes_root: Path, scene_id: str) -> tuple[Optional[str], Optional[str]]:
        """从场景包的 scene.json 里挑一个信号策略文件。

        返回 (绝对路径, 策略 id)。挑法：有 actuated 用 actuated，否则取第一个。
        挑得出来但文件缺失时返回 (None, None)，不阻塞场景加载——
        这时 SUMO 自然退回路网内嵌的出厂配时，和改动前行为一致。
        """
        scene_json = scenes_root / scene_id / "scene.json"
        if not scene_json.is_file():
            return None, None
        try:
            data = json.loads(scene_json.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None, None
        strategies = ((data.get("tls") or {}).get("strategies")) or []
        if not strategies:
            return None, None
        chosen = next(
            (s for s in strategies if str(s.get("id")) == "actuated"), strategies[0]
        )
        rel = chosen.get("file")
        if not rel:
            return None, None
        path = (scenes_root / scene_id / rel).resolve()
        if not path.is_file():
            return None, None
        return str(path), str(chosen.get("id") or "")

    def _copy_scene_cfg(
        self,
        cfg_path: str,
        net_path: str | None,
        routes_path: str | None,
        state: AgentState,
        extra_additional: list[str] | None = None,
    ) -> str:
        """把冻结的场景 cfg 复制到运行目录，并使用绝对路径指向场景的路网/路由。

        直接沿用场景里的 cfg 会让后续 MODIFY（如 tls_optimize_and_apply）就地改写
        场景包，破坏"场景冻结"的约定；复制后场景目录保持只读。
        """
        workspace = getattr(state, "workspace", None) or os.path.join("runs", "scene")
        os.makedirs(workspace, exist_ok=True)
        target = os.path.join(workspace, "sim.sumocfg")
        try:
            tree = ET.parse(cfg_path)
        except Exception:  # noqa: BLE001 - 解析失败就退回原文件，不阻塞加载
            return cfg_path

        root = tree.getroot()
        for tag, value in (("net-file", net_path), ("route-files", routes_path)):
            if not value:
                continue
            el = root.find(".//" + tag)
            if el is not None:
                el.set("value", os.path.abspath(value))

        # 输出落到运行目录，避免往场景包里写文件；
        # 三项都要"缺则补、有则改"，否则场景 cfg 只写 summary 时，
        # 对话跑完没有 tripinfo（指标算不出）、也没有 fcd（地图画不出）。
        outputs = root.find("output")
        if outputs is None:
            outputs = root.find("report")
        if outputs is None:
            outputs = ET.SubElement(root, "output")
        for tag, name in (
            ("tripinfo-output", "tripinfo.xml"),
            ("summary-output", "summary.xml"),
            ("edgedata-output", "edgedata.xml"),
            ("fcd-output", "fcd.xml"),
        ):
            el = outputs.find(tag)
            if el is None:
                el = outputs.find(f".//{tag}")
            if el is None:
                el = ET.SubElement(outputs, tag)
            el.set("value", os.path.join(workspace, name))

        # 场景 cfg 里的 additional-files 是相对场景目录写的，复制到运行目录后
        # 这些相对路径会失效（灯色程序就丢了）；这里统一转绝对路径再追加信号导出。
        additional_el = root.find(".//additional-files")
        self._ensure_local_net(net_path, workspace)
        scene_dir = os.path.dirname(os.path.abspath(cfg_path))
        entries: list[str] = []
        if additional_el is not None:
            for item in (additional_el.get("value") or "").split(","):
                item = item.strip()
                if not item:
                    continue
                entries.append(item if os.path.isabs(item) else os.path.abspath(os.path.join(scene_dir, item)))
        # 场景的信号策略文件（如 tls_actuated.add.xml）：cfg 没引用它时 SUMO
        # 跑的是路网内嵌的出厂配时，策略等于摆设。这里补挂上。
        for item in extra_additional or []:
            item_abs = os.path.abspath(item)
            if item_abs not in entries:
                entries.append(item_abs)
        tls_dump = self._tls_dump_file(net_path, workspace)
        if tls_dump and tls_dump not in entries:
            entries.append(tls_dump)
        if entries:
            if additional_el is None:
                input_el = root.find("input")
                if input_el is None:
                    input_el = ET.SubElement(root, "input")
                additional_el = ET.SubElement(input_el, "additional-files")
            additional_el.set("value", ",".join(entries))

        # 用户说了"仿真 X 秒"就改 cfg 的 end：场景包里冻结的时长不该压过用户原话
        text_duration = duration_from_text(getattr(state, "goal", "") or "")
        if text_duration:
            time_el = root.find("time")
            if time_el is None:
                time_el = ET.SubElement(root, "time")
            end_el = time_el.find("end")
            if end_el is None:
                end_el = ET.SubElement(time_el, "end")
            end_el.set("value", str(int(text_duration)))
            state.context["duration_s"] = float(text_duration)

        ET.indent(root)
        tree.write(target, encoding="utf-8", xml_declaration=True)
        return target

    def _ensure_local_net(self, net_path: str | None, workspace: str) -> Optional[str]:
        """把路网复制一份到运行目录。

        地图回放（t3_replay_server）是在运行目录里 glob ``*.net.xml`` 找路网的，
        只把绝对路径写进 cfg 它看不到，于是"指标有数、地图空白"。
        这份拷贝只服务回放，指标与仿真仍用场景原文件。
        """
        if not net_path or not os.path.isfile(net_path):
            return None
        target = os.path.join(workspace, os.path.basename(net_path))
        if os.path.abspath(target) == os.path.abspath(net_path):
            return target
        try:
            if not os.path.exists(target) or os.path.getmtime(net_path) > os.path.getmtime(target):
                shutil.copy2(net_path, target)
        except OSError:
            return None
        return target

    def _tls_dump_file(self, net_path: str | None, workspace: str) -> Optional[str]:
        """给路网里的每个信号灯挂一个 SaveTLSStates，导出 tls_states.xml。

        fcd 只记车辆位置，不带灯色；地图回放要同时看到车和灯。
        场景没有信号灯时不生成这个文件（返回 None），也不影响运行。
        """
        ids = tls_ids_in_net(net_path)
        if not ids:
            return None
        path = os.path.join(workspace, "tls_dump.add.xml")
        events = "\n".join(
            f'    <timedEvent type="SaveTLSStates" source="{tid}" dest="tls_states.xml"/>'
            for tid in ids
        )
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(
                f'<?xml version="1.0" encoding="UTF-8"?>\n<additional>\n{events}\n</additional>\n'
            )
        return path

    async def _action_build_net(self, out_dir: str, params: Dict[str, Any]) -> tuple[str, int]:
        """
        Build a network (prefer OSM, otherwise roundabout).
        Required MCP tools:
          - build_net_from_osm(osm_path, out_dir) -> {net}
          - or build_net_from_roundabout(radius, lanes, out_dir) -> {net}
        """
        typ = params.get("type", "build_from_realworld")
        last_res: Dict[str, Any] = {}

        for attempt in range(1, 4):
            if typ == "roundabout":
                radius = int(params.get("radius", 35))
                lanes = int(params.get("lanes", 1))
                res = await self.mcp.call(
                    "build_net_from_roundabout",
                    {"radius": radius, "lanes": lanes, "out_dir": out_dir},
                )
            else:
                city_name = params.get("city_name", "UnknownCity")
                volume = int(params.get("volume"))
                distance_miles = float(params.get("distance_miles"))
                print(
                    f"[agent] Building net from OSM for city={city_name}, "
                    f"volume={volume}, distance_miles={distance_miles}, attempt={attempt}"
                )
                res = await self.mcp.call(
                    "build_from_realworld",
                    {
                        "city_name": city_name,
                        "volume": volume,
                        "distance_miles": distance_miles,
                        "out_dir": out_dir,
                    },
                )

            last_res = res or {}
            net = last_res.get("net") or (last_res.get("artifacts") or {}).get("net")
            if net and os.path.isfile(net):
                return net, attempt

        missing_net = last_res.get("net")
        raise RuntimeError(
            f"BUILD_NET failed after 3 attempts: network file not found: {missing_net or last_res}"
        )

    async def _action_build_routes_and_cfg(
        self, out_dir: str, state: AgentState, params: Dict[str, Any]
    ) -> tuple[str, str]:
        """
        Builds routes (Random OR Flow) and then generates the SUMO configuration.
        """
        mode = params.get("mode", "random")  # Default to 'random' if not specified
        routes_path = ""
        # 本次实际用了多少车流、谁定的——写进 state 供统一出口对账
        demand_info: Dict[str, Any] = {"vph": None, "source": "未指定"}

        # --- OPTION A: Specific Traffic Flow ---
        if mode == "flow":
            from_edge = params.get("from_edge")
            to_edge = params.get("to_edge")
            vph = int(params.get("vph", 1000))
            
            if not from_edge or not to_edge:
                raise ValueError("Mode 'flow' requires 'from_edge' and 'to_edge' parameters.")

            # Call your new Traffic Generator Provider
            # (Ensure 'provider_traffic_generator.py' is added to PROVIDERS in app_chat.py)
            res_flow = await self.mcp.call(
                "generate_flow_route",
                {
                    "net_path": state.artifacts.net,
                    "from_edge": from_edge,
                    "to_edge": to_edge,
                    "vph": vph,
                    "route_output_path": out_dir
                }
            )
            if res_flow.get("success") is False:
                raise RuntimeError(f"Flow generation failed: {res_flow.get('error')}")
            
            routes_path = os.path.join(out_dir, "routes.rou.xml")
            demand_info = {"vph": vph, "source": "flow 模式的 OD 流量"}
            print(f"[agent] Generated specific flow routes: {routes_path}")

        # --- OPTION B: Random Background Traffic (Default) ---
        else:
            explicit = params.get("flows")
            flows, source = resolve_demand(explicit, getattr(state, "goal", "") or "")
            if source.startswith("用户原话"):
                if explicit is None:
                    print(f"[agent] 模型未给车流参数，按用户原话取 {flows} veh/h")
                elif int(explicit) != flows:
                    print(f"[agent] 车流参数修正：模型给 {explicit} veh/h，用户原话 {flows} veh/h，取原话")
                else:
                    print(f"[agent] 车流 {flows} veh/h（用户原话与模型参数一致，来源记用户原话）")
            demand_info = {"vph": flows, "source": source}
            
            # Call the existing Random Builder Provider
            res_rou = await self.mcp.call(
                "build_routes_random",
                {
                    "net": state.artifacts.net,
                    "flows": flows,
                    "out_dir": out_dir,
                },
            )
            routes_path = res_rou.get("routes")
            if not routes_path:
                raise RuntimeError(f"Random route generation failed: {res_rou}")
            print(f"[agent] Generated random routes: {routes_path}")

        # --- COMMON STEP: Write the .sumocfg file ---
        # This ensures that whether we used Random or Flow, we get a valid config to RUN.
        net_abs = os.path.abspath(state.artifacts.net)
        rou_abs = os.path.abspath(routes_path)
        tripinfo_abs = os.path.abspath(os.path.join(out_dir, "tripinfo.xml"))
        # 地图回放要在运行目录里找到路网，先复制一份过去
        self._ensure_local_net(state.artifacts.net, out_dir)

        # 时长：原话里的"仿真 X 秒"优先，其次沿用上一轮，最后才是 600。
        # 之前完全不传 end，导致用户改时长会静默失效（cfg 永远跑 600 秒）。
        duration = duration_from_text(getattr(state, "goal", "") or "")
        if duration is None:
            duration = state.context.get("duration_s") or 600

        res_cfg = await self.mcp.call(
            "write_sumocfg",
            {
                "net": net_abs,
                "routes": rou_abs,
                "options": {
                    "out_dir": out_dir,
                    "cfg_path": os.path.join(out_dir, "sim.sumocfg"),
                    "tripinfo_output": tripinfo_abs,
                    # 地图回放要的两项产物（只多记日志，不影响指标）
                    "fcd_output": os.path.abspath(os.path.join(out_dir, "fcd.xml")),
                    "summary_output": os.path.abspath(os.path.join(out_dir, "summary.xml")),
                    "tls_ids": tls_ids_in_net(state.artifacts.net),
                    "end": int(duration),
                    # LOAD_SCENE 时记录的场景信号策略文件（如 tls_actuated.add.xml）：
                    # write_sumocfg 是整份重写 cfg 的，不显式带上就会把策略挤掉，
                    # 信号退回路网内嵌的出厂 static——数字上看不出来，对照实验全废。
                    "additional_files": state.context.get("scene_additional") or [],
                },
            },
        )
        cfg = res_cfg.get("cfg")
        if not cfg:
            raise RuntimeError(f"WRITE_CFG failed: {res_cfg}")

        # 统一出口要用：这次到底按多少流量、多久跑的
        state.context["demand"] = demand_info
        state.context["duration_s"] = float(duration)

        return routes_path, cfg

    async def _action_run(
        self, state: AgentState, params: Dict[str, Any]
    ) -> Dict[str, Any]:
        """
        Run the simulation.
        Required MCP tools:
          - run(cfg_path, gui, step_limit, outputs) -> {artifacts: {...}}
        """
        step_limit = int(params.get("steps", 1800))
        # 默认不开 SUMO GUI：对话演示靠页面里的地图回放看车，
        # 弹窗会挡住页面、在没有图形环境的机器上还会直接失败。
        # 想看原生窗口时，跟助手说"用 GUI 跑"由模型传 gui=true。
        gui = bool(params.get("gui", False))
        res_run = await self.mcp.call(
            "run",
            {
                "cfg_path": state.artifacts.cfg,
                "gui": gui,
                "step_limit": step_limit,
                "outputs": ["tripinfo"],
                "event_specs": state.context.get("pending_event_specs") or [],
            },
            timeout=max(600.0, float(step_limit) * 0.5),  # Increase if needed.
        )
        state.context["last_run"] = res_run
        state.context["pending_event_specs"] = []
        return res_run

    async def _action_analyze_mean_speed(self, tripinfo_path: str) -> float:
        """
        Read mean speed.
        Required MCP tools:
          - tripinfo_mean_speed(path) -> {value: float}
        """
        res = await self.mcp.call("tripinfo_mean_speed", {"path": tripinfo_path})
        val = res.get("value")
        if val is None:
            raise RuntimeError(f"ANALYZE failed: {res}")
        return float(val)

    async def _action_plan_series(self, params: Dict[str, Any], state: AgentState) -> Dict[str, Any]:
        """执行多轮流量实验（P1 内核）。全跑完才返回，obs 里带结论与边界。"""
        import asyncio

        from agent.experiment_series import normalize_spec, run_series

        try:
            # planner 漏了 scene_id 时先按用户原话锚定，实在没有才落默认场景
            if not str((params or {}).get("scene_id") or "").strip():
                hit = match_scene(state.goal)
                if hit:
                    params = dict(params or {})
                    params["scene_id"] = hit[0]
            spec = normalize_spec(params, state.goal)
            doc = await asyncio.to_thread(run_series, spec)
        except Exception as exc:  # 未知场景 / 需求配对失败等都归为 error obs
            return {"status": "error", "error": str(exc)[:500]}
        conclusion = doc.get("conclusion", {})
        rows = doc.get("rows", [])
        return {
            "status": "ok",
            "series_json": doc.get("series_json"),
            "values": spec["values"],
            "rows_summary": [
                {
                    "vph": r["vph"],
                    "mean_speed_ms": r["mean_speed_ms"],
                    "avg_waiting_time_s": r["avg_waiting_time_s"],
                    "avg_travel_time_s": r["avg_travel_time_s"],
                    "vehicles_completed": r["vehicles_completed"],
                }
                for r in rows
            ],
            "finding": conclusion.get("finding"),
            "boundary": conclusion.get("boundary"),
        }

    async def _action_modify(self, params: Dict[str, Any], state: AgentState) -> str:
        """
        Modify the scenario (example operations based on sumo-traci).
        Supported MCP tools depend on your provider_sumo_traci.py implementation:
          - tls_set_program(tls_id, program_xml) -> {}
          - edge_set_speed(edge_id, vmax) -> {}
          - veh_reroute(vehicle_ids[], via_edges[]) -> {}
        """
        # Decide the concrete operation from params.route; this is a simple dispatch example.
        op = params.get(
            "op"
        )  # e.g. "edge_set_speed" / "tls_set_program" / "remove_edge"
        if not op:
            return "modify: no-op (no 'op' provided)"

        if op == "edge_set_speed":
            # 注意：providers 里目前没有实现这个 MCP 工具（上游遗留）。
            # 给出明确提示而不是让 mcp.call 抛 "tool not found"。
            return (
                "modify: edge_set_speed 尚未实现（provider 缺少该工具）。"
                "请改用 remove_edge 或 tls_set_program，或等 T3/T5 添加 TraCI 限速工具。"
            )
            # 实现后恢复以下调用（需要 edge_set_speed(edge_id, vmax) 签名的 provider）：
            # edge_id = params.get("edge_id")
            # vmax = params.get("vmax")
            # if not edge_id or vmax is None:
            #     raise ValueError("edge_set_speed requires edge_id and vmax")
            # await self.mcp.call(
            #     "edge_set_speed", {"edge_id": edge_id, "vmax": float(vmax)}
            # )
            # return f"edge_set_speed({edge_id} -> {vmax})"

        if op == "tls_set_program":
            tls_id = params.get("tls_id")
            program_xml = params.get("program_xml")
            if not tls_id or not program_xml:
                raise ValueError("tls_set_program requires tls_id and program_xml")
            if not state.artifacts.cfg:
                raise RuntimeError("tls_set_program requires an existing cfg first")
            await self.mcp.call(
                "tls_set_program",
                {
                    "cfg_path": state.artifacts.cfg,
                    "tls_id": tls_id,
                    "program_xml": program_xml,
                },
            )
            return f"tls_set_program({tls_id})"

        if op == "remove_edge":
            edge_id = params.get("edge_id")
            volume = int(params.get("volume", 800))
            if not edge_id:
                raise ValueError("remove_edge requires edge_id")
            print(state.artifacts.net)
            res = await self.mcp.call(
                "remove_edge",
                {"net_path": state.artifacts.net, "edge_id": edge_id, "volume": volume}
            )
            return res

        if op == "inject_leading_vehicle_slowdown":
            road_name = params.get("road_name")
            edge_id = params.get("edge_id")
            trigger_time_s = params.get("trigger_time_s")
            duration_s = params.get("duration_s")
            target_speed_mps = params.get("target_speed_mps", 0.2)
            if not edge_id:
                raise ValueError("inject_leading_vehicle_slowdown requires edge_id")
            if trigger_time_s is None or duration_s is None:
                raise ValueError(
                    "inject_leading_vehicle_slowdown requires trigger_time_s and duration_s"
                )

            event_spec = {
                "type": "leading_vehicle_slowdown",
                "road_name": str(road_name or edge_id),
                "edge_id": str(edge_id),
                "trigger_time_s": float(trigger_time_s),
                "duration_s": float(duration_s),
                "target_speed_mps": float(target_speed_mps),
            }
            pending_specs = list(state.context.get("pending_event_specs") or [])
            pending_specs.append(event_spec)
            state.context["pending_event_specs"] = pending_specs
            state.pending_modification = True
            state.last_mod_op = op
            state.last_mod_target = str(edge_id)
            return {
                "status": "scheduled",
                "event": event_spec,
                "message": (
                    f"Scheduled slowdown on selected edge {edge_id} at "
                    f"{trigger_time_s}s for {duration_s}s"
                ),
            }

        if op in ("set_demand", "set_flow", "set_flow_vph", "rebuild_routes", "set_traffic"):
            # 模型常用这些别名表达"改车流"，统一落到重建车流，别再让它撞 unknown op。
            vph = params.get("vph") or params.get("flows") or params.get("volume")
            if vph is None:
                vph = demand_from_text(getattr(state, "goal", "") or "")
            if vph is None:
                return (
                    "modify: set_demand 需要 vph（veh/h）；模型没给，用户原话里也没有"
                    "可识别的车流数字（要带「辆/小时」「veh/h」单位）"
                )
            if not state.artifacts.net:
                raise RuntimeError("set_demand requires a network first")
            routes_path, cfg_path = await self._action_build_routes_and_cfg(
                str(state.workspace), state, {"mode": "random", "flows": int(vph), "seed": params.get("seed", 42)}
            )
            state.artifacts.routes = routes_path
            state.artifacts.cfg = cfg_path
            return {
                "status": "ok",
                "vph": int(vph),
                "routes": routes_path,
                "cfg": cfg_path,
                "message": f"车流已重建为 {int(vph)} veh/h",
            }

        if op == "build_net":
            # 兜底：LLM 在 BUILD_NET 失败后常改用 MODIFY op=build_net 重试，
            # 这里复用 BUILD_NET 的处理逻辑，避免 unknown op 导致链路中断。
            ws = str(state.workspace)
            os.makedirs(ws, exist_ok=True)
            net_path, attempts = await self._action_build_net(ws, params)
            state.artifacts.net = net_path
            return {
                "status": "ok",
                "net": net_path,
                "attempts": attempts,
                "message": f"network rebuilt via MODIFY build_net (attempt {attempts}/3)",
            }

        if op == "tls_optimize_and_apply":
            # 信号配时优化并应用：provider 已实现（比例分配绿信比）。
            # 注意提示词里参数名是 tls_id，provider 签名是 tl_id，这里做映射。
            tl_id = params.get("tl_id") or params.get("tls_id")
            if not tl_id:
                raise ValueError("tls_optimize_and_apply requires tls_id (or tl_id)")
            if not state.artifacts.cfg:
                raise RuntimeError("tls_optimize_and_apply requires an existing cfg first")
            payload: Dict[str, Any] = {
                "cfg_path": state.artifacts.cfg,
                "tl_id": str(tl_id),
            }
            for key in ("cycle", "min_split", "offset", "route_path", "phase_edge_groups", "demands"):
                if params.get(key) is not None:
                    payload[key] = params[key]
            return await self.mcp.call("tls_optimize_and_apply", payload)

        if op == "veh_reroute":
            # provider 目前没有改道工具（上游遗留），不要让它中断整条链路。
            return (
                "modify: veh_reroute 尚未实现（provider 缺少该工具）。"
                "可改用 remove_edge 改变路网，或先跑完再分析。"
            )

        # Unknown modification operation.
        return f"modify: unknown op '{op}'"

    async def _maybe_confirm(self, question: str) -> None:
        """
        Uses optional self.confirm(question)->bool (async or sync).
        If confirm hook not installed, proceed silently.
        """
        confirm_fn = getattr(self, "confirm", None)
        if confirm_fn is None:
            return
        ok = await confirm_fn(question) if asyncio.iscoroutinefunction(confirm_fn) else confirm_fn(question)
        if not ok:
            raise RuntimeError("User declined the step.")
