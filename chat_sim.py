"""受控 SUMO Skill 引擎：自然语言 -> 参数 -> 双策略真跑 -> 完整轨迹。

设计红线（用户明确要求）
------------------------
1. 千问只做两件事：把自然语言解析成结构化 **参数 JSON**、根据真实指标写
   **纯文本点评**。它绝不产出任何 SUMO XML / 代码 / 命令行。
2. 车辆跟驰、换道、公交发车、信号控制全部使用 SUMO 内置默认 rule-based
   模型：不写 carFollowModel / laneChangeModel，公交只声明 vClass=bus，
   信号用 actuated / static tlLogic（SUMO 原生感应/固定配时）：预设场景读自带文件，
   动态网格由 grid_scene 按路网真实相位生成，均不手写相位 XML。
3. 四个 Skill 全部「受控」：只接受白名单里的基础类型参数，输出固定模板
   生成的 XML；参数越界一律钳制，不信任模型输出。

四个受控 SUMO Skill（对外口径 = 设计稿 4 阶段）
------------------------------------------------
    select_road_net        选路网（cross_1x1 预设单路口 / grid_NxN 动态生成信号网格，N=2~4）
    set_traffic_demand     车流与公交生成
    inject_road_event      事件注入（workzone 占道 / congestion 缓行拥堵）
    run_dual_and_explain   同种子双策略真跑 + 指标对比 + 诊断总结

内部仍拆成 4 个原子 Skill（已实现的更强能力不降级、不重写）：
    skill_set_demand / skill_add_default_bus / skill_inject_workzone /
    skill_signal_program。agent_log 用 phase 字段把原子调用归到上述 4 阶段，
    前端决策输出按 4 阶段展示结构化 tool_calls。

主入口
------
    simulate(user_text, out_root=None) -> dict
    返回一次性完整结果：两侧轨迹 JSON、指标对比、事件标注、诊断点评、
    结构化 tool_calls 与基于真实数字的 decision 结论、执行日志。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from t5.metrics import compute_result, parse_queue  # noqa: E402
from t5.run_case import (  # noqa: E402
    find_sumo_tools,
    load_scene,
    pair_demand,
    run_duarouter,
    tls_ids_in_net,
)
import t3_replay_server as rp  # noqa: E402
import grid_scene as gs  # noqa: E402  动态 N×N 网格路网

# --------------------------------------------------------------------------
# 环境与模型配置：从 .env 读取（用户指定变量名），兼容旧 local_env.bat
# --------------------------------------------------------------------------
def load_llm_config() -> dict[str, str]:
    """优先 python-dotenv 读 .env；缺字段时回退到 OPENAI_* 环境变量。"""
    try:
        from dotenv import load_dotenv

        load_dotenv(ROOT / ".env", override=False)
    except Exception:
        pass
    api_key = (
        os.environ.get("DASHSCOPE_API_KEY")
        or os.environ.get("OPENAI_API_KEY")
        or ""
    )
    base_url = (
        os.environ.get("DASHSCOPE_BASE_URL")
        or os.environ.get("OPENAI_BASE_URL")
        or "https://dashscope.aliyuncs.com/compatible-mode/v1"
    )
    model = (
        os.environ.get("LLM_MODEL")
        or os.environ.get("OPENAI_MODEL")
        or "qwen-plus"
    )
    return {"api_key": api_key, "base_url": base_url.rstrip("/"), "model": model}


# --------------------------------------------------------------------------
# 参数契约（受控白名单）
# --------------------------------------------------------------------------
SCENE_ID = "single_tls"
SEED = 42  # 固定随机种子，两次运行共用同一份车流，只有信号不同

# --- 设计稿口径 -----------------------------------------------------------
#: 设计稿 template -> 场景库 scene id。None 表示【规划】中、当前不提供。
#: 2x2 网格场景（single_test）has_tls=false、strategies=[]，没有
#: actuated/static 信号附加文件，接入后第 4 阶段双策略对比跑不通。按
#: 《方案讨论稿》V3「不以接口占位冒充已完成」的约定，显式回退到
#: cross_1x1 并在 agent_log 里记录原因，而不是加一个假参数。
TEMPLATE_ALIAS = {"cross_1x1": "single_tls", "grid_2x2": None}
BUS_PERIOD_S = 120              # 设计稿口径：每 120 s 发一辆默认公交
CONGESTION_SPEEDS = (3.0, 4.0)  # congestion：两条车道都缓行，不封闭车道
VEH_SPACING_M = 7.5            # 车长 5.0 + 车头间距 2.5，与 t5/metrics.py 一致

#: 设计稿阶段名 <- 内部原子 Skill（对外统一口径）
PHASE_OF_SKILL = {
    "set_demand": "set_traffic_demand",
    "add_default_bus": "set_traffic_demand",
    "inject_workzone": "inject_road_event",
    "signal_program": "run_dual_and_explain",
}

#: 设计稿 JSON 键名 -> 内部参数键名（设计稿参数可直接喂进来）
PARAM_ALIASES = {
    "net": "template",
    "type": "event_type",
    "target_edge": "event_edge",
    "edge": "event_edge",
    "start_s": "event_start_s",
    "end_s": "event_end_s",
}

#: 语义别名 -> 路网真实 edge。C = 路口中心 A0。
EDGE_ALIAS: dict[str, dict[str, Any]] = {
    "N2C": {"edge": "top0A0", "side": "北进口", "dx": 0.0, "dy": -1.0},
    "S2C": {"edge": "bottom0A0", "side": "南进口", "dx": 0.0, "dy": 1.0},
    "E2C": {"edge": "right0A0", "side": "东进口", "dx": -1.0, "dy": 0.0},
    "W2C": {"edge": "left0A0", "side": "西进口", "dx": 1.0, "dy": 0.0},
}

FLOW_KEYS: tuple[str, ...] = ("flow_north", "flow_south", "flow_east", "flow_west")

PARAM_SCHEMA: dict[str, dict[str, Any]] = {
    "ns_vph": {"type": "number", "min": 0, "max": 4000, "default": 600,
               "desc": "南北向合计流量 veh/h，均分到北/南两个进口"},
    "ew_vph": {"type": "number", "min": 0, "max": 4000, "default": 600,
               "desc": "东西向合计流量 veh/h，均分到东/西两个进口"},
    "include_bus": {"type": "bool", "default": False,
                    "desc": "是否加入一条默认公交线路（SUMO 默认公交车型与发车）"},
    "duration_s": {"type": "number", "min": 60, "max": 1800, "default": 600,
                   "desc": "仿真时长（秒）"},
    "event_type": {"type": "enum", "values": ["none", "workzone", "congestion"],
                   "default": "none",
                   "desc": "事件类型：none 无 / workzone 占道 / congestion 缓行拥堵"},
    "event_edge": {"type": "enum", "values": list(EDGE_ALIAS), "default": "N2C",
                   "desc": "施工所在进口：N2C 北 / S2C 南 / E2C 东 / W2C 西"},
    "event_start_s": {"type": "number", "min": 0, "max": 1800, "default": 200,
                      "desc": "施工开始时刻（秒）"},
    "event_end_s": {"type": "number", "min": 0, "max": 1800, "default": 400,
                    "desc": "施工结束时刻（秒）"},
    "template": {"type": "enum",
                 "values": ["cross_1x1", "grid_2x2", "grid_3x3", "grid_4x4"],
                 "default": "cross_1x1",
                 "desc": "路网模板：cross_1x1 预设单路口（可复现基准）；grid_NxN 动态生成信号网格"},
    # --- 动态网格（template=grid_* 时生效）---
    "grid_n": {"type": "number", "min": 2, "max": 4, "default": 2,
               "desc": "网格规模 N×N（2~4）；由 template 推断，无需用户显式给出"},
    "grid_length_m": {"type": "number", "min": 80, "max": 500, "default": 200,
                      "desc": "网格相邻路口间距（米）"},
    "flow_north": {"type": "number", "min": 0, "max": 8000, "default": -1,
                   "desc": "北侧进口合计流量 veh/h（-1 表示回退 ns_vph/2）"},
    "flow_south": {"type": "number", "min": 0, "max": 8000, "default": -1,
                   "desc": "南侧进口合计流量 veh/h（-1 表示回退 ns_vph/2）"},
    "flow_east": {"type": "number", "min": 0, "max": 8000, "default": -1,
                  "desc": "东侧进口合计流量 veh/h（-1 表示回退 ew_vph/2）"},
    "flow_west": {"type": "number", "min": 0, "max": 8000, "default": -1,
                  "desc": "西侧进口合计流量 veh/h（-1 表示回退 ew_vph/2）"},
    "cycle_s": {"type": "number", "min": 30, "max": 180, "default": 90,
                "desc": "信号周期（秒），作用于动态网格的所有路口"},
    "green_split": {"type": "number", "min": 0.25, "max": 0.75, "default": 0.5,
                    "desc": "主相位绿信比（0.25~0.75），作用于动态网格"},
    "event_position": {"type": "str", "default": "",
                       "desc": "占道位置语义，如「北第一个进口」「南2」「N1」；缺省用 event_edge"},
}

PARSE_SYSTEM_PROMPT = """你是交通仿真参数解析器。把用户的自然语言需求转成**一个** JSON 对象。

严格规则：
- 只输出 JSON，不要解释、不要 Markdown 代码块、不要 XML、不要任何代码或 SUMO 配置。
- 你只负责「参数」，所有 SUMO 路网/车流/信号 XML 都由后端 Python 生成，与你无关。
- 你只做两件事：判断本轮是否沿用上一轮参数（仅当给出「上一轮参数」时），以及从字段定义里选出本轮参数；不承担其他工作。
- 严禁输出任何工具/skill 名称、调用顺序、执行状态，或「已运行/已保存/已完成」之类的声明；skill 选择与执行由后端固定完成。
- 严禁编造、补全、推断用户未给出的业务数据或结果数字；用户没提到的字段不输出、由后端取默认值，绝不臆造场景、道路名或数字。
- 严禁输出 seed、left、right、grid_n 等固定项或派生项；这些由后端强制设定。
- 数字必须是 JSON 数字（不要字符串、不要带单位）；布尔用 true/false。
- 数值必须落在字段给定范围内，超出会被后端钳制；不得为贴合语义突破范围。
- 信息不足或前后矛盾时，宁可少输出或不输出该字段，也不要自行猜一个具体数字。

