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
   - 信号用 SUMO 原生感应控制 / 固定配时：预设单路口复制自带的
     `tls_actuated.add.xml` / `tls_static.add.xml`；动态网格按周期/绿信比生成，
     相位灯色复用 `netgenerate` 路网模板，不手写灯色
3. 所有 `.net.xml` / `.rou.xml` / `.add.xml` / `.sumocfg` 由 Python 后端按
   白名单模板生成（路网用 `netgenerate --grid` 动态生成）。
   参数越界一律钳制，不信任模型输出。

## 参数契约

对外口径与设计稿一致；内部另有一套兼容别名，设计稿的 JSON 可直接喂进
`validate_params()`。

```json
{
  "ns_vph": 600,        "南北向合计流量 veh/h（逐方向未指定时的回退值）",
  "ew_vph": 400,        "东西向合计流量 veh/h",
  "include_bus": true,  "是否加入默认公交（每 120 s 一辆，vClass=bus）",
  "duration_s": 600,    "仿真时长秒，60~1800",
  "event_type": "workzone",  "none | workzone | congestion",
  "event_edge": "N2C",  "N2C / S2C / E2C / W2C（预设单路口）",
  "event_position": "北第一个进口",  "占道/拥堵位置语义（网格支持第 N 个进口）",
  "event_start_s": 200,
  "event_end_s": 400,
  "template": "cross_1x1",  "cross_1x1 | grid_2x2 | grid_3x3 | grid_4x4",
  "grid_length_m": 200, "网格相邻路口间距米，80~500（默认 200）",
  "flow_north": 1600,   "逐进口方向合计流量 veh/h（北/南/东/西，默认 -1 回退 ns_vph/2 等）",
  "flow_south": 600,
  "flow_east": 1400,
  "flow_west": 400,
  "cycle_s": 90,        "信号周期秒，30~180（作用于网格所有路口）",
  "green_split": 0.5    "主相位绿信比，0.25~0.75"
}
```

固定值（不由模型改写，保住可复现契约）：`left="actuated"`、`right="static"`、
`seed=42`。

**路网两种模式**：
- `cross_1x1`：预设校验好的单路口 `single_tls`（可复现基准 600vph）。
- `grid_NxN`（N=2~4）：`netgenerate --grid` **动态生成**带信号网格，
  路网几何/信号相位/进口边全部从真实 `net.net.xml` 读取，非预设拼装。
  N×N 路口各有 4 相位信号，双策略对比覆盖全部路口。

**逐进口流量**：`flow_north/south/east/west` 是**该方向合计**，均分到该方向
每条进口边。如 2×2 网格「北 1600、南 600、东 1400、西 400」→ 北侧两条进口
各 800、南侧各 300、东侧各 700、西侧各 200。

**占道位置语义**（`event_position`，动态网格）：
`北第一个进口` / `北2` / `N1` / `南进口二` / `W2` / 直接 edge id（如 `top0A1`），
解析到真实进口边；预设单路口仍可用 `event_edge` 的 N2C/S2C/E2C/W2C 别名。

| 设计稿 JSON 键 | 内部键 | 说明 |
|---|---|---|
| `net` | `template` | 路网模板 |
| `type` | `event_type` | 事件类型 |
| `target_edge` / `edge` | `event_edge` | 支持 `N2C_0` 带车道号写法，自动剥后缀 |
| `start_s` / `end_s` | `event_start_s` / `event_end_s` | 事件时间窗 |
| `t: [a,b]` | 同上 | 数组形式时间窗 |

> 早期版本 `grid_2x2` 会回退到 `cross_1x1`（旧网格场景无信号策略文件）。
> 现已由 `grid_scene.py` 动态生成带信号网格替代，不再回退；`_template_fallback`
> 恒为 `null`。

`event_edge` 语义别名 → `single_tls` 路网真实进口道：

| 别名 | edge | 含义 |
|---|---|---|
| N2C | `top0A0` | 北进口进路口 |
| S2C | `bottom0A0` | 南进口 |
| E2C | `right0A0` | 东进口 |
| W2C | `left0A0` | 西进口 |

## 2×2 路网 prompt 格式（推荐写法）

一句话：**只要出现「2x2 / 2×2 / 2*2 网格 / 四个路口」，路网就切到 `grid_2x2`**。
其余参数按需追加、顺序不限、口语化即可——千问负责解析成参数 JSON，
不是严格表单；没写的字段用默认值。

**最小可用**（只建路网，其余全默认）：

```
2x2 网格
```

**完整写法**（把流量、占道位置、配时全部指定，即学长要求的那条）：

```
创建 2x2 路口，北进口 1600 南进口 600，东进口 1400 西进口 400，
跑 600 秒，加公交，北第一个进口 100 到 400 秒占道施工，信号周期 60 秒
```

**逐段对照**：

