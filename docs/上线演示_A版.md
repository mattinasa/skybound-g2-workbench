# 上线演示 · A 版只读演示（2026-12-02）

> 目标：材料提交（12/7）前挂出一个链接，评审打开就能看完整演示——
> 双地图并排回放（感应 vs 固定）+ 对比表 + 多轮实验（曲线/逐点表/结论）+ 产物下载。
> 页面标注「预计算结果回放」，不开放真跑仿真，因此不受答辩现场网络/算力影响。

## 路由一览（单端口，默认 8080）

| 路径 | 内容 |
|---|---|
| `/` | 演示首页：实验说明 + 回放控制条（暂停 / 继续 / 从头 / 0.5×~4× 倍速）+ 双地图 iframe + 对比表（含排队与相对变化）+ 下载链接 |
| `/map/*` | 地图前端静态产物（`frontend/t3-map/dist`，`npm run build` 输出，不入库） |
| `/left/api/*` | 左图回放 = `runs/compare/actuated`，**数据源锁定**（换源请求 403） |
| `/right/api/*` | 右图回放 = `runs/compare/static`，同上 |
| `/data/*` | `compare.json`、各策略 `result.json` 等下载（后缀白名单，防路径穿越） |
| `/data/series.json` | 多轮实验快照下载（读 `demo/series` 内置快照，缺则 404） |
| `/api/site` | 演示元信息（模式、数据目录、各路摘要），部署监控用 |

数据目录默认 `runs/compare/`，缺失时自动回退仓库内置快照 `demo/compare/`。

## 三步上线

```bat
.venv\Scripts\python.exe tools\bootstrap_demo.py        :: ① 引导演示数据
cd frontend\t3-map && npm install && npm run build      :: ② 打包前端
.venv\Scripts\python.exe serve_demo.py --port 8080      :: ③ 起服务
```

发布为 WorkBuddy 二级链接时按平台的「发布为应用」流程选择本目录，
入口即 `serve_demo.py`（单端口 HTTP 服务）。

**沙箱部署适配**：`serve_demo.py` 读 `PORT` 环境变量决定端口、有 `PORT` 时自动绑定
`0.0.0.0`（本地无 `PORT` 时仍是 `127.0.0.1:8080`），符合发布沙箱「监听 PORT +
绑 0.0.0.0」要求。沙箱会排除 `dist/` 这类构建产物，故前端产物除 `dist/` 外
另存一份 `frontend/t3-map/web/`（普通目录名，随源码上传）；服务启动优先用 `dist/`，
不可用时回退 `web/`，保证线上地图前端正常。

**多轮实验区块**：首页读 `demo/series/` 内置快照（夏/T5 真跑的 300/600/900 系列），
展示曲线（内联 SVG）、逐点指标表、结论（finding + boundary 原样透传）与
`series.json` 下载；快照缺失时整块不渲染，不影响双地图与对比表。

### 回放速度与演示视图（2026-12-03 调整）

- **默认 2 倍速**（每仿真秒 0.5 s 墙钟），不再用原来的 20 倍速：车流、排队与信号切换
  看得清。启动参数 `--speed 1` 为实时、`--speed 4` 为 4 倍速；`--frame-interval`
  仍可直接使用。首页控制条通过 `action=speed&value=` 动态调速，左右两路共享同一
  `args`，一次点击同时变速，保证并排画面对齐。
- 首页 iframe 自动带 `?view=map`：地图前端只渲染大地图，隐去顶栏、指标行与侧栏，
  430 px 高的 iframe 里路面、斑马线与车辆都撑得开。
- 地图改为浅色拟真风：街区底纹 + 宽路面 + 车道虚线 + 路口斑马线 / 停止线 +
  俯视小汽车（缓行车辆显示为暖红）。路口坐标由 `/api/scene` 新增的 `junctions`
  字段提供，旧版服务缺该字段时回退到路网中心。
- 首页与工作台的开发协作口吻文案已清理（如「验收前必须和一组钉死」、
  「可直接抄进报告」、「用坏样本测错误提示」等），改为面向评审的正式表述。

## 底层改动（同一提交内）

- `t3_replay_server.py` 新增 `--mount /前缀=目录`（可重复）：同端口挂多个数据源，
  前缀路由互不串台；挂载点数据源锁定。原单源模式（8765/8766 用法）完全不变。
- `serve_demo.py`（新）：装配层——静态前端 + 多挂载回放 + 数据下载 + 演示首页。
- 回归测试：`TestReplayMultiMount`（前缀路由/锁定/汇总）、`TestServeDemoAssembly`
  （挂载计划/回退/下载安全）。

**Git Bash 提醒**：`--mount /left=...` 以 `/` 开头的参数会被 MSYS 改写成
`C:/...PortableGit/left`，需加 `MSYS_NO_PATHCONV=1`；cmd / PowerShell 不受影响。

## B 版待办（云端真跑，初评窗口有余力才动）

1. **SUMO 进云端**：装 `eclipse-sumo` pip 包（含 sumo/duarouter/netconvert），
   改 `t5/run_case.py` 的 `find_sumo_tools()`：无 `SUMO_HOME` 时回落到 pip 包的
   `sumo/bin`。本机 pip 直连官方源下载 wheel 超时（文件大），部署机需网络通畅或预装。
2. **产物持久化**：云端无状态，重启丢 `runs/`。要么挂持久卷，要么接受
   「重启后只剩预置演示数据」（演示页本来就是预计算，影响可控）。
3. **限流**：一次对比真跑两次 SUMO（各十几秒），要按 IP 限流 + 单次时长上限，
   防止评委同时点开把小容器卡死。
