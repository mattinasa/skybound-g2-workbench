# 场景库（scenes/）

"对话能调用预设场景"的唯一数据源。**一组维护，二组只读。**

## 目录约定

```
scenes/
  index.json                  ← 场景清单（A 的指代解析、B 的 LOAD_SCENE 都读它）
  <scene_id>/
    scene.json                ← 场景描述：入口边、默认参数、合法范围、warnings
    *.net.xml                 ← 路网
    *.rou.xml                 ← 可选：自带车流（有它才能复现指定起终点）
    *.sumocfg                 ← 可选：自带配置（只读它的 end 当时长默认值）
```

生成方式（不要手写，避免三处不一致）：

```bat
.venv\Scripts\python.exe tools\make_scene.py ^
  --net <net.xml> --routes <rou.xml> --cfg <sumocfg> --id <id> --name "<中文名>"
```

## 当前场景

| id | 名称 | 结构 | 入口 → 出口 | 默认参数 |
|---|---|---|---|---|
| `single_test` | 2x2 网格测试场景（一组提供） | 4 路口 / 8 边 / 2 车道 | `A0B0` → `A1A0` | 600 vph / 600 s |
| `preset_grid3x3` | 3x3 预设网格路口 | 9 路口 / 24 边 / 1 车道 | 4 个主入口（西/南/北/东） | 600 辆 / 600 s |
| `single_tls` | 单路口信号控制场景（4进口） | 5 路口 / 8 边 / 4 相位 | `left0A0` 等 4 进口 | 2424 vph / 600 s |
| `twin_junction` | 双路口信号走廊（**T4 泛化自测，非一组正式场景**） | 8 路口 / 14 边 / 2 处信号灯 | 四向各一座入口 | 320 辆 / 900 s |

## 三个字段是契约，改之前三方确认

| 字段 | 谁用 | 用途 |
|---|---|---|
| `id` | A | 用户说"那个预设路口"时解析到这里 |
| `default_params` | A | 决定"用户没说"时该用默认值还是反问 |
| `entry_edges` + `primary` | A / B | "入口流量 600"落到具体 edge id |

## 跑场景的方式（重要设计决定）

`scene.json` 只提供 **net + routes + 默认时长**，**不复用一组自带的 sumocfg**。

原因：一组的 cfg 只有 `summary-output`，没有 `tripinfo-output`（见下），
如果我们直接用它，`tripinfo_mean_speed` 一行数据都拿不到。
所以 `run()` 要自己写 cfg：带上 `tripinfo-output`、`edgedata-output`，并把
`scene.json` 的 `default_params.run.duration_s` 写进 `<end>`。

一组那份原始 cfg 保留在 `scenes/single_test/` 里只作对照，**不要改**。

## 已知问题（导入 single_test 时实测）

| # | 问题 | 影响 | 处理 |
|---|---|---|---|
| 1 | cfg 无 `tripinfo-output`，只有 `summary-output` | 平均速度/行程时间**算不出来** | 由我们的 runner 另写 cfg |
| 2 | 所有边无 `name` 属性 | 用街道名匹配边会 IndexError | 统一按 edge id |
| 3 | 2x2 是环网、无内核路口 | 几何法识别入口失效 | 入口改从 routes 的 `from`/`to` 读（已实现） |
| 4 | 一份 `summary.xml` 混在场景包里 | 它是**输出不是输入**，容易误用 | 不导入，仅作样例 |

## 基线数字（single_test，用于重写后对拍）

2x2 网格 / 600 vph / 600 s / 无事件：

| 口径 | 数值 | 说明 |
|---|---|---|
| tripinfo 车平均 `mean_of_ratios` | **12.1403 m/s**（43.7 km/h） | 85 辆完成行程的车 |
| tripinfo 加权 `distance_weighted` | **12.1007 m/s** | 总里程 / 总时长 |
| summary 时间平均 | **12.1925 m/s** | 600 个时间步的 meanSpeed 平均 |

三者差 0.05–0.09 m/s（<1%），自由流下差异小；拥挤时会放大，所以 `metric_mode` 必须写清楚。
另有 15 辆车在第 600 秒还在路上，未进 tripinfo——**"600 秒仿真"不等于"600 辆都跑完"**。

---

## 场景三：`single_tls`（单路口信号控制，2026-11-03 新增）

V1 要求「2D车辆/信号」与「两种规则策略」，前两个场景 `tlLogic=0`（没有信号灯），无法支撑，故新增本场景。

