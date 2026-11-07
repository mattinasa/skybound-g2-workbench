# ChatSUMO-Agent

## Team SkyBound shared baseline

This repository is the shared team baseline, not the unmodified upstream project.
Windows users should start with `setup_team_env.bat`, optional `local_env.bat`,
then `start_chatsumo.bat`.

For the T3 live vehicle and signal map, run `start_t3_map.bat` after setup. It
opens the live SUMO data API and the React canvas at `http://127.0.0.1:5180`.

Read [docs/三人统一基线操作说明.md](docs/三人统一基线操作说明.md) before
changing shared compatibility code.

---

## 二组 T4 + T5 交付：可视化工作台（2026-11-07）

对话之外，侧边栏提供一套"点着用"的工作台：选场景 → 选运行方式 → 填需求 → 选策略 → 运行 → 校验 / 导出。
**运行方式有两种，写的是同一个产物目录 `runs/session_chat`，读的是同一份 `result.json`**，
所以顶部指标卡、主区结果面板、导出区永远只有一个数。

| 运行方式 | 走的路 | 什么时候用 |
|---|---|---|
| ⚡ **T5 直跑**（默认） | `ui_workbench → t5/service.py → duarouter → SUMO → result.json` | 要出验收指标、要不消耗大模型额度、要两种策略对比 |
| 💬 对话 Agent | `ui_workbench 拼指令 → chat_turn → MCP → SUMO` | 要改路网 / 改信号 / 让模型解释结果 |

> 2026-11-07 之前，工作台的「运行」只是把一句英文指令投进对话框，"跑出来的数"取决于
> agent 当时怎么生成需求。现在默认走 T5，需求由 `scene.json` 的进出口边自动配对，
> 同一场景 + 同一组参数，谁点都得到同一个 `result.json`。

### 启动顺序（Windows）

```bat
setup_team_env.bat                      :: 首次：建 venv + 装依赖
start_chatsumo.bat                      :: ① Streamlit 主界面（8501）
.venv\Scripts\python.exe t3_live_server.py --loop   :: ② T3 实时数据服务（8765）
start_t3_map.bat                        :: ③ T3 地图前端（5180）
```

②③ 只影响"实时车辆与信号"面板，不启动也能正常跑仿真和指标。

### 工作台六步

| 步骤 | 位置 | 说明 |
|---|---|---|
| ① 选择场景 | 侧边栏顶部下拉 | 读 `scenes/index.json`，新增场景**不需要改代码** |
| ② 运行方式 | 单选 | ⚡ T5 直跑（默认）/ 💬 对话 Agent；场景缺进出口边时自动退回对话模式并说明原因 |
| ③ 需求参数 | 参数表单 | 范围来自 `scenes/<id>/scene.json` 的 `param_ranges`；vph 与 flows 二选一。T5 模式会把"车辆总数"折算成 veh/h 并回显 |
| ④ 信号策略 | 单选 | 仅 `tls.has_tls=true` 且有登记策略的场景显示（`single_tls`：actuated / static） |
| ⑤ 运行 | 按钮 | T5：「▶ 运行并出指标」「🔀 两条策略对比」（同需求同种子）；Agent：显示拼好的指令，「▶ 用这些设置运行」投进对话 |
| ⑥ 校验 / 导出 | 底部 | 「校验拦截」= 内置静态检查 + 一组 `check_scene.py`；导出支持单文件、zip、`result.json`、指标 CSV |

### 本次运行结果（主区面板）

T5 跑完，主区出现四张卡 + 对比表：

- **平均速度**（口径 `distance_weighted`，即 ΣrouteLength / Σduration）、**平均等待**、**需求完成率**、**折算通行能力**
- 展开「指标口径」能看到另外两种算法的值和偏差；偏差 ≥2% 会提示"报告里必须写清口径"
- 双策略对比会渲染成表格（速度 / 等待 / 行程 / 时间损失 / 完成车辆 + 相对基准的变化）
- 下载：`result.json`、指标 CSV、`compare.json`、打包 zip

命令行等价操作（不打开网页也能验证这条路通不通）：

