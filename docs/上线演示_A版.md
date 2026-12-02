# 上线演示 · A 版只读演示（2026-12-02）

> 目标：材料提交（12/7）前挂出一个链接，评审打开就能看完整演示——
> 双地图并排回放（感应 vs 固定）+ 对比表 + 产物下载。页面标注「预计算结果回放」，
> 不开放真跑仿真，因此不受答辩现场网络/算力影响。

## 路由一览（单端口，默认 8080）

| 路径 | 内容 |
|---|---|
| `/` | 演示首页：说明徽标 + 双地图 iframe + 对比表（含排队与相对变化）+ 下载链接 |
| `/map/*` | 地图前端静态产物（`frontend/t3-map/dist`，`npm run build` 输出，不入库） |
| `/left/api/*` | 左图回放 = `runs/compare/actuated`，**数据源锁定**（换源请求 403） |
| `/right/api/*` | 右图回放 = `runs/compare/static`，同上 |
| `/data/*` | `compare.json`、各策略 `result.json` 等下载（后缀白名单，防路径穿越） |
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
