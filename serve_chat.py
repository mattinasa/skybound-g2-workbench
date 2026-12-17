"""最终版工作台：AI 场景建模对话舱 + 双地图指标对比舞台（单进程常驻）。

与 A 版只读演示（serve_demo.py）分开：这里是 B 版全功能，前端对话直接
驱动真实 SUMO 双策略仿真，一次性回传完整轨迹 JSON，右侧双地图立即
60FPS 插值播放。A 版演示页保持不动，仍可用于线上只读回放。

路由
----
    GET  /                     新布局首页（左 35% 对话舱 + 右 65% 舞台）
    POST /api/chat_simulate    核心接口：自然语言 -> 参数 -> 双跑 -> 全量结果
    GET  /api/health          健康检查（iframe 探测用）
    GET  /left/api/health     左路健康（感应控制）
    GET  /right/api/health    右路健康（固定配时）
    GET  /left/api/replay/*   左路初始回放包
    GET  /right/api/replay/*  右路初始回放包
    GET  /map/*  /assets/*    地图前端静态产物（含离线 presets）
    GET  /api/site            元信息

用法
----
    python serve_chat.py --port 8080
    # 或双击 start_chat.bat（纯 ASCII，常驻进程）

仿真在后台线程执行，POST 返回一次性完整结果；前端用 postMessage 把两侧
轨迹直接注入 iframe 内存播放器，无需任何逐秒轮询。
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import t3_replay_server as rp

ROOT = Path(__file__).resolve().parent
DIST = ROOT / "frontend" / "t3-map" / "dist"
SHIPPED_DIST = ROOT / "frontend" / "t3-map" / "web"
PRESET_DIRS = (DIST / "presets", SHIPPED_DIST / "presets")
INITIAL_COMPARE = ROOT / "runs" / "compare"
FALLBACK_COMPARE = ROOT / "demo" / "compare"
SHOWCASE_DIR = ROOT / "demo" / "showcase"
SANDBOX_DIR = ROOT / "demo" / "sandbox"
SERIES_DIR = ROOT / "demo" / "series"


def load_series_snapshot() -> tuple[dict | None, str | None]:
    """读 demo/series 内置多轮快照（最新一个系列），返回 (series.json 文档, 曲线 SVG)。

    与 A 版同一口径：只读固定快照，工作台不做实时多轮计算，保证展示可复现。
    读不到返回 (None, None)，视图里显示缺失提示。
    """
    if not SERIES_DIR.is_dir():
        return None, None
    for d in sorted(SERIES_DIR.glob("series_*"), reverse=True):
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
        return doc, svg
    return None, None


def _strip_svg_conclusion(svg: str) -> str:
    """去掉 SVG 底部结论文字（由 HTML 完整呈现），并修掉顶部标题拥挤与横轴裁切。"""
    lines: list[str] = []
    for ln in svg.splitlines():
        s = ln.lstrip()
        if s.startswith("<text") and (
            "结论：" in ln or "以上结论基于" in ln or "　　　" in ln
        ):
            continue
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


def render_series_html(doc: dict | None, svg: str | None) -> str:
    """多轮实验区块：曲线（内联 SVG）+ 逐点表 + 结论，数据全部来自 series.json 快照。"""
    import html as _html
    from t5.series_view import series_table_rows, conclusion_lines

    if not doc:
        return '<p class="series-note">多轮实验快照缺失（demo/series/series_*/series.json），暂无法展示。</p>'
    parts: list[str] = []
    if svg:
        parts.append('<div class="series-chart">' + _strip_svg_conclusion(svg) + "</div>")
    else:
        parts.append('<p class="series-note">曲线图缺失，请看下方逐点数据。</p>')

    try:
        rows = series_table_rows(doc)
    except Exception:
        rows = []
    if rows:
        thead = "".join(f"<th>{_html.escape(str(c))}</th>" for c in rows[0])
        tbody = "".join(
            "<tr>" + "".join(f"<td>{_html.escape(str(c))}</td>" for c in r) + "</tr>"
            for r in rows[1:]
        )
        parts.append('<table class="series-table"><thead><tr>' + thead
                     + "</tr></thead><tbody>" + tbody + "</tbody></table>")

    try:
        for line in conclusion_lines(doc):
            parts.append(f"<p class='series-note'>{_bold_md(line)}</p>")
    except Exception:
        pass
    return "\n".join(parts)

STATIC_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".json": "application/json; charset=utf-8",
    ".xml": "application/xml; charset=utf-8",
    ".gz": "application/octet-stream",
    ".map": "application/json",
}

#: 最近一次仿真的完整轨迹，供刷新页面后的 /api/replay 与指标复用。
_LATEST: dict | None = None
_LATEST_LOCK = threading.Lock()
#: 防止并发仿真互相踩运行目录与 CPU
_SIM_LOCK = threading.Lock()

#: 前端未带 context 时的服务端兜底：把最近一轮的参数交给 chat_sim，
#: 是否沿用 / 是否算新场景由语义判断（有模型时模型给 new_scene，降级时规则兜底）。
def _last_run_ctx() -> dict | None:
    """最近一次成功运行的上下文（线程安全读取）。"""
    with _LATEST_LOCK:
        latest = _LATEST
        if not isinstance(latest, dict) or not isinstance(latest.get("params"), dict):
            return None
        return {"prev_params": latest.get("params"),
                "prev_case_id": latest.get("case_id") or ""}


def _auto_context(text: str) -> dict | None:
    """前端没带 context 时，一律附带最近一轮参数；这里不做任何词面判断。"""
    if not (text or "").strip():
        return None
    return _last_run_ctx()


# --------------------------------------------------------------------------
# 首页：左 35% 对话舱 + 右 65% 双地图指标舞台
# --------------------------------------------------------------------------
def render_index(offline: bool = False) -> str:
    """用占位符替换而非 f-string：CSS/JS 里满是花括号，保持原样最省心。

    offline=True（A 版对外演示复用本页）时，除把顶部角标与对话提示改为
    「离线回放」口径外，页面功能与 B 版完全一致；沙盘库/历史 case/开源视图/
    多轮实验/双地图对比全部保留，仅实时对话接口会返回「仿真失败」提示。
    """
    html = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>智绘交通工作台 | Team SkyBound</title>
<style>
  :root { --ink:#192d31; --sub:#5d7275; --green:#146b60; --green-d:#0e5149;
          --border:#dbe4e3; --paper:#f3f5f4; --gold:#b88336; --warn:#c8641f;
          --card:#ffffff; }
  * { box-sizing:border-box; }
  html, body { height:100%; }
  body { margin:0; background:var(--paper); color:var(--ink);
         font:14px/1.65 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif; }
  header { padding:14px 26px; border-bottom:1px solid var(--border); background:#fff;
           display:flex; align-items:center; flex-wrap:wrap; gap:10px 14px;
           position:relative; z-index:60; }
  .mark { width:34px; height:34px; border-radius:9px; background:var(--green); color:#fff;
          display:grid; place-items:center; font-weight:800; font-size:13px; letter-spacing:1px; }
  .eyebrow { margin:0; color:var(--green); font-size:11px; font-weight:700; letter-spacing:1px; }
  h1 { font-size:19px; margin:1px 0 0; line-height:1.3; }
  .badge { font-size:11px; padding:4px 12px; border-radius:999px;
           background:#eaf4f0; color:var(--green-d); white-space:nowrap; }
  /* 右上角显眼模式切换：实时仿真 / 历史 case 回放 */
  .mode-tabs { margin-left:auto; display:flex; flex-wrap:wrap; max-width:100%;
               gap:0; border:1px solid var(--green);
               border-radius:9px; overflow:hidden; box-shadow:0 2px 8px #146b6022; }
  .mode-tabs button { border:0; background:#fff; color:var(--green-d); cursor:pointer;
      font-size:13px; font-weight:700; padding:9px 13px; white-space:nowrap;
      transition:background .15s,color .15s; }
  .mode-tabs button + button { border-left:1px solid var(--green); }
  .mode-tabs button:hover { background:#edf5f2; }
  .mode-tabs button.active { background:var(--green); color:#fff; }
  /* 历史 case 列表（仅历史模式显示） */
  .case-list { display:none; padding:12px 16px; border-bottom:1px solid var(--border);
               background:#fbfdfc; }
  body.showcase-mode .case-list { display:block; }
  body.showcase-mode .composer { display:none; }
  body.showcase-mode .chat-head p.mode-note { display:block; color:var(--green-d); font-weight:600; }
  .chat-head p.mode-note { display:none; }
  .case-list .list-title { font-size:11px; color:var(--sub); margin:0 0 8px; font-weight:700; }
  .case-card { display:block; width:100%; text-align:left; cursor:pointer; margin-bottom:8px;
      padding:10px 12px; border:1px solid var(--border); border-radius:8px; background:#fff; }
  .case-card:hover { border-color:var(--green); background:#f4faf7; }
  .case-card.active { border-color:var(--green); background:#eaf4f0;
      box-shadow:inset 3px 0 0 var(--green); }
  .case-card b { display:block; font-size:13px; color:var(--ink); margin-bottom:3px; }
  .case-card span { display:block; font-size:11px; color:var(--sub); line-height:1.5; }
  .layout { display:grid; grid-template-columns:35fr 65fr;
            height:calc(100vh - var(--hdr-h, 63px)); }
  /* ---------- 左：AI 场景建模对话舱 ---------- */
  .chat { border-right:1px solid var(--border); background:#fff;
          display:flex; flex-direction:column; min-height:0; }
  .chat-head { padding:16px 20px 12px; border-bottom:1px solid var(--border); }
  .chat-head h2 { font-size:15px; margin:0 0 4px; display:flex; align-items:center; gap:8px; }
  .chat-head p { margin:0; font-size:12px; color:var(--sub); }
  .chat-head .dot { width:8px; height:8px; border-radius:50%; background:#3aa981;
                    box-shadow:0 0 0 4px #e3f4ed; }
  .messages { flex:1; overflow-y:auto; padding:18px 20px; display:flex;
              flex-direction:column; gap:14px; min-height:0; }
  .msg { max-width:92%; font-size:13px; line-height:1.7; }
  .msg .who { font-size:11px; color:var(--sub); margin-bottom:4px; }
  .msg .bubble { padding:10px 13px; border-radius:9px; white-space:pre-wrap; word-break:break-word; }
  .msg.bot .bubble { background:#f1f6f4; border:1px solid var(--border); }
  .msg.user { align-self:flex-end; }
  .msg.user .bubble { background:var(--green); color:#fff; }
  .msg.user .who { text-align:right; }
  .msg.bot .bubble b { color:var(--green-d); }
  /* ---------- 连续对话：改动回显 / 过程步骤 / 一键建议 ---------- */
  .msg .change-note { font-size:11px; color:var(--sub); background:#e8f3ee;
      border:1px solid #d5e9e0; border-radius:6px; padding:5px 8px;
      margin:0 0 8px; white-space:normal; line-height:1.5; }
  .msg .step-note { font-size:11px; color:var(--warn); margin-top:8px;
      white-space:normal; }
  .sugg-chips { display:flex; flex-wrap:wrap; gap:6px; margin-top:10px; }
  .sugg-chip { font:inherit; font-size:11px; padding:5px 9px; cursor:pointer;
      background:#fff; color:var(--green-d); border:1px solid var(--green);
      border-radius:999px; transition:background .15s, box-shadow .15s; }
  .sugg-chip:hover { background:#eef7f3; box-shadow:0 2px 8px #146b6018; }
  /* ---------- 可折叠预设面板：默认收起，从输入框上方向上展开 ---------- */
  /* 面板位于 textarea 上方，max-height 0 -> N 时向上撑开，配合 translateY 做 slide-up */
  .preset-panel { max-height:0; opacity:0; overflow:hidden; transform:translateY(10px);
      pointer-events:none; margin:0; padding:0; border:0 solid var(--border);
      transition:max-height .32s cubic-bezier(.4,0,.2,1), opacity .24s ease,
                 transform .32s cubic-bezier(.4,0,.2,1), margin .32s ease,
                 padding .32s ease, border-width .32s ease; }
  .composer.preset-open .preset-panel {
      max-height:min(460px, 52vh); opacity:1; transform:translateY(0); pointer-events:auto;
      margin:0 0 10px; padding:10px 12px; overflow-y:auto;
      background:#f7faf9; border-width:1px; border-radius:10px;
      box-shadow:0 8px 22px #146b6014; }
  .preset-panel .preset-title { margin:0 0 8px; font-size:11px; font-weight:700;
      color:var(--green-d); letter-spacing:.5px; }
  .preset-panel .preset-item { display:block; width:100%; text-align:left;
      margin:0 0 6px; padding:7px 10px; background:#fff; color:var(--ink);
      border:1px solid var(--border); border-radius:8px; cursor:pointer;
      font:inherit; transition:border-color .15s, background .15s, box-shadow .15s; }
  .preset-panel .preset-item:last-child { margin-bottom:0; }
  .preset-panel .preset-item:hover { border-color:var(--green); background:#eef7f3;
      box-shadow:0 2px 8px #146b6018; }
  .preset-panel .preset-item b { display:block; margin-bottom:2px;
      font-size:11px; color:var(--green-d); }
  .preset-panel .preset-item span { display:block; font-size:11px;
      line-height:1.6; color:var(--sub); }
  /* 输入区：展开/折叠按钮固定贴在输入框最右边缘、垂直居中 */
  .input-wrap { position:relative; }
  .preset-toggle { position:absolute; right:9px; top:50%; z-index:2;
      transform:translateY(-50%); display:inline-flex; align-items:center; gap:5px;
      padding:7px 10px; white-space:nowrap; font:inherit; font-size:12px; font-weight:600;
      color:var(--green-d); background:#fff; border:1px solid var(--border);
      border-radius:8px; cursor:pointer; box-shadow:0 2px 6px #146b6010;
      transition:background .15s, border-color .15s, box-shadow .15s, color .15s; }
  .preset-toggle:hover { background:#eaf4f0; border-color:var(--green);
      box-shadow:0 3px 10px #146b6024; }
  .composer.preset-open .preset-toggle { background:var(--green); color:#fff;
      border-color:var(--green); }
  .preset-toggle .arrow { font-size:14px; line-height:1;
      transition:transform .3s ease; }
  .composer { padding:12px 20px; border-top:1px solid var(--border); }
  .composer textarea { display:block; width:100%; resize:vertical; min-height:64px; max-height:150px;
      padding:10px 78px 10px 12px; border:1px solid #c7d6d4; border-radius:8px; font:inherit;
      font-size:13px; color:var(--ink); outline:none; }
  .composer textarea:focus { border-color:var(--green); box-shadow:0 0 0 3px #146b6018; }
  .composer .row { display:flex; align-items:center; gap:10px; margin-top:8px; }
  .composer button.send { margin-left:auto; background:var(--green); color:#fff; border:0;
      border-radius:7px; padding:9px 18px; font-size:13px; font-weight:600; cursor:pointer; }
  .composer button.send:disabled { background:#9db8b2; cursor:not-allowed; }
  .hint { font-size:11px; color:var(--sub); }
  details.trace { border-top:1px solid var(--border); background:#fafcfb; }
  details.trace summary { cursor:pointer; padding:11px 20px; font-size:12px;
      font-weight:600; color:var(--green-d); list-style:none; user-select:none; }
  details.trace summary::-webkit-details-marker { display:none; }
  details.trace summary::before { content:"▸"; display:inline-block; margin-right:7px;
      transition:transform .15s; }
  details.trace[open] summary::before { transform:rotate(90deg); }
  .trace-body { max-height:230px; overflow:auto; padding:0 20px 16px; }
  .trace-body pre { margin:0; font:11px/1.6 Consolas,"Courier New",monospace;
      white-space:pre-wrap; word-break:break-all; color:#40565a; }
  .trace-body .tag { display:inline-block; font-size:10px; padding:1px 6px; border-radius:4px;
      background:#e6f0ec; color:var(--green-d); margin-right:6px; }
  /* ---------- 历史会话侧栏（P1）：接口未上线时整块隐藏 ---------- */
  details.history-panel { border-top:1px solid var(--border); background:#fafcfb; }
  details.history-panel[hidden] { display:none; }
  details.history-panel summary { cursor:pointer; padding:11px 20px; font-size:12px;
      font-weight:600; color:var(--green-d); list-style:none; user-select:none; }
  details.history-panel summary::-webkit-details-marker { display:none; }
  details.history-panel summary::before { content:"▸"; display:inline-block; margin-right:7px;
      transition:transform .15s; }
  details.history-panel[open] summary::before { transform:rotate(90deg); }
  .history-list { max-height:230px; overflow:auto; padding:0 20px 14px; }
  .history-item { display:block; width:100%; text-align:left; cursor:pointer; margin-bottom:7px;
      padding:8px 10px; background:#fff; border:1px solid var(--border); border-radius:7px;
      font:inherit; transition:border-color .15s, background .15s; }
  .history-item:hover { border-color:var(--green); background:#f4faf7; }
  .history-item .hi-top { display:flex; justify-content:space-between; gap:8px; font-size:11px;
      color:var(--sub); }
  .history-item .hi-text { display:block; font-size:12px; color:var(--ink); margin:3px 0;
      line-height:1.5; }
  .history-item .hi-wait { font-size:11px; color:var(--green-d); }
  /* ---------- 右：双地图与指标对比舞台 ---------- */
  .stage { overflow-y:auto; padding:16px 22px 26px; min-height:0; }
  .playbar { display:flex; align-items:center; gap:8px; flex-wrap:wrap; background:#fff;
             border:1px solid var(--border); border-radius:8px; padding:10px 14px; margin-bottom:14px; }
  .playbar-label { font-size:12px; font-weight:700; color:var(--green); margin-right:4px; }
  .playbar button, .speed button { background:#fff; border:1px solid #c7d6d4; border-radius:5px;
             color:var(--ink); padding:5px 11px; cursor:pointer; font-size:12px; }
  .playbar button:hover, .speed button:hover { background:#edf5f2; }
  .speed { display:flex; align-items:center; gap:5px; margin-left:auto; }
  .speed > span { font-size:12px; color:var(--sub); margin-right:3px; }
  .speed button.active { background:var(--green); border-color:var(--green); color:#fff; }
  .maps { display:grid; grid-template-columns:1fr 1fr; gap:14px; position:relative; }
  .map-card { background:#fff; border:1px solid var(--border); border-radius:9px;
              overflow:hidden; box-shadow:0 6px 20px #203c3010; }
  /* 单图模式：右卡用绝对定位移出视口、但保留原宽度与 iframe 尺寸，
     避免 display:none 让内部 canvas 的 ResizeObserver 钉死尺寸（切回会空白）。 */
  body.single-map .maps { grid-template-columns:1fr; }
  body.single-map .map-card.side-static {
      position:absolute; left:-10000px; top:0;
      width:calc((100% - 14px) / 2); visibility:hidden; pointer-events:none; }
  /* 单图模式只有一张画布，不再区分左路/右路 */
  body.single-map .map-card:not(.side-static) h2 span { display:none; }
  .compare-toggle { display:inline-flex; align-items:center; gap:6px; font-size:12px;
      color:var(--ink); cursor:pointer; user-select:none; padding:4px 9px;
      border:1px solid #c7d6d4; border-radius:5px; background:#fff; }
  .compare-toggle:hover { background:#edf5f2; }
  .compare-toggle input { accent-color:var(--green); cursor:pointer; margin:0; }
  .map-card h2 { font-size:13px; margin:0; padding:9px 14px; border-bottom:1px solid var(--border);
                 display:flex; align-items:baseline; gap:8px; }
  .map-card h2 span { color:var(--sub); font-weight:400; font-size:11px; }
  /* 高度由 fitDemoMaps() 动态设置：双图 高 = 宽 × 3/4（横屏 3:4），
     单图高度再小 1/3（高 = 宽 × 1/2）；340px 仅作为脚本未执行时的回退值。 */
  .map-card iframe { width:100%; height:340px; border:0; display:block; background:#eef3ee; }
  .legend { display:flex; gap:18px; flex-wrap:wrap; margin:10px 2px 0; color:var(--sub); font-size:11px; }
  .legend span { display:flex; align-items:center; gap:6px; }
  .legend i { width:13px; height:8px; border-radius:2px; display:inline-block; }
  .legend i.car { background:#e0a15c; } .legend i.slow { background:#d9735f; }
  .legend i.signal { background:#54b383; border-radius:50%; width:8px; height:8px; }
  .legend i.wz { background:#e6a15a; border:1px dashed #c8641f; }
  .insight { margin-top:16px; background:#fff; border:1px solid var(--border);
      border-left:3px solid var(--gold); border-radius:8px; padding:12px 16px; }
  .insight h3 { margin:0 0 6px; font-size:13px; color:var(--gold); }
  .insight p { margin:0; font-size:13px; line-height:1.8; }
  .result { margin-top:16px; }
  .result h2 { font-size:15px; margin:0 0 8px; }
  table { border-collapse:collapse; width:100%; background:#fff; font-size:12px;
          border:1px solid var(--border); border-radius:8px; overflow:hidden; }
  th, td { padding:8px 10px; border-bottom:1px solid var(--border); text-align:right; }
  th:first-child, td:first-child { text-align:left; }
  th { background:#f1f5f3; color:var(--sub); font-weight:600; }
  td.delta-down { color:var(--green); } td.delta-up { color:var(--warn); }
  .cond { font-size:11px; color:var(--sub); margin:8px 0 0; }
  details.summary-box { margin-top:14px; border:1px solid var(--border);
      border-radius:8px; background:#fff; }
  details.summary-box[hidden] { display:none; }
  details.summary-box summary { cursor:pointer; padding:10px 14px; font-size:13px;
      color:var(--green-d); font-weight:600; list-style:none; user-select:none; }
  details.summary-box summary::-webkit-details-marker { display:none; }
  details.summary-box summary::before { content:"▸"; display:inline-block; margin-right:7px;
      transition:transform .15s; }
  details.summary-box[open] summary::before { transform:rotate(90deg); }
  .summary-body { padding:0 16px 16px; }
  .summary-body h4 { font-size:13px; margin:12px 0 4px; color:var(--ink); }
  .summary-body p { font-size:12px; line-height:1.7; margin:6px 0; color:var(--sub); }
  .summary-body table { margin:8px 0; }
  .summary-body th, .summary-body td { padding:6px 9px; }
  .summary-dl-row { margin-top:12px; display:flex; align-items:center; gap:10px; }
  .summary-dl { background:#fff; border:1px solid var(--green); color:var(--green-d);
      border-radius:5px; padding:6px 12px; font-size:12px; cursor:pointer; }
  .summary-dl:hover { background:#edf5f2; }
  .summary-hint { font-size:11px; color:var(--sub); }
  .status { font-size:12px; color:var(--green); margin-left:6px; }
  .status.busy { color:var(--warn); }
  .status.err { color:#b3372b; }
  /* 决策输出：工具调用轨迹 + 推演结论 */
  .msg.bot .bubble.decision { padding:0; overflow:hidden; background:#f1f6f4; }
  .decision .dhead { padding:9px 13px 8px; font-size:12px; color:var(--sub); }
  .decision .tools { background:#10262b; color:#d7e8e4; padding:11px 13px;
      font:11.5px/1.85 Consolas,"Courier New",monospace;
      white-space:pre-wrap; word-break:break-word; }
  .decision .tools .arrow { color:#6fd0b4; margin-right:5px; }
  .decision .tools .tname { color:#8fd8c2; }
  .decision .tools .sumo { color:#e8c079; }
  .decision .concl { display:flex; gap:8px; padding:10px 13px 12px;
      font-size:13px; line-height:1.7; background:#fff; border-top:1px solid #2b4548; }
  .decision .concl .ic { flex:none; color:var(--gold); font-size:12px; }
  .msg.bot .bubble.decision .concl b { color:var(--gold); font-weight:700; }
  /* 沙盘左侧对话：默认参数标注 + 参数表 + Skill 编排（复用 .decision 深色轨迹样式） */
  .sb-desc { font-size:12px; line-height:1.7; color:var(--ink); }
  .sb-note { margin:9px 0 4px; padding:8px 10px; background:#eef7f3;
      border-left:3px solid var(--green); border-radius:0 6px 6px 0;
      font-size:11.5px; line-height:1.65; color:var(--ink); }
  .sb-note b { color:var(--green-d); }
  .sb-param-title { margin:8px 0 4px; font-size:11px; font-weight:700;
      color:var(--green-d); letter-spacing:.4px; }
  .sb-params { width:100%; border-collapse:collapse; font-size:10.5px; line-height:1.45; }
  .sb-params td { padding:2px 6px; border-bottom:1px solid #e3ece8; vertical-align:top; }
  .sb-params td.k { width:34%; color:var(--sub); white-space:nowrap; }
  .sb-params td.v { color:var(--ink); }
  .sb-tag { display:inline-block; margin-left:6px; padding:1px 5px;
      border-radius:4px; font-size:9.5px; vertical-align:1px; white-space:nowrap; }
  .sb-tag.def { background:#eef1f0; color:#7b8b88; }
  .sb-tag.exp { background:#dff1e9; color:#146b60; font-weight:700; }
  .sb-foot { margin-top:8px; font-size:11px; line-height:1.6; color:var(--sub); }
  /* 实时仿真的事件参数说明：逐项标注「本次输入 / 系统默认 / 系统固定」 */
  .decision .evspec { padding:9px 13px 10px; background:#fff;
      border-top:1px solid #2b4548; }
  .decision .evspec .sb-params td { border-bottom:1px solid #e9efec; }
  .evhint { color:var(--sub); font-size:10px; margin-top:2px; line-height:1.5; }
  .evspec .sb-note { font-size:10.5px; margin-top:9px; }
  /* 常驻可折叠说明：默认收起，不占输入区面积 */
  details.event-help { border-top:1px solid var(--border); background:#fafcfb; }
  details.event-help summary { cursor:pointer; padding:9px 20px; font-size:12px;
      color:var(--green-d); font-weight:600; list-style:none; user-select:none; }
  details.event-help summary::-webkit-details-marker { display:none; }
  details.event-help summary::before { content:"▸"; display:inline-block; margin-right:7px;
      transition:transform .15s; }
  details.event-help[open] summary::before { transform:rotate(90deg); }
  .event-help .body { padding:0 20px 14px; font-size:11.5px; line-height:1.7; color:var(--ink); }
  .event-help .body b { color:var(--green-d); }
  .event-help .body .sb-params { margin:6px 0 8px; font-size:11px; }
  .bubble .decision { margin-top:9px; border:1px solid var(--border);
      border-radius:8px; overflow:hidden; }
  .bubble .decision .tools { line-height:1.6; padding:8px 11px; }
  .bubble .decision .dhead { padding:7px 11px 6px; }
  .bubble .decision .concl { padding:8px 11px 9px; }
  /* ---------- 轻量视图：事件与政策沙盘库 / 开源底座与拓展插件 ---------- */
  .view { display:none; padding:24px 30px 40px; min-height:calc(100vh - 63px); }
  /* 轻量视图改为不透明浮层盖在主工作台上：.layout 不再 display:none。
     关键：iframe 一旦被 display:none，内部 canvas 的 ResizeObserver 会把画布尺寸
     钉在旧值，切回实时仿真也不会自愈（地图只画左半、右侧空白，刷新才恢复）。
     保留 iframe 始终可见 + 固定尺寸，从根上避免尺寸错乱。 */
  body.sandbox-mode .view-sandbox, body.opensource-mode .view-opensource {
      display:block; position:fixed; inset:0; z-index:40; overflow-y:auto;
      padding-top:calc(var(--hdr-h, 63px) + 16px); background:var(--paper); }
  /* 多轮对比：由沙盘页右上角按钮打开，作为覆盖在沙盘之上的浮层 */
  body.series-open .view-series {
      display:block; position:fixed; inset:0; z-index:45; overflow-y:auto;
      padding:calc(var(--hdr-h, 63px) + 16px) 30px 40px; background:var(--paper); }
  .view-sandbox .view-head, .view-series .view-head { display:flex;
      justify-content:space-between; align-items:flex-start; gap:20px; }
  .series-open-btn, .series-close-btn { flex:0 0 auto; margin-top:2px;
      padding:8px 14px; border:1px solid var(--green); border-radius:6px;
      font-size:13px; cursor:pointer; white-space:nowrap; }
  .series-open-btn { background:var(--green); color:#fff; }
  .series-open-btn:hover { background:var(--green-d); }
  .series-close-btn { background:#fff; color:var(--green-d); }
  .series-close-btn:hover { background:#edf5f2; }
  /* 多轮实验分析：曲线 + 逐点表 + 结论 */
  .series-chart { background:#fff; border:1px solid var(--border); border-radius:10px;
      padding:12px 16px; max-width:900px; margin:0 auto 18px; box-shadow:0 4px 16px #203c300c; }
  .series-chart svg { display:block; width:100%; height:auto; }
  .series-table { width:100%; max-width:900px; margin:0 auto 16px; border-collapse:collapse;
      background:#fff; border:1px solid var(--border); border-radius:9px; overflow:hidden;
      font-size:12px; }
  .series-table th, .series-table td { padding:8px 12px; text-align:left;
      border-bottom:1px solid var(--border); white-space:nowrap; }
  .series-table th { background:#edf5f2; color:var(--green-d); font-weight:700; }
  .series-table tr:last-child td { border-bottom:0; }
  .view-series .series-note { max-width:900px; margin:8px auto 0; font-size:13px;
      line-height:1.75; color:var(--ink); }
  .view-series .series-note strong { color:var(--green-d); }
  .view-head { max-width:1180px; margin:0 auto 20px; }
  .view-head h2 { font-size:20px; margin:0 0 6px; }
  .view-head p { margin:0; color:var(--sub); font-size:13px; line-height:1.7; }
  .view-inner { max-width:1180px; margin:0 auto; }
  .view-note { max-width:1180px; margin:14px auto 0; font-size:11px; color:var(--sub); }
  .view-note b { color:var(--green-d); }
  /* 沙盘库卡片 */
  .sandbox-grid { display:grid; grid-template-columns:repeat(2,1fr); gap:16px;
      max-width:1180px; margin:0 auto; }
  .sandbox-card { background:#fff; border:1px solid var(--border); border-radius:10px;
      padding:18px 20px; display:flex; flex-direction:column; gap:10px;
      box-shadow:0 4px 16px #203c300c; transition:border-color .15s,transform .15s; }
  .sandbox-card:hover { border-color:var(--green); transform:translateY(-2px); }
  .sc-top { display:flex; align-items:flex-start; justify-content:space-between; gap:12px; }
  .sc-top h3 { font-size:16px; margin:0 0 4px; }
  .sc-top .sc-sub { font-size:12px; color:var(--sub); }
  .sc-badge { flex:none; font-size:11px; padding:4px 10px; border-radius:999px;
      background:#eaf4f0; color:var(--green-d); white-space:nowrap; }
  .sc-desc { margin:0; font-size:13px; color:var(--ink); line-height:1.75; }
  .sc-points { margin:0; padding:0; list-style:none; display:flex; flex-wrap:wrap; gap:6px; }
  .sc-points li { font-size:11px; color:var(--sub); background:#f5f8f6;
      border:1px solid var(--border); border-radius:5px; padding:3px 8px; }
  .sc-bottom { display:flex; align-items:center; gap:10px; margin-top:auto; padding-top:6px; }
  .sc-load { background:var(--green); color:#fff; border:0; border-radius:7px;
      padding:8px 16px; font-size:13px; font-weight:600; cursor:pointer; }
  .sc-load:hover { background:var(--green-d); }
  .sc-sides { font-size:11px; color:var(--sub); }
  /* 开源底座：分层架构 */
  .arch { display:grid; grid-template-columns:repeat(4,1fr); gap:12px; }
  .arch-layer { background:#fff; border:1px solid var(--border); border-radius:9px;
      padding:16px 15px; position:relative; box-shadow:0 4px 16px #203c3008; }
  .arch-layer:not(:last-child)::after { content:"›"; position:absolute; right:-13px;
      top:50%; transform:translateY(-50%); color:var(--green); font-size:22px; z-index:1; }
  .arch-step { font:700 11px/1 Consolas,monospace; color:var(--green); }
  .arch-layer h3 { font-size:14px; margin:8px 0 8px; }
  .arch-layer p { margin:0; font-size:12px; color:var(--sub); line-height:1.7; }
  .arch-tags { display:flex; flex-wrap:wrap; gap:5px; margin-top:12px; }
  .arch-tags span { font-size:10px; padding:2px 7px; border-radius:4px;
      background:#f1f5f3; color:var(--green-d); }
  .section-title { font-size:15px; margin:26px 0 12px; color:var(--ink);
      display:flex; align-items:center; gap:8px; }
  .section-title::before { content:""; width:3px; height:15px; background:var(--green);
      border-radius:2px; }
  /* V2 拓展方向 */
  .ext-grid { display:grid; grid-template-columns:repeat(3,1fr); gap:14px; }
  .ext-card { background:#fff; border:1px solid var(--border); border-radius:9px;
      padding:17px 18px; box-shadow:0 4px 16px #203c3008; }
  .ext-state { font-size:10px; color:var(--gold); font-weight:700; letter-spacing:.5px; }
  .ext-card h3 { font-size:14px; margin:8px 0 8px; }
  .ext-card p { margin:0; font-size:12px; color:var(--sub); line-height:1.75; }
  @media (max-width: 1000px) {
    header { padding:10px 14px; }
    .mode-tabs button { font-size:12px; padding:7px 9px; }
    .layout { grid-template-columns:1fr; height:auto; }
    .chat { border-right:0; border-bottom:1px solid var(--border); }
    .messages { max-height:280px; }
    .maps { grid-template-columns:1fr; }
    .sandbox-grid, .arch, .ext-grid { grid-template-columns:1fr; }
    .arch-layer:not(:last-child)::after { display:none; }
  }
</style>
</head>
<body>
<header>
  <span class="mark">SB</span>
  <div>
    <p class="eyebrow">TEAM SKYBOUND · 智绘交通工作台</p>
    <h1>智绘交通工作台</h1>
  </div>
  <div class="mode-tabs" role="group" aria-label="演示模式切换">
    <button id="tab-live" class="active" onclick="setMode('live')">实时仿真</button>
    <button id="tab-showcase" onclick="setMode('showcase')">历史 case 回放</button>
    <button id="tab-sandbox" onclick="setMode('sandbox')">事件与政策沙盘库</button>
    <button id="tab-opensource" onclick="setMode('opensource')">开源底座与拓展插件</button>
  </div>
</header>

<div class="layout">
  <!-- ============ 左 35%：AI 场景建模对话舱 ============ -->
  <section class="chat">
    <div class="chat-head">
      <h2><span class="dot"></span>AI 场景建模对话舱</h2>
    </div>
    <div class="case-list" id="caseList">
      <p class="list-title">选择历史 case</p>
      <div id="caseCards">正在加载历史 case…</div>
    </div>
    <div class="messages" id="messages">
      <div class="msg bot">
        <div class="who">场景助手</div>
        <div class="bubble">你好。告诉我实验条件即可，例如「南北 800、东西 500，跑 10 分钟，加一路公交，北进口 150~300 秒占道施工」。
我会用固定随机种子 42 分别跑 <b>感应控制</b> 与 <b>固定配时</b>，首页先看感应控制轨迹；想对比双策略时，勾选回放控制里的「对比固定配时」即可展开右图。</div>
      </div>
    </div>
    <div class="composer" id="composer">
      <!-- 预设面板：默认收起，隐藏在输入框上方；展开时向上滑出 -->
      <div class="preset-panel" id="presetPanel" role="region" aria-label="预设场景">
        <p class="preset-title">预设场景 · 点击追加到光标处（可连续选择）</p>
        <button type="button" class="preset-item" data-text="创建 2x2 路口，北进口 1600 南进口 600，东进口 1400 西进口 400，跑 600 秒，加公交，北第一个进口 100 到 400 秒占道施工，信号周期 60 秒"><b>2x2 网格 · 全参数</b><span>创建 2x2 路口，北进口 1600 南进口 600，东进口 1400 西进口 400，跑 600 秒，加公交，北第一个进口 100 到 400 秒占道施工，信号周期 60 秒</span></button>
        <button type="button" class="preset-item" data-text="2x2 网格路网，路口间距 250 米，信号周期 60 秒"><b>2x2 网格 · 间距与周期</b><span>2x2 网格路网，路口间距 250 米，信号周期 60 秒</span></button>
        <button type="button" class="preset-item" data-text="南北 600 东西 400，跑 600 秒，加公交"><b>基础双策略</b><span>南北 600 东西 400，跑 600 秒，加公交</span></button>
        <button type="button" class="preset-item" data-text="北进口 150~350 秒占道施工，南北 800 东西 600"><b>北进口施工</b><span>北进口 150~350 秒占道施工，南北 800 东西 600</span></button>
        <button type="button" class="preset-item" data-text="东西 900 南北 500，东进口围挡施工，加默认公交"><b>东进口围挡</b><span>东西 900 南北 500，东进口围挡施工，加默认公交</span></button>
        <button type="button" class="preset-item" data-text="只对比固定配时与感应控制，600 秒"><b>纯策略对比</b><span>只对比固定配时与感应控制，600 秒</span></button>
      </div>
      <div class="input-wrap">
        <textarea id="prompt" placeholder="描述你想要仿真的场景…">南北 600 东西 400，跑 600 秒，加公交，北进口 200 到 400 秒占道施工</textarea>
        <button type="button" class="preset-toggle" id="presetToggle"
                aria-controls="presetPanel" aria-expanded="false" title="展开预设面板">
          <span id="presetToggleLabel">预设</span><span class="arrow" id="presetArrow">↑</span>
        </button>
      </div>
      <div class="row">
        <span class="hint">跟驰 / 换道 / 公交发车 / 信号均用 SUMO 默认规则模型 · 支持 2x2 / 3x3 / 4x4 网格</span>
        <button class="send" id="send">生成仿真</button>
      </div>
    </div>
    <!-- 历史会话（P1）：GET /api/history 未上线时整块隐藏，不挡主流程 -->
    <details class="history-panel" id="historyPanel" hidden>
      <summary>历史会话 · 点击回放任意一轮</summary>
      <div class="history-list" id="historyList"></div>
    </details>
    <details class="event-help" id="eventHelp">
      <summary>施工 / 交通事件参数说明</summary>
      <div class="body">
        <p>实时仿真用自然语言描述实验条件，模型只解析参数，SUMO 配置由后端受控生成。
        <b>未指定的项一律取系统默认</b>，每次生成结果里也会逐项标注来源。</p>
        <table class="sb-params">
          <tr><td class="k">事件类型</td><td class="v"><b>可指定</b>：占道施工 / 缓行拥堵 / 无事件（默认无事件）</td></tr>
          <tr><td class="k">事件位置</td><td class="v"><b>可指定</b>：北 / 南 / 东 / 西进口；网格路网可用「北第一个进口」等语义位置（默认北进口 N2C）</td></tr>
          <tr><td class="k">事件时段</td><td class="v"><b>可指定</b>：起止秒，如「150~350 秒占道施工」；超出仿真时长会被裁剪（默认 200~400 s）</td></tr>
          <tr><td class="k">关闭 / 限速</td><td class="v"><b>不可指定</b>：实时链路固定用 SUMO variableSpeedSign <b>分时段限速</b>，作用于该进口全部车道，不物理封闭车道</td></tr>
          <tr><td class="k">限速值</td><td class="v"><b>不可指定</b>：占道施工 0.5 / 2.0 m/s，缓行拥堵 3.0 / 4.0 m/s（系统内置）</td></tr>
        </table>
        <p>真正的「<b>关闭 1 条车道、保留 1 条通行</b>」只存在于沙盘库
        <b>「北进口占道施工冲击」</b>预置场景：其 net.xml 把 <code>top0A0_0</code>
        整条车道限速 0.1 m/s（静态几何、全程生效），同向 <code>top0A0_1</code> 保持通行；
        橙色区域按该车道真实 shape 绘制，覆盖整条车道、不误盖通行车道。</p>
      </div>
    </details>
    <details class="trace" id="trace">
      <summary>Agent 调用参数与 SUMO 执行日志</summary>
      <div class="trace-body"><pre id="traceBody">尚未执行仿真。</pre></div>
    </details>
  </section>

  <!-- ============ 右 65%：双地图与指标对比舞台 ============ -->
  <section class="stage">
    <div class="playbar">
      <span class="playbar-label">回放控制</span>
      <label class="compare-toggle" id="compareToggleLbl" title="默认只看感应控制；勾上后并列显示固定配时做双策略对比">
        <input type="checkbox" id="compareToggle" onchange="toggleCompare(this.checked)"><span id="compareToggleText">对比固定配时</span></label>
      <button onclick="ctl('action=pause')">暂停</button>
      <button onclick="ctl('action=resume')">继续</button>
      <button onclick="ctl('action=seek&amp;t=0')">从头播放</button>
      <div class="speed">
        <span>播放速度</span>
        <button data-speed="0.5" onclick="setSpeed(0.5)">0.5×</button>
        <button data-speed="1" class="active" onclick="setSpeed(1)">1×</button>
        <button data-speed="2" onclick="setSpeed(2)">2×</button>
        <button data-speed="4" onclick="setSpeed(4)">4×</button>
      </div>
      <span class="status" id="status">内置实验回放 · 等待新仿真</span>
    </div>

    <div class="maps">
      <article class="map-card"><h2><b id="leftTitle">感应控制</b> <span id="leftTitleCode">actuated · 左路</span></h2>
        <iframe id="leftFrame" src="/map/index.html?api=/left&amp;view=map&amp;v=20261214a"></iframe></article>
      <article class="map-card side-static"><h2><b id="rightTitle">固定配时</b> <span id="rightTitleCode">static · 右路</span></h2>
        <iframe id="rightFrame" src="/map/index.html?api=/right&amp;view=map&amp;v=20261214a"></iframe></article>
    </div>
    <div class="legend">
      <span><i class="car"></i>车辆</span>
      <span><i class="slow"></i>缓行 / 排队</span>
      <span><i class="signal" id="signalLegendIcon"></i><span id="signalLegendText">信号灯</span></span>
      <span><i class="wz"></i>🚧 施工影响车道（按真实车道几何 / 事件时段内显示）</span>
    </div>

    <div class="insight">
      <h3>点评</h3>
      <p id="diagnosis">生成仿真后，这里会根据两次真实 SUMO 运行的指标给出约 100 字诊断。</p>
    </div>

    <section class="result">
      <h2>实验结果对比</h2>
      <div id="compare">正在加载内置对比数据…</div>
      <p class="cond" id="cond"></p>
      <details class="summary-box" id="summaryBox" hidden>
        <summary>实验小结</summary>
        <div class="summary-body">
          <div id="summaryMd"></div>
          <div class="summary-dl-row">
            <button class="summary-dl" id="summaryDl" onclick="downloadSummary()">下载 Markdown</button>
            <span class="summary-hint" id="summaryHint"></span>
          </div>
        </div>
      </details>
    </section>
  </section>
</div>

<!-- ============ 视图一：事件与政策沙盘库（单页切换，不跳网址） ============ -->
<section class="view view-sandbox">
  <div class="view-head">
    <div>
      <h2>事件与政策沙盘库</h2>
    </div>
    <button id="btnSeries" class="series-open-btn" onclick="openSeries()">多轮实验对比</button>
  </div>
  <div class="sandbox-grid" id="sandboxGrid">正在加载沙盘场景…</div>
  <p class="view-note">说明：<b>早高峰</b>与<b>占道施工</b>为同一路网的感应/固定配时双策略对比；<b>新开支路</b>为现状与新路网结构对比（四角路口为无信号让行控制，不设信号灯，非信号策略对比）；<b>UAV 巡检</b>复用施工场景并自动打开俯视感知框作功能示意。</p>
</section>

<!-- ============ 视图二：开源底座与拓展插件（单页切换，不跳网址） ============ -->
<section class="view view-opensource">
  <div class="view-head">
    <h2>开源底座与拓展插件</h2>
    <p>本平台以开源 SUMO 为仿真内核，向上分层封装为可复现、可对比、可交互的可视化底座；各层解耦，便于后续以插件方式拓展。</p>
  </div>
  <div class="view-inner">
    <h3 class="section-title">分层架构</h3>
    <div class="arch" id="archLayers">正在加载架构数据…</div>
    <h3 class="section-title">V2 拓展方向</h3>
    <div class="ext-grid" id="extGrid">正在加载拓展方向…</div>
  </div>
</section>

<!-- ============ 多轮实验对比：由沙盘页按钮弹出的浮层 ============ -->
<section class="view view-series" id="viewSeries">
  <div class="view-head">
    <div>
      <h2>多轮流量实验分析</h2>
      <p>固定场景 single_tls、seed 42、600 s，仅在 300 / 600 / 900 veh/h 三个需求梯度下重复仿真；曲线与指标全部来自真实 SUMO 输出快照，非示意数据。</p>
    </div>
    <button class="series-close-btn" onclick="closeSeries()">返回沙盘库 ×</button>
  </div>
  <div class="view-inner">
<!-- __SERIES_HTML__ -->
  </div>
</section>

<script>
const SHARECODE = new URLSearchParams(location.search).get("sharecode") || "";
function withSC(u) {
  if (!SHARECODE) return u;
  return u + (u.includes("?") ? "&" : "?") + "sharecode=" + encodeURIComponent(SHARECODE);
}
// iframe src 在服务端拿不到 sharecode（网关会剥离），浏览器侧补上
["leftFrame", "rightFrame"].forEach(id => {
  const f = document.getElementById(id);
  if (SHARECODE && f && f.src.indexOf("sharecode=") < 0) f.src = withSC(f.src);
});

// ---------- 演示地图：横屏 3:4 + 尺寸恒定 ----------
// 双图绘图区高度 = 宽 × 3/4（横屏 3:4）；单图高度再小 1/3，
// 即 3/4 × 2/3 = 1/2（高 = 宽 × 0.5）。
// iframe 内 demo 模式为 flex 列：canvas-wrap(flex:1) + playback-bar(固定高)。
function syncHeaderHeight() {
  const h = document.querySelector("header");
  if (h) document.documentElement.style.setProperty(
      "--hdr-h", h.getBoundingClientRect().height + "px");
}
function fitDemoMaps(force) {
  const single = document.body.classList.contains("single-map");
  document.querySelectorAll(".maps .map-card").forEach(function(card) {
    const f = card.querySelector("iframe");
    if (!f) return;
    card.style.width = "";
    const hidden = card.classList.contains("side-static");
    const hf = (single && !hidden) ? 0.5 : 0.75;  // 单图高度再小 1/3
    const w = Math.round(f.getBoundingClientRect().width);
    const key = w + "|" + hf;
    if (!w || (!force && f.dataset.sqKey === key)) return;  // 宽度/画幅未变不重设，避免 RO 回环
    let bar = 67;   // 播放条默认高度（iframe 尚未加载时的回退值）
    try {
      const d = f.contentDocument;
      const el = d && d.querySelector(".playback-bar");
      if (el) bar = Math.round(el.getBoundingClientRect().height) || bar;
    } catch (e) { /* 跨域或未就绪：用默认值 */ }
    const target = (Math.round(w * hf) + bar) + "px";
    f.dataset.sqKey = key;
    f.dataset.sqW = String(w);
    // 幂等：目标高度与当前一致时不写入，避免无谓的高度变化触发 iframe 内
    // ResizeObserver 回环（前端 canvas 尺寸由 RO 驱动，反复改高会闪动）
    if (f.style.height !== target) f.style.height = target;
    // 关键修复：地图前端把量到的尺寸写进 canvas.style.width/height，而它的
    // ResizeObserver 观察的正是 canvas 自己——容器变宽后，这个内联尺寸会把
    // canvas 钉死在旧宽度，RO 永远读不到新值（表现为路网只占卡片左上角一块、
    // 右侧和下方留白）。清掉内联尺寸让 CSS 的 width/height:100% 生效，
    // iframe 内的 RO 随即量到容器新尺寸并重建画布。
    try {
      const d = f.contentDocument;
      const c = d && d.querySelector("canvas.traffic-canvas");
      if (c && (c.style.width || c.style.height)) {
        c.style.width = ""; c.style.height = "";
      }
    } catch (e) { /* 尚未加载或跨域：忽略 */ }
  });
}
function initMapSizing() {
  syncHeaderHeight();
  fitDemoMaps(true);
  if (typeof ResizeObserver !== "undefined") {
    const ro = new ResizeObserver(function() { fitDemoMaps(); });
    document.querySelectorAll(".maps .map-card").forEach(function(c) { ro.observe(c); });
    // 容器本身宽度变化（单图/双图切换、预览面板缩放）也要重算画布高度，
    // 否则 iframe 会被钉在旧高度，地图只画半块。
    const mapsEl = document.querySelector(".maps");
    if (mapsEl) new ResizeObserver(function() {
      requestAnimationFrame(() => fitDemoMaps(true));
    }).observe(mapsEl);
  }
  window.addEventListener("resize", function() { syncHeaderHeight(); fitDemoMaps(); });
  // iframe 加载完成后可读取真实 playback-bar 高度，再校准一次
  ["leftFrame", "rightFrame"].forEach(function(id) {
    const f = document.getElementById(id);
    if (f) f.addEventListener("load", function() { fitDemoMaps(true); });
  });
}
initMapSizing();

function frames() {
  return [document.getElementById("leftFrame"), document.getElementById("rightFrame")];
}
function postToMaps(payload) {
  frames().forEach(f => {
    if (f && f.contentWindow) {
      f.contentWindow.postMessage(Object.assign({source:"skybound-host"}, payload), "*");
    }
  });
}
// 双地图视野同步：任一地图滚轮缩放/拖拽后，把视口广播给两张地图。
// 收到 applyViewport 的地图只应用、不再广播，因此不会形成消息回环。
window.addEventListener("message", e => {
  const d = e.data;
  if (!d || d.source !== "skybound-host" || d.action !== "viewport") return;
  postToMaps({ action: "applyViewport", zoom: d.zoom, panX: d.panX, panY: d.panY });
});
function ctl(qs) {
  const p = new URLSearchParams(qs);
  const payload = { action: p.get("action") || "" };
  if (p.has("value")) payload.value = Number(p.get("value"));
  if (p.has("t")) payload.t = Number(p.get("t"));
  postToMaps(payload);
}
function setSpeed(v) {
  ctl("action=speed&value=" + v);
  document.querySelectorAll(".speed button").forEach(b =>
    b.classList.toggle("active", b.dataset.speed === String(v)));
}

// ---------- 指标对比表 ----------
const COLS = [
  ["strategy", "策略"], ["mean_speed_ms", "平均速度 m/s"],
  ["avg_waiting_time_s", "平均等待 s"], ["avg_travel_time_s", "平均行程 s"],
  ["avg_time_loss_s", "时间损失 s"], ["vehicles_completed", "完成车辆"],
  ["avg_queue_veh", "平均排队 辆"], ["max_queue_veh", "最大排队 辆"],
];
function fmt(k, v) {
  if (v === null || v === undefined) return "—";
  if (k === "strategy") return v === "actuated" ? "感应控制" : (v === "static" ? "固定配时" : v);
  return k === "vehicles_completed" ? v : Number(v).toFixed(2);
}
function renderCompare(doc) {
  const rows = (doc && doc.rows) || [];
  if (!rows.length) { document.getElementById("compare").textContent = "暂无对比数据"; return; }
  let h = "<table><thead><tr>" + COLS.map(c => "<th>" + c[1] + "</th>").join("") + "</tr></thead><tbody>";
  rows.forEach(r => {
    h += "<tr>" + COLS.map(c => "<td>" + fmt(c[0], r[c[0]]) + "</td>").join("") + "</tr>";
  });
  h += "</tbody></table>";
  const d = rows[1] && rows[1].delta_vs_actuated;
  if (d) {
    h += "<p class='cond'>相对感应控制：平均速度 " +
      (d.mean_speed_ms_pct > 0 ? "+" : "") + d.mean_speed_ms_pct + "%，平均等待 " +
      (d.avg_waiting_time_s_pct > 0 ? "+" : "") + d.avg_waiting_time_s_pct + "%，平均行程 " +
      (d.avg_travel_time_s_pct > 0 ? "+" : "") + d.avg_travel_time_s_pct + "%。</p>";
  }
  document.getElementById("compare").innerHTML = h;
  const p = doc.params || {};
  document.getElementById("cond").textContent =
    "同一路网 · 同一车流 · seed 42 · 仅信号策略不同 ｜ 南北 " + (p.ns_vph ?? "—") +
    " veh/h，东西 " + (p.ew_vph ?? "—") + " veh/h，时长 " + (p.duration_s ?? "—") +
    " s，默认公交 " + (p.include_bus ? "开" : "关") +
    (p.event_type === "workzone" ? "，🚧 " + p.event_edge + " " + p.event_start_s + "~" + p.event_end_s + " s 占道施工" : "，无施工事件");
}
fetch(withSC("/data/compare.json"), {cache:"no-store"}).then(r => r.json()).then(renderCompare).catch(() => {
  document.getElementById("compare").textContent = "内置对比数据加载失败（不影响新仿真）";
});

// ---------- 对话与日志 ----------
function addMsg(who, html) {
  const box = document.getElementById("messages");
  const d = document.createElement("div");
  d.className = "msg " + who;
  d.innerHTML = "<div class='who'>" + (who === "user" ? "我" : "场景助手") + "</div>" +
                "<div class='bubble'>" + html + "</div>";
  box.appendChild(d);
  box.scrollTop = box.scrollHeight;
  return d;   // 过程可见：拿到这条"生成中"气泡，便于原地滚动更新步骤
}
function esc(s) { return String(s).replace(/[&<>]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;"}[c])); }

// ---------- 实验小结：/api/summary/<case_id> 现场生成 Markdown，可下载 ----------
let SUMMARY_MD = "";
let SUMMARY_CASE = "";

// 极简 Markdown 预览：只处理标题 / 表格 / 粗体，不引外部库。
function renderMarkdownLite(md) {
  const lines = String(md || "").split(/\r?\n/);
  const out = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (/^\s*\|/.test(line)) {
      const rows = [];
      while (i < lines.length && /^\s*\|/.test(lines[i])) {
        const cells = lines[i].trim().replace(/^\||\|$/g, "").split("|").map(s => s.trim());
        if (!cells.every(c => /^:?-{2,}:?$/.test(c))) rows.push(cells);
        i++;
      }
      if (rows.length) {
        out.push("<table><thead><tr>" +
          rows[0].map(c => "<th>" + esc(c) + "</th>").join("") +
          "</tr></thead><tbody>" +
          rows.slice(1).map(r => "<tr>" +
            r.map(c => "<td>" + esc(c) + "</td>").join("") + "</tr>").join("") +
          "</tbody></table>");
      }
      continue;
    }
    const h = /^(#{1,4})\s+(.*)$/.exec(line);
    if (h) { out.push("<h4>" + esc(h[2]) + "</h4>"); i++; continue; }
    if (!line.trim()) { i++; continue; }
    const para = [line.trim()];
    i++;
    while (i < lines.length && lines[i].trim() && !/^\s*\|/.test(lines[i]) && !/^#{1,4}\s/.test(lines[i])) {
      para.push(lines[i].trim()); i++;
    }
    out.push("<p>" + esc(para.join(" ")).replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>") + "</p>");
  }
  return out.join("");
}

async function loadSummary(caseId) {
  const box = document.getElementById("summaryBox");
  SUMMARY_MD = "";
  SUMMARY_CASE = caseId || "";
  box.hidden = true;
  if (!caseId) return;
  try {
    const res = await fetch(withSC("/api/summary/" + encodeURIComponent(caseId)), {cache:"no-store"});
    const d = await res.json();
    if (!res.ok || !d.ok || !d.md) return;
    SUMMARY_MD = d.md;
    document.getElementById("summaryMd").innerHTML = renderMarkdownLite(d.md);
    document.getElementById("summaryHint").textContent = "由本轮真实指标生成 · " + caseId;
    box.hidden = false;
  } catch (e) { /* 小结是附加功能，失败静默，不挡主流程 */ }
}

function downloadSummary() {
  if (!SUMMARY_MD) return;
  const blob = new Blob([SUMMARY_MD], {type:"text/markdown;charset=utf-8"});
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = "实验小结_" + (SUMMARY_CASE || "latest") + ".md";
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

// ---------- 连续对话：上下文 / 改动回显 / 建议 chips ----------
// LAST 仅在 kind=run 成功后更新；kind=answer 不碰它，追问不会冲掉上一轮参数。
let LAST = null;            // {params, case_id}
let LAST_SUGGESTIONS = [];  // 当前结果气泡的建议，chip 点击时按索引取 patch
const FIELD_CN = {
  ns_vph: ["南北流量", " veh/h"], ew_vph: ["东西流量", " veh/h"],
  duration_s: ["时长", " 秒"], cycle_s: ["周期", " 秒"],
  green_split: ["绿信比", ""], include_bus: ["公交", ""],
  event_type: ["事件类型", ""], event_edge: ["施工进口", ""],
  event_position: ["施工位置", ""], event_start_s: ["施工开始", " s"],
  event_end_s: ["施工结束", " s"],
  // 后端逐进口流量是方向合计的派生字段；映射上以免回显露出英文键。
  flow_north: ["北进口流量", " veh/h"], flow_south: ["南进口流量", " veh/h"],
  flow_east: ["东进口流量", " veh/h"], flow_west: ["西进口流量", " veh/h"],
};
const DEFAULT_NOTE = "未提及项按默认值：南北 600 · 东西 600 · 600 秒";
function fmtField(k, v) {
  if (v === null || v === undefined) return "—";
  if (k === "include_bus") return v ? "开" : "关";
  if (k === "green_split") return Number(v).toFixed(2);
  return String(v);
}
function renderChangeNote(data, wasFirst) {
  if (wasFirst) return '<div class="change-note">' + DEFAULT_NOTE + "</div>";
  // 老后端还没有 changed_fields 时保持原样，零回归
  const changed = Array.isArray(data.changed_fields) ? data.changed_fields : null;
  if (!changed) return "";
  if (!changed.length) return '<div class="change-note">沿用上一轮全部参数</div>';
  const prev = (LAST && LAST.params) || {};
  const cur = data.params || {};
  const parts = changed.map(k => {
    const meta = FIELD_CN[k] || [k.indexOf("event_") === 0 ? "施工事件" : k, ""];
    return meta[0] + " " + fmtField(k, prev[k]) + "→" + fmtField(k, cur[k]) + meta[1];
  });
  return '<div class="change-note">本轮修改：' + esc(parts.join("；")) + "</div>";
}
function renderSuggestions(data) {
  const list = Array.isArray(data.suggestions) ? data.suggestions : [];
  LAST_SUGGESTIONS = list;
  if (!list.length) return "";
  return '<div class="sugg-chips">' + list.map((s, i) =>
    '<button type="button" class="sugg-chip" data-si="' + i + '" title="' +
    esc(s.text || s.label || "") + '">' + esc(s.label || s.text || "") + "</button>"
  ).join("") + "</div>";
}
function fmtArg(v) {
  if (typeof v === "string") return '"' + v + '"';
  if (Array.isArray(v)) return "[" + v.map(fmtArg).join(",") + "]";
  return String(v);
}
function renderEventSpec(spec) {
  if (!spec || !spec.rows || !spec.rows.length) return "";
  let h = '<div class="evspec"><div class="sb-param-title">本次事件参数 · 逐项标注来源</div>';
  h += '<table class="sb-params">';
  spec.rows.forEach(function(r) {
    var tag = r.source === "input" ? '<span class="sb-tag exp">本次输入</span>' :
              r.source === "default" ? '<span class="sb-tag def">系统默认</span>' :
              '<span class="sb-tag def">系统固定</span>';
    h += '<tr><td class="k">' + esc(r.label) + '</td><td class="v">' +
         esc(r.value) + tag +
         (r.hint ? '<div class="evhint">' + esc(r.hint) + '</div>' : '') +
         '</td></tr>';
  });
  h += '</table>';
  if (spec.note) h += '<div class="sb-note">' + esc(spec.note) + '</div>';
  h += '</div>';
  return h;
}
function renderDecision(data, extra) {
  // extra: {note, suggestions}。字符串形式按旧 headText 兼容。
  const meta = (extra && typeof extra === "object") ? extra : {};
  const headText = typeof extra === "string" ? extra : "";
  let tools = "";
  (data.tool_calls || []).forEach(c => {
    if (c.tool === "sumo") {
      tools += '<div class="sumo"><span class="arrow">▶</span>' + esc(c.line || "") + "</div>";
      return;
    }
    const kv = Object.entries(c.args || {})
      .map(([k, v]) => esc(k) + "=" + esc(fmtArg(v))).join(", ");
    tools += '<div><span class="arrow">▶</span><span class="tname">Tool: ' +
             esc(c.tool) + "</span>(" + kv + ")</div>";
  });
  const d = data.decision || {};
  const raw = d.headline || data.diagnosis || "";
  const hl = esc(raw).replace(
    /(\d+(?:\.\d+)?\s*(?:%|辆|秒|m\/s|veh\/h))/g, "<b>$1</b>");
  const head = headText || "已解析场景与事件参数，调用本地 SUMO 规则模型执行同种子双策略仿真";
  return (meta.note || "") +
         '<div class="dhead">' + esc(head) + '</div>' +
         (tools ? '<div class="tools">' + tools + "</div>" : "") +
         renderEventSpec(data.event_spec) +
         '<div class="concl"><span class="ic">◆</span><div>AI 推演结论：' + hl + "</div></div>" +
         (meta.suggestions || "");
}
function renderLog(res) {
  let out = "【Agent 调用参数】\n" + JSON.stringify(res.params, null, 2) + "\n\n【SUMO 执行日志】\n";
  (res.agent_log || []).forEach(e => {
    const tag = e.phase ? (e.phase + " / " + (e.name || e.stage))
      : (e.stage === "skill" ? ("skill:" + (e.name || "")) : (e.stage || "log"));
    const brief = {};
    Object.keys(e).forEach(k => {
      if (["stage","name","params","outputs","note","command","returncode","elapsed_s",
           "fcd_frames","strategy","mode","error","model","raw_output","text","seed","log_tail"].includes(k)) {
        brief[k] = e[k];
      }
    });
    out += "▸ [" + tag + "] " + JSON.stringify(brief, null, 2) + "\n";
  });
  out += "\n千问仅输出参数 JSON 与点评文本；全部 .rou.xml / .add.xml / .sumocfg 由 Python 后端按白名单生成。\n" +
         "跟驰、换道、公交发车、信号控制均为 SUMO 内置默认 rule-based 模型。";
  document.getElementById("traceBody").textContent = out;
}
function setStatus(text, cls) {
  const el = document.getElementById("status");
  el.textContent = text; el.className = "status" + (cls ? " " + cls : "");
}

// ---------- 双地图标题 / 信号图例：跟随当前回放的真实对比口径 ----------
// 默认（实时仿真、历史 case、新仿真）恒为「感应控制 / 固定配时」；
// 沙盘卡按各自 sides[].label / side 切换，例如新开支路政策卡为
// 「现状路网 / 新开支路」，避免把结构对比误标成信号策略对比。
function setMapTitles(leftMain, leftCode, rightMain, rightCode) {
  const put = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
  put("leftTitle", leftMain);
  put("leftTitleCode", leftCode + " · 左路");
  put("rightTitle", rightMain);
  put("rightTitleCode", rightCode + " · 右路");
}
function resetMapTitles() {
  setMapTitles("感应控制", "actuated", "固定配时", "static");
}
// policy 场景是无信号让行(priority)路口，回放包没有 tlLogic；
// 图例据此说明「本场景不设信号灯」，避免评委误以为信号配时未生效。
function setSignalLegend(hasSignal) {
  const t = document.getElementById("signalLegendText");
  const i = document.getElementById("signalLegendIcon");
  if (t) t.textContent = hasSignal ? "信号灯" : "本场景无信号控制 · 让行路口";
  if (i) i.style.background = hasSignal ? "" : "#9fb0ac";
}

// ---------- 可折叠预设面板（原生 HTML + JS，零依赖） ----------
const composerEl = document.getElementById("composer");
const presetToggle = document.getElementById("presetToggle");
const presetToggleLabel = document.getElementById("presetToggleLabel");
const presetArrow = document.getElementById("presetArrow");
const promptEl = document.getElementById("prompt");

function setPresetOpen(open) {
  composerEl.classList.toggle("preset-open", open);
  presetToggle.setAttribute("aria-expanded", String(open));
  presetToggleLabel.textContent = open ? "收起" : "预设";
  presetArrow.textContent = open ? "↓" : "↑";   // 折叠态↑展开 / 展开态↓折叠
  presetToggle.title = open ? "折叠预设面板" : "展开预设面板";
}
presetToggle.addEventListener("click", () => {
  setPresetOpen(!composerEl.classList.contains("preset-open"));
});

// 点击预设：把文本追加到光标处（不整体替换）；面板保持展开以便连续选择；
// 输入框自动聚焦，光标定位到追加内容之后（即新的文本末尾附近）。
document.querySelectorAll(".preset-item").forEach(b => {
  b.addEventListener("click", () => {
    const snippet = (b.dataset.text || b.textContent).trim();
    const start = promptEl.selectionStart ?? promptEl.value.length;
    const end = promptEl.selectionEnd ?? start;
    const before = promptEl.value.slice(0, start);
    const after = promptEl.value.slice(end);
    // 光标前已有非空内容时补一个中文逗号，避免两条需求粘成一句
    const sep = before && !/[\s，,、；;]$/.test(before) ? "，" : "";
    const insert = sep + snippet;
    promptEl.value = before + insert + after;
    const caret = (before + insert).length;
    promptEl.focus();
    promptEl.setSelectionRange(caret, caret);
  });
});

// ---------- 历史 case 展示模式（只读已存产物，全程不调用 /api/chat_simulate） ----------
let SHOWCASE_CASES = [];
let currentCaseId = null;

function openSeries() {
  document.body.classList.add("series-open");
  const box = document.getElementById("viewSeries");
  if (box) box.scrollTop = 0;
  setStatus("多轮流量实验 · 真实 SUMO 快照回放", "");
}
function closeSeries() {
  document.body.classList.remove("series-open");
}
document.addEventListener("keydown", e => {
  if (e.key === "Escape" && document.body.classList.contains("series-open")) closeSeries();
});

// ---------- 双地图对比开关：默认单图只看感应控制 ----------
// 右卡只是移出视口、尺寸不变，iframe 画布不会因宽度归零被钉死。
let COMPARE_ON = false;
let COMPARE_HINT = "对比固定配时";   // 勾选文案随当前回放口径切换（政策卡等非信号对比场景）
const COMPARE_HINT_DEFAULT = "对比固定配时";
function setCompareToggleLabel(text, title) {
  COMPARE_HINT = text || COMPARE_HINT_DEFAULT;
  const span = document.getElementById("compareToggleText");
  if (span) span.textContent = COMPARE_HINT;
  const lbl = document.getElementById("compareToggleLbl");
  if (lbl) lbl.title = title || ("勾上后并列显示：" + COMPARE_HINT);
}
function resetCompareToggleLabel() {
  setCompareToggleLabel(COMPARE_HINT_DEFAULT,
    "默认只看感应控制；勾上后并列显示固定配时做双策略对比");
}
function toggleCompare(on) {
  COMPARE_ON = Boolean(on);
  document.body.classList.toggle("single-map", !COMPARE_ON);
  const cb = document.getElementById("compareToggle");
  if (cb) cb.checked = COMPARE_ON;
  // 布局类切换后必须等浏览器完成重排再量宽度：同一帧内 getBoundingClientRect
  // 仍是旧宽度，会把画布高度算小（表现为地图只占卡片左上角一块、下方大片空白）。
  syncHeaderHeight();
  requestAnimationFrame(() => requestAnimationFrame(() => fitDemoMaps(true)));
  if (COMPARE_ON) setStatus("对比模式", "");
  else setStatus("单图模式", "");
}

// ---------- 历史会话（P1）：后端 /api/history 未上线时静默隐藏 ----------
// 老 case（改造前只有 compare.json、没有 view.json）缺输入原文与 AI 结论，
// 这里用保存下来的真实参数/指标现场拼出可读文案，避免列表出现空行、气泡显示编号、结论留白。
function historyBrief(r) {
  const ns = r.ns_vph ?? "—", ew = r.ew_vph ?? "—", dur = r.duration_s ?? "—";
  const ev = r.event_type && r.event_type !== "none" ? " · " + r.event_type : "";
  const tpl = r.template === "cross_1x1" ? "单路口" : (r.template || "网格路网");
  return tpl + " · 南北 " + ns + " / 东西 " + ew + " veh/h · " + dur + " 秒" + ev;
}
function historyFallbackDiag(rows) {
  const by = {};
  (rows || []).forEach(r => { if (r && r.strategy) by[r.strategy] = r; });
  const a = by.actuated || {}, s = by.static || {};
  const aw = a.avg_waiting_time_s, sw = s.avg_waiting_time_s;
  const as = a.mean_speed_ms, ss = s.mean_speed_ms;
  if (aw == null || sw == null) return "";
  const better = aw <= sw ? "感应控制" : "固定配时";
  let out = "历史回放：同一车流、固定随机种子下，" + better + "平均等待更低（" +
            aw + " s 对 " + sw + " s）";
  if (as != null && ss != null) out += "，平均速度 " + as + " m/s 对 " + ss + " m/s";
  out += "。该轮为改造前保存的老 case，未记录输入原文与文字结论，指标取自当时真实 SUMO 双跑，本次未重跑。";
  return out;
}
let HISTORY_ROWS = [];
function renderHistoryList() {
  const box = document.getElementById("historyList");
  if (!box) return;
  if (!HISTORY_ROWS.length) { box.innerHTML = '<div class="hi-wait">暂无历史会话</div>'; return; }
  box.innerHTML = HISTORY_ROWS.map(r =>
    '<button class="history-item" onclick="loadHistoryRun(\'' + esc(r.case_id) + '\')">' +
      '<span class="hi-top"><span>' + esc((r.created_at || "").slice(0, 16)) + '</span>' +
      '<span>' + esc((r.ns_vph ?? "—") + " / " + (r.ew_vph ?? "—") + " veh/h") + '</span></span>' +
      '<span class="hi-text">' + esc(r.text || historyBrief(r)) + '</span>' +
      '<span class="hi-wait">感应等待 ' + esc(r.wait_actuated ?? "—") +
      ' s ｜ 固定等待 ' + esc(r.wait_static ?? "—") + ' s</span>' +
    '</button>').join("");
}
async function loadHistoryIndex() {
  const panel = document.getElementById("historyPanel");
  try {
    const res = await fetch(withSC("/api/history"), {cache:"no-store"});
    if (!res.ok) throw new Error("HTTP " + res.status);
    const payload = await res.json();
    // 后端 /api/history 返回 {ok:true, items:[...]}；也兼容直接返回数组的旧约定。
    const rows = Array.isArray(payload) ? payload
               : (payload && Array.isArray(payload.items) ? payload.items : []);
    if (!rows.length) throw new Error("empty");
    HISTORY_ROWS = rows.slice(0, 30);
    renderHistoryList();
    if (panel) panel.hidden = false;
    // 首页首次打开就用最新一条历史 case 带出小结，打开即可看到效果；
    // 之后跑新仿真或点开别的 case 会覆盖。
    if (!LAST && rows.length) loadSummary(rows[0].case_id);
  } catch (e) {
    // 接口未上线：整块隐藏，绝不挡住主流程
    if (panel) panel.hidden = true;
  }
}
async function loadHistoryRun(caseId) {
  setMode("live");              // 用主工作台承载回放，不跳网址
  toggleCompare(true);          // 历史会话是双策略对比，强制双图
  setStatus("历史会话回放载入中 · " + caseId, "busy");
  try {
    const res = await fetch(withSC("/api/history/" + encodeURIComponent(caseId)),
                            {cache:"no-store"});
    const d = await res.json();
    if (!res.ok || d.ok === false || !d.bundle_actuated || !d.bundle_static)
      throw new Error(d.error || "回放数据缺失");
    const l = document.getElementById("leftFrame");
    const r = document.getElementById("rightFrame");
    l.contentWindow.postMessage({source:"skybound-host", action:"loadBundle",
        bundle:d.bundle_actuated, workzone:d.bundle_actuated.workzone || null}, "*");
    r.contentWindow.postMessage({source:"skybound-host", action:"loadBundle",
        bundle:d.bundle_static, workzone:d.bundle_static.workzone || null}, "*");
    resetMapTitles();
    setSignalLegend(true);
    if (d.compare) renderCompare(d.compare);
    loadSummary(caseId);
    const meta = HISTORY_ROWS.find(x => x.case_id === caseId) || {};
    const fallbackDiag = d.diagnosis || historyFallbackDiag(d.compare && d.compare.rows);
    if (fallbackDiag) document.getElementById("diagnosis").textContent = fallbackDiag;
    const decData = {
      decision: d.decision || {}, diagnosis: fallbackDiag,
      params: d.params || {}, agent_log: d.agent_log || [],
      tool_calls: d.decision && d.decision.tool_calls || [],
    };
    const box = document.getElementById("messages");
    box.innerHTML =
      '<div class="msg user"><div class="who">我 · 历史会话</div><div class="bubble">' +
        esc(meta.text || historyBrief(meta)) + '</div></div>' +
      '<div class="msg bot"><div class="who">场景助手 · 已回放</div>' +
        '<div class="bubble decision">' + renderDecision(decData, {
          note: '<div class="change-note">历史会话回放 · 双地图为当时真实轨迹</div>',
        }) + '</div></div>';
    box.scrollTop = box.scrollHeight;
    document.getElementById("traceBody").textContent =
      "【历史会话参数】\n" + JSON.stringify(d.params, null, 2) +
      "\n\n本次为已存轨迹回放，未调用 SUMO。";
    setStatus("历史会话已载入 · " + caseId, "");
  } catch (err) {
    setStatus("历史会话回放失败 · " + err.message, "err");
  }
}

function setMode(mode) {
  closeSeries();
  const showcase = mode === "showcase";
  const sandbox = mode === "sandbox";
  const opensource = mode === "opensource";
  // 切视图一律先回到双策略默认口径；loadSandbox 会在这之后按 sides 覆盖。
  resetMapTitles();
  setSignalLegend(true);
  resetCompareToggleLabel();
  document.body.classList.toggle("showcase-mode", showcase);
  document.body.classList.toggle("sandbox-mode", sandbox);
  document.body.classList.toggle("opensource-mode", opensource);
  document.getElementById("tab-live").classList.toggle("active", mode === "live");
  document.getElementById("tab-showcase").classList.toggle("active", showcase);
  document.getElementById("tab-sandbox").classList.toggle("active", sandbox);
  document.getElementById("tab-opensource").classList.toggle("active", opensource);
  if (showcase) {
    loadShowcaseIndex();
    setStatus("历史 case 回放 · 请选择左侧案例", "");
  } else if (sandbox) {
    loadSandboxIndex();
    setStatus("事件与政策沙盘库 · 选择卡片载入回放", "");
  } else if (opensource) {
    loadSandboxIndex();
  } else {
    currentCaseId = null;
    document.querySelectorAll(".case-card").forEach(c => c.classList.remove("active"));
    setStatus("内置实验回放 · 等待新仿真", "");
  }
  // 视图切换后 iframe 尺寸仍恒定（不再 display:none），这里再校准一次 3:4 画布
  syncHeaderHeight();
  fitDemoMaps(true);
}

async function loadShowcaseIndex() {
  if (SHOWCASE_CASES.length) { renderCaseCards(); return; }
  try {
    const res = await fetch(withSC("/api/showcase"), {cache:"no-store"});
    const data = await res.json();
    SHOWCASE_CASES = (data && data.cases) || [];
    renderCaseCards();
  } catch (err) {
    document.getElementById("caseCards").textContent = "历史 case 加载失败：" + err.message;
  }
}

function renderCaseCards() {
  const box = document.getElementById("caseCards");
  if (!SHOWCASE_CASES.length) { box.textContent = "暂无历史 case"; return; }
  box.innerHTML = SHOWCASE_CASES.map(c =>
    '<button class="case-card' + (c.id === currentCaseId ? ' active' : '') +
    '" onclick="loadShowcase(\'' + esc(c.id) + '\')">' +
    '<b>' + esc(c.title) + '</b><span>' + esc(c.prompt) + '</span></button>'
  ).join("");
}

async function loadShowcase(id) {
  const c = SHOWCASE_CASES.find(x => x.id === id);
  if (!c) return;
  currentCaseId = id;
  toggleCompare(true);   // 历史 case 是感应/固定双口径，必须双图
  renderCaseCards();
  resetMapTitles();
  setSignalLegend(true);
  resetCompareToggleLabel();
  // 左侧：把当时真实输入的 prompt 原文 + 参数摘要完整展示给评委
  const box = document.getElementById("messages");
  box.innerHTML =
    '<div class="msg user"><div class="who">我 · 历史 prompt 原文</div><div class="bubble">' +
      esc(c.prompt) + '</div></div>' +
    '<div class="msg bot"><div class="who">场景助手 · 已保存的仿真结果</div><div class="bubble">' +
      '<b>' + esc(c.title) + '</b><br>' + esc(c.summary) +
      '<br>正在回放该 case 已保存的完整轨迹（感应控制 / 固定配时双路）。' +
      '</div></div>';
  // 清空上一条 case / 新仿真残留的诊断点评
  document.getElementById("diagnosis").textContent =
    "本 case 为历史已保存结果，指标见下方对比表。";

  // 场景助手回复：用与实时仿真完全相同的 renderDecision 样式
  // （工具调用轨迹 + AI 推演结论），内容来自该 case 保存时的 dialog.json
  try {
    const dres = await fetch(withSC(
      "/showcase-data/" + encodeURIComponent(id) + "/dialog.json"
    ), {cache:"no-store"});
    if (dres.ok) {
      const dlg = await dres.json();
      const botBubble = document.querySelector("#messages .msg.bot:last-of-type .bubble");
      if (botBubble) { botBubble.classList.add("decision"); botBubble.innerHTML = renderDecision(dlg); }
    }
  } catch (err) { /* 对话样式可选，失败不影响地图回放 */ }

  try {
    // 右侧：两路分别注入该 case 已保存的完整轨迹（与 run() 注入方式完全一致）
    for (const [frame, strategy] of [["leftFrame","actuated"], ["rightFrame","static"]]) {
      const bundle = await (await fetch(withSC(
        "/showcase/" + encodeURIComponent(id) + "/api/replay/" + strategy
      ), {cache:"no-store"})).json();
      if (!bundle || !bundle.frame_count) throw new Error((frame === "leftFrame" ? "左路" : "右路") + "回放数据为空");
      document.getElementById(frame).contentWindow.postMessage({
        source:"skybound-host", action:"loadBundle", bundle:bundle,
        workzone: bundle.workzone || null
      }, "*");
    }
    setStatus("历史 case 回放 · " + c.title, "");
  } catch (err) {
    setStatus("历史 case 回放失败 · " + err.message, "err");
    return;
  }
  // 指标对比表切到该 case 的真实数据
  try {
    const res = await fetch(withSC(
      "/showcase-data/" + encodeURIComponent(id) + "/compare.json"
    ), {cache:"no-store"});
    if (res.ok) {
      renderCompare(await res.json());
      loadSummary(id);   // 历史 case 切换时同步刷新实验小结
    }
  } catch (err) { /* 指标表可选，失败不影响地图回放 */ }
}

// ---------- 事件与政策沙盘库 / 开源底座与拓展插件（单页轻量视图） ----------
let SANDBOX_CARDS = [];
let currentSandboxId = null;

async function loadSandboxIndex() {
  if (SANDBOX_CARDS.length) { renderSandbox(); return; }
  try {
    const res = await fetch(withSC("/api/sandbox"), {cache:"no-store"});
    const data = await res.json();
    SANDBOX_CARDS = (data && data.cards) || [];
    renderSandbox();
    renderArchitecture(data);
  } catch (err) {
    document.getElementById("sandboxGrid").textContent = "沙盘场景加载失败：" + err.message;
  }
}

function renderSandbox() {
  const box = document.getElementById("sandboxGrid");
  if (!SANDBOX_CARDS.length) { box.textContent = "暂无沙盘场景"; return; }
  box.innerHTML = SANDBOX_CARDS.map(c => {
    const sides = (c.sides || []).map(s => esc(s.label)).join(" / ");
    const points = (c.points || []).map(p => '<li>' + esc(p) + '</li>').join("");
    return '<article class="sandbox-card' + (c.id === currentSandboxId ? ' active' : '') + '">' +
      '<div class="sc-top"><div><h3>' + esc(c.title) + '</h3>' +
      '<div class="sc-sub">' + esc(c.subtitle || '') + ' · ' + esc(c.scene || '') + '</div></div>' +
      '<span class="sc-badge">' + esc(c.badge || '') + '</span></div>' +
      '<p class="sc-desc">' + esc(c.desc || '') + '</p>' +
      '<ul class="sc-points">' + points + '</ul>' +
      '<div class="sc-bottom"><button class="sc-load" onclick="loadSandbox(\'' + esc(c.id) + '\')">' +
      '载入主工作台回放</button><span class="sc-sides">' + esc(sides) + '</span></div></article>';
  }).join("");
}

function renderArchitecture(data) {
  const layers = (data && data.layers) || [];
  const exts = (data && data.extensions) || [];
  document.getElementById("archLayers").innerHTML = layers.map(l =>
    '<article class="arch-layer"><div class="arch-step">' + esc(l.step) + '</div>' +
    '<h3>' + esc(l.title) + '</h3><p>' + esc(l.desc) + '</p>' +
    '<div class="arch-tags">' + (l.tags || []).map(t => '<span>' + esc(t) + '</span>').join('') +
    '</div></article>').join("") || "暂无架构数据";
  document.getElementById("extGrid").innerHTML = exts.map(e =>
    '<article class="ext-card"><div class="ext-state">' + esc(e.state || '') + '</div>' +
    '<h3>' + esc(e.title) + '</h3><p>' + esc(e.desc) + '</p></article>').join("") || "暂无拓展数据";
}

// 沙盘对话：把「除本次输入外均为系统默认参数」逐项列清，标注来源。
function renderSandboxParams(c) {
  const rows = c.params || [];
  if (!rows.length) return "";
  let h = '<div class="sb-param-title">完整实验参数 · 逐项标注来源</div><table class="sb-params">';
  rows.forEach(function(r) {
    h += '<tr><td class="k">' + esc(r.label) + '</td><td class="v">' + esc(r.value) +
         '<span class="sb-tag ' + (r.is_default ? 'def' : 'exp') + '">' +
         (r.is_default ? '默认' : '本次输入') + '</span></td></tr>';
  });
  return h + '</table>';
}

async function loadSandbox(id) {
  const c = SANDBOX_CARDS.find(x => x.id === id);
  if (!c) return;
  // 沙盘只有预生成回放帧、无指标对比数据，隐藏小结块，避免停留在上一场景的旧内容。
  loadSummary("");
  currentSandboxId = id;
  // 切回主工作台（live 布局）承载回放，不跳转网址
  setMode("live");
  toggleCompare(true);   // 沙盘卡按各自 sides 呈现双侧对比
  setStatus("沙盘回放载入中 · " + c.title, "busy");
  const replayCard = c.replayCard || c.id;
  const sides = c.sides || [];
  try {
    let hasSignal = false;
    for (let si = 0; si < sides.length; si++) {
      const s = sides[si];
      const url = "/sandbox/" + encodeURIComponent(replayCard) +
                  "/api/replay/" + encodeURIComponent(s.side);
      const bundle = await (await fetch(withSC(url), {cache:"no-store"})).json();
      if (!bundle || !bundle.frame_count) throw new Error("回放数据为空");
      if (((bundle.scene || {}).traffic_light_ids || []).length) hasSignal = true;
      // 左右位置按 sides 顺序决定（第一条左图、第二条右图），不再按 side 名硬编码，
      // 以便政策卡把「政策后」放左侧、「现状/政策前」放右侧。
      const frame = si === 0 ? "leftFrame" : "rightFrame";
      document.getElementById(frame).contentWindow.postMessage({
        source:"skybound-host", action:"loadBundle", bundle:bundle,
        workzone: c.workzone ? bundle.workzone : null
      }, "*");
    }
    // 双地图标题按本卡真实对比口径切换；图例按回放包是否声明信号灯切换。
    const l = sides[0] || {side:"actuated", label:"感应控制"};
    const r = sides[1] || {side:"static", label:"固定配时"};
    setMapTitles(l.label, l.side, r.label, r.side);
    // 勾选文案按本卡真实对比对象改写（如政策分流卡对比的是「新开支路」）
    setCompareToggleLabel(c.compare_hint || ("对比" + r.label),
                          "左：" + l.label + "；勾上后并列显示右：" + r.label);
    setSignalLegend(hasSignal);
    // UAV 卡：两张地图都打开俯视感知框
    if (c.uav) postToMaps({action:"drone", value:true});
    // 左侧对话舱：自然语言描述保留 + 默认参数标注 + 参数表 + Skill 参数选择
    // （后两者与实时仿真/历史 case 的 renderDecision 输出同款，避免只有文字描述）
    const decHtml = '<div class="decision">' + renderDecision(
        {tool_calls: c.tool_calls || [], decision: {headline: c.decision_headline || c.desc}},
        "沙盘预生成回放 · 生成该轨迹时的参数与 Skill 编排") + '</div>';
    const box = document.getElementById("messages");
    box.innerHTML =
      '<div class="msg user"><div class="who">我 · 沙盘预设</div><div class="bubble">' +
        esc(c.title) + '</div></div>' +
      '<div class="msg bot"><div class="who">场景助手 · 已载入预跑轨迹</div><div class="bubble">' +
        '<div class="sb-desc"><b>' + esc(c.subtitle || c.title) + '</b><br>' + esc(c.desc) + '</div>' +
        '<div class="sb-note">本次输入仅指定 <b>' + esc(c.explicit || c.title) + '</b>；' +
          '其余实验条件均调用<b>系统默认参数</b>（下表逐项标注来源），并非由对话补全。</div>' +
        renderSandboxParams(c) + decHtml +
        '<div class="sb-foot">双地图正在回放预生成轨迹（' +
          esc(sides.map(function(s){ return s.label; }).join(" / ")) +
          '）。' + (c.uav ? ' 已打开 UAV 俯视感知框。' : '') + '</div>' +
        '</div></div>';
    // 与实时仿真一致滚到最新消息，确保「Skill 参数选择 + AI 推演结论」首屏可见；
    // 自然语言描述与默认参数表仍保留在同一气泡内，向上滚动即可查看。
    box.scrollTop = box.scrollHeight;
    document.getElementById("diagnosis").textContent =
      "本沙盘为预生成轨迹回放：" + (c.badge || c.title) + "。指标见下方对比表。";
    setStatus("沙盘回放 · " + c.title, "");
  } catch (err) {
    setStatus("沙盘回放失败 · " + err.message, "err");
  }
}

// 首屏默认单图只看感应控制；历史 case / 沙盘载入时各自切回双图。
toggleCompare(false);
loadHistoryIndex();

// 页面加载时若 URL 带 case 参数则直接进入历史模式（方便评委直接打开）
if (new URLSearchParams(location.search).get("mode") === "showcase") {
  setMode("showcase");
  const wanted = new URLSearchParams(location.search).get("case");
  if (wanted) {
    loadShowcaseIndex().then(() => {
      if (SHOWCASE_CASES.some(c => c.id === wanted)) loadShowcase(wanted);
    });
  }
}

// opts: {text, patch, userLabel}。预设/手写直接 run()；建议 chip 带 patch 进来。
async function run(opts) {
  const o = opts || {};
  const btn = document.getElementById("send");
  const text = (o.text || document.getElementById("prompt").value).trim();
  if (!text) return;
  const wasFirst = LAST === null;
  const patch = o.patch || null;
  btn.disabled = true;
  addMsg("user", esc(o.userLabel || text));
  const waitNode = addMsg("bot", "已解析场景与事件参数，正在调用本地 SUMO 规则模型执行同种子双策略仿真…");
  setStatus("生成中 · 千问解析 → 4 个受控 Skill → 双策略 SUMO", "busy");

  // 过程可见：600ms 轮询 /api/progress；后端未上线该接口时静默失败，不影响主流程。
  let stepTimer = null, stepWrap = null, done = false;
  stepTimer = setInterval(async () => {
    if (done) return;
    try {
      const r = await fetch(withSC("/api/progress"), {cache:"no-store"});
      if (!r.ok || done) return;
      const p = await r.json();
      if (!p || !p.label || done) return;
      setStatus("步骤进行中 · " + p.label, "busy");
      if (waitNode) {
        const bubble = waitNode.querySelector(".bubble");
        if (bubble) {
          if (!stepWrap) {
            stepWrap = document.createElement("div");
            stepWrap.className = "step-note";
            bubble.appendChild(stepWrap);
          }
          stepWrap.textContent = "▸ " + p.label;
        }
      }
    } catch (e) { /* 接口未上线：静默 */ }
  }, 600);

  const t0 = performance.now();
  try {
    const body = {text: text};
    if (LAST) body.context = {prev_params: LAST.params, prev_case_id: LAST.case_id};
    if (patch) body.context = Object.assign({}, body.context || {}, {patch: patch});
    const resp = await fetch(withSC("/api/chat_simulate"), {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(body),
    });
    const data = await resp.json();
    if (!resp.ok || !data.ok) {
      const e = new Error(data.error || ("HTTP " + resp.status));
      e.busy = data.error === "busy";
      throw e;
    }

    // 回答模式：只出文字，不碰地图 / 对比表 / 日志 / 标题。
    if (data.kind === "answer") {
      const bubble = document.querySelector("#messages .msg.bot:last-of-type .bubble");
      if (bubble) bubble.textContent = data.answer || "";
      else addMsg("bot", esc(data.answer || ""));
      setStatus("直接回答 · 未重跑仿真", "");
      return;
    }

    // 确认是 run 之后才重置标题：回答模式不打断当前画面。
    resetMapTitles();
    setSignalLegend(true);

    // 一次性注入两侧完整轨迹 -> iframe 内存播放器立即 60FPS 播放
    const l = document.getElementById("leftFrame");
    const r = document.getElementById("rightFrame");
    l.contentWindow.postMessage({source:"skybound-host", action:"loadBundle",
        bundle: data.cases.actuated, workzone: data.workzone}, "*");
    r.contentWindow.postMessage({source:"skybound-host", action:"loadBundle",
        bundle: data.cases.static, workzone: data.workzone}, "*");

    renderCompare(data.compare);
    loadSummary(data.case_id);
    document.getElementById("diagnosis").textContent = data.diagnosis;
    renderLog(data);

    // 改动回显要读旧值：先算 note，再更新 LAST。
    const last = document.querySelector("#messages .msg.bot:last-of-type .bubble");
    if (last) {
      last.classList.add("decision");
      last.innerHTML = renderDecision(data, {
        note: renderChangeNote(data, wasFirst),
        suggestions: renderSuggestions(data),
      });
      last.querySelectorAll(".sugg-chip").forEach(chip => {
        chip.addEventListener("click", () => {
          const s = LAST_SUGGESTIONS[Number(chip.dataset.si)];
          if (!s) return;
          run({text: s.text, patch: s.patch, userLabel: s.label || s.text});
        });
      });
    }
    LAST = {params: data.params, case_id: data.case_id};
    // 每次真实仿真落盘后立即刷新左侧历史会话列表（新记录排在最前）
    loadHistoryIndex();
    setStatus("新仿真已注入 · 双路同步播放（" + ((performance.now()-t0)/1000).toFixed(1) + " s）", "");
    document.getElementById("trace").open = false;
    // 降级透明化：无 Key 时规则回退会忽略自然语言，2x2 网格等输入不会生效。
    // 放在决策气泡渲染之后，避免覆盖 AI 推演结论。
    const parseStep = (data.agent_log || []).find(e => e.stage === "llm_parse");
    if (parseStep && parseStep.mode === "rule_fallback") {
      addMsg("bot", "⚠ 本次未启用模型解析（" + esc(parseStep.error || "未配置密钥") +
        "）：自然语言参数未生效，2x2/3x3 网格、逐进口流量等输入会被忽略，" +
        "已按默认单路口参数运行。请配置 .env 或 local_env.bat 后重试。");
    }
  } catch (err) {
    const msg = err.busy ? "上一个仿真还在跑，稍等几秒再发" : err.message;
    const last = document.querySelector("#messages .msg.bot:last-of-type .bubble");
    if (last) last.textContent = "仿真失败：" + msg;
    setStatus("生成失败 · " + msg, "err");
  } finally {
    done = true;
    if (stepTimer) { clearInterval(stepTimer); stepTimer = null; }
    btn.disabled = false;
  }
}
document.getElementById("send").addEventListener("click", () => run());
document.getElementById("prompt").addEventListener("keydown", e => {
  if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) run();
});
</script>
</body>
</html>
"""
    # 注入多轮实验快照（后端渲染，曲线 SVG + 逐点表 + 结论），单页切换零请求。
    series_doc, series_svg = load_series_snapshot()
    page = html.replace("<!-- __SERIES_HTML__ -->", render_series_html(series_doc, series_svg))
    if offline:
        # 对外离线演示：口径如实说明「预生成回放、不开放实时仿真」，页面其余
        # 功能（沙盘库/历史 case/三视图/多轮/双地图/对比）与 B 版完全一致。
        page = page.replace(
            '  <div class="mode-tabs"',
            '  <span class="badge">预生成实验回放 · 不开放实时仿真</span>\n  <div class="mode-tabs"',
        )
        # 远端新版把旧 mode-hint 文案换成了 mode-note；这里在对话舱头部追加
        # 一条离线说明，锚点用稳定的 h2（两种版本都唯一）。
        page = page.replace(
            '<h2><span class="dot"></span>AI 场景建模对话舱</h2>',
            '<h2><span class="dot"></span>AI 场景建模对话舱</h2>\n'
            '      <p class="mode-note" style="display:block;color:#b26a00;font-weight:600;">'
            '本页为可复现实验回放：请切换「历史 case 回放」或「事件与政策沙盘库」查看预置结果；'
            '实时对话仿真未开放，提交后会提示「仿真失败」。</p>',
        )
    return page


