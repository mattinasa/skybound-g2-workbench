from __future__ import annotations
import os, json, re, asyncio
from typing import Dict, Any, Optional
from agent.network_rag import format_network_context_for_prompt
try:
    from openai import AsyncOpenAI
except ImportError:  # pragma: no cover - fallback for local envs without openai
    AsyncOpenAI = None  # type: ignore

# -------- OpenAI configuration --------
OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "gpt-5.1-codex-mini")
OPENAI_BASE_URL = os.environ.get("OPENAI_BASE_URL")
TIMEOUT_S = float(os.environ.get("OPENAI_TIMEOUT", "30"))

# Allowed actions (kept in sync with agent_mcp.py)
ALLOWED_ACTIONS = {
    "BUILD_NET": {
        "type": "object",
        "required": [],
        "properties": {
            "type": {
                "enum": ["build_from_realworld", "roundabout"],
                "default": "build_from_realworld",
            },
            "city_name": {"type": "string"},
            "distance_miles": {"type": "integer"},
            "volume": {"type": "integer"},
        },
    },
    "LOAD_SCENE": {
        "type": "object",
        "required": ["scene_id"],
        "properties": {
            "scene_id": {"type": "string"},
        },
    },
    "BUILD_ROUTES": {
        "type": "object",
        "required": ["mode"],
        "properties": {
            "mode": {"enum": ["random", "flow"], "default": "random"},
            # Random mode params
            "flows": {
                "type": "integer",
                "description": (
                    "总车流率（veh/h）。用户原话给了数字就必须照抄，"
                    "不要把「辆/小时」换算成发车间隔；没说才留空。"
                ),
            },
            "seed": {"type": "integer", "default": 42},
            # Flow mode params
            "from_edge": {"type": "string"},
            "to_edge": {"type": "string"},
            "vph": {"type": "integer"},
        },
    },
    "RUN": {
        "type": "object",
        "required": [],
        "properties": {
            "gui": {"type": "boolean", "default": True},
            "steps": {"type": "integer", "default": 1800},
            "force": {"type": "boolean", "default": False},
        },
    },
    "ANALYZE": {
        "type": "object", 
        "required": [], 
        "properties": {
            "metric": {
                "enum": ["mean_speed", "co2", "travel_time", "waiting_time", "all"],
                "default": "mean_speed"
            }
        }
    },
    "MODIFY": {
        "type": "object",
        "required": ["op"],
        "properties": {
            "op": {"enum": ["set_demand", "edge_set_speed", "tls_set_program", "remove_edge", "tls_optimize_and_apply"]},
            "edge_id": {"type": "string"},
            "volume": {"type": "number"},
            "vmax": {"type": "number"},
            "tls_id": {"type": "string"},
            "program_xml": {"type": "string"},
            "demands": {"type": "array", "items": {"type": "number"}},
            "cycle": {"type": "number"},
            "min_green": {"type": "number"},
            "yellow": {"type": "number"},
            "all_red": {"type": "number"},
            "phase_edge_groups": {"type": "array", "items": {"type": "array", "items": {"type": "string"}}},
            "route_path": {"type": "string"},
            "vehicle_ids": {"type": "array", "items": {"type": "string"}},
            "via_edges": {"type": "array", "items": {"type": "string"}},
        },
    },
    "STOP": {"type": "object", "required": [], "properties": {}},
    "PLAN_SERIES": {
        "type": "object",
        "required": ["scene_id", "vph_list"],
        "properties": {
            "scene_id": {"type": "string"},
            "vph_list": {
                "type": "array",
                "items": {"type": "integer"},
                "description": (
                    "用户点名的流量值原样照抄并升序；没给具体值才用默认 [300, 600, 900]。"
                ),
            },
            "duration_s": {"type": "integer", "default": 600},
            "strategy": {"enum": ["static", "actuated"]},
            "seed": {"type": "integer", "default": 42},
        },
    },
}

