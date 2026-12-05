# AI 场景建模工作台（最终版）

左侧 35% 对话舱 + 右侧 65% 双地图指标对比舞台；自然语言驱动真实 SUMO
双策略仿真，一次性回传完整轨迹 JSON，右侧双地图立即 60FPS 插值播放。

## 启动

```bat
start_chat.bat
```

或命令行常驻：

```bat
.venv\Scripts\python.exe serve_chat.py --port 8080
```

打开 <http://127.0.0.1:8080/>。A 版只读演示（`serve_demo.py`）保持不动，
仍可用于线上回放，两者互不干扰。

## 密钥配置

`chat_sim.py` 从仓库根目录 `.env`（已被 `.gitignore` 忽略）读取三个变量：

```
DASHSCOPE_API_KEY=...
DASHSCOPE_BASE_URL=https://.../compatible-mode/v1
LLM_MODEL=qwen3.8-flash
```

用 `python-dotenv` 加载；缺字段时回退到 `OPENAI_API_KEY` / `OPENAI_BASE_URL` /
`OPENAI_MODEL`（兼容此前 `local_env.bat` 的配置）。**Key 绝不入库、不外发，
不写进任何日志或响应体。**

## 设计红线

1. 千问只做两件事：自然语言 → 结构化**参数 JSON**；真实指标 → **纯文本点评**。
   它**不产出任何 SUMO XML、代码或命令行**。
2. 车辆跟驰、换道、公交发车、信号控制全部使用 SUMO 内置默认 rule-based 模型：
   - 不写 `carFollowModel` / `laneChangeModel`（默认 Krauss + 默认换道）
   - 公交只声明 `vClass="bus"`，用 `period` 固定发车，其余车型参数全默认
   - 信号用场景自带的 `tls_actuated.add.xml` / `tls_static.add.xml`
     （SUMO 原生感应控制 / 固定配时）
3. 所有 `.rou.xml` / `.add.xml` / `.sumocfg` 由 Python 后端按白名单模板生成。
   参数越界一律钳制，不信任模型输出。

## 参数契约

对外口径与设计稿一致；内部另有一套兼容别名，设计稿的 JSON 可直接喂进
`validate_params()`。

```json
{
  "ns_vph": 600,        "南北向合计流量 veh/h，均分到北/南两个进口",
  "ew_vph": 400,        "东西向合计流量 veh/h，均分到东/西两个进口",
  "include_bus": true,  "是否加入默认公交（每 120 s 一辆，vClass=bus）",
  "duration_s": 600,    "仿真时长秒，60~1800",
  "event_type": "workzone",  "none | workzone | congestion",
  "event_edge": "N2C",  "N2C / S2C / E2C / W2C",
  "event_start_s": 200,
  "event_end_s": 400,
  "template": "cross_1x1",  "cross_1x1 | grid_2x2（后者【规划】）"
}
```

固定值（不由模型改写，保住可复现契约）：`left="actuated"`、`right="static"`、
`seed=42`。

| 设计稿 JSON 键 | 内部键 | 说明 |
|---|---|---|
| `net` | `template` | 路网模板 |
| `type` | `event_type` | 事件类型 |
| `target_edge` / `edge` | `event_edge` | 支持 `N2C_0` 带车道号写法，自动剥后缀 |
| `start_s` / `end_s` | `event_start_s` / `event_end_s` | 事件时间窗 |
| `t: [a,b]` | 同上 | 数组形式时间窗 |

`grid_2x2` 会显式回退到 `cross_1x1` 并在 `agent_log` 记原因：2x2 网格场景
（`single_test`）`has_tls=false`、`strategies=[]`，没有 actuated/static 信号
附加文件，接入后第 4 阶段双策略对比跑不通。按《方案讨论稿》V3
「不以接口占位冒充已完成」，不加假参数。

`event_edge` 语义别名 → `single_tls` 路网真实进口道：

| 别名 | edge | 含义 |
|---|---|---|
| N2C | `top0A0` | 北进口进路口 |
| S2C | `bottom0A0` | 南进口 |
| E2C | `right0A0` | 东进口 |
| W2C | `left0A0` | 西进口 |

## 四个受控 SUMO Skill（对外 = 设计稿 4 阶段）

| 阶段 | 作用 | 产物 |
|---|---|---|
| `select_road_net` | 选预设校验好的 `single_tls.net.xml`；`grid_2x2` 标【规划】 | `net.net.xml` |
| `set_traffic_demand` | 分向 flow + 可选默认公交（period 120s） | `trips.trips.xml` → `routes.rou.xml` |
| `inject_road_event` | `workzone` 双车道 VSS 限速（0.5 / 2.0 m/s）；`congestion` 两车道缓行限速（3.0 / 4.0 m/s），均带前端标注坐标 | `workzone.add.xml` |
| `run_dual_and_explain` | 同种子跑 actuated / static 两次命令行 sumo、打包双侧完整轨迹 + `compare.json`、千问基于真实指标写 100 字点评 | 全部轨迹与指标 |

内部仍保留 4 个原子 Skill（已实现的更强能力不降级、不重写）：
`skill_set_demand` / `skill_add_default_bus` / `skill_inject_workzone` /
`skill_signal_program`。`agent_log` 每条 `stage=skill` 带 `phase` 字段归到上述
4 阶段，前端决策输出按 4 阶段展示结构化 `tool_calls`。