# --------------------------------------------------------------------------
# 静态资源与回放数据
# --------------------------------------------------------------------------
def _dist_root() -> Path | None:
    for d in (DIST, SHIPPED_DIST):
        if (d / "index.html").is_file():
            return d
    return None


def _safe_static(rel: str) -> Path | None:
    root = _dist_root()
    if root is None:
        return None
    rel = rel.lstrip("/")
    if rel.startswith("map/"):
        rel = rel[len("map/"):] or "index.html"
    path = (root / rel).resolve()
    if root.resolve() not in path.parents and path != root.resolve():
        return None
    return path if path.is_file() else None


# --------------------------------------------------------------------------
# 事件与政策沙盘库：预生成回放包的数据适配
# --------------------------------------------------------------------------
# 预生成包里的施工标注用 edge_id / lane_id，且坐标取北进口中点 (y=300)；
# 而前端 WorkzoneMarker 契约要求 edge / alias(N2C...)，且 ?view=map 下地图
# 以路口为中心只显示 ±60m —— y=300 落在视野外，标注完全不可见。
# 这里在接口层做一次幂等规范化：不改前端（他人边界）、不重打包 gz 产物。
_SANDBOX_EDGE_ALIAS = {
    "top0A0": "N2C", "bottom0A0": "S2C",
    "right0A0": "E2C", "left0A0": "W2C",
}
_ALIAS_SIDE = {"N2C": "北进口", "S2C": "南进口",
               "E2C": "东进口", "W2C": "西进口"}


