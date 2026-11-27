# demo/compare —— 双策略对比的样例数据（真跑的，不是手编的）

用途：没有 SUMO 的机器上也能联调对比页面，结构和真跑出来的一模一样。

```bat
python tools\bootstrap_demo.py     :: 复制到 runs\compare\，然后启动工作台
```

- 场景：`single_tls`（单路口信号控制，4 进口）
- 条件：600 veh/h × 600 s，seed 42
- 策略：`actuated`（感应控制） vs `static`（固定配时）
- 生成方式：`python -m t5.service --scene single_tls --vph 600 --duration 600 --compare`

字段契约见 [`../docs/接口约定_compare.md`](../docs/接口约定_compare.md)。
这里的 `result.json` 已把 `artifacts` 里的绝对路径改成仓库相对路径，
`meta.engine.sumo_home` 已脱敏——样例数据不该带别人电脑的路径。