字段定义：
  ns_vph        数字，南北向合计车流 veh/h，范围 0~4000，默认 600（未逐向指定时的回退值）
  ew_vph        数字，东西向合计车流 veh/h，范围 0~4000，默认 600
  include_bus   布尔，是否加默认公交线路，默认 false
  duration_s    数字，仿真时长秒，60~1800，默认 600
  event_type    字符串枚举 "none"|"workzone"|"congestion"，默认 "none"
  event_edge    字符串枚举 "N2C"|"S2C"|"E2C"|"W2C"，事件进口方向，默认 "N2C"
  event_start_s 数字，事件开始秒，默认 200
  event_end_s   数字，事件结束秒，默认 400
  template      字符串枚举 "cross_1x1"|"grid_2x2"|"grid_3x3"|"grid_4x4"，默认 "cross_1x1"
  grid_length_m 数字，网格相邻路口间距米，80~500，默认 200
  flow_north    数字，北进口合计流量 veh/h，默认 -1（表示用 ns_vph/2）
  flow_south    数字，南进口合计流量 veh/h，默认 -1
  flow_east     数字，东进口合计流量 veh/h，默认 -1
  flow_west     数字，西进口合计流量 veh/h，默认 -1
  cycle_s       数字，信号周期秒 30~180，默认 90
  green_split   数字，主相位绿信比 0.25~0.75，默认 0.5
  event_position 字符串，占道/拥堵位置的语义描述，如 "北第一个进口" "南2" "东进口二"

方向语义：N2C=北进口、S2C=南进口、E2C=东进口、W2C=西进口。
「早高峰/车多」暗示提高流量；「加公交/有公交车/开一条公交线」暗示 include_bus=true；
「施工/占道/封路/围挡/修路」暗示 event_type=workzone；
「缓行拥堵/通行缓慢/路段拥堵事件」暗示 event_type=congestion；
「2x2/2*2 网格/网格路网/四个路口」暗示 template=grid_2x2；「3x3 九宫格」暗示 grid_3x3。

逐进口流量：当用户分别给出每个方向的数字时，用 flow_north/south/east/west。
如「南北向：北进口 1600、南进口 600；东西向：东 1400、西 400」
  -> flow_north=1600, flow_south=600, flow_east=1400, flow_west=400。
如「南北 1600 和 600，东西 1400 和 400」按 北/南=1600/600、东/西=1400/400 理解。
占道位置：从「北第一个进口」「北侧第一个」「南进口二」「东2」等提取 event_position；
  纯方向「北进口施工」则 event_position="北第一个进口"。
配时：如「周期 60 秒」「绿信比 0.6」分别填 cycle_s、green_split。

示例（单路口）：
  "南北 800，东西 400，跑 10 分钟，加一路公交，北进口 150~300 秒占道施工"
  -> {"ns_vph":800,"ew_vph":400,"include_bus":true,"duration_s":600,
      "event_type":"workzone","event_position":"北第一个进口","event_start_s":150,"event_end_s":300}

示例（2x2 网格 + 逐进口流量 + 占道）：
  "创建2x2路口，北进口1600南进口600，东进口1400西进口400，跑600秒，加公交，
   北第一个进口100到400秒占道施工，信号周期60秒"
  -> {"template":"grid_2x2","flow_north":1600,"flow_south":600,"flow_east":1400,
      "flow_west":400,"include_bus":true,"duration_s":600,"event_type":"workzone",
      "event_position":"北第一个进口","event_start_s":100,"event_end_s":400,"cycle_s":60}

只输出 JSON 对象本身。"""

#: 多轮续写时追加在解析 prompt 后的规则（仅当带着上一轮参数才启用）
PARSE_CONTEXT_SUFFIX = """

【多轮续写模式｜必须遵守】
- 下面会给出「上一轮参数」。用户这句话通常只改其中几项，也可能只是在提问，或者要重建场景。
- 先判断这句话属于哪种情况，intent 键必须出现在输出里：
  1) 只是提问/追问（「为什么」「差在哪」「哪个更好」「瓶颈在哪」「解释一下」），
     既没给新参数也没要求重跑 -> 只输出 {"intent":"ask"}。
  2) 要**从头新建 / 换一个场景**（「创建…」「新建…」「来个 3x3 网格」「换成单路口跑 300 秒」），
     不是在上一轮上改几项 -> 输出 {"intent":"run","new_scene":true, ...本轮明确给出的字段...}。
     注意：new_scene=true 时后端会丢弃上一轮参数、未给出的字段回默认值，
     所以只填用户这句话里给出的值，不要把上一轮的值抄进来。
  3) 在上一轮基础上修改（「把南进口改成 900」「加公交」「周期降到 60」）->
     输出 {"intent":"run","new_scene":false, ...只输出本轮改动字段...}，未提到的沿用上一轮。
  4) 只要求重跑、不改参数（「再跑一遍」「重新跑」「再来一次」）->
     输出 {"intent":"run","new_scene":false}。