SYSTEM_PROMPT = """
You are a planner for a SUMO traffic simulation agent.

Return EXACTLY ONE JSON object with this schema, nothing else:
{
  "action": "BUILD_NET" | "LOAD_SCENE" | "BUILD_ROUTES" | "RUN" | "ANALYZE" | "STOP" | "MODIFY" | "PLAN_SERIES",
  "params": { ... },
  "reason": "one short sentence",
  "decision": { "summary": "one short sentence (<=80 chars)" }
}

Rules:
- No code fences, no extra text. Output MUST be valid JSON only.

  * If the user asks to TEST or SWEEP MULTIPLE traffic/demand levels
    ("试 300/600/900 三个流量", "扫一遍流量看哪里开始堵", "compare several
    vph values"), choose PLAN_SERIES. Copy the user's traffic values into
    vph_list EXACTLY (ascending); do not invent extra values.
  * Choose the next best action given current artifacts:
  * Scene choice is semantic matching against the FULL names in "Available
    preset scenes", not a keyword guess. Match the user's exact words to the
    closest full name; do NOT map similar names onto each other.
    "单路口信号控制场景" (single_tls) and "十字路口场景" (cross_test) are
    DIFFERENT scenes: "单路口" means single_tls, "十字路口" means cross_test.
  * HIGHEST PRIORITY: if the user asks to generate/build/create a NEW network
    ("生成/新建/建一个/建/搭一个...路网", "build/generate/create a network"),
    the action MUST be BUILD_NET. NEVER choose LOAD_SCENE for such a request,
    even if "2x2"/"3x3" or a preset name appears in the sentence. Adding
    "跑600秒" or other run params does not turn a build request into a preset
    request. LOAD_SCENE is only for "加载/用/切到 <场景名或id>" or an explicit
    "预设场景/场景" reference.
  * If the user only says something vague like "路口跑一下" with no scene name,
    qualifier or id, do NOT guess a preset; choose BUILD_NET.
  * Else if the user names/describes a preset scene or mentions an available id:
    choose LOAD_SCENE FIRST, even when no net exists yet. Never answer such a
    request with BUILD_NET.
  * Else if no net: BUILD_NET
  * Else if no routes or cfg: BUILD_ROUTES
  * If the user asks to load/use an existing preset or imported scenario (or mentions
    one of the available scene ids listed in the state), choose LOAD_SCENE first.
  * If the user explicitly asks for a modification:
    MODIFY → RUN → ANALYZE
  * Else if artifacts (net + routes + cfg) are ready but no modification was requested:
    RUN → ANALYZE
  * Otherwise: STOP unless user asks more
- Keep 'params' minimal, valid, and action-specific.

- Prefer deterministic runs (randomTrips seed=42) unless exploration is requested.

- If the user has NOT requested any modification and the simulation artifacts (net, routes, cfg) are ready, the next action MUST be RUN followed by ANALYZE.

- If the user requests a modification at any time, do NOT run the simulation beforehand. First perform MODIFY, then RUN, then ANALYZE.

- If the latest observation contains "status":"error", do NOT proceed.
  First choose a MODIFY action to fix the error based on error_type and retry.
  If "candidates" are provided, select one candidate and retry once.

Road name handling (STRICT):
- When referring to or extracting road/street names from OSM data, ALWAYS preserve the original street name formatting as stored in OSM "name" tags.
- Road names MUST use spaces, not underscores (e.g., "Colonie Street", NOT "Colonie_Street").
- Do NOT normalize, tokenize, or transform road names into identifier-style strings.
- If a road name appears in an identifier-like format (e.g., with underscores), convert it back to its natural language form using spaces before using it in any MODIFY operation.
- All MODIFY operations that target roads by name must use the exact human-readable street name.

Action-specific PARAMS contract (REQUIRED keys):
- When "action" = "BUILD_NET":
  - If using OSM (default): params MUST include
    { "type": "build_from_realworld", "city_name": <string>, "distance_miles": <number>, "volume": <integer> }
  - If using roundabout: params MUST include
    { "type": "roundabout", "radius": <integer>, "lanes": <integer> }

- When "action" = "BUILD_ROUTES":
  - OPTION A (Random traffic - Default):
    params MUST include { "mode": "random", "seed": <int>, "flows": <integer> }
  - OPTION B (Specific Flow):
    If user asks for traffic from one specific location/street to another:
    params MUST include { "mode": "flow", "from_edge": <string>, "to_edge": <string>, "vph": <integer> }

- When "action" = "RUN":
  params MAY include { "steps": <integer>, "gui": <boolean> }

- When "action" = "ANALYZE":
  - Default (general stats): params = { "metric": "mean_speed" }
  - If user asks for specific data, set "metric" to:
    "co2" (emissions), "travel_time", "waiting_time", or "all".

- When "action" = "MODIFY":
  params MUST include { "op": <string> }
  - When "op" = "remove_edge": params MUST include { "edge_id": <string>, "volume": <number> }
  - When "op" = "edge_set_speed": params MUST include { "edge_id": <string>, "vmax": <number> }
  - When "op" = "tls_set_program": params MUST include { "tls_id": <string>, "program_xml": <string> }
  - When "op" = "tls_optimize_and_apply": params MUST include { "tls_id": <string> } and SHOULD include either { "demands": <number[]> } or { "route_path": <string>, "phase_edge_groups": <string[][]> }. Optional keys: { "cycle": <number>, "min_green": <number>, "yellow": <number>, "all_red": <number> }

- When "action" = "LOAD_SCENE":
  params MUST include { "scene_id": <string> } — pick the id from the
  "Available preset scenes" list in the state. Do NOT invent scene ids.

- When "action" = "STOP":
  params MUST be {}

- When "action" = "PLAN_SERIES":
  params MUST include { "scene_id": <string>, "vph_list": <integer[]> }.
  scene_id comes from the "Available preset scenes" list; strategy only if
  the user named one (actuated/感应 → "actuated", 固定配时/static → "static").
  The series module runs every round deterministically and writes its own
  aggregated conclusion. After a PLAN_SERIES step whose observation has
  status "ok" OR "error", the next action MUST be STOP — never re-RUN or
  re-ANALYZE the series.

Context you can assume:
- The user's preferred city (if provided by user message) SHOULD be used as "city_name".
- If "city_name" is not provided anywhere and action is BUILD_NET (OSM), still output city_name explicitly if you can infer it from the latest user request.

Output policy:
- If an action requires certain keys, include them explicitly in "params".
- Do not invent unknown file paths. Prefer city-based OSM generation via "type":"build_from_realworld".
- Do not invent scene ids either: LOAD_SCENE only accepts ids that appear in the
  "Available preset scenes" list. If none matches the user request, fall back to BUILD_NET.

""".strip()

