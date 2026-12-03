# ChatSUMO-Agent

## Team SkyBound shared baseline

This repository is the shared team baseline, not the unmodified upstream project.
Windows users should start with `setup_team_env.bat`, optional `local_env.bat`,
then `start_all.bat` (one launcher for all four services).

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
| **T5 直跑**（默认） | `ui_workbench → t5/service.py → duarouter → SUMO → result.json` | 要出验收指标、要不消耗大模型额度、要两种策略对比 |
| 对话 Agent | `ui_workbench 拼指令 → chat_turn → MCP → SUMO → t5/unify 写 result.json` | 要改路网 / 改信号 / 让模型解释结果 |

> 对话链路的收尾也落到同一个出口：跑完用 `t5/unify.py` 把**这一次**的
> `tripinfo.xml` 翻译成 `result.json`，并让 cfg 同时导出 `fcd.xml` / `tls_states.xml`，
> 然后通知回放服务换数据源——所以对话跑完不用再手动跑一次 T5，地图与指标就是这次的车。
> 注意它**不重跑**仿真：重跑会产生第二份 tripinfo，"同源"就成了口号。

> 2026-11-07 之前，工作台的「运行」只是把一句英文指令投进对话框，"跑出来的数"取决于
> agent 当时怎么生成需求。现在默认走 T5，需求由 `scene.json` 的进出口边自动配对，
> 同一场景 + 同一组参数，谁点都得到同一个 `result.json`。

### Agent 决策轨迹（Agent 研发赛道的证据）

对话链路每轮都会在与 `result.json` 同目录写一份 `agent_trace.json`，记录：
用户原话、决策者（模型 / 规则回退及原因）、场景是谁认出来的、每步调用的工具与参数、
决策理由、耗时，以及最终指向哪份结果。工作台结果区有「Agent 决策轨迹」折叠块可直接看/下载。
无界面复现：`agent_loop_test.py "<一句话>"`（有 Key 走 DeepSeek，无 Key 明确标回退）。
仓库内置脱敏样例 `demo/agent_trace.json`，`start_all.bat` 会在缺轨迹时补进 `runs/session_chat`。

#### 自然语言鲁棒性评测

同一意图换十种说法（含口语「跑十分钟」、英文、建网请求、含糊指代），可重复量出命中率：

```bat
.venv\Scripts\python.exe tools\agent_benchmark.py         :: 离线兜底锚定 + 参数抽取
.venv\Scripts\python.exe tools\agent_benchmark.py --llm   :: 真模型规划（要 Key）
```

用例在 `demo/agent_benchmark_cases.json`，两次真跑的入库报告在 `demo/agent_benchmark_offline.json`（10/10）和
`demo/agent_benchmark_llm.json`（10/10，DeepSeek `deepseek-chat`，temperature=0）。
评测暴露并已修掉三个问题：单路口被认成十字路口、生成路网被误判为加载预设、含糊「路口」乱猜场景。

### 启动顺序（Windows）

```bat
setup_team_env.bat                      :: 首次：建 venv + 装依赖
start_all.bat                           :: 一次起全部：8501 + 8765 + 8766 + 5180，自动开浏览器
```

`start_all.bat` 会先自检（Python / SUMO / Node），再只启动**当前没在跑**的服务，
所以重复双击不会起第二份；某个服务已经在跑就打印「跳过」。
每个服务的输出落到 `runs\_svc_8501.log` / `_svc_8765.log` / `_svc_8766.log` / `_svc_5180.log`。

只想单起某一项时用分脚本：

```bat
start_chatsumo.bat                      :: ① Streamlit 主界面（8501）
start_t3_replay.bat                     :: ② 同源回放服务（8765）+ ③ 地图前端（5180）
```

②③ 只影响"实时车辆与信号"面板，不启动也能正常跑仿真和指标。

### 在线演示版（单端口 A 版）

把「一次对比实验的完整结果」并成一个端口对外，用于上线只读演示链接：

```bat
.venv\Scripts\python.exe tools\bootstrap_demo.py        :: ① 缺数据时把 demo/compare、demo/series 引导到 runs/
cd frontend\t3-map && npm install && npm run build      :: ② 打包地图前端（dist/）
.venv\Scripts\python.exe serve_demo.py --port 8080      :: ③ 起演示服务，浏览器开 127.0.0.1:8080
```