def _workzone_lane_geometry(wz: dict, bundle: dict) -> dict:
    """从回放包的真实车道 shape 推导受影响车道与单车道宽度。

    construction 场景的 net.xml 把北进口 top0A0_0 整条车道限速 0.1 m/s
    （等效封闭），同向 top0A0_1 保持 13.89 m/s 通行。旧版前端画一个
    26m×7.2m 的固定矩形：长度只盖住进口道一小截，7.2m 宽又把同向两条
    3.2m 车道一起盖住——与"只封闭 1 条车道"的真实情况完全不符。
    这里按 lane_id 精确定位被封闭车道，并从相邻车道中心距算出单车道宽度，
    交给前端沿整条车道 shape 绘制。
    """
    scene = bundle.get("scene") or {}
    lanes = scene.get("lanes") or {}
    edge = wz.get("edge") or wz.get("edge_id") or "top0A0"
    owned = sorted(
        k for k in lanes
        if not k.startswith(":") and k.startswith(edge + "_")
    )
    lane_id = wz.get("lane_id") or wz.get("closed_lane_id")
    lane_ids = [lane_id] if lane_id and lane_id in lanes else owned
    # 单车道宽度 = 相邻同向车道中心线间距（net.xml 实测 195.2 / 198.4 -> 3.2m）
    centers = []
    for k in owned:
        shape = (lanes[k] or {}).get("shape") or []
        if shape:
            centers.append(shape[0])
    width = 3.2
    gaps = []
    for i in range(len(centers)):
        for j in range(i + 1, len(centers)):
            gaps.append(abs(centers[i][0] - centers[j][0]) +
                        abs(centers[i][1] - centers[j][1]))
    nonzero = [g for g in gaps if g > 0.1]
    if nonzero:
        width = round(min(nonzero), 1)
    return {"lane_ids": lane_ids, "lane_width_m": width, "owned_lanes": owned}


