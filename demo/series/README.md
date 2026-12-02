# demo/series —— 多轮实验汇总的样例数据（真跑的，不是手编的）

用途：`runs/` 被 `.gitignore` 忽略，新克隆或清空 `runs/` 后，`ui_workbench.py`
的「多轮实验」面板因为扫不到任何 `series_*/series.json` 会整块不渲染。
`tools/bootstrap_demo.py` 会把这里的快照放进 `runs/`，让第一次打开就有曲线、
逐点表和结论可看。

```bat
python tools\bootstrap_demo.py     :: 复制到 runs\series_single_tls_20261202_182609\
```

## 这是哪次运行

| 项 | 值 |
|---|---|
| 场景 | `single_tls`（单路口信号控制，4 进口） |
| 流量点 | 300 / 600 / 900 veh/h |
| 时长 / 种子 | 600 s / seed 42（固定，保证可复现） |
| 配时 | 场景默认配时（`strategy: null`） |
| 生成命令 | `python agent/experiment_series.py --scene single_tls --vph 300 600 900 --duration 600` |

`series.json` 与 `series_chart.svg` 都是从 `runs/series_single_tls_20261202_182609/`
**逐字节复制**过来的，指标数值和 `conclusion` 结论文案与真跑产物完全一致，
没有手编、没有插值。结论是 `build_conclusion()` 纯规则生成的（增量递减 →
如实判「渐变」而非「突增」），所以结论本身也可复现。

字段契约见 [`../docs/接口约定_series.md`](../docs/接口约定_series.md)。

## 与真跑目录的区别（答辩前请知道）

1. **只保留汇总与曲线**，不含 `vph_*/` 逐点产物。三个点的 `fcd.xml` 合计约
   2.1 MB，不适合放进共享仓库；展示面板本身只读 `series.json`，不读子目录。
   `rows[].run_dir` / `result_json` 仍然指向 `runs/series_.../vph_<v>`——那是
   **现场真跑时会生成的位置**，不是本快照已附带的文件。
   需要逐点回放时点侧边栏「多轮流量扫描」现场跑一次，或跑上面的生成命令。
2. **目录名保留生成时的时间戳** `20261202_182609`，因为展示端
   `series_candidates()` 按目录名倒序并从名字里解析时间做下拉标签；改成别的
   格式会让标签显示成一整串目录名。这个时间戳是**那次真跑的时间**，不是本机
   现场运行的时间——本快照是内置演示数据，别在答辩里说成"当场跑出来的"。
3. `series.json` 里没有本机绝对路径，换台电脑不需要脱敏重写（对比数据的
   `result.json` 才需要）。bootstrap 复制后目录名与文件内路径一致，无需改路径。
4. bootstrap **只在 `runs/` 下没有任何 `series_*/series.json` 时**才复制，
   绝不覆盖你自己现场跑出来的多轮实验；`--force` 才覆盖同名快照文件。

## 现场重跑（推荐答辩用这个）

```bat
.venv\Scripts\python.exe agent\experiment_series.py --scene single_tls --vph 300 600 900 --duration 600
```

跑完会生成全新的 `runs/series_single_tls_<时间戳>/`，含每个流量点一整套 T5
产物（`result.json` / `fcd.xml` / `tls_states.xml` / `queue.xml` 等），可逐点回放。
页面按时间倒序排列，新跑的自动排在最前。
