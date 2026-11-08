# 交付说明

功能名称：
第一组基础场景包 V1.2——场景校验 + 共用运行入口 + 指标摘要

所属小组和提交人：
第一组 陈萌萌

基于哪个仓库提交或整合包修改：
基于 SkyBoundTraffic_第1组_场景与校验包_V1.1_1105.zip 修改。
`single.*`、`cross.*`、`demand.csv` 的文件名、相对引用和表头保持不变。

交付位置 分支/PR/提交号 或 ZIP 文件名：
SkyBoundTraffic_第1组_场景与校验包_V1.2_1108.zip

修改的文件：
- `check_scene.py`：增强为 V1.2（相对路径、UTF-8、CSV 数字/负数、route/via/trip/vehicle 检查、目录与多参数支持）。
- `README.md`：更新为 V1.2 使用说明、指标口径和接口说明。
- `bad_cases/bad_missing_net.sumocfg`：修正引用路径，改为只触发“路网缺失”。
- `bad_cases/README.md`：补充每个坏样例的运行命令和预期输出。

新增的文件：
- `run_scene.py`：共用运行入口，校验后运行 SUMO 并输出 `metrics.json`。
- `RESULTS.md`：本机实际验证记录。
- `DELIVERY.md`：本文件。
- `sample_outputs/`：cross/single 两次真实运行的指标与日志。
- `bad_cases/bad_wrong_edge.sumocfg`、`bad_cases/bad_xml_format.sumocfg`：让坏样例可直接运行。
- `bad_cases/bad_csv_case/`：CSV 负流量与数字格式坏样例。
- `bad_cases/bad_csv_header_case/`：CSV 表头缺列坏样例。

依赖和配置项：
- Python 3.10+，只使用标准库。
- SUMO 1.28.0，`sumo` 与 `sumo-gui` 已加入 PATH。
- 无 API Key、无 `.env`、无第三方 Python 包。

从哪个目录执行什么启动命令：
在 `SkyBound_Scene` 目录执行：

```bash
# 校验
python check_scene.py

# 校验并运行
python run_scene.py cross.sumocfg
python run_scene.py single.sumocfg

# 指定时长与种子
python run_scene.py cross.sumocfg --end 300 --seed 42
```

输入示例与输出目录：
- 输入：`cross.sumocfg` 或 `single.sumocfg`。
- 默认输出：`runs/<场景名>_<时间戳>/`，包含 `tripinfo.xml`、`summary.xml`、`sumo.log`、`metrics.json`。
- 也可用 `--out results/xxx` 指定输出目录。

另一小组怎么接入：
- 命令方式：调用 `python run_scene.py <cfg> --end 600 --seed 42 --out runs/api_<run_id>`，读取 stdout 最后一行的 JSON。
- 函数方式：`from run_scene import run_scene`，调用 `run_scene(cfg_path, end=600, seed=42)`。
- 修改需求：改 `.rou.xml` 中 `<flow>` 的 `vehsPerHour`、`from`、`to`，然后先校验再运行。
- 指标字段与单位见 `README.md` 第 5.3 节；平均速度为 `ΣrouteLength/Σduration`，单位 m/s。

我实际验证了什么 附截图或日志：
- 两套标准场景校验通过，0 个错误。
- cross：600 s，186 个完成行程，12.431 m/s，平均 44.726 s，CO2 15.761912 kg。
- single：600 s，83 个完成行程，12.027 m/s，平均 99.325 s，CO2 18.029350 kg。
- 六类坏样例均被拦截：路网缺失、道路 ID 错误、XML 损坏、CSV 表头缺列、负流量、非数字。
- 证据：`RESULTS.md`、`sample_outputs/*.json`、`sample_outputs/*.log`。

AI 辅助说明：
本包的脚本整理、文档和测试记录由 AI 辅助完成；所有运行数据均已在本机用 SUMO 1.28.0 实际跑出，提交人能够解释校验项、指标口径和错误样例的触发方式。

尚未完成和需要协助的事项：
- 前端页面的场景选择、上传、结果图表展示，需要与第一组工作台的界面部分合并。
- 车辆和信号灯的动态显示尚未接入本包。
- `demand.csv` 目前只校验格式，未校验其道路 ID 是否属于当前路网。
- 平台侧接入代码（`agent/scene_loader.py`、`providers/provider_sumo_runner.py`）在 ChatSUMO-Agent-main 工作区中，未混入本场景包，避免覆盖平台基线；如需合并请单独比对。