| 项 | 内容 |
|---|---|
| 路网 | 中心信号路口 `A0` + 4 个边界节点，4 进口各 200 m / 2 车道 / 限速 13.89 m/s |
| 信号 | `tlLogic id="A0"`，4 相位，周期 90 s（42 绿 + 3 黄）× 2 |
| 需求 | 4 进口各 600 辆/小时，共 400 辆，600 秒 |
| 进口边 | `left0A0` 西 / `right0A0` 东 / `top0A0` 北 / `bottom0A0` 南 |
| 策略文件 | `tls_static.add.xml`（固定配时）、`tls_actuated.add.xml`（感应控制） |

### 两种策略实测（600 s，同 seed，同需求）

| 运行 | 完成车辆 | 加权平均速度 | 平均等待 | 平均 timeLoss |
|---|---|---|---|---|
| net 自带 static（基线） | 365 | 8.45 m/s | 11.44 s | 16.81 s |
| 加载 `tls_static.add.xml` | 365 | 8.45 m/s | 11.44 s | 16.81 s |
| 加载 `tls_actuated.add.xml` | 375 | 10.37 m/s | 3.00 s | 8.13 s |

第二行是对照组：用同样的加载方式加载一份与 net 完全相同的静态配时，结果与基线逐位相同，证明差异来自策略本身而非附加文件机制。

### 复现

```bat
cd scenes\single_tls
sumo -c sim.sumocfg --tripinfo-output tip_static.xml
sumo -c sim.sumocfg --additional-files tls_actuated.add.xml --tripinfo-output tip_actuated.xml
```

### 注意

- `trips.trips.xml` 是需求源文件，`routes.rou.xml` 由 duarouter 生成（400 辆，发车时间已固化）。改流量需改 trips 后重跑 duarouter，否则不会生效。
- 只有一个进口有需求时，感应控制优势更明显；四个进口均衡时两者差距会缩小。做演示建议保留四进口。

---

## 场景四：`twin_junction`（T4 泛化自测，2026-11-05 新增，**非一组正式场景**）

这个场景**不是业务需求**，而是 T4 用来验证"工作台是否真的由数据驱动"的对照组：

| 验证点 | 本场景的设定 | 期望 UI 行为 |
|---|---|---|
| 新增场景零改代码 | 只在 `index.json` 里多一条 | 下拉自动出现第 4 项，caption 显示描述 |
| 参数范围来自 scene.json | `param_ranges` **只登记 flows**（无 vph） | 不显示"需求模式"单选，只显示"车辆总数"（默认 320） |
| 有信号灯但无策略 | `tls.has_tls=true`、`strategies=[]` | 策略区显示"该场景未登记可选策略"，不出现单选 |
| 文件名不符合一组约定 | `net.net.xml` / `routes.rou.xml`（不是 `single.*`） | 「校验拦截」跳过一组脚本，只跑内置静态检查，不误报缺文件 |
| 实时图层白名单 | 不在 `LIVE_SUPPORTED_SCENES` 里 | 面板提示"无法显示动态画面，指标运行不受影响" |

### 生成方式（可复现）

```bat
cd scenes\twin_junction
netgenerate --grid --grid.x-number=2 --grid.y-number=1 --grid.length=350 ^
            --grid.attach-length=150 -o net.net.xml
netconvert -s net.net.xml --tls.set A0,B0 --tls.default-type static -o net_tls.net.xml
move net_tls.net.xml net.net.xml
duarouter -n net.net.xml -r trips.trips.xml -o routes.rou.xml --no-warnings
cd ..\..
.venv\Scripts\python.exe tools\make_scene.py --net scenes/twin_junction/net.net.xml ^
    --routes scenes/twin_junction/routes.rou.xml --id twin_junction ^
    --name "双路口信号走廊（T4 泛化自测）" --flows 320 --seconds 900
```

生成后手工补两处（脚本不会做）：把 `scene.json` 的 `default_params.routes.mode` 改为 `flows`、
删掉 `param_ranges.vph`，并把同样的默认值同步到 `index.json`。

### 实测基线（320 辆 / 900 s / 无策略改动）

| 指标 | 数值 |
|---|---|
| 插入车辆 | 320（无排队丢失） |
| 结束时在路 | 29 |
| 平均速度 | 7.81 m/s |
| 平均 timeLoss | 37.5 s |
| 平均行程时长 | 86.6 s |

> 早期版本用了 600 辆（每进口 200 辆、单车道），实测严重过饱和（仅插入 447 辆、在路 109 辆、
> 等待 153 辆，均速 3.7 m/s）。已降到 320 辆，保证这场景是"能正常演示"而不是堵死。

### 删除方式

如果不需要这个对照场景：删掉 `scenes/twin_junction/`，再把 `scenes/index.json` 里对应那条删掉即可，
代码无需改动（`test_workbench.py` 里有 4 个用例引用它，需同步删掉那几条断言）。
