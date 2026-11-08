# 交通仿真平台 - 第一组基础场景包 V1.2

## 0. 版本信息

| 项目 | 内容 |
|---|---|
| 版本 | V1.2（2026-11-08） |
| 基线 | SkyBoundTraffic_第1组_场景与校验包_V1.1_1105.zip |
| 交付人 | 第一组 陈萌萌 |
| 冻结项 | `single.*`、`cross.*`、`demand.csv` 的文件命名与表头保持 V1.1 不变 |
| 运行环境 | Python 3.10+；SUMO 1.28.0（`sumo`、`sumo-gui` 在 PATH 中） |

V1.2 在 V1.1 的场景文件基础上，补齐了“校验”和“共用运行入口”两件事：

1. `check_scene.py` 增强：相对路径、UTF-8、CSV 数字/负数、route/via/trip 检查。
2. 新增 `run_scene.py`：一条命令完成校验、运行、指标摘要，输出 `metrics.json`。
3. 新增 `RESULTS.md` 和 `sample_outputs/`：记录本机实际验证结果。
4. `bad_cases/` 增加可直接运行的错误配置，方便前端逐个测试。

---

## 1. 场景说明

本包提供两套标准场景：

- **单路口/环岛场景（single）**：2×2 网格，4 个路口 A0/A1/B0/B1，形成 300 m × 300 m 环形路网；一股 600 辆/小时车流。
- **十字路口场景（cross）**：四方向十字路口；东西南北四股直行车流，各 300 辆/小时。
- **仿真时长**：0 - 600 秒。
- **SUMO 版本**：1.28.0。

---

## 2. 文件清单

### 2.1 场景文件（冻结，未修改）

- `single.net.xml` / `single.rou.xml` / `single.sumocfg`：环岛场景。
- `cross.net.xml` / `cross.rou.xml` / `cross.sumocfg`：十字路口场景。
- `demand.csv`：约定的交通需求文件格式样例，表头为
  `from_edge,to_edge,begin_s,end_s,vehs_per_hour`。

### 2.2 工具与说明（V1.2）

- `check_scene.py`：场景自动校验脚本。
- `run_scene.py`：共用运行入口，校验后启动 SUMO 并输出指标。
- `RESULTS.md`：本机实际运行结果与坏样例测试记录。
- `DELIVERY.md`：按协作指南模板填写的交付说明。
- `sample_outputs/`：两次真实运行的 `metrics.json` 与 SUMO 日志。
- `bad_cases/`：故意做坏的样例，供前端测试报错弹窗。

---

## 3. 快速开始

以下命令均在**本文件所在目录**执行。

### 3.1 只校验，不运行

```bash
python check_scene.py
```

不传参数时扫描当前目录全部 `.sumocfg`。也可以指定文件或目录：

```bash
python check_scene.py cross.sumocfg
python check_scene.py bad_cases
```

正常输出示例（最后一行固定为 JSON）：

```text
{"status": "success", "errors": 0, "items": [], "checked": ["...cross.sumocfg"]}
```

退出码：`0` 通过，`1` 未通过。

### 3.2 校验并运行，输出指标

```bash
python run_scene.py cross.sumocfg
python run_scene.py single.sumocfg
```

常用参数：

```bash
python run_scene.py cross.sumocfg --end 300 --seed 42
python run_scene.py single.sumocfg --gui
python run_scene.py cross.sumocfg --out results/cross_test
```

运行后默认生成：

```text
runs/<场景名>_<时间戳>/
    tripinfo.xml
    summary.xml
    sumo.log
    metrics.json
```

### 3.3 直接看车

```bash
sumo-gui -c single.sumocfg
sumo-gui -c cross.sumocfg
```

`sumo-gui` 启动后默认暂停，点击左上角绿色播放键。延迟设为 `100` 毫秒便于观察。

---

## 4. 校验说明（check_scene.py V1.2）

### 4.1 检查项

1. `.sumocfg` 是否存在、XML 是否合法。
2. `net-file`、`route-files`、`additional-files` 是否存在；相对路径按 **cfg 所在目录**解析。
3. 路网中的外部道路 ID（排除 `:` 开头的内部道路和 `function="internal"`）。
4. 车流文件中的：
   - `route` 元素的 `edges`；
   - `flow` / `trip` / `vehicle` 的 `from`、`to`、`via`；
   - `route` 属性引用的 route / routeDistribution 是否定义；
   - 子 `<route edges="...">`。
5. `demand.csv`：表头、列数、数字格式、负流量、时间窗。

### 4.2 后台对接契约

最后一行一定是 JSON，字段含义：

| 字段 | 说明 |
|---|---|
| `status` | `success` / `error` |
| `errors` | 错误数量 |
| `items[]` | `{"file": 文件路径, "message": 错误说明}` |
| `checked[]` | 本次校验的 cfg 列表 |

示例：

```json
{"status":"error","errors":1,"items":[{"file":"...bad_wrong_edge.rou.xml","message":"flow [f1] 起点 '不存在道路' 在路网中找不到"}],"checked":["...bad_wrong_edge.sumocfg"]}
```

### 4.3 坏样例