def _normalize_sandbox_workzone(wz: dict, bundle: dict) -> dict | None:
    """把沙盘包里的施工标注对齐前端 WorkzoneMarker，并移入聚焦视野内。"""
    if not isinstance(wz, dict):
        return None
    edge = wz.get("edge") or wz.get("edge_id") or "top0A0"
    alias = wz.get("alias") or _SANDBOX_EDGE_ALIAS.get(edge, "N2C")
    side = wz.get("side") or _ALIAS_SIDE.get(alias, "北进口")
    geom = _workzone_lane_geometry(wz, bundle)
    junctions = (bundle.get("scene") or {}).get("junctions") or []
    center = next((j for j in junctions if j.get("id") == "A0"), None)
    if center is None:
        center = junctions[0] if junctions else {"x": 200.0, "y": 200.0}
    cx, cy = float(center.get("x", 200.0)), float(center.get("y", 200.0))
    # 距路口 30m：既落在 ±60m 聚焦视野内，又给上方 🚧 标签气泡留出空间，
    # 避免被 iframe 顶部状态灯遮住（实时仿真用 45m，沙盘为展示效果略下移）。
    d = 30.0
    lateral = {"N2C": cx - 3.2, "S2C": cx + 3.2,
               "E2C": cy + 3.2, "W2C": cy - 3.2}[alias]
    pos = {"N2C": (lateral, cy + d), "S2C": (lateral, cy - d),
           "E2C": (cx + d, lateral), "W2C": (cx - d, lateral)}[alias]
    closed = len(geom["lane_ids"])
    open_lanes = max(0, len(geom["owned_lanes"]) - closed)
    return {
        "edge": edge, "alias": alias, "side": side,
        "x": round(pos[0], 1), "y": round(pos[1], 1),
        "start_s": wz.get("start_s", 100), "end_s": wz.get("end_s", 400),
        "label": wz.get("label") or "🚧 北进口封闭 1 条车道",
        "event_type": "workzone", "event_position": side,
        "lane_id": wz.get("lane_id") or wz.get("edge_id"),
        "lane_ids": geom["lane_ids"],
        "lane_width_m": geom["lane_width_m"],
        "control": "closed",
        "lane_speeds_ms": [0.1] * closed,
        "scope_note": (
            f"{side}共 {len(geom['owned_lanes'])} 条车道，封闭 {closed} 条、"
            f"保留 {open_lanes} 条通行；封闭车道路网限速 0.1 m/s（等效关闭）。"
            "这是路网静态几何，全程生效；100~400 s 仅为标注高亮时段。"
        ),
    }