车流经 `duarouter --seed 42` **一次性生成、两次共用**，保证只有信号策略不同。
事件用 SUMO 原生 `variableSpeedSign` 分时段限速（不是删车道、不是真封路），
车辆减速/换道/排队由默认 Krauss 跟驰 + LC2013 换道模型自行处理；
跟驰、换道、公交发车、信号控制全部为 SUMO 内置默认 rule-based。
参数越界一律钳制，千问失败回退规则参数，绝不写任何原始 XML。

## POST /api/chat_simulate

请求：

```json
{"text": "南北 800 东西 500，跑 600 秒，加公交，东进口 100~200 秒占道施工"}
```

响应（一次性全量，支持 gzip）：

| 字段 | 说明 |
|---|---|
| `params` | 校验后的参数（解析字段 + `template` + 固定 `left`/`right`/`seed` + 内部回退标记） |
| `cases.actuated` / `cases.static` | 两侧**完整轨迹 JSON**（scene + 每帧 vehicles/traffic_lights），与 `ReplayBundle` 契约一致 |
| `compare` | 指标对比（平均速度/等待/行程/时间损失/完成车辆/排队）+ 相对感应控制的 delta |
| `workzone` | 施工标注坐标（SUMO 路网坐标 + 事件时间窗），无事件为 `null` |
| `diagnosis` | 千问基于真实指标生成的约 100 字诊断点评 |
| `tool_calls` | 设计稿 4 阶段的结构化工具调用（参数均为真实执行值）+ 一条 `SUMO x.y.z Finished in ...s (seed=42, frames=N)` 完成行 |
| `decision` | 基于真实 `tripinfo` / `queue.xml` 的推演结论：`headline` 纯文本 + `numbers`（最大排队辆数、等待下降 %、排队消散提前秒数及共享阈值） |
| `agent_log` | 调用参数与 SUMO 执行日志（左栏可折叠下钻），每条 skill 带 `phase` |

前端拿到响应后用 `postMessage` 把两侧轨迹直接注入 iframe 内存播放器
（`skybound-host:loadBundle`），复用宋的零轮询 rAF 插值链路，立即从头同步播放；
施工标注随播放时间在事件窗口内显隐。

## 前端增量改动（相对宋的 47d0f85）

- `types.ts`：新增 `WorkzoneMarker`
- `App.tsx`：`onMessage` 新增 `loadBundle` 分支（复用 `normalizeBundle`），
  `workzone` state 传给画布；原有 pause/resume/seek/speed 完全保留
- `TrafficCanvas.tsx`：新增 `drawWorkzone`，橙色斜纹警示区 + 🚧 标签，
  仅在 `[start_s, end_s]` 显示，播放头取 `controller.time` 保证同步

改动后已重新 `npm run build`，`dist/` 与随源码副本 `web/` 均已同步。

**决策输出改版（口径统一轮）**：左栏结果消息改为深色 `▶ Tool:` 代码块
（4 阶段参数化调用 + 一条金色 `SUMO x.y.z Finished in ...s` 行）+ 下方
「AI 推演结论」（数字自动高亮）。详细日志仍保留在可折叠区作下钻，其 tag
按 `phase` 显示。本轮只改 `serve_chat.py` 内嵌页面，**未改动上述三个前端
源码文件，无需重新 build**。

## 验证结论（2026-12-05）

- 端到端 POST：HTTP 200，双策略各 240 帧轨迹，指标/标注/点评/日志齐全，约 20 s
- 施工标注：注入新轨迹并 seek 到事件时段后，东进口出现 🚧 橙色警示区，左右同步
- 无事件 / 无公交默认场景、空请求 400、未知路由 404 均正确
- `python -m unittest test_workbench`：207 项全过（1 skip），无回归
- `.env` 经 `git check-ignore` 确认被忽略

### 口径统一与决策输出改版（2026-12-05 第二轮）

- 以设计稿 4 阶段为对外口径；内部 4 个原子 Skill 与已实现的更强能力
  （双车道 VSS、`duarouter` 共用车流、白名单钳制、LLM 失败回退）全部保留。
- 设计稿 JSON 别名验证通过：`net`/`type`/`target_edge`/`edge`/`start_s`/
  `end_s`/`t=[a,b]`、`N2C_0` 剥后缀；`grid_2x2` 显式回退并记原因。
- 真跑验证：`tool_calls` 4 阶段参数真实，`SUMO 1.28.0 Finished in 1.25s
  (seed=42, frames=600)`（版本号读自 `sumo --version`，耗时为两次运行之和）；
  `decision` 实测「最大排队 9.21 辆 / 等待下降 79.6% / 消散提前 72 秒」，
  与千问 `diagnosis` 引用的数字一致。
- `congestion` 真跑：两车道限速 3.0 / 4.0 m/s，前端标签「🚧 缓行拥堵区」；
  无事件场景 `clear_advance_s=null`，结论不提消散。
- Edge headless 截图确认左栏深色工具调用块与高亮结论、右侧双地图与指标表
  均正常；`unittest test_workbench` 207 项全过（1 skip）。

「排队消散提前」口径：事件结束后，该进口道排队最后一次超过**两策略共享的
施工前基线阈值**、之后不再反弹的时刻 +1 s，两者之差。共享阈值避免某一策略
因自身基线低而阈值更严、被虚假判成「消散滞后」；结果为负或 0 时文案如实写
「反而滞后 / 时点接近」，不硬说提前。

## 运行产物

每次请求写入 `runs/chat_sim/<时间戳>/{actuated,static}/`，含 fcd / tripinfo /
queue / sumo.log / result.json / compare.json（`runs/` 不入库）。
