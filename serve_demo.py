"""A 版演示装配：一个端口对外提供完整演示（部署上线用）。

为什么需要它
------------
线上部署通常只给一个端口/一个网址，而本地开发是四服务分立
（8501 工作台 / 8765+8766 回放 / 5180 地图）。这个脚本把演示要用的部分
并成一个端口：

    /                演示首页（说明 + 双地图并排 + 对比表 + 多轮实验 + 下载）
    /map/*           地图前端静态产物（frontend/t3-map 的 npm run build 输出）
    /left/api/*      左图回放 = runs/compare/actuated（数据源锁定）
    /right/api/*     右图回放 = runs/compare/static（数据源锁定）
    /data/*          compare.json 与各策略 result.json 下载
    /data/series.json  多轮实验快照下载（demo/series 内置）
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
import gzip
import json
import mimetypes
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import t3_replay_server as rp

ROOT = Path(__file__).resolve().parent
DEFAULT_DATA_DIR = ROOT / "runs" / "compare"
FALLBACK_DATA_DIR = ROOT / "demo" / "compare"
DEFAULT_DIST = ROOT / "frontend" / "t3-map" / "dist"
#: 发布沙箱会排除 dist/ 这类构建产物目录，随源码带一份副本（名字不含 build/dist），
#: 保证线上也能提供地图前端；本地开发仍优先用最新的 dist/。
SHIPPED_DIST = ROOT / "frontend" / "t3-map" / "web"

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
            note = "" if candidate == DEFAULT_DATA_DIR else " · 当前展示内置实验快照"
            return candidate, note
    raise FileNotFoundError(
        "没有找到对比数据（compare.json）。先跑一次对比：\n"
        "    .venv\\Scripts\\python.exe -m t5.service --scene single_tls "
        "--vph 600 --duration 600 --compare\n"
        "或者跑引导：\n"
        "    .venv\\Scripts\\python.exe tools\\bootstrap_demo.py"
    )


def replay_case_sources(mounts: dict[str, "rp.ReplayWorker"]) -> dict[str, "rp.ReplayWorker"]:
    """把 case_id 映射到挂载 worker：既认策略目录名，也认 /left /right 槽位名。"""
    sources: dict[str, rp.ReplayWorker] = {}
    for prefix, worker in mounts.items():
        if not prefix:
            continue
        sources[prefix.lstrip("/")] = worker
        try:
            sources[worker.run_dir.name] = worker
        except Exception:
            pass
    return sources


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


def load_series_snapshot() -> tuple[dict | None, str | None, Path | None]:
    """读 demo/series 内置快照（最新一个系列），返回 (series.json 文档, 曲线 SVG, 目录)。

    和对比数据一样，A 版只展示固定快照：无论本地 runs/ 里跑过什么，
    发布出去的内容始终一致、可复现。读不到返回 (None, None, None)，首页不渲染多轮区块。
    """
    base = ROOT / "demo" / "series"
    if not base.is_dir():
        return None, None, None
    for d in sorted(base.glob("series_*"), reverse=True):
        doc_path = d / "series.json"
        if not doc_path.is_file():
            continue
        try:
            doc = json.loads(doc_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict) or not doc.get("rows"):
            continue
        svg_path = d / "series_chart.svg"
        svg = svg_path.read_text(encoding="utf-8") if svg_path.is_file() else None
        return doc, svg, d
    return None, None, None


def _strip_svg_conclusion(svg: str) -> str:
    """A 版展示适配：去掉 SVG 底部的结论文字（由 HTML 完整呈现），
    并修复顶部标题拥挤与底部横轴被裁切的问题。"""
    lines: list[str] = []
    for ln in svg.splitlines():
        s = ln.lstrip()
        if s.startswith("<text") and (
            "结论：" in ln or "以上结论基于" in ln or "　　　" in ln
        ):
            continue
        # 原图三行标题挤在 y=34/54/66，副标题上移 6px 腾出间距
        if s.startswith("<text") and 'font-size="17"' in ln and 'y="34"' in ln:
            ln = ln.replace('y="34"', 'y="30"', 1)
        if s.startswith("<text") and 'font-size="12"' in ln and "横轴：" in ln:
            ln = ln.replace('y="54"', 'y="48"', 1)
        lines.append(ln)
    return "\n".join(lines).replace(
        'viewBox="0 0 760 460" width="760" height="460"',
        'viewBox="0 0 760 434" width="760" height="434"',
    ).replace(
        '<rect width="760" height="460" fill="#ffffff"/>',
        '<rect width="760" height="434" fill="#ffffff"/>',
    )


def _bold_md(text: str) -> str:
    """把 **加粗** 转 HTML <strong>，其余文本转义。"""
    import html as _html
    return "".join(
        _html.escape(part) if i % 2 == 0 else f"<strong>{_html.escape(part)}</strong>"
        for i, part in enumerate(str(text).split("**"))
    )


def render_series_html(doc: dict, svg: str | None) -> str:
    """多轮实验区块：曲线（内联 SVG）+ 逐点表 + 结论，数据全部来自 series.json 快照。"""
    import html as _html
    from t5.series_view import series_table_rows, conclusion_lines

    parts: list[str] = []
    if svg:
        parts.append('<div class="series-chart">' + _strip_svg_conclusion(svg) + "</div>")
    else:
        parts.append('<p class="sub">曲线图缺失，请看下方逐点数据。</p>')

    rows = series_table_rows(doc)
    if rows:
        thead = "".join(f"<th>{_html.escape(c)}</th>" for c in rows[0])
        tbody = "".join(
            "<tr>" + "".join(f"<td>{_html.escape(c)}</td>" for c in r) + "</tr>"
            for r in rows[1:]
        )
        parts.append("<table><thead><tr>" + thead + "</tr></thead><tbody>" + tbody + "</tbody></table>")

    for line in conclusion_lines(doc):
        parts.append(f"<p class='series-note'>{_bold_md(line)}</p>")

    parts.append('<p class="series-download"><a href="/data/series.json" download>下载 series.json</a></p>')
    return "\n".join(parts)


def render_index(mounts: list[tuple[str, Path]], note: str,
                 series_html: str = "") -> str:
    """演示首页：面向评审的只读实验回放页（配色对齐方案讨论稿）。

    用占位符替换而不是 f-string：CSS 与 JS 里满是花括号，保持原样最省心。
    series_html 非空时插入「多轮流量实验」区块，缺快照时整块不渲染。
    """
    strategy_of = {prefix: path.name for prefix, path in mounts}
    left = strategy_of.get("/left", "actuated")
    right = strategy_of.get("/right", "static")
    left_cn = "感应控制" if left == "actuated" else left
    right_cn = "固定配时" if right == "static" else right
    api_list = json.dumps([f"{prefix}/api/control" for prefix, _ in mounts])
    html = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>交通信号策略对比实验 · Team SkyBound</title>
<style>
  :root { --ink:#192d31; --sub:#5d7275; --green:#146b60; --border:#dbe4e3;
          --paper:#f3f5f4; --gold:#b88336; }
  * { box-sizing:border-box; }
  body { margin:0; background:var(--paper); color:var(--ink);
         font:15px/1.7 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif; }
  header, main, footer { max-width:1440px; margin:auto; padding-left:32px; padding-right:32px; }
  header { padding-top:22px; padding-bottom:18px; border-bottom:1px solid var(--border); }
  .brand { display:flex; align-items:center; gap:14px; }
  .mark { width:38px; height:38px; border-radius:9px; background:var(--green); color:#fff;
          display:grid; place-items:center; font-weight:800; letter-spacing:1px; font-size:14px; }
  .eyebrow { margin:0; color:var(--green); font-size:12px; font-weight:700; letter-spacing:1px; }
  h1 { font-size:28px; line-height:1.35; margin:2px 0 0; }
  .badge { margin-left:auto; font-size:12px; padding:4px 12px; border-radius:999px;
           background:#f6eddd; color:#8b5d20; white-space:nowrap; }
  .sub { margin:12px 0 0; color:var(--sub); font-size:14px; max-width:1000px; }
  main { padding-bottom:28px; }
  .playbar { display:flex; align-items:center; gap:10px; flex-wrap:wrap; background:#fff;
             border:1px solid var(--border); border-radius:9px; padding:12px 16px; margin:18px 0 16px; }
  .playbar-label { font-size:13px; font-weight:700; color:var(--green); margin-right:4px; }
  .playbar button, .speed button { background:#fff; border:1px solid #c7d6d4; border-radius:5px;
             color:var(--ink); padding:6px 13px; cursor:pointer; font-size:13px; }
  .playbar button:hover, .speed button:hover { background:#edf5f2; }
  .speed { display:flex; align-items:center; gap:6px; margin-left:auto; }
  .speed > span { font-size:13px; color:var(--sub); margin-right:4px; }
  .speed button.active { background:var(--green); border-color:var(--green); color:#fff; }
  .ctl-status { font-size:12px; color:var(--green); }
  .ctl-status.warn { color:#b35c2c; }
  .maps { display:flex; gap:16px; flex-wrap:wrap; }
  .map-card { flex:1 1 440px; background:#fff; border:1px solid var(--border);
              border-radius:9px; overflow:hidden; box-shadow:0 6px 20px #203c3010; }
  .map-card h2 { font-size:15px; margin:0; padding:11px 16px; border-bottom:1px solid var(--border);
                 display:flex; align-items:baseline; gap:8px; }
  .map-card h2 span { color:var(--sub); font-weight:400; font-size:12px; }
  .map-card iframe { width:100%; height:430px; border:0; display:block; background:#eef3ee; }
  .legend { display:flex; gap:22px; flex-wrap:wrap; margin:14px 2px 0; color:var(--sub); font-size:12px; }
  .legend span { display:flex; align-items:center; gap:7px; }
  .legend i { width:14px; height:9px; border-radius:2px; display:inline-block; }
  .legend i.car { background:#e0a15c; }
  .legend i.slow { background:#d9735f; }
  .legend i.signal { background:#54b383; border-radius:50%; width:9px; height:9px; }
  h2 { font-size:18px; margin:0 0 4px; }
  table { border-collapse:collapse; width:100%; background:#fff; font-size:13px;
          margin-top:10px; border:1px solid var(--border); border-radius:9px; overflow:hidden; }
  th, td { padding:9px 12px; border-bottom:1px solid var(--border); text-align:right; }
  th:first-child, td:first-child { text-align:left; }
  th { background:#f1f5f3; color:var(--sub); font-weight:600; }
  td.delta-down { color:#146b60; } td.delta-up { color:#b35c2c; }
  .result, .downloads, .series { margin-top:24px; }
  .downloads a, .series a { display:inline-block; margin:6px 14px 0 0; color:var(--green);
                 font-size:13px; text-decoration:none; }
  .downloads a:hover, .series a:hover { text-decoration:underline; }
  .series-chart { background:#fff; border:1px solid var(--border); border-radius:9px;
                  padding:8px; margin-top:10px; }
  .series-chart svg { display:block; width:100%; height:auto; }
  .series-note { margin:8px 0 0; color:var(--ink); font-size:13px; line-height:1.75; }
  .series-note strong { color:var(--green); }
  footer { padding-top:20px; padding-bottom:30px; color:var(--sub); font-size:12px;
           border-top:1px solid var(--border); margin-top:28px; line-height:1.9; }
  @media (max-width: 760px) {
    header, main, footer { padding-left:16px; padding-right:16px; }
    .badge { display:none; }
    .speed { margin-left:0; }
  }
</style>
</head>
<body>
<header>
  <div class="brand">
    <span class="mark">SB</span>
    <div>
      <p class="eyebrow">TEAM SKYBOUND · 交通仿真与策略可视化平台</p>
      <h1>交通信号策略对比实验</h1>
    </div>
    <span class="badge">可复现实验 · 回放演示</span>
  </div>
  <p class="sub">同一个单路口、同一股车流（600 veh/h）、同一时长（600 s）、同一随机种子，
     只改变信号控制策略：__LEFT_CN__ 对比 __RIGHT_CN__。两侧画面同步播放，便于直接观察排队与通行差异。__NOTE__</p>
</header>
<main>
  <section class="playbar">
    <span class="playbar-label">回放控制</span>
    <button onclick="ctl('action=pause')">暂停</button>
    <button onclick="ctl('action=resume')">继续</button>
    <button onclick="ctl('action=seek&amp;t=0')">从头播放</button>
    <div class="speed">
      <span>播放速度</span>
      <button data-speed="0.5" onclick="setSpeed(0.5)">0.5×</button>
      <button data-speed="1" onclick="setSpeed(1)">1×</button>
      <button data-speed="2" class="active" onclick="setSpeed(2)">2×</button>
      <button data-speed="4" onclick="setSpeed(4)">4×</button>
    </div>
    <span id="ctlStatus" class="ctl-status">两路画面同步播放</span>
  </section>
  <section class="maps">
    <article class="map-card"><h2>__LEFT_CN__ <span>__LEFT__</span></h2>
      <iframe src="/map/index.html?api=/left&amp;view=map"></iframe></article>
    <article class="map-card"><h2>__RIGHT_CN__ <span>__RIGHT__</span></h2>
      <iframe src="/map/index.html?api=/right&amp;view=map"></iframe></article>
  </section>
  <div class="legend">
    <span><i class="car"></i>车辆</span>
    <span><i class="slow"></i>缓行 / 排队车辆</span>
    <span><i class="signal"></i>路口信号灯</span>
    <span>白色条纹为车道分隔线与路口斑马线</span>
  </div>
  <section class="result">
    <h2>实验结果对比</h2>
    <div id="compare">正在加载对比数据…</div>
  </section>
__SERIES_SECTION__
  <section class="downloads">
    <h2>实验数据</h2>
    <a href="/data/compare.json" download>对比汇总 compare.json</a>
    <a href="/data/__LEFT__/result.json" download>__LEFT_CN__ result.json</a>
    <a href="/data/__RIGHT__/result.json" download>__RIGHT_CN__ result.json</a>
  </section>
</main>
<footer>
  本页展示同一单路口在两种信号策略下的对比实验回放；画面与指标均来自同一次仿真运行，实验条件与随机种子固定，可重复复现。<br>
  指标说明：平均速度按 ΣrouteLength / Σduration（tripinfo）计算；排队车辆数由 SUMO 排队输出按 7.5 m/辆折算。
</footer>
<script>
const APIS = __APIS__;
// 发布沙箱对 iframe 内子请求只认 sharecode；从地址栏读取后透传到每个请求，
// 不依赖浏览器 cookie，避免地图黑屏与"实时服务未连接"。
const SHARECODE = new URLSearchParams(location.search).get("sharecode") || "";
function withSC(u) {
  if (!SHARECODE) return u;
  return u + (u.includes("?") ? "&" : "?") + "sharecode=" + encodeURIComponent(SHARECODE);
}
// iframe src 在服务端拿不到 sharecode（网关会剥离），这里在浏览器侧补上，
// 地图页及其 JS/API 请求才能带上鉴权。
document.querySelectorAll("iframe").forEach(f => {
  if (SHARECODE && f.src && f.src.indexOf("sharecode=") < 0) {
    f.src = withSC(f.src);
  }
});
// 首页总控：不再请求后端 /api/control（新回放已改为前端内存播放，后端控制无效），
// 直接把同一条指令广播给两个地图 iframe，由它们各自的播放器同步执行。
function postToMaps(payload) {
  document.querySelectorAll(".maps iframe").forEach(f => {
    if (f.contentWindow) {
      f.contentWindow.postMessage(Object.assign({source:"skybound-host"}, payload), "*");
    }
  });
}
function ctl(qs) {
  const params = new URLSearchParams(qs);
  const action = params.get("action") || "";
  const payload = { action: action };
  if (params.has("value")) payload.value = Number(params.get("value"));
  if (params.has("t")) payload.t = Number(params.get("t"));
  postToMaps(payload);
  const box = document.getElementById("ctlStatus");
  box.textContent = "两路画面已同步";
  box.className = "ctl-status";
}
// 地图内单独点过按钮时回告，状态文字如实提示两路可能已不同步。
window.addEventListener("message", function(event) {
  const d = event.data;
  if (!d || d.source !== "skybound-map") return;
  const box = document.getElementById("ctlStatus");
  box.textContent = (d.side || "某路") + "已单独调整 · 两路可能不同步";
  box.className = "ctl-status warn";
});
function setSpeed(v) {
  ctl("action=speed&value=" + v);
  document.querySelectorAll(".speed button").forEach(b =>
    b.classList.toggle("active", b.dataset.speed === String(v)));
}
fetch(withSC("/data/compare.json"), {cache:"no-store"}).then(r => r.json()).then(d => {
  const rows = d.rows || [];
  const cols = [
    ["strategy", "策略"], ["mean_speed_ms", "平均速度 m/s"],
    ["avg_waiting_time_s", "平均等待 s"], ["avg_travel_time_s", "平均行程 s"],
    ["avg_time_loss_s", "时间损失 s"], ["vehicles_completed", "完成车辆"],
    ["avg_queue_veh", "平均排队 辆"], ["max_queue_veh", "最大排队 辆"],
  ];
  const fmt = (k, v) => (v === null || v === undefined) ? "—"
      : (k === "vehicles_completed" ? v : Number(v).toFixed(3));
  let html = "<table><tr>" + cols.map(c => `<th>${c[1]}</th>`).join("") + "</tr>";
  rows.forEach((row) => {
    html += "<tr>" + cols.map(([k]) => {
      if (k === "strategy") return `<td>${row[k]}</td>`;
      const dv = (row.delta_vs_first || {})[k + "_pct"];
      const cls = dv === null || dv === undefined ? ""
          : (k === "avg_waiting_time_s" || k === "avg_travel_time_s"
             || k === "avg_time_loss_s" || k === "max_queue_veh"
             ? (dv < 0 ? "delta-down" : "delta-up")
             : (dv > 0 ? "delta-down" : "delta-up"));
      const text = dv === null || dv === undefined ? "" : ` (${dv > 0 ? "+" : ""}${dv.toFixed(1)}%)`;
      return `<td class="${cls}">${fmt(k, row[k])}${text}</td>`;
    }).join("") + "</tr>";
  });
  html += "</table><p class='sub' style='margin-top:8px;font-size:12px'>括号内为相对基准策略的变化；等待、行程与排队下降，速度与完成车辆上升即为改善。</p>";
  document.getElementById("compare").innerHTML = html;
}).catch(() => {
  document.getElementById("compare").innerHTML = "<p>对比数据暂时无法加载，请稍后刷新页面。</p>";
});
</script>
</body>
</html>
"""
    series_section = ""
    if series_html:
        series_section = (
            '  <section class="series">\n'
            "    <h2>多轮流量实验</h2>\n"
            "    <p class=\"sub\">同一场景在多个流量点各跑一轮，观察等待与排队随流量的变化；"
            "点之间没有插值，结论由规则从数据读出，可复现。</p>\n"
            + series_html + "\n"
            "  </section>"
        )
    for key, value in (
        ("__LEFT_CN__", left_cn),
        ("__RIGHT_CN__", right_cn),
        ("__LEFT__", left),
        ("__RIGHT__", right),
        ("__NOTE__", note),
        ("__APIS__", api_list),
        ("__SERIES_SECTION__", series_section),
    ):
        html = html.replace(key, value)
    return html