# 实时仿真的事件参数口径：与 chat_sim.PARAM_SCHEMA 保持一致（只用于说明展示，
# 不参与 SUMO 生成）。「关闭车道 / 自定义限速」当前不可指定，如实标注。
_LIVE_EVENT_DEFAULTS = {
    "event_type": "none",
    "event_edge": "N2C",
    "event_start_s": 200,
    "event_end_s": 400,
}
_LIVE_EDGE_LABEL = {"N2C": "北进口", "S2C": "南进口",
                    "E2C": "东进口", "W2C": "西进口"}


def _enrich_live_workzone(result: dict) -> None:
    """给实时仿真结果补事件参数说明 + 施工标注的真实车道几何（纯展示层）。

    实时链路固定用 SUMO variableSpeedSign 对进口道**全部车道**分时段限速：
    workzone -> (0.5, 2.0) m/s，congestion -> (3.0, 4.0) m/s。它不会物理
    封闭车道，也不能由用户输入改成"关闭"或自定义限速值。这里把这些口径
    如实写进结果，供左侧对话舱逐项标注「本次输入 / 系统默认」。
    """
    params = result.get("params") or {}
    wz = result.get("workzone")
    agent_log = result.get("agent_log") or []
    inject = next((e for e in agent_log
                   if e.get("stage") == "skill"
                   and e.get("name") == "inject_workzone"), None)
    inj = (inject or {}).get("params") or {}
    speeds = inj.get("lane_speeds_ms") or []
    etype = params.get("event_type", "none")
    t0 = params.get("event_start_s", 200)
    t1 = params.get("event_end_s", 400)

    if isinstance(wz, dict):
        scene = ((result.get("cases") or {}).get("actuated") or {}).get("scene") or {}
        geom = _workzone_lane_geometry({"edge": wz.get("edge", ""),
                                       "lane_id": None}, {"scene": scene})
        wz["lane_ids"] = geom["lane_ids"]
        wz["lane_width_m"] = geom["lane_width_m"]
        wz["control"] = "speed_limit"
        wz["lane_speeds_ms"] = speeds
        n = len(geom["lane_ids"])
        wz["scope_note"] = (
            f"分时段限速 {t0}~{t1} s，作用于 {wz.get('side', '该进口')}全部 "
            f"{n} 条车道" + (f"（{ ' / '.join(str(s) for s in speeds) } m/s）" if speeds else "") +
            "；不封闭车道，车辆由 SUMO 默认跟驰/换道模型自行绕行。"
        )

    def src(key: str) -> str:
        """标注该项是用户指定还是系统默认（对照 chat_sim 默认值）。"""
        if key not in _LIVE_EVENT_DEFAULTS:
            return "system"
        return "default" if params.get(key, _LIVE_EVENT_DEFAULTS[key]) == _LIVE_EVENT_DEFAULTS[key] else "input"

    edge = params.get("event_edge", "N2C")
    pos = params.get("event_position") or ""
    place = _LIVE_EDGE_LABEL.get(edge, edge) + ("（" + pos + "）" if pos else "")
    etype_label = {"none": "无事件", "workzone": "占道施工",
                   "congestion": "缓行拥堵"}.get(etype, etype)
    result["event_spec"] = {
        "rows": [
            {"label": "事件类型", "value": etype_label, "source": src("event_type"),
             "default": "无事件", "hint": "可指定：占道施工 / 缓行拥堵"},
            {"label": "事件位置", "value": place, "source": src("event_edge"),
             "default": "北进口 N2C", "hint": "可指定：北/南/东/西进口，或「北第一个进口」等语义位置"},
            {"label": "事件时段", "value": f"{t0} ~ {t1} s",
             "source": "default" if t0 == 200 and t1 == 400 else "input",
             "default": "200 ~ 400 s", "hint": "可指定起止秒；超出仿真时长会被裁剪"},
            {"label": "控制方式", "value": "分时段限速（variableSpeedSign）",
             "source": "system", "default": "分时段限速（固定）",
             "hint": "不可指定：无法切换成「关闭车道」"},
            {"label": "限速值",
             "value": (" / ".join(f"{s} m/s" for s in speeds) if speeds
                       else ("3.0 / 4.0 m/s" if etype == "congestion" else "0.5 / 2.0 m/s")),
             "source": "system", "default": "系统内置",
             "hint": "不可指定：作用于该进口全部车道，不封闭车道"},
        ],
        "note": (
            "未指定的项一律取系统默认。实时仿真用自然语言只能指定"
            "「时间 / 地点 / 事件类型」；是否关闭车道、限速多少由后端受控生成，"
            "不可由输入更改。真正的「关闭 1 条车道、保留 1 条通行」"
            "只存在于沙盘库「北进口占道施工冲击」预置场景（静态路网几何）。"
        ),
    }