| prompt 片段 | 解析结果 | 说明 |
|---|---|---|
| `2x2 路口` / `2×2` / `2*2` / `四个路口` | `template=grid_2x2` | 触发动态网格；`3x3 九宫格` → grid_3x3，`4x4` → grid_4x4 |
| `北进口 1600 南进口 600，东进口 1400 西进口 400` | `flow_north=1600` 等四向 | 方向合计，均分到该方向各进口边；也可写「南北 1600 和 600，东西 1400 和 400」 |
| `跑 600 秒` | `duration_s=600` | 60~1800 |
| `加公交` | `include_bus=true` | 每 120 s 一辆 |
| `北第一个进口 100 到 400 秒占道施工` | `event_position=北第一个进口`、`event_type=workzone`、`t=[100,400]` | 位置还支持 `北2` / `N1` / `南进口二` / `W2` / 直接 edge id |
| `信号周期 60 秒` | `cycle_s=60` | 30~180；`绿信比 0.6` → `green_split` |
| `路口间距 250 米` | `grid_length_m=250` | 80~500，默认 200 |

**实测稳定命中的表述**（2026-12-05，qwen3.8-flash，7 条全对）：
`2x2 网格`、`创建一个 2*2 的路网，四个路口`、`2×2 路口，南北 1600 和 600，
东西 1400 和 400`、上表完整写法、`2x2 网格路网，路口间距 250 米，…
信号周期 60 秒绿信比 0.6，东进口二 50~150 秒占道施工`；
对照组 `3x3 九宫格` 正确区分、`单路口` 保持 `cross_1x1`。

**两个坑**：

- 不写流量时用默认 `ns_vph/ew_vph = 600/600`（四向各 300），**不会生成空车流**；
  模型偶尔四向全填 0 已由 `validate_params` 兜底回退。
- 工作台「快捷示例」前两条就是 2×2 的完整版与最简版，点击即填入输入框，
  评委可直接照抄格式。

## 四个受控 SUMO Skill（对外 = 设计稿 4 阶段）

| 阶段 | 作用 | 产物 |
|---|---|---|
| `select_road_net` | 预设复制 `single_tls.net.xml`，或 `netgenerate` 动态生成 N×N 信号网格 | `net.net.xml` |
| `set_traffic_demand` | 逐进口 flow（预设为分向均分）+ 可选默认公交（period 120s） | `trips.trips.xml` → `routes.rou.xml` |
| `inject_road_event` | `workzone` VSS 限速（双车道 0.5/2.0；网格单车道 0.5）；`congestion` 缓行限速（3.0/4.0）；位置解析到真实进口边 + 真实几何标注坐标 | `workzone.add.xml` |
| `run_dual_and_explain` | 同种子跑 actuated / static 两次命令行 sumo（网格每路口信号 + 周期/绿信比参数）、打包双侧完整轨迹 + `compare.json`、千问基于真实指标写 100 字点评 | 全部轨迹与指标 |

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

单路口：
```json
{"text": "南北 800 东西 500，跑 600 秒，加公交，东进口 100~200 秒占道施工"}
```