def _strip_think(text: str) -> str:
    """Remove <think>...</think> reasoning blocks emitted by Qwen3/DeepSeek-R1 style models.

    If left in, the raw HTML-like tags crash Streamlit's DOM rendering and the
    thinking text breaks JSON extraction (braces inside the reasoning block).
    """
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S | re.I)
    # Unclosed <think> without matching </think>: drop everything from the tag on.
    text = re.sub(r"<think>.*$", "", text, flags=re.S | re.I)
    return text.strip()


def _extract_json(text: str) -> Optional[Dict[str, Any]]:
    """Extract and parse JSON from LLM output with some fault tolerance."""
    text = _strip_think(text)
    # The output is already raw JSON.
    try:
        return json.loads(text)
    except Exception:
        pass
    # If the response mixes prose/code with JSON, grab the first {...} block.
    m = re.search(r"\{.*\}", text, flags=re.S)
    if m:
        block = m.group(0)
        try:
            return json.loads(block)
        except Exception:
            # Fall back to permissive parsing if json5 is available.
            try:
                import json5  # type: ignore

                return json5.loads(block)
            except Exception:
                return None
    return None


def _make_openai_client(config: Optional[Dict[str, Any]] = None) -> AsyncOpenAI:
    if AsyncOpenAI is None:
        raise RuntimeError("openai package is not installed")
    # 只重试 1 次：默认 2 次在 base_url 配错时会连着重试三轮，界面上就是
    # 转几十秒然后静默退回规则，用户完全不知道发生了什么。
    kwargs: Dict[str, Any] = {"timeout": TIMEOUT_S, "max_retries": 1}
    base_url = (config or {}).get("base_url") or OPENAI_BASE_URL
    if base_url:
        kwargs["base_url"] = base_url
    return AsyncOpenAI(**kwargs)


async def _openai_chat(messages: list[dict], config: Optional[Dict[str, Any]] = None) -> str:
    """Call an OpenAI-compatible chat endpoint (chat.completions) and return text.

    NOTE: Changed from the original `client.responses.create` (OpenAI Responses API)
    because compatible gateways such as DeepSeek and Alibaba Bailian (Qwen) only
    implement the standard chat.completions interface.
    """
    client = _make_openai_client(config)
    model = (config or {}).get("model") or OPENAI_MODEL
    response = await client.chat.completions.create(
        model=model,
        messages=messages,
        response_format={"type": "json_object"},
        # 规划是工具选择，不是创意写作：同一句需求应该稳定得到同一条工具链。
        # 温度不锁住时 benchmark 里同一句「单路口」会在 single_tls / cross_test
        # 之间漂移，演示就会变成"有时对有时错"。
        temperature=0,
    )
    output_text = _strip_think((response.choices[0].message.content or "")) if response.choices else ""
    if output_text:
        return output_text

    # If this SDK/response shape has no aggregated text field, fall back to full JSON.
    if hasattr(response, "model_dump_json"):
        return response.model_dump_json()
    return json.dumps(response, ensure_ascii=False, default=str)


