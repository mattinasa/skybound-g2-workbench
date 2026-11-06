# 第一组交付包（原样收录）

## 来源

- 交付物：`SkyBoundTraffic_第1组_场景与校验包_V1_1104.zip`
- 交付时间：2026-11-04
- 收录日期：2026-11-05，收录人：T5 夏元益
- 目录：`integration/group1/`

**本目录除本文件外，全部是一组交付物的原样快照，二组不做修改。**
一组若发布新版本，整目录替换并在下方"版本记录"追加一行。

## 各文件用途与负责人

| 文件 | 是什么 | 二组谁用 |
|---|---|---|
| `README.md` | 一组的对接说明（重点第 6 节"对接说明"） | 三人都看 |
| `check_scene.py` | 场景校验脚本，**必须在文件所在目录运行**（脚本用相对路径找 `single.sumocfg` 等） | T4（工作台导入校验） |
| `demand.csv` | 标准需求格式 `from_edge,to_edge,begin_s,end_s,vehs_per_hour` | T5（文件导入解析） |
| `bad_cases/` | 4 个故意做坏的文件 + 预期报错清单 | T4（报错弹窗测试素材） |
| `single.net.xml`<br>`single.rou.xml`<br>`single.sumocfg` | 一组的标准示例场景（2x2 网格） | 参考 |
| `cross.net.xml`<br>`cross.rou.xml`<br>`cross.sumocfg` | 十字路口场景（V1.1 新增，四方向直行，**无信号灯**） | 已登记为 `scenes/cross_test` |
| `sample_output/summary.xml`<br>`sample_output/cross_summary.xml` | 一组跑出来的示例输出 | T5（对照结构） |

## 与二组自有场景库的关系

`scenes/single_test/` 就是由本目录的 `single.*` 三件套转换而来，**逐字节一致**（已用 diff 核对），
二组只补了 `scene.json` 包装成统一场景包格式。因此：

- 要改场景内容 → 改一组的新交付包，然后重新转换，**不要直接改 `scenes/single_test/`**
- `scenes/index.json` 是二组场景库的唯一索引入口，一组交付物不进索引（它不含 `scene.json`）

## 用法示例

```bash
# 校验正常场景（必须在本目录下执行）
cd integration/group1
python check_scene.py

# 校验坏样例，看报错格式
python check_scene.py bad_cases/bad_wrong_edge.rou.xml
python check_scene.py bad_cases/bad_missing_net.sumocfg
```

## 接口问题闭环情况（2026-11-06 更新）

一组已对二组提出的 6 条问题全部答复并**已落实**：

| # | 问题 | 一组答复 | 状态 |
|---|---|---|---|
| 1 | 平均速度口径 | 同意改用 tripinfo 的 `ΣrouteLength / Σduration`，README 里的 summary 末行说法删除 | ✅ 闭环 |
| 2 | 场景包格式 | 选方案 A：保持 flat + demand.csv，二组自动转换生成 `scene.json` | ✅ 闭环 |
| 3 | check_scene.py 调用契约 | 已加退出码（失败 1 / 成功 0）+ 末尾输出结构化 JSON | ✅ 已升级（V1.1） |
| 4 | demand.csv 格式冻结 | 承诺 V1 验收前不变更，有变更提前通知 | ✅ 闭环 |
| 5 | cfg 自写 | 知悉，无异议 | ✅ 闭环 |
| 6 | README 第 6 节 summary 说明 | 已删除相关内容 | ✅ 闭环 |

**因此**：`metrics.py` 的推荐口径 `distance_weighted` 与一组一致，可以直接用于验收；
`check_scene.py` 现在可以按退出码判断成败，不必再正则匹配中文输出
（旧的字符串匹配兼容逻辑可以逐步移除）。

## 历史遗留说明（已失效，保留备查）

以下两条曾是需要对齐的问题，一组 V1.1 已解决，**保留仅为解释代码里的历史逻辑**：

1. ~~平均速度口径冲突~~ → 已按 tripinfo 口径统一。
2. ~~check_scene.py 退出码恒为 0~~ → V1.1 已修。

## 版本记录

| 日期 | 一组版本 | 说明 |
|---|---|---|
| 2026-11-05 | V1_1104 | 首次收录：check_scene.py 可传参、bad_cases 4 例、demand.csv 标准格式 |
| 2026-11-06 | V1.1_1105 | 整目录替换：新增十字路口场景（cross.*）、check_scene.py 升级（退出码 + JSON 输出）、README 删除 summary 末行口径建议 |