见 `bad_cases/README.md`。全部坏样例都已配好可运行的 `.sumocfg`，可直接执行：

```bash
python check_scene.py bad_cases
python check_scene.py bad_cases/bad_csv_case
```

---

## 5. 共用运行入口（run_scene.py V1.2）

### 5.1 命令行

```bash
python run_scene.py <cfg> [--end 秒] [--seed 42] [--gui] [--out 目录] [--no-validate]
```

行为：

1. 先调用 `check_scene.py`，未通过直接阻止运行；
2. 启动 `sumo`（或 `sumo-gui`），强制输出 `tripinfo.xml` 和 `summary.xml`；
3. 强制 `--device.emissions.probability 1.0`，保证 tripinfo 内包含 `<emissions>`；
4. 解析 tripinfo，写 `metrics.json`；
5. 最后一行输出完整结果 JSON，退出码 `0/1`。

### 5.2 作为 Python 函数接入

```python
from run_scene import run_scene

result = run_scene("cross.sumocfg", end=600, seed=42)
print(result["metrics"]["mean_speed_m_s"])
print(result["output_dir"])
```

成功返回的顶层字段：

```text
status, run_id, scene, cfg, output_dir, tripinfo, summary, log,
seed, sim_end_s, wall_time_s, used_gui, validation, metrics, metrics_file
```

### 5.3 指标口径与单位

| 字段 | 单位 | 说明 |
|---|---|---|
| `completed_trips` | 辆 | tripinfo 中完成行程数 |
| `route_length_sum_m` | m | Σ routeLength |
| `duration_sum_s` | s | Σ duration |
| `mean_speed_m_s` | m/s | **ΣrouteLength / Σduration** |
| `mean_speed_km_h` | km/h | `mean_speed_m_s × 3.6` |
| `avg_travel_time_s` | s | 平均 duration |
| `avg_time_loss_s` | s | 平均 timeLoss |
| `avg_waiting_time_s` | s | 平均 waitingTime |
| `total_co2_kg` | kg | Σ CO2_abs / 1,000,000（SUMO 原始单位 mg） |
| `throughput_veh_h` | 辆/h | completed_trips / (sim_end_s / 3600) |
| `sim_end_s` | s | 实际仿真结束时间 |

注意：`summary.xml` 的 `meanSpeed` 是仿真结束瞬间仍在路网上的车辆均值，不能作为全网平均速度。本包统一使用 tripinfo 口径。

---

## 6. 给第二组（LLM 场景助手）的接入说明

最小接点是一条命令或一个函数，二选一即可。

**命令方式：**

```bash
python run_scene.py <场景>.sumocfg --end 600 --seed 42 --out runs/api_<run_id>
```

读取 stdout 最后一行的 JSON；`status=success` 时从 `metrics` 取指标，从 `output_dir` 取日志和结果目录。

**函数方式：**

```python
from run_scene import run_scene
result = run_scene(cfg_path, end=600, seed=42)
```

**参数约定：**

| 参数 | 说明 |
|---|---|
| `cfg_path` | `.sumocfg` 路径 |
| `end` | 覆盖仿真结束时间；不传则用 cfg 的 `<end>` |
| `seed` | 随机种子，建议固定 42，便于对比 |
| `out_dir` | 结果目录；不传则用 `runs/<场景名>_<时间戳>` |
| `gui` | 是否使用 `sumo-gui` |

**修改需求的入口：** 仍然修改 `.rou.xml` 中 `<flow>` 的 `vehsPerHour`、`from`、`to`。修改后先调用 `check_scene.py`，再调用 `run_scene.py`。

---

## 7. V1.2 变更记录

| 文件 | 变更 |
|---|---|
| `check_scene.py` | 重写为 V1.2：cfg 相对路径解析、UTF-8 输出、CSV 数字/负数/时间窗、route/via/trip/vehicle 检查、支持目录与多参数 |
| `run_scene.py` | 新增：校验 + 运行 + tripinfo 指标 + `metrics.json` + 函数接口 |
| `README.md` | 更新为 V1.2 使用说明和指标口径 |
| `RESULTS.md` | 新增：实际验证记录 |
| `DELIVERY.md` | 新增：交付说明 |
| `sample_outputs/` | 新增：两次真实运行的指标与日志 |
| `bad_cases/` | 增加可运行 cfg、CSV 坏样例目录；修正缺失路网样例的引用路径 |
| `single.*`、`cross.*`、`demand.csv` | **未修改** |

---

## 8. 已知限制

1. `demand.csv` 是格式样例，其道路 ID 只适用于 `single` 场景，因此校验器只检查格式，不检查 CSV 中的道路 ID 是否属于当前路网。
2. `run_scene.py` 统计的是**完成行程**；仿真结束时仍在路网上的车辆不计入 `completed_trips` 和平均速度。
3. `total_co2_kg` 依赖 `--device.emissions.probability 1.0`；若调用方自行去掉该参数，排放字段会缺失。
4. 本包不包含车辆和信号灯的前端展示，展示部分由第一组工作台负责。
5. 本包不包含 LLM 接入代码，第二组按第 6 节接口调用即可。