# 沙盘卡片 -> 生成该卡轨迹时所用的场景（读取真实 default_params）
_SANDBOX_SCENE_FILE = {
    "morning_peak": "peak_bus",
    "workzone": "construction",
    "policy_split": "policy_before",
    "uav_patrol": "construction",
}


def _sandbox_dialog(card: dict) -> dict:
    """为沙盘卡片补出「本次输入 + 默认参数 + Skill 编排」的结构化展示数据。

    原本左侧对话只有一句标题和一段自然语言描述，评委无法判断除该事件外
    其余实验条件从何而来。这里按各场景 scene.json 的真实 default_params
    还原完整参数，逐项标注「本次输入 / 系统默认」，并给出与实时仿真历史
    输出同款的四阶段 tool_calls。
    """
    cid = card.get("id", "")
    scene = _SANDBOX_SCENE_FILE.get(cid)
    defaults: dict = {}
    if scene:
        p = ROOT / "scenes" / scene / "scene.json"
        try:
            defaults = json.loads(p.read_text(encoding="utf-8")).get("default_params") or {}
        except Exception:
            defaults = {}
    routes = defaults.get("routes") or {}
    vph = routes.get("vph", 600)
    seed = routes.get("seed", 42)
    bus_period = routes.get("bus_period_s")
    duration = (defaults.get("run") or {}).get("duration_s", 600)
    sides = card.get("sides") or []
    left = sides[0].get("side", "actuated") if sides else "actuated"
    right = sides[1].get("side", "static") if len(sides) > 1 else "static"

    rows: list[tuple[str, str, bool]] = []   # (参数名, 取值, 是否系统默认)
    explicit = ""
    net_args: dict = {}
    demand_args: dict = {}
    event_args: dict = {"type": "none"}
    headline = ""

    if cid == "morning_peak":
        explicit = "四向各 1200 veh/h + 3 条公交线路（每 300 s 发车）"
        net_args = {"net": "cross_1x1", "scene_id": "peak_bus"}
        demand_args = {"ns_vph": vph, "ew_vph": vph, "include_bus": True,
                       "bus_period_s": bus_period, "duration_s": duration}
        headline = "早高峰公交混行下，对比感应控制与固定配时的通行表现。"
        rows = [
            ("路网模型", "cross_1x1 预设单路口（peak_bus）", True),
            ("四向流量", "1200 / 1200 / 1200 / 1200 veh/h", False),
            ("公交线路", "3 条 · 每 300 s 发车", False),
            ("仿真时长", f"{duration} s", True),
            ("随机种子", f"seed = {seed}", True),
            ("信号策略", "左 感应控制 / 右 固定配时", True),
            ("交通事件", "无", True),
            ("跟驰/换道", "SUMO 内置默认规则模型", True),
        ]
    elif cid == "workzone":
        explicit = "北进口占道施工（关闭 1 条车道，100~400 s）"
        net_args = {"net": "cross_1x1", "scene_id": "construction"}
        demand_args = {"ns_vph": vph, "ew_vph": vph, "include_bus": False,
                       "duration_s": duration}
        event_args = {"type": "workzone", "edge": "N2C",
                      "position": "北第一个进口", "t": [100, 400],
                      "control": "closed_lane", "lane_id": "top0A0_0",
                      "lane_speeds_ms": [0.1], "open_lanes": 1}
        headline = "观察施工时段排队溢出，以及两种信号策略的应对差异。"
        rows = [
            ("路网模型", "cross_1x1 预设单路口（construction）", True),
            ("四向流量", f"{vph} / {vph} veh/h（默认）", True),
            ("公交线路", "无（默认）", True),
            ("仿真时长", f"{duration} s", True),
            ("随机种子", f"seed = {seed}", True),
            ("信号策略", "左 感应控制 / 右 固定配时", True),
            ("交通事件", "北进口占道施工 · 关闭 1 条车道", False),
            ("控制方式", "静态封闭车道：top0A0_0 限速 0.1 m/s，top0A0_1 保留通行", True),
            ("橙色标注", "按被封闭车道真实 shape 绘制，覆盖整条车道", True),
            ("事件时段", "100 ~ 400 s（标注高亮窗口，封闭本身全程生效）", False),
            ("跟驰/换道", "SUMO 内置默认规则模型", True),
        ]
    elif cid == "policy_split":
        explicit = "2x2 路网 + 新增 B0↔A1 双向对角支路，车流 800 veh/h"
        net_args = {"net": "grid_2x2", "scene_id": "policy_before / policy_after"}
        demand_args = {"vph": vph, "include_bus": False, "duration_s": duration}
        headline = "同一车流下对比现状路网与新开支路后的分流差异：2x2 四角路口为无信号让行（priority）控制，属路网结构对比，不涉及信号配时，画面不绘制信号灯。"
        rows = [
            ("路网模型", "grid_2x2 · 现状 / 新开支路 两套", True),
            ("拓扑改动", "新增 B0↔A1 双向对角支路", False),
            ("需求流量", f"{vph} veh/h", False),
            ("公交线路", "无（默认）", True),
            ("仿真时长", f"{duration} s", True),
            ("随机种子", f"seed = {seed}", True),
            ("对比口径", "左 现状路网 / 右 新开支路（同信号策略）", True),
            ("交通事件", "无", True),
        ]
    else:  # uav_patrol（复用 construction）
        explicit = "UAV 俯视感知框（功能示意，可视化叠加）"
        net_args = {"net": "cross_1x1", "scene_id": "construction"}
        demand_args = {"ns_vph": vph, "ew_vph": vph, "include_bus": False,
                       "duration_s": duration}
        event_args = {"type": "workzone", "edge": "N2C",
                      "position": "北第一个进口", "t": [100, 400]}
        headline = "复用施工场景轨迹，叠加 UAV 低空俯视感知框作联动示意。"
        rows = [
            ("路网模型", "cross_1x1 预设单路口（construction，复用）", True),
            ("四向流量", f"{vph} / {vph} veh/h（默认）", True),
            ("交通事件", "北进口封闭 1 条车道 · 100~400 s 标注（复用）", True),
            ("控制方式", "静态封闭车道（非分时段限速）", True),
            ("仿真时长", f"{duration} s", True),
            ("随机种子", f"seed = {seed}", True),
            ("信号策略", "左 感应控制 / 右 固定配时", True),
            ("UAV 视图", "开启俯视感知框（可视化叠加，非感知数据）", False),
            ("跟驰/换道", "SUMO 内置默认规则模型", True),
        ]

    tool_calls = [
        {"phase": "select_road_net", "tool": "select_road_net", "args": net_args},
        {"phase": "set_traffic_demand", "tool": "set_traffic_demand", "args": demand_args},
        {"phase": "inject_road_event", "tool": "inject_road_event", "args": event_args},
        {"phase": "run_dual_and_explain", "tool": "run_dual_and_explain",
         "args": {"left": left, "right": right, "seed": seed}},
        {"phase": "sumo", "tool": "sumo",
         "line": f"SUMO 1.28.0 已预生成轨迹（seed={seed}, 600 帧 × 2 路）· 当前为回放，未重跑",
         "args": {}},
    ]
    return {
        "explicit": explicit,
        "params": [{"label": k, "value": v, "is_default": d} for k, v, d in rows],
        "tool_calls": tool_calls,
        "decision_headline": headline,
    }


