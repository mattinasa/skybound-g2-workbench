# 对比产物接口约定（compare.json / runs/compare）

> 维护人：夏元益（T5）
> 状态：**已冻结**。字段只增不改，`schema_version` 固定为 `1`。
> 谁要加字段：找夏元益加，不要自己改 `t5/`。

这份约定解决三件事：结果放哪、字段叫什么、换台机器为什么还能用。

---

## 1. 目录结构

对比跑完（工作台点「双策略对比」或 `python -m t5.service --scene single_tls --vph 600 --compare`）：

```
runs/compare/
├── compare.json          对比表（页面只读这一个）
├── actuated/             一个策略一整套产物
│   ├── result.json
│   ├── fcd.xml           回放：每步每辆车的位置
│   ├── tls_states.xml    回放：每步信号灯色
│   ├── tripinfo.xml      逐车结果（指标来源）
│   ├── summary.xml       逐秒汇总
│   ├── edgedata.xml      逐边流量密度
│   ├── queue.xml         逐秒逐车道排队长度
│   ├── sim.sumocfg
│   ├── net.net.xml
│   └── sumo.log
└── static/               同上，一次跑完两个策略都留着
```

和以前的关键差别：**不再放在 `runs/session_chat/` 下**。那个目录每次单跑都会被清空，
一清两次运行的产物就没了，对比表和回放会同时断。

单跑（不对比）仍然写 `runs/session_chat/`，两者互不影响：

| 操作 | 写哪里 | 会不会影响对比数据 |
|---|---|---|
| 单跑 / 对话跑 | `runs/session_chat/` | 不会 |
| 双策略对比 | `runs/compare/` | 会重写对比目录（同策略子目录整体替换） |

---

## 2. compare.json 字段

```json
{
  "schema_version": 1,
  "params": { "vph": 600.0, "vph_per_approach": 150.0, "approaches": 4,
              "od_pairs": ["right0A0->A0left0", "..."],
              "duration_s": 600.0, "seed": 42, "strategy": "actuated" },
  "baseline": "actuated",
  "rows": [
    {
      "strategy": "actuated",
      "mean_speed_ms": 11.0946,
      "avg_waiting_time_s": 1.49,
      "max_waiting_time_s": 5.0,
      "avg_travel_time_s": 35.59,
      "avg_time_loss_s": 5.67,
      "vehicles_completed": 96,
      "avg_queue_veh": 0.2,
      "max_queue_veh": 1.61,
      "result_json": "runs/compare/actuated/result.json",
      "run_dir": "runs/compare/actuated"
    },
    {
      "strategy": "static",
      "mean_speed_ms": 8.8763,
      "avg_waiting_time_s": 10.34,
      "max_waiting_time_s": 45.0,
      "avg_travel_time_s": 44.49,
      "avg_time_loss_s": 14.65,
      "vehicles_completed": 92,
      "avg_queue_veh": 1.43,
      "max_queue_veh": 3.21,
      "result_json": "runs/compare/static/result.json",
      "run_dir": "runs/compare/static",
      "delta_vs_first": {
        "mean_speed_ms_pct": -19.99,
        "avg_waiting_time_s_pct": 593.96,
        "avg_travel_time_s_pct": 25.01
      }
    }
  ],
  "note": "百分比为相对第一个策略的变化；等待时间下降、速度上升即为改善。"
}
```

字段说明：

| 字段 | 类型 | 含义 |
|---|---|---|
| `schema_version` | int | 固定 `1`，结构变了才动 |
| `params` | object | 本次运行条件（两个策略完全一致才有可比性） |
| `baseline` | str | 基准策略 id，永远是 `rows[0].strategy` |
| `rows[]` | array | 每个策略一行，顺序与场景声明的策略顺序一致 |
| `rows[].strategy` | str | 策略 id（`actuated` / `static`） |
| `rows[].mean_speed_ms` | float | 平均速度，**口径 = Σ里程/Σ行程时间**，不要自己重算 |
| `rows[].avg_waiting_time_s` | float | 平均停车等待（速度 < 0.1 m/s 的累计时长） |
| `rows[].max_waiting_time_s` | float | 最长单车等待 |
| `rows[].avg_travel_time_s` | float | 平均行程时间 |
| `rows[].avg_time_loss_s` | float | 平均时间损失（相对自由流） |
| `rows[].vehicles_completed` | int | 到达终点的车辆数（不含结束仍在场的） |
| `rows[].avg_queue_veh` | float \| null | 进口道平均排队车辆数，全程逐秒平均 |
| `rows[].max_queue_veh` | float \| null | 进口道峰值排队车辆数（同一时刻各进口合计） |
| `rows[].result_json` | str | 该策略 result.json 的**仓库相对路径** |
| `rows[].run_dir` | str | 该策略产物目录的**仓库相对路径** |
| `rows[].delta_vs_first` | object | 只有 `rows[1:]` 有，相对 `rows[0]` 的百分比 |

### 排队指标的三个坑

1. `avg_queue_veh` / `max_queue_veh` **可能是 `null`**（老产物没有 queue.xml）。页面要显示 `—`，不要显示 `0`。
2. 「辆」是折算值：SUMO 只给排队长度（米），本项目按 **7.5 m/辆**（车长 5.0 + 车头间距 2.5）换算。
   换车型就得换系数，报告里要写明。
3. 只统计**进口道**（车轮到路口等灯），不含出口和远处路段。

---

## 3. 路径为什么是相对的

`result_json` 和 `run_dir` 都相对**仓库根目录**，用正斜杠：

```
runs/compare/actuated/result.json
runs/compare/actuated
```

以前写的是 `C:\Users\13025\...`，换台机器就断，发给别人也对不上。
页面拼路径统一这样做：

```python
from pathlib import Path
REPO = Path(__file__).resolve().parents[1]      # 仓库根
result_path = REPO / row["result_json"]          # 直接可用
replay_file = REPO / row["run_dir"] / "fcd.xml"
```

只有落在仓库外的临时目录（测试用）才会是绝对路径，判断方式：
`Path(p).is_absolute()`。

---

## 4. 怎么在没有 SUMO 的机器上联调

仓库里带了一份**真跑出来的样例数据**，结构和上面完全一致：

```
demo/compare/compare.json
demo/compare/actuated/...
demo/compare/static/...
```

首次启动时 `tools/bootstrap_demo.py` 会自动把它复制到 `runs/compare/`
（`runs/` 不入库，不复制就什么都看不到）。手动执行：

```bat
python tools\bootstrap_demo.py
```

样例数据 = `single_tls`，600 veh/h × 600 s，seed 42，actuated vs static，
和 V1 关键案例（600vph/600s）一致，可以直接当验收数据用。

---

## 5. 改动的边界（谁都别越界）

| 范围 | 归属 |
|---|---|
| `t5/**`（run_case / metrics / service / unify / export） | 夏元益 |
| `runs/compare/` 的写入 | 只有 `t5/service.py` 的 `run_compare()` 会写 |
| 读 `compare.json` 的页面（`frontend/`、`ui_workbench.py` 的对比区） | 宋梓妍 |
| `compare_conditions.py`（同条件判定） | 宋梓妍 |

页面只读、不写；发现字段不够 → 提需求，不要改 `t5/`。