单端口路由：`/` 演示首页（双地图并排 + 对比表 + 多轮实验曲线/逐点表/结论 + 下载）、
`/left/api/*` 与 `/right/api/*` 两路回放（数据源锁定为 actuated / static）、
`/data/*` 产物下载、`/data/series.json` 多轮快照下载。多轮区块读 `demo/series` 内置
快照，数据缺失则整块不渲染。
页面标注「预计算结果回放」，不开放真跑；完整交互演示仍走本地 `start_all.bat`。
部署细节与 B 版（云端真跑）待办见 `docs/上线演示_A版.md`。

**克隆后为什么页面就有数**：`runs/` 被 `.gitignore` 忽略，新克隆本来是空的。
`start_all.bat` 会调 `tools/bootstrap_demo.py`，把仓库里的 `demo/session_chat/`
（600 veh/h × 600 s、actuated 的一份完整产物）复制到 `runs/session_chat/`。
**只在你还没有结果时复制**，不会覆盖自己跑出来的数。想要空目录就从 `runs/session_chat/` 删掉重来。
同一脚本还会引导 `demo/compare/`（双策略对比）和 `demo/series/`（多轮实验汇总）：
**只要 `runs/` 下已有任意 `series_*/series.json` 就跳过**，不会盖掉自己现场跑的多轮实验。
需要逐点回放产物（`vph_*/`）时点侧边栏「多轮流量扫描」现场跑一次，演示快照只保留汇总与曲线。

### 工作台六步

侧边栏最上面有两个入口：**预设场景**（下表的六步）和 **从文件导入**（见下一节）。

| 步骤 | 位置 | 说明 |
|---|---|---|
| ① 选择场景 | 侧边栏顶部下拉 | 读 `scenes/index.json`，新增场景**不需要改代码** |
| ② 运行方式 | 单选 | T5 直跑（默认）/ 对话 Agent；场景缺进出口边时自动退回对话模式并说明原因 |
| ③ 需求参数 | 参数表单 | 范围来自 `scenes/<id>/scene.json` 的 `param_ranges`；vph 与 flows 二选一。T5 模式会把"车辆总数"折算成 veh/h 并回显 |
| ④ 信号策略 | 单选 | 仅 `tls.has_tls=true` 且有登记策略的场景显示（`single_tls`：actuated / static） |
| ⑤ 运行 | 按钮 | T5：「▶ 运行并出指标」「两条策略对比」（同需求同种子）；Agent：显示拼好的指令，「▶ 用这些设置运行」投进对话 |
| ⑥ 校验 / 导出 | 底部 | 「校验拦截」= 内置静态检查 + 一组 `check_scene.py`；导出支持单文件、zip、`result.json`、指标 CSV、**历史运行对比 CSV** |

### 从文件导入（标准文件导入）

V1 六项里的「标准文件导入」走这里：`侧边栏 → 从文件导入`。三种输入都支持：

| 输入 | 需求从哪来 | 适用 |
|---|---|---|
| `.net.xml` + `.rou.xml`（可选 `.sumocfg`） | 读 `rou` 里每条 flow/vehicle 的 `from`/`to` | 一组交付的标准文件、自己的路网+车流 |
| 只有 `.net.xml` | 按路网边界边几何推断，流量均分 | 只想知道"我的路网长什么样、跑起来多少速度" |
| 一份 CSV 需求表 | `from_edge,to_edge,vehs_per_hour`（或 `vph`） | 用 Excel 排需求 |

点击「校验并登记场景」后依次发生：

1. 原始文件落盘到 `runs/upload_<时间戳>/`（保留证据，可复查）
2. 解析路网/车流 → 算 `entry_edges` / `exit_edges` 并**把 side 归一成东/西/南/北 4 向**
3. 用 **duarouter 试算** T5 实际会走的那条需求路径——连不通就红字报错并**撤销登记**，不会留下跑不动的场景
4. 通过后写成 `scenes/import_<名字>/scene.json` 并登记进 `scenes/index.json`（`type: "imported"`）
5. 页面自动跳回预设页并选中新场景，之后与内置场景**完全同一条路**：`t5.service.run_once` → `runs/session_chat`