def _compare_dir() -> Path:
    for d in (INITIAL_COMPARE, FALLBACK_COMPARE):
        if (d / "compare.json").is_file():
            return d
    return FALLBACK_COMPARE


def _replay_bundle(strategy: str) -> dict | None:
    """初始回放：优先最近一次仿真，否则内置对比快照。"""
    with _LATEST_LOCK:
        if _LATEST and _LATEST.get("cases", {}).get(strategy):
            return _LATEST["cases"][strategy]
    d = _compare_dir() / strategy
    if not (d / "fcd.xml").is_file():
        return None
    try:
        return rp.build_replay_bundle_from_dir(d, case_id=strategy)
    except Exception:
        return None


def _replay_bundle_for(prefix: str, case_id: str) -> dict | None:
    strategy = "static" if "right" in prefix else "actuated"
    return _replay_bundle(strategy)


# --------------------------------------------------------------------------
# 实时进度（/api/progress）与历史会话（/api/history）
# --------------------------------------------------------------------------
CHAT_RUNS_DIR = ROOT / "runs" / "chat_sim"
#: 当前仿真进度快照：由 chat_sim 的日志回调逐条更新，前端轮询它画步骤条
_PROGRESS: dict = {"running": False, "label": "", "steps": []}
_PROGRESS_LOCK = threading.Lock()
_PROGRESS_MAX_STEPS = 24

_SKILL_LABELS = {
    "select_road_net": "选择并搭建路网",
    "set_demand": "生成车流需求",
    "add_default_bus": "加入默认公交",
    "inject_workzone": "布设道路事件",
    "signal_program": "生成信号方案",
}


def _progress_label(ev: dict) -> str:
    """把 chat_sim 的阶段日志翻译成给人看的一句话；未知事件返回空串不展示。"""
    stage = ev.get("stage") or ""
    if stage == "llm_parse":
        if ev.get("mode") == "rule_fallback":
            return "规则解析需求（未启用大模型）"
        if ev.get("intent") == "ask":
            return "识别为追问 · 不重跑仿真"
        return "理解需求（大模型解析参数）"
    if stage == "param_patch":
        return "应用建议修改（结构化参数）"
    if stage == "skill":
        name = ev.get("name") or ""
        if name == "signal_program":
            strat = (ev.get("params") or {}).get("strategy") or ""
            if strat:
                return "生成信号方案 · " + ("感应控制" if strat == "actuated" else "固定配时")
            return "生成信号方案"
        return _SKILL_LABELS.get(name, f"执行工具 {name}" if name else "")
    if stage == "duarouter":
        return "路由分配（固定种子 42）"
    if stage == "sumo":
        strat = ev.get("strategy") or ""
        tail = ("感应控制" if strat == "actuated"
                else "固定配时" if strat == "static" else strat)
        return "SUMO 真跑 · " + tail
    if stage == "llm_diagnose":
        return "汇总指标与诊断点评"
    if stage == "llm_answer":
        return "基于上一轮结果作答"
    if stage == "done":
        return "完成"
    return ""


def _progress_start() -> None:
    with _PROGRESS_LOCK:
        _PROGRESS.clear()
        _PROGRESS.update({"running": True, "label": "正在启动…",
                          "steps": [], "started_at": time.time()})


def _progress_cb(ev) -> None:
    if not isinstance(ev, dict):
        return
    label = _progress_label(ev)
    if not label:
        return
    with _PROGRESS_LOCK:
        steps = _PROGRESS.setdefault("steps", [])
        if steps and steps[-1].get("label") == label:
            return
        if len(steps) < _PROGRESS_MAX_STEPS:
            started = float(_PROGRESS.get("started_at") or time.time())
            steps.append({"stage": ev.get("stage"), "label": label,
                          "t": round(time.time() - started, 2)})
        _PROGRESS["label"] = label


def _progress_done() -> None:
    with _PROGRESS_LOCK:
        _PROGRESS["running"] = False
        _PROGRESS["label"] = "完成"


