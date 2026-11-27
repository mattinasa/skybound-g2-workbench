# T5 指标对比与导出

V1 验收链路里 T5 负责的那一段：**跑仿真 → 算指标 → 出对照表 → 导出**。

## 四个文件

| 文件 | 作用 | 谁调用 |
|---|---|---|
| `metrics.py` | 纯计算函数：tripinfo/summary → 指标 dict | 被 `run_case.py` import；也可单独命令行跑 |
| `run_case.py` | 运行入口：场景 + 参数 → 真跑 SUMO → `result.json` | 人、`service.py` |
| `service.py` | **执行层**：固定产物目录、清旧产物、对比、结果→指标卡 | 工作台（`ui_workbench.py`）、测试、命令行 |
| `export.py` | 把多个 `result.json` 汇总成一张 CSV | 人、导出按钮 |

**设计上刻意不经过 MCP / LLM**：命令行直接调 `sumo` 和 `duarouter`。
这样工作台的「运行」按钮、T3 的地图、对话链路可以共用同一条执行路径，
不会出现「对话跑出来一个数、手动跑出来另一个数」。

## 工作台怎么用到它（2026-11-07 起）

`ui_workbench.py` 的「运行方式」默认选 **T5 直跑**，点「▶ 运行并出指标」时：

```
ui_workbench.execute_t5_run()            ← 收集表单参数、先做校验拦截
      ↓
t5/service.py  run_once()                ← 清空上次产物 → 调 run_case.run_one
      ↓
duarouter → SUMO → tripinfo/summary/edgedata
      ↓
t5/metrics.py  compute_result()          ← 三口径均速 + 等待 + 完成率 + 通行能力
      ↓
runs/session_chat/result.json            ← 工作台结果面板 / 导出区 / 顶部指标卡都读它
```

同一目录也是对话链路的产物目录，所以"最近一次运行"永远只有一份。

## 怎么跑

```bash
# 1. 最简：用场景包里声明的默认参数
python t5/run_case.py --scene single_tls

# 2. V1 关键案例：600 veh/h 跑 600 秒
python t5/run_case.py --scene single_tls --vph 600 --duration 600

# 3. 指定信号策略
python t5/run_case.py --scene single_tls --strategy actuated

# 4. 两种策略一次跑完并对比（V1「两种规则策略对比」验收项）
python t5/run_case.py --scene single_tls --compare --vph 600 --duration 600

# 5. 导出成表
python t5/export.py --scan runs --out runs/all_runs.csv

# 6. 完全按工作台的方式跑（单跑落 runs/session_chat，对比落 runs/compare）
python -m t5.service --scene single_tls --vph 600 --duration 600
python -m t5.service --scene single_tls --vph 600 --compare
```

`run_case.py` 产物写在 `runs/t5_<场景>_<时间戳>/`；
`service.py` 单跑固定写 `runs/session_chat/`；
**对比**固定写 `runs/compare/`（独立目录，单跑清不到它）：

```
runs/compare/
  compare.json            ← 对比表，页面只读这一个（字段契约见 docs/接口约定_compare.md）
  actuated/  result.json fcd.xml tls_states.xml tripinfo.xml summary.xml
             edgedata.xml queue.xml sim.sumocfg
  static/    同上
```

三种目录都产出 `trips.trips.xml`、`routes.rou.xml`、`sim.sumocfg`、`tripinfo.xml`、
`summary.xml`、`edgedata.xml`、`queue.xml`、`fcd.xml`、`tls_states.xml`、`result.json`、`sumo.log`。

**前端只需要读 `result.json`**，不用自己解析 XML。对比页面只读 `compare.json`。

## 平均速度有三种口径，不要混用

这是和二组要和第一组钉死的第 1 号接口问题。

| 口径 | 算法 | single_tls @600vph 实测 | 说明 |
|---|---|---|---|
| `distance_weighted` | Σ里程 / Σ行程时间 | **8.876 m/s** | 推荐，物理意义是全网平均行驶速度 |
| `mean_of_ratios` | 先算每车速度再平均 | 9.911 m/s | 慢车被稀释，比前者高 11% |
| `summary 最后一行` | summary.xml 末行 meanSpeed | 9.44 m/s | 一组 README 第 6 节推荐，但那是**结束瞬间仍在场 8 辆车**的瞬时均值 |

实测结论：

- 同一个场景里，`distance_weighted` 与 `mean_of_ratios` 相差 **11%**（信号灯场景）。
  差异大小取决于车速分布：一路绿灯时只差 1.5%（`actuated` 策略实测 1.56%）。
  → **差异超过 2% 时，任何对比结论都必须写明用的哪个口径**，否则两边数字对不上。
- `summary` 最后一行的值随「结束时还剩几辆车」漂移：剩 8 辆时是 9.44，
  剩 0 辆时这个值直接没有意义。**不能作为验收指标**。

`result.json` 里三个数都输出，`metrics.mean_speed_ms.method` 标明推荐口径，
`diagnostics.speed_method_spread.spread_pct` 给出两口径偏差，超过 2% 会提示。

## 需求完成率

`tripinfo.xml` 只记录**已经到达**的车。600 veh/h × 600 s 发 100 辆，
结束时 8 辆还在路上 → tripinfo 只有 92 条。所以 `result.json` 同时给：

- `vehicles_inserted` — 实际发车数（从 summary 读）
- `vehicles_completed` — 到达数（即 tripinfo 条数）
- `vehicles_running_at_end` — 结束时仍在场
- `completion_rate` — 到达 / 发车

验收时被问「剩下几辆车呢」，看这三个数就能回答，不用现场手算。

## cfg 为什么自己写

第一组交付的 `single.sumocfg` 只输出 `summary`，没有 `tripinfo-output`，
而验收指标要从 tripinfo 算。所以 `run_case.py` 自己生成 cfg
（同时输出 tripinfo + summary + edgedata），一组的 cfg 只作为格式参考。

## 已知限制（V1 不修）

- 只支持场景包声明了 `entry_edges`/`exit_edges`/`tls.strategies` 的场景；
  缺字段的场景会明确报错，而不是猜。
- 需求生成只做「入口 → 对向出口」直行，不支持转向比例配置（V2 再做）。
- `edgedata.xml` 已产出但还没算成指标（排队长度、密度），留给 T3 地图或 V2。
- 一次运行最长 10 分钟超时保护，超时直接报错而不是挂死。