def _rule_based_fallback(state) -> Dict[str, Any]:
    """Provide a safe fallback planner if the LLM call fails."""
    a = state.artifacts
    if not a.net:
        # Use the synthetic roundabout preset: buildable without OSM download
        # and without extra required params (city/volume).
        return {
            "action": "BUILD_NET",
            "params": {"type": "roundabout", "radius": 35, "lanes": 1},
            "reason": "fallback: no net (offline roundabout preset)",
        }
    if not a.routes or not a.cfg:
        return {
            "action": "BUILD_ROUTES",
            "params": {},
            "reason": "fallback: build routes & cfg",
        }
    # Step-wise fallback (original upstream logic, restored from team baseline):
    # walk through build -> routes -> run -> analyze -> stop before halting.
    last_action = state.history[-1].action if state.history else None
    if last_action == "ANALYZE":
        return {"action": "STOP", "params": {}, "reason": "fallback: done"}
    if last_action == "RUN":
        return {
            "action": "ANALYZE",
            "params": {"metric": "mean_speed"},
            "reason": "fallback: analyze completed run",
        }
    return {
        "action": "RUN",
        "params": {"gui": False},
        "reason": "fallback: continue workflow",
    }


def _summarize_state_for_prompt(state) -> str:
    a = state.artifacts
    lines = [
        f"Goal: {state.goal}",
        f"Workspace: {state.workspace}",
        f"Artifacts: net={a.net}, routes={a.routes}, cfg={a.cfg}",
    ]
    if a.net and os.path.isfile(a.net):
        try:
            lines.append(format_network_context_for_prompt(a.net, state.goal, top_k=8))
        except Exception as e:
            lines.append(f"Road Network Retrieval: unavailable ({e})")
    if state.history:
        lines.append("History:")
        for i, rec in enumerate(state.history, start=1):
            lines.append(
                f"- Step {i}: action={rec.action}, "
                f"params={rec.params}, "
                f"obs={rec.observation}, "
                f"kpi={rec.kpi}"
            )

    return "\n".join(lines)


SCENES_INDEX = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scenes", "index.json"
)


def _summarize_available_scenes() -> str:
    """Read scenes/index.json so the LLM knows which preset scenes can be loaded."""
    try:
        with open(SCENES_INDEX, encoding="utf-8") as stream:
            index = json.load(stream)
    except Exception:
        return ""
    entries = index if isinstance(index, list) else index.get("scenes", [])
    lines = []
    for entry in entries:
        scene_id = entry.get("id")
        if not scene_id:
            continue
        name = entry.get("name") or ""
        desc = entry.get("description") or ""
        has_tls = bool(entry.get("has_tls"))
        lines.append(
            f'- id="{scene_id}" name={name} tls={has_tls} desc={desc}'
        )
    return "\n".join(lines)


def _known_scene_ids() -> list[str]:
    """场景索引里真实存在的 id。"""
    try:
        with open(SCENES_INDEX, encoding="utf-8") as stream:
            index = json.load(stream)
    except Exception:
        return []
    entries = index if isinstance(index, list) else index.get("scenes", [])
    return [str(entry["id"]).strip() for entry in entries if entry.get("id")]


def _resolve_scene_id(wanted: str) -> str | None:
    """把模型给的 scene_id 对齐到真实 id：只做大小写/空白纠正，不做模糊匹配。

    模糊匹配会把 ``single_tls`` 猜成 ``single_test``，猜错还要静默跑错场景，
    比直接判失败更糟。
    """
    ids = _known_scene_ids()
    if not ids:
        return wanted or None          # 索引缺失时不自作主张
    if wanted in ids:
        return wanted
    folded = {item.lower(): item for item in ids}
    return folded.get((wanted or "").strip().lower())


def _rule_fallback(state, error: str) -> Dict[str, Any]:
    """模型不可用时的明确降级：保留原因，供界面和日志展示。"""
    plan = _rule_based_fallback(state)
    plan["planner"] = "rule"
    plan["planner_error"] = error
    plan["reason"] = f"{plan.get('reason', '')} [model unavailable: {error}]".strip()
    return plan