class DemoSite:
    """静态资源 + 数据下载，叠加在 t3_replay_server 的多挂载回放之上。"""

    def __init__(self, data_dir: Path, dist: Path | None,
                 mounts: list[tuple[str, Path]], note: str = "",
                 series_dir: Path | None = None) -> None:
        self.data_dir = data_dir
        self.dist = dist
        self.mounts = mounts
        self.note = note
        self.series_dir = series_dir
        series_html = ""
        if series_dir and (series_dir / "series.json").is_file():
            try:
                doc = json.loads((series_dir / "series.json").read_text(encoding="utf-8"))
                svg_path = series_dir / "series_chart.svg"
                svg = svg_path.read_text(encoding="utf-8") if svg_path.is_file() else None
                if isinstance(doc, dict) and doc.get("rows"):
                    series_html = render_series_html(doc, svg)
            except (OSError, ValueError):
                pass
        self.index_html = render_index(mounts, note, series_html)

    def safe_series_file(self, text: str) -> Path | None:
        """多轮快照下载：只允许 series.json，且必须来自已解析的快照目录。"""
        if not self.series_dir or text != "series.json":
            return None
        target = (self.series_dir / text).resolve()
        if self.series_dir.resolve() not in target.parents:
            return None
        return target if target.is_file() else None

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

        def _json_compact(self, payload: dict, status: int = 200) -> None:
            """整场回放包：紧凑 JSON + 可选 gzip，一次传完，取代逐秒轮询。"""
            body = json.dumps(
                payload, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
            encoding = None
            if len(body) > 1024 and "gzip" in self.headers.get("Accept-Encoding", "").lower():
                body = gzip.compress(body, compresslevel=6)
                encoding = "gzip"
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            if encoding:
                self.send_header("Content-Encoding", encoding)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _bytes(self, body: bytes, content_type: str, status: int = 200,
                   cache_seconds: int = 0) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            if cache_seconds > 0:
                # 带 content hash 的构建产物内容永不变，可长缓存：首页第二个
                # iframe 直接命中浏览器缓存，省一次 234KB 跨网传输，首屏减半。
                self.send_header(
                    "Cache-Control", f"public, max-age={cache_seconds}, immutable"
                )
            else:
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
                summaries = {p: w.summary() for p, w in mounts.items() if p}
                first = next(iter(summaries.values()), {})
                self._json(
                    {
                        "ok": True,
                        "mode": "demo-replay",
                        "data_dir": str(site.data_dir),
                        "playback_speed": first.get("playback_speed"),
                        "mounts": summaries,
                    }
                )
                return

            # 0b) 一次性整场回放：/api/replay/{case_id}（压缩 JSON）
            # 与旧的 /api/replay（切 run_dir）区分：多一段路径就是取全量数据。
            # 双地图 iframe 会带 /left、/right 前缀，这里一并接住。
            replay_marker = "/api/replay/"
            if replay_marker in path:
                from urllib.parse import unquote
                head, _, tail = path.partition(replay_marker)
                if tail and "/" not in tail and (not head or head in mounts):
                    case_id = unquote(tail).strip()
                    if head:
                        # 挂载前缀优先：/left/api/replay/actuated 必取左路数据
                        bundle = rp.build_replay_bundle(mounts[head], case_id)
                    else:
                        sources = replay_case_sources(mounts)
                        worker = sources.get(case_id)
                        if worker is not None:
                            bundle = rp.build_replay_bundle(worker, case_id)
                        elif case_id in {"compare", "both", "all"}:
                            cases: dict[str, dict] = {}
                            for p, w in mounts.items():
                                if not p:
                                    continue
                                # 同时提供槽位名（left）与策略目录名（actuated）
                                for key in {p, p.lstrip("/"), w.run_dir.name}:
                                    cases[key] = rp.build_replay_bundle(w, key)
                            bundle = {"ok": True, "case_id": "compare", "cases": cases}
                        else:
                            self._json(
                                {"ok": False, "error": f"未知的 case_id: {case_id}"},
                                status=404,
                            )
                            return
                    self._json_compact(bundle)
                    return

            # 1) 回放 API（/left/api/*、/right/api/*，以及裸 /api/health 汇总）
            prefix, worker, sub = rp.match_mount(mounts, path)
            self.mount_prefix = prefix
            if sub.startswith("/api/"):
                rp.dispatch_api(self, worker, sub, query, mounts)
                return

            # 2) 演示首页
            if path == "/":
                page = site.index_html
                # 发布沙箱对 iframe 内的子请求只认 sharecode；把它透传进 iframe
                # 的 src，地图页及其 JS/API 请求才能带上鉴权，避免"实时服务未连接"。
                sc = query.get("sharecode", [""])[0]
                if sc:
                    import html as _html
                    esc = _html.escape(sc, quote=True)
                    page = page.replace(
                        'src="/map/index.html?api=',
                        f'src="/map/index.html?sharecode={esc}&amp;api=',
                    )
                self._bytes(page.encode("utf-8"), _STATIC_TYPES[".html"])
                return

            # 4a) 多轮实验快照下载（独立于对比数据目录，固定文件名）
            if path == "/data/series.json":
                target = site.safe_series_file("series.json")
                if target is None:
                    self._json({"ok": False, "error": "多轮实验快照不存在"}, status=404)
                    return
                self._bytes(target.read_bytes(), _STATIC_TYPES[".json"])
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
            # /assets/* 文件名带 content hash（内容不变）→ 长缓存；
            # index.html 引用会随构建变 → 保持 no-store。
            cache = 31536000 if "/assets/" in path else 0
            # 预设回放 JSON 体积较大：有同名 .gz 且浏览器支持时直接回压缩版，
            # 浏览器透明解压，前端代码无需感知。
            gz = target.with_name(target.name + ".gz")
            if (
                target.suffix.lower() == ".json"
                and gz.is_file()
                and "gzip" in self.headers.get("Accept-Encoding", "").lower()
            ):
                body = gz.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Cache-Control", f"public, max-age={cache}" if cache else "no-store")
                self.end_headers()
                self.wfile.write(body)
                return
            self._bytes(target.read_bytes(), ctype, cache_seconds=cache)

        def log_message(self, fmt: str, *args) -> None:
            print(f"[serve-demo] {fmt % args}")

    return Handler


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="A 版演示装配：单端口首页+双路回放+数据下载")
    # 部署沙箱会注入 PORT 并要求绑定 0.0.0.0；本地开发保持 127.0.0.1:8080 不变。
    port_env = os.environ.get("PORT")
    parser.add_argument("--host", default="0.0.0.0" if port_env else "127.0.0.1")
    parser.add_argument("--port", type=int, default=int(port_env) if port_env else 8080)
    parser.add_argument("--data", default=str(DEFAULT_DATA_DIR),
                        help="对比数据目录（compare.json 所在，默认 runs/compare，缺则回退 demo/compare）")
    parser.add_argument("--dist", default=str(DEFAULT_DIST),
                        help="地图前端打包产物目录（frontend/t3-map/dist）")
    parser.add_argument("--frame-interval", type=float, default=0.5,
                        help="每个仿真秒的墙钟耗时，0.5 = 2 倍速（默认）")
    parser.add_argument("--speed", type=float, default=None,
                        help="回放倍速：1 = 实时，2 = 2 倍速；给此值会覆盖 --frame-interval")
    parser.add_argument("--loop", action="store_true", default=True)
    parser.add_argument("--no-loop", dest="loop", action="store_false")
    args = parser.parse_args()
    if args.speed is not None:
        if not 0.25 <= args.speed <= 20:
            parser.error("--speed 需在 0.25 ~ 20 之间")
        args.frame_interval = 1.0 / args.speed
    if args.frame_interval <= 0:
        parser.error("--frame-interval 必须大于 0")
    return args