- 判据是语义，不是字面：「换个思路看看」是追问续写；「换一个 3x3 网格」才是新场景。
- 续写修改时只输出本轮**需要改动**的字段，未提到的字段一律不要输出；不得改写、补全用户没提到的值。
- 新场景时可以输出全部相关字段（含模板、流量、时长、公交、事件、配时）。
- 不得输出工具名、执行声明、或对上一轮结果的改写；只需给出 intent / new_scene 与参数。"""

#: 「提问不重跑」的回答 prompt
ASK_SYSTEM_PROMPT = """你是交通仿真评审助手。用户基于上一轮真实 SUMO 仿真结果追问原因或细节。
严格规则：
- 只依据下面给出的指标数字作答，不得编造任何新数字、新场景、新实验。
- 回答中出现的每个数字都必须能在下面给出的指标里找到；没有出处的数字一律不写。
- 不得声称重新仿真、重新查询或修改了参数；你只能复述已给结果。
- 回答控制在 150 字以内：先给结论，再给 1~2 个数字支撑，最后可给一条建议。
- 只输出纯文本回答，不要标题、不要 Markdown、不要列表符号、不要代码。
- 如果问的内容上一轮结果里没有，就直说「上一轮结果里没有这项数据」，不要瞎编、不要推测具体值。"""


class _Log(list):
    """list 子类：append 时同步回调，用作实时进度通道（不改变日志内容与结构）。"""

    def __init__(self, cb=None) -> None:
        super().__init__()
        self._cb = cb

    def append(self, item) -> None:  # type: ignore[override]
        super().append(item)
        if self._cb is not None:
            try:
                self._cb(item)
            except Exception:
                pass


def _strip_think(text: str) -> str:
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S | re.I)
    text = re.sub(r"<think>.*$", "", text, flags=re.S | re.I)
    return text.strip()


def _extract_json(text: str) -> dict[str, Any] | None:
    text = _strip_think(text)
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except Exception:
        pass
    m = re.search(r"\{.*\}", text, flags=re.S)
    if m:
        try:
            obj = json.loads(m.group(0))
            return obj if isinstance(obj, dict) else None
        except Exception:
            return None
    return None


def _coerce(value: Any, spec: dict[str, Any]) -> Any:
    """按 schema 把模型输出钳制成受控值；非法一律回默认值。"""
    kind = spec["type"]
    default = spec["default"]
    if kind == "bool":
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in {"true", "1", "yes", "是", "加", "要"}
        if isinstance(value, (int, float)):
            return bool(value)
        return default
    if kind == "enum":
        v = str(value).strip().upper() if value is not None else ""
        for allowed in spec["values"]:
            if v == allowed.upper():
                return allowed
        return default
    if kind == "str":
        return str(value).strip() if value is not None else default
    # number
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    lo, hi = spec["min"], spec["max"]
    return max(lo, min(hi, num))


def validate_params(raw: dict[str, Any] | None) -> dict[str, Any]:
    """白名单校验：先按设计稿别名归一化，再逐项钳制、补默认、修正时间窗。"""
    src: dict[str, Any] = dict(raw or {})
    # 设计稿键名 -> 内部键名（仅当内部键缺失时生效）
    for alias, key in PARAM_ALIASES.items():
        if key not in src and alias in src:
            src[key] = src[alias]
    # 设计稿 t=[a,b] 形式的时间窗
    t = src.get("t")
    if isinstance(t, (list, tuple)) and len(t) >= 2:
        src.setdefault("event_start_s", t[0])
        src.setdefault("event_end_s", t[1])
    # 设计稿 edge 可能带车道号（N2C_0），剥掉后缀
    ev = src.get("event_edge")
    if isinstance(ev, str) and "_" in ev:
        head = ev.split("_", 1)[0].upper()
        if head in EDGE_ALIAS:
            src["event_edge"] = head
    etype = str(src.get("event_type", "")).strip().lower()
    if etype in {"jam", "拥堵", "缓行拥堵"}:
        src["event_type"] = "congestion"

    p: dict[str, Any] = {}
    for key, spec in PARAM_SCHEMA.items():
        raw_v = src.get(key)
        # flow_* 的 -1 是「未指定、回退方向合计」的哨兵，不能被 min=0 钳成 0
        if key in FLOW_KEYS and raw_v is not None:
            try:
                if float(raw_v) < 0:
                    p[key] = -1
                    continue
            except (TypeError, ValueError):
                pass
        p[key] = _coerce(raw_v, spec)
    p["ns_vph"] = round(p["ns_vph"], 1)
    p["ew_vph"] = round(p["ew_vph"], 1)
    p["duration_s"] = int(p["duration_s"])
    p["event_start_s"] = int(min(p["event_start_s"], p["duration_s"]))
    p["event_end_s"] = int(min(p["event_end_s"], p["duration_s"]))
    if p["event_end_s"] <= p["event_start_s"]:
        p["event_end_s"] = min(p["duration_s"], p["event_start_s"] + 60)
    if p["event_type"] == "none":
        # 无事件时保留字段但标记未激活，前端不画标注
        p["event_start_s"] = 0
        p["event_end_s"] = 0
    # 动态网格：从 template 推断规模；不再强制回退（已支持真跑，见 grid_scene）
    if p["template"].startswith("grid_"):
        m = re.search(r"(\d)", p["template"].split("_", 1)[-1])
        p["grid_n"] = int(m.group(1)) if m else 2
        p["grid_n"] = int(max(2, min(4, p["grid_n"])))
        p["_template_fallback"] = None
    else:
        p["grid_n"] = 1
        p["_template_fallback"] = None
    p["grid_length_m"] = round(p["grid_length_m"], 1)
    p["cycle_s"] = int(round(p["cycle_s"]))
    p["green_split"] = round(p["green_split"], 2)

    # 模型偶尔在「完全没提流量」时把四向全填 0（而非 -1），动态网格会生成
    # 0 车流的空场景。四向全 0 一律按「未指定」处理，回退到默认方向总量。
    if all(p[k] == 0 for k in ("flow_north", "flow_south", "flow_east", "flow_west")):
        p["flow_north"] = p["flow_south"] = p["flow_east"] = p["flow_west"] = -1
    # 逐方向流量：模型给的 -1 回退到方向总量的一半（与 cross_1x1 均分口径一致）
    dir_flows = {
        "北": p["flow_north"] if p["flow_north"] >= 0 else p["ns_vph"] / 2,
        "南": p["flow_south"] if p["flow_south"] >= 0 else p["ns_vph"] / 2,
        "东": p["flow_east"] if p["flow_east"] >= 0 else p["ew_vph"] / 2,
        "西": p["flow_west"] if p["flow_west"] >= 0 else p["ew_vph"] / 2,
    }
    p["direction_flows"] = {k: round(float(v), 1) for k, v in dir_flows.items()}
    # 落成具体逐向流量：-1 只是「未逐向指定、回退方向合计/2」的内部哨兵，
    # 不保留在参数与多轮上下文里；否则「南进口 300→900」会被记成「-1→900」。
    for key, side in zip(FLOW_KEYS, ("北", "南", "东", "西")):
        p[key] = p["direction_flows"][side]
    # 方向合计同步为两进口之和，保证「南北 X 东西 Y」口径与真实逐向流量一致
    p["ns_vph"] = round(p["direction_flows"]["北"] + p["direction_flows"]["南"], 1)
    p["ew_vph"] = round(p["direction_flows"]["东"] + p["direction_flows"]["西"], 1)

    # 占道位置：优先 event_position 语义，回退 event_edge 别名（转中文方向）
    pos = (p.get("event_position") or "").strip()
    if not pos:
        alias_side = {"N2C": "北", "S2C": "南", "E2C": "东", "W2C": "西"}
        side = alias_side.get(p["event_edge"], "北")
        pos = f"{side}第一个进口"
    p["event_position"] = pos

    # 设计稿第 4 阶段参数：固定值，不交给模型改写（保住可复现契约）
    p["left"] = "actuated"
    p["right"] = "static"
    p["seed"] = SEED
    p["_seed"] = SEED
    return p


# --------------------------------------------------------------------------
# 多轮上下文：基底收敛 / 增量合并 / 净改动字段
# --------------------------------------------------------------------------
#: 跨轮可沿用、也可被"本轮修改"覆盖的字段（seed/left/right 等固定项不在此列）
MERGE_KEYS: tuple[str, ...] = (
    "ns_vph", "ew_vph", "include_bus", "duration_s",
    "event_type", "event_edge", "event_start_s", "event_end_s",
    "event_position", "template", "grid_length_m",
    "flow_north", "flow_south", "flow_east", "flow_west",
    "cycle_s", "green_split",
)


def _base_from_prev(prev_params: Any) -> dict[str, Any] | None:
    """把前端回传的上一轮参数收敛成受控基底（只取白名单字段并重新校验）。"""
    if not isinstance(prev_params, dict) or not prev_params:
        return None
    clean = {k: prev_params[k] for k in MERGE_KEYS if k in prev_params}
    if not clean:
        return None
    return validate_params(clean)


def _brief_params(params: dict[str, Any] | None) -> dict[str, Any]:
    """给模型 / 日志看的精简参数（去掉派生字段，避免模型照抄一大坨）。"""
    if not params:
        return {}
    keep = {k: params.get(k) for k in MERGE_KEYS if k in params}
    if keep.get("event_type") == "none":
        for k in ("event_start_s", "event_end_s"):
            keep.pop(k, None)
    return keep


def _normalize_changes(raw: dict[str, Any] | None) -> dict[str, Any]:
    """只保留白名单内的改动字段，并把设计稿别名归一到内部键名。"""
    out: dict[str, Any] = {}
    src = dict(raw or {})
    for alias, key in PARAM_ALIASES.items():
        if alias in src and key not in src:
            src[key] = src.pop(alias)
    for k in MERGE_KEYS:
        if k in src and src[k] is not None:
            out[k] = src[k]
    return out


def _merge_params(base: dict[str, Any] | None,
                  changes: dict[str, Any]) -> dict[str, Any]:
    """在基底上覆盖本轮改动，再走一遍白名单校验。"""
    if not base:
        return validate_params(changes)
    merged = {**base, **changes}
    # 网格场景里逐进口流量(flow_*)会盖过方向合计(ns_vph/ew_vph)。用户说
    # 「南北改成 2000」而没点名某个进口时，把该轴两进口按均分显式写回，
    # 否则合计改了却不生效（方向流量仍走旧值）。
    def _half(v: Any) -> float | None:
        try:
            return max(0.0, float(v) / 2.0)
        except (TypeError, ValueError):
            return None

    if "ns_vph" in changes and not ({"flow_north", "flow_south"} & set(changes)):
        h = _half(changes.get("ns_vph"))
        if h is not None:
            merged["flow_north"] = merged["flow_south"] = h
    if "ew_vph" in changes and not ({"flow_east", "flow_west"} & set(changes)):
        h = _half(changes.get("ew_vph"))
        if h is not None:
            merged["flow_east"] = merged["flow_west"] = h
    # 从「无事件」切到「有事件」且本轮没给时段：回填默认时段（validate 会按时长裁剪）
    if (base.get("event_type") == "none"
            and str(changes.get("event_type", "none")).lower() in ("workzone", "congestion")
            and "event_start_s" not in changes and "event_end_s" not in changes):
        merged["event_start_s"] = 200
        merged["event_end_s"] = 400
    return validate_params(merged)


def _changed_fields(base: dict[str, Any] | None,
                    params: dict[str, Any]) -> list[str]:
    """本轮相对基底的净改动字段（给前端做「本轮修改」回显，替代确认框）。"""
    if not base:
        return []
    out: list[str] = []
    event_flipped = base.get("event_type") != params.get("event_type")
    # 改了某一进口流量时，方向合计是被同步的派生结果，不单独报成"改了字段"
    flow_changed = {k for k in FLOW_KEYS if base.get(k) != params.get(k)}
    derived = set()
    if flow_changed & {"flow_north", "flow_south"}:
        derived.add("ns_vph")
    if flow_changed & {"flow_east", "flow_west"}:
        derived.add("ew_vph")
    for k in MERGE_KEYS:
        if base.get(k) == params.get(k) or k in derived:
            continue
        # 事件开关翻转时，起止时间归零/补值是连带结果，不单独报成"改了字段"
        if event_flipped and k in ("event_start_s", "event_end_s"):
            continue
        out.append(k)
    return out


# --------------------------------------------------------------------------
# 千问调用（只做解析与点评）
# --------------------------------------------------------------------------
def _client(cfg: dict[str, str]):
    from openai import OpenAI

    return OpenAI(api_key=cfg["api_key"], base_url=cfg["base_url"],
                  timeout=60, max_retries=1)


def parse_requirement(user_text: str, cfg: dict[str, str], log: list[dict],
                      base_params: dict[str, Any] | None = None) -> dict[str, Any]:
    """Skill 0：千问把自然语言解析成参数。

    - 无 base_params：与旧版完全一致（全量解析，缺省补默认）。
    - 有 base_params：进入多轮续写模式，模型只给"本轮改动"或 intent=ask，
      在上一轮参数上增量合并，未提到的字段沿用。
    - 模型不可用 / 输出不可解析：退回规则解析；规则解析在多轮场景下同样只覆盖
      文本里明确提到的字段，绝不把上一轮没提到的项冲回默认值。

    返回 {"intent": "run"|"ask", "params": 合并后参数, "changes": 本轮改动, "mode": ...}
    """
    started = time.time()
    parsed_raw: dict[str, Any] | None = None
    model_raw = ""
    error = ""
    mode = "rule_fallback"
    intent = "run"
    changes: dict[str, Any] = {}

    if not cfg["api_key"]:
        error = "未配置 DASHSCOPE_API_KEY"
    else:
        # 只要还握着上一轮参数就带完整的多轮指令：是续写、追问还是新建场景，
        # 全部交给模型按语义判断（new_scene 字段），不做词面硬编码。
        system_prompt = PARSE_SYSTEM_PROMPT + (PARSE_CONTEXT_SUFFIX if base_params else "")
        if base_params:
            user_content = (
                "【上一轮参数】"
                + json.dumps(_brief_params(base_params), ensure_ascii=False) + "\n"
                "【本轮用户输入】" + user_text
            )
        else:
            user_content = user_text
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ]
        try:
            resp = _client(cfg).chat.completions.create(
                model=cfg["model"], messages=messages, temperature=0,
                response_format={"type": "json_object"},
            )
            model_raw = _strip_think(resp.choices[0].message.content or "")
            parsed_raw = _extract_json(model_raw)
            if parsed_raw is None:
                error = "模型未返回可解析的 JSON"
        except Exception as exc:  # 网络/鉴权/参数不支持都降级
            error = f"{type(exc).__name__}: {str(exc)[:200]}"
            # response_format 不被兼容网关支持时，去掉该参数再试一次
            if "response_format" in error or "Unrecognized" in error:
                try:
                    resp = _client(cfg).chat.completions.create(
                        model=cfg["model"], messages=messages, temperature=0)
                    model_raw = _strip_think(resp.choices[0].message.content or "")
                    parsed_raw = _extract_json(model_raw)
                    error = "" if parsed_raw else "模型未返回可解析的 JSON"
                except Exception as exc2:
                    error = f"{type(exc2).__name__}: {str(exc2)[:200]}"

    new_scene = False
    if parsed_raw is not None:
        mode = "llm"
        iv = str(parsed_raw.get("intent") or "run").strip().lower()
        raw_flag = parsed_raw.get("new_scene")
        wants_new = (raw_flag if isinstance(raw_flag, bool)
                     else str(raw_flag or "").strip().lower() in {"true", "1", "yes", "是"})
        if iv == "ask" and base_params is not None:
            intent = "ask"
        elif base_params is not None and wants_new:
            # 模型判定为新场景：丢弃上一轮基底，按本轮给出的字段全量解析（缺省回默认）
            intent, changes, new_scene = "run", _normalize_changes(parsed_raw), True
        else:
            intent, changes = "run", _normalize_changes(parsed_raw)

    # 模型不可用 / 输出不可解析：走规则解析（无 base 时等价于旧版"全默认"）；
    # 规则兜底也保留一个词面判新场景，否则离线时会拿旧场景硬套新建请求。
    if mode != "llm":
        if base_params is not None and _rule_is_new_scene(user_text):
            new_scene = True
            base_params = None
        intent, changes = _rule_parse_command(user_text, base_params)

    if intent == "ask":
        params = base_params or validate_params({})
    elif new_scene:
        params = validate_params(changes)
    else:
        params = _merge_params(base_params, changes)

    # 审计：模型若输出了白名单之外的键（工具名、seed、越界字段等）记录在案，
    # 这些键不会进入执行，但保留痕迹便于验收与排查。
    dropped: list[str] = []
    if parsed_raw is not None:
        allowed = set(MERGE_KEYS) | set(PARAM_ALIASES) | {"intent", "new_scene"}
        dropped = sorted(str(k) for k in parsed_raw if k not in allowed)

    log.append({
        "stage": "llm_parse",
        "model": cfg["model"],
        "elapsed_s": round(time.time() - started, 2),
        "user_text": user_text,
        "raw_output": model_raw[:1200],
        "parsed_params": params,
        "intent": intent,
        "new_scene": bool(new_scene),
        "changes": ({k: params.get(k) for k in _changed_fields(base_params, params)}
                    if intent == "run" and base_params else {}),
        "mode": mode,
        "dropped_fields": dropped or None,
        "error": error or None,
        "note": "千问仅输出参数 JSON；未参与任何 SUMO XML 生成"
                + ("；模型判定为新场景，未沿用上一轮参数" if new_scene
                   else ("；本轮为上一轮基础上的增量修改" if base_params else "")),
    })
    return {"intent": intent, "params": params, "changes": changes,
            "mode": mode, "new_scene": new_scene}


#: 提问 / 重跑 的规则关键词（无模型降级时用）
_ASK_WORDS = ("为什么", "为啥", "为何", "解释", "原因", "哪个更", "谁更", "差在哪",
              "差别", "瓶颈", "什么意思", "怎么看", "怎么理解", "分析一下", "好在哪里")
_RERUN_WORDS = ("再跑", "重跑", "重新跑", "再来一次", "再试一次", "重来", "再来一遍", "重新来")
_EDIT_WORDS = re.compile(r"改|调|换|设为|降到|提到|加到|增加|减少|去掉|取消|"
                         r"加(?:上|入)?(?:一路|一个|默认)?(?:公交|施工|事件)")

#: 仅用于「无模型降级」时的判新场景兜底（有模型时由模型的 new_scene 决定）
_RULE_NEW_SCENE_RE = re.compile(
    r"(创建|新建|新场景|重新建|重新来|从头|换个场景|换一个场景|重新开始|再来一局|"
    r"重新开|重开一局|新开一局|另开一局)")
_RULE_EDIT_RE = re.compile(r"(把|将|改|调|换|降到|升到|加到|去掉|取消|删掉|关闭)")
_RULE_SPEC_NS_RE = re.compile(r"(南北|北进口|南进口)")
_RULE_SPEC_EW_RE = re.compile(r"(东西|东进口|西进口)")
_RULE_DURATION_RE = re.compile(r"(?:时长|时间|跑)[^\d]{0,4}\d{2,4}")


def _rule_is_new_scene(text: str) -> bool:
    """规则兜底：判断这句话是否在要求"从头新建场景"。

    顺序：显式新建词 > 修改动词 > 成套参数（南北+东西+时长）。
    """
    t = (text or "").strip()
    if _RULE_NEW_SCENE_RE.search(t):
        return True
    if _RULE_EDIT_RE.search(t):
        return False
    return bool(_RULE_SPEC_NS_RE.search(t) and _RULE_SPEC_EW_RE.search(t)
                and _RULE_DURATION_RE.search(t))


def _rule_parse_command(user_text: str,
                        base_params: dict[str, Any] | None) -> tuple[str, dict[str, Any]]:
    """无模型 / 模型失败时的规则解析。

    无 base 时与旧版完全一致：返回 ({}, 全默认)；有 base 时只覆盖文本里明确提到
    的字段，识别不了就按"原参数重跑"，绝不把没提到的项冲回默认值。
    """
    text = (user_text or "").strip()
    if base_params is None:
        return "run", {}
    if (any(w in text for w in _ASK_WORDS)
            and not any(w in text for w in _RERUN_WORDS)
            and not _EDIT_WORDS.search(text)):
        return "ask", {}

    changes: dict[str, Any] = {}
    # 方向合计流量
    m = re.search(r"(?:南北|ns)[^\d]{0,6}(\d{2,5})", text, re.I)
    if m:
        changes["ns_vph"] = m.group(1)
    m = re.search(r"(?:东西|ew)[^\d]{0,6}(\d{2,5})", text, re.I)
    if m:
        changes["ew_vph"] = m.group(1)
    # 逐进口流量
    for word, key in (("北", "flow_north"), ("南", "flow_south"),
                      ("东", "flow_east"), ("西", "flow_west")):
        m = re.search(rf"{word}侧?进口[^\d]{{0,4}}(\d{{2,5}})", text)
        if m:
            changes[key] = m.group(1)
    # 配时（仅动态网格生效，但参数照记）
    m = re.search(r"(?:信号)?周期[^\d]{0,4}(\d{1,3})", text)
    if m:
        changes["cycle_s"] = m.group(1)
    m = re.search(r"绿信比[^\d]{0,4}(0?\.\d+)", text)
    if m:
        changes["green_split"] = m.group(1)
    # 仿真时长
    m = re.search(r"(?:时长|时间|跑)[^\d]{0,4}(\d{2,4})", text)
    if m:
        changes["duration_s"] = m.group(1)
    # 公交开关
    if re.search(r"(?:去掉|取消|关了?|不要|不加)(?:默认)?公交", text):
        changes["include_bus"] = False
    elif "公交" in text:
        changes["include_bus"] = True
    # 道路事件
    if re.search(r"(?:去掉|取消|移除|清除)(?:掉)?(?:施工|占道|事件|拥堵)", text):
        changes["event_type"] = "none"
    else:
        m = (re.search(r"(北|南|东|西)侧?进口?[^，。；]{0,12}(?:占道|施工|围挡|封路|拥堵|缓行)", text)
             or re.search(r"(北|南|东|西)侧?进口[^，。；]{0,6}(?:占道|施工|围挡)", text))
        if m:
            side = m.group(1)
            changes["event_type"] = "workzone"
            changes["event_edge"] = {"北": "N2C", "南": "S2C",
                                     "东": "E2C", "西": "W2C"}[side]
            changes["event_position"] = f"{side}第一个进口"
    m = re.search(r"(\d{2,4})\s*秒?\s*(?:到|~|～|-|—|至)\s*(\d{2,4})\s*秒", text)
    if m and (changes.get("event_type") or base_params.get("event_type")) in ("workzone", "congestion"):
        changes["event_start_s"] = m.group(1)
        changes["event_end_s"] = m.group(2)
    return "run", changes


def diagnose(params: dict[str, Any], rows: list[dict], cfg: dict[str, str],
             log: list[dict], decision: dict | None = None,
             marker: dict | None = None) -> str:
    """千问基于**真实指标**写 100 字左右诊断点评；失败用规则模板兜底。"""
    def brief(row: dict) -> str:
        return (f"{row['strategy']}：平均速度 {row['mean_speed_ms']} m/s，"
                f"平均等待 {row['avg_waiting_time_s']} s，"
                f"平均行程 {row['avg_travel_time_s']} s，"
                f"完成车辆 {row['vehicles_completed']} 辆，"
                f"平均排队 {row.get('avg_queue_veh')} 辆")

    event_note = "无事件"
    if params["event_type"] in ("workzone", "congestion"):
        word = "占道施工" if params["event_type"] == "workzone" else "缓行拥堵"
        alias = EDGE_ALIAS.get(params["event_edge"], EDGE_ALIAS["N2C"])
        event_side = (marker or {}).get("side") or alias["side"]
        event_note = (f"{event_side}"
                      f" {params['event_start_s']}~{params['event_end_s']} s {word}")
    decision_line = ""
    if decision:
        n = decision["numbers"]
        decision_line = (f"- 实测推演数字：固定配时最大排队 "
                         f"{n['max_queue_veh_static']} 辆，感应控制相对固定配时"
                         f"平均等待变化 {n['waiting_drop_pct']}%")
        if n["clear_advance_s"] is not None:
            decision_line += f"，排队消散提前 {n['clear_advance_s']} 秒"
        decision_line += "。\n"
    prompt = (
        "你是交通工程评审专家。下面是同一路口、同一车流、固定随机种子 42 下，"
        "只改变信号控制策略的两次 SUMO 真跑结果。\n"
        + "\n".join(f"- {brief(r)}" for r in rows) + "\n"
        + f"- 实验条件：南北 {params['ns_vph']} veh/h，东西 {params['ew_vph']} veh/h，"
          f"时长 {params['duration_s']} s，默认公交 {'开' if params['include_bus'] else '关'}，{event_note}。\n"
        + decision_line
        + "请写一段约 100 字（80~130 字）的中文诊断点评：指出哪种策略更优、"
        "给出 1~2 个关键数字支撑、说明施工/公交的影响、给一条可操作建议。"
        "只能引用上面给出的数字，不得编造新数字、新场景或未执行的实验；"
        "不得声称重新运行或修改过参数；数据不支持某项判断时就不写该项。"
        "只输出点评正文，不要标题、不要 XML、不要代码、不要 Markdown 符号。"
    )
    started = time.time()
    text = ""
    error = ""
    if not cfg["api_key"]:
        error = "未配置 DASHSCOPE_API_KEY"
    else:
        try:
            resp = _client(cfg).chat.completions.create(
                model=cfg["model"],
                messages=[{"role": "user", "content": prompt}],
                temperature=0.3,
                max_tokens=400,
            )
            text = _strip_think(resp.choices[0].message.content or "").strip()
            text = re.sub(r"[#*`>]", "", text).strip()
        except Exception as exc:
            error = f"{type(exc).__name__}: {str(exc)[:200]}"

    if not text:
        a, b = rows[0], rows[1] if len(rows) > 1 else rows[0]
        better = "感应控制" if a["mean_speed_ms"] >= b["mean_speed_ms"] else "固定配时"
        text = (f"同一车流、随机种子 42 下，{better}表现更优：平均速度 "
                f"{a['mean_speed_ms']} m/s 对 {b['mean_speed_ms']} m/s，"
                f"平均等待 {a['avg_waiting_time_s']} s 对 {b['avg_waiting_time_s']} s。"
                f"{event_note}。建议在该需求水平下优先采用{better}，"
                f"并对施工进口设置前置诱导与时段性配时优化。")
        error = error or "模型无有效输出，已用规则模板"
    if len(text) > 160:
        text = text[:157] + "…"
    log.append({
        "stage": "llm_diagnose",
        "model": cfg["model"],
        "elapsed_s": round(time.time() - started, 2),
        "mode": "llm" if not error else "rule_fallback",
        "text": text,
        "error": error or None,
        "note": "点评基于真实 tripinfo 指标，千问只输出纯文本",
    })
    return text


def _row_line(row: dict[str, Any]) -> str:
    name = "感应控制" if row.get("strategy") == "actuated" else "固定配时"
    return (f"{name}：平均速度 {row.get('mean_speed_ms')} m/s，"
            f"平均等待 {row.get('avg_waiting_time_s')} s，"
            f"平均行程 {row.get('avg_travel_time_s')} s，"
            f"完成车辆 {row.get('vehicles_completed')} 辆，"
            f"平均排队 {row.get('avg_queue_veh')} 辆")


def answer_followup(user_text: str, prev_params: dict[str, Any] | None,
                    prev_rows: list[dict[str, Any]], prev_diagnosis: str,
                    cfg: dict[str, str], log: list[dict]) -> str:
    """「提问不重跑」：只基于上一轮真实指标作答；无模型时退回规则模板。"""
    started = time.time()
    if not prev_rows:
        return ("目前还没有上一轮的仿真结果可以作为依据。先描述一个场景"
                "（例如「南北 600 东西 400 跑 600 秒」）跑一次，再追问原因，"
                "我就能基于实测指标回答。")
    lines = "\n".join(f"- {_row_line(r)}" for r in prev_rows)
    prompt = (
        f"【上一轮实验条件】{json.dumps(_brief_params(prev_params), ensure_ascii=False)}\n"
        f"【上一轮真实指标】\n{lines}\n"
        + (f"【上一轮诊断点评】{prev_diagnosis}\n" if prev_diagnosis else "")
        + f"【用户追问】{user_text}\n请基于以上数字回答。"
    )
    text = ""
    error = ""
    if not cfg["api_key"]:
        error = "未配置 DASHSCOPE_API_KEY"
    else:
        try:
            resp = _client(cfg).chat.completions.create(
                model=cfg["model"],
                messages=[{"role": "system", "content": ASK_SYSTEM_PROMPT},
                          {"role": "user", "content": prompt}],
                temperature=0.2, max_tokens=320,
            )
            text = _strip_think(resp.choices[0].message.content or "").strip()
            text = re.sub(r"[#*`>]", "", text).strip()
        except Exception as exc:
            error = f"{type(exc).__name__}: {str(exc)[:200]}"

    if not text:
        a = prev_rows[0]
        b = prev_rows[1] if len(prev_rows) > 1 else a
        a_name = "感应控制" if a.get("strategy") == "actuated" else "固定配时"
        b_name = "感应控制" if b.get("strategy") == "actuated" else "固定配时"
        text = (f"按上一轮实测（未重跑仿真）：{a_name}平均等待 "
                f"{a.get('avg_waiting_time_s')} s、平均速度 {a.get('mean_speed_ms')} m/s、"
                f"完成 {a.get('vehicles_completed')} 辆；{b_name}对应为 "
                f"{b.get('avg_waiting_time_s')} s、{b.get('mean_speed_ms')} m/s、"
                f"{b.get('vehicles_completed')} 辆。两者同车流、同种子 42，"
                f"差异只来自信号控制策略。")
        error = error or "模型无有效输出，已用规则模板"
    if len(text) > 180:
        text = text[:177] + "…"
    log.append({
        "stage": "llm_answer",
        "model": cfg["model"],
        "elapsed_s": round(time.time() - started, 2),
        "mode": "llm" if not error else "rule_fallback",
        "text": text,
        "error": error or None,
        "note": "提问不重跑：仅基于上一轮真实指标作答，未触发 SUMO",
    })
    return text


# --------------------------------------------------------------------------
# 四个受控 SUMO Skill
# --------------------------------------------------------------------------
def skill_set_demand(params: dict[str, Any], pairs: list[tuple[str, str]],
                     out_dir: Path, log: list[dict],
                     runtime: dict | None = None) -> Path:
    """Skill 1 改流量：逐进口写 trips（不指定跟驰/换道模型）。

    SUMO 默认 Krauss 跟驰 + 默认换道模型在此完全保留：vType 只给几何与
    速度上限，不写 carFollowModel / laneChangeModel。
    动态网格用 runtime.edge_flows（逐进口），预设单路口用方向均分回退。
    """
    if runtime is not None and runtime.get("edge_flows"):
        side_of: dict[str, str] = {}
        for entry in runtime["scene"].get("entry_edges", []):
            side_of[entry["id"]] = (entry.get("side") or "").strip()
        edge_flows = runtime["edge_flows"]
    else:
        side_of = {
            entry["id"]: (entry.get("side") or "").strip()
            for entry in load_scene(SCENE_ID).get("entry_edges", [])
        }
        edge_flows = None
    duration = params["duration_s"]
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        "<routes>",
        # 不写 carFollowModel / laneChangeModel -> SUMO 内置默认 rule-based
        '    <vType id="car" vClass="passenger" length="5.0" minGap="2.5" '
        'maxSpeed="13.89" accel="2.6" decel="4.5" sigma="0.5"/>',
    ]
    for idx, (src, dst) in enumerate(pairs, 1):
        if edge_flows is not None and src in edge_flows:
            per = edge_flows[src]
        else:
            side = side_of.get(src, "")
            total = params["ns_vph"] if side in {"北", "南"} else params["ew_vph"]
            per = total / 2.0  # 预设单路口：同一方向两个进口均分
        if per <= 0:
            continue  # 该进口无车流：不写 flow，避免 duarouter 报无效 repetition rate
        lines.append(
            f'    <flow id="f{idx}_{src}_{dst}" type="car" begin="0" '
            f'end="{duration}" vehsPerHour="{per:g}" from="{src}" to="{dst}" '
            f'departLane="best" departSpeed="max"/>'
        )
    skill_add_default_bus(params, pairs, lines, log)
    # 施工附加文件里也会引用公交 vType，无需重复
    lines.append("</routes>")
    path = out_dir / "trips.trips.xml"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    flow_note = ("逐进口 flow（来自 direction_flows）" if edge_flows is not None
                 else "分向 flow（方向均分）")
    log.append({
        "stage": "skill", "name": "set_demand",
        "params": {"direction_flows": params.get("direction_flows"),
                   "ns_vph": params["ns_vph"], "ew_vph": params["ew_vph"],
                   "duration_s": duration, "seed": SEED},
        "outputs": ["trips.trips.xml"],
        "note": f"{flow_note}；跟驰/换道沿用 SUMO 默认模型，未写任何行为模型参数",
    })
    return path


def skill_add_default_bus(params: dict[str, Any], pairs: list[tuple[str, str]],
                          lines: list[str], log: list[dict]) -> None:
    """Skill 2 默认公交：一条固定线路、固定发车间隔的公交流。

    只声明 vClass=bus，其余车型/跟驰/换道/发车全部用 SUMO 默认 rule-based。
    """
    if not params["include_bus"]:
        log.append({"stage": "skill", "name": "add_default_bus",
                    "params": {"include_bus": False}, "outputs": [],
                    "note": "未启用，跳过"})
        return
    lines.insert(2, '    <vType id="bus" vClass="bus"/>')
    src, dst = pairs[0]  # 取第一条南北向 OD 作为默认公交线路
    lines.append(
        f'    <flow id="bus_default" type="bus" begin="0" '
        f'end="{params["duration_s"]}" period="{BUS_PERIOD_S}" from="{src}" to="{dst}" '
        f'line="B1" departLane="best"/>'
    )
    log.append({
        "stage": "skill", "name": "add_default_bus",
        "params": {"enabled": True, "period_s": BUS_PERIOD_S, "route": f"{src} -> {dst}",
                   "line": "B1"},
        "outputs": ["trips.trips.xml"],
        "note": "vClass=bus + period 固定发车；车型/跟驰/换道均为 SUMO 默认",
    })


def workzone_marker(params: dict[str, Any],
                    runtime: dict | None = None) -> dict[str, Any] | None:
    """施工标注坐标。动态网格从真实路网几何算；预设单路口用固定几何。"""
    if params["event_type"] not in ("workzone", "congestion"):
        return None
    if runtime is not None and runtime.get("dynamic"):
        edge = gs.resolve_event_edge(runtime, params.get("event_position"))
        if edge is None:
            edge = gs.resolve_event_edge(runtime, params["event_edge"])
        if edge is None:
            return None
        marker = gs.event_marker(runtime, edge, params)
        marker["event_position"] = params.get("event_position", "")
        return marker
    alias = params["event_edge"]
    info = EDGE_ALIAS[alias]
    cx, cy = 200.0, 200.0  # 路口 A0 中心（single_tls）
    d = 45.0
    lateral = {"N2C": 196.8, "S2C": 203.2, "E2C": 203.2, "W2C": 196.8}[alias]
    if alias == "N2C":
        x, y = lateral, cy + d
    elif alias == "S2C":
        x, y = lateral, cy - d
    elif alias == "E2C":
        x, y = cx + d, lateral
    else:
        x, y = cx - d, lateral
    return {
        "edge": info["edge"], "alias": alias, "side": info["side"],
        "x": round(x, 1), "y": round(y, 1),
        "start_s": params["event_start_s"], "end_s": params["event_end_s"],
        "label": ("🚧 缓行拥堵区" if params["event_type"] == "congestion"
                  else "🚧 占道施工区"),
        "event_type": params["event_type"],
        "event_position": params.get("event_position", ""),
    }


def skill_inject_workzone(params: dict[str, Any], out_dir: Path,
                          log: list[dict],
                          runtime: dict | None = None) -> tuple[Path | None, dict | None]:
    """Skill 3 占道施工：SUMO 原生 variableSpeedSign 分时段限速。

    一条车道近乎封闭（0.5 m/s），另一条缓行（2.0 m/s），车辆由 SUMO
    默认换道/跟驰模型自行绕行与排队，无需手工改写车辆行为。车道数从真实
    路网读取：预设单路口每条进口 2 车道，动态网格每条 1 车道。
    """
    marker = workzone_marker(params, runtime)
    if marker is None:
        log.append({"stage": "skill", "name": "inject_workzone",
                    "params": {"event_type": "none"}, "outputs": [],
                    "note": "无事件，跳过"})
        return None, None
    edge = marker["edge"]
    if runtime is not None and runtime.get("dynamic"):
        lane_count = 1
        for e in runtime["scene"].get("entry_edges", []):
            if e["id"] == edge:
                lane_count = max(1, int(e.get("lanes") or 1))
                break
    else:
        lane_count = 2
    lanes = [f"{edge}_{i}" for i in range(lane_count)]
    t0, t1 = params["event_start_s"], params["event_end_s"]
    nominal = 13.89
    speeds = (CONGESTION_SPEEDS if params["event_type"] == "congestion"
              else (0.5, 2.0))
    lines = ['<?xml version="1.0" encoding="UTF-8"?>', "<additional>"]
    for i, lane in enumerate(lanes):
        slow = speeds[0] if i == 0 else speeds[1]
        lines += [
            f'    <variableSpeedSign id="wz_{lane}" lanes="{lane}">',
            f'        <step time="0" speed="{nominal}"/>',
            f'        <step time="{t0}" speed="{slow}"/>',
            f'        <step time="{t1}" speed="{nominal}"/>',
            "    </variableSpeedSign>",
        ]
    lines.append("</additional>")
    path = out_dir / "workzone.add.xml"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    used_speeds = [speeds[0] if i == 0 else speeds[1] for i in range(lane_count)]
    log.append({
        "stage": "skill", "name": "inject_workzone",
        "params": {"edge": edge, "event_position": params.get("event_position"),
                   "event_type": params["event_type"], "lane_count": lane_count,
                   "lane_speeds_ms": used_speeds,
                   "start_s": t0, "end_s": t1},
        "outputs": ["workzone.add.xml"],
        "marker": marker,
        "note": "SUMO variableSpeedSign 分时段限速；车辆减速/换道由默认模型处理",
    })
    return path, marker


def skill_signal_program(strategy: str, out_dir: Path,
                         log: list[dict], params: dict | None = None,
                         runtime: dict | None = None) -> Path:
    """Skill 4 信号控制：预设复制原生 tlLogic；动态网格按配时参数生成。

    actuated = SUMO 内置感应控制，static = 固定配时，均为 rule-based。
    动态网格的相位灯色复用 netgenerate 路网模板，只重算时长/绿信比。
    """
    if runtime is not None and runtime.get("dynamic"):
        return gs.build_tls_additional(runtime, strategy, params or {},
                                       out_dir, log)
    src = ROOT / "scenes" / SCENE_ID / f"tls_{strategy}.add.xml"
    if not src.is_file():
        raise RuntimeError(f"缺少信号策略附加文件: {src}")
    dst = out_dir / src.name
    shutil.copy2(src, dst)
    log.append({
        "stage": "skill", "name": "signal_program",
        "params": {"strategy": strategy},
        "outputs": [src.name],
        "note": f"SUMO 内置 {'感应控制 actuated' if strategy == 'actuated' else '固定配时 static'}，rule-based",
    })
    return dst


# --------------------------------------------------------------------------
# 运行编排
# --------------------------------------------------------------------------
def _write_tls_dump(out_dir: Path, tls_ids: list[str]) -> Path | None:
    if not tls_ids:
        return None
    events = "\n".join(
        f'    <timedEvent type="SaveTLSStates" source="{tid}" dest="tls_states.xml"/>'
        for tid in tls_ids
    )
    path = out_dir / "tls_dump.add.xml"
    path.write_text(
        f'<?xml version="1.0" encoding="UTF-8"?>\n<additional>\n{events}\n</additional>\n',
        encoding="utf-8",
    )
    return path


def _write_cfg(out_dir: Path, net_name: str, routes_name: str,
               additionals: list[str], duration: int) -> Path:
    add = (f'\n        <additional-files value="{",".join(additionals)}"/>'
           if additionals else "")
    cfg = f"""<?xml version="1.0" encoding="UTF-8"?>