def _read_json_file(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _history_list(limit: int = 30) -> list[dict]:
    """列出最近的对话仿真产物（新的在前）；没有 compare.json 的半成品跳过。"""
    items: list[dict] = []
    if not CHAT_RUNS_DIR.is_dir():
        return items
    dirs = sorted((d for d in CHAT_RUNS_DIR.iterdir() if d.is_dir()),
                  key=lambda p: p.name, reverse=True)
    for d in dirs:
        if len(items) >= limit:
            break
        cmp_ = _read_json_file(d / "compare.json")
        if not isinstance(cmp_, dict):
            continue
        meta = _read_json_file(d / "meta.json") or {}
        params = meta.get("params") or cmp_.get("params") or {}
        by = {r.get("strategy"): r for r in (cmp_.get("rows") or [])
              if isinstance(r, dict)}
        act, sta = by.get("actuated") or {}, by.get("static") or {}
        items.append({
            "case_id": d.name,
            "text": meta.get("text") or "",
            "created_at": meta.get("created_at") or "",
            "ns_vph": params.get("ns_vph"),
            "ew_vph": params.get("ew_vph"),
            "duration_s": params.get("duration_s"),
            "template": params.get("template"),
            "event_type": params.get("event_type"),
            "wait_actuated": act.get("avg_waiting_time_s"),
            "wait_static": sta.get("avg_waiting_time_s"),
        })
    return items


def _history_detail(case_id: str) -> dict | None:
    """取某次历史运行的完整视图 + 现场重建双侧回放包（不重跑 SUMO）。"""
    if not case_id or any(ch in case_id for ch in ("/", "\\", "..")):
        return None
    d = (CHAT_RUNS_DIR / case_id).resolve()
    if CHAT_RUNS_DIR.resolve() not in d.parents or not d.is_dir():
        return None
    view = _read_json_file(d / "view.json")
    cmp_ = _read_json_file(d / "compare.json")
    if view is None:
        if not isinstance(cmp_, dict):
            return None
        view = {"params": cmp_.get("params"), "compare": cmp_,
                "diagnosis": "", "decision": None,
                "tool_calls": [], "agent_log": []}
    out = {
        "ok": True, "case_id": case_id,
        "params": view.get("params") or (cmp_ or {}).get("params"),
        "compare": view.get("compare") or cmp_,
        "diagnosis": view.get("diagnosis") or "",
        "decision": view.get("decision"),
        "tool_calls": view.get("tool_calls") or [],
        "agent_log": view.get("agent_log") or [],
        "workzone": view.get("workzone"),
        "net_desc": view.get("net_desc"),
    }
    for strategy in ("actuated", "static"):
        sd = d / strategy
        if not (sd / "fcd.xml").is_file():
            continue
        try:
            out[f"bundle_{strategy}"] = rp.build_replay_bundle_from_dir(sd, case_id=strategy)
        except Exception:
            out[f"bundle_{strategy}"] = None
    # 施工标注补真实车道几何（与实时链路同一套展示口径；老产物缺字段时静默跳过）
    if isinstance(out.get("workzone"), dict):
        try:
            tmp = {"params": out["params"], "workzone": out["workzone"],
                   "agent_log": out["agent_log"],
                   "cases": {"actuated": out.get("bundle_actuated")}}
            _enrich_live_workzone(tmp)
            out["workzone"] = tmp.get("workzone")
            out["event_spec"] = tmp.get("event_spec")
        except Exception:
            pass
    return out


# --------------------------------------------------------------------------
# HTTP handler
# --------------------------------------------------------------------------
def build_handler(offline: bool = False):
    """构造请求处理器。

    offline=True 用于 A 版对外单端口演示：复用本页全部只读回放功能
    （沙盘库 / 历史 case / 三视图 / 多轮 / 双地图对比），仅把对话真跑
    接口降级为「仿真失败」提示，不调用 chat_sim、不启动本地 SUMO。
    """
    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, body: bytes, ctype: str,
                  encoding: str | None = None, cache: int = 0) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            if encoding:
                self.send_header("Content-Encoding", encoding)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control",
                             f"public, max-age={cache}, immutable" if cache else "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, payload: dict, status: int = 200, compact: bool = False) -> None:
            body = json.dumps(payload, ensure_ascii=False,
                              separators=(",", ":") if compact else None).encode("utf-8")
            encoding = None
            if len(body) > 1024 and "gzip" in self.headers.get("Accept-Encoding", "").lower():
                body = gzip.compress(body, compresslevel=6)
                encoding = "gzip"
            self._send(status, body, "application/json; charset=utf-8", encoding)

        def do_OPTIONS(self) -> None:
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.end_headers()

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/":
                self._send(200, render_index(offline=offline).encode("utf-8"),
                           STATIC_TYPES[".html"])
                return

            if path in ("/api/health", "/left/api/health", "/right/api/health",
                        "/api/site"):
                self._json({"ok": True, "mode": "chat-studio",
                            "llm": bool(os.environ.get("DASHSCOPE_API_KEY")
                                        or os.environ.get("OPENAI_API_KEY"))})
                return

            # ---------- 实时进度（对话执行过程可见） ----------
            if path == "/api/progress":
                with _PROGRESS_LOCK:
                    snap = {"running": bool(_PROGRESS.get("running")),
                            "label": _PROGRESS.get("label") or "",
                            "steps": list(_PROGRESS.get("steps") or [])}
                self._json({"ok": True, **snap})
                return

            # ---------- 历史会话（回看已跑过的对话，不重跑 SUMO） ----------
            if path == "/api/history":
                self._json({"ok": True, "items": _history_list()})
                return

            if path.startswith("/api/history/"):
                case_id = unquote(path[len("/api/history/"):]).strip("/")
                detail = _history_detail(case_id)
                if detail is None:
                    self._json({"ok": False, "error": "无此历史记录"}, status=404)
                    return
                self._json(detail, compact=True)
                return

            # ---------- 实验小结：读 compare.json 现场生成 Markdown（不联网、不重跑） ----------
            if path.startswith("/api/summary/"):
                case_id = unquote(path[len("/api/summary/"):]).strip("/")
                if not case_id or any(ch in case_id for ch in ("/", "\\", "..")):
                    self._json({"ok": False, "error": "无效 case_id"}, status=400)
                    return
                # 两类来源：实时仿真产物 runs/chat_sim，历史 case 回放 demo/showcase。
                # case_id 已过滤路径字符，逐类找第一个存在的 compare.json。
                cmp_path = None
                for root in (CHAT_RUNS_DIR, SHOWCASE_DIR):
                    candidate = (root / case_id / "compare.json").resolve()
                    if candidate.is_file() and root.resolve() in candidate.parents:
                        cmp_path = candidate
                        break
                if cmp_path is None:
                    self._json({"ok": False, "error": "无此实验数据"}, status=404)
                    return
                cmp_ = _read_json_file(cmp_path)
                if not isinstance(cmp_, dict):
                    self._json({"ok": False, "error": "实验数据格式异常"}, status=400)
                    return
                try:
                    from t5.summary import build_summary
                    md = build_summary(comparison=cmp_)
                except Exception as exc:
                    self._json({"ok": False, "error": f"小结生成失败: {exc}"}, status=500)
                    return
                self._json({"ok": True, "md": md})
                return

            if path.startswith("/data/"):
                rel = path[len("/data/"):]
                target = (_compare_dir() / rel).resolve()
                if _compare_dir().resolve() not in target.parents or not target.is_file():
                    self._json({"ok": False, "error": "文件不存在"}, status=404)
                    return
                self._send(200, target.read_bytes(), STATIC_TYPES.get(
                    target.suffix.lower(), "application/octet-stream"))
                return

            # ---------- 历史 case 展示（只读已存产物，不跑 SUMO） ----------
            # 注意：/showcase/<id>/api/replay/<strategy> 含 "/api/replay/"，
            # 必须放在下面通用回放分支之前，否则会被它抢先匹配。
            if path == "/api/showcase":
                idx = SHOWCASE_DIR / "index.json"
                if not idx.is_file():
                    self._json({"ok": True, "cases": []})
                    return
                try:
                    meta = json.loads(idx.read_text(encoding="utf-8"))
                except Exception as exc:
                    self._json({"ok": False, "error": f"清单解析失败: {exc}"}, status=500)
                    return
                self._json({"ok": True, **meta})
                return

            if path.startswith("/showcase-data/"):
                # 静态小文件（compare.json 等），限制在 showcase 目录内
                rel = path[len("/showcase-data/"):]
                target = (SHOWCASE_DIR / rel).resolve()
                if (SHOWCASE_DIR.resolve() not in target.parents and
                        target != SHOWCASE_DIR.resolve()) or not target.is_file():
                    self._json({"ok": False, "error": "文件不存在"}, status=404)
                    return
                self._send(200, target.read_bytes(), STATIC_TYPES.get(
                    target.suffix.lower(), "application/octet-stream"))
                return

            if path.startswith("/showcase/") and "/api/replay/" in path:
                head, _, tail = path.partition("/api/replay/")
                case_id = head.strip("/").split("/")[-1]
                strategy = tail.strip("/")
                idx = SHOWCASE_DIR / "index.json"
                if not idx.is_file() or strategy not in ("actuated", "static"):
                    self._json({"ok": False, "error": "无此 case"}, status=404)
                    return
                try:
                    meta_all = json.loads(idx.read_text(encoding="utf-8"))
                    meta = next((c for c in meta_all.get("cases", [])
                                 if c.get("id") == case_id), None)
                except Exception as exc:
                    self._json({"ok": False, "error": f"清单解析失败: {exc}"}, status=500)
                    return
                if meta is None:
                    self._json({"ok": False, "error": "无此 case"}, status=404)
                    return
                run_dir = (ROOT / meta["dir"] / strategy).resolve()
                if SHOWCASE_DIR.resolve() not in run_dir.parents or not (
                        run_dir / "fcd.xml").is_file():
                    self._json({"ok": False, "error": "回放数据缺失"}, status=404)
                    return
                try:
                    bundle = rp.build_replay_bundle_from_dir(
                        run_dir, case_id=f"{case_id}_{strategy}")
                    bundle["workzone"] = meta.get("workzone")
                    self._json(bundle, compact=True)
                except Exception as exc:
                    self._json({"ok": False, "error": f"回放包构建失败: {exc}"}, status=500)
                return

            # ---------- 事件与政策沙盘库（预生成回放包，秒开不重跑 SUMO） ----------
            # 同样含 "/api/replay/"，必须放在通用回放分支之前。
            if path == "/api/sandbox":
                idx = SANDBOX_DIR / "index.json"
                if not idx.is_file():
                    self._json({"ok": True, "cards": [], "layers": [], "extensions": []})
                    return
                try:
                    data = json.loads(idx.read_text(encoding="utf-8"))
                    # 逐卡补出「默认参数标注 + Skill 参数选择」，供左侧对话舱展示
                    for c in data.get("cards", []):
                        c.update(_sandbox_dialog(c))
                    self._json({"ok": True, **data})
                except Exception as exc:
                    self._json({"ok": False, "error": f"沙盘清单解析失败: {exc}"},
                               status=500)
                return

            if path.startswith("/sandbox/") and "/api/replay/" in path:
                head, _, tail = path.partition("/api/replay/")
                card_id = head.strip("/").split("/")[-1]
                side = tail.strip("/")
                if side not in ("actuated", "static", "before", "after"):
                    self._json({"ok": False, "error": "无此侧别"}, status=404)
                    return
                target = (SANDBOX_DIR / card_id / (side + ".json.gz")).resolve()
                if (SANDBOX_DIR.resolve() not in target.parents or not target.is_file()):
                    self._json({"ok": False, "error": "回放数据缺失"}, status=404)
                    return
                try:
                    # 解压后在接口层规范化施工标注，再交给 _json 按客户端能力重新压缩。
                    # 不直接转发 gz：包里的 edge_id/坐标不适配前端 WorkzoneMarker。
                    bundle = json.loads(gzip.decompress(target.read_bytes()).decode("utf-8"))
                except Exception as exc:
                    self._json({"ok": False, "error": f"沙盘回放包解析失败: {exc}"},
                               status=500)
                    return
                if bundle.get("workzone"):
                    bundle["workzone"] = _normalize_sandbox_workzone(
                        bundle["workzone"], bundle)
                self._json(bundle, compact=True)
                return

            # 整场回放包（iframe 初始加载）
            if "/api/replay/" in path:
                head, _, tail = path.partition("/api/replay/")
                case_id = tail.strip("/")
                bundle = _replay_bundle_for(head, case_id)
                if bundle is None:
                    self._json({"ok": False, "error": f"无回放数据: {case_id}"}, status=404)
                    return
                self._json(bundle, compact=True)
                return

            # 前端静态产物（/map/*、/assets/*、/presets/*）
            target = _safe_static(path)
            if target is None:
                self._json({"ok": False, "error": "Not found"}, status=404)
                return
            ctype = STATIC_TYPES.get(target.suffix.lower(), "application/octet-stream")
            gz = target.with_name(target.name + ".gz")
            if (target.suffix.lower() == ".json" and gz.is_file()
                    and "gzip" in self.headers.get("Accept-Encoding", "").lower()):
                self._send(200, gz.read_bytes(), ctype, encoding="gzip",
                           cache=31536000 if "/assets/" in path else 0)
                return
            self._send(200, target.read_bytes(), ctype,
                       cache=31536000 if "/assets/" in path else 0)

        def do_POST(self) -> None:
            if self.path.split("?")[0] != "/api/chat_simulate":
                self._json({"ok": False, "error": "Not found"}, status=404)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length else b"{}"
                payload = json.loads(raw.decode("utf-8") or "{}")
            except Exception as exc:
                self._json({"ok": False, "error": f"请求体无效: {exc}"}, status=400)
                return
            text = (payload.get("text") or payload.get("message")
                    or payload.get("prompt") or "").strip()
            if not text:
                self._json({"ok": False, "error": "缺少 text 字段"}, status=400)
                return
            if offline:
                # 对外离线演示：不调用 chat_sim、不启动本地 SUMO。前端 run() 的
                # catch 分支会把这里显示为「仿真失败：<error>」，与真实失败同款。
                self._json({
                    "ok": False,
                    "error": "当前为可复现回放演示，未开放实时仿真；请切换到"
                             "「历史 case 回放」或「事件与政策沙盘库」查看预置结果。",
                })
                return
            # 多轮上下文（可选）：前端没传时用服务端最近一轮兜底，保证连续对话可用
            context = payload.get("context")
            if not isinstance(context, dict):
                context = None
            context_source = "none"
            if context is not None:
                context_source = "client"
            else:
                context = _auto_context(text)
                if context is not None:
                    context_source = "server_session"

            import chat_sim
            if not _SIM_LOCK.acquire(blocking=False):
                self._json({"ok": False, "error": "busy",
                            "message": "上一个仿真还在跑，稍等几秒再试"}, status=200)
                return
            _progress_start()
            try:
                result = chat_sim.simulate(text, context=context, progress=_progress_cb)
                result["context_source"] = context_source
                if result.get("kind") != "answer":
                    # 展示层补事件参数说明 + 施工标注真实车道几何（不改 chat_sim 逻辑）
                    try:
                        _enrich_live_workzone(result)
                    except Exception:
                        pass
                    with _LATEST_LOCK:
                        globals()["_LATEST"] = result
                self._json(result, compact=True)
            except Exception as exc:
                self._json({"ok": False,
                            "error": f"{type(exc).__name__}: {exc}"}, status=500)
            finally:
                _progress_done()
                _SIM_LOCK.release()

        def log_message(self, fmt: str, *args) -> None:
            print(f"[serve-chat] {fmt % args}")

    return Handler


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="最终版工作台：AI 场景建模对话 + 双地图指标对比（单进程常驻）")
    port_env = os.environ.get("PORT")
    parser.add_argument("--host", default="0.0.0.0" if port_env else "127.0.0.1")
    parser.add_argument("--port", type=int,
                        default=int(port_env) if port_env else 8080)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    # 启动时预载 .env，让 /api/site 的健康标志如实反映模型可用性
    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env", override=False)
    except Exception:
        pass

    dist = _dist_root()
    if dist is None:
        print("[serve-chat] 警告：地图前端未打包，请先执行 "
              "cd frontend/t3-map && npm run build")
    else:
        print(f"[serve-chat] 地图前端 {dist.relative_to(ROOT).as_posix()}")
    print(f"[serve-chat] 初始对比数据 {_compare_dir().relative_to(ROOT).as_posix()}")
    print(f"[serve-chat] 模型配置 .env（DASHSCOPE_API_KEY / DASHSCOPE_BASE_URL / LLM_MODEL）")

    server = ThreadingHTTPServer((args.host, args.port), build_handler())
    print(f"[serve-chat] 工作台 http://{args.host}:{args.port}  （Ctrl+C 退出）")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[serve-chat] 正在退出")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
