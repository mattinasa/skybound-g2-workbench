# 错误样例包说明（V1.2）

本目录提供六类故意做坏的样例，用于测试前端是否能展示后端校验错误，而不是直接崩溃。

所有样例都已配好可运行的 `.sumocfg`，在 `SkyBound_Scene` 目录执行：

```bash
python check_scene.py bad_cases
python check_scene.py bad_cases/bad_csv_case
python check_scene.py bad_cases/bad_csv_header_case
```

---

## 1. 路网文件缺失

- 文件：`bad_missing_net.sumocfg`
- 错误原因：`net-file` 指向不存在的 `不存在路网.net.xml`。
- 实测输出：

```text
配置引用的路网不存在: .../bad_cases/不存在路网.net.xml
```

- 前端建议提示：`场景缺少路网文件，请重新选择完整的场景包。`

---

## 2. 车流 XML 损坏

- 文件：`bad_xml_format.rou.xml` + `bad_xml_format.sumocfg`
- 错误原因：车流文件为空，XML 无法解析。
- 实测输出：

```text
车流 XML 解析失败: no element found: line 1, column 0
```

- 前端建议提示：`车流文件格式损坏，请检查 XML 是否完整。`

---

## 3. 道路 ID 不存在

- 文件：`bad_wrong_edge.rou.xml` + `bad_wrong_edge.sumocfg`
- 错误原因：`flow` 的起点被改成路网中不存在的 `不存在道路`。
- 实测输出：

```text
flow [f1] 起点 '不存在道路' 在路网中找不到
```

- 前端建议提示：`车流起点不在路网中，请检查道路 ID。`

---

## 4. CSV 表头缺列

- 目录：`bad_csv_header_case/`（含 `demand.csv` 与 `cross.sumocfg`）
- 错误原因：表头第一列 `from_edge` 被删掉。
- 实测输出：

```text
CSV 表头不符合规范，应为 ['from_edge', 'to_edge', 'begin_s', 'end_s', 'vehs_per_hour']，
实际为 ['', 'to_edge', 'begin_s', 'end_s', 'vehs_per_hour']
```

- 前端建议提示：`CSV 表头不符合约定，请使用标准模板。`

---

## 5. CSV 流量为负

- 目录：`bad_csv_case/`（含 `demand.csv` 与 `cross.sumocfg`）
- 错误原因：第 3 行 `vehs_per_hour=-300`。
- 实测输出：

```text
第 3 行流量不能为负数 (当前值: -300)
```

- 前端建议提示：`流量不能为负数，请修改后重试。`

---

## 6. CSV 数字格式错误

- 目录：`bad_csv_case/`
- 错误原因：第 4 行 `begin_s=abc`。
- 实测输出：

```text
第 4 行 begin_s/end_s/vehs_per_hour 必须是数字
```

- 前端建议提示：`CSV 中存在非数字字段，请检查时间与流量列。`

---

## 7. 后台读取方式

无论成败，`check_scene.py` 最后一行都会输出：

```json
{"status":"error","errors":2,"items":[{"file":"...","message":"..."}],"checked":["..."]}
```

退出码：`0` 通过，`1` 未通过。前端只需解析最后一行的 JSON，不需要匹配中文字符串。

---

## 8. 与 V1.1 的差异

- `bad_missing_net.sumocfg` 原来同时引用了不存在的 `single.rou.xml`，会一次报两个错误；V1.2 改为 `../single.rou.xml`，只测试“路网缺失”。
- 新增 `bad_wrong_edge.sumocfg`、`bad_xml_format.sumocfg`，使坏样例可以直接运行。
- 新增 `bad_csv_case/`，用于测试 CSV 负流量和数字格式。
- 新增 `bad_csv_header_case/`，用于测试 CSV 表头缺列。
- 原有 `bad_csv_data.csv` 保留，作为表头缺列的数据源；实际运行时使用 `bad_csv_header_case/demand.csv`。
