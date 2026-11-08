# V1.2 实际验证记录

- 验证日期：2026-11-08
- 系统：Windows
- Python：3.14.6（脚本只依赖标准库，3.10+ 均可）
- SUMO：1.28.0
- 运行参数：`--seed 42`，仿真 0-600 s
- 所有命令均在 `SkyBound_Scene` 目录执行

---

## 1. 正常场景校验

```bash
python check_scene.py
```

结果：

```text
{"status": "success", "errors": 0, "items": [], "checked": [
  ".../cross.sumocfg",
  ".../single.sumocfg"
]}
```

结论：两套标准场景均通过，0 个错误。

---

## 2. 正常场景运行

### 2.1 十字路口 cross

```bash
python run_scene.py cross.sumocfg --out runs/evidence_cross
```

| 指标 | 数值 |
|---|---|
| 仿真结束 | 600 s |
| 完成行程 | 186 辆 |
| 平均速度 | 12.431 m/s（44.753 km/h） |
| 平均行程时间 | 44.726 s |
| 平均时间损失 | 2.202 s |
| 平均等待时间 | 0.000 s |
| CO2 总排放 | 15.761912 kg |
| 吞吐量 | 1116 辆/h |
| 运行耗时 | 0.220 s |

### 2.2 环岛 single

```bash
python run_scene.py single.sumocfg --out runs/evidence_single
```

| 指标 | 数值 |
|---|---|
| 仿真结束 | 600 s |
| 完成行程 | 83 辆 |
| 平均速度 | 12.027 m/s（43.297 km/h） |
| 平均行程时间 | 99.325 s |
| 平均时间损失 | 7.105 s |
| 平均等待时间 | 0.000 s |
| CO2 总排放 | 18.029350 kg |
| 吞吐量 | 498 辆/h |
| 运行耗时 | 0.199 s |

说明：

- `single` 场景 600 秒内发出 100 辆车，结束时 83 辆完成行程，其余仍在路网上，因此不计入完成行程指标。
- `cross` 场景 600 秒内发出 200 辆车，结束时 186 辆完成行程。
- 平均速度采用 `ΣrouteLength / Σduration`，不使用 `summary.xml` 的瞬时 `meanSpeed`。

完整结果见：

- `sample_outputs/cross_metrics.json`
- `sample_outputs/single_metrics.json`
- `sample_outputs/cross_sumo.log`
- `sample_outputs/single_sumo.log`

---

## 3. 坏样例校验

### 3.1 路网缺失 / 道路 ID 错误 / XML 损坏

```bash
python check_scene.py bad_cases
```

实际结果：

```json
{
  "status": "error",
  "errors": 3,
  "items": [
    {
      "file": ".../bad_missing_net.sumocfg",
      "message": "配置引用的路网不存在: .../bad_cases/不存在路网.net.xml"
    },
    {
      "file": ".../bad_wrong_edge.rou.xml",
      "message": "flow [f1] 起点 '不存在道路' 在路网中找不到"
    },
    {
      "file": ".../bad_xml_format.rou.xml",
      "message": "车流 XML 解析失败: no element found: line 1, column 0"
    }
  ]
}
```

### 3.2 CSV 流量为负 / 数字格式错误

```bash
python check_scene.py bad_cases/bad_csv_case
```

实际结果：

```json
{
  "status": "error",
  "errors": 2,
  "items": [
    {
      "file": ".../bad_csv_case/demand.csv",
      "message": "第 3 行流量不能为负数 (当前值: -300)"
    },
    {
      "file": ".../bad_csv_case/demand.csv",
      "message": "第 4 行 begin_s/end_s/vehs_per_hour 必须是数字"
    }
  ]
}
```

### 3.3 CSV 表头缺列

```bash
python check_scene.py bad_cases/bad_csv_header_case
```

实际结果：

```json
{
  "status": "error",
  "errors": 1,
  "items": [
    {
      "file": ".../bad_csv_header_case/demand.csv",
      "message": "CSV 表头不符合规范，应为 ['from_edge', 'to_edge', 'begin_s', 'end_s', 'vehs_per_hour']，实际为 ['', 'to_edge', 'begin_s', 'end_s', 'vehs_per_hour']"
    }
  ]
}
```

结论：六类错误都能被拦截，并返回结构化 JSON，退出码为 1。

---

## 4. 已验证项与未完成项

### 已验证

- `check_scene.py` 在 cfg 所在目录、任意 cwd 下都能正确解析相对路径。
- Windows 终端下中文与符号输出不再触发 `UnicodeEncodeError`。
- 两套标准场景校验通过并真实运行。
- `tripinfo.xml` 自动生成，排放字段可用。
- `metrics.json` 字段、单位、结果目录可追溯。
- 六类坏样例均被拦截：路网缺失、XML 损坏、道路 ID 错误、CSV 表头缺列、负流量、非数字。

### 未完成

- 前端页面的场景选择、上传和结果展示（由第一组工作台负责）。
- 车辆与信号灯的实时显示。
- `demand.csv` 中道路 ID 与具体路网的匹配检查（当前只校验格式）。
- 多场景批量对比和图表。