**为什么不是"把我的车流文件直接喂给 SUMO"**：`t5/run_case.py` 的需求永远由
`entry_edges`/`exit_edges` + vph 重新生成，上传的 `rou` 只用来提取 OD 对和默认流量。
好处是产物目录、指标口径与预设场景一字不差；代价见下面的已知限制。

已验证的一致性：把 `scenes/single_test/single.*` 上传导入后，同参数（600 vph / 600 s / seed 42）
下均速与预设场景**完全相同**（`test_imported_scene_matches_preset_metrics` 守着这条）。

导入的场景在下拉里带 `[导入]` 前缀，和内置场景一眼能分开。

> 删除导入的场景：在预设页选中它，点「删除这个导入场景」（只对导入场景出现；
> 内置场景不会误删）。命令行等价：`scene_import.unregister("import_xxx")`。
> `runs/upload_<时间戳>/` 是留档用的原始上传文件，可随时手动删除，不影响已登记的场景。

### 本次运行结果（主区面板）

T5 跑完，主区出现四张卡 + 对比表：

- **平均速度**（口径 `distance_weighted`，即 ΣrouteLength / Σduration）、**平均等待**、**需求完成率**、**折算通行能力**
- 展开「指标口径」能看到另外两种算法的值和偏差；偏差 ≥2% 会提示"报告里必须写清口径"
- 双策略对比是**并排两栏**：左基准、右对照，每一格带相对基准的变化（绿=改善、红=变差），
  上方一句话结论（按平均速度判定谁更优、差多少），完整明细表收在下方「完整对比明细」里
- **双地图并排**：对比数据齐全时，指标卡下方左右各一块回放地图——左边播基准策略、
  右边播对照策略（同一需求、同一种子，画面差异即策略差异）。要求：
  ① 两次运行的产物目录都有 `fcd.xml`（compare.json 的 `run_dir` 指向）；
  ② 右侧对照策略的回放服务起在 **8766** 端口（左侧复用主回放 8765）。
  `start_all.bat` 已自动以 `runs/compare/static` 起好 8766；单独启动时用：
  `python t3_replay_server.py --port 8766 --run-dir runs/compare/static`
  地图前端支持 URL 参数：`5180/?api=<后端地址>&run=<运行目录>`，不带参数时行为不变。
  任一条件不满足就只显示指标，不会放一块播错东西的地图

- **实验小结自动生成**：结果面板的指标卡下方有「📋 实验小结」折叠区，读本次 result.json /
  compare.json 拼一页 Markdown——实验条件、指标表（对比版含相对变化）、一句话结论、
  指标口径与适用边界；点「下载实验小结（Markdown）」即可贴进组会材料。
  纯文本拼装，不调模型、不联网，同一份 JSON 永远出同一段文字（可复现）。
  逻辑在 `t5/summary.py`，字段缺失显示「—」不会显示 0
- **多轮实验展示**：侧边栏「多轮流量扫描」填流量点（如 `300 600 900`）逐点跑 T5，
  汇总为 `runs/series_*/series.json`；主区「多轮实验」面板读它展示折线（平均等待 /
  平均排队随流量）、逐点指标表与规则生成的趋势结论（含适用边界）。数据契约见
  `docs/接口约定_series.md`（夏/T5）；面板只读不算，结论原样透传，缺字段显示「—」。
  历史系列按时间倒序下拉选择；逐点产物在 `runs/series_*/` 下，可拼 fcd 回放单点
- 下载：`result.json`、指标 CSV、`compare.json`、打包 zip
- 侧边栏 ⑥ 的「历史运行对比导出」会扫 `runs/**/result.json`（含 `compare/` 子目录），
  按结束时间倒序列成总表，一键导出一份 CSV（列与 `t5/export.py` 一致，带 BOM，Excel 双击不乱码）。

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

**两种后端，接口完全一样，区别只在数据来源**

| 服务 | 它是什么 | 与指标的关系 |
|---|---|---|
| `t3_replay_server.py` | 回放 T5 那次运行留下的 `fcd.xml` + `tls_states.xml`，不开 SUMO | **同源**：画面和 `result.json` 出自同一次仿真 |
| `t3_live_server.py` | 用 TraCI 另起一个 SUMO，跑场景自带需求 | 不同源：另一次仿真、另一份需求 |

演示和验收请用回放：