def main() -> int:
    args = parse_args()
    try:
        data_dir, note = resolve_data_dir(Path(args.data) if args.data else None)
    except FileNotFoundError as exc:
        print(f"ERROR: {exc}")
        return 2
    print(f"[serve-demo] 数据目录 {data_dir}{note}")
    print(f"[serve-demo] 回放倍速 {1.0 / args.frame_interval:.2f}x（每仿真秒 {args.frame_interval:g} s）")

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
        # 部署沙箱可能已排除 dist/，回退到随源码上传的副本
        fallback = Path(args.dist).name == "dist" and (SHIPPED_DIST / "index.html").is_file()
        if fallback:
            dist = SHIPPED_DIST
            print(f"[serve-demo] dist 不可用，回退随源码副本 {SHIPPED_DIST.relative_to(ROOT).as_posix()}")
        else:
            print(f"[serve-demo] 提醒：地图前端产物缺失（{dist}），/map/ 将显示打包指引")
            dist = None
    _, _, series_dir = load_series_snapshot()
    if series_dir:
        print(f"[serve-demo] 多轮实验快照 {series_dir.relative_to(ROOT).as_posix()}")
    else:
        print("[serve-demo] 提醒：没有找到 demo/series 快照，首页不显示多轮实验区块")
    site = DemoSite(data_dir, dist, plan, note, series_dir=series_dir)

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