```bat
.venv\Scripts\python.exe -m t5.service --scene single_tls --vph 600 --duration 600
.venv\Scripts\python.exe -m t5.service --scene single_tls --vph 600 --compare
```

### 实时车辆与信号（T3 图层）

iframe 嵌入 `http://127.0.0.1:5180`，按钮接 T3 的 REST 接口：

| 动作 | 接口 |
|---|---|
| 切场景 | `GET /api/scene?scene=<id>` → 状态变 `ready`，需再 start |
| 启动 | `GET /api/control?action=start`（UI 会先切场景再启动） |
| 暂停 / 继续 / 停止 | `GET /api/control?action=pause\|resume\|stop` |
| 读状态 | `GET /api/state` → `{ok, state:{status, time_s, vehicle_count, scene_id, ...}}` |

端口可用环境变量覆盖：`T3_LIVE_BASE`、`T3_MAP_URL`。

### 对比区"同条件"校验

两次运行要能比较策略，必须条件相同。对比区会逐项摆出场景 / 交通需求 / 时长 / 种子，
任一不一致就标红并声明"结论无效"；**信号策略本身是对比变量，只展示不判定**。
条件在点「用这些设置运行」的瞬间快照到 `active_run_settings`，之后改侧边栏不会污染历史记录。

### 测试

```bat
.venv\Scripts\python.exe tools\precheck.py                  :: 提交前四步门禁（依赖/编译/MCP契约/场景库）
.venv\Scripts\python.exe -m unittest test_workbench -v      :: 45 个用例，约 11 秒
.venv\Scripts\python.exe tools\run_bad_cases.py             :: 一组 4 个坏样本，逐条核对文案
```

`test_workbench.py` 覆盖：场景数据完整性、指令拼装、参数校验、同条件判定、坏样本报错、
侧边栏交互（AppTest，含"切场景参数串台"回归）、T5 直跑（含一条真启动 SUMO 的端到端用例）、整页冒烟。

### 常见问题

- **停止后点不动启动**：`stop` 会结束 SUMO 进程，服务端不支持热重启。重跑 `t3_live_server.py --loop` 再刷新页面。
- **切回上一个场景，参数回到默认值**：Streamlit 会清理未渲染控件的 state。已保证的是"不串台"（不会把 A 场景的数字带进 B 场景）。
- **`preset_grid3x3` 没有实时画面**：T3 图层只支持 `single_tls` / `single_test`，UI 会提示，指标运行不受影响。
- **密钥**：`local_env.bat` 含明文 key，已在 `.gitignore` 中，**不要提交**；仓库用 `local_env.bat.example` 作模板。

---

<p align="center">
  <strong>LLM-driven SUMO traffic simulation from natural-language instructions</strong>
</p>

<p align="center">
  Turn plain English prompts into network generation, traffic demand creation, simulation runs, and KPI analysis.
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white" alt="Python 3.10+">
  <img src="https://img.shields.io/badge/SUMO-required-F47D20" alt="SUMO required">
  <img src="https://img.shields.io/badge/OpenAI-API-412991?logo=openai&logoColor=white" alt="OpenAI API">
  <img src="https://img.shields.io/badge/UI-Streamlit-FF4B4B?logo=streamlit&logoColor=white" alt="Streamlit UI">
  <img src="https://img.shields.io/badge/License-MIT-green" alt="MIT License">
</p>

## Overview

ChatSUMO-Agent is a single-agent system that automates SUMO traffic simulation workflows from natural-language prompts.

Instead of manually stitching together network generation, route construction, simulation execution, and metric extraction, you can ask the agent to:

- build a road network from OpenStreetMap
- generate random traffic or OD-style flows
- run a SUMO simulation
- analyze outputs such as mean speed, travel time, emissions, and density

## Why It Is Useful

- **Natural-language control**: describe what you want instead of manually driving every SUMO tool.
- **End-to-end workflow**: go from prompt to network, routes, simulation, and metrics in one loop.
- **Modular provider design**: network building, routing, simulation, analysis, and modification are separated into MCP providers.
- **Local experimentation**: well-suited for prototyping traffic scenarios on a single machine.

