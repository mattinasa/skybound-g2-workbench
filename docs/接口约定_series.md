# 接口约定：多轮实验 series.json

> 主人：夏（T5）。对应《参赛工作安排_优化版》第二节 P1「研究型多轮实验」。
> 契约原则与 `compare.json` 一致：**schema_version=1 只增不改**，新增字段先群里公告。

## 1. 产物位置与来源

- 每次多轮实验一个根目录：`runs/series_<scene_id>_<时间戳>/`（`runs/**` 不入库）。
- 根目录下：
  - `series.json` ← 本契约的汇总文件，页面/实验小结只读它
  - `series_chart.svg` ← 旁路导出的静态折线图（答辩素材，零依赖 SVG：
    上=平均等待 s、下=平均排队辆，共用 vph 横轴，两张图独立量程）。
    **不写进 series.json**，契约保持只增不改；`--no-chart` 可关闭
  - `vph_<整数>/` ← 每个流量点一整套 T5 产物（result.json / fcd.xml /
    tls_states.xml / tripinfo.xml / summary.xml / edgedata.xml / queue.xml /
    sim.sumocfg / sumo.log）
- 生成方式（二选一，执行链路完全相同）：
  - 命令行：`.venv\Scripts\python.exe agent/experiment_series.py --scene single_tls --vph 300 600 900 --duration 600 [--strategy actuated]`
  - 对话：说"试 300/600/900 三个流量，看平均等待从哪个点开始突增"，
    planner 出 `PLAN_SERIES` 动作，由 agent_mcp 调用同一内核。
- **执行走 T5 确定性路径**（`t5.run_case.run_one`，固定种子、自研 OD 口径），
  不经过对话链路的 randomTrips，因此与 `compare.json` 的数字可直接对照。

## 2. 字段契约（schema_version = 1）

```
{
  "schema_version": 1,
  "params": {
    "scene_id": "single_tls",
    "strategy": null,          // null = 场景默认配时；也可为 "static"/"actuated"
    "duration_s": 600.0,       // 每轮仿真时长
    "seed": 42,                // 固定种子，可复现
    "sweep_var": "vph",        // 目前只扫流量
    "values": [300.0, 600.0, 900.0]
  },
  "rows": [                    // 按 values 升序，一一对应
    {
      "vph": 300.0,
      "strategy": "default",   // 该轮实际策略
      "mean_speed_ms": 9.230,
      "avg_waiting_time_s": 8.74,
      "max_waiting_time_s": ...,
      "avg_travel_time_s": 42.78,
      "avg_time_loss_s": ...,
      "vehicles_completed": 46,
      "completion_rate": ...,  // 可能为 null（老产物缺失）
      "avg_queue_veh": 0.65,   // 可能为 null，页面显示"—"，不要编 0
      "max_queue_veh": 1.61,
      "result_json": "runs/series_.../vph_300/result.json",  // 仓库相对路径
      "run_dir": "runs/series_.../vph_300"                   // 仓库相对路径
    }
  ],
  "conclusion": {
    "finding": "...",          // 规则生成的趋势结论（纯文本，可直接展示）
    "jump_vph": null,          // 有突增拐点时为对应 vph，否则 null
    "jump_delta_s": null,      // 突增增量（秒），无拐点时 null
    "speed_trend": "下降",      // 或 "非单调"
    "boundary": "...",         // 适用边界，必须随结论一起展示
    "metrics_note": "..."      // 指标口径说明
  },
  "series_json": "runs/series_.../series.json",  // 自身路径，仓库相对
  "note": "..."
}
```

字段口径与 `result.json` / `compare.json` 一致：平均速度 = ΣrouteLength/Σduration；
排队来自进口道 `queue.xml`，按 7.5 m/辆折算。缺字段一律 `null`，页面显示"—"。

## 3. 结论规则（可复现，不调模型）

`conclusion.finding` 由纯代码生成，答辩要讲得清判据：

1. **判定为"加速跳变"**需同时满足：相邻等待增量 ≥ 1.0 s、相对前一点增幅 ≥ 30%、
   且增量呈加速（出现在末采样点，或 ≥ 2× 其他增量）。
2. 不满足时如实写"渐变、未见明确拐点"，并给出最大增量点与后续增量——
   **增量递减的平缓上升不是突增**，不能硬说"进入拥堵区"。