<configuration>
    <input>
        <net-file value="{net_name}"/>
        <route-files value="{routes_name}"/>{add}
    </input>
    <time><begin value="0"/><end value="{duration}"/></time>
    <output>
        <tripinfo-output value="tripinfo.xml"/>
        <summary-output value="summary.xml"/>
        <fcd-output value="fcd.xml"/>
        <queue-output value="queue.xml"/>
    </output>
    <processing><time-to-teleport value="300"/><seed value="{SEED}"/></processing>
    <report><no-step-log value="true"/></report>
</configuration>
"""
    path = out_dir / "sim.sumocfg"
    path.write_text(cfg, encoding="utf-8")
    return path


def _run_sumo(sumo: Path, out_dir: Path, duration: int,
              strategy: str, log: list[dict]) -> dict[str, Any]:
    cfg = out_dir / "sim.sumocfg"
    cmd = [str(sumo), "-c", cfg.name, "--seed", str(SEED),
           "--end", str(duration), "--no-step-log", "true", "--no-warnings"]
    started = time.time()
    proc = subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
        stdin=subprocess.DEVNULL, cwd=str(out_dir), timeout=600,
    )
    elapsed = round(time.time() - started, 2)
    out = (proc.stdout or "") + (proc.stderr or "")
    (out_dir / "sumo.log").write_text(out, encoding="utf-8")
    if proc.returncode != 0:
        raise RuntimeError(f"sumo({strategy}) 退出码 {proc.returncode}：{out[-1500:]}")
    frames = 0
    fcd = out_dir / "fcd.xml"
    if fcd.is_file():
        frames = sum(1 for _ in ET.parse(fcd).getroot().iter("timestep"))
    log.append({
        "stage": "sumo", "strategy": strategy,
        "command": " ".join(Path(c).name if i == 0 else c for i, c in enumerate(cmd)),
        "returncode": proc.returncode, "elapsed_s": elapsed,
        "fcd_frames": frames, "log_tail": out[-400:],
    })
    return {"elapsed_s": elapsed, "frames": frames}


def _metrics_row(result: dict, strategy: str, out_dir: Path) -> dict[str, Any]:
    m = result["metrics"]
    return {
        "strategy": strategy,
        "mean_speed_ms": m["mean_speed_ms"]["value"],
        "avg_waiting_time_s": m["avg_waiting_time_s"],
        "max_waiting_time_s": m["max_waiting_time_s"],
        "avg_travel_time_s": m["avg_travel_time_s"],
        "avg_time_loss_s": m["avg_time_loss_s"],
        "vehicles_completed": m["vehicles_completed"],
        "avg_queue_veh": m.get("avg_queue_veh"),
        "max_queue_veh": m.get("max_queue_veh"),
        "run_dir": str(out_dir.relative_to(ROOT)).replace("\\", "/"),
    }


# --------------------------------------------------------------------------
# 设计稿口径：4 阶段工具调用 + 基于真实数字的推演结论
# --------------------------------------------------------------------------
def _sumo_version(sumo: Path) -> str:
    """读本机 SUMO 版本，决策输出里不写死版本号。"""
    try:
        out = subprocess.run([str(sumo), "--version"], capture_output=True,
                             text=True, encoding="utf-8", errors="replace",
                             timeout=20).stdout or ""
        m = re.search(r"(\d+\.\d+(?:\.\d+)?)", out)
        return m.group(1) if m else "1.28"
    except Exception:
        return "1.28"


def _queue_clear_time(queue_path: Path, edge: str, t0: float, t1: float,
                      duration: float, threshold: float | None = None) -> float:
    """事件结束后，该进口道排队最后一次超过事前基线、之后不再反弹的时刻。

    返回该时刻 +1 s；若直到仿真结束仍在高位则返回结束时刻。比
    「首次连续 5 s 低于阈值」稳健：不会被施工刚结束时一个绿灯周期
    短暂清空误判为已消散。排队长度（米）按 7.5 m/辆折算。
    """
    try:
        steps = parse_queue(str(queue_path), [edge])
    except Exception:
        return float(duration)
    series = [(float(s["time"]), s["length_m"] / VEH_SPACING_M) for s in steps]
    if not series:
        return float(duration)
    if threshold is None:
        pre = [v for t, v in series if t < max(t0, 1.0)]
        if not pre:
            pre = [v for _, v in series[:max(1, len(series) // 5)]]
        baseline = sum(pre) / len(pre) if pre else 0.0
        threshold = max(baseline + 0.5, baseline * 1.2)
    last_spike = None
    for t, v in series:
        if t >= t1 and v > threshold:
            last_spike = t
    if last_spike is None:
        return float(t1)
    return float(min(last_spike + 1, duration))


def build_decision(params: dict, rows: list[dict], base: Path,
                   marker: dict | None = None) -> dict:
    """推演结论：数字全部来自真实 tripinfo / queue.xml，不写死、不臆造。"""
    a = next((r for r in rows if r["strategy"] == "actuated"), rows[0])
    s = next((r for r in rows if r["strategy"] == "static"), rows[-1])
    wa, ws = float(a["avg_waiting_time_s"] or 0), float(s["avg_waiting_time_s"] or 0)
    drop = round((ws - wa) / ws * 100, 1) if ws > 0 else 0.0
    maxq_s = s.get("max_queue_veh") or 0
    maxq_a = a.get("max_queue_veh") or 0
    has_event = params["event_type"] in ("workzone", "congestion")

    alias = EDGE_ALIAS.get(params["event_edge"], EDGE_ALIAS["N2C"])
    event_edge = (marker or {}).get("edge") or alias["edge"]
    event_side = (marker or {}).get("side") or alias["side"]

    clear_adv = None
    clear_threshold = None
    if has_event:
        edge = event_edge
        t0, t1 = params["event_start_s"], params["event_end_s"]
        # 两策略共用同一阈值（施工前排队基线的均值），保证可比；
        # 否则基线低的一方阈值更严，会得出虚假的「消散滞后」。
        def _pre_baseline(path: Path) -> float:
            try:
                vals = [s["length_m"] / VEH_SPACING_M
                        for s in parse_queue(str(path), [edge])
                        if float(s["time"]) < max(t0, 1.0)]
                return sum(vals) / len(vals) if vals else 0.0
            except Exception:
                return 0.0
        common = (_pre_baseline(base / "actuated" / "queue.xml")
                  + _pre_baseline(base / "static" / "queue.xml")) / 2
        clear_threshold = round(max(common + 0.5, common * 1.2), 2)
        ca = _queue_clear_time(base / "actuated" / "queue.xml", edge, t0, t1,
                               params["duration_s"], clear_threshold)
        cs = _queue_clear_time(base / "static" / "queue.xml", edge, t0, t1,
                               params["duration_s"], clear_threshold)
        clear_adv = int(round(cs - ca))

    if drop > 0:
        wait_clause = f"平均等待时间下降 {abs(drop)}%"
    elif drop < 0:
        wait_clause = f"平均等待时间反而上升 {abs(drop)}%"
    else:
        wait_clause = "平均等待时间基本持平"

    if has_event:
        side = event_side
        word = "占道施工" if params["event_type"] == "workzone" else "缓行拥堵"
        if clear_adv is not None and clear_adv > 0:
            clear_clause = f"该进口道排队消散提前 {clear_adv} 秒"
        elif clear_adv is not None and clear_adv < 0:
            clear_clause = f"该进口道排队消散反而滞后 {abs(clear_adv)} 秒"
        else:
            clear_clause = "两种策略的排队消散时点接近"
        headline = (f"{side}{word}使固定配时最大排队达 {maxq_s} 辆；切换为感应控制后"
                    f"绿灯随排队动态延长，{wait_clause}，{clear_clause}。")
    else:
        headline = (f"同一车流下切换为感应控制，{wait_clause}；固定配时最大排队 "
                    f"{maxq_s} 辆，感应控制 {maxq_a} 辆。")

    return {
        "has_event": has_event,
        "numbers": {
            "max_queue_veh_static": maxq_s,
            "max_queue_veh_actuated": maxq_a,
            "waiting_drop_pct": drop,
            "clear_advance_s": clear_adv,
            "clear_threshold_veh": clear_threshold,
            "clear_definition": "两策略共用施工前排队基线阈值；事件结束后排队最后一次超过阈值、之后不再反弹的时刻之差",
        },
        "headline": headline,
    }


def build_tool_calls(params: dict, cases: dict, sumo_wall_s: float,
                     sumo_version: str, runtime: dict | None = None) -> list[dict]:
    """4 阶段工具调用（设计稿口径），参数全部为真实执行值。"""
    if runtime is not None and runtime.get("dynamic"):
        net_args = {"net": params["template"],
                    "grid_n": runtime["grid_n"],
                    "junctions": runtime["scene"].get("junction_count"),
                    "grid_length_m": params["grid_length_m"]}
    else:
        net_args = {"net": params["template"], "scene_id": SCENE_ID}
    demand_args = dict(params.get("direction_flows") or {})
    demand_args.update({"include_bus": params["include_bus"],
                        "duration_s": params["duration_s"]})
    calls = [
        {"phase": "select_road_net", "tool": "select_road_net", "args": net_args},
        {"phase": "set_traffic_demand", "tool": "set_traffic_demand",
         "args": demand_args},
    ]
    if params["event_type"] != "none":
        calls.append({"phase": "inject_road_event", "tool": "inject_road_event",
                      "args": {"type": params["event_type"],
                               "position": params.get("event_position"),
                               "edge": params["event_edge"],
                               "t": [params["event_start_s"],
                                      params["event_end_s"]]}})
    else:
        calls.append({"phase": "inject_road_event", "tool": "inject_road_event",
                      "args": {"type": "none"}})
    dual_args = {"left": params["left"], "right": params["right"],
                 "seed": params["seed"]}
    if runtime is not None and runtime.get("dynamic"):
        dual_args.update({"cycle_s": params["cycle_s"],
                          "green_split": params["green_split"]})
    calls.append({"phase": "run_dual_and_explain", "tool": "run_dual_and_explain",
                  "args": dual_args})
    frames = sum(int(c.get("frame_count") or 0) for c in cases.values())
    calls.append({
        "phase": "sumo", "tool": "sumo",
        "line": (f"SUMO {sumo_version} Finished in {sumo_wall_s}s "
                  f"(seed={params['seed']}, frames={frames})"),
        "args": {},
    })
    return calls


def _load_prev_view(case_id: str) -> dict[str, Any] | None:
    """读上一轮落盘结果（供「提问不重跑」取真实指标）；老产物只有 compare.json 也兼容。"""
    cid = (case_id or "").strip()
    if not cid or any(ch in cid for ch in ("/", "\\")) or ".." in cid:
        return None
    d = ROOT / "runs" / "chat_sim" / cid
    for name in ("view.json", "compare.json"):
        f = d / name
        if not f.is_file():
            continue
        try:
            obj = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(obj, dict):
            return None
        if name == "compare.json":
            obj = {"params": obj.get("params"), "compare": obj}
        return obj
    return None


def build_suggestions(params: dict[str, Any],
                      rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """根据本轮结果给最多 4 条「一键续跑」建议（纯规则、不调模型）。

    每条 {label, text, patch}：前端把 patch 直接回传即可确定性重跑，
    text 是给人看的一句话（用户照着重新输入也能复现同一组参数）。
    """
    out: list[dict[str, Any]] = []
    dur = int(params.get("duration_s") or 600)
    ns = float(params.get("ns_vph") or 0)
    ew = float(params.get("ew_vph") or 0)

    def add(label: str, text: str, patch: dict[str, Any]) -> None:
        if len(out) >= 4 or any(s["patch"] == patch for s in out):
            return
        try:
            cand = validate_params({**params, **patch})
        except Exception:
            return
        if all(cand.get(k) == params.get(k) for k in MERGE_KEYS):
            return  # patch 没带来任何净变化，不推荐
        out.append({"label": label, "text": text, "patch": patch})

    # 1) 流量还没到 900：在较大的那个方向上继续加压，看会不会接近 / 越过饱和
    if ns >= ew and ns < 900:
        add("试 900 辆/小时 看会不会饱和",
            f"南北 900 东西 {ew:g} 跑 {dur} 秒", {"ns_vph": 900})
    elif ew < 900:
        add("试 900 辆/小时 看会不会饱和",
            f"南北 {ns:g} 东西 900 跑 {dur} 秒", {"ew_vph": 900})

    # 2) 周期 / 绿信比只对动态网格生效：预设单路口改它不生效，不瞎推荐
    if str(params.get("template") or "").startswith("grid_"):
        if int(params.get("cycle_s") or 90) != 60:
            add("信号周期降到 60 秒", "信号周期改成 60 秒再跑", {"cycle_s": 60})

    # 3) 事件：无事件 → 加一个北进口占道；有事件 → 去掉事件跑基准
    if params.get("event_type") == "none":
        t0 = max(10, dur // 6)
        t1 = min(dur - 10, t0 + max(60, dur // 2))
        add("北进口加占道施工", f"北进口 {t0}~{t1} 秒占道施工再跑",
            {"event_type": "workzone", "event_edge": "N2C",
             "event_position": "北第一个进口",
             "event_start_s": t0, "event_end_s": t1})
    else:
        add("去掉事件跑无事件基准", "去掉施工事件再跑", {"event_type": "none"})

    # 4) 公交
    if not params.get("include_bus"):
        add("加一路默认公交", "加默认公交再跑", {"include_bus": True})
    return out[:4]


def simulate(user_text: str, out_root: Path | None = None,
             context: dict[str, Any] | None = None,
             progress=None) -> dict[str, Any]:
    """主入口：解析（含多轮续写 / 意图路由）-> 选路网 -> 4 Skill -> 双策略真跑 -> 完整结果。

    context 可选：{"prev_params": 上一轮 params, "prev_case_id": 上一轮 case_id,
                   "patch": 结构化改动（建议按钮用，命中则不调模型）}
    progress 可选：回调函数，每落一条阶段日志同步触发（serve_chat 用作实时进度）。
    返回 kind="run"（跑完 SUMO，带 cases/compare/suggestions）或
    kind="answer"（追问，不跑 SUMO，带 answer）。
    """
    started = time.time()
    cfg = load_llm_config()
    log: list[dict[str, Any]] = _Log(progress)
    ctx = context if isinstance(context, dict) else {}
    base_params = _base_from_prev(ctx.get("prev_params"))
    prev_case_id = str(ctx.get("prev_case_id") or "").strip()
    patch = ctx.get("patch") if isinstance(ctx.get("patch"), dict) else None

    intent = "run"
    new_scene = False
    params: dict[str, Any]
    if patch:
        # 建议按钮 / 结构化修改：不调模型，直接在上一轮参数上覆盖（确定性路径）
        changes = _normalize_changes(patch)
        params = _merge_params(base_params, changes)
        log.append({"stage": "param_patch", "mode": "patch",
                    "base_case_id": prev_case_id or None,
                    "changes": {k: params.get(k)
                                for k in _changed_fields(base_params, params)},
                    "note": "结构化修改：不调用模型，直接在上一轮参数上覆盖"})
    else:
        parsed = parse_requirement(user_text, cfg, log, base_params=base_params)
        intent, params = parsed["intent"], parsed["params"]
        new_scene = bool(parsed.get("new_scene"))
        if new_scene:
            # 模型判定为新场景：不沿用上一轮，改动回显与 lineage 都归零
            base_params = None
            prev_case_id = ""
        if log and isinstance(log[-1], dict):
            log[-1]["context_case_id"] = prev_case_id or None

    # 提问不重跑：只基于上一轮真实结果作答，不建目录、不启动 SUMO
    if intent == "ask":
        prev = _load_prev_view(prev_case_id) or {}
        prev_rows = ((prev.get("compare") or {}).get("rows") or [])
        answer = answer_followup(user_text, params, prev_rows,
                                 prev.get("diagnosis") or "", cfg, log)
        log.append({"stage": "done", "elapsed_s": round(time.time() - started, 2),
                    "out_dir": None, "note": "提问路由：未启动 SUMO"})
        return {
            "ok": True,
            "kind": "answer",
            "case_id": prev_case_id or None,
            "params": params,
            "answer": answer,
            "agent_log": log,
            "elapsed_s": round(time.time() - started, 2),
        }

    changed_fields = _changed_fields(base_params, params)

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
    base = (out_root or (ROOT / "runs" / "chat_sim")) / stamp
    base.mkdir(parents=True, exist_ok=True)
    try:
        (base / "meta.json").write_text(json.dumps({
            "case_id": stamp, "text": user_text,
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "params": params, "context_case_id": prev_case_id or None,
            "changed_fields": changed_fields,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass

    sumo, duarouter, sumo_home = find_sumo_tools()
    netgenerate = Path(sumo_home) / "bin" / "netgenerate.exe"
    if not netgenerate.is_file():
        netgenerate = Path(shutil.which("netgenerate") or "")
    tools = {"sumo": sumo, "duarouter": duarouter, "netgenerate": netgenerate}

    # Skill select_road_net：预设单路口 或 动态 N×N 网格（真实生成）
    runtime = gs.resolve_runtime(params, base, tools, log)
    scene = runtime["scene"]
    pairs = runtime["pairs"]
    net_src = Path(runtime["net"])
    if not net_src.is_file():
        raise RuntimeError(f"路网不存在: {net_src}")
    scene_id = runtime["scene_id"]

    # 一次性生成车流（两次运行共用，保证只有信号策略不同）
    trips = skill_set_demand(params, pairs, base, log, runtime)
    routes = base / "routes.rou.xml"
    run_duarouter(duarouter, net_src, trips, routes, SEED)
    log.append({"stage": "duarouter", "seed": SEED,
                "outputs": ["routes.rou.xml"],
                "note": "一次生成、两次共用，车流完全一致"})
    _, marker = skill_inject_workzone(params, base, log, runtime)

    cases: dict[str, dict] = {}
    rows: list[dict] = []
    sumo_wall_s = 0.0
    for strategy in ("actuated", "static"):
        out_dir = base / strategy
        out_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(net_src, out_dir / net_src.name)
        shutil.copy2(routes, out_dir / routes.name)

        tls_dump = _write_tls_dump(out_dir, tls_ids_in_net(net_src))
        additionals: list[str] = []
        signal = skill_signal_program(strategy, out_dir, log, params, runtime)
        additionals.append(signal.name)
        if tls_dump:
            additionals.append(tls_dump.name)
        if marker is not None:
            additionals.append("workzone.add.xml")
            shutil.copy2(base / "workzone.add.xml", out_dir / "workzone.add.xml")

        _write_cfg(out_dir, net_src.name, routes.name, additionals,
                   params["duration_s"])
        timing = _run_sumo(sumo, out_dir, params["duration_s"], strategy, log)
        sumo_wall_s += timing["elapsed_s"]

        result = compute_result(
            tripinfo_path=str(out_dir / "tripinfo.xml"),
            summary_path=str(out_dir / "summary.xml"),
            queue_path=str(out_dir / "queue.xml"),
            approach_edges=[s for s, _ in pairs],
            duration_s=params["duration_s"],
            meta={"scene_id": scene_id,
                  "params": {**params, "strategy": strategy},
                  "engine": {"wall_time_s": timing["elapsed_s"]}},
        )
        (out_dir / "result.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        rows.append(_metrics_row(result, strategy, out_dir))
        bundle = rp.build_replay_bundle_from_dir(out_dir, case_id=strategy)
        cases[strategy] = bundle

    # 指标对比（delta 相对 actuated）
    baseline = rows[0]
    for row in rows[1:]:
        def pct(v: float, b: float) -> float | None:
            return round((v - b) / b * 100, 1) if b else None
        row["delta_vs_actuated"] = {
            "mean_speed_ms_pct": pct(row["mean_speed_ms"], baseline["mean_speed_ms"]),
            "avg_waiting_time_s_pct": pct(row["avg_waiting_time_s"], baseline["avg_waiting_time_s"]),
            "avg_travel_time_s_pct": pct(row["avg_travel_time_s"], baseline["avg_travel_time_s"]),
        }
    net_desc = (f"{runtime['grid_n']}x{runtime['grid_n']} 动态信号网格"
                if runtime["dynamic"] else "预设单路口 single_tls")
    compare = {
        "schema_version": 1, "params": params, "baseline": "actuated",
        "rows": rows,
        "net_desc": net_desc,
        "note": f"同一路网（{net_desc}）/车流/seed=42，仅信号策略不同；百分比相对感应控制",
    }
    (base / "compare.json").write_text(
        json.dumps(compare, ensure_ascii=False, indent=2), encoding="utf-8")

    # 原子 Skill 归到设计稿 4 阶段（对外统一口径，内部实现不降级）
    for e in log:
        if e.get("stage") == "skill" and e.get("name") in PHASE_OF_SKILL:
            e["phase"] = PHASE_OF_SKILL[e["name"]]

    decision = build_decision(params, rows, base, marker)
    diagnosis = diagnose(params, rows, cfg, log, decision, marker)
    tool_calls = build_tool_calls(params, cases, round(sumo_wall_s, 2),
                                  _sumo_version(sumo), runtime)
    log.append({"stage": "done", "elapsed_s": round(time.time() - started, 2),
                "out_dir": str(base.relative_to(ROOT)).replace("\\", "/")})

    elapsed = round(time.time() - started, 2)
    # 落一份"不含轨迹"的轻量视图：历史回看时直接读它 + 现建回放包（不重跑 SUMO）
    try:
        (base / "view.json").write_text(json.dumps({
            "case_id": stamp, "text": user_text, "params": params,
            "scene_id": scene_id, "net_desc": net_desc, "compare": compare,
            "workzone": marker, "diagnosis": diagnosis, "tool_calls": tool_calls,
            "decision": decision, "agent_log": log,
            "changed_fields": changed_fields, "elapsed_s": elapsed,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass

    return {
        "ok": True,
        "kind": "run",
        "case_id": stamp,
        "params": params,
        "scene_id": scene_id,
        "net_desc": net_desc,
        "cases": cases,           # 双侧一次性完整轨迹 JSON
        "compare": compare,
        "workzone": marker,       # 施工标注坐标（无事件为 null）
        "diagnosis": diagnosis,
        "tool_calls": tool_calls,
        "decision": decision,
        "agent_log": log,
        "changed_fields": changed_fields,
        "new_scene": new_scene,
        "suggestions": build_suggestions(params, rows),
        "elapsed_s": elapsed,
    }


if __name__ == "__main__":
    text = " ".join(sys.argv[1:]) or "南北 600 东西 400，跑 600 秒，加公交，北进口 200 到 400 秒占道施工"
    try:
        res = simulate(text)
        print(json.dumps({
            "ok": res["ok"], "params": res["params"],
            "rows": res["compare"]["rows"],
            "workzone": res["workzone"],
            "diagnosis": res["diagnosis"],
            "tool_calls": [c["tool"] for c in res["tool_calls"]],
            "decision": res["decision"]["headline"],
            "numbers": res["decision"]["numbers"],
            "elapsed_s": res["elapsed_s"],
            "frames": {k: v["frame_count"] for k, v in res["cases"].items()},
            "log_stages": [x["stage"] for x in res["agent_log"]],
        }, ensure_ascii=False, indent=2))
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                         ensure_ascii=False, indent=2))
        raise