```bat
.venv\Scripts\python.exe -m t5.service --scene single_tls --vph 600 --duration 600
.venv\Scripts\python.exe t3_replay_server.py      :: 监听 8765
start_t3_replay.bat                               :: 上面两步 + 前端，缺轨迹会自动跑一次
```

回放服务的 `/api/health` 会回一段 `replay` 摘要（数据目录、帧数、`result.json` 里的均速），
工作台据此在面板顶部显示"同源回放"还是"独立实时仿真"，不需要人猜。

哪些场景能出画面：默认取 `scenes/index.json` 的全部场景（新增场景不用再改代码）；
`T3_LIVE_SCENES=single_tls,single_test` 可收窄。

**换场景不用重启任何进程**：侧边栏换场景后，地图面板会提示「回放的是 A，你选的是 B」，
点一次「切到 B（重跑 + 重载回放）」即可——先按该场景当前参数补跑一次 T5，
再让回放服务热切换到这次运行的产物（`GET /api/replay?run_dir=...`），画面与指标仍然同源。
刚在页面上跑完一次 T5 时，点「重载回放」让画面跟上最新一次运行。

**回放哪一次运行，可自己挑**：面板底部有「回放数据源」下拉，列出 `runs/` 下**同时有
`result.json` 和 `fcd.xml`** 的全部运行（时间 · 场景 · 策略 · 流量 · 时长 · 均速），
选中后点「切到这个运行」即换数据源，**不重跑仿真**，指标也不变。
只有 `result.json` 没有轨迹、或只有轨迹没有指标的历史，不会出现在列表里——宁可少一个选项，
也不给一个画面对不上的选项。`_test_*` / `_demo_backup_*` 这类测试与备份目录被排除在外。

### 对比区"同条件"校验

两次运行要能比较策略，必须条件相同。对比区会逐项摆出场景 / 交通需求 / 时长 / 种子，
任一不一致就标红并声明"结论无效"；**信号策略本身是对比变量，只展示不判定**。
条件在点「用这些设置运行」的瞬间快照到 `active_run_settings`，之后改侧边栏不会污染历史记录。

### 测试

```bat
.venv\Scripts\python.exe tools\precheck.py                  :: 提交前四步门禁（依赖/编译/MCP契约/场景库+side）
.venv\Scripts\python.exe -m unittest test_workbench -v      :: 204 个用例，约 1~2 分钟（含真跑 SUMO）
.venv\Scripts\python.exe tools\run_bad_cases.py             :: 一组 4 个坏样本，逐条核对文案
.venv\Scripts\python.exe tools\derive_sides.py --check      :: 核对场景 side 与路网几何（precheck 已内置）
.venv\Scripts\python.exe tools\crosscheck_group1.py         :: 一组 V1.2 与 T5 读同一份 tripinfo 对账
```

`test_workbench.py` 覆盖：场景数据完整性、指令拼装、参数校验、同条件判定、坏样本报错、
并排对比视图（两栏结构 / 差值补算 / 颜色方向 / 结论文案 / 缺项容错）、
双地图并排（帧拼装纯逻辑：api/run 参数编码、缺产物即整块不渲染）、
实验小结（单次/对比两版、真实数据数字对齐、缺项显示—、下载按钮 AppTest）、
多轮实验展示（候选扫描倒序、坏数据跳过、缺项—、结论透传、真实数据对齐、AppTest 渲染）、
回放数据源下拉（只认 result+fcd / 标签拼装 / 重名去重 / 时间倒序 / 隐藏测试目录）、
侧边栏交互（AppTest，含"切场景参数串台"回归）、T5 直跑（含真启动 SUMO 的端到端用例）、
标准文件导入（解析 / 方位归一 / OD 去重 / 登记与回滚 / duarouter 试算 / 与预设结果一致）、
历史导出、回放倍速与路口几何（`TestPlaybackSpeed`：默认 2×、`--speed` 覆盖、
`/api/control?action=speed&value=` 动态调速、并排两路共享倍速、演示首页控制条）、整页冒烟。

### 已知限制（V1 口径，答辩时主动说明，别等人问）

