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
| `sample_output/summary.xml` | 一组跑出来的示例输出 | T5（对着看结构，**注意下面第 2 条坑**） |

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

## 两个必须跟一组对齐的问题（未闭环前不要写进验收标准）

1. **平均速度口径冲突**
   一组 README 第 6 节建议读 `summary.xml` 最后一行的 `meanSpeed` 作为平均速度，
   但那是仿真结束瞬间**仍在场的少数慢车**的瞬时均值（单场景约 12.01 m/s），
   不是全周期平均（按 tripinfo 算约 12.14 / 12.10 m/s，取决于加权方式）。
   → 验收前必须钉死用哪个口径。

2. **`check_scene.py` 的调用契约**
   脚本依赖当前工作目录、以 `print` 输出、退出码不区分成功失败（需确认）。
   工作台若要后台调用，必须明确：传什么参数、cwd 指哪里、如何判定成功/失败。
   T4 做导入校验前需与一组确认，否则只能靠正则匹配中文输出，非常脆弱。

## 版本记录

| 日期 | 一组版本 | 说明 |
|---|---|---|
| 2026-11-05 | V1_1104 | 首次收录：check_scene.py 升级为可传参、bad_cases 4 例、demand.csv 标准格式 |
