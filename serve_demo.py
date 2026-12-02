"""A 版演示装配：一个端口对外提供完整演示（部署上线用）。

为什么需要它
------------
线上部署通常只给一个端口/一个网址，而本地开发是四服务分立
（8501 工作台 / 8765+8766 回放 / 5180 地图）。这个脚本把演示要用的部分
并成一个端口：

    /                演示首页（说明 + 双地图并排 + 对比表 + 下载）
    /map/*           地图前端静态产物（frontend/t3-map 的 npm run build 输出）
    /left/api/*      左图回放 = runs/compare/actuated（数据源锁定）
    /right/api/*     右图回放 = runs/compare/static（数据源锁定）
    /data/*          compare.json 与各策略 result.json 下载
    /api/site        演示元信息（健康状态 + 对比概要）

这是「A 版只读演示」：页面标明预计算结果回放，不开放真跑仿真。
B 版全功能（云端真跑 SUMO + 限流）另行升级。

用法
----
    # 1) 准备数据（没有真跑产物时，bootstrap 会把 demo/compare 引导进来）
    python tools/bootstrap_demo.py

    # 2) 打包地图前端（首次或前端更新后）
    cd frontend/t3-map && npm install && npm run build

    # 3) 起演示服务
    python serve_demo.py --port 8080

工作台（8501）不在本服务里：演示页只展示「一次对比实验」的完整结果，
操作类演示在答辩现场用本地 start_all.bat 全功能版。

Git Bash 用户注意：--mount 一类以 / 开头的参数会被 MSYS 路径转换改写，
需要 MSYS_NO_PATHCONV=1（cmd / PowerShell 不受影响）。
"""

from __future__ import annotations

import argparse
import json
import mimetypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import t3_replay_server as rp

ROOT = Path(__file__).resolve().parent
DEFAULT_DATA_DIR = ROOT / "runs" / "compare"
FALLBACK_DATA_DIR = ROOT / "demo" / "compare"
DEFAULT_DIST = ROOT / "frontend" / "t3-map" / "dist"

#: /data/ 允许下载的文件后缀（演示数据全是文本，不给二进制开洞）
DATA_SUFFIXES = {".json", ".xml", ".log", ".sumocfg"}

_STATIC_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".json": "application/json; charset=utf-8",
    ".xml": "application/xml; charset=utf-8",
    ".map": "application/json",
}


def resolve_data_dir(requested: Path | None) -> tuple[Path, str]:
    """选定对比数据目录：显式指定优先，其次真跑产物，缺了回退仓库内置快照。"""
    if requested and (requested / "compare.json").is_file():
        return requested, ""
    for candidate in (DEFAULT_DATA_DIR, FALLBACK_DATA_DIR):
        if (candidate / "compare.json").is_file():
            note = "" if candidate == DEFAULT_DATA_DIR else "（真跑产物缺失，使用仓库内置快照）"
            return candidate, note
    raise FileNotFoundError(
        "没有找到对比数据（compare.json）。先跑一次对比：\n"
        "    .venv\\Scripts\\python.exe -m t5.service --scene single_tls "
        "--vph 600 --duration 600 --compare\n"
        "或者跑引导：\n"
        "    .venv\\Scripts\\python.exe tools\\bootstrap_demo.py"
    )


def discover_mounts(data_dir: Path) -> list[tuple[str, Path]]:
    """从对比目录发现策略子目录：actuated→/left，static→/right，其余按名追加。

    契约（docs/接口约定_compare.md）保证每个策略一个完整产物目录。
    """
    strategies = sorted(
        child.name
        for child in data_dir.iterdir()
        if child.is_dir() and (child / "fcd.xml").is_file()
    )
    if not strategies:
        raise FileNotFoundError(f"{data_dir} 下没有含 fcd.xml 的策略目录")
    order = {"actuated": "/left", "static": "/right"}
    slots = ["/left", "/right", "/third", "/fourth"]
    mounts: list[tuple[str, Path]] = []
    rest = [s for s in strategies if s not in order]
    for name in [s for s in strategies if s in order] + rest:
        prefix = order.get(name) or (slots[len(mounts)] if len(mounts) < len(slots) else "")
        if prefix:
            mounts.append((prefix, data_dir / name))
    return mounts