| 限制 | 现状 | 影响 |
|---|---|---|
| 需求只有"进口 → 对向出口"直行 | `t5/run_case.py:pair_demand` 决定，不支持转向比例、不支持逐条 OD 独立流量 | 同一方向多条 OD 只保留第一条；CSV 里的逐行流量会被均分 |
| 仅 4 向配对 | `OPPOSITE` 只认东/西/南/北，斜向 side 会退化到第一个出口 | 导入时已把 side 归一成 4 向规避；存量场景（`twin_junction` / `preset_grid3x3`）仍有此问题，待 T5 扩表 |
| `edgedata.xml` 未进指标 | 文件已产出，但没算排队长度 / 密度 / 饱和度 | 面板只有速度 / 等待 / 完成率 / 时间损失四项 |
| 排放一栏是 N/A | `vType` 没开 `emissionClass`，T5 口径不含 CO2 | 顶部排放卡片保持 N/A，不要现场现编数字 |
| 地图需要前端进程 | 回放后端 8765 + 前端 5180 都要起；前端没起时工作台会提示 | 只影响画面，不影响指标 |
| 回放列表只认带轨迹的运行 | 面板下拉只列 `result.json` + `fcd.xml` 齐全的目录 | 早期没导 fcd 的运行看不到，重跑一次即可 |
| OSM 真实城市路网 | 代理环境 502，成功率不稳定 | 演示只用内置场景 / 本地文件导入 |
| 导入试算上限 180 s | `run_duarouter` 的 timeout | 超大路网会报"试算超时"，拆分路网或只导主进口 |

### 常见问题

- **页面偶尔整块变红，报 `NotFoundError: removeChild`**：Streamlit 前端在页面元素
  频繁重建时的已知渲染 bug（对话回合多次渐进刷新、地图 iframe 与其它组件同屏更新时易触发）。
  **F5 刷新即恢复**；服务端仿真、`result.json`、地图服务都不受影响，无需任何补救操作。
  最早记录见 `docs/对话实测_20261119.md`。

- **停止后点不动启动**：`stop` 会结束 SUMO 进程，服务端不支持热重启。重跑 `t3_live_server.py --loop` 再刷新页面。
- **切回上一个场景，参数回到默认值**：Streamlit 会清理未渲染控件的 state。已保证的是"不串台"（不会把 A 场景的数字带进 B 场景）。
- **某个场景没有实时画面**：默认白名单是 `scenes/index.json` 里的全部场景；若点了启动报"切场景失败"，
  说明 T3 服务端还不认这个场景，UI 会阻止启动（避免地图和指标对不上），指标运行不受影响。
- **导入场景报"duarouter 试算失败"**：说明 `from_edge → to_edge` 在路网里走不通（常见于网格路网里选了反向或跨角的边）。
  换一条 OD 再导；报错里带 duarouter 原始的 `No connection between edge ...` 便于定位。
- **导入后车流和我的 rou 不完全一样**：T5 按"进口 → 对向出口"配对并均分 vph，**不支持逐条 OD 的独立流量**。
  同一方向写了多条 OD 时只保留第一条（页面会列出被跳过的条目）。要精确复现，需要 T5 的 `run_once` 支持逐条 OD 流量。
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
- `scene_import.py`: T4 标准文件导入（net/rou/csv → scene.json → 登记 → duarouter 试算）
- `t3_live_server.py`: T3 实时数据服务（`/api/state`、`/api/control`、`/api/scene`）
- `agent/agent_mcp.py`: core agent loop
- `agent/llm_planner.py`: planner with OpenAI-based LLM calls and fallback logic
- `agent/event_planner.py`: event-planning logic for simulation actions
- `agent/network_rag.py`: network retrieval and context helpers
- `agent/traci_process.py`: TraCI process management helpers
- `agent/mcp_uplink.py`: MCP tool client and uplink logic
- `providers/`: MCP tool providers for network building, routing, simulation, metrics, and modification
- `scenes/`: 预设场景库（`index.json` + 每场景 `scene.json` / net / routes）
- `tools/`: `make_scene.py`（生成场景登记）、`check_scene.py`（一组校验脚本）、`run_bad_cases.py`（坏样本自测）、
  `crosscheck_group1.py`（用一组的 run_scene 跑一遍，再用 T5 内核重算同一份 tripinfo 对账）
- `integration/group1/`: 一组 V1.1 场景与校验包（已收编）
- `integration/group1_v12/`: 一组 V1.2 完整包（`run_scene.py` 一条龙 + 校验器 + 指标字典 + 真实样例）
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
