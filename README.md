# ChatSUMO-Agent

## Team SkyBound shared baseline

This repository is the shared team baseline, not the unmodified upstream project.
Windows users should start with `setup_team_env.bat`, optional `local_env.bat`,
then `start_chatsumo.bat`.

For the T3 live vehicle and signal map, run `start_t3_map.bat` after setup. It
opens the live SUMO data API and the React canvas at `http://127.0.0.1:5180`.

Read [docs/三人统一基线操作说明.md](docs/三人统一基线操作说明.md) before
changing shared compatibility code.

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
- `agent/agent_mcp.py`: core agent loop
- `agent/llm_planner.py`: planner with OpenAI-based LLM calls and fallback logic
- `agent/event_planner.py`: event-planning logic for simulation actions
- `agent/network_rag.py`: network retrieval and context helpers
- `agent/traci_process.py`: TraCI process management helpers
- `agent/mcp_uplink.py`: MCP tool client and uplink logic
- `providers/`: MCP tool providers for network building, routing, simulation, metrics, and modification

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