## System Flow

```mermaid
flowchart LR
    A[User Prompt] --> B[LLM Planner]
    B --> C[ChatSUMO Agent]
    C --> D[Network Builder]
    C --> E[Traffic Generator]
    C --> F[SUMO Runner]
    C --> G[Metrics Analyzer]
    D --> H[Simulation Outputs and KPIs]
    E --> H
    F --> H
    G --> H
```

## Repository Layout

- `app_chat.py`: Streamlit chat UI
- `ui_workbench.py`: T4 工作台（场景下拉 / 参数表单 / 策略 / 校验 / 导出 / T3 实时图层）
- `compare_conditions.py`: T4 对比区"同条件"判定（纯逻辑，独立可测）
- `t3_live_server.py`: T3 实时数据服务（`/api/state`、`/api/control`、`/api/scene`）
- `agent/agent_mcp.py`: core agent loop
- `agent/llm_planner.py`: planner with OpenAI-based LLM calls and fallback logic
- `agent/event_planner.py`: event-planning logic for simulation actions
- `agent/network_rag.py`: network retrieval and context helpers
- `agent/traci_process.py`: TraCI process management helpers
- `agent/mcp_uplink.py`: MCP tool client and uplink logic
- `providers/`: MCP tool providers for network building, routing, simulation, metrics, and modification
- `scenes/`: 预设场景库（`index.json` + 每场景 `scene.json` / net / routes）
- `tools/`: `make_scene.py`（生成场景登记）、`check_scene.py`（一组校验脚本）、`run_bad_cases.py`（坏样本自测）
- `bad_cases/`: 一组下发的 4 个坏样本，用于验证报错提示
- `test_workbench.py`: T4 回归测试（unittest + Streamlit AppTest）

## Requirements

Before running the project, make sure you have:

- Python 3.10+
- SUMO installed and available on your `PATH`
- an OpenAI-compatible API key (optional for the V1 offline fallback)

The planner reads these environment variables:

- `OPENAI_API_KEY`
- `OPENAI_MODEL` default: `gpt-5.1-codex-mini`
- `OPENAI_TIMEOUT` default: `30`
- `OPENAI_BASE_URL` optional, for compatible gateways or proxies

In the Streamlit app, you can also set the SUMO installation path directly in the sidebar through `SUMO path / SUMO_HOME`, which helps when different users have different local SUMO install locations.

Example:

```bash
export OPENAI_API_KEY=your_api_key_here
export OPENAI_MODEL=gpt-5.1-codex-mini
export OPENAI_TIMEOUT=30
```

## Installation

```bash
git clone https://github.com/<your-username>/ChatSUMO-Agent.git
cd ChatSUMO-Agent
python -m venv .venv
source .venv/bin/activate
pip install -e .
```

If you prefer a non-editable install, use:

```bash
pip install .
```

## Quick Start

Launch the Streamlit app:

```bash
streamlit run app_chat.py
```

Then open the local Streamlit URL in your browser and try prompts like:

```text
Generate a traffic network in Troy with 1000 vehicles
```

```text
Generate flow from Main Street to State Street with 800 vph
```

```text
Run the simulation and report mean speed
```

## Typical Outputs

Runtime artifacts are generated under `runs/`, for example:

```text
runs/session_chat/
  Troy.net.xml
  routes.rou.xml
  sim.sumocfg
  tripinfo.xml
  edgedata.xml
  tti_log.json
```

These files are generated during execution and should not usually be committed.

## Notes and Limitations

- SUMO must be installed separately.
- The default planner depends on the OpenAI API.
- Planning quality depends on prompt quality and model behavior.
- The current repository is organized around a single-user local workflow.

## Development Focus

Current areas of improvement include:

- more reliable planning and error recovery
- richer traffic-control operations
- cleaner experiment and evaluation workflows
- improved packaging and reproducibility

## Citation

If you use this project in academic work, cite the relevant paper or project artifact used in your research.

## License

This project is licensed under the MIT License. See [LICENSE](./LICENSE) for details.