def render_index(mounts: list[tuple[str, Path]], note: str) -> str:
    """演示首页。装配层产物，UI 后续由 T4 整合美化。"""
    strategy_of = {prefix: path.name for prefix, path in mounts}
    left = strategy_of.get("/left", "actuated")
    right = strategy_of.get("/right", "static")
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Team SkyBound 交通仿真工作台 · 演示版</title>
<style>
  :root {{ --ink:#1f2937; --muted:#6b7280; --line:#e5e7eb; --accent:#2563eb; }}
  * {{ box-sizing: border-box; }}
  body {{ margin:0; font-family:"Segoe UI","Microsoft YaHei",sans-serif;
         color:var(--ink); background:#f8fafc; }}
  header {{ padding:20px 28px 12px; }}
  h1 {{ font-size:20px; margin:0 0 6px; }}
  .badge {{ display:inline-block; font-size:12px; padding:2px 10px; border-radius:999px;
           background:#fef3c7; color:#92400e; margin-right:8px; }}
  .sub {{ color:var(--muted); font-size:13px; }}
  main {{ padding:0 28px 28px; }}
  .maps {{ display:flex; gap:16px; flex-wrap:wrap; }}
  .map-card {{ flex:1 1 420px; background:#fff; border:1px solid var(--line);
              border-radius:10px; overflow:hidden; }}
  .map-card h2 {{ font-size:14px; margin:0; padding:10px 14px; border-bottom:1px solid var(--line); }}
  .map-card h2 span {{ color:var(--muted); font-weight:normal; font-size:12px; }}
  .map-card iframe {{ width:100%; height:430px; border:0; display:block; }}
  table {{ border-collapse:collapse; width:100%; background:#fff; font-size:13px;
           margin-top:18px; border:1px solid var(--line); border-radius:10px; overflow:hidden; }}
  th, td {{ padding:8px 12px; border-bottom:1px solid var(--line); text-align:right; }}
  th:first-child, td:first-child {{ text-align:left; }}
  th {{ background:#f1f5f9; }}
  td.delta-down {{ color:#16a34a; }} td.delta-up {{ color:#dc2626; }}
  .downloads {{ margin-top:14px; font-size:13px; }}
  .downloads a {{ color:var(--accent); margin-right:16px; text-decoration:none; }}
  footer {{ padding:0 28px 26px; color:var(--muted); font-size:12px; }}
  code {{ background:#eef2f7; padding:1px 5px; border-radius:4px; }}
</style>
</head>
<body>
<header>
  <h1><span class="badge">演示版 · 预计算结果回放</span>交通信号策略对比工作台</h1>
  <div class="sub">单路口 {left}（感应控制）vs {right}（固定配时） · 同一路网、同一车流（600 veh/h）、同一时长（600 s）、同一随机种子{note}</div>
</header>
<main>
  <div class="maps">
    <div class="map-card"><h2>感应控制 actuated <span>/left</span></h2>
      <iframe src="/map/index.html?api=/left" loading="lazy"></iframe></div>
    <div class="map-card"><h2>固定配时 static <span>/right</span></h2>
      <iframe src="/map/index.html?api=/right" loading="lazy"></iframe></div>
  </div>
  <div id="compare">对比表加载中…</div>
  <div class="downloads" id="downloads">
    <a href="/data/compare.json" download>下载 compare.json</a>
    <a href="/data/{left}/result.json" download>下载 {left} result.json</a>
    <a href="/data/{right}/result.json" download>下载 {right} result.json</a>
  </div>
</main>
<footer>
  本页为预置数据只读演示；完整交互（改参数重跑、对话驱动）请在本地运行
  <code>start_all.bat</code>。指标口径：平均速度 = ΣrouteLength / Σduration（tripinfo）；
  排队车辆数 = SUMO queue-output 按进口道统计、7.5 m/辆折算。
</footer>
<script>
fetch("/data/compare.json", {{cache:"no-store"}}).then(r => r.json()).then(d => {{
  const rows = d.rows || [];
  const cols = [
    ["strategy", "策略"], ["mean_speed_ms", "平均速度 m/s"],
    ["avg_waiting_time_s", "平均等待 s"], ["avg_travel_time_s", "平均行程 s"],
    ["avg_time_loss_s", "时间损失 s"], ["vehicles_completed", "完成车辆"],
    ["avg_queue_veh", "平均排队 辆"], ["max_queue_veh", "最大排队 辆"],
  ];
  const fmt = (k, v) => (v === null || v === undefined) ? "—"
      : (k === "vehicles_completed" ? v : Number(v).toFixed(k === "strategy" ? 0 : 3));
  let html = "<table><tr>" + cols.map(c => `<th>${{c[1]}}</th>`).join("") + "</tr>";
  rows.forEach((row, i) => {{
    html += "<tr>" + cols.map(([k, label]) => {{
      if (k === "strategy") return `<td>${{row[k]}}</td>`;
      const dv = (row.delta_vs_first || {{}})[k + "_pct"];
      const cls = dv === null || dv === undefined ? ""
          : (k === "avg_waiting_time_s" || k === "avg_travel_time_s"
             || k === "avg_time_loss_s" || k === "max_queue_veh"
             ? (dv < 0 ? "delta-down" : "delta-up")
             : (dv > 0 ? "delta-down" : "delta-up"));
      const text = dv === null || dv === undefined ? "" : ` (${{dv > 0 ? "+" : ""}}${{dv.toFixed(1)}}%)`;
      return `<td class="${{cls}}">${{fmt(k, row[k])}}${{text}}</td>`;
    }}).join("") + "</tr>";
  }});
  html += "</table><div class='sub' style='margin-top:6px'>括号内为相对第一个策略的变化；等待/行程/排队下降、速度上升即改善。</div>";
  document.getElementById("compare").innerHTML = html;
}}).catch(e => {{
  document.getElementById("compare").innerHTML =
    "<p>对比表加载失败：" + e + "（数据在 /data/compare.json）</p>";
}});
</script>
</body>
</html>
"""


class DemoSite:
    """静态资源 + 数据下载，叠加在 t3_replay_server 的多挂载回放之上。"""

    def __init__(self, data_dir: Path, dist: Path | None,
                 mounts: list[tuple[str, Path]], note: str = "") -> None:
        self.data_dir = data_dir
        self.dist = dist
        self.mounts = mounts
        self.note = note
        self.index_html = render_index(mounts, note)

    # ---- 安全 ----
    def safe_data_file(self, text: str) -> Path | None:
        path = (self.data_dir / text).resolve()
        if self.data_dir.resolve() not in path.parents and path != self.data_dir.resolve():
            return None
        if path.suffix.lower() not in DATA_SUFFIXES or not path.is_file():
            return None
        return path

    def safe_dist_file(self, text: str) -> Path | None:
        if not self.dist:
            return None
        # /assets/* 的引用是绝对路径（vite base=/），统一收进 dist 根下找
        if text.startswith("assets/"):
            candidate = self.dist / text
        else:
            candidate = self.dist / text
        path = candidate.resolve()
        if self.dist.resolve() not in path.parents and path != self.dist.resolve():
            return None
        if not path.is_file():
            return None
        return path


def build_demo_handler(site: DemoSite, mounts: dict[str, rp.ReplayWorker]):
    class Handler(BaseHTTPRequestHandler):
        mount_prefix = ""

        def _headers(self, status: int = 200, content_type: str = "application/json") -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()

        def _json(self, payload: dict, status: int = 200) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._headers(status)
            self.wfile.write(body)

        def _bytes(self, body: bytes, content_type: str, status: int = 200) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_OPTIONS(self) -> None:
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
            self.end_headers()

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            query = parse_qs(parsed.query)
            path = parsed.path

            # 0) 演示元信息（放在回放调度之前，避免被兜底路由吞掉）
            if path == "/api/site":
                self._json(
                    {
                        "ok": True,
                        "mode": "demo-replay",
                        "data_dir": str(site.data_dir),
                        "mounts": {p: w.summary() for p, w in mounts.items() if p},
                    }
                )
                return

            # 1) 回放 API（/left/api/*、/right/api/*，以及裸 /api/health 汇总）
            prefix, worker, sub = rp.match_mount(mounts, path)
            self.mount_prefix = prefix
            if sub.startswith("/api/"):
                rp.dispatch_api(self, worker, sub, query, mounts)
                return

            # 2) 演示首页
            if path == "/":
                self._bytes(site.index_html.encode("utf-8"), _STATIC_TYPES[".html"])
                return

            # 4) 对比数据下载
            if path.startswith("/data/"):
                rel = path[len("/data/"):]
                target = site.safe_data_file(rel)
                if target is None:
                    self._json({"ok": False, "error": "文件不存在或类型不允许"}, status=404)
                    return
                ctype = _STATIC_TYPES.get(target.suffix.lower(), "application/octet-stream")
                self._bytes(target.read_bytes(), ctype)
                return

            # 5) 地图前端静态产物（/map/* 与其引用的 /assets/*）
            rel = path.lstrip("/")
            if rel.startswith("map/"):
                rel = rel[len("map/"):] or "index.html"
            target = site.safe_dist_file(rel) if site.dist else None
            if target is None:
                if rel.endswith("index.html") or path in ("/map", "/map/"):
                    self._bytes(
                        "<h1>地图前端尚未打包</h1><p>在 frontend/t3-map 下执行 "
                        "<code>npm install &amp;&amp; npm run build</code> 后重启本服务。</p>".encode("utf-8"),
                        "text/html; charset=utf-8",
                    )
                    return
                self._json({"ok": False, "error": "Not found"}, status=404)
                return
            ctype = _STATIC_TYPES.get(target.suffix.lower(), "application/octet-stream")
            self._bytes(target.read_bytes(), ctype)

        def log_message(self, fmt: str, *args) -> None:
            print(f"[serve-demo] {fmt % args}")

    return Handler


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="A 版演示装配：单端口首页+双路回放+数据下载")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--data", default=str(DEFAULT_DATA_DIR),
                        help="对比数据目录（compare.json 所在，默认 runs/compare，缺则回退 demo/compare）")
    parser.add_argument("--dist", default=str(DEFAULT_DIST),
                        help="地图前端打包产物目录（frontend/t3-map/dist）")
    parser.add_argument("--frame-interval", type=float, default=0.05)
    parser.add_argument("--loop", action="store_true", default=True)
    parser.add_argument("--no-loop", dest="loop", action="store_false")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        data_dir, note = resolve_data_dir(Path(args.data) if args.data else None)
    except FileNotFoundError as exc:
        print(f"ERROR: {exc}")
        return 2
    print(f"[serve-demo] 数据目录 {data_dir}{note}")

    mounts: dict[str, rp.ReplayWorker] = {}
    try:
        plan = discover_mounts(data_dir)
    except FileNotFoundError as exc:
        print(f"ERROR: {exc}")
        return 2
    replay_args = argparse.Namespace(run_dir="", frame_interval=args.frame_interval, loop=args.loop)
    for prefix, run_dir in plan:
        worker = rp.ReplayWorker(replay_args, locked=True)
        try:
            worker.load(run_dir)
        except (FileNotFoundError, ValueError, rp.ET.ParseError) as exc:
            print(f"ERROR: 挂载 {prefix} <- {run_dir}: {exc}")
            return 2
        mounts[prefix] = worker
        info = worker.summary()
        print(
            f"[serve-demo] {prefix} <- {info['scene_id']}（{Path(info['run_dir']).name}）"
            f" · {info['frames']} 帧 · 平均速度 {info['metrics_mean_speed_ms']} m/s"
        )

    dist = Path(args.dist) if args.dist else None
    if not (dist and (dist / "index.html").is_file()):
        print(f"[serve-demo] 提醒：地图前端产物缺失（{dist}），/map/ 将显示打包指引")
        dist = None
    site = DemoSite(data_dir, dist, plan, note)

    for worker in mounts.values():
        worker.start()
        worker.control("start")

    server = ThreadingHTTPServer((args.host, args.port), build_demo_handler(site, mounts))
    print(f"[serve-demo] 演示页 http://{args.host}:{args.port}  （Ctrl+C 退出）")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[serve-demo] 收到中断，正在退出")
    finally:
        for worker in mounts.values():
            worker.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