3. 全部相邻增量 < 0.5 s 判"未逼近饱和"，提示向更高流量延伸采样。
4. `boundary` 固定写明：场景 × 策略 × 时长 × 种子，换条件需重跑；采样点之间未插值。

## 4. 本机真跑样例（2026-12-02，数字可直接进答辩）

场景 single_tls × 默认配时 × 600 s × 种子 42：

| vph | 均速 m/s | 平均等待 s | 平均行程 s | 完成车辆 | 平均排队辆 | 峰值排队辆 |
|---:|---:|---:|---:|---:|---:|---:|
| 300 | 9.230 | 8.74 | 42.78 | 46 | 0.65 | 1.61 |
| 600 | 8.876 | 10.34 | 44.49 | 92 | 1.43 | 3.21 |
| 900 | 8.767 | 10.75 | 45.04 | 138 | 2.26 | 5.21 |

结论：等待由 8.74 升至 10.75 s，最大单点增幅 +1.60 s 在 vph=600 附近
（+18%），但后续增量收窄至 +0.41 s，**未观察到持续加速的饱和拐点**，
本组实验更接近"渐变"而非"突增"。

> 展示建议：曲线画 `avg_waiting_time_s` / `avg_queue_veh` 随 vph 的变化，
> 结论文本与 `boundary` 一起展示；想让"突增"出现在答辩里，可向更高流量
> （1200/1500）或更密采样延伸，或改用 `static` 策略跑一组对照。

## 5. 给宋（多轮结果展示）的接入提示

- 只读 `series.json`，`rows[].run_dir` 拼 `fcd.xml` / `tls_states.xml` 即可回放单点。
- 结论区直接显示 `conclusion.finding` + `conclusion.boundary`，不需要自己算。
- `avg_queue_veh` / `max_queue_veh` / `completion_rate` 可能为 `null`，按"—"处理。
- `series_chart.svg` 是我这边导出的**静态答辩素材**，不是页面组件：交互曲线仍由你
  在 `ui_workbench.py` 里做，两者互不影响，别把 SVG 当成接口依赖。
- 缺数据联调：本地跑一遍第 1 节的 CLI 即可生成全套产物；仓库已内置
  `demo/series/` 快照，干净 `runs/` 时 bootstrap 会自动引导（见第 6 节）。

## 6. 新克隆 / 清空 runs/ 时的处理（bootstrap）

`runs/**` 不入库，展示端 `series_candidates()` 只扫 `runs/series_*/series.json`，
扫不到就整块不渲染。为了让第一次打开（或换台机器联调）也能看到多轮实验：

- 仓库内置快照 `demo/series/series_single_tls_20261202_182609/`，含
  `series.json`（与 12-02 真跑产物**逐字节一致**）+ `series_chart.svg`；
  来源与限制见 `demo/series/README.md`。
- `start_all.bat` / `start_chatsumo.bat` 调用的 `tools/bootstrap_demo.py`
  会执行 `bootstrap_series()`：`runs/` 下**没有任何** `series_*/series.json`
  时才把快照复制成 `runs/series_single_tls_20261202_182609/`，目录名原样保留
  （展示端按目录名倒序并从名字解析时间戳做下拉标签，改名会让标签变样）。
- 只要有一次现场真跑就整体跳过，**绝不覆盖**；`--force` 才覆盖同名快照文件。
  单独跑：`.venv\Scripts\python.exe tools\bootstrap_demo.py --series-dir <目录>`。
- **快照不含 `vph_*/` 逐点产物**（三点 `fcd.xml` 合计约 2.1 MB，不宜进共享仓库）。
  `rows[].run_dir` / `result_json` 仍指向真跑会生成的位置；需要逐点回放请现场
  跑第 1 节 CLI 或点侧边栏「多轮流量扫描」。展示面板本身只读 `series.json`。
- 快照是**内置演示数据，不是本机现场运行产物**。答辩建议现场跑一次：页面按
  时间倒序，新跑的自动排在最前，也更经得起追问。

> `demo/**` 是对外演示契约，按《参赛工作安排_优化版》第五节，改动前需在群里
> 说一声；新增 `demo/series/` 时请同步一句「改了哪些文件 / 影响谁 / 要不要重跑」。