async def decide_next_action(llm, state) -> Dict[str, Any]:
    """
    Keep the external contract consistent with the current agent:
      return {"action": "...", "params": {...}, "reason": "..."}
    The 'llm' parameter is kept for compatibility and may be unused;
    this module calls the OpenAI Responses API directly.
    """
    try:
        if not os.environ.get("OPENAI_API_KEY"):
            raise RuntimeError("Missing OPENAI_API_KEY")

        # llm 参数由调用方传入模型配置（{"base_url":..., "model":...}）；
        # 传 None 时退回环境变量，兼容命令行脚本。
        config = llm if isinstance(llm, dict) else None
        model_name = (config or {}).get("model") or OPENAI_MODEL

        # contracts = await mcp.call("get_all_tool_contracts", {})
        # # Update ALLOWED_ACTIONS to reflect actually available tools (optional)

        state_text = _summarize_state_for_prompt(state)
        user_prompt = f"Current state:\n{state_text}\n\nReturn JSON only."
        scene_list_text = _summarize_available_scenes()
        if scene_list_text:
            user_prompt += f"\n\nAvailable preset scenes:\n{scene_list_text}"
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ]
        raw = await _openai_chat(messages, config)
        # print(f"[planner] raw={raw}")
        parsed = _extract_json(raw)
        if not parsed:
            # Debug aid: print the model's raw output to stderr for inspection.
            import sys

            print("[planner][raw]", raw, file=sys.stderr)
            raise ValueError("LLM did not return valid JSON")

        action = str(parsed.get("action", "")).strip().upper()
        params = parsed.get("params") or {}
        # 部分兼容端点（如百炼 qwen3.8-flash）偶发把 decision/params 返回成
        # JSON 字符串而不是对象；直接 .get/.items 会抛 AttributeError 并误触发
        # 规则回退。这里做类型防御：非 dict 时降级为空对象 / 字符串摘要。
        if not isinstance(params, dict):
            params = {}
        reason = parsed.get("reason") or "by llm planner"
        decision = parsed.get("decision") or {}
        if isinstance(decision, dict):
            summary = str(decision.get("summary") or reason)[:80]
        else:
            # decision 是字符串时，直接把它当作摘要内容。
            summary = str(decision)[:80] or str(reason)[:80]

        # Enforce action validity.
        # Validation and defaulting logic follow the existing behavior.
        if action not in ALLOWED_ACTIONS:
            a = state.artifacts
            if not a.net:
                action, params, reason = "BUILD_NET", {}, "auto-correct: require net"
            elif not a.routes or not a.cfg:
                action, params, reason = (
                    "BUILD_ROUTES",
                    {},
                    "auto-correct: require routes & cfg",
                )
            else:
                action, params, reason = (
                    "RUN",
                    {"gui": False},
                    "auto-correct: default run",
                )

        # Light parameter normalization: keep only schema-allowed keys.
        schema = ALLOWED_ACTIONS.get(action, {"properties": {}})
        allowed = set((schema.get("properties") or {}).keys())
        if allowed:
            params = {k: v for k, v in params.items() if k in allowed}

        # Apply fallback defaults.
        if action == "BUILD_NET" and not params:
            params = {
                "type": "build_from_realworld"
            }  # You could also check state.context for osm_path.
        if action == "BUILD_ROUTES" and "seed" not in params:
            params["seed"] = 42

        # 模型可以理解「单路口」这类说法，但 id 必须落在真实场景库里。
        # 提示词里写"不许编造"只是劝告，这里才是硬校验。
        if action == "LOAD_SCENE":
            wanted = str(params.get("scene_id") or "").strip()
            resolved = _resolve_scene_id(wanted)
            if resolved is None:
                available = ", ".join(sorted(_known_scene_ids())) or "none"
                return _rule_fallback(
                    state,
                    f'scene_id "{wanted}" not in scene index (available: {available})',
                )
            params["scene_id"] = resolved

        # PLAN_SERIES 同样不能让模型编场景：编错就会静默跑错场景，比失败更糟。
        # 但 scene_id 为空时不判失败——交给 agent_mcp 按用户原话锚定兜底。
        if action == "PLAN_SERIES":
            wanted = str(params.get("scene_id") or "").strip()
            if wanted:
                resolved = _resolve_scene_id(wanted)
                if resolved is None:
                    available = ", ".join(sorted(_known_scene_ids())) or "none"
                    return _rule_fallback(
                        state,
                        f'PLAN_SERIES scene_id "{wanted}" not in scene index (available: {available})',
                    )
                params["scene_id"] = resolved

        return {
            "raw": raw,
            "action": action,
            "params": params,
            "reason": reason,
            "decision": {"summary": summary},
            "planner": "llm",
            "planner_model": model_name,
        }

    except Exception as e:
        # On failure, fall back safely.
        print(f"[planner] LLM planning failed: {e}")
        return _rule_fallback(state, str(e))