动态 2×2 网格（逐进口流量 + 占道位置 + 配时）：
```json
{"text": "创建2x2路口，北进口1600南进口600，东进口1400西进口400，跑600秒，加公交，北第一个进口100到400秒占道施工，信号周期60秒"}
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

## 动态网格能力（任务A，2026-12-05）

新增 `grid_scene.py`（夏元益负责），让「选路网」Skill 真正随 prompt 生效，
不再回退单路口：

- **任意 N×N 信号网格**（N=2/3/4）：`netgenerate --grid --grid.number N
  --grid.length L --grid.attach-length A --tls.set <全部路口>` 动态生成；
  路网几何、tlLogic 相位模板、进口边/方向/车道数全部从真实 net.xml 解析。
- **逐进口流量**：方向合计均分到该方向每条进口边；2×2/3×3 真跑验证过。
- **占道位置**：「北第一个进口」「N1」「南2」「W2」或直接 edge id → 真实进口边，
  标注坐标从该边车道 shape 距路口约 45 m 处计算。
- **信号配时**：`cycle_s` / `green_split` 写入所有路口，actuated 加 minDur/maxDur
  走 SUMO 内置感应控制；state 灯色复用路网模板，不手写。
- **SUMO_HOME 修复**：后台服务进程缺 `SUMO_HOME` 会让 netgenerate 静默 rc=5，
  已在子进程 env 显式注入（含 3 次重试兜底）。

验证（2026-12-05）：

- 端到端真跑 2×2 / 3×3：HTTP 200，双侧各 600 / 300 帧，参数全对
  （template=grid_2x2、flow 四向、占道 edge=top0A1、cycle=60），
  两策略完成车辆/指标真实不同；单路口 cross_1x1 回归正常。
- Edge headless 截图：2×2 网格 4 路口 + 车辆 + 施工时段 🚧 占道标注正常；
  `dist/` 与 `web/` 两份前端产物均已同步（web 为提交版）。
- 前端聚焦健壮性：`TrafficCanvas.createTransform` 原按路网几何中心 ±60 m
  聚焦，多路口时中心落在路口空档；现按内部路口分布自动放大视野覆盖全网格，
  单路口行为不变。
- `python -m unittest test_grid_scene`：7 项全过；`test_workbench` 207 项全过；
  `tools/precheck.py` 全绿（63 文件）。

边界：本能力面向**参数化正交网格**（N×N，路口等距）。真正不规则拓扑
（环形/T 形混合/任意折线）需导入外部 net，不在「LLM 只出参数、不写 XML」
的受控 Skill 范围内。

## 地图缩放与视野同步（2026-12-05 第三轮）

动态网格在 340px 高的 iframe 里车道偏细，新增视口交互（`TrafficCanvas.tsx`）：

- **滚轮（鼠标中键）缩放**：以鼠标所在的路网坐标为锚，0.4x~8x，
  `preventDefault` 阻止父页面滚动；`exp(-deltaY * 0.0015)` 平滑步进。
- **拖拽平移**：中键按下拖动，或左键拖动（移动 > 4px 才算拖拽，与点选车辆区分）；
  双击或「复位」按钮恢复默认视野。
- **右下角 HUD**：`＋ / 百分比 / － / 复位` + 操作提示，实时显示倍率。
- **双地图同步**：任一地图缩放/平移后向宿主 `postMessage(viewport)`，
  `serve_chat.py` 转发 `applyViewport` 给两张地图；接收方只应用不广播，无消息回环。
  默认视野（zoom=1）与单路口行为完全不变。

验证：Edge headless 截图 zoom=1（100%，4 路口 + 🚧 标注 + 车辆完整）、
zoom=2 中心放大（200%，HUD 正常）、zoom=2 带平移（放大到单个十字路口，
车道虚线 / 车身 / 信号灯盒清晰可辨）。`test_workbench` + `test_grid_scene`
214 项全过，`tools/precheck.py` 全绿。

**底部回放栏与 UAV 开关（合并宋的修复后定稿）**：工作台 iframe 只有 340px 高，
早期版本会把播放条挤出视口。最终统一采用两行 flex 方案：`.demo-mode` 是
`height:100vh + overflow:hidden` 的纵向 flex 容器，`.canvas-wrap` 用 `flex:1`
吃掉剩余空间，`.playback-bar` 作为 `flex:0 0 auto` 的独立栏钉在底部——不与地图
一起滚动/缩放，也不再需要 `calc(100vh - Npx)` 硬编码。底栏内部拆成
`.playback-controls`（播放 / 倍速 / UAV 三者同排）和 `.playback-track`（进度条 +
完整时钟 `00:00 / 09:59`）两行，**UAV 勾选框完整保留**，显示「🚁 开启 UAV
无人机巡检视野」，任何宽度下都不再收成短标签。本地曾短暂采用
`position:fixed` 单行 + 窄屏短标签方案，合并时以本方案为准，避免两套布局互斥。

## 停止线位置按真实路网几何动态推导（2026-12-06）

**问题**：3×3 网格里红灯排队的车「压在停止线上约一半」——车身横跨白色
停止线、车头探进路口。排查结论：**SUMO 车位置与车身绘制都对，错的是停止线
位置**。`drawStopLine` 原先把 `meters(11.4)` 写死，而 11.4 m 是用
`single_tls`（1×1 十字，junction 半径 10.4 m）的 FCD 标定的；netgenerate
生成的 3×3 网格 junction 半径只有 7.2 m，套用 11.4 m 会把停止线画到车后
约 3.2 m，车身中心（车头回退 2.5 m ≈ 10.7 m）几乎正好压在 11.4 m 线上。

**FCD 实测**（`runs/chat_sim/20261206_004021_670/actuated`，1936 个静止组、
9 个内部路口四方向一致）：

| 路网 | 进口车道末端距中心 | 红灯车头停车点 | 旧停止线 |
|---|---|---|---|
| single_tls 1×1 | 10.4 m | 11.4 m | 11.4 m ✅ |
| netgenerate 3×3 | 7.2 m | 8.2 m | 11.4 m ❌（车压线） |

规律统一：**车头 = 车道末端 + 1.0 m**（沿远离路口方向），排队车距依次
8.2 / 15.7 / 23.2 m（7.5 m 车距），与 SUMO 默认 minGap 一致。

**修复**：`TrafficCanvas.tsx` 新增 `stopLineDistances(scene, junctions)`，
从 `scene.lanes` 的真实 `shape` 首尾端点（跳过 `:` 内部连接段）按路口/方向
分桶取中位数求 junction 半径 r，停止线 = `r + 1.0 m`；`drawStopLine` 改为
接收 `stopM` 参数，不再有路网专属常量。老数据无可用端点时回退 11.4 m。
2×2/3×3/4×4/单路口/导入路网全部自动适配，历史 case 与离线 preset 无需改数据。

验证：8x 放大截 3×3（t=60 / t=150）确认四条停止线贴路面末端、排队车车头贴线、
车身全在线外、路口中央无堆线；single_tls 回归（t=44）确认 11.4 m 与修复前
完全一致。Python 原型用两种 net 验证算法输出 8.2 / 11.4 m。
